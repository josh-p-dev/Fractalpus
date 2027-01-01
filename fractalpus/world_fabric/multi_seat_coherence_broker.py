"""Multi-seat perceptual frame & tile coherence broker.

Coordinates cross-seat coherence epochs, seat subscription groups, dirty-tile
propagation/invalidation, stale-epoch fencing, and ``<1ms / $0`` fanout hits
across 10->100+ concurrent real-desktop seats on top of
:class:`PerceptualDedupBroker`.

No invented concurrency caps are enforced (zero ``HARD_CAP_*`` / ``MAX_SEATS``
/ ``MAX_WORKERS``). All receipts honestly reference avoided *redundant* hosted
``jev-1.16.0`` calls — never claiming local or zero-cost Jev execution.
"""

from __future__ import annotations

import dataclasses
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from fractalpus.world_fabric.perceptual_dedup_broker import (
    DEFAULT_HOSTED_JEV_MODEL,
    BrokerSavingsSnapshot,
    DedupDecision,
    DedupReceipt,
    FrameTileDigest,
    PerceptualDedupBroker,
)
from fractalpus.world_fabric.surface_handoff_broker import (
    HandoffReceipt,
    SurfaceHandoffBroker,
    ViewportGeometry,
)
from fractalpus.world_fabric.world_state_replay_debugger import WorldStateReplayDebugger


def _validate_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _validate_non_negative_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite non-negative number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return result


def _validate_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


@dataclasses.dataclass(frozen=True)
class DirtyTileEvent:
    """Coherence invalidation event propagated to subscribed seats."""

    surface_id: str
    tile_key: str | None
    epoch: int
    reason: str
    notified_seats: tuple[str, ...]
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "surface_id": self.surface_id,
            "tile_key": self.tile_key,
            "epoch": self.epoch,
            "reason": self.reason,
            "notified_seats": list(self.notified_seats),
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass(frozen=True)
class CoherenceFanoutReceipt:
    """Honest accounting receipt for a cross-seat coherence fanout."""

    surface_id: str
    tile_key: str
    content_hash: str
    epoch: int
    leader_seat_id: str | None
    subscribed_seats: tuple[str, ...]
    fanout_hit_seats: tuple[str, ...]
    fanout_hits: int
    fanout_misses: int
    stale_dropped: bool
    avoided_hosted_jev_calls: int
    estimated_latency_saved_ms: float
    estimated_cost_saved_usd: float
    fanout_elapsed_ms: float
    jev_model: str
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "surface_id": self.surface_id,
            "tile_key": self.tile_key,
            "content_hash": self.content_hash,
            "epoch": self.epoch,
            "leader_seat_id": self.leader_seat_id,
            "subscribed_seats": list(self.subscribed_seats),
            "fanout_hit_seats": list(self.fanout_hit_seats),
            "fanout_hits": self.fanout_hits,
            "fanout_misses": self.fanout_misses,
            "stale_dropped": self.stale_dropped,
            "avoided_hosted_jev_calls": self.avoided_hosted_jev_calls,
            "estimated_latency_saved_ms": self.estimated_latency_saved_ms,
            "estimated_cost_saved_usd": self.estimated_cost_saved_usd,
            "fanout_elapsed_ms": self.fanout_elapsed_ms,
            "jev_model": self.jev_model,
            "timestamp": self.timestamp,
        }


@dataclasses.dataclass(frozen=True)
class CoherenceFanoutResult:
    """Result returned by :meth:`MultiSeatCoherenceBroker.resolve_and_fanout`."""

    decision: DedupDecision
    value: Any
    epoch: int
    fanout_receipt: CoherenceFanoutReceipt

    @property
    def stale_dropped(self) -> bool:
        return self.fanout_receipt.stale_dropped

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "decision": self.decision.to_dict(),
            "value": self.value,
            "epoch": self.epoch,
            "fanout_receipt": self.fanout_receipt.to_dict(),
        }


@dataclasses.dataclass(frozen=True)
class CoherenceSnapshot:
    """Thread-safe aggregate snapshot of coherence broker metrics."""

    fanout_requests: int
    fanout_hits: int
    fanout_misses: int
    avoided_hosted_jev_calls: int
    estimated_latency_saved_ms: float
    estimated_cost_saved_usd: float
    coherence_invalidations: int
    dirty_tile_events_emitted: int
    stale_epoch_drops: int
    active_surface_subscriptions: int
    active_seat_count: int
    active_group_count: int
    jev_model: str
    dedup_snapshot: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass
class _CachedFanoutSlot:
    epoch: int
    content_hash: str
    value: Any
    timestamp: float


class MultiSeatCoherenceBroker:
    """Thread-safe cross-seat perceptual tile coherence and fanout broker.

    Maintains monotonic coherence epochs per surface and per tile, coordinates
    seat subscriptions (optionally organized by group), propagates dirty-tile
    invalidation events, fences stale-epoch writes/fanouts, and tracks avoided
    *redundant* hosted ``jev-1.16.0`` calls honestly.
    """

    def __init__(
        self,
        dedup_broker: PerceptualDedupBroker | None = None,
        *,
        replay_debugger: WorldStateReplayDebugger | None = None,
        handoff_broker: SurfaceHandoffBroker | None = None,
        estimated_call_latency_ms: float = 0.0,
        estimated_call_cost_usd: float = 0.0,
        jev_model: str = DEFAULT_HOSTED_JEV_MODEL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if dedup_broker is not None and not isinstance(dedup_broker, PerceptualDedupBroker):
            raise TypeError(
                f"dedup_broker must be a PerceptualDedupBroker or None, "
                f"got {type(dedup_broker).__name__}"
            )
        if replay_debugger is not None and not isinstance(
            replay_debugger, WorldStateReplayDebugger
        ):
            raise TypeError(
                f"replay_debugger must be a WorldStateReplayDebugger or None, "
                f"got {type(replay_debugger).__name__}"
            )
        if handoff_broker is not None and not isinstance(
            handoff_broker, SurfaceHandoffBroker
        ):
            raise TypeError(
                f"handoff_broker must be a SurfaceHandoffBroker or None, "
                f"got {type(handoff_broker).__name__}"
            )
        self._estimated_call_latency_ms = _validate_non_negative_float(
            "estimated_call_latency_ms", estimated_call_latency_ms
        )
        self._estimated_call_cost_usd = _validate_non_negative_float(
            "estimated_call_cost_usd", estimated_call_cost_usd
        )
        self._jev_model = _validate_non_empty_str("jev_model", jev_model)
        self._clock = clock
        self._dedup_broker = dedup_broker or PerceptualDedupBroker(
            estimated_call_latency_ms=self._estimated_call_latency_ms,
            estimated_call_cost_usd=self._estimated_call_cost_usd,
            jev_model=self._jev_model,
            clock=self._clock,
        )
        self._replay_debugger = replay_debugger or WorldStateReplayDebugger(
            jev_model=self._jev_model,
            clock=self._clock,
        )
        self._handoff_broker = handoff_broker or SurfaceHandoffBroker(
            jev_model=self._jev_model,
            clock=self._clock,
        )

        self._lock = threading.RLock()
        self._surface_epochs: dict[str, int] = {}
        self._tile_epochs: dict[tuple[str, str], int] = {}
        self._surface_subscribers: dict[str, set[str]] = {}
        self._seat_surfaces: dict[str, set[str]] = {}
        self._group_seats: dict[str, set[str]] = {}
        self._seat_dirty_queues: dict[str, deque[DirtyTileEvent]] = {}
        self._fanout_cache: dict[tuple[str, str], _CachedFanoutSlot] = {}

        self._fanout_requests = 0
        self._fanout_hits = 0
        self._fanout_misses = 0
        self._avoided_hosted_jev_calls = 0
        self._estimated_latency_saved_ms = 0.0
        self._estimated_cost_saved_usd = 0.0
        self._coherence_invalidations = 0
        self._dirty_tile_events_emitted = 0
        self._stale_epoch_drops = 0

    @property
    def dedup_broker(self) -> PerceptualDedupBroker:
        """Return the underlying :class:`PerceptualDedupBroker`."""
        return self._dedup_broker

    @property
    def replay_debugger(self) -> WorldStateReplayDebugger:
        """Return the attached :class:`WorldStateReplayDebugger`."""
        return self._replay_debugger

    @property
    def handoff_broker(self) -> SurfaceHandoffBroker:
        """Return the attached :class:`SurfaceHandoffBroker`."""
        return self._handoff_broker

    def handoff_surface(
        self,
        logical_surface_id: str,
        target_surface_kind: str,
        target_seat_id: str,
        *,
        expected_surface_id: str,
        expected_epoch: int,
        viewport: ViewportGeometry | None = None,
        grounding_context: dict[str, Any] | None = None,
        content_hash: str | None = None,
        timestamp: float | None = None,
    ) -> HandoffReceipt:
        """Coordinate a fail-closed surface handoff with coherence epochs and replay."""
        s_id = _validate_non_empty_str("logical_surface_id", logical_surface_id)
        exp_epoch = _validate_non_negative_int("expected_epoch", expected_epoch)
        with self._lock:
            receipt = self._handoff_broker.handoff(
                s_id,
                target_surface_kind,
                target_seat_id,
                expected_surface_id=expected_surface_id,
                expected_epoch=exp_epoch,
                viewport=viewport,
                grounding_context=grounding_context,
                content_hash=content_hash,
                timestamp=timestamp,
            )
            if receipt.stale_dropped:
                self._stale_epoch_drops += 1
            else:
                self._surface_epochs[s_id] = max(
                    self._surface_epochs.get(s_id, 0), receipt.epoch
                )
            self._replay_debugger.record(
                "surface_handoff",
                surface_id=s_id,
                tile_key=None,
                epoch=receipt.epoch,
                payload=receipt.to_dict(),
                timestamp=receipt.timestamp,
            )
            return receipt

    @property
    def jev_model(self) -> str:
        """Return the configured hosted Jev model identifier."""
        return self._jev_model

    def _now(self, timestamp: float | None = None) -> float:
        if timestamp is not None:
            return _validate_non_negative_float("timestamp", timestamp)
        return float(self._clock())

    def _current_epoch_locked(self, surface_id: str, tile_key: str | None = None) -> int:
        surface_epoch = self._surface_epochs.get(surface_id, 0)
        if tile_key is None:
            return surface_epoch
        tile_epoch = self._tile_epochs.get((surface_id, tile_key), 0)
        return max(surface_epoch, tile_epoch)

    def current_epoch(self, surface_id: str, tile_key: str | None = None) -> int:
        """Return the current monotonic coherence epoch for a surface or tile."""
        s_id = _validate_non_empty_str("surface_id", surface_id)
        t_key = None if tile_key is None else _validate_non_empty_str("tile_key", tile_key)
        with self._lock:
            return self._current_epoch_locked(s_id, t_key)

    def subscribe(
        self,
        seat_id: str,
        surface_id: str,
        *,
        group_id: str | None = None,
    ) -> int:
        """Subscribe ``seat_id`` to ``surface_id`` (optionally in ``group_id``)."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        s_id = _validate_non_empty_str("surface_id", surface_id)
        grp = None if group_id is None else _validate_non_empty_str("group_id", group_id)
        with self._lock:
            self._surface_subscribers.setdefault(s_id, set()).add(seat)
            self._seat_surfaces.setdefault(seat, set()).add(s_id)
            self._seat_dirty_queues.setdefault(seat, deque())
            if grp is not None:
                self._group_seats.setdefault(grp, set()).add(seat)
            return self._current_epoch_locked(s_id)

    def unsubscribe(self, seat_id: str, surface_id: str) -> bool:
        """Unsubscribe ``seat_id`` from ``surface_id``. Returns True if removed."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        s_id = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            subscribers = self._surface_subscribers.get(s_id)
            removed = False
            if subscribers is not None and seat in subscribers:
                subscribers.remove(seat)
                removed = True
                if not subscribers:
                    self._surface_subscribers.pop(s_id, None)
            surfaces = self._seat_surfaces.get(seat)
            if surfaces is not None and s_id in surfaces:
                surfaces.remove(s_id)
                if not surfaces:
                    self._seat_surfaces.pop(seat, None)
                    for grp in list(self._group_seats):
                        members = self._group_seats[grp]
                        members.discard(seat)
                        if not members:
                            self._group_seats.pop(grp, None)
            return removed

    def unsubscribe_seat(self, seat_id: str) -> int:
        """Remove ``seat_id`` from all surfaces and groups. Returns surface count removed."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        with self._lock:
            surfaces = list(self._seat_surfaces.pop(seat, ()))
            for s_id in surfaces:
                subscribers = self._surface_subscribers.get(s_id)
                if subscribers is not None:
                    subscribers.discard(seat)
                    if not subscribers:
                        self._surface_subscribers.pop(s_id, None)
            for grp in list(self._group_seats):
                members = self._group_seats[grp]
                members.discard(seat)
                if not members:
                    self._group_seats.pop(grp, None)
            self._seat_dirty_queues.pop(seat, None)
            return len(surfaces)

    def subscribers_for(self, surface_id: str) -> tuple[str, ...]:
        """Return sorted tuple of seats currently subscribed to ``surface_id``."""
        s_id = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            return tuple(sorted(self._surface_subscribers.get(s_id, ())))

    def seats_in_group(self, group_id: str) -> tuple[str, ...]:
        """Return sorted tuple of seats currently registered in ``group_id``."""
        grp = _validate_non_empty_str("group_id", group_id)
        with self._lock:
            return tuple(sorted(self._group_seats.get(grp, ())))

    def record_fanout_write(
        self,
        surface_id: str,
        tile_key: str,
        epoch: int,
        content_hash: str,
        value: Any,
        *,
        timestamp: float | None = None,
    ) -> bool:
        """Write a cached fanout value only if ``epoch`` is not stale.

        Returns ``True`` if accepted, or ``False`` (incrementing
        ``stale_epoch_drops``) if a newer epoch already exists.
        """
        s_id = _validate_non_empty_str("surface_id", surface_id)
        t_key = _validate_non_empty_str("tile_key", tile_key)
        c_hash = _validate_non_empty_str("content_hash", content_hash)
        ep = _validate_non_negative_int("epoch", epoch)
        ts = self._now(timestamp)
        with self._lock:
            current = self._current_epoch_locked(s_id, t_key)
            if ep < current:
                self._stale_epoch_drops += 1
                self._replay_debugger.record(
                    "fanout_write_stale_dropped",
                    surface_id=s_id,
                    tile_key=t_key,
                    epoch=ep,
                    payload={"content_hash": c_hash, "current_epoch": current},
                    timestamp=ts,
                )
                return False
            existing = self._fanout_cache.get((s_id, t_key))
            if existing is not None and ep < existing.epoch:
                self._stale_epoch_drops += 1
                self._replay_debugger.record(
                    "fanout_write_stale_dropped",
                    surface_id=s_id,
                    tile_key=t_key,
                    epoch=ep,
                    payload={"content_hash": c_hash, "current_epoch": existing.epoch},
                    timestamp=ts,
                )
                return False
            self._fanout_cache[(s_id, t_key)] = _CachedFanoutSlot(
                epoch=ep,
                content_hash=c_hash,
                value=value,
                timestamp=ts,
            )
            self._replay_debugger.record(
                "fanout_write_accepted",
                surface_id=s_id,
                tile_key=t_key,
                epoch=ep,
                payload={"content_hash": c_hash},
                timestamp=ts,
            )
            return True

    def resolve_and_fanout(
        self,
        digest: FrameTileDigest,
        compute: Callable[[], Any],
        *,
        expected_epoch: int | None = None,
    ) -> CoherenceFanoutResult:
        """Resolve a frame/tile via dedup broker and fan out to subscribed seats.

        If ``expected_epoch`` is older than the current coherence epoch for the
        tile/surface, the request is fenced and dropped without calling
        ``compute``.
        """
        if not isinstance(digest, FrameTileDigest):
            raise TypeError(f"digest must be a FrameTileDigest, got {type(digest).__name__}")
        if not callable(compute):
            raise TypeError("compute must be callable")
        if expected_epoch is not None:
            _validate_non_negative_int("expected_epoch", expected_epoch)

        t_start = time.perf_counter()
        with self._lock:
            self._fanout_requests += 1
            captured_epoch = self._current_epoch_locked(digest.surface_id, digest.tile_key)
            subscribed = tuple(sorted(self._surface_subscribers.get(digest.surface_id, ())))
            if expected_epoch is not None and expected_epoch < captured_epoch:
                self._stale_epoch_drops += 1
                elapsed_ms = (time.perf_counter() - t_start) * 1000.0
                ts = self._now(digest.timestamp)
                self._replay_debugger.record(
                    "fanout_stale_dropped",
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    seat_id=digest.seat_id,
                    epoch=captured_epoch,
                    payload={
                        "stage": "pre_check",
                        "expected_epoch": expected_epoch,
                        "current_epoch": captured_epoch,
                        "content_hash": digest.content_hash,
                        "jev_model": self._jev_model,
                    },
                    timestamp=ts,
                )
                stale_receipt = DedupReceipt(
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    content_hash=digest.content_hash,
                    provenance="invalidated",
                    generation=captured_epoch,
                    leader_id="fenced",
                    follower_id=digest.seat_id,
                    seat_id=digest.seat_id,
                    avoided_hosted_jev_calls=0,
                    estimated_latency_saved_ms=0.0,
                    estimated_cost_saved_usd=0.0,
                    jev_model=self._jev_model,
                    timestamp=ts,
                )
                stale_decision = DedupDecision(
                    value=None,
                    receipt=stale_receipt,
                    cached=False,
                    coalesced=False,
                )
                fanout_receipt = CoherenceFanoutReceipt(
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    content_hash=digest.content_hash,
                    epoch=captured_epoch,
                    leader_seat_id=digest.seat_id,
                    subscribed_seats=subscribed,
                    fanout_hit_seats=(),
                    fanout_hits=0,
                    fanout_misses=0,
                    stale_dropped=True,
                    avoided_hosted_jev_calls=0,
                    estimated_latency_saved_ms=0.0,
                    estimated_cost_saved_usd=0.0,
                    fanout_elapsed_ms=elapsed_ms,
                    jev_model=self._jev_model,
                    timestamp=ts,
                )
                return CoherenceFanoutResult(
                    decision=stale_decision,
                    value=None,
                    epoch=captured_epoch,
                    fanout_receipt=fanout_receipt,
                )

        decision = self._dedup_broker.resolve(digest, compute)

        with self._lock:
            post_epoch = self._current_epoch_locked(digest.surface_id, digest.tile_key)
            subscribed = tuple(sorted(self._surface_subscribers.get(digest.surface_id, ())))
            ts = self._now(digest.timestamp)

            if post_epoch != captured_epoch:
                self._stale_epoch_drops += 1
                elapsed_ms = (time.perf_counter() - t_start) * 1000.0
                self._replay_debugger.record(
                    "fanout_stale_dropped",
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    seat_id=digest.seat_id,
                    epoch=post_epoch,
                    payload={
                        "stage": "post_epoch_race",
                        "captured_epoch": captured_epoch,
                        "post_epoch": post_epoch,
                        "content_hash": digest.content_hash,
                        "jev_model": self._jev_model,
                    },
                    timestamp=ts,
                )
                fanout_receipt = CoherenceFanoutReceipt(
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    content_hash=digest.content_hash,
                    epoch=post_epoch,
                    leader_seat_id=digest.seat_id,
                    subscribed_seats=subscribed,
                    fanout_hit_seats=(),
                    fanout_hits=0,
                    fanout_misses=0,
                    stale_dropped=True,
                    avoided_hosted_jev_calls=0,
                    estimated_latency_saved_ms=0.0,
                    estimated_cost_saved_usd=0.0,
                    fanout_elapsed_ms=elapsed_ms,
                    jev_model=self._jev_model,
                    timestamp=ts,
                )
                return CoherenceFanoutResult(
                    decision=decision,
                    value=None,
                    epoch=post_epoch,
                    fanout_receipt=fanout_receipt,
                )

            self._fanout_cache[(digest.surface_id, digest.tile_key)] = _CachedFanoutSlot(
                epoch=captured_epoch,
                content_hash=digest.content_hash,
                value=decision.value,
                timestamp=ts,
            )

            if decision.cached or decision.coalesced:
                hit_seats = subscribed if subscribed else (
                    (digest.seat_id,) if digest.seat_id else ()
                )
                fanout_hits = len(hit_seats)
                fanout_misses = 0
                avoided_calls = fanout_hits
            else:
                if digest.seat_id and digest.seat_id in subscribed:
                    hit_seats = tuple(seat for seat in subscribed if seat != digest.seat_id)
                else:
                    hit_seats = subscribed
                fanout_hits = len(hit_seats)
                fanout_misses = 1
                avoided_calls = fanout_hits

            lat_saved = self._estimated_call_latency_ms * avoided_calls
            cost_saved = self._estimated_call_cost_usd * avoided_calls

            self._fanout_hits += fanout_hits
            self._fanout_misses += fanout_misses
            self._avoided_hosted_jev_calls += avoided_calls
            self._estimated_latency_saved_ms += lat_saved
            self._estimated_cost_saved_usd += cost_saved
            self._replay_debugger.record(
                "fanout_resolved",
                surface_id=digest.surface_id,
                tile_key=digest.tile_key,
                seat_id=digest.seat_id,
                epoch=captured_epoch,
                payload={
                    "content_hash": digest.content_hash,
                    "cached": decision.cached,
                    "coalesced": decision.coalesced,
                    "fanout_hits": fanout_hits,
                    "fanout_misses": fanout_misses,
                    "avoided_hosted_jev_calls": avoided_calls,
                    "jev_model": self._jev_model,
                },
                timestamp=ts,
            )

            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            fanout_receipt = CoherenceFanoutReceipt(
                surface_id=digest.surface_id,
                tile_key=digest.tile_key,
                content_hash=digest.content_hash,
                epoch=captured_epoch,
                leader_seat_id=digest.seat_id,
                subscribed_seats=subscribed,
                fanout_hit_seats=hit_seats,
                fanout_hits=fanout_hits,
                fanout_misses=fanout_misses,
                stale_dropped=False,
                avoided_hosted_jev_calls=avoided_calls,
                estimated_latency_saved_ms=lat_saved,
                estimated_cost_saved_usd=cost_saved,
                fanout_elapsed_ms=elapsed_ms,
                jev_model=self._jev_model,
                timestamp=ts,
            )
            return CoherenceFanoutResult(
                decision=decision,
                value=decision.value,
                epoch=captured_epoch,
                fanout_receipt=fanout_receipt,
            )

    def invalidate_tile(
        self,
        surface_id: str,
        tile_key: str,
        *,
        reason: str = "dirty_tile",
    ) -> DirtyTileEvent:
        """Invalidate a single tile, bump its coherence epoch, and notify subscribers."""
        s_id = _validate_non_empty_str("surface_id", surface_id)
        t_key = _validate_non_empty_str("tile_key", tile_key)
        clean_reason = _validate_non_empty_str("reason", reason)
        with self._lock:
            next_epoch = self._current_epoch_locked(s_id, t_key) + 1
            self._tile_epochs[(s_id, t_key)] = next_epoch
            self._fanout_cache.pop((s_id, t_key), None)
            self._dedup_broker.invalidate_tile(s_id, t_key)
            self._coherence_invalidations += 1
            notified = tuple(sorted(self._surface_subscribers.get(s_id, ())))
            event = DirtyTileEvent(
                surface_id=s_id,
                tile_key=t_key,
                epoch=next_epoch,
                reason=clean_reason,
                notified_seats=notified,
                timestamp=self._now(),
            )
            for seat in notified:
                self._seat_dirty_queues.setdefault(seat, deque()).append(event)
            self._dirty_tile_events_emitted += 1
            self._replay_debugger.record(
                "tile_invalidated",
                surface_id=s_id,
                tile_key=t_key,
                epoch=next_epoch,
                payload={"reason": clean_reason, "notified_seats": list(notified)},
                timestamp=event.timestamp,
            )
            return event

    def invalidate_surface(
        self,
        surface_id: str,
        *,
        reason: str = "surface_invalidated",
    ) -> DirtyTileEvent:
        """Invalidate all tiles for a surface, bump its epoch, and notify subscribers."""
        s_id = _validate_non_empty_str("surface_id", surface_id)
        clean_reason = _validate_non_empty_str("reason", reason)
        with self._lock:
            next_epoch = self._surface_epochs.get(s_id, 0) + 1
            for (cached_surface, _), tile_epoch in self._tile_epochs.items():
                if cached_surface == s_id and tile_epoch >= next_epoch:
                    next_epoch = tile_epoch + 1
            self._surface_epochs[s_id] = next_epoch
            for key in [k for k in self._fanout_cache if k[0] == s_id]:
                self._fanout_cache.pop(key, None)
            self._dedup_broker.invalidate_surface(s_id)
            self._coherence_invalidations += 1
            notified = tuple(sorted(self._surface_subscribers.get(s_id, ())))
            event = DirtyTileEvent(
                surface_id=s_id,
                tile_key=None,
                epoch=next_epoch,
                reason=clean_reason,
                notified_seats=notified,
                timestamp=self._now(),
            )
            for seat in notified:
                self._seat_dirty_queues.setdefault(seat, deque()).append(event)
            self._dirty_tile_events_emitted += 1
            self._replay_debugger.record(
                "surface_invalidated",
                surface_id=s_id,
                tile_key=None,
                epoch=next_epoch,
                payload={"reason": clean_reason, "notified_seats": list(notified)},
                timestamp=event.timestamp,
            )
            return event

    def peek_dirty_events(self, seat_id: str) -> tuple[DirtyTileEvent, ...]:
        """Return pending dirty-tile events for ``seat_id`` without draining."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        with self._lock:
            queue = self._seat_dirty_queues.get(seat)
            return tuple(queue) if queue else ()

    def drain_dirty_events(self, seat_id: str) -> tuple[DirtyTileEvent, ...]:
        """Drain and return all pending dirty-tile events for ``seat_id``."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        with self._lock:
            queue = self._seat_dirty_queues.get(seat)
            if not queue:
                return ()
            events = tuple(queue)
            queue.clear()
            return events

    def snapshot(self) -> CoherenceSnapshot:
        """Return a thread-safe aggregate snapshot of coherence metrics."""
        dedup_snap: BrokerSavingsSnapshot = self._dedup_broker.snapshot()
        with self._lock:
            active_subs = sum(len(seats) for seats in self._surface_subscribers.values())
            return CoherenceSnapshot(
                fanout_requests=self._fanout_requests,
                fanout_hits=self._fanout_hits,
                fanout_misses=self._fanout_misses,
                avoided_hosted_jev_calls=self._avoided_hosted_jev_calls,
                estimated_latency_saved_ms=self._estimated_latency_saved_ms,
                estimated_cost_saved_usd=self._estimated_cost_saved_usd,
                coherence_invalidations=self._coherence_invalidations,
                dirty_tile_events_emitted=self._dirty_tile_events_emitted,
                stale_epoch_drops=self._stale_epoch_drops,
                active_surface_subscriptions=active_subs,
                active_seat_count=len(self._seat_surfaces),
                active_group_count=len(self._group_seats),
                jev_model=self._jev_model,
                dedup_snapshot=dedup_snap.to_dict(),
            )
