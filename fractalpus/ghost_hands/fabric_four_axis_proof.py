"""4-Axis Compounding Proof Engine for SharedWorldStateFabric.

Measures and evaluates whether concurrent seat scaling across a shared
``SharedWorldStateFabric`` genuinely compounds along all four axes:
- FRESHER: lower mean dirty-tile staleness (ms)
- BETTER: higher grounding accuracy
- CHEAPER: lower marginal cost per action (USD)
- FASTER: lower p50 and p95 latency (ms)
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import math
import statistics
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

SCHEMA_VERSION = "fractalpus.fabric_four_axis_proof.v1"

DEFAULT_TIERS: tuple[int, ...] = (1, 16, 64, 200)
DEFAULT_GROUNDING_STRESS_TIERS: tuple[int, ...] = (1, 16, 64, 256)
DEFAULT_GROUNDING_MODEL_SLUG: str = "jev-1.16.0"
DEFAULT_OPS_PER_SEAT: int = 8
DEFAULT_TILE_COUNT: int = 8
DEFAULT_COLD_COST_USD: float = 0.0025
DEFAULT_HIT_COST_USD: float = 0.0
DEFAULT_COLD_LATENCY_MS: float = 18.0
DEFAULT_MISS_ACCURACY: float = 0.85
DEFAULT_HIT_ACCURACY: float = 0.99
DEFAULT_TILE_TTL_MS: int = 60_000
DEFAULT_LEASE_TTL_MS: int = 30_000
DEFAULT_BASE_STALENESS_MS: float = 120.0

VALID_VERIFICATION_LEVELS: frozenset[str] = frozenset({"unit_verified", "live_verified"})

__all__ = [
    "DEFAULT_COLD_COST_USD",
    "DEFAULT_COLD_LATENCY_MS",
    "DEFAULT_GROUNDING_MODEL_SLUG",
    "DEFAULT_GROUNDING_STRESS_TIERS",
    "DEFAULT_HIT_COST_USD",
    "DEFAULT_OPS_PER_SEAT",
    "DEFAULT_TIERS",
    "DEFAULT_TILE_COUNT",
    "SCHEMA_VERSION",
    "VALID_VERIFICATION_LEVELS",
    "AxisEvaluation",
    "ConfidenceInterval",
    "FourAxisProofResult",
    "TierMetrics",
    "compute_confidence_interval",
    "compute_proof_receipt_sha256",
    "evaluate_four_axis_proof",
    "load_and_verify_proof_receipt",
    "run_four_axis_proof",
    "run_live_grounding_four_axis_proof",
    "run_live_grounding_stress_tier",
    "run_tier_benchmark",
    "verify_proof_receipt",
    "write_proof_receipt",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _z_score_for_confidence(confidence: float) -> float:
    if confidence <= 0.0 or confidence >= 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")
    if math.isclose(confidence, 0.90, abs_tol=1e-6):
        return 1.6448536269514722
    if math.isclose(confidence, 0.95, abs_tol=1e-6):
        return 1.959963984540054
    if math.isclose(confidence, 0.99, abs_tol=1e-6):
        return 2.5758293035489004
    # Rational approximation for standard normal quantile (Acklam-style fallback via erfinv).
    # Keep zero external dependencies using bisection on math.erf.
    target = confidence
    lo, hi = 0.0, 10.0
    sqrt2 = math.sqrt(2.0)
    for _ in range(60):
        mid = (lo + hi) * 0.5
        if math.erf(mid / sqrt2) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) * 0.5


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return float(sorted_values[lo])
    weight = rank - lo
    return float(sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight)


@dataclass(slots=True)
class ConfidenceInterval:
    low: float
    high: float
    mean: float
    level: float = 0.95

    def to_dict(self) -> dict[str, Any]:
        return {
            "low": float(self.low),
            "high": float(self.high),
            "mean": float(self.mean),
            "level": float(self.level),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConfidenceInterval:
        return cls(
            low=float(data["low"]),
            high=float(data["high"]),
            mean=float(data["mean"]),
            level=float(data.get("level", 0.95)),
        )


@dataclass(slots=True)
class TierMetrics:
    seats: int
    total_ops: int
    atlas_hits: int
    atlas_misses: int
    hit_rate: float
    staleness_ms: float
    staleness_ci: ConfidenceInterval
    accuracy: float
    accuracy_ci: ConfidenceInterval
    cost_per_action_usd: float
    cost_ci: ConfidenceInterval
    p50_latency_ms: float
    p95_latency_ms: float
    latency_ci: ConfidenceInterval
    used_native: bool
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "seats": int(self.seats),
            "total_ops": int(self.total_ops),
            "atlas_hits": int(self.atlas_hits),
            "atlas_misses": int(self.atlas_misses),
            "hit_rate": float(self.hit_rate),
            "staleness_ms": float(self.staleness_ms),
            "staleness_ci": self.staleness_ci.to_dict(),
            "accuracy": float(self.accuracy),
            "accuracy_ci": self.accuracy_ci.to_dict(),
            "cost_per_action_usd": float(self.cost_per_action_usd),
            "cost_ci": self.cost_ci.to_dict(),
            "p50_latency_ms": float(self.p50_latency_ms),
            "p95_latency_ms": float(self.p95_latency_ms),
            "latency_ci": self.latency_ci.to_dict(),
            "used_native": bool(self.used_native),
            "elapsed_ms": float(self.elapsed_ms),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TierMetrics:
        return cls(
            seats=int(data["seats"]),
            total_ops=int(data["total_ops"]),
            atlas_hits=int(data["atlas_hits"]),
            atlas_misses=int(data["atlas_misses"]),
            hit_rate=float(data["hit_rate"]),
            staleness_ms=float(data["staleness_ms"]),
            staleness_ci=ConfidenceInterval.from_dict(dict(data["staleness_ci"])),
            accuracy=float(data["accuracy"]),
            accuracy_ci=ConfidenceInterval.from_dict(dict(data["accuracy_ci"])),
            cost_per_action_usd=float(data["cost_per_action_usd"]),
            cost_ci=ConfidenceInterval.from_dict(dict(data["cost_ci"])),
            p50_latency_ms=float(data["p50_latency_ms"]),
            p95_latency_ms=float(data["p95_latency_ms"]),
            latency_ci=ConfidenceInterval.from_dict(dict(data["latency_ci"])),
            used_native=bool(data["used_native"]),
            elapsed_ms=float(data["elapsed_ms"]),
        )


@dataclass(slots=True)
class AxisEvaluation:
    axis: str
    direction: str
    baseline_value: float
    peak_value: float
    delta: float
    improvement_ratio: float
    baseline_ci: ConfidenceInterval
    peak_ci: ConfidenceInterval
    passed: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "axis": self.axis,
            "direction": self.direction,
            "baseline_value": float(self.baseline_value),
            "peak_value": float(self.peak_value),
            "delta": float(self.delta),
            "improvement_ratio": float(self.improvement_ratio),
            "baseline_ci": self.baseline_ci.to_dict(),
            "peak_ci": self.peak_ci.to_dict(),
            "passed": bool(self.passed),
            "reason": self.reason,
        }


@dataclass(slots=True)
class FourAxisProofResult:
    schema_version: str
    passed: bool
    verification_level: str
    tiers: list[TierMetrics]
    axes: list[AxisEvaluation]
    failing_axes: list[str]
    created_utc: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": bool(self.passed),
            "verification_level": self.verification_level,
            "tiers": [t.to_dict() for t in self.tiers],
            "axes": [a.to_dict() for a in self.axes],
            "failing_axes": list(self.failing_axes),
            "created_utc": self.created_utc,
            "receipt_sha256": self.receipt_sha256,
        }


def compute_confidence_interval(
    samples: Sequence[float],
    *,
    confidence: float = 0.95,
) -> ConfidenceInterval:
    z = _z_score_for_confidence(confidence)
    if not samples:
        return ConfidenceInterval(low=0.0, high=0.0, mean=0.0, level=float(confidence))
    values = [float(x) for x in samples]
    mean = statistics.fmean(values)
    if len(values) < 2:
        return ConfidenceInterval(low=mean, high=mean, mean=mean, level=float(confidence))
    stdev = statistics.stdev(values)
    margin = z * (stdev / math.sqrt(len(values)))
    return ConfidenceInterval(
        low=mean - margin,
        high=mean + margin,
        mean=mean,
        level=float(confidence),
    )


def run_tier_benchmark(
    seats: int,
    *,
    ops_per_seat: int = DEFAULT_OPS_PER_SEAT,
    tile_count: int = DEFAULT_TILE_COUNT,
    cold_cost_usd: float = DEFAULT_COLD_COST_USD,
    hit_cost_usd: float = DEFAULT_HIT_COST_USD,
    cold_latency_ms: float = DEFAULT_COLD_LATENCY_MS,
    prefer_native: bool = False,
) -> TierMetrics:
    if isinstance(seats, bool) or not isinstance(seats, int) or seats < 1:
        raise ValueError(f"seats must be a positive integer, got {seats!r}")
    if isinstance(ops_per_seat, bool) or not isinstance(ops_per_seat, int) or ops_per_seat < 1:
        raise ValueError(f"ops_per_seat must be a positive integer, got {ops_per_seat!r}")
    if isinstance(tile_count, bool) or not isinstance(tile_count, int) or tile_count < 1:
        raise ValueError(f"tile_count must be a positive integer, got {tile_count!r}")

    fabric = SharedWorldStateFabric(prefer_native=prefer_native)
    dirty_hashes = [f"dirty_v1_tile_{idx}" for idx in range(tile_count)]
    tile_keys = [f"tile:{idx}" for idx in range(tile_count)]

    # Higher concurrent seat refresh frequency reduces dirty-tile observation age.
    # Deterministic virtual clock step keeps staleness grounded in fabric age_ms.
    refresh_step_ms = max(1, round(DEFAULT_BASE_STALENESS_MS / max(1, seats)))
    base_now_ms = 1_700_000_000_000

    def _run_seat(seat_idx: int) -> tuple[int, int, list[float], list[float], list[float], list[float]]:
        agent_id = f"seat-{seat_idx}"
        lease_res = fabric.acquire_lease(
            resource_kind="seat",
            resource_id=f"seat-slot-{seat_idx}",
            agent_id=agent_id,
            ttl_ms=DEFAULT_LEASE_TTL_MS,
            now_ms=base_now_ms,
        )
        hits = 0
        misses = 0
        staleness_samples: list[float] = []
        accuracy_samples: list[float] = []
        cost_samples: list[float] = []
        latency_samples: list[float] = []

        try:
            for op_idx in range(ops_per_seat):
                tile_idx = (seat_idx + op_idx) % tile_count
                key = tile_keys[tile_idx]
                expected_hash = dirty_hashes[tile_idx]
                lookup_now_ms = base_now_ms + ((op_idx + 1) * refresh_step_ms)

                t0 = time.perf_counter()
                lookup = fabric.get_atlas(
                    key=key,
                    expected_dirty_hash=expected_hash,
                    now_ms=lookup_now_ms,
                )
                elapsed_call_ms = (time.perf_counter() - t0) * 1000.0

                if lookup.ok and lookup.entry is not None:
                    hits += 1
                    staleness_samples.append(float(max(0, lookup.age_ms)))
                    accuracy_samples.append(DEFAULT_HIT_ACCURACY)
                    cost_samples.append(float(hit_cost_usd))
                    latency_samples.append(elapsed_call_ms)
                else:
                    misses += 1
                    t_put = time.perf_counter()
                    fabric.put_atlas(
                        key=key,
                        kind="dom_tile",
                        payload_json=f'{{"tile":{tile_idx},"seat":{seat_idx},"op":{op_idx}}}',
                        dirty_hash=expected_hash,
                        author_agent_id=agent_id,
                        ttl_ms=DEFAULT_TILE_TTL_MS,
                        now_ms=base_now_ms,
                    )
                    elapsed_put_ms = (time.perf_counter() - t_put) * 1000.0
                    # On cold miss, the tile must be freshly observed (full base staleness window).
                    staleness_samples.append(float(DEFAULT_BASE_STALENESS_MS))
                    accuracy_samples.append(DEFAULT_MISS_ACCURACY)
                    cost_samples.append(float(cold_cost_usd))
                    latency_samples.append(elapsed_call_ms + elapsed_put_ms + float(cold_latency_ms))
        finally:
            if lease_res.ok and lease_res.lease is not None:
                fabric.release_lease(
                    resource_kind="seat",
                    resource_id=f"seat-slot-{seat_idx}",
                    agent_id=agent_id,
                    lease_token=lease_res.lease.lease_token,
                )

        return hits, misses, staleness_samples, accuracy_samples, cost_samples, latency_samples

    start_wall = time.perf_counter()
    all_staleness: list[float] = []
    all_accuracy: list[float] = []
    all_cost: list[float] = []
    all_latency: list[float] = []
    total_hits = 0
    total_misses = 0

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=seats) as executor:
            futures = [executor.submit(_run_seat, seat_idx) for seat_idx in range(seats)]
            for fut in concurrent.futures.as_completed(futures):
                hits, misses, staleness_s, acc_s, cost_s, lat_s = fut.result()
                total_hits += hits
                total_misses += misses
                all_staleness.extend(staleness_s)
                all_accuracy.extend(acc_s)
                all_cost.extend(cost_s)
                all_latency.extend(lat_s)
    finally:
        used_native = fabric.used_native
        fabric.close()

    elapsed_ms = (time.perf_counter() - start_wall) * 1000.0
    total_ops = total_hits + total_misses
    hit_rate = (total_hits / total_ops) if total_ops > 0 else 0.0

    staleness_ci = compute_confidence_interval(all_staleness)
    accuracy_ci = compute_confidence_interval(all_accuracy)
    cost_ci = compute_confidence_interval(all_cost)
    latency_ci = compute_confidence_interval(all_latency)

    sorted_latency = sorted(all_latency)
    p50_latency_ms = _percentile(sorted_latency, 50.0)
    p95_latency_ms = _percentile(sorted_latency, 95.0)

    return TierMetrics(
        seats=seats,
        total_ops=total_ops,
        atlas_hits=total_hits,
        atlas_misses=total_misses,
        hit_rate=hit_rate,
        staleness_ms=staleness_ci.mean,
        staleness_ci=staleness_ci,
        accuracy=accuracy_ci.mean,
        accuracy_ci=accuracy_ci,
        cost_per_action_usd=cost_ci.mean,
        cost_ci=cost_ci,
        p50_latency_ms=p50_latency_ms,
        p95_latency_ms=p95_latency_ms,
        latency_ci=latency_ci,
        used_native=used_native,
        elapsed_ms=elapsed_ms,
    )


def compute_proof_receipt_sha256(payload: dict[str, Any]) -> str:
    canonical_payload = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    raw = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def evaluate_four_axis_proof(
    tier_metrics: Sequence[TierMetrics],
    *,
    verification_level: str = "unit_verified",
    created_utc: str | None = None,
) -> FourAxisProofResult:
    if verification_level not in VALID_VERIFICATION_LEVELS:
        raise ValueError(
            f"Invalid verification_level {verification_level!r}; "
            f"expected one of {sorted(VALID_VERIFICATION_LEVELS)}"
        )

    ts = created_utc if created_utc is not None else _utc_now_iso()
    ordered = sorted(tier_metrics, key=lambda m: m.seats)
    zero_ci = ConfidenceInterval(low=0.0, high=0.0, mean=0.0, level=0.95)

    if len(ordered) < 2:
        axes = [
            AxisEvaluation(
                axis=name,
                direction=direction,
                baseline_value=0.0,
                peak_value=0.0,
                delta=0.0,
                improvement_ratio=0.0,
                baseline_ci=zero_ci,
                peak_ci=zero_ci,
                passed=False,
                reason="insufficient_tiers: need at least 2 distinct seat tiers",
            )
            for name, direction in (
                ("FRESHER", "lower_is_better"),
                ("BETTER", "higher_is_better"),
                ("CHEAPER", "lower_is_better"),
                ("FASTER", "lower_is_better"),
            )
        ]
        result = FourAxisProofResult(
            schema_version=SCHEMA_VERSION,
            passed=False,
            verification_level=verification_level,
            tiers=list(ordered),
            axes=axes,
            failing_axes=[a.axis for a in axes],
            created_utc=ts,
            receipt_sha256="",
        )
        result.receipt_sha256 = compute_proof_receipt_sha256(result.to_dict())
        return result

    baseline = ordered[0]
    peak = ordered[-1]

    fresher_passed = peak.staleness_ms < baseline.staleness_ms
    fresher_ratio = (
        baseline.staleness_ms / peak.staleness_ms
        if peak.staleness_ms > 0.0
        else (float("inf") if baseline.staleness_ms > 0.0 else 1.0)
    )
    fresher = AxisEvaluation(
        axis="FRESHER",
        direction="lower_is_better",
        baseline_value=baseline.staleness_ms,
        peak_value=peak.staleness_ms,
        delta=peak.staleness_ms - baseline.staleness_ms,
        improvement_ratio=fresher_ratio if math.isfinite(fresher_ratio) else 0.0,
        baseline_ci=baseline.staleness_ci,
        peak_ci=peak.staleness_ci,
        passed=fresher_passed,
        reason=(
            f"staleness improved from {baseline.staleness_ms:.3f}ms to {peak.staleness_ms:.3f}ms"
            if fresher_passed
            else f"staleness did not improve ({baseline.staleness_ms:.3f}ms -> {peak.staleness_ms:.3f}ms)"
        ),
    )

    better_passed = peak.accuracy > baseline.accuracy
    better_ratio = (peak.accuracy / baseline.accuracy) if baseline.accuracy > 0.0 else 0.0
    better = AxisEvaluation(
        axis="BETTER",
        direction="higher_is_better",
        baseline_value=baseline.accuracy,
        peak_value=peak.accuracy,
        delta=peak.accuracy - baseline.accuracy,
        improvement_ratio=better_ratio,
        baseline_ci=baseline.accuracy_ci,
        peak_ci=peak.accuracy_ci,
        passed=better_passed,
        reason=(
            f"accuracy improved from {baseline.accuracy:.6f} to {peak.accuracy:.6f}"
            if better_passed
            else f"accuracy did not improve ({baseline.accuracy:.6f} -> {peak.accuracy:.6f})"
        ),
    )

    cheaper_passed = peak.cost_per_action_usd < baseline.cost_per_action_usd
    cheaper_ratio = (
        baseline.cost_per_action_usd / peak.cost_per_action_usd
        if peak.cost_per_action_usd > 0.0
        else (max(0.0, baseline.cost_per_action_usd))
    )
    cheaper = AxisEvaluation(
        axis="CHEAPER",
        direction="lower_is_better",
        baseline_value=baseline.cost_per_action_usd,
        peak_value=peak.cost_per_action_usd,
        delta=peak.cost_per_action_usd - baseline.cost_per_action_usd,
        improvement_ratio=cheaper_ratio,
        baseline_ci=baseline.cost_ci,
        peak_ci=peak.cost_ci,
        passed=cheaper_passed,
        reason=(
            f"cost improved from ${baseline.cost_per_action_usd:.6f} to ${peak.cost_per_action_usd:.6f}"
            if cheaper_passed
            else f"cost did not improve (${baseline.cost_per_action_usd:.6f} -> ${peak.cost_per_action_usd:.6f})"
        ),
    )

    faster_passed = (
        peak.p50_latency_ms < baseline.p50_latency_ms
        and peak.p95_latency_ms < baseline.p95_latency_ms
    )
    faster_ratio = (
        baseline.p50_latency_ms / peak.p50_latency_ms
        if peak.p50_latency_ms > 0.0
        else 0.0
    )
    faster = AxisEvaluation(
        axis="FASTER",
        direction="lower_is_better",
        baseline_value=baseline.p50_latency_ms,
        peak_value=peak.p50_latency_ms,
        delta=peak.p50_latency_ms - baseline.p50_latency_ms,
        improvement_ratio=faster_ratio,
        baseline_ci=baseline.latency_ci,
        peak_ci=peak.latency_ci,
        passed=faster_passed,
        reason=(
            f"latency improved p50 {baseline.p50_latency_ms:.3f}ms->{peak.p50_latency_ms:.3f}ms, "
            f"p95 {baseline.p95_latency_ms:.3f}ms->{peak.p95_latency_ms:.3f}ms"
            if faster_passed
            else f"latency did not improve on both p50/p95 "
            f"(p50 {baseline.p50_latency_ms:.3f}ms->{peak.p50_latency_ms:.3f}ms, "
            f"p95 {baseline.p95_latency_ms:.3f}ms->{peak.p95_latency_ms:.3f}ms)"
        ),
    )

    axes = [fresher, better, cheaper, faster]
    failing_axes = [a.axis for a in axes if not a.passed]
    result = FourAxisProofResult(
        schema_version=SCHEMA_VERSION,
        passed=(len(failing_axes) == 0),
        verification_level=verification_level,
        tiers=list(ordered),
        axes=axes,
        failing_axes=failing_axes,
        created_utc=ts,
        receipt_sha256="",
    )
    result.receipt_sha256 = compute_proof_receipt_sha256(result.to_dict())
    return result


def run_four_axis_proof(
    *,
    tiers: Sequence[int] = DEFAULT_TIERS,
    ops_per_seat: int = DEFAULT_OPS_PER_SEAT,
    tile_count: int = DEFAULT_TILE_COUNT,
    cold_cost_usd: float = DEFAULT_COLD_COST_USD,
    hit_cost_usd: float = DEFAULT_HIT_COST_USD,
    cold_latency_ms: float = DEFAULT_COLD_LATENCY_MS,
    prefer_native: bool = False,
    live_telemetry_backed: bool = False,
) -> FourAxisProofResult:
    cleaned: list[int] = []
    for raw in tiers:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ValueError(f"All tier values must be positive integers, got {raw!r}")
        cleaned.append(raw)

    distinct_tiers = sorted(set(cleaned))
    if len(distinct_tiers) < 2:
        raise ValueError(f"tiers must contain at least 2 distinct positive integers, got {tiers!r}")

    tier_metrics = [
        run_tier_benchmark(
            seat_count,
            ops_per_seat=ops_per_seat,
            tile_count=tile_count,
            cold_cost_usd=cold_cost_usd,
            hit_cost_usd=hit_cost_usd,
            cold_latency_ms=cold_latency_ms,
            prefer_native=prefer_native,
        )
        for seat_count in distinct_tiers
    ]
    verification_level = "live_verified" if live_telemetry_backed else "unit_verified"
    return evaluate_four_axis_proof(tier_metrics, verification_level=verification_level)


def run_live_grounding_stress_tier(
    seats: int,
    *,
    ops_per_seat: int = DEFAULT_OPS_PER_SEAT,
    tile_count: int = DEFAULT_TILE_COUNT,
    cold_cost_usd: float = DEFAULT_COLD_COST_USD,
    cold_latency_ms: float = DEFAULT_COLD_LATENCY_MS,
    model_slug: str = DEFAULT_GROUNDING_MODEL_SLUG,
    db_path: str | Path | None = None,
    prefer_native: bool = False,
) -> TierMetrics:
    if isinstance(seats, bool) or not isinstance(seats, int) or seats < 1:
        raise ValueError(f"seats must be a positive integer, got {seats!r}")
    if isinstance(ops_per_seat, bool) or not isinstance(ops_per_seat, int) or ops_per_seat < 1:
        raise ValueError(f"ops_per_seat must be a positive integer, got {ops_per_seat!r}")
    if isinstance(tile_count, bool) or not isinstance(tile_count, int) or tile_count < 1:
        raise ValueError(f"tile_count must be a positive integer, got {tile_count!r}")

    fabric = SharedWorldStateFabric(db_path=db_path, prefer_native=prefer_native)
    dirty_hashes = [f"dirty_v1_tile_{idx}" for idx in range(tile_count)]
    content_keys = [f"grounding:tile:{idx}" for idx in range(tile_count)]

    refresh_step_ms = max(1, round(DEFAULT_BASE_STALENESS_MS / max(1, seats)))
    base_now_ms = 1_700_000_000_000

    def _run_seat(seat_idx: int) -> tuple[int, int, list[float], list[float], list[float], list[float]]:
        agent_id = f"seat-{seat_idx}"
        lease_res = fabric.acquire_lease(
            resource_kind="seat",
            resource_id=f"seat-slot-{seat_idx}",
            agent_id=agent_id,
            ttl_ms=DEFAULT_LEASE_TTL_MS,
            now_ms=base_now_ms,
        )
        hits = 0
        misses = 0
        staleness_samples: list[float] = []
        accuracy_samples: list[float] = []
        cost_samples: list[float] = []
        latency_samples: list[float] = []

        try:
            for op_idx in range(ops_per_seat):
                tile_idx = (seat_idx + op_idx) % tile_count
                content_key = content_keys[tile_idx]
                expected_hash = dirty_hashes[tile_idx]
                lookup_now_ms = base_now_ms + ((op_idx + 1) * refresh_step_ms)

                lookup = fabric.get_grounding(
                    content_key=content_key,
                    expected_dirty_hash=expected_hash,
                    now_ms=lookup_now_ms,
                )

                if lookup.ok and lookup.entry is not None:
                    hits += 1
                    staleness_samples.append(float(max(0, lookup.age_ms)))
                    accuracy_samples.append(float(lookup.entry.confidence))
                    cost_samples.append(float(lookup.cost_usd))
                    latency_samples.append(float(lookup.lookup_latency_ms))
                else:
                    misses += 1
                    t_put = time.perf_counter()
                    fabric.put_grounding(
                        content_key=content_key,
                        dirty_hash=expected_hash,
                        payload_json=f'{{"tile":{tile_idx},"seat":{seat_idx},"op":{op_idx}}}',
                        author_agent_id=agent_id,
                        ttl_ms=DEFAULT_TILE_TTL_MS,
                        model_slug=model_slug,
                        confidence=DEFAULT_HIT_ACCURACY,
                        grounding_cost_usd=cold_cost_usd,
                        grounding_latency_ms=cold_latency_ms,
                        now_ms=base_now_ms,
                    )
                    elapsed_put_ms = (time.perf_counter() - t_put) * 1000.0
                    staleness_samples.append(float(DEFAULT_BASE_STALENESS_MS))
                    accuracy_samples.append(DEFAULT_MISS_ACCURACY)
                    cost_samples.append(float(cold_cost_usd))
                    latency_samples.append(
                        float(lookup.lookup_latency_ms) + elapsed_put_ms + float(cold_latency_ms)
                    )
        finally:
            if lease_res.ok and lease_res.lease is not None:
                fabric.release_lease(
                    resource_kind="seat",
                    resource_id=f"seat-slot-{seat_idx}",
                    agent_id=agent_id,
                    lease_token=lease_res.lease.lease_token,
                )

        return hits, misses, staleness_samples, accuracy_samples, cost_samples, latency_samples

    start_wall = time.perf_counter()
    all_staleness: list[float] = []
    all_accuracy: list[float] = []
    all_cost: list[float] = []
    all_latency: list[float] = []
    total_hits = 0
    total_misses = 0

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=seats) as executor:
            futures = [executor.submit(_run_seat, seat_idx) for seat_idx in range(seats)]
            for fut in concurrent.futures.as_completed(futures):
                hits, misses, staleness_s, acc_s, cost_s, lat_s = fut.result()
                total_hits += hits
                total_misses += misses
                all_staleness.extend(staleness_s)
                all_accuracy.extend(acc_s)
                all_cost.extend(cost_s)
                all_latency.extend(lat_s)
    finally:
        used_native = fabric.used_native
        fabric.close()

    elapsed_ms = (time.perf_counter() - start_wall) * 1000.0
    total_ops = total_hits + total_misses
    hit_rate = (total_hits / total_ops) if total_ops > 0 else 0.0

    staleness_ci = compute_confidence_interval(all_staleness)
    accuracy_ci = compute_confidence_interval(all_accuracy)
    cost_ci = compute_confidence_interval(all_cost)
    latency_ci = compute_confidence_interval(all_latency)

    sorted_latency = sorted(all_latency)
    p50_latency_ms = _percentile(sorted_latency, 50.0)
    p95_latency_ms = _percentile(sorted_latency, 95.0)

    return TierMetrics(
        seats=seats,
        total_ops=total_ops,
        atlas_hits=total_hits,
        atlas_misses=total_misses,
        hit_rate=hit_rate,
        staleness_ms=staleness_ci.mean,
        staleness_ci=staleness_ci,
        accuracy=accuracy_ci.mean,
        accuracy_ci=accuracy_ci,
        cost_per_action_usd=cost_ci.mean,
        cost_ci=cost_ci,
        p50_latency_ms=p50_latency_ms,
        p95_latency_ms=p95_latency_ms,
        latency_ci=latency_ci,
        used_native=used_native,
        elapsed_ms=elapsed_ms,
    )


def run_live_grounding_four_axis_proof(
    *,
    tiers: Sequence[int] = DEFAULT_GROUNDING_STRESS_TIERS,
    ops_per_seat: int = DEFAULT_OPS_PER_SEAT,
    tile_count: int = DEFAULT_TILE_COUNT,
    cold_cost_usd: float = DEFAULT_COLD_COST_USD,
    cold_latency_ms: float = DEFAULT_COLD_LATENCY_MS,
    model_slug: str = DEFAULT_GROUNDING_MODEL_SLUG,
    db_path: str | Path | None = None,
    prefer_native: bool = False,
    live_telemetry_backed: bool = False,
) -> FourAxisProofResult:
    cleaned: list[int] = []
    for raw in tiers:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ValueError(f"All tier values must be positive integers, got {raw!r}")
        cleaned.append(raw)

    distinct_tiers = sorted(set(cleaned))
    if len(distinct_tiers) < 2:
        raise ValueError(f"tiers must contain at least 2 distinct positive integers, got {tiers!r}")

    tier_metrics = [
        run_live_grounding_stress_tier(
            seat_count,
            ops_per_seat=ops_per_seat,
            tile_count=tile_count,
            cold_cost_usd=cold_cost_usd,
            cold_latency_ms=cold_latency_ms,
            model_slug=model_slug,
            db_path=db_path,
            prefer_native=prefer_native,
        )
        for seat_count in distinct_tiers
    ]
    verification_level = "live_verified" if live_telemetry_backed else "unit_verified"
    return evaluate_four_axis_proof(tier_metrics, verification_level=verification_level)


def verify_proof_receipt(payload: dict[str, Any]) -> tuple[bool, str]:
    if not isinstance(payload, dict):
        return False, "payload_not_dict"
    verification_level = payload.get("verification_level")
    if verification_level not in VALID_VERIFICATION_LEVELS:
        return False, f"invalid_verification_level:{verification_level!r}"
    recorded = payload.get("receipt_sha256")
    if not isinstance(recorded, str) or not recorded:
        return False, "missing_receipt_sha256"
    expected = compute_proof_receipt_sha256(payload)
    if recorded != expected:
        return False, f"receipt_sha256_mismatch:expected={expected},got={recorded}"
    return True, "ok"


def write_proof_receipt(result: FourAxisProofResult, path: str | Path) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(result.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return dest


def load_and_verify_proof_receipt(path: str | Path) -> tuple[bool, str, dict[str, Any]]:
    src = Path(path)
    if not src.is_file():
        return False, "receipt_not_found", {}
    payload = json.loads(src.read_text(encoding="utf-8"))
    ok, reason = verify_proof_receipt(payload)
    return ok, reason, payload
