"""Cross-seat dirty-tile diff streaming broker with backpressure-aware fan-out.

Pure Python 3.10+ stdlib (plus ``fractalpus.fs_atomic.atomic_write_json`` for
atomic telemetry receipts) thread-safe streaming broker that distributes
deduplicated dirty-tile deltas across any number of concurrent seats with zero
invented concurrency or subscriber caps.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_seat_id(name: str, seat_id: str) -> str:
    if not isinstance(seat_id, str) or not seat_id.strip():
        raise ValueError(f"{name} must be a non-empty string, got {seat_id!r}")
    return seat_id


def _validate_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


@dataclass(frozen=True)
class TileDeltaEntry:
    """Single dirty-tile delta entry distributed to subscribers."""

    tile_col: int
    tile_row: int
    digest: str
    raw_size: int
    deduplicated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "tile_col": self.tile_col,
            "tile_row": self.tile_row,
            "digest": self.digest,
            "raw_size": self.raw_size,
            "deduplicated": self.deduplicated,
        }


@dataclass(frozen=True)
class TileDiffEnvelope:
    """Monotonically sequenced delta envelope emitted for a single frame."""

    stream_seq: int
    source_seat_id: str
    frame_id: str
    frame_version: int
    width: int
    height: int
    tile_size: int
    deltas: tuple[TileDeltaEntry, ...]
    emitted_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream_seq": self.stream_seq,
            "source_seat_id": self.source_seat_id,
            "frame_id": self.frame_id,
            "frame_version": self.frame_version,
            "width": self.width,
            "height": self.height,
            "tile_size": self.tile_size,
            "deltas": [d.to_dict() for d in self.deltas],
            "emitted_at_utc": self.emitted_at_utc,
        }


@dataclass(frozen=True)
class PublishResult:
    """Outcome of publishing a frame delta into the broker."""

    accepted: bool
    reason: str
    stream_seq: int | None
    delivered_to: tuple[str, ...]
    backpressured_subscribers: tuple[str, ...]
    dropped_tiles: int
    deduplicated_tiles: int
    envelope: TileDiffEnvelope | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "reason": self.reason,
            "stream_seq": self.stream_seq,
            "delivered_to": list(self.delivered_to),
            "backpressured_subscribers": list(self.backpressured_subscribers),
            "dropped_tiles": self.dropped_tiles,
            "deduplicated_tiles": self.deduplicated_tiles,
            "envelope": self.envelope.to_dict() if self.envelope is not None else None,
        }


@dataclass(frozen=True)
class SubscriberSnapshot:
    """Read-only telemetry snapshot for a single subscriber."""

    seat_id: str
    filter_self: bool
    high_water_mark: int | None
    pending_envelopes: int
    delivered_envelopes: int
    coalesced_events: int
    backpressured_events: int
    dropped_tiles: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "filter_self": self.filter_self,
            "high_water_mark": self.high_water_mark,
            "pending_envelopes": self.pending_envelopes,
            "delivered_envelopes": self.delivered_envelopes,
            "coalesced_events": self.coalesced_events,
            "backpressured_events": self.backpressured_events,
            "dropped_tiles": self.dropped_tiles,
        }


@dataclass
class _SubscriberState:
    seat_id: str
    filter_self: bool
    high_water_mark: int | None
    backpressure_check: Callable[[], bool] | None
    queue: deque[TileDiffEnvelope] = field(default_factory=deque)
    delivered_envelopes: int = 0
    coalesced_events: int = 0
    backpressured_events: int = 0
    dropped_tiles: int = 0

    def snapshot(self) -> SubscriberSnapshot:
        return SubscriberSnapshot(
            seat_id=self.seat_id,
            filter_self=self.filter_self,
            high_water_mark=self.high_water_mark,
            pending_envelopes=len(self.queue),
            delivered_envelopes=self.delivered_envelopes,
            coalesced_events=self.coalesced_events,
            backpressured_events=self.backpressured_events,
            dropped_tiles=self.dropped_tiles,
        )


def _extract_observation_map(
    observations: Sequence[Any],
) -> dict[tuple[int, int], tuple[str, int, bool]]:
    obs_map: dict[tuple[int, int], tuple[str, int, bool]] = {}
    for obs in observations:
        if isinstance(obs, dict):
            col = int(obs["tile_col"])
            row = int(obs["tile_row"])
            digest = str(obs.get("digest", ""))
            raw_size = int(obs.get("raw_size", 0))
            deduped = bool(obs.get("deduplicated", False))
        else:
            col = int(obs.tile_col)
            row = int(obs.tile_row)
            digest = str(getattr(obs, "digest", ""))
            raw_size = int(getattr(obs, "raw_size", 0))
            deduped = bool(getattr(obs, "deduplicated", False))
        obs_map[(col, row)] = (digest, raw_size, deduped)
    return obs_map


def _coalesce_enqueue(
    sub: _SubscriberState,
    envelope: TileDiffEnvelope,
) -> int:
    """Coalesce ``envelope`` into the subscriber's latest queued envelope.

    Merges dirty tiles by ``(tile_col, tile_row)`` so slow subscribers always
    observe the newest digest for each tile without stalling fast subscribers.
    Returns the number of superseded tile entries coalesced away.
    """
    if not sub.queue:
        sub.queue.append(envelope)
        return 0

    prev = sub.queue.pop()
    merged: dict[tuple[int, int], TileDeltaEntry] = {
        (d.tile_col, d.tile_row): d for d in prev.deltas
    }
    superseded = 0
    for delta in envelope.deltas:
        key = (delta.tile_col, delta.tile_row)
        if key in merged:
            superseded += 1
        merged[key] = delta

    coalesced_env = TileDiffEnvelope(
        stream_seq=envelope.stream_seq,
        source_seat_id=envelope.source_seat_id,
        frame_id=envelope.frame_id,
        frame_version=envelope.frame_version,
        width=envelope.width,
        height=envelope.height,
        tile_size=envelope.tile_size,
        deltas=tuple(merged[k] for k in sorted(merged)),
        emitted_at_utc=envelope.emitted_at_utc,
    )
    sub.queue.append(coalesced_env)
    sub.coalesced_events += 1
    sub.dropped_tiles += superseded
    return superseded


class TileDiffStreamBroker:
    """Thread-safe cross-seat dirty-tile delta streaming broker.

    Enforces strict per-seat ``frame_version`` monotonicity and assigns a
    strictly increasing global ``stream_seq`` to every accepted envelope.
    Subscribers are unbounded by default (zero invented caps); optional
    per-subscriber ``high_water_mark`` and ``backpressure_check`` hooks enable
    coalescing backpressure without blocking fast subscribers.
    """

    def __init__(self, *, telemetry_path: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        self._telemetry_path = Path(telemetry_path) if telemetry_path is not None else None
        self._stream_seq = 0
        self._last_frame_version: dict[str, int] = {}
        self._subscribers: dict[str, _SubscriberState] = {}

        # Telemetry counters.
        self._envelopes_published = 0
        self._deliveries_total = 0
        self._stale_dropped = 0
        self._out_of_order_rejected = 0
        self._backpressured_events = 0
        self._coalesced_events = 0
        self._dropped_tiles_total = 0
        self._deduplicated_tiles_total = 0

    def subscribe(
        self,
        seat_id: str,
        *,
        filter_self: bool = True,
        high_water_mark: int | None = None,
        backpressure_check: Callable[[], bool] | None = None,
    ) -> SubscriberSnapshot:
        """Register or update a subscriber seat."""
        _validate_seat_id("seat_id", seat_id)
        if high_water_mark is not None:
            high_water_mark = _validate_positive_int("high_water_mark", high_water_mark)
        if backpressure_check is not None and not callable(backpressure_check):
            raise TypeError("backpressure_check must be callable or None")

        with self._lock:
            existing = self._subscribers.get(seat_id)
            if existing is None:
                sub = _SubscriberState(
                    seat_id=seat_id,
                    filter_self=bool(filter_self),
                    high_water_mark=high_water_mark,
                    backpressure_check=backpressure_check,
                )
                self._subscribers[seat_id] = sub
            else:
                existing.filter_self = bool(filter_self)
                existing.high_water_mark = high_water_mark
                existing.backpressure_check = backpressure_check
                sub = existing
            return sub.snapshot()

    def unsubscribe(self, seat_id: str) -> bool:
        """Remove a subscriber seat. Returns ``True`` if it existed."""
        _validate_seat_id("seat_id", seat_id)
        with self._lock:
            return self._subscribers.pop(seat_id, None) is not None

    def publish_frame_delta(
        self,
        seat_id: str,
        *,
        frame_id: str,
        frame_version: int,
        width: int,
        height: int,
        tile_size: int,
        dirty_tiles: Sequence[tuple[int, int]],
        observations: Sequence[Any] = (),
    ) -> PublishResult:
        """Publish a frame's dirty-tile delta envelope to all eligible subscribers."""
        _validate_seat_id("seat_id", seat_id)
        if not isinstance(frame_id, str) or not frame_id.strip():
            raise ValueError(f"frame_id must be a non-empty string, got {frame_id!r}")
        frame_version = _validate_non_negative_int("frame_version", frame_version)
        width = _validate_positive_int("width", width)
        height = _validate_positive_int("height", height)
        tile_size = _validate_positive_int("tile_size", tile_size)

        obs_map = _extract_observation_map(observations)
        dedup_count = 0
        delta_entries: list[TileDeltaEntry] = []
        seen_coords: set[tuple[int, int]] = set()
        for coord in dirty_tiles:
            col, row = int(coord[0]), int(coord[1])
            if (col, row) in seen_coords:
                continue
            seen_coords.add((col, row))
            digest, raw_size, deduplicated = obs_map.get(
                (col, row), ("", 0, False)
            )
            if deduplicated:
                dedup_count += 1
            delta_entries.append(
                TileDeltaEntry(
                    tile_col=col,
                    tile_row=row,
                    digest=digest,
                    raw_size=raw_size,
                    deduplicated=deduplicated,
                )
            )

        with self._lock:
            last_version = self._last_frame_version.get(seat_id)
            if last_version is not None and frame_version <= last_version:
                self._stale_dropped += 1
                self._out_of_order_rejected += 1
                return PublishResult(
                    accepted=False,
                    reason="stale_or_out_of_order",
                    stream_seq=None,
                    delivered_to=(),
                    backpressured_subscribers=(),
                    dropped_tiles=0,
                    deduplicated_tiles=dedup_count,
                    envelope=None,
                )

            self._last_frame_version[seat_id] = frame_version
            self._stream_seq += 1
            seq = self._stream_seq
            envelope = TileDiffEnvelope(
                stream_seq=seq,
                source_seat_id=seat_id,
                frame_id=frame_id,
                frame_version=frame_version,
                width=width,
                height=height,
                tile_size=tile_size,
                deltas=tuple(delta_entries),
                emitted_at_utc=_utc_now_iso(),
            )

            delivered_to: list[str] = []
            backpressured: list[str] = []
            dropped_tiles_here = 0

            for sub_id, sub in self._subscribers.items():
                if sub.filter_self and sub_id == seat_id:
                    continue

                is_backpressured = False
                if sub.high_water_mark is not None and len(sub.queue) >= sub.high_water_mark:
                    is_backpressured = True
                if not is_backpressured and sub.backpressure_check is not None:
                    try:
                        is_backpressured = bool(sub.backpressure_check())
                    except Exception:  # noqa: BLE001 - fail-open on subscriber probe
                        is_backpressured = False

                if is_backpressured:
                    sub.backpressured_events += 1
                    self._backpressured_events += 1
                    backpressured.append(sub_id)
                    superseded = _coalesce_enqueue(sub, envelope)
                    dropped_tiles_here += superseded
                    self._coalesced_events += 1
                    self._dropped_tiles_total += superseded
                else:
                    sub.queue.append(envelope)

                sub.delivered_envelopes += 1
                self._deliveries_total += 1
                delivered_to.append(sub_id)

            self._envelopes_published += 1
            self._deduplicated_tiles_total += dedup_count

            return PublishResult(
                accepted=True,
                reason="accepted",
                stream_seq=seq,
                delivered_to=tuple(delivered_to),
                backpressured_subscribers=tuple(backpressured),
                dropped_tiles=dropped_tiles_here,
                deduplicated_tiles=dedup_count,
                envelope=envelope,
            )

    def poll(
        self,
        seat_id: str,
        *,
        max_items: int | None = None,
    ) -> list[TileDiffEnvelope]:
        """Non-blocking drain of queued envelopes for ``seat_id`` in monotonic order."""
        _validate_seat_id("seat_id", seat_id)
        if max_items is not None:
            max_items = _validate_non_negative_int("max_items", max_items)

        with self._lock:
            sub = self._subscribers.get(seat_id)
            if sub is None or max_items == 0:
                return []
            items: list[TileDiffEnvelope] = []
            while sub.queue and (max_items is None or len(items) < max_items):
                items.append(sub.queue.popleft())
            return items

    def pending_count(self, seat_id: str) -> int:
        """Return the number of queued envelopes currently pending for ``seat_id``."""
        _validate_seat_id("seat_id", seat_id)
        with self._lock:
            sub = self._subscribers.get(seat_id)
            return len(sub.queue) if sub is not None else 0

    def snapshot_metrics(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of broker telemetry."""
        with self._lock:
            return {
                "stream_seq": self._stream_seq,
                "active_subscribers": len(self._subscribers),
                "tracked_seats": len(self._last_frame_version),
                "envelopes_published": self._envelopes_published,
                "deliveries_total": self._deliveries_total,
                "stale_dropped": self._stale_dropped,
                "out_of_order_rejected": self._out_of_order_rejected,
                "backpressured_events": self._backpressured_events,
                "coalesced_events": self._coalesced_events,
                "dropped_tiles_total": self._dropped_tiles_total,
                "deduplicated_tiles_total": self._deduplicated_tiles_total,
                "subscribers": {
                    sid: sub.snapshot().to_dict()
                    for sid, sub in sorted(self._subscribers.items())
                },
            }

    def write_telemetry_receipt(self, path: Path | str | None = None) -> Path:
        """Atomically write a JSON telemetry receipt via ``atomic_write_json``."""
        target = Path(path) if path is not None else self._telemetry_path
        if target is None:
            raise ValueError("No telemetry_path provided for write_telemetry_receipt")
        payload = self.snapshot_metrics()
        atomic_write_json(target, payload)
        return target
