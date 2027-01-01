"""Cross-agent compounding WGC/UIA/Jev shared grounding cache.

Pure Python 3.10+ stdlib implementation that composes three existing
``fractalpus.world_fabric`` primitives without duplicating them:

- ``DirtyTileIndex`` — BLAKE2b tile diffing & inverted spatial box index.
- ``FreshnessPolicy`` — adaptive confidence decay & 3-outcome freshness scoring.
- ``ReadShareLedger`` — multi-agent read-share ROI telemetry & witness receipts.

Thread-safe via ``threading.RLock``. Zero invented entry-count caps: entries
are evicted strictly by dirty-tile invalidation, freshness decay / TTL, or
explicit caller invalidation.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.dirty_tile_index import (
    VALID_SOURCES,
    CachedBoxEntry,
    DirtyTileIndex,
    FrameDiffResult,
    GroundingBox,
    InvalidationResult,
)
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DECISION_VERIFY_GEAR1,
    CachedGroundingEntry,
    FreshnessDecision,
    FreshnessPolicy,
    FreshnessSignals,
)
from fractalpus.world_fabric.persistent_grounding_index import (
    HydrateResult,
    PersistentGroundingEntry,
    PersistentGroundingIndex,
)
from fractalpus.world_fabric.read_share_metrics import (
    LookupReceipt,
    ReadShareLedger,
    ScalingSummary,
)

__all__ = [
    "DECISION_EVICT_STALE",
    "DECISION_HIT_FRESH",
    "DECISION_VERIFY_GEAR1",
    "VALID_SOURCES",
    "CachedBoxEntry",
    "GroundingBox",
    "GroundingLookupResult",
    "SharedGroundingCache",
    "SharedGroundingSnapshot",
]

DECISION_MISS = "miss"


def _validate_non_empty_str(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _compose_cache_key(surface_id: str, box_id: str) -> str:
    return f"{surface_id}::{box_id}"


@dataclass(frozen=True)
class GroundingLookupResult:
    """Result of a single cross-agent shared grounding cache lookup."""

    surface_id: str
    box_id: str
    hit: bool
    decision: str
    entry: CachedBoxEntry | None
    freshness: FreshnessDecision | None
    populator_agent_id: str | None
    cross_agent_reuse: bool
    frame_version: int
    latency_ms: float
    receipt: LookupReceipt

    def to_dict(self) -> dict[str, Any]:
        """Serialize this lookup result to a JSON-safe dictionary."""
        return {
            "surface_id": self.surface_id,
            "box_id": self.box_id,
            "hit": self.hit,
            "decision": self.decision,
            "entry": self.entry.to_dict() if self.entry is not None else None,
            "freshness": self.freshness.to_dict() if self.freshness is not None else None,
            "populator_agent_id": self.populator_agent_id,
            "cross_agent_reuse": self.cross_agent_reuse,
            "frame_version": self.frame_version,
            "latency_ms": self.latency_ms,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class SharedGroundingSnapshot:
    """Point-in-time read-share ROI and health snapshot across all surfaces."""

    surfaces: int
    total_cached_boxes: int
    hits: int
    misses: int
    invalidations: int
    stale_evictions: int
    cross_agent_reuse_hits: int
    share_ratio: float
    estimated_calls_saved: int
    estimated_ms_saved: float
    scaling: ScalingSummary
    invalidation_counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this snapshot to a JSON-safe dictionary."""
        return {
            "surfaces": self.surfaces,
            "total_cached_boxes": self.total_cached_boxes,
            "hits": self.hits,
            "misses": self.misses,
            "invalidations": self.invalidations,
            "stale_evictions": self.stale_evictions,
            "cross_agent_reuse_hits": self.cross_agent_reuse_hits,
            "share_ratio": self.share_ratio,
            "estimated_calls_saved": self.estimated_calls_saved,
            "estimated_ms_saved": self.estimated_ms_saved,
            "invalidation_counts": dict(self.invalidation_counts),
            "scaling": self.scaling.to_dict(),
        }


@dataclass
class _SurfaceState:
    surface_id: str
    index: DirtyTileIndex
    freshness_entries: dict[str, CachedGroundingEntry] = field(default_factory=dict)
    populators: dict[str, str] = field(default_factory=dict)
    frame_versions: dict[str, int] = field(default_factory=dict)


class SharedGroundingCache:
    """Thread-safe, multi-agent compounding WGC/UIA/Jev grounding cache.

    Agent A's verified grounding boxes are indexed per surface and served in
    sub-millisecond in-process lookups to Agents B..N on the same frame.
    Changed tiles invalidate only overlapping boxes via ``DirtyTileIndex``,
    confidence decays over time and signals via ``FreshnessPolicy``, and all
    hits/misses/reuse/invalidations are recorded in ``ReadShareLedger``.
    """

    def __init__(
        self,
        *,
        tile_size: int = 64,
        policy: FreshnessPolicy | None = None,
        ledger: ReadShareLedger | None = None,
        cold_baseline_latency_ms: float = 250.0,
        cold_baseline_cost_usd: float = 0.002,
        clock: Callable[[], float] = time.monotonic,
        persistent_index: PersistentGroundingIndex | None = None,
        auto_hydrate: bool = True,
    ) -> None:
        if isinstance(tile_size, bool) or not isinstance(tile_size, int) or tile_size <= 0:
            raise ValueError(f"tile_size must be a positive int, got {tile_size!r}")
        if cold_baseline_latency_ms < 0.0:
            raise ValueError(
                f"cold_baseline_latency_ms must be >= 0, got {cold_baseline_latency_ms!r}"
            )
        if cold_baseline_cost_usd < 0.0:
            raise ValueError(
                f"cold_baseline_cost_usd must be >= 0, got {cold_baseline_cost_usd!r}"
            )

        self._tile_size = tile_size
        self._policy = policy if policy is not None else FreshnessPolicy()
        self._ledger = ledger if ledger is not None else ReadShareLedger()
        self._cold_baseline_latency_ms = float(cold_baseline_latency_ms)
        self._cold_baseline_cost_usd = float(cold_baseline_cost_usd)
        self._clock = clock
        self._persistent_index = persistent_index

        self._lock = threading.RLock()
        self._surfaces: dict[str, _SurfaceState] = {}
        self._invalidations = 0
        self._stale_evictions = 0
        self._estimated_ms_saved = 0.0

        if persistent_index is not None and auto_hydrate:
            self.hydrate_from_index(persistent_index)

    @property
    def policy(self) -> FreshnessPolicy:
        """Return the active ``FreshnessPolicy``."""
        return self._policy

    @property
    def ledger(self) -> ReadShareLedger:
        """Return the backing ``ReadShareLedger``."""
        return self._ledger

    @property
    def tile_size(self) -> int:
        """Return the spatial tile size in pixels."""
        return self._tile_size

    def _get_or_create_surface_locked(self, surface_id: str) -> _SurfaceState:
        state = self._surfaces.get(surface_id)
        if state is None:
            state = _SurfaceState(
                surface_id=surface_id,
                index=DirtyTileIndex(tile_size=self._tile_size),
            )
            self._surfaces[surface_id] = state
        return state

    def _drop_box_metadata_locked(
        self,
        state: _SurfaceState,
        box_id: str,
        *,
        reason: str,
    ) -> None:
        state.freshness_entries.pop(box_id, None)
        state.populators.pop(box_id, None)
        state.frame_versions.pop(box_id, None)
        self._ledger.record_invalidation(
            _compose_cache_key(state.surface_id, box_id),
            reason=reason,
        )

    def put(
        self,
        surface_id: str,
        box_id: str,
        bbox: tuple[int, int, int, int],
        *,
        agent_id: str = "agent-0",
        source: str = "uia",
        label: str = "",
        confidence: float = 1.0,
        metadata: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> CachedBoxEntry:
        """Store or overwrite a verified grounding box for ``surface_id``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        bid = _validate_non_empty_str("box_id", box_id)
        aid = _validate_non_empty_str("agent_id", agent_id)
        ts = self._clock() if now_ts is None else float(now_ts)

        with self._lock:
            state = self._get_or_create_surface_locked(sid)
            entry = state.index.register_box(
                bid,
                bbox,
                source=source,
                label=label,
                confidence=confidence,
                metadata=metadata,
            )
            state.freshness_entries[bid] = CachedGroundingEntry(
                entry_id=bid,
                label=label,
                base_confidence=confidence,
                source=source,
                cached_at=ts,
                metadata=dict(metadata) if metadata is not None else {},
            )
            state.populators[bid] = aid
            state.frame_versions[bid] = entry.frame_version
            # Register write-back attribution in the ledger.
            self._ledger.record_lookup(
                aid,
                _compose_cache_key(sid, bid),
                hit=False,
                latency_ms=0.0,
                cost_usd=0.0,
                cold_baseline_latency_ms=self._cold_baseline_latency_ms,
                cold_baseline_cost_usd=self._cold_baseline_cost_usd,
                entry_version=entry.frame_version,
                current_version=state.index.frame_version,
                write_back=True,
            )
            return entry

    def get(
        self,
        surface_id: str,
        box_id: str,
        *,
        agent_id: str = "agent-0",
        signals: FreshnessSignals | None = None,
        now_ts: float | None = None,
        cold_baseline_latency_ms: float | None = None,
        cold_baseline_cost_usd: float | None = None,
    ) -> GroundingLookupResult:
        """Look up a grounding box with freshness decay and read-share telemetry."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        bid = _validate_non_empty_str("box_id", box_id)
        aid = _validate_non_empty_str("agent_id", agent_id)
        ts = self._clock() if now_ts is None else float(now_ts)
        cold_lat = (
            self._cold_baseline_latency_ms
            if cold_baseline_latency_ms is None
            else float(cold_baseline_latency_ms)
        )
        cold_cost = (
            self._cold_baseline_cost_usd
            if cold_baseline_cost_usd is None
            else float(cold_baseline_cost_usd)
        )
        cache_key = _compose_cache_key(sid, bid)
        t0 = time.perf_counter()

        with self._lock:
            state = self._surfaces.get(sid)
            if state is None:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                receipt = self._ledger.record_lookup(
                    aid,
                    cache_key,
                    hit=False,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    cold_baseline_latency_ms=cold_lat,
                    cold_baseline_cost_usd=cold_cost,
                )
                return GroundingLookupResult(
                    surface_id=sid,
                    box_id=bid,
                    hit=False,
                    decision=DECISION_MISS,
                    entry=None,
                    freshness=None,
                    populator_agent_id=None,
                    cross_agent_reuse=False,
                    frame_version=0,
                    latency_ms=latency_ms,
                    receipt=receipt,
                )

            box_entry = state.index.query_box(box_id=bid)
            freshness_entry = state.freshness_entries.get(bid)
            current_ver = state.index.frame_version

            if not isinstance(box_entry, CachedBoxEntry) or freshness_entry is None:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                receipt = self._ledger.record_lookup(
                    aid,
                    cache_key,
                    hit=False,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    cold_baseline_latency_ms=cold_lat,
                    cold_baseline_cost_usd=cold_cost,
                    current_version=current_ver,
                )
                return GroundingLookupResult(
                    surface_id=sid,
                    box_id=bid,
                    hit=False,
                    decision=DECISION_MISS,
                    entry=None,
                    freshness=None,
                    populator_agent_id=None,
                    cross_agent_reuse=False,
                    frame_version=current_ver,
                    latency_ms=latency_ms,
                    receipt=receipt,
                )

            decision = self._policy.evaluate(
                freshness_entry,
                signals,
                now_ts=ts if (signals is None or signals.elapsed_seconds is None) else None,
            )
            populator = state.populators.get(bid)
            entry_ver = state.frame_versions.get(bid, box_entry.frame_version)

            if decision.decision == DECISION_EVICT_STALE:
                bx, by, bw, bh = box_entry.bbox
                state.index.invalidate_region(bx, by, bw, bh, reason="freshness_evict")
                self._drop_box_metadata_locked(state, bid, reason="freshness_evict")
                self._stale_evictions += 1
                self._invalidations += 1
                latency_ms = (time.perf_counter() - t0) * 1000.0
                receipt = self._ledger.record_lookup(
                    aid,
                    cache_key,
                    hit=False,
                    latency_ms=latency_ms,
                    cost_usd=0.0,
                    cold_baseline_latency_ms=cold_lat,
                    cold_baseline_cost_usd=cold_cost,
                    current_version=current_ver,
                    invalidation_reason="freshness_evict",
                )
                return GroundingLookupResult(
                    surface_id=sid,
                    box_id=bid,
                    hit=False,
                    decision=DECISION_EVICT_STALE,
                    entry=None,
                    freshness=decision,
                    populator_agent_id=populator,
                    cross_agent_reuse=False,
                    frame_version=current_ver,
                    latency_ms=latency_ms,
                    receipt=receipt,
                )

            latency_ms = (time.perf_counter() - t0) * 1000.0
            receipt = self._ledger.record_lookup(
                aid,
                cache_key,
                hit=True,
                latency_ms=latency_ms,
                cost_usd=0.0,
                cold_baseline_latency_ms=cold_lat,
                cold_baseline_cost_usd=cold_cost,
                entry_version=entry_ver,
                current_version=current_ver,
            )
            self._estimated_ms_saved += max(0.0, cold_lat - latency_ms)
            return GroundingLookupResult(
                surface_id=sid,
                box_id=bid,
                hit=True,
                decision=decision.decision,
                entry=box_entry,
                freshness=decision,
                populator_agent_id=populator,
                cross_agent_reuse=receipt.cross_agent_reuse
                or (populator is not None and populator != aid),
                frame_version=entry_ver,
                latency_ms=latency_ms,
                receipt=receipt,
            )

    def query_region(
        self,
        surface_id: str,
        region: tuple[int, int, int, int],
        *,
        agent_id: str = "agent-0",
        source: str | None = None,
        signals: FreshnessSignals | None = None,
        now_ts: float | None = None,
    ) -> list[GroundingLookupResult]:
        """Return freshness-checked lookup results for all cached boxes in ``region``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        aid = _validate_non_empty_str("agent_id", agent_id)
        ts = self._clock() if now_ts is None else float(now_ts)

        with self._lock:
            state = self._surfaces.get(sid)
            if state is None:
                return []
            boxes = state.index.query_box(region=region, source=source)
            if not isinstance(boxes, list):
                return []
            box_ids = [b.box_id for b in boxes]
            results: list[GroundingLookupResult] = []
            for bid in box_ids:
                res = self.get(
                    sid,
                    bid,
                    agent_id=aid,
                    signals=signals,
                    now_ts=ts,
                )
                if res.hit:
                    results.append(res)
            return results

    def update_frame(
        self,
        surface_id: str,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
        frame_id: str | None = None,
        frame_version: int | None = None,
    ) -> FrameDiffResult:
        """Ingest a new raw frame and invalidate only boxes overlapping dirty tiles."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            state = self._get_or_create_surface_locked(sid)
            diff = state.index.update_frame(
                frame_bytes,
                width,
                height,
                channels=channels,
                frame_id=frame_id,
                frame_version=frame_version,
            )
            if diff.invalidated_box_ids:
                for bid in diff.invalidated_box_ids:
                    self._drop_box_metadata_locked(state, bid, reason="dirty_tile")
                self._invalidations += len(diff.invalidated_box_ids)
            # Clean boxes survived the tile diff and are valid at the new frame version.
            for bid in state.frame_versions:
                state.frame_versions[bid] = diff.frame_version
            return diff

    def invalidate_region(
        self,
        surface_id: str,
        x: int,
        y: int,
        width: int,
        height: int,
        *,
        reason: str = "region_mutation",
    ) -> InvalidationResult:
        """Invalidate only boxes strictly intersecting ``(x, y, width, height)``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            state = self._get_or_create_surface_locked(sid)
            result = state.index.invalidate_region(x, y, width, height, reason=reason)
            if result.invalidated_box_ids:
                for bid in result.invalidated_box_ids:
                    self._drop_box_metadata_locked(state, bid, reason=reason)
                self._invalidations += len(result.invalidated_box_ids)
            return result

    def invalidate_surface(self, surface_id: str, *, reason: str = "surface_reset") -> int:
        """Drop all cached boxes and metadata for ``surface_id``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            state = self._surfaces.pop(sid, None)
            if state is None:
                return 0
            count = len(state.freshness_entries)
            for bid in list(state.freshness_entries.keys()):
                self._drop_box_metadata_locked(state, bid, reason=reason)
            self._invalidations += count
            return count

    def evict_stale(
        self,
        surface_id: str | None = None,
        *,
        now_ts: float | None = None,
        signals: FreshnessSignals | None = None,
    ) -> list[tuple[str, str]]:
        """Proactively evaluate and evict all stale entries."""
        ts = self._clock() if now_ts is None else float(now_ts)
        evicted: list[tuple[str, str]] = []
        with self._lock:
            target_states = (
                [self._surfaces[surface_id]]
                if surface_id is not None and surface_id in self._surfaces
                else ([] if surface_id is not None else list(self._surfaces.values()))
            )
            for state in target_states:
                for bid, entry in list(state.freshness_entries.items()):
                    decision = self._policy.evaluate(
                        entry,
                        signals,
                        now_ts=ts if (signals is None or signals.elapsed_seconds is None) else None,
                    )
                    if decision.decision == DECISION_EVICT_STALE:
                        box = state.index.query_box(box_id=bid)
                        if isinstance(box, CachedBoxEntry):
                            bx, by, bw, bh = box.bbox
                            state.index.invalidate_region(bx, by, bw, bh, reason="freshness_evict")
                        self._drop_box_metadata_locked(state, bid, reason="freshness_evict")
                        self._stale_evictions += 1
                        self._invalidations += 1
                        evicted.append((state.surface_id, bid))
        return evicted

    def clear(self) -> None:
        """Clear all surfaces and cached entries."""
        with self._lock:
            self._surfaces.clear()

    def persist_to_index(
        self,
        index: PersistentGroundingIndex | None = None,
        *,
        default_ttl_seconds: float | None = None,
        now_ts: float | None = None,
    ) -> str:
        """Persist all cached grounding entries to a ``PersistentGroundingIndex``."""
        target = index if index is not None else self._persistent_index
        if target is None:
            raise ValueError("no persistent_index configured or provided")
        ttl = (
            target.default_ttl_seconds
            if default_ttl_seconds is None
            else float(default_ttl_seconds)
        )
        cache_now = self._clock() if now_ts is None else float(now_ts)
        index_now = target.clock() if now_ts is None else float(now_ts)

        with self._lock:
            target.clear()
            for surface_id, state in self._surfaces.items():
                for bid, freshness_entry in state.freshness_entries.items():
                    box_entry = state.index.query_box(box_id=bid)
                    if not isinstance(box_entry, CachedBoxEntry):
                        continue
                    age = max(0.0, cache_now - freshness_entry.cached_at)
                    target.put(
                        PersistentGroundingEntry(
                            surface_id=surface_id,
                            box_id=bid,
                            bbox=box_entry.bbox,
                            source=box_entry.source,
                            label=box_entry.label,
                            confidence=freshness_entry.base_confidence,
                            agent_id=state.populators.get(bid, "agent-0"),
                            frame_version=state.frame_versions.get(bid, box_entry.frame_version),
                            tile_digest=box_entry.metadata.get("tile_digest"),
                            cached_at=index_now - age,
                            ttl_seconds=ttl,
                            metadata=dict(box_entry.metadata),
                        )
                    )
            return target.save()

    def hydrate_from_index(
        self,
        index: PersistentGroundingIndex | None = None,
        *,
        now_ts: float | None = None,
    ) -> HydrateResult:
        """Hydrate this cache from a ``PersistentGroundingIndex`` fail-closed."""
        target = index if index is not None else self._persistent_index
        if target is None:
            raise ValueError("no persistent_index configured or provided")
        index_now = target.clock() if now_ts is None else float(now_ts)
        result = target.load(now_ts=index_now)
        if not result.integrity_ok:
            return result

        cache_now = self._clock() if now_ts is None else float(now_ts)
        with self._lock:
            for entry in target.list_valid(now_ts=index_now):
                age = max(0.0, index_now - entry.cached_at)
                translated_ts = cache_now - age
                meta = dict(entry.metadata)
                if entry.tile_digest is not None and "tile_digest" not in meta:
                    meta["tile_digest"] = entry.tile_digest
                state = self._get_or_create_surface_locked(entry.surface_id)
                box_entry = state.index.register_box(
                    entry.box_id,
                    entry.bbox,
                    source=entry.source,
                    label=entry.label,
                    confidence=entry.confidence,
                    metadata=meta,
                )
                state.freshness_entries[entry.box_id] = CachedGroundingEntry(
                    entry_id=entry.box_id,
                    label=entry.label,
                    base_confidence=entry.confidence,
                    source=entry.source,
                    cached_at=translated_ts,
                    metadata=meta,
                )
                state.populators[entry.box_id] = entry.agent_id
                state.frame_versions[entry.box_id] = box_entry.frame_version
        return result

    def snapshot(self, *, verification_level: str = "unit_verified") -> SharedGroundingSnapshot:
        """Return a thread-safe snapshot of cache state and read-share ROI."""
        with self._lock:
            total_boxes = sum(len(s.freshness_entries) for s in self._surfaces.values())
            scaling = self._ledger.summarize_scaling(verification_level=verification_level)
            total_lookups = scaling.hits + scaling.misses
            share_ratio = (
                (scaling.cross_agent_reuse_hits / scaling.hits)
                if scaling.hits > 0
                else (scaling.hit_rate_n if total_lookups > 0 else 0.0)
            )
            return SharedGroundingSnapshot(
                surfaces=len(self._surfaces),
                total_cached_boxes=total_boxes,
                hits=scaling.hits,
                misses=scaling.misses,
                invalidations=self._invalidations,
                stale_evictions=self._stale_evictions,
                cross_agent_reuse_hits=scaling.cross_agent_reuse_hits,
                share_ratio=share_ratio,
                estimated_calls_saved=scaling.hits,
                estimated_ms_saved=self._estimated_ms_saved,
                scaling=scaling,
                invalidation_counts=self._ledger.snapshot_invalidation_counts(),
            )


def create_jev_grounding_fanout_cache(
    cache: SharedGroundingCache | None = None,
    *,
    ledger: ReadShareLedger | None = None,
    cold_baseline_cost_usd: float = 0.002,
    cold_baseline_latency_ms: float = 250.0,
    clock: Callable[[], float] = time.monotonic,
) -> Any:
    """Create a ``JevGroundingFanoutCache`` backed by ``cache`` or a new instance."""
    from fractalpus.world_fabric.jev_grounding_fanout_cache import (
        JevGroundingFanoutCache,
    )

    return JevGroundingFanoutCache(
        cache=cache,
        ledger=ledger,
        cold_baseline_cost_usd=cold_baseline_cost_usd,
        cold_baseline_latency_ms=cold_baseline_latency_ms,
        clock=clock,
    )


def create_shared_grounding_receipt_tracker() -> Any:
    """Create a ``SharedGroundingCacheTracker`` for honest multi-seat ROI receipts."""
    from fractalpus.world_fabric.shared_grounding_receipts import (
        SharedGroundingCacheTracker,
    )

    return SharedGroundingCacheTracker()


def verify_shared_grounding_receipt(receipt_or_json: Any) -> bool:
    """Verify a serialized or in-memory shared grounding receipt via ``shared_grounding_receipts``."""
    from fractalpus.world_fabric.shared_grounding_receipts import verify_receipt

    return verify_receipt(receipt_or_json)


def create_persistent_grounding_index(
    index_path: str | Path,
    *,
    default_ttl_seconds: float = 300.0,
    clock: Callable[[], float] = time.time,
) -> PersistentGroundingIndex:
    """Create a ``PersistentGroundingIndex`` backed by ``index_path``."""
    return PersistentGroundingIndex(
        index_path,
        default_ttl_seconds=default_ttl_seconds,
        clock=clock,
    )
