"""Hosted ``jev-1.16.0`` visual grounding fanout cache with single-flight coalescing.

Shares verified read-only bounding-box groundings across concurrent seats by
composing ``SharedGroundingCache``, ``ReadShareLedger``, and
``freshness_decay.build_hosted_jev_receipt``.

Invariants:
- **Hosted-Jev honesty:** Every miss/refresh emits a SHA-256-sealed
  ``HostedJevPerceptionReceipt`` with ``execution_mode="hosted_api"`` and
  ``model_slug="jev-1.16.0"`` (``is_local=False``).
- **Single-flight coalescing:** Concurrent cold seats requesting the same
  ``(surface_id, query_key, frame_version)`` share one in-flight hosted
  ``jev-1.16.0`` call instead of triggering a thundering herd.
- **Canon Law 1:** Strictly read-only visual grounding; zero click or input
  synthesis.
- **Zero invented caps:** No artificial seat, worker, or entry-count caps.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fractalpus.world_fabric.cross_seat_grounding_router import (
    CrossSeatGroundingRouter,
)
from fractalpus.world_fabric.freshness_decay import (
    MODEL_SLUG_JEV_1_16_0,
    FreshnessSignals,
    HostedJevPerceptionReceipt,
    build_hosted_jev_receipt,
)
from fractalpus.world_fabric.read_share_metrics import ReadShareLedger
from fractalpus.world_fabric.shared_grounding_cache import SharedGroundingCache

__all__ = [
    "FanoutGroundingResult",
    "JevGroundingFanoutCache",
    "JevGroundingFanoutMetrics",
    "JevGroundingResponse",
]

# Resolver signature: (surface_id, query_key, frame_version) -> JevGroundingResponse
JevGroundingResolver = Callable[[str, str, int], "JevGroundingResponse"]


def _validate_non_empty_str(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _validate_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


@dataclass(frozen=True)
class JevGroundingResponse:
    """Verified bounding-box response returned by a hosted ``jev-1.16.0`` call."""

    bbox: tuple[int, int, int, int]
    label: str = ""
    confidence: float = 1.0
    cost_usd: float = 0.002
    request_id: str = ""
    model_slug: str = MODEL_SLUG_JEV_1_16_0
    execution_mode: str = "hosted_api"
    is_local: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FanoutGroundingResult:
    """Result of a fanout cache lookup for a single seat."""

    surface_id: str
    query_key: str
    frame_version: int
    seat_id: str
    bbox: tuple[int, int, int, int]
    label: str
    confidence: float
    hit: bool
    coalesced: bool
    cross_seat_reuse: bool
    populator_seat_id: str
    latency_ms: float
    cost_usd: float
    model: str
    execution_mode: str
    receipt: HostedJevPerceptionReceipt | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result to a JSON-safe dictionary."""
        return {
            "surface_id": self.surface_id,
            "query_key": self.query_key,
            "frame_version": self.frame_version,
            "seat_id": self.seat_id,
            "bbox": list(self.bbox),
            "label": self.label,
            "confidence": self.confidence,
            "hit": self.hit,
            "coalesced": self.coalesced,
            "cross_seat_reuse": self.cross_seat_reuse,
            "populator_seat_id": self.populator_seat_id,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "model": self.model,
            "execution_mode": self.execution_mode,
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }


@dataclass(frozen=True)
class JevGroundingFanoutMetrics:
    """Thread-safe telemetry snapshot for ``JevGroundingFanoutCache``."""

    hits: int
    misses: int
    coalesced_waiters: int
    hosted_jev_calls: int
    hit_rate: float
    cross_seat_reuse_hits: int
    mean_latency_ms: float
    estimated_cost_saved_usd: float
    receipts: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize metrics to a JSON-safe dictionary."""
        return {
            "hits": self.hits,
            "misses": self.misses,
            "coalesced_waiters": self.coalesced_waiters,
            "hosted_jev_calls": self.hosted_jev_calls,
            "hit_rate": self.hit_rate,
            "cross_seat_reuse_hits": self.cross_seat_reuse_hits,
            "mean_latency_ms": self.mean_latency_ms,
            "estimated_cost_saved_usd": self.estimated_cost_saved_usd,
            "receipts": list(self.receipts),
        }


class _InFlightCall:
    """Synchronization barrier for a single-flight hosted ``jev-1.16.0`` call."""

    def __init__(self, populator_seat_id: str) -> None:
        self.populator_seat_id = populator_seat_id
        self.event = threading.Event()
        self.response: JevGroundingResponse | None = None
        self.receipt: HostedJevPerceptionReceipt | None = None
        self.error: BaseException | None = None


class JevGroundingFanoutCache:
    """Thread-safe hosted ``jev-1.16.0`` visual grounding fanout cache.

    Delegates spatial storage, dirty-tile invalidation, freshness decay, and
    read-share attribution to ``SharedGroundingCache`` / ``ReadShareLedger``,
    while adding single-flight coalescing per
    ``(surface_id, query_key, frame_version)`` and explicit hosted-Jev
    provenance receipts on every miss/refresh.
    """

    def __init__(
        self,
        cache: SharedGroundingCache | None = None,
        *,
        ledger: ReadShareLedger | None = None,
        cross_seat_router: CrossSeatGroundingRouter | None = None,
        cold_baseline_cost_usd: float = 0.002,
        cold_baseline_latency_ms: float = 250.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cold_baseline_cost_usd < 0.0:
            raise ValueError(
                f"cold_baseline_cost_usd must be >= 0, got {cold_baseline_cost_usd!r}"
            )
        if cold_baseline_latency_ms < 0.0:
            raise ValueError(
                f"cold_baseline_latency_ms must be >= 0, got {cold_baseline_latency_ms!r}"
            )
        self._cache = (
            cache
            if cache is not None
            else SharedGroundingCache(
                ledger=ledger,
                cold_baseline_latency_ms=cold_baseline_latency_ms,
                cold_baseline_cost_usd=cold_baseline_cost_usd,
                clock=clock,
            )
        )
        self._cross_seat_router = (
            cross_seat_router
            if cross_seat_router is not None
            else CrossSeatGroundingRouter(clock=clock)
        )
        self._cold_baseline_cost_usd = float(cold_baseline_cost_usd)
        self._cold_baseline_latency_ms = float(cold_baseline_latency_ms)
        self._clock = clock

        self._lock = threading.RLock()
        self._inflight: dict[tuple[str, str, int], _InFlightCall] = {}
        self._hits = 0
        self._misses = 0
        self._coalesced_waiters = 0
        self._hosted_jev_calls = 0
        self._cross_seat_reuse_hits = 0
        self._total_latency_ms = 0.0
        self._total_lookups = 0
        self._estimated_cost_saved_usd = 0.0
        self._receipts: list[HostedJevPerceptionReceipt] = []
        self._latest_receipts: dict[tuple[str, str], HostedJevPerceptionReceipt] = {}
        self._stored_versions: dict[tuple[str, str], int] = {}

    @property
    def cache(self) -> SharedGroundingCache:
        """Return the backing ``SharedGroundingCache``."""
        return self._cache

    @property
    def ledger(self) -> ReadShareLedger:
        """Return the backing ``ReadShareLedger``."""
        return self._cache.ledger

    @property
    def cross_seat_router(self) -> CrossSeatGroundingRouter:
        """Return the backing ``CrossSeatGroundingRouter``."""
        return self._cross_seat_router

    def get_or_resolve(
        self,
        surface_id: str,
        query_key: str,
        resolver: JevGroundingResolver,
        *,
        seat_id: str = "seat-0",
        frame_version: int = 0,
        signals: FreshnessSignals | None = None,
        now_ts: float | None = None,
        observation: dict[str, Any] | None = None,
        tile_record: Any | None = None,
    ) -> FanoutGroundingResult:
        """Return a cached grounding box or issue one single-flight hosted Jev call."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        qkey = _validate_non_empty_str("query_key", query_key)
        seat = _validate_non_empty_str("seat_id", seat_id)
        fver = _validate_non_negative_int("frame_version", frame_version)
        t0 = time.perf_counter()

        decision = self._cross_seat_router.route(
            seat_id=seat,
            surface_id=sid,
            query_key=qkey,
            frame_version=fver,
            observation=observation,
            tile_record=tile_record,
        )
        route_sid = decision.logical_surface_id if observation is not None else sid
        flight_key = (route_sid, qkey, fver)

        waiter_flight: _InFlightCall | None = None
        leader_flight: _InFlightCall | None = None

        with self._lock:
            if decision.action == "invalidate_and_refresh":
                self._cache.invalidate_surface(
                    route_sid,
                    reason=decision.invalidated_reason or "cross_seat_invalidation",
                )
                for key in [k for k in self._stored_versions if k[0] == route_sid]:
                    self._stored_versions.pop(key, None)
                    self._latest_receipts.pop(key, None)
                if decision.previous_logical_surface_id is not None:
                    prev_sid = decision.previous_logical_surface_id
                    self._cache.invalidate_surface(
                        prev_sid,
                        reason=decision.invalidated_reason or "surface_recycled",
                    )
                    for key in [k for k in self._stored_versions if k[0] == prev_sid]:
                        self._stored_versions.pop(key, None)
                        self._latest_receipts.pop(key, None)
            else:
                stored_ver = self._stored_versions.get((route_sid, qkey))
                if stored_ver == fver:
                    lookup = self._cache.get(
                        route_sid,
                        qkey,
                        agent_id=seat,
                        signals=signals,
                        now_ts=now_ts,
                        cold_baseline_latency_ms=self._cold_baseline_latency_ms,
                        cold_baseline_cost_usd=self._cold_baseline_cost_usd,
                    )
                    if lookup.hit and lookup.entry is not None:
                        latency_ms = (time.perf_counter() - t0) * 1000.0
                        self._hits += 1
                        self._total_lookups += 1
                        self._total_latency_ms += latency_ms
                        self._estimated_cost_saved_usd += self._cold_baseline_cost_usd
                        if lookup.cross_agent_reuse:
                            self._cross_seat_reuse_hits += 1
                        receipt = self._latest_receipts.get((route_sid, qkey))
                        return FanoutGroundingResult(
                            surface_id=sid,
                            query_key=qkey,
                            frame_version=fver,
                            seat_id=seat,
                            bbox=lookup.entry.bbox,
                            label=lookup.entry.label,
                            confidence=lookup.entry.confidence,
                            hit=True,
                            coalesced=False,
                            cross_seat_reuse=lookup.cross_agent_reuse,
                            populator_seat_id=lookup.populator_agent_id or seat,
                            latency_ms=latency_ms,
                            cost_usd=0.0,
                            model=MODEL_SLUG_JEV_1_16_0,
                            execution_mode="hosted_api",
                            receipt=receipt,
                        )

            existing = self._inflight.get(flight_key)
            if existing is not None:
                waiter_flight = existing
                self._coalesced_waiters += 1
            else:
                leader_flight = _InFlightCall(populator_seat_id=seat)
                self._inflight[flight_key] = leader_flight
                self._misses += 1

        if waiter_flight is not None:
            waiter_flight.event.wait()
            if waiter_flight.error is not None:
                raise waiter_flight.error
            if waiter_flight.response is None or waiter_flight.receipt is None:
                raise RuntimeError(
                    f"Single-flight Jev grounding call for {flight_key!r} produced no result"
                )
            latency_ms = (time.perf_counter() - t0) * 1000.0
            cross_reuse = seat != waiter_flight.populator_seat_id
            with self._lock:
                self._hits += 1
                self._total_lookups += 1
                self._total_latency_ms += latency_ms
                self._estimated_cost_saved_usd += self._cold_baseline_cost_usd
                if cross_reuse:
                    self._cross_seat_reuse_hits += 1
            resp = waiter_flight.response
            return FanoutGroundingResult(
                surface_id=sid,
                query_key=qkey,
                frame_version=fver,
                seat_id=seat,
                bbox=resp.bbox,
                label=resp.label,
                confidence=resp.confidence,
                hit=True,
                coalesced=True,
                cross_seat_reuse=cross_reuse,
                populator_seat_id=waiter_flight.populator_seat_id,
                latency_ms=latency_ms,
                cost_usd=0.0,
                model=resp.model_slug,
                execution_mode=resp.execution_mode,
                receipt=waiter_flight.receipt,
            )

        assert leader_flight is not None
        try:
            call_t0 = time.perf_counter()
            response = resolver(sid, qkey, fver)
            call_latency_ms = (time.perf_counter() - call_t0) * 1000.0
            receipt = build_hosted_jev_receipt(
                tile_key=f"{sid}::{qkey}",
                frame_version=fver,
                latency_ms=call_latency_ms,
                cost_usd=response.cost_usd,
                request_id=response.request_id,
                model_slug=response.model_slug,
                execution_mode=response.execution_mode,
                is_local=response.is_local,
            )
            with self._lock:
                self._cache.put(
                    route_sid,
                    qkey,
                    response.bbox,
                    agent_id=seat,
                    source="jev",
                    label=response.label,
                    confidence=response.confidence,
                    metadata={
                        **dict(response.metadata),
                        "execution_mode": receipt.execution_mode,
                        "model": receipt.model_slug,
                        "receipt_sha256": receipt.receipt_sha256,
                    },
                    now_ts=now_ts,
                )
                self._stored_versions[(route_sid, qkey)] = fver
                self._latest_receipts[(route_sid, qkey)] = receipt
                self._receipts.append(receipt)
                self._hosted_jev_calls += 1
                total_latency_ms = (time.perf_counter() - t0) * 1000.0
                self._total_lookups += 1
                self._total_latency_ms += total_latency_ms
                leader_flight.response = response
                leader_flight.receipt = receipt
            self._cross_seat_router.record_resolved(
                seat_id=seat,
                surface_id=sid,
                query_key=qkey,
                logical_surface_id=route_sid,
                tile_record=tile_record,
                payload={
                    "bbox": list(response.bbox),
                    "label": response.label,
                    "confidence": response.confidence,
                },
                frame_version=fver,
            )
            return FanoutGroundingResult(
                surface_id=sid,
                query_key=qkey,
                frame_version=fver,
                seat_id=seat,
                bbox=response.bbox,
                label=response.label,
                confidence=response.confidence,
                hit=False,
                coalesced=False,
                cross_seat_reuse=False,
                populator_seat_id=seat,
                latency_ms=total_latency_ms,
                cost_usd=response.cost_usd,
                model=receipt.model_slug,
                execution_mode=receipt.execution_mode,
                receipt=receipt,
            )
        except BaseException as exc:
            leader_flight.error = exc
            raise
        finally:
            with self._lock:
                if self._inflight.get(flight_key) is leader_flight:
                    self._inflight.pop(flight_key, None)
            leader_flight.event.set()

    def invalidate_region(
        self,
        surface_id: str,
        x: int,
        y: int,
        width: int,
        height: int,
        *,
        reason: str = "region_mutation",
    ) -> list[str]:
        """Invalidate cached boxes intersecting ``(x, y, width, height)``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            result = self._cache.invalidate_region(
                sid, x, y, width, height, reason=reason
            )
            for bid in result.invalidated_box_ids:
                self._stored_versions.pop((sid, bid), None)
                self._latest_receipts.pop((sid, bid), None)
            if result.invalidated_box_ids:
                self._cross_seat_router.invalidate_region(
                    sid, result.invalidated_box_ids, reason=reason
                )
            return list(result.invalidated_box_ids)

    def invalidate_surface(
        self,
        surface_id: str,
        *,
        reason: str = "surface_reset",
    ) -> int:
        """Invalidate all cached groundings for ``surface_id``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            count = self._cache.invalidate_surface(sid, reason=reason)
            for key in [k for k in self._stored_versions if k[0] == sid]:
                self._stored_versions.pop(key, None)
                self._latest_receipts.pop(key, None)
            self._cross_seat_router.invalidate_surface(sid, reason=reason)
            return count

    def snapshot_metrics(self) -> JevGroundingFanoutMetrics:
        """Return a thread-safe telemetry snapshot."""
        with self._lock:
            total = self._total_lookups
            hit_rate = (self._hits / total) if total > 0 else 0.0
            mean_latency_ms = (self._total_latency_ms / total) if total > 0 else 0.0
            return JevGroundingFanoutMetrics(
                hits=self._hits,
                misses=self._misses,
                coalesced_waiters=self._coalesced_waiters,
                hosted_jev_calls=self._hosted_jev_calls,
                hit_rate=hit_rate,
                cross_seat_reuse_hits=self._cross_seat_reuse_hits,
                mean_latency_ms=mean_latency_ms,
                estimated_cost_saved_usd=self._estimated_cost_saved_usd,
                receipts=tuple(r.to_dict() for r in self._receipts),
            )
