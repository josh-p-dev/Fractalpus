"""Cross-seat tile-diff and window-occlusion invalidation bus.

Pure Python 3.10+ stdlib implementation with ``threading.Lock``. Broadcasts
Z-order and window-occlusion invalidation events across concurrent seats so
sibling ``PerceptualDedupBroker`` instances never act on stale or occluded
perceptual tile caches while leaving unaffected tiles warm.

No invented concurrency or history caps are enforced.
"""

from __future__ import annotations

import dataclasses
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from fractalpus.fs_atomic import atomic_write_json

Rect = tuple[int, int, int, int]

OcclusionEventKind = Literal[
    "z_order_raise",
    "z_order_lower",
    "window_occluded",
    "window_moved",
    "window_resized",
    "window_minimized",
    "window_closed",
    "tile_diff",
]

_VALID_EVENT_KINDS: frozenset[str] = frozenset(
    {
        "z_order_raise",
        "z_order_lower",
        "window_occluded",
        "window_moved",
        "window_resized",
        "window_minimized",
        "window_closed",
        "tile_diff",
    }
)


def _validate_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def validate_rect(rect: Any, *, name: str = "rect") -> Rect:
    """Validate and return an ``(x, y, w, h)`` rectangle with ``w > 0`` and ``h > 0``."""
    if not isinstance(rect, tuple) or len(rect) != 4:
        raise ValueError(f"{name} must be a 4-tuple of ints (x, y, w, h)")
    if any(isinstance(v, bool) or not isinstance(v, int) for v in rect):
        raise ValueError(f"{name} must contain only ints (x, y, w, h)")
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        raise ValueError(f"{name} must have positive width and height, got {rect!r}")
    return (x, y, w, h)


def rects_intersect(a: Rect, b: Rect) -> bool:
    """Return True if two axis-aligned ``(x, y, w, h)`` rectangles overlap."""
    ax, ay, aw, ah = validate_rect(a, name="a")
    bx, by, bw, bh = validate_rect(b, name="b")
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


@dataclasses.dataclass(frozen=True)
class OcclusionEvent:
    """Immutable cross-seat Z-order, occlusion, or tile-diff invalidation event."""

    event_id: str
    kind: OcclusionEventKind
    source_seat_id: str
    target_surface_id: str
    occluder_surface_id: str | None = None
    occluded_rects: tuple[Rect, ...] = ()
    z_order_before: int | None = None
    z_order_after: int | None = None
    sequence: int = 0
    timestamp: float = 0.0
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_id", _validate_non_empty_str("event_id", self.event_id))
        if self.kind not in _VALID_EVENT_KINDS:
            raise ValueError(f"Unsupported occlusion event kind: {self.kind!r}")
        object.__setattr__(
            self, "source_seat_id", _validate_non_empty_str("source_seat_id", self.source_seat_id)
        )
        object.__setattr__(
            self,
            "target_surface_id",
            _validate_non_empty_str("target_surface_id", self.target_surface_id),
        )
        if self.occluder_surface_id is not None:
            object.__setattr__(
                self,
                "occluder_surface_id",
                _validate_non_empty_str("occluder_surface_id", self.occluder_surface_id),
            )
        normalized_rects = tuple(
            validate_rect(r, name="occluded_rect") for r in self.occluded_rects
        )
        object.__setattr__(self, "occluded_rects", normalized_rects)
        if self.z_order_before is not None and (
            isinstance(self.z_order_before, bool) or not isinstance(self.z_order_before, int)
        ):
            raise ValueError("z_order_before must be an int or None")
        if self.z_order_after is not None and (
            isinstance(self.z_order_after, bool) or not isinstance(self.z_order_after, int)
        ):
            raise ValueError("z_order_after must be an int or None")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 0:
            raise ValueError("sequence must be a non-negative int")
        if not isinstance(self.reason, str):
            raise TypeError("reason must be a string")

    def affects_rect(self, rect: Rect | None) -> bool:
        """Return True if this event invalidates ``rect`` (or whole surface)."""
        if not self.occluded_rects or rect is None:
            return True
        target = validate_rect(rect, name="rect")
        return any(rects_intersect(target, occ) for occ in self.occluded_rects)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "event_id": self.event_id,
            "kind": self.kind,
            "source_seat_id": self.source_seat_id,
            "target_surface_id": self.target_surface_id,
            "occluder_surface_id": self.occluder_surface_id,
            "occluded_rects": [list(r) for r in self.occluded_rects],
            "z_order_before": self.z_order_before,
            "z_order_after": self.z_order_after,
            "sequence": self.sequence,
            "timestamp": self.timestamp,
            "reason": self.reason,
        }


@dataclasses.dataclass(frozen=True)
class InvalidationReceipt:
    """Receipt returned by a subscriber after applying an ``OcclusionEvent``."""

    event_id: str
    sequence: int
    subscriber_seat_id: str
    surface_id: str
    invalidated_tile_keys: tuple[str, ...]
    invalidated_count: int
    kept_warm_count: int
    whole_surface: bool
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "event_id": self.event_id,
            "sequence": self.sequence,
            "subscriber_seat_id": self.subscriber_seat_id,
            "surface_id": self.surface_id,
            "invalidated_tile_keys": list(self.invalidated_tile_keys),
            "invalidated_count": self.invalidated_count,
            "kept_warm_count": self.kept_warm_count,
            "whole_surface": self.whole_surface,
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass(frozen=True)
class OcclusionBusSnapshot:
    """Thread-safe aggregate snapshot of occlusion bus activity."""

    published_events: int
    delivered_events: int
    total_invalidated_tiles: int
    total_kept_warm_tiles: int
    active_subscribers: int
    last_sequence: int
    subscriber_errors: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


SubscriberCallback = Callable[[OcclusionEvent], InvalidationReceipt | int | None]


@dataclasses.dataclass(frozen=True)
class _Subscription:
    subscription_id: str
    seat_id: str
    callback: SubscriberCallback


class OcclusionInvalidationBus:
    """Thread-safe cross-seat bus for Z-order, occlusion, and tile-diff invalidation."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._subscriptions: dict[str, _Subscription] = {}
        self._events: list[OcclusionEvent] = []
        self._receipts: list[InvalidationReceipt] = []
        self._sequence = 0
        self._delivered_events = 0
        self._total_invalidated_tiles = 0
        self._total_kept_warm_tiles = 0
        self._subscriber_errors = 0

    def subscribe(self, seat_id: str, callback: SubscriberCallback) -> str:
        """Register a seat callback and return its ``subscription_id``."""
        normalized_seat = _validate_non_empty_str("seat_id", seat_id)
        if not callable(callback):
            raise TypeError("callback must be callable")
        sub_id = f"sub-{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._subscriptions[sub_id] = _Subscription(
                subscription_id=sub_id,
                seat_id=normalized_seat,
                callback=callback,
            )
        return sub_id

    def unsubscribe(self, subscription_id: str) -> bool:
        """Remove a previously registered subscription."""
        if not isinstance(subscription_id, str) or not subscription_id:
            return False
        with self._lock:
            return self._subscriptions.pop(subscription_id, None) is not None

    def publish(
        self,
        kind: OcclusionEventKind,
        *,
        source_seat_id: str,
        target_surface_id: str,
        occluded_rects: Sequence[Rect] = (),
        occluder_surface_id: str | None = None,
        z_order_before: int | None = None,
        z_order_after: int | None = None,
        reason: str = "",
        include_source: bool = True,
    ) -> list[InvalidationReceipt]:
        """Broadcast an occlusion event to all matching subscribers."""
        now = float(self._clock())
        with self._lock:
            self._sequence += 1
            seq = self._sequence
            event = OcclusionEvent(
                event_id=f"occ-{seq}-{uuid.uuid4().hex[:8]}",
                kind=kind,
                source_seat_id=source_seat_id,
                target_surface_id=target_surface_id,
                occluder_surface_id=occluder_surface_id,
                occluded_rects=tuple(occluded_rects),
                z_order_before=z_order_before,
                z_order_after=z_order_after,
                sequence=seq,
                timestamp=now,
                reason=reason,
            )
            self._events.append(event)
            targets = [
                sub
                for sub in self._subscriptions.values()
                if include_source or sub.seat_id != event.source_seat_id
            ]

        receipts: list[InvalidationReceipt] = []
        errors = 0
        for sub in targets:
            try:
                result = sub.callback(event)
            except Exception:  # noqa: BLE001
                errors += 1
                continue

            if isinstance(result, InvalidationReceipt):
                receipt = result
            elif isinstance(result, int) and not isinstance(result, bool):
                receipt = InvalidationReceipt(
                    event_id=event.event_id,
                    sequence=event.sequence,
                    subscriber_seat_id=sub.seat_id,
                    surface_id=event.target_surface_id,
                    invalidated_tile_keys=(),
                    invalidated_count=max(0, result),
                    kept_warm_count=0,
                    whole_surface=not event.occluded_rects,
                    timestamp=float(self._clock()),
                )
            else:
                receipt = InvalidationReceipt(
                    event_id=event.event_id,
                    sequence=event.sequence,
                    subscriber_seat_id=sub.seat_id,
                    surface_id=event.target_surface_id,
                    invalidated_tile_keys=(),
                    invalidated_count=0,
                    kept_warm_count=0,
                    whole_surface=not event.occluded_rects,
                    timestamp=float(self._clock()),
                )
            receipts.append(receipt)

        with self._lock:
            self._delivered_events += len(receipts)
            self._subscriber_errors += errors
            for r in receipts:
                self._total_invalidated_tiles += r.invalidated_count
                self._total_kept_warm_tiles += r.kept_warm_count
            self._receipts.extend(receipts)

        return receipts

    def broadcast_z_order_change(
        self,
        *,
        source_seat_id: str,
        target_surface_id: str,
        z_order_before: int,
        z_order_after: int,
        occluder_surface_id: str | None = None,
        occluded_rects: Sequence[Rect] = (),
        reason: str = "",
        include_source: bool = True,
    ) -> list[InvalidationReceipt]:
        """Publish a ``z_order_raise`` or ``z_order_lower`` invalidation event."""
        kind: OcclusionEventKind = (
            "z_order_raise" if z_order_after >= z_order_before else "z_order_lower"
        )
        return self.publish(
            kind,
            source_seat_id=source_seat_id,
            target_surface_id=target_surface_id,
            occluder_surface_id=occluder_surface_id,
            occluded_rects=occluded_rects,
            z_order_before=z_order_before,
            z_order_after=z_order_after,
            reason=reason,
            include_source=include_source,
        )

    def broadcast_occlusion(
        self,
        *,
        source_seat_id: str,
        target_surface_id: str,
        occluder_surface_id: str | None = None,
        occluded_rects: Sequence[Rect] = (),
        reason: str = "",
        include_source: bool = True,
    ) -> list[InvalidationReceipt]:
        """Publish a ``window_occluded`` invalidation event."""
        return self.publish(
            "window_occluded",
            source_seat_id=source_seat_id,
            target_surface_id=target_surface_id,
            occluder_surface_id=occluder_surface_id,
            occluded_rects=occluded_rects,
            reason=reason,
            include_source=include_source,
        )

    def broadcast_tile_diff(
        self,
        *,
        source_seat_id: str,
        target_surface_id: str,
        dirty_rects: Sequence[Rect],
        reason: str = "",
        include_source: bool = True,
    ) -> list[InvalidationReceipt]:
        """Publish a ``tile_diff`` invalidation event for dirty tile rectangles."""
        return self.publish(
            "tile_diff",
            source_seat_id=source_seat_id,
            target_surface_id=target_surface_id,
            occluded_rects=dirty_rects,
            reason=reason,
            include_source=include_source,
        )

    def recent_events(self, *, limit: int | None = None) -> list[OcclusionEvent]:
        """Return recorded events in publication order."""
        with self._lock:
            if limit is None:
                return list(self._events)
            if limit <= 0:
                return []
            return list(self._events[-limit:])

    def snapshot(self) -> OcclusionBusSnapshot:
        """Return a thread-safe snapshot of bus counters."""
        with self._lock:
            return OcclusionBusSnapshot(
                published_events=len(self._events),
                delivered_events=self._delivered_events,
                total_invalidated_tiles=self._total_invalidated_tiles,
                total_kept_warm_tiles=self._total_kept_warm_tiles,
                active_subscribers=len(self._subscriptions),
                last_sequence=self._sequence,
                subscriber_errors=self._subscriber_errors,
            )

    def persist_receipts(self, path: Path) -> Path:
        """Atomically persist bus snapshot, events, and receipts via ``fs_atomic``."""
        target = Path(path)
        with self._lock:
            payload = {
                "schema_version": "1.0",
                "snapshot": OcclusionBusSnapshot(
                    published_events=len(self._events),
                    delivered_events=self._delivered_events,
                    total_invalidated_tiles=self._total_invalidated_tiles,
                    total_kept_warm_tiles=self._total_kept_warm_tiles,
                    active_subscribers=len(self._subscriptions),
                    last_sequence=self._sequence,
                    subscriber_errors=self._subscriber_errors,
                ).to_dict(),
                "events": [e.to_dict() for e in self._events],
                "receipts": [r.to_dict() for r in self._receipts],
            }
        atomic_write_json(target, payload)
        return target
