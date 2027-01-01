"""Empirical multi-seat scaling telemetry bridge for World-Fabric grounding.

Fuses live ``SharedGroundingCache`` snapshots and ``ReadShareLedger`` summaries
with ``native_read_share_metrics_bridge`` scoring to emit SHA-256-sealed,
witness-verifiable telemetry receipts across arbitrary seat counts.

Pure Python 3.10+ stdlib. Zero invented concurrency caps and zero fabricated
savings constants: every reported ratio, latency reduction, and cost reduction
is derived strictly from recorded cache lookup receipts.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from fractalpus.world_fabric.native_read_share_metrics_bridge import (
    score_ledger_summary as _score_read_share_metrics,
)
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    _compute_witness_sha256,
    verify_witness_receipt,
)
from fractalpus.world_fabric.shared_grounding_cache import (
    SharedGroundingCache,
    SharedGroundingSnapshot,
)

_TELEMETRY_SCHEMA_VERSION = "1.0"
_STDLIB_BACKEND = "python_stdlib_fallback"


def _seal_payload(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest for a telemetry payload dict."""
    return _compute_witness_sha256(payload)


def verify_telemetry_receipt(
    receipt: TelemetryBridgeReceipt | MultiSeatTelemetryReport | dict[str, Any],
) -> bool:
    """Verify the SHA-256 witness seal of a telemetry receipt or report.

    Fails closed (returns ``False``) on missing digests, wrong types, or any
    tampered metric field.
    """
    if isinstance(receipt, (TelemetryBridgeReceipt, MultiSeatTelemetryReport)):
        raw = receipt.to_dict()
    elif isinstance(receipt, dict):
        raw = receipt
    else:
        return False
    return verify_witness_receipt(raw)


def _validate_positive_seat_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"seat_count must be a positive int, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"seat_count must be a positive int, got {value!r}")
    return value


@dataclasses.dataclass(frozen=True)
class TelemetryBridgeReceipt:
    """Witness-verifiable scaling telemetry receipt for one grounding cache state."""

    schema_version: str
    verification_level: str
    backend: str
    native_backend_used: bool
    surfaces: int
    total_cached_boxes: int
    total_lookups: int
    hits: int
    misses: int
    invalidations: int
    stale_evictions: int
    stale_read_faults: int
    cross_agent_reuse_hits: int
    active_agents: int
    unique_keys: int
    share_ratio: float
    hit_rate_n: float
    hit_rate_1: float
    read_share_lift: float
    cross_agent_reuse_ratio: float
    fan_out_multiplier: float
    latency_reduction_pct: float
    cost_reduction_pct: float
    estimated_calls_saved: int
    estimated_ms_saved: float
    bytes_saved: int
    coherency_fault_rate: float
    coherency_verified: bool
    is_superlinear: bool
    invalidation_counts: dict[str, int]
    plain_english_summary: str
    witness_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class ScalingTierTelemetry:
    """Telemetry bundle for a single seat-count tier with baseline comparison."""

    seat_count: int
    receipt: TelemetryBridgeReceipt
    shared_vs_unshared: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "seat_count": self.seat_count,
            "receipt": self.receipt.to_dict(),
            "shared_vs_unshared": dict(self.shared_vs_unshared),
        }


@dataclasses.dataclass(frozen=True)
class MultiSeatTelemetryReport:
    """Witness-verifiable multi-seat scaling telemetry report."""

    schema_version: str
    verification_level: str
    backend: str
    native_backend_used: bool
    seat_counts: list[int]
    tiers: dict[str, ScalingTierTelemetry]
    monotonic_share_ratio: bool
    monotonic_reuse_ratio: bool
    superlinear_lift: bool
    all_tiers_coherent: bool
    witness_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "schema_version": self.schema_version,
            "verification_level": self.verification_level,
            "backend": self.backend,
            "native_backend_used": self.native_backend_used,
            "seat_counts": list(self.seat_counts),
            "tiers": {k: v.to_dict() for k, v in self.tiers.items()},
            "monotonic_share_ratio": self.monotonic_share_ratio,
            "monotonic_reuse_ratio": self.monotonic_reuse_ratio,
            "superlinear_lift": self.superlinear_lift,
            "all_tiers_coherent": self.all_tiers_coherent,
            "witness_sha256": self.witness_sha256,
        }


def compare_shared_vs_unshared(receipt: TelemetryBridgeReceipt) -> dict[str, Any]:
    """Compare shared grounding against an unshared baseline using recorded receipts.

    All numbers are derived strictly from the recorded lookup receipts in
    ``receipt``. No synthetic multipliers or fabricated latency savings are added.
    """
    if not isinstance(receipt, TelemetryBridgeReceipt):
        raise TypeError(
            f"receipt must be a TelemetryBridgeReceipt, got {type(receipt).__name__}"
        )
    unshared_calls = receipt.total_lookups
    shared_misses = max(0, unshared_calls - receipt.hits)
    calls_saved = max(0, receipt.hits - receipt.stale_read_faults)
    call_savings_ratio = (calls_saved / unshared_calls) if unshared_calls > 0 else 0.0
    return {
        "unshared_baseline_calls": unshared_calls,
        "shared_misses": shared_misses,
        "valid_shared_hits": calls_saved,
        "call_savings_ratio": call_savings_ratio,
        "read_share_lift": receipt.read_share_lift,
        "fan_out_multiplier": receipt.fan_out_multiplier,
        "latency_reduction_pct": receipt.latency_reduction_pct,
        "cost_reduction_pct": receipt.cost_reduction_pct,
        "bytes_saved": receipt.bytes_saved,
        "estimated_ms_saved": receipt.estimated_ms_saved,
        "coherency_verified": receipt.coherency_verified,
        "is_superlinear": receipt.is_superlinear,
    }


def _build_receipt(
    *,
    ledger: ReadShareLedger,
    verification_level: str,
    prefer_native: bool,
    snapshot: SharedGroundingSnapshot | None = None,
    surfaces: int = 0,
    total_cached_boxes: int = 0,
    invalidations: int = 0,
    stale_evictions: int = 0,
    invalidation_counts: dict[str, int] | None = None,
) -> TelemetryBridgeReceipt:
    summary = (
        snapshot.scaling
        if snapshot is not None
        else ledger.summarize_scaling(verification_level=verification_level)
    )
    with ledger._lock:
        payload = {
            "total_lookups": ledger._total_lookups,
            "hits": ledger._hits,
            "stale_read_faults": ledger._stale_read_faults,
            "cross_agent_reuse_hits": ledger._cross_agent_reuse_hits,
            "solo_hits": ledger._solo_hits,
            "active_agents": len(ledger._active_agents_order),
            "unique_keys": len(ledger._key_populators),
            "total_latency_ms": ledger._total_latency_ms,
            "total_cold_latency_ms": ledger._total_cold_latency_ms,
            "total_cost_usd": ledger._total_cost_usd,
            "total_cold_cost_usd": ledger._total_cold_cost_usd,
            "bytes_served": ledger._total_bytes_served,
            "cold_baseline_bytes": ledger._total_cold_baseline_bytes,
        }
    scored = _score_read_share_metrics(payload, prefer_native=prefer_native)
    backend = str(scored.get("backend", _STDLIB_BACKEND))
    native_used = bool(scored.get("ok") is True and backend != _STDLIB_BACKEND)

    if snapshot is not None:
        eff_surfaces = snapshot.surfaces
        eff_cached_boxes = snapshot.total_cached_boxes
        eff_invalidations = snapshot.invalidations
        eff_stale_evictions = snapshot.stale_evictions
        eff_share_ratio = snapshot.share_ratio
        eff_calls_saved = snapshot.estimated_calls_saved
        eff_ms_saved = snapshot.estimated_ms_saved
        eff_inv_counts = {str(k): int(v) for k, v in snapshot.invalidation_counts.items()}
    else:
        eff_surfaces = int(surfaces)
        eff_cached_boxes = int(total_cached_boxes)
        eff_invalidations = int(invalidations)
        eff_stale_evictions = int(stale_evictions)
        eff_share_ratio = float(scored.get("hit_rate_n", summary.hit_rate_n))
        eff_calls_saved = max(0, summary.hits - summary.stale_read_faults)
        eff_ms_saved = max(0.0, payload["total_cold_latency_ms"] - payload["total_latency_ms"])
        eff_inv_counts = {str(k): int(v) for k, v in (invalidation_counts or {}).items()}

    unsigned: dict[str, Any] = {
        "schema_version": _TELEMETRY_SCHEMA_VERSION,
        "verification_level": verification_level,
        "backend": backend,
        "native_backend_used": native_used,
        "surfaces": eff_surfaces,
        "total_cached_boxes": eff_cached_boxes,
        "total_lookups": summary.total_lookups,
        "hits": summary.hits,
        "misses": summary.misses,
        "invalidations": eff_invalidations,
        "stale_evictions": eff_stale_evictions,
        "stale_read_faults": summary.stale_read_faults,
        "cross_agent_reuse_hits": summary.cross_agent_reuse_hits,
        "active_agents": summary.active_agents,
        "unique_keys": summary.unique_keys,
        "share_ratio": float(eff_share_ratio),
        "hit_rate_n": float(scored.get("hit_rate_n", summary.hit_rate_n)),
        "hit_rate_1": float(scored.get("hit_rate_1", summary.hit_rate_1)),
        "read_share_lift": float(scored.get("read_share_lift", summary.read_share_lift)),
        "cross_agent_reuse_ratio": float(
            scored.get("cross_agent_reuse_ratio", summary.cross_agent_reuse_ratio)
        ),
        "fan_out_multiplier": float(scored.get("fan_out_multiplier", 1.0)),
        "latency_reduction_pct": float(
            scored.get("latency_reduction_pct", summary.latency_reduction_pct)
        ),
        "cost_reduction_pct": float(
            scored.get("cost_reduction_pct", summary.cost_reduction_pct)
        ),
        "estimated_calls_saved": int(eff_calls_saved),
        "estimated_ms_saved": float(eff_ms_saved),
        "bytes_saved": int(scored.get("bytes_saved", summary.bytes_saved)),
        "coherency_fault_rate": float(
            scored.get("coherency_fault_rate", summary.coherency_fault_rate)
        ),
        "coherency_verified": bool(scored.get("coherency_verified", summary.coherency_verified)),
        "is_superlinear": bool(scored.get("is_superlinear", False)),
        "invalidation_counts": eff_inv_counts,
        "plain_english_summary": summary.plain_english_summary,
    }
    digest = _seal_payload(unsigned)
    return TelemetryBridgeReceipt(**unsigned, witness_sha256=digest)


class ScalingTelemetryBridge:
    """Fuses ``SharedGroundingCache`` and ``ReadShareLedger`` with S0 scoring."""

    def __init__(
        self,
        *,
        prefer_native: bool = True,
        verification_level: str = "unit_verified",
    ) -> None:
        if not isinstance(verification_level, str) or not verification_level.strip():
            raise ValueError("verification_level must be a non-empty string")
        self._prefer_native = bool(prefer_native)
        self._verification_level = verification_level

    @property
    def prefer_native(self) -> bool:
        """Return whether native ``read_share_metrics_s0`` scoring is preferred."""
        return self._prefer_native

    @property
    def verification_level(self) -> str:
        """Return the configured Honesty Ladder verification level."""
        return self._verification_level

    def capture_cache(self, cache: SharedGroundingCache) -> TelemetryBridgeReceipt:
        """Capture a witness-verifiable telemetry receipt from a live cache."""
        if not isinstance(cache, SharedGroundingCache):
            raise TypeError(
                f"cache must be a SharedGroundingCache, got {type(cache).__name__}"
            )
        snap = cache.snapshot()
        return _build_receipt(
            ledger=cache.ledger,
            verification_level=self._verification_level,
            prefer_native=self._prefer_native,
            snapshot=snap,
        )

    def capture_ledger(
        self,
        ledger: ReadShareLedger,
        *,
        surfaces: int = 0,
        total_cached_boxes: int = 0,
        invalidations: int = 0,
        stale_evictions: int = 0,
        invalidation_counts: dict[str, int] | None = None,
    ) -> TelemetryBridgeReceipt:
        """Capture a witness-verifiable telemetry receipt from a standalone ledger."""
        if not isinstance(ledger, ReadShareLedger):
            raise TypeError(
                f"ledger must be a ReadShareLedger, got {type(ledger).__name__}"
            )
        return _build_receipt(
            ledger=ledger,
            verification_level=self._verification_level,
            prefer_native=self._prefer_native,
            surfaces=surfaces,
            total_cached_boxes=total_cached_boxes,
            invalidations=invalidations,
            stale_evictions=stale_evictions,
            invalidation_counts=invalidation_counts,
        )

    def compare_tiers(
        self,
        tiers: dict[int, SharedGroundingCache | ReadShareLedger],
    ) -> MultiSeatTelemetryReport:
        """Emit a sealed multi-seat scaling report across arbitrary seat counts."""
        if not isinstance(tiers, dict) or not tiers:
            raise ValueError("tiers must be a non-empty dict mapping seat counts to sources")

        validated: list[tuple[int, SharedGroundingCache | ReadShareLedger]] = []
        for raw_seats, source in tiers.items():
            seats = _validate_positive_seat_count(raw_seats)
            if not isinstance(source, (SharedGroundingCache, ReadShareLedger)):
                raise TypeError(
                    f"tiers[{seats}] must be a SharedGroundingCache or ReadShareLedger, "
                    f"got {type(source).__name__}"
                )
            validated.append((seats, source))
        validated.sort(key=lambda item: item[0])

        seat_counts: list[int] = []
        tier_entries: dict[str, ScalingTierTelemetry] = {}
        share_ratios: list[float] = []
        reuse_ratios: list[float] = []
        lifts: list[float] = []
        all_coherent = True
        reported_backend = _STDLIB_BACKEND
        any_native = False

        for seats, source in validated:
            receipt = (
                self.capture_cache(source)
                if isinstance(source, SharedGroundingCache)
                else self.capture_ledger(source)
            )
            comparison = compare_shared_vs_unshared(receipt)
            seat_counts.append(seats)
            tier_entries[str(seats)] = ScalingTierTelemetry(
                seat_count=seats,
                receipt=receipt,
                shared_vs_unshared=comparison,
            )
            share_ratios.append(receipt.share_ratio)
            reuse_ratios.append(receipt.cross_agent_reuse_ratio)
            lifts.append(receipt.read_share_lift)
            if not receipt.coherency_verified:
                all_coherent = False
            if receipt.native_backend_used:
                any_native = True
                reported_backend = receipt.backend
            elif not any_native:
                reported_backend = receipt.backend

        monotonic_share = all(
            share_ratios[i] <= share_ratios[i + 1] for i in range(len(share_ratios) - 1)
        )
        monotonic_reuse = all(
            reuse_ratios[i] <= reuse_ratios[i + 1] for i in range(len(reuse_ratios) - 1)
        )
        superlinear_lift = lifts[-1] > lifts[0]

        unsigned: dict[str, Any] = {
            "schema_version": _TELEMETRY_SCHEMA_VERSION,
            "verification_level": self._verification_level,
            "backend": reported_backend,
            "native_backend_used": any_native,
            "seat_counts": seat_counts,
            "tiers": {k: v.to_dict() for k, v in tier_entries.items()},
            "monotonic_share_ratio": monotonic_share,
            "monotonic_reuse_ratio": monotonic_reuse,
            "superlinear_lift": superlinear_lift,
            "all_tiers_coherent": all_coherent,
        }
        digest = _seal_payload(unsigned)
        return MultiSeatTelemetryReport(
            schema_version=_TELEMETRY_SCHEMA_VERSION,
            verification_level=self._verification_level,
            backend=reported_backend,
            native_backend_used=any_native,
            seat_counts=seat_counts,
            tiers=tier_entries,
            monotonic_share_ratio=monotonic_share,
            monotonic_reuse_ratio=monotonic_reuse,
            superlinear_lift=superlinear_lift,
            all_tiers_coherent=all_coherent,
            witness_sha256=digest,
        )
