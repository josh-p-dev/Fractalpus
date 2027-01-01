"""Superlinear World-Fabric multi-seat cache bridge for Desktop Pool.

Connects concurrent desktop-pool seats to ``fractalpus.world_fabric``:
- ``DirtyTileIndex`` for O(1) spatial tile lookup and dirty-region invalidation.
- ``FreshnessPolicy`` / ``CachedGroundingEntry`` for adaptive freshness decay.
- ``ReadShareLedger`` for multi-seat compounding telemetry and SHA-256 witness receipts.

Pure Python 3.11+ stdlib implementation with ``threading.RLock`` synchronization
and zero invented seat/concurrency caps.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from typing import Any

from fractalpus.world_fabric.dirty_tile_index import (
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
from fractalpus.world_fabric.native_surface_id_bridge import (
    canonicalize as canonicalize_surface_id,
)
from fractalpus.world_fabric.native_surface_id_bridge import (
    health as surface_id_s0_health,
)
from fractalpus.world_fabric.read_share_metrics import (
    LookupReceipt,
    ReadShareLedger,
    ScalingSummary,
    verify_witness_receipt,
)

__all__ = [
    "DECISION_EVICT_STALE",
    "DECISION_HIT_FRESH",
    "DECISION_VERIFY_GEAR1",
    "BridgeCompoundingMetrics",
    "CachedBoxEntry",
    "DesktopPoolFabricSyncBridge",
    "FrameDiffResult",
    "GroundingBox",
    "InvalidationResult",
    "SeatGroundingLookupResult",
    "canonicalize_surface_id",
    "surface_id_s0_health",
    "verify_witness_receipt",
]


@dataclass(frozen=True)
class SeatGroundingLookupResult:
    """Outcome of a single seat lookup against the shared World-Fabric cache."""

    seat_id: str
    box_id: str
    hit: bool
    entry: CachedBoxEntry | None
    freshness_decision: FreshnessDecision | None
    evicted_stale: bool
    receipt: LookupReceipt

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this lookup result."""
        return {
            "seat_id": self.seat_id,
            "box_id": self.box_id,
            "hit": self.hit,
            "entry": self.entry.to_dict() if self.entry is not None else None,
            "freshness_decision": (
                self.freshness_decision.to_dict()
                if self.freshness_decision is not None
                else None
            ),
            "evicted_stale": self.evicted_stale,
            "receipt": self.receipt.to_dict(),
        }


@dataclass(frozen=True)
class BridgeCompoundingMetrics:
    """Pool-wide compounding telemetry and SHA-256-sealed witness receipt."""

    scaling: ScalingSummary
    witness_receipt: dict[str, Any]
    witness_valid: bool
    index_stats: dict[str, Any]
    active_seats: int
    evicted_stale_count: int
    invalidation_events: int
    frame_diffs_applied: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of these compounding metrics."""
        return {
            "scaling": self.scaling.to_dict(),
            "witness_receipt": dict(self.witness_receipt),
            "witness_valid": self.witness_valid,
            "index_stats": dict(self.index_stats),
            "active_seats": self.active_seats,
            "evicted_stale_count": self.evicted_stale_count,
            "invalidation_events": self.invalidation_events,
            "frame_diffs_applied": self.frame_diffs_applied,
        }


def _require_non_negative_finite(value: Any, name: str) -> float:
    """Validate that *value* is a finite non-negative number (rejecting booleans)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


def _require_confidence(value: Any, name: str = "confidence") -> float:
    """Validate that *value* is a finite float in [0.0, 1.0] (rejecting booleans)."""
    result = _require_non_negative_finite(value, name)
    if result > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {value!r}")
    return result


def _require_positive_int(value: Any, name: str) -> int:
    """Validate that *value* is a positive integer (rejecting booleans)."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _safe_metadata_cached_at(metadata: Any) -> float:
    """Extract a finite non-negative cached_at timestamp from metadata, defaulting to 0.0."""
    if not isinstance(metadata, dict):
        return 0.0
    raw_value = metadata.get("cached_at", 0.0)
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return 0.0
    resolved = float(raw_value)
    if not math.isfinite(resolved) or resolved < 0.0:
        return 0.0
    return resolved


class DesktopPoolFabricSyncBridge:
    """Thread-safe multi-seat World-Fabric cache bridge for Desktop Pool."""

    def __init__(
        self,
        *,
        tile_size: int = 64,
        freshness_policy: FreshnessPolicy | None = None,
        cold_baseline_latency_ms: float = 120.0,
        cold_baseline_cost_usd: float = 0.002,
    ) -> None:
        self._lock = threading.RLock()
        self._index = DirtyTileIndex(tile_size=tile_size)
        self._policy = freshness_policy if freshness_policy is not None else FreshnessPolicy()
        self._ledger = ReadShareLedger()
        self._cold_baseline_latency_ms = _require_non_negative_finite(
            cold_baseline_latency_ms, "cold_baseline_latency_ms"
        )
        self._cold_baseline_cost_usd = _require_non_negative_finite(
            cold_baseline_cost_usd, "cold_baseline_cost_usd"
        )

        self._freshness_entries: dict[str, CachedGroundingEntry] = {}
        self._evicted_box_ids: set[str] = set()
        self._evicted_stale_count = 0
        self._invalidation_events = 0
        self._frame_diffs_applied = 0
        self._invalidation_listeners: list[Any] = []

    @property
    def tile_size(self) -> int:
        """Return the spatial tile size in pixels."""
        return self._index.tile_size

    @property
    def freshness_policy(self) -> FreshnessPolicy:
        """Return the active freshness decay policy."""
        return self._policy

    def publish_grounding(
        self,
        seat_id: str,
        box_id: str,
        bbox: tuple[int, int, int, int],
        *,
        source: str = "uia",
        label: str = "",
        confidence: float = 1.0,
        cached_at: float | None = None,
        latency_ms: float | None = None,
        cost_usd: float | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> CachedBoxEntry:
        """Write back a verified visual/UIA grounding box from a seat into the shared cache."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
        if not isinstance(box_id, str) or not box_id.strip():
            raise ValueError(f"box_id must be a non-empty string, got {box_id!r}")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError(f"metadata must be a dict or None, got {type(metadata).__name__}")

        resolved_confidence = _require_confidence(confidence, "confidence")
        ts = (
            time.time()
            if cached_at is None
            else _require_non_negative_finite(cached_at, "cached_at")
        )
        merged_metadata: dict[str, Any] = dict(metadata) if metadata is not None else {}
        merged_metadata["seat_id"] = seat_id
        merged_metadata["cached_at"] = ts

        write_latency = (
            self._cold_baseline_latency_ms
            if latency_ms is None
            else _require_non_negative_finite(latency_ms, "latency_ms")
        )
        write_cost = (
            self._cold_baseline_cost_usd
            if cost_usd is None
            else _require_non_negative_finite(cost_usd, "cost_usd")
        )

        freshness_entry = CachedGroundingEntry(
            entry_id=box_id,
            label=label,
            base_confidence=resolved_confidence,
            source=source,
            cached_at=ts,
            metadata=merged_metadata,
        )

        with self._lock:
            entry = self._index.register_box(
                box_id,
                bbox,
                source=source,
                label=label,
                confidence=resolved_confidence,
                metadata=merged_metadata,
            )
            prev_freshness = self._freshness_entries.get(box_id)
            was_evicted = box_id in self._evicted_box_ids
            self._evicted_box_ids.discard(box_id)
            self._freshness_entries[box_id] = freshness_entry
            try:
                self._ledger.record_lookup(
                    seat_id,
                    box_id,
                    hit=False,
                    write_back=True,
                    latency_ms=write_latency,
                    cost_usd=write_cost,
                    cold_baseline_latency_ms=self._cold_baseline_latency_ms,
                    cold_baseline_cost_usd=self._cold_baseline_cost_usd,
                    entry_version=entry.frame_version,
                    current_version=entry.frame_version,
                )
            except BaseException:
                if prev_freshness is None:
                    self._freshness_entries.pop(box_id, None)
                else:
                    self._freshness_entries[box_id] = prev_freshness
                if was_evicted:
                    self._evicted_box_ids.add(box_id)
                raise
            return entry

    write_grounding = publish_grounding

    def lookup_grounding(
        self,
        seat_id: str,
        box_id: str,
        *,
        signals: FreshnessSignals | None = None,
        now_ts: float | None = None,
        hit_latency_ms: float = 0.5,
        miss_latency_ms: float | None = None,
    ) -> SeatGroundingLookupResult:
        """Query a cached grounding box for ``seat_id``, applying freshness decay evaluation."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
        if not isinstance(box_id, str) or not box_id.strip():
            raise ValueError(f"box_id must be a non-empty string, got {box_id!r}")

        resolved_hit_latency = _require_non_negative_finite(hit_latency_ms, "hit_latency_ms")
        resolved_miss_latency = (
            self._cold_baseline_latency_ms
            if miss_latency_ms is None
            else _require_non_negative_finite(miss_latency_ms, "miss_latency_ms")
        )
        resolved_now_ts = (
            time.time()
            if now_ts is None
            else _require_non_negative_finite(now_ts, "now_ts")
        )

        with self._lock:
            if box_id in self._evicted_box_ids:
                raw_entry: CachedBoxEntry | None = None
            else:
                queried = self._index.query_box(box_id=box_id)
                raw_entry = queried if isinstance(queried, CachedBoxEntry) else None

            if raw_entry is None:
                self._freshness_entries.pop(box_id, None)
                receipt = self._ledger.record_lookup(
                    seat_id,
                    box_id,
                    hit=False,
                    write_back=False,
                    latency_ms=resolved_miss_latency,
                    cost_usd=self._cold_baseline_cost_usd,
                    cold_baseline_latency_ms=self._cold_baseline_latency_ms,
                    cold_baseline_cost_usd=self._cold_baseline_cost_usd,
                )
                return SeatGroundingLookupResult(
                    seat_id=seat_id,
                    box_id=box_id,
                    hit=False,
                    entry=None,
                    freshness_decision=None,
                    evicted_stale=False,
                    receipt=receipt,
                )

            freshness_entry = self._freshness_entries.get(box_id)
            if freshness_entry is None:
                freshness_entry = CachedGroundingEntry(
                    entry_id=raw_entry.box_id,
                    label=raw_entry.label,
                    base_confidence=raw_entry.confidence,
                    source=raw_entry.source,
                    cached_at=_safe_metadata_cached_at(raw_entry.metadata),
                    metadata=dict(raw_entry.metadata)
                    if isinstance(raw_entry.metadata, dict)
                    else {},
                )
                self._freshness_entries[box_id] = freshness_entry

            decision = self._policy.evaluate(
                freshness_entry,
                signals=signals,
                now_ts=resolved_now_ts,
            )

            if decision.decision == DECISION_EVICT_STALE:
                prev_freshness = self._freshness_entries.pop(box_id, None)
                was_evicted = box_id in self._evicted_box_ids
                self._evicted_box_ids.add(box_id)
                self._evicted_stale_count += 1
                try:
                    receipt = self._ledger.record_lookup(
                        seat_id,
                        box_id,
                        hit=False,
                        write_back=False,
                        latency_ms=resolved_miss_latency,
                        cost_usd=self._cold_baseline_cost_usd,
                        cold_baseline_latency_ms=self._cold_baseline_latency_ms,
                        cold_baseline_cost_usd=self._cold_baseline_cost_usd,
                    )
                except BaseException:
                    if prev_freshness is not None:
                        self._freshness_entries[box_id] = prev_freshness
                    if not was_evicted:
                        self._evicted_box_ids.discard(box_id)
                    self._evicted_stale_count -= 1
                    raise
                return SeatGroundingLookupResult(
                    seat_id=seat_id,
                    box_id=box_id,
                    hit=False,
                    entry=None,
                    freshness_decision=decision,
                    evicted_stale=True,
                    receipt=receipt,
                )

            receipt = self._ledger.record_lookup(
                seat_id,
                box_id,
                hit=True,
                write_back=False,
                latency_ms=resolved_hit_latency,
                cost_usd=0.0,
                cold_baseline_latency_ms=self._cold_baseline_latency_ms,
                cold_baseline_cost_usd=self._cold_baseline_cost_usd,
                entry_version=raw_entry.frame_version,
                current_version=raw_entry.frame_version,
            )
            return SeatGroundingLookupResult(
                seat_id=seat_id,
                box_id=box_id,
                hit=True,
                entry=raw_entry,
                freshness_decision=decision,
                evicted_stale=False,
                receipt=receipt,
            )

    query_grounding = lookup_grounding

    def register_invalidation_listener(self, callback: Any) -> None:
        """Register a listener invoked on dirty-tile or frame-diff invalidations."""
        if not callable(callback):
            raise ValueError("callback must be callable")  # noqa: TRY004
        with self._lock:
            if callback not in self._invalidation_listeners:
                self._invalidation_listeners.append(callback)

    def unregister_invalidation_listener(self, callback: Any) -> None:
        """Unregister a previously registered invalidation listener."""
        with self._lock:
            if callback in self._invalidation_listeners:
                self._invalidation_listeners.remove(callback)

    def create_supervisor(self, **kwargs: Any) -> Any:
        """Create a ``SeatFabricSupervisor`` wired to this bridge (lazy import)."""
        from fractalpus.desktop_pool.seat_fabric_supervisor import (
            SeatFabricSupervisor,
        )

        return SeatFabricSupervisor(fabric_bridge=self, **kwargs)

    def _notify_invalidation_listeners(self, result: Any) -> None:
        with self._lock:
            listeners = list(self._invalidation_listeners)
        for listener in listeners:
            try:
                listener(result)
            except Exception:  # noqa: BLE001, S110
                pass

    def invalidate_dirty_tiles(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        *,
        reason: str = "region_mutation",
    ) -> InvalidationResult:
        """Invalidate cached grounding boxes intersecting the given dirty rectangle."""
        with self._lock:
            result = self._index.invalidate_region(x, y, width, height, reason=reason)
            for box_id in result.invalidated_box_ids:
                self._freshness_entries.pop(box_id, None)
                self._evicted_box_ids.discard(box_id)
            self._invalidation_events += 1
        self._notify_invalidation_listeners(result)
        return result

    def apply_frame_diff(
        self,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
        frame_id: str | None = None,
    ) -> FrameDiffResult:
        """Ingest a raw frame buffer, invalidating only boxes on dirty tiles."""
        if not isinstance(frame_bytes, (bytes, bytearray)):
            raise ValueError(  # noqa: TRY004
                f"frame_bytes must be bytes or bytearray, got {type(frame_bytes).__name__}"
            )
        resolved_width = _require_positive_int(width, "width")
        resolved_height = _require_positive_int(height, "height")
        resolved_channels = _require_positive_int(channels, "channels")
        with self._lock:
            result = self._index.update_frame(
                frame_bytes,
                resolved_width,
                resolved_height,
                channels=resolved_channels,
                frame_id=frame_id,
            )
            for box_id in result.invalidated_box_ids:
                self._freshness_entries.pop(box_id, None)
                self._evicted_box_ids.discard(box_id)
            self._frame_diffs_applied += 1
        self._notify_invalidation_listeners(result)
        return result

    def get_metrics(
        self,
        *,
        verification_level: str = "unit_verified",
    ) -> BridgeCompoundingMetrics:
        """Return pool-wide superlinear compounding metrics and SHA-256 witness receipt."""
        with self._lock:
            scaling = self._ledger.summarize_scaling(
                verification_level=verification_level
            )
            witness_receipt = scaling.to_witness_receipt()
            witness_valid = verify_witness_receipt(witness_receipt)
            index_stats = self._index.snapshot_stats()
            return BridgeCompoundingMetrics(
                scaling=scaling,
                witness_receipt=witness_receipt,
                witness_valid=witness_valid,
                index_stats=index_stats,
                active_seats=scaling.active_agents,
                evicted_stale_count=self._evicted_stale_count,
                invalidation_events=self._invalidation_events,
                frame_diffs_applied=self._frame_diffs_applied,
            )

    def canonicalize_surface(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Canonicalize a read-only surface identity and dirty regions via surface_id_s0."""
        if not isinstance(payload, dict):
            raise ValueError(f"payload must be a dict, got {type(payload).__name__}")  # noqa: TRY004
        return canonicalize_surface_id(payload)

    def surface_id_health(self) -> dict[str, Any]:
        """Return health receipt for the surface_id_s0 canonicalizer backend."""
        return surface_id_s0_health()

    summarize_compounding = get_metrics
