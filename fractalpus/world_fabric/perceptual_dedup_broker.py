"""Cross-seat perceptual frame/tile deduplication broker.

Pure Python 3.10+ stdlib implementation with ``threading.Lock`` and per-key
``threading.Event`` single-flight coalescing. Collapses redundant perceptual
frame/tile requests across seats onto a single in-flight leader or cached
result, enforces TTL expiration and generation fencing against stale leader
writes, and emits honest provenance and savings receipts referencing avoided
redundant hosted ``jev-1.16.0`` calls.

No invented concurrency caps are enforced: all in-flight and cached entries
are governed by TTL freshness, explicit invalidation, and optional memory-budget
eviction.
"""

from __future__ import annotations

import dataclasses
import math
import sys
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any, Literal, TypeVar

DEFAULT_HOSTED_JEV_MODEL = "jev-1.16.0"
DEFAULT_TILE_TTL_S = 2.0

DedupProvenance = Literal[
    "fresh_miss",
    "cached_hit",
    "coalesced_follower",
    "expired_recompute",
    "invalidated",
]

_T = TypeVar("_T")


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


def _estimate_value_bytes(value: Any) -> int:
    """Best-effort memory estimate for budget-based cache eviction."""
    try:
        if isinstance(value, (bytes, bytearray, memoryview)):
            return max(1, len(value))
        if isinstance(value, str):
            return max(1, len(value.encode("utf-8")))
        return max(64, sys.getsizeof(value))
    except (TypeError, UnicodeEncodeError):
        return 64


@dataclasses.dataclass(frozen=True)
class FrameTileDigest:
    """Input descriptor for a perceptual frame or tile lookup."""

    surface_id: str
    tile_key: str
    content_hash: str
    seat_id: str | None = None
    rect: tuple[int, int, int, int] | None = None
    timestamp: float | None = None
    ttl_s: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "surface_id", _validate_non_empty_str("surface_id", self.surface_id))
        object.__setattr__(self, "tile_key", _validate_non_empty_str("tile_key", self.tile_key))
        object.__setattr__(
            self, "content_hash", _validate_non_empty_str("content_hash", self.content_hash)
        )
        if self.seat_id is not None:
            object.__setattr__(self, "seat_id", _validate_non_empty_str("seat_id", self.seat_id))
        if self.rect is not None and (
            not isinstance(self.rect, tuple)
            or len(self.rect) != 4
            or any(isinstance(v, bool) or not isinstance(v, int) for v in self.rect)
        ):
            raise ValueError("rect must be a 4-tuple of ints (x, y, w, h)")
        if self.timestamp is not None:
            object.__setattr__(
                self, "timestamp", _validate_non_negative_float("timestamp", self.timestamp)
            )
        if self.ttl_s is not None:
            object.__setattr__(self, "ttl_s", _validate_non_negative_float("ttl_s", self.ttl_s))

    @property
    def slot_key(self) -> tuple[str, str]:
        return (self.surface_id, self.tile_key)


@dataclasses.dataclass(frozen=True)
class DedupReceipt:
    """Honest provenance and hosted-Jev savings receipt for a single resolution."""

    surface_id: str
    tile_key: str
    content_hash: str
    provenance: DedupProvenance
    generation: int
    leader_id: str
    follower_id: str | None
    seat_id: str | None
    avoided_hosted_jev_calls: int
    estimated_latency_saved_ms: float
    estimated_cost_saved_usd: float
    jev_model: str
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class DedupDecision:
    """Result returned by ``PerceptualDedupBroker.resolve``."""

    value: Any
    receipt: DedupReceipt
    cached: bool
    coalesced: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "value": self.value,
            "receipt": self.receipt.to_dict(),
            "cached": self.cached,
            "coalesced": self.coalesced,
        }


@dataclasses.dataclass(frozen=True)
class BrokerSavingsSnapshot:
    """Thread-safe aggregate snapshot of dedup decisions and avoided hosted calls."""

    total_requests: int
    fresh_misses: int
    cached_hits: int
    coalesced_followers: int
    expired_recomputes: int
    invalidated_entries: int
    stale_leader_drops: int
    evicted_entries: int
    active_entries: int
    active_in_flight: int
    avoided_hosted_jev_calls: int
    estimated_latency_saved_ms: float
    estimated_cost_saved_usd: float
    jev_model: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass
class _CacheEntry:
    surface_id: str
    tile_key: str
    content_hash: str
    generation: int
    leader_id: str
    value: Any
    created_at: float
    expires_at: float
    last_access: float
    estimated_bytes: int
    rect: tuple[int, int, int, int] | None = None


@dataclasses.dataclass
class _InFlightSlot:
    surface_id: str
    tile_key: str
    content_hash: str
    generation: int
    leader_id: str
    event: threading.Event = dataclasses.field(default_factory=threading.Event)
    value: Any = None
    error: BaseException | None = None
    resolved: bool = False


class PerceptualDedupBroker:
    """Thread-safe cross-seat perceptual frame/tile deduplication broker.

    Collapses redundant frame/tile evaluations across seats using TTL caching
    and single-flight coalescing. Tracks avoided redundant hosted
    ``jev-1.16.0`` calls honestly — never claiming local or zero-cost Jev
    execution.
    """

    def __init__(
        self,
        *,
        default_ttl_s: float = DEFAULT_TILE_TTL_S,
        estimated_call_latency_ms: float = 0.0,
        estimated_call_cost_usd: float = 0.0,
        jev_model: str = DEFAULT_HOSTED_JEV_MODEL,
        clock: Callable[[], float] = time.monotonic,
        memory_budget_bytes: int | None = None,
    ) -> None:
        self._default_ttl_s = _validate_non_negative_float("default_ttl_s", default_ttl_s)
        self._estimated_call_latency_ms = _validate_non_negative_float(
            "estimated_call_latency_ms", estimated_call_latency_ms
        )
        self._estimated_call_cost_usd = _validate_non_negative_float(
            "estimated_call_cost_usd", estimated_call_cost_usd
        )
        self._jev_model = _validate_non_empty_str("jev_model", jev_model)
        self._clock = clock
        if memory_budget_bytes is not None:
            if isinstance(memory_budget_bytes, bool) or not isinstance(memory_budget_bytes, int):
                raise TypeError("memory_budget_bytes must be a non-negative int or None")
            if memory_budget_bytes < 0:
                raise ValueError("memory_budget_bytes must be non-negative")
        self._memory_budget_bytes = memory_budget_bytes

        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()
        self._in_flight: dict[tuple[str, str, str, int], _InFlightSlot] = {}
        self._tile_generations: dict[tuple[str, str], int] = {}
        self._surface_generations: dict[str, int] = {}
        self._cached_bytes = 0

        self._total_requests = 0
        self._fresh_misses = 0
        self._cached_hits = 0
        self._coalesced_followers = 0
        self._expired_recomputes = 0
        self._invalidated_entries = 0
        self._stale_leader_drops = 0
        self._evicted_entries = 0
        self._avoided_hosted_jev_calls = 0
        self._estimated_latency_saved_ms = 0.0
        self._estimated_cost_saved_usd = 0.0
        self._coherence_broker: Any = None
        self._occlusion_bus: Any = None
        self._occlusion_subscription_id: str | None = None
        self._occlusion_seat_id: str = "default"

    @property
    def jev_model(self) -> str:
        return self._jev_model

    @property
    def coherence_broker(self) -> Any:
        """Return the attached multi-seat coherence broker, if any."""
        return self._coherence_broker

    @property
    def occlusion_bus(self) -> Any:
        """Return the attached cross-seat occlusion invalidation bus, if any."""
        return self._occlusion_bus

    def attach_occlusion_bus(self, bus: Any, *, seat_id: str = "default") -> Any:
        """Attach an :class:`OcclusionInvalidationBus` and subscribe this broker."""
        from fractalpus.world_fabric.occlusion_invalidation_bus import (
            InvalidationReceipt,
            OcclusionEvent,
        )

        normalized_seat = _validate_non_empty_str("seat_id", seat_id)
        if self._occlusion_bus is not None and self._occlusion_subscription_id is not None:
            self._occlusion_bus.unsubscribe(self._occlusion_subscription_id)

        def _handle_occlusion(event: OcclusionEvent) -> InvalidationReceipt:
            whole_surface = not event.occluded_rects
            if whole_surface:
                invalidated_keys = self._invalidate_surface_keys(event.target_surface_id)
            else:
                invalidated_keys = self.invalidate_region(
                    event.target_surface_id, event.occluded_rects
                )
            with self._lock:
                kept_warm = len(self._cache)
            return InvalidationReceipt(
                event_id=event.event_id,
                sequence=event.sequence,
                subscriber_seat_id=normalized_seat,
                surface_id=event.target_surface_id,
                invalidated_tile_keys=tuple(invalidated_keys),
                invalidated_count=len(invalidated_keys),
                kept_warm_count=kept_warm,
                whole_surface=whole_surface,
                timestamp=float(self._clock()),
            )

        sub_id = bus.subscribe(normalized_seat, _handle_occlusion)
        self._occlusion_bus = bus
        self._occlusion_subscription_id = sub_id
        self._occlusion_seat_id = normalized_seat
        return bus

    def create_occlusion_bus(self, *, seat_id: str = "default", **kwargs: Any) -> Any:
        """Create, attach, and return an :class:`OcclusionInvalidationBus`."""
        from fractalpus.world_fabric.occlusion_invalidation_bus import (
            OcclusionInvalidationBus,
        )

        bus = OcclusionInvalidationBus(**kwargs)
        return self.attach_occlusion_bus(bus, seat_id=seat_id)

    def detach_occlusion_bus(self) -> None:
        """Detach and unsubscribe from the current occlusion invalidation bus."""
        if self._occlusion_bus is not None and self._occlusion_subscription_id is not None:
            self._occlusion_bus.unsubscribe(self._occlusion_subscription_id)
        self._occlusion_bus = None
        self._occlusion_subscription_id = None

    def attach_coherence_broker(self, broker: Any) -> Any:
        """Attach an existing multi-seat coherence broker to this dedup broker."""
        self._coherence_broker = broker
        return broker

    def create_coherence_broker(self, **kwargs: Any) -> Any:
        """Create, attach, and return a :class:`MultiSeatCoherenceBroker`."""
        from fractalpus.world_fabric.multi_seat_coherence_broker import (
            MultiSeatCoherenceBroker,
        )

        kwargs.setdefault("estimated_call_latency_ms", self._estimated_call_latency_ms)
        kwargs.setdefault("estimated_call_cost_usd", self._estimated_call_cost_usd)
        kwargs.setdefault("jev_model", self._jev_model)
        kwargs.setdefault("clock", self._clock)
        broker = MultiSeatCoherenceBroker(self, **kwargs)
        self._coherence_broker = broker
        return broker

    def resolve_with_coherence(
        self,
        digest: FrameTileDigest,
        compute: Callable[[], _T],
        *,
        expected_epoch: int | None = None,
    ) -> Any:
        """Resolve a digest through the attached coherence broker."""
        if self._coherence_broker is None:
            raise RuntimeError(
                "No coherence broker attached; call attach_coherence_broker() "
                "or create_coherence_broker() first."
            )
        return self._coherence_broker.resolve_and_fanout(
            digest,
            compute,
            expected_epoch=expected_epoch,
        )

    def _current_generation_locked(self, surface_id: str, tile_key: str) -> int:
        slot_key = (surface_id, tile_key)
        surface_gen = self._surface_generations.get(surface_id, 0)
        tile_gen = self._tile_generations.get(slot_key, 0)
        return max(surface_gen, tile_gen)

    def _now(self, digest: FrameTileDigest) -> float:
        if digest.timestamp is not None:
            return digest.timestamp
        return float(self._clock())

    def _remove_entry_locked(self, slot_key: tuple[str, str]) -> _CacheEntry | None:
        entry = self._cache.pop(slot_key, None)
        if entry is not None:
            self._cached_bytes = max(0, self._cached_bytes - entry.estimated_bytes)
        return entry

    def _evict_expired_locked(self, now: float) -> int:
        expired_keys = [
            key for key, entry in self._cache.items() if entry.expires_at <= now
        ]
        for key in expired_keys:
            self._remove_entry_locked(key)
        self._evicted_entries += len(expired_keys)
        return len(expired_keys)

    def _evict_to_budget_locked(self, budget_bytes: int) -> int:
        evicted = 0
        while self._cache and self._cached_bytes > budget_bytes:
            oldest_key = next(iter(self._cache))
            self._remove_entry_locked(oldest_key)
            evicted += 1
        self._evicted_entries += evicted
        return evicted

    def _make_receipt(
        self,
        *,
        digest: FrameTileDigest,
        provenance: DedupProvenance,
        generation: int,
        leader_id: str,
        follower_id: str | None,
        avoided_calls: int,
        timestamp: float,
    ) -> DedupReceipt:
        lat_saved = self._estimated_call_latency_ms * avoided_calls
        cost_saved = self._estimated_call_cost_usd * avoided_calls
        return DedupReceipt(
            surface_id=digest.surface_id,
            tile_key=digest.tile_key,
            content_hash=digest.content_hash,
            provenance=provenance,
            generation=generation,
            leader_id=leader_id,
            follower_id=follower_id,
            seat_id=digest.seat_id,
            avoided_hosted_jev_calls=avoided_calls,
            estimated_latency_saved_ms=lat_saved,
            estimated_cost_saved_usd=cost_saved,
            jev_model=self._jev_model,
            timestamp=timestamp,
        )

    def resolve(
        self,
        digest: FrameTileDigest,
        compute: Callable[[], _T],
    ) -> DedupDecision:
        """Resolve a perceptual frame/tile digest with caching and single-flight coalescing."""
        if not isinstance(digest, FrameTileDigest):
            raise TypeError(f"digest must be a FrameTileDigest, got {type(digest).__name__}")
        if not callable(compute):
            raise TypeError("compute must be callable")

        now = self._now(digest)
        ttl_s = self._default_ttl_s if digest.ttl_s is None else digest.ttl_s
        slot_key = digest.slot_key

        is_leader = False
        flight: _InFlightSlot | None = None
        flight_key: tuple[str, str, str, int] | None = None
        expired_prior = False
        leader_id = ""
        captured_gen = 0

        with self._lock:
            self._total_requests += 1
            captured_gen = self._current_generation_locked(digest.surface_id, digest.tile_key)

            entry = self._cache.get(slot_key)
            if entry is not None:
                if entry.generation < captured_gen:
                    self._remove_entry_locked(slot_key)
                elif entry.content_hash == digest.content_hash:
                    if entry.expires_at > now:
                        entry.last_access = now
                        self._cache.move_to_end(slot_key)
                        self._cached_hits += 1
                        self._avoided_hosted_jev_calls += 1
                        self._estimated_latency_saved_ms += self._estimated_call_latency_ms
                        self._estimated_cost_saved_usd += self._estimated_call_cost_usd
                        receipt = self._make_receipt(
                            digest=digest,
                            provenance="cached_hit",
                            generation=entry.generation,
                            leader_id=entry.leader_id,
                            follower_id=digest.seat_id or uuid.uuid4().hex[:12],
                            avoided_calls=1,
                            timestamp=now,
                        )
                        return DedupDecision(
                            value=entry.value,
                            receipt=receipt,
                            cached=True,
                            coalesced=False,
                        )
                    self._remove_entry_locked(slot_key)
                    expired_prior = True
                else:
                    self._remove_entry_locked(slot_key)

            flight_key = (
                digest.surface_id,
                digest.tile_key,
                digest.content_hash,
                captured_gen,
            )
            existing_flight = self._in_flight.get(flight_key)
            if existing_flight is not None:
                flight = existing_flight
            else:
                leader_id = uuid.uuid4().hex[:12]
                flight = _InFlightSlot(
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    content_hash=digest.content_hash,
                    generation=captured_gen,
                    leader_id=leader_id,
                )
                self._in_flight[flight_key] = flight
                is_leader = True

        if not is_leader:
            assert flight is not None
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            with self._lock:
                self._coalesced_followers += 1
                self._avoided_hosted_jev_calls += 1
                self._estimated_latency_saved_ms += self._estimated_call_latency_ms
                self._estimated_cost_saved_usd += self._estimated_call_cost_usd
            receipt = self._make_receipt(
                digest=digest,
                provenance="coalesced_follower",
                generation=flight.generation,
                leader_id=flight.leader_id,
                follower_id=digest.seat_id or uuid.uuid4().hex[:12],
                avoided_calls=1,
                timestamp=self._now(digest),
            )
            return DedupDecision(
                value=flight.value,
                receipt=receipt,
                cached=False,
                coalesced=True,
            )

        assert flight is not None and flight_key is not None
        try:
            value = compute()
        except BaseException as exc:
            with self._lock:
                flight.error = exc
                self._in_flight.pop(flight_key, None)
                flight.event.set()
            raise

        completed_at = self._now(digest)
        with self._lock:
            current_gen = self._current_generation_locked(digest.surface_id, digest.tile_key)
            flight.value = value
            flight.resolved = True
            self._in_flight.pop(flight_key, None)

            if current_gen != captured_gen:
                self._stale_leader_drops += 1
                provenance: DedupProvenance = "invalidated"
            else:
                if expired_prior:
                    self._expired_recomputes += 1
                    provenance = "expired_recompute"
                else:
                    self._fresh_misses += 1
                    provenance = "fresh_miss"

                est_bytes = _estimate_value_bytes(value)
                new_entry = _CacheEntry(
                    surface_id=digest.surface_id,
                    tile_key=digest.tile_key,
                    content_hash=digest.content_hash,
                    generation=captured_gen,
                    leader_id=leader_id,
                    value=value,
                    created_at=completed_at,
                    expires_at=completed_at + ttl_s,
                    last_access=completed_at,
                    estimated_bytes=est_bytes,
                    rect=digest.rect,
                )
                prior = self._remove_entry_locked(slot_key)
                del prior
                self._cache[slot_key] = new_entry
                self._cache.move_to_end(slot_key)
                self._cached_bytes += est_bytes

                self._evict_expired_locked(completed_at)
                if self._memory_budget_bytes is not None:
                    self._evict_to_budget_locked(self._memory_budget_bytes)

            flight.event.set()

        receipt = self._make_receipt(
            digest=digest,
            provenance=provenance,
            generation=captured_gen,
            leader_id=leader_id,
            follower_id=None,
            avoided_calls=0,
            timestamp=completed_at,
        )
        return DedupDecision(
            value=value,
            receipt=receipt,
            cached=False,
            coalesced=False,
        )

    def invalidate_tile(self, surface_id: str, tile_key: str) -> int:
        """Invalidate a single tile and fence any in-flight leader for it."""
        s_id = _validate_non_empty_str("surface_id", surface_id)
        t_key = _validate_non_empty_str("tile_key", tile_key)
        slot_key = (s_id, t_key)
        with self._lock:
            next_gen = self._current_generation_locked(s_id, t_key) + 1
            self._tile_generations[slot_key] = next_gen
            removed = self._remove_entry_locked(slot_key)
            if removed is not None:
                self._invalidated_entries += 1
                return 1
            return 0

    def _invalidate_surface_keys(self, surface_id: str) -> list[str]:
        """Invalidate all tiles for a surface and return their tile keys."""
        s_id = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            next_surface_gen = self._surface_generations.get(s_id, 0) + 1
            for (cached_surface, _), tile_gen in self._tile_generations.items():
                if cached_surface == s_id and tile_gen >= next_surface_gen:
                    next_surface_gen = tile_gen + 1
            self._surface_generations[s_id] = next_surface_gen

            matching_keys = [key for key in self._cache if key[0] == s_id]
            for key in matching_keys:
                self._remove_entry_locked(key)
            self._invalidated_entries += len(matching_keys)
            return [key[1] for key in matching_keys]

    def invalidate_surface(self, surface_id: str) -> int:
        """Invalidate all tiles for a surface and fence any in-flight leaders on it."""
        return len(self._invalidate_surface_keys(surface_id))

    def invalidate_region(
        self,
        surface_id: str,
        rects: Sequence[tuple[int, int, int, int]],
    ) -> list[str]:
        """Invalidate only cached tiles on ``surface_id`` intersecting ``rects``.

        Tiles with ``rect=None`` are conservatively invalidated. Unaffected
        tiles remain warm in cache. In-flight leaders for affected tiles are
        fenced by bumping each tile's generation counter.
        """
        from fractalpus.world_fabric.occlusion_invalidation_bus import (
            rects_intersect,
            validate_rect,
        )

        s_id = _validate_non_empty_str("surface_id", surface_id)
        validated_rects = tuple(validate_rect(r, name="rect") for r in rects)
        if not validated_rects:
            return self._invalidate_surface_keys(s_id)

        invalidated_keys: list[str] = []
        with self._lock:
            matching_keys = [
                key
                for key, entry in self._cache.items()
                if key[0] == s_id
                and (
                    entry.rect is None
                    or any(rects_intersect(entry.rect, occ) for occ in validated_rects)
                )
            ]
            for key in matching_keys:
                next_gen = self._current_generation_locked(key[0], key[1]) + 1
                self._tile_generations[key] = next_gen
                self._remove_entry_locked(key)
                self._invalidated_entries += 1
                invalidated_keys.append(key[1])
        return invalidated_keys

    def evict_expired(self, *, now: float | None = None) -> int:
        """Evict all entries whose TTL has elapsed at ``now``."""
        ts = float(self._clock()) if now is None else _validate_non_negative_float("now", now)
        with self._lock:
            return self._evict_expired_locked(ts)

    def evict_to_budget(self, budget_bytes: int) -> int:
        """Evict least-recently-used entries until cached bytes <= ``budget_bytes``."""
        if isinstance(budget_bytes, bool) or not isinstance(budget_bytes, int):
            raise TypeError("budget_bytes must be a non-negative int")
        if budget_bytes < 0:
            raise ValueError("budget_bytes must be non-negative")
        with self._lock:
            return self._evict_to_budget_locked(budget_bytes)

    def snapshot(self) -> BrokerSavingsSnapshot:
        """Return a thread-safe snapshot of broker counters and avoided hosted-Jev savings."""
        with self._lock:
            return BrokerSavingsSnapshot(
                total_requests=self._total_requests,
                fresh_misses=self._fresh_misses,
                cached_hits=self._cached_hits,
                coalesced_followers=self._coalesced_followers,
                expired_recomputes=self._expired_recomputes,
                invalidated_entries=self._invalidated_entries,
                stale_leader_drops=self._stale_leader_drops,
                evicted_entries=self._evicted_entries,
                active_entries=len(self._cache),
                active_in_flight=len(self._in_flight),
                avoided_hosted_jev_calls=self._avoided_hosted_jev_calls,
                estimated_latency_saved_ms=self._estimated_latency_saved_ms,
                estimated_cost_saved_usd=self._estimated_cost_saved_usd,
                jev_model=self._jev_model,
            )
