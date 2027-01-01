"""Empirical multi-seat (10 -> 100+) real-computer scaling benchmark harness.

Measures fresher/faster/cheaper shared-state compounding deltas across arbitrary
concurrency tiers (with zero invented upper caps), per-seat latency percentiles,
RAM/CPU headroom snapshots, cost-per-seat, and shared-state reuse ratios.

Hard invariants:
- Reuses ``BANNED_HOLLOWING_SHORTCUTS`` and ``VALID_VERIFICATION_TIERS`` from
  ``fractalpus.benchmarks.continuous_e2e_suite`` (Canon Law 1 strict).
- Enforces Honesty Ladder (``unit_verified`` vs ``live_verified``; never inflates).
- Keeps Stage B (``#5610``) explicitly paused (never auto-activates Stage B).
- Zero invented concurrency caps (supports 1, 10, 25, 50, 100+ tiers).
- Deterministic JSON-serializable report dataclasses (``to_dict()`` / ``from_dict()``).
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.benchmarks.continuous_e2e_suite import (
    BANNED_HOLLOWING_SHORTCUTS,
    VALID_VERIFICATION_TIERS,
    _validate_finite_float,
)

SCHEMA_VERSION = "1.0"
STAGE_B_ISSUE = "#5610"
DEFAULT_CONCURRENCY_TIERS: tuple[int, ...] = (1, 10, 25, 50, 100)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{name} must be > 0, got {value}")
    return value


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _nearest_rank_percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    rank = math.ceil((pct / 100.0) * len(sorted_values)) - 1
    idx = max(0, min(len(sorted_values) - 1, rank))
    return float(sorted_values[idx])


@dataclass(frozen=True)
class LatencyPercentiles:
    """Per-seat latency percentile summary in milliseconds."""

    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    mean_ms: float
    sample_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "p50_ms", _validate_finite_float(self.p50_ms, "p50_ms", min_val=0.0))
        object.__setattr__(self, "p95_ms", _validate_finite_float(self.p95_ms, "p95_ms", min_val=0.0))
        object.__setattr__(self, "p99_ms", _validate_finite_float(self.p99_ms, "p99_ms", min_val=0.0))
        object.__setattr__(self, "max_ms", _validate_finite_float(self.max_ms, "max_ms", min_val=0.0))
        object.__setattr__(self, "mean_ms", _validate_finite_float(self.mean_ms, "mean_ms", min_val=0.0))
        object.__setattr__(self, "sample_count", _validate_non_negative_int(self.sample_count, "sample_count"))

    def to_dict(self) -> dict[str, Any]:
        """Serialize latency percentiles to a JSON-friendly dictionary."""
        return {
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "max_ms": self.max_ms,
            "mean_ms": self.mean_ms,
            "sample_count": self.sample_count,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LatencyPercentiles:
        """Deserialize and validate latency percentiles from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"LatencyPercentiles data must be a mapping, got {type(data).__name__}")
        return cls(
            p50_ms=data["p50_ms"],
            p95_ms=data["p95_ms"],
            p99_ms=data["p99_ms"],
            max_ms=data["max_ms"],
            mean_ms=data["mean_ms"],
            sample_count=data["sample_count"],
        )


def compute_latency_percentiles(samples_ms: Sequence[float]) -> LatencyPercentiles:
    """Compute p50, p95, p99, max, and mean latency from millisecond samples."""
    if not samples_ms:
        return LatencyPercentiles(
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            max_ms=0.0,
            mean_ms=0.0,
            sample_count=0,
        )
    validated = [
        _validate_finite_float(sample, f"samples_ms[{idx}]", min_val=0.0)
        for idx, sample in enumerate(samples_ms)
    ]
    ordered = sorted(validated)
    return LatencyPercentiles(
        p50_ms=_nearest_rank_percentile(ordered, 50.0),
        p95_ms=_nearest_rank_percentile(ordered, 95.0),
        p99_ms=_nearest_rank_percentile(ordered, 99.0),
        max_ms=float(ordered[-1]),
        mean_ms=float(sum(ordered) / len(ordered)),
        sample_count=len(ordered),
    )


@dataclass(frozen=True)
class ResourceSnapshot:
    """RAM and CPU headroom snapshot captured during a scaling tier."""

    rss_mb: float | None = None
    available_ram_mb: float | None = None
    cpu_percent: float | None = None
    cpu_count: int = 1
    source: str = "stdlib"

    def __post_init__(self) -> None:
        if self.rss_mb is not None:
            object.__setattr__(self, "rss_mb", _validate_finite_float(self.rss_mb, "rss_mb", min_val=0.0))
        if self.available_ram_mb is not None:
            object.__setattr__(
                self,
                "available_ram_mb",
                _validate_finite_float(self.available_ram_mb, "available_ram_mb", min_val=0.0),
            )
        if self.cpu_percent is not None:
            object.__setattr__(
                self,
                "cpu_percent",
                _validate_finite_float(self.cpu_percent, "cpu_percent", min_val=0.0),
            )
        object.__setattr__(self, "cpu_count", _validate_positive_int(self.cpu_count, "cpu_count"))
        object.__setattr__(self, "source", str(self.source))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this resource snapshot to a JSON-friendly dictionary."""
        return {
            "rss_mb": self.rss_mb,
            "available_ram_mb": self.available_ram_mb,
            "cpu_percent": self.cpu_percent,
            "cpu_count": self.cpu_count,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ResourceSnapshot:
        """Deserialize and validate a resource snapshot from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"ResourceSnapshot data must be a mapping, got {type(data).__name__}")
        return cls(
            rss_mb=data.get("rss_mb"),
            available_ram_mb=data.get("available_ram_mb"),
            cpu_percent=data.get("cpu_percent"),
            cpu_count=data.get("cpu_count", 1),
            source=str(data.get("source", "stdlib")),
        )


def capture_resource_snapshot() -> ResourceSnapshot:
    """Capture current RAM/CPU headroom using optional psutil with stdlib fallback."""
    cpu_count = max(1, os.cpu_count() or 1)
    try:
        import psutil  # type: ignore[import-untyped]

        proc = psutil.Process(os.getpid())
        mem_info = proc.memory_info()
        vmem = psutil.virtual_memory()
        cpu_pct = float(psutil.cpu_percent(interval=None))
        return ResourceSnapshot(
            rss_mb=float(mem_info.rss) / (1024.0 * 1024.0),
            available_ram_mb=float(vmem.available) / (1024.0 * 1024.0),
            cpu_percent=cpu_pct,
            cpu_count=cpu_count,
            source="psutil",
        )
    except Exception:  # noqa: BLE001
        return ResourceSnapshot(
            rss_mb=None,
            available_ram_mb=None,
            cpu_percent=None,
            cpu_count=cpu_count,
            source="stdlib",
        )


@dataclass(frozen=True)
class TierMeasurement:
    """Empirical measurement for a single concurrent-seat scaling tier."""

    seat_count: int
    verification_tier: str
    latency: LatencyPercentiles
    wall_clock_ms: float
    total_cost_usd: float
    cache_hits: int = 0
    cache_misses: int = 0
    hollowing_shortcuts_detected: tuple[str, ...] = ()
    resource_snapshot: ResourceSnapshot = field(default_factory=capture_resource_snapshot)
    recorded_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "seat_count", _validate_positive_int(self.seat_count, "seat_count"))
        if not isinstance(self.verification_tier, str):
            raise TypeError("verification_tier must be a string")
        if not isinstance(self.latency, LatencyPercentiles):
            raise TypeError(f"latency must be a LatencyPercentiles, got {type(self.latency).__name__}")
        object.__setattr__(
            self,
            "wall_clock_ms",
            _validate_finite_float(self.wall_clock_ms, "wall_clock_ms", min_val=0.0),
        )
        object.__setattr__(
            self,
            "total_cost_usd",
            _validate_finite_float(self.total_cost_usd, "total_cost_usd", min_val=0.0),
        )
        object.__setattr__(self, "cache_hits", _validate_non_negative_int(self.cache_hits, "cache_hits"))
        object.__setattr__(self, "cache_misses", _validate_non_negative_int(self.cache_misses, "cache_misses"))
        object.__setattr__(
            self,
            "hollowing_shortcuts_detected",
            tuple(str(s) for s in self.hollowing_shortcuts_detected),
        )
        if not isinstance(self.resource_snapshot, ResourceSnapshot):
            raise TypeError(
                f"resource_snapshot must be a ResourceSnapshot, got {type(self.resource_snapshot).__name__}"
            )
        object.__setattr__(self, "recorded_utc", str(self.recorded_utc))
        object.__setattr__(self, "metadata", dict(self.metadata) if self.metadata is not None else {})

    @property
    def cost_per_seat_usd(self) -> float:
        """Total USD cost divided by seat count."""
        return float(self.total_cost_usd / self.seat_count)

    @property
    def shared_state_reuse_ratio(self) -> float:
        """Fraction of lookups satisfied by shared state cache."""
        total = self.cache_hits + self.cache_misses
        if total == 0:
            return 0.0
        return float(self.cache_hits / total)

    @property
    def throughput_seats_per_sec(self) -> float:
        """Seats completed per second based on tier wall-clock time."""
        if self.wall_clock_ms <= 0.0:
            return 0.0
        return float(self.seat_count / (self.wall_clock_ms / 1000.0))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this tier measurement to a JSON-friendly dictionary."""
        return {
            "seat_count": self.seat_count,
            "verification_tier": self.verification_tier,
            "latency": self.latency.to_dict(),
            "wall_clock_ms": self.wall_clock_ms,
            "total_cost_usd": self.total_cost_usd,
            "cost_per_seat_usd": self.cost_per_seat_usd,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "shared_state_reuse_ratio": self.shared_state_reuse_ratio,
            "throughput_seats_per_sec": self.throughput_seats_per_sec,
            "hollowing_shortcuts_detected": list(self.hollowing_shortcuts_detected),
            "resource_snapshot": self.resource_snapshot.to_dict(),
            "recorded_utc": self.recorded_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TierMeasurement:
        """Deserialize and validate a tier measurement from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"TierMeasurement data must be a mapping, got {type(data).__name__}")
        raw_latency = data["latency"]
        latency = (
            raw_latency
            if isinstance(raw_latency, LatencyPercentiles)
            else LatencyPercentiles.from_dict(raw_latency)
        )
        raw_snapshot = data.get("resource_snapshot")
        snapshot = (
            raw_snapshot
            if isinstance(raw_snapshot, ResourceSnapshot)
            else ResourceSnapshot.from_dict(raw_snapshot)
            if isinstance(raw_snapshot, Mapping)
            else capture_resource_snapshot()
        )
        raw_shortcuts = data.get("hollowing_shortcuts_detected", ())
        if isinstance(raw_shortcuts, (str, bytes)) or not isinstance(raw_shortcuts, Sequence):
            raise TypeError("hollowing_shortcuts_detected must be a sequence of strings")
        raw_meta = data.get("metadata", {})
        if not isinstance(raw_meta, Mapping):
            raise TypeError("metadata must be a mapping")
        return cls(
            seat_count=data["seat_count"],
            verification_tier=data["verification_tier"],
            latency=latency,
            wall_clock_ms=data["wall_clock_ms"],
            total_cost_usd=data["total_cost_usd"],
            cache_hits=data.get("cache_hits", 0),
            cache_misses=data.get("cache_misses", 0),
            hollowing_shortcuts_detected=tuple(str(s) for s in raw_shortcuts),
            resource_snapshot=snapshot,
            recorded_utc=str(data.get("recorded_utc", "")),
            metadata=dict(raw_meta),
        )


@dataclass(frozen=True)
class CompoundingDelta:
    """Compounding fresher/faster/cheaper delta relative to the lowest-seat tier."""

    baseline_seat_count: int
    tier_seat_count: int
    latency_speedup_x: float
    cost_reduction_ratio: float
    throughput_gain_x: float
    shared_state_reuse_delta: float
    fresher_faster_cheaper: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "baseline_seat_count",
            _validate_positive_int(self.baseline_seat_count, "baseline_seat_count"),
        )
        object.__setattr__(
            self,
            "tier_seat_count",
            _validate_positive_int(self.tier_seat_count, "tier_seat_count"),
        )
        object.__setattr__(
            self,
            "latency_speedup_x",
            _validate_finite_float(self.latency_speedup_x, "latency_speedup_x", min_val=0.0),
        )
        object.__setattr__(
            self,
            "cost_reduction_ratio",
            _validate_finite_float(self.cost_reduction_ratio, "cost_reduction_ratio"),
        )
        object.__setattr__(
            self,
            "throughput_gain_x",
            _validate_finite_float(self.throughput_gain_x, "throughput_gain_x", min_val=0.0),
        )
        object.__setattr__(
            self,
            "shared_state_reuse_delta",
            _validate_finite_float(self.shared_state_reuse_delta, "shared_state_reuse_delta"),
        )
        object.__setattr__(self, "fresher_faster_cheaper", bool(self.fresher_faster_cheaper))

    def to_dict(self) -> dict[str, Any]:
        """Serialize this compounding delta to a JSON-friendly dictionary."""
        return {
            "baseline_seat_count": self.baseline_seat_count,
            "tier_seat_count": self.tier_seat_count,
            "latency_speedup_x": self.latency_speedup_x,
            "cost_reduction_ratio": self.cost_reduction_ratio,
            "throughput_gain_x": self.throughput_gain_x,
            "shared_state_reuse_delta": self.shared_state_reuse_delta,
            "fresher_faster_cheaper": self.fresher_faster_cheaper,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompoundingDelta:
        """Deserialize and validate a compounding delta from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"CompoundingDelta data must be a mapping, got {type(data).__name__}")
        return cls(
            baseline_seat_count=data["baseline_seat_count"],
            tier_seat_count=data["tier_seat_count"],
            latency_speedup_x=data["latency_speedup_x"],
            cost_reduction_ratio=data["cost_reduction_ratio"],
            throughput_gain_x=data["throughput_gain_x"],
            shared_state_reuse_delta=data["shared_state_reuse_delta"],
            fresher_faster_cheaper=bool(data["fresher_faster_cheaper"]),
        )


def compute_compounding_deltas(tiers: Sequence[TierMeasurement]) -> tuple[CompoundingDelta, ...]:
    """Compute compounding deltas for every tier relative to the smallest-seat tier."""
    if not tiers:
        return ()
    ordered = sorted(tiers, key=lambda t: t.seat_count)
    baseline = ordered[0]
    deltas: list[CompoundingDelta] = []
    for tier in ordered:
        if baseline.latency.p50_ms > 0.0 and tier.latency.p50_ms > 0.0:
            latency_speedup_x = baseline.latency.p50_ms / tier.latency.p50_ms
        elif baseline.latency.p50_ms == 0.0 and tier.latency.p50_ms == 0.0:
            latency_speedup_x = 1.0
        else:
            latency_speedup_x = 0.0

        if baseline.cost_per_seat_usd > 0.0:
            cost_reduction_ratio = (
                baseline.cost_per_seat_usd - tier.cost_per_seat_usd
            ) / baseline.cost_per_seat_usd
        else:
            cost_reduction_ratio = 0.0

        if baseline.throughput_seats_per_sec > 0.0:
            throughput_gain_x = tier.throughput_seats_per_sec / baseline.throughput_seats_per_sec
        else:
            throughput_gain_x = 1.0 if tier.throughput_seats_per_sec == 0.0 else 0.0

        reuse_delta = tier.shared_state_reuse_ratio - baseline.shared_state_reuse_ratio
        fresher_faster_cheaper = (
            reuse_delta >= 0.0
            and cost_reduction_ratio >= 0.0
            and (latency_speedup_x >= 1.0 or throughput_gain_x >= 1.0)
        )
        deltas.append(
            CompoundingDelta(
                baseline_seat_count=baseline.seat_count,
                tier_seat_count=tier.seat_count,
                latency_speedup_x=latency_speedup_x,
                cost_reduction_ratio=cost_reduction_ratio,
                throughput_gain_x=throughput_gain_x,
                shared_state_reuse_delta=reuse_delta,
                fresher_faster_cheaper=fresher_faster_cheaper,
            )
        )
    return tuple(deltas)


@dataclass(frozen=True)
class MultiSeatScalingReport:
    """Deterministic, JSON-serializable multi-seat scaling benchmark report."""

    schema_version: str
    harness_id: str
    verification_tier: str
    stage_b_paused: bool
    stage_b_issue: str
    canon_law_1_passed: bool
    hollowing_shortcuts_detected: tuple[str, ...]
    tiers: tuple[TierMeasurement, ...]
    compounding_deltas: tuple[CompoundingDelta, ...]
    passed: bool
    reasons: tuple[str, ...]
    summary: str
    recorded_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this scaling report to a JSON-friendly dictionary."""
        return {
            "schema_version": self.schema_version,
            "harness_id": self.harness_id,
            "verification_tier": self.verification_tier,
            "stage_b_paused": self.stage_b_paused,
            "stage_b_issue": self.stage_b_issue,
            "canon_law_1_passed": self.canon_law_1_passed,
            "hollowing_shortcuts_detected": list(self.hollowing_shortcuts_detected),
            "tiers": [t.to_dict() for t in self.tiers],
            "compounding_deltas": [d.to_dict() for d in self.compounding_deltas],
            "passed": self.passed,
            "reasons": list(self.reasons),
            "summary": self.summary,
            "recorded_utc": self.recorded_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MultiSeatScalingReport:
        """Deserialize and validate a scaling report from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"MultiSeatScalingReport data must be a mapping, got {type(data).__name__}")
        raw_tiers = data.get("tiers", ())
        if not isinstance(raw_tiers, Sequence) or isinstance(raw_tiers, (str, bytes)):
            raise TypeError("tiers must be a sequence")
        raw_deltas = data.get("compounding_deltas", ())
        if not isinstance(raw_deltas, Sequence) or isinstance(raw_deltas, (str, bytes)):
            raise TypeError("compounding_deltas must be a sequence")
        raw_shortcuts = data.get("hollowing_shortcuts_detected", ())
        if not isinstance(raw_shortcuts, Sequence) or isinstance(raw_shortcuts, (str, bytes)):
            raise TypeError("hollowing_shortcuts_detected must be a sequence")
        raw_reasons = data.get("reasons", ())
        if not isinstance(raw_reasons, Sequence) or isinstance(raw_reasons, (str, bytes)):
            raise TypeError("reasons must be a sequence")
        raw_meta = data.get("metadata", {})
        if not isinstance(raw_meta, Mapping):
            raise TypeError("metadata must be a mapping")
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            harness_id=str(data["harness_id"]),
            verification_tier=str(data["verification_tier"]),
            stage_b_paused=bool(data["stage_b_paused"]),
            stage_b_issue=str(data.get("stage_b_issue", STAGE_B_ISSUE)),
            canon_law_1_passed=bool(data["canon_law_1_passed"]),
            hollowing_shortcuts_detected=tuple(str(s) for s in raw_shortcuts),
            tiers=tuple(
                t if isinstance(t, TierMeasurement) else TierMeasurement.from_dict(t)
                for t in raw_tiers
            ),
            compounding_deltas=tuple(
                d if isinstance(d, CompoundingDelta) else CompoundingDelta.from_dict(d)
                for d in raw_deltas
            ),
            passed=bool(data["passed"]),
            reasons=tuple(str(r) for r in raw_reasons),
            summary=str(data.get("summary", "")),
            recorded_utc=str(data.get("recorded_utc", "")),
            metadata=dict(raw_meta),
        )


def evaluate_multi_seat_scaling(
    tiers: Sequence[TierMeasurement],
    *,
    harness_id: str = "multi_seat_scaling_harness",
    verification_tier: str = "unit_verified",
    require_live: bool = False,
    stage_b_paused: bool = True,
    metadata: Mapping[str, Any] | None = None,
) -> MultiSeatScalingReport:
    """Evaluate multi-seat scaling measurements against Canon Law 1 and Honesty Ladder."""
    if not isinstance(harness_id, str) or not harness_id.strip():
        raise ValueError("harness_id must be a non-empty string")
    ordered_tiers = tuple(sorted(tiers, key=lambda t: t.seat_count))
    deltas = compute_compounding_deltas(ordered_tiers)
    reasons: list[str] = []

    if verification_tier not in VALID_VERIFICATION_TIERS:
        reasons.append(
            f"unrecognized verification_tier {verification_tier!r}; "
            f"expected one of {sorted(VALID_VERIFICATION_TIERS)}"
        )
    elif require_live and verification_tier != "live_verified":
        reasons.append(
            f"verification_tier {verification_tier!r} cannot satisfy require_live=True; must be 'live_verified'"
        )

    if not stage_b_paused:
        reasons.append(f"Stage B ({STAGE_B_ISSUE}) must remain explicitly paused")

    if not ordered_tiers:
        reasons.append("at least one TierMeasurement is required")

    detected_shortcuts: list[str] = []
    for tier in ordered_tiers:
        if tier.verification_tier not in VALID_VERIFICATION_TIERS:
            reasons.append(
                f"tier seat_count={tier.seat_count} has unrecognized verification_tier "
                f"{tier.verification_tier!r}"
            )
        elif verification_tier == "live_verified" and tier.verification_tier != "live_verified":
            reasons.append(
                f"Honesty Ladder violation: report claims 'live_verified' but "
                f"tier seat_count={tier.seat_count} is {tier.verification_tier!r}"
            )
        for shortcut in tier.hollowing_shortcuts_detected:
            if shortcut in BANNED_HOLLOWING_SHORTCUTS and shortcut not in detected_shortcuts:
                detected_shortcuts.append(shortcut)

    canon_law_1_passed = len(detected_shortcuts) == 0
    if not canon_law_1_passed:
        reasons.append(
            f"Canon Law 1 violation: banned hollowing shortcuts detected: "
            f"{', '.join(detected_shortcuts)}"
        )

    passed = len(reasons) == 0
    tier_list = ",".join(str(t.seat_count) for t in ordered_tiers)
    if passed:
        summary = (
            f"multi-seat scaling benchmark passed "
            f"(harness_id={harness_id}, tiers=[{tier_list}], tier={verification_tier})"
        )
    else:
        summary = (
            f"multi-seat scaling benchmark blocked "
            f"(harness_id={harness_id}, reasons={'; '.join(reasons)})"
        )

    return MultiSeatScalingReport(
        schema_version=SCHEMA_VERSION,
        harness_id=harness_id,
        verification_tier=verification_tier,
        stage_b_paused=stage_b_paused,
        stage_b_issue=STAGE_B_ISSUE,
        canon_law_1_passed=canon_law_1_passed,
        hollowing_shortcuts_detected=tuple(detected_shortcuts),
        tiers=ordered_tiers,
        compounding_deltas=deltas,
        passed=passed,
        reasons=tuple(reasons),
        summary=summary,
        recorded_utc=_utc_now_iso(),
        metadata=dict(metadata) if metadata is not None else {},
    )


def evaluate_multi_seat_scaling_report(
    report: MultiSeatScalingReport | Mapping[str, Any],
    *,
    require_live: bool = False,
) -> MultiSeatScalingReport:
    """Re-validate an existing scaling report object or dict fail-closed."""
    parsed = (
        report
        if isinstance(report, MultiSeatScalingReport)
        else MultiSeatScalingReport.from_dict(report)
    )
    return evaluate_multi_seat_scaling(
        parsed.tiers,
        harness_id=parsed.harness_id,
        verification_tier=parsed.verification_tier,
        require_live=require_live,
        stage_b_paused=parsed.stage_b_paused,
        metadata=parsed.metadata,
    )


def run_multi_seat_scaling_harness(
    runner_fn: Callable[[int], Mapping[str, Any]],
    *,
    seat_tiers: Sequence[int] = DEFAULT_CONCURRENCY_TIERS,
    harness_id: str = "multi_seat_scaling_harness",
    verification_tier: str = "unit_verified",
    require_live: bool = False,
    metadata: Mapping[str, Any] | None = None,
) -> MultiSeatScalingReport:
    """Execute ``runner_fn(seat_count)`` across arbitrary concurrency tiers.

    Each ``runner_fn`` return mapping should contain:
    - ``latency_samples_ms``: sequence of per-seat latencies in ms
    - ``total_cost_usd``: total USD cost for the tier (default 0.0)
    - ``cache_hits``: shared-state cache hits (default 0)
    - ``cache_misses``: shared-state cache misses (default 0)
    - ``hollowing_shortcuts_detected``: optional sequence of shortcut IDs
    - ``wall_clock_ms``: optional override; measured automatically if omitted
    - ``verification_tier``: optional override; defaults to harness ``verification_tier``
    - ``metadata``: optional mapping
    """
    measurements: list[TierMeasurement] = []
    for raw_seats in seat_tiers:
        seat_count = _validate_positive_int(raw_seats, "seat_count")
        t0 = time.perf_counter()
        result = runner_fn(seat_count)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(result, Mapping):
            raise TypeError(f"runner_fn({seat_count}) must return a mapping, got {type(result).__name__}")
        samples = result.get("latency_samples_ms", ())
        latency = compute_latency_percentiles(samples)
        wall_ms = result.get("wall_clock_ms", elapsed_ms)
        measurements.append(
            TierMeasurement(
                seat_count=seat_count,
                verification_tier=str(result.get("verification_tier", verification_tier)),
                latency=latency,
                wall_clock_ms=wall_ms,
                total_cost_usd=result.get("total_cost_usd", 0.0),
                cache_hits=result.get("cache_hits", 0),
                cache_misses=result.get("cache_misses", 0),
                hollowing_shortcuts_detected=tuple(
                    str(s) for s in result.get("hollowing_shortcuts_detected", ())
                ),
                resource_snapshot=capture_resource_snapshot(),
                recorded_utc=_utc_now_iso(),
                metadata=dict(result.get("metadata", {})),
            )
        )
    return evaluate_multi_seat_scaling(
        measurements,
        harness_id=harness_id,
        verification_tier=verification_tier,
        require_live=require_live,
        stage_b_paused=True,
        metadata=metadata,
    )


def run_world_fabric_scaling_benchmark(
    *,
    seat_tiers: Sequence[int] = DEFAULT_CONCURRENCY_TIERS,
    tiles_per_round: int = 4,
    verification_tier: str = "unit_verified",
    require_live: bool = False,
    hosted_jev_latency_ms: float = 220.0,
    hosted_jev_cost_usd: float = 0.0025,
    harness_id: str = "world_fabric_multi_seat_scaling",
    metadata: Mapping[str, Any] | None = None,
) -> MultiSeatScalingReport:
    """Run the World-State Fabric E2E benchmark through ``run_multi_seat_scaling_harness``."""
    from fractalpus.benchmarks.world_fabric_e2e_benchmark import (
        run_world_fabric_e2e_tier,
    )

    tier_results: dict[int, dict[str, Any]] = {}

    def _runner(seat_count: int) -> Mapping[str, Any]:
        tier = run_world_fabric_e2e_tier(
            seat_count,
            tiles_per_round=tiles_per_round,
            verification_tier=verification_tier,
            hosted_jev_latency_ms=hosted_jev_latency_ms,
            hosted_jev_cost_usd=hosted_jev_cost_usd,
        )
        tier_results[seat_count] = tier.to_dict()
        return tier.to_harness_result()

    merged_meta = dict(metadata) if metadata is not None else {}
    report = run_multi_seat_scaling_harness(
        _runner,
        seat_tiers=seat_tiers,
        harness_id=harness_id,
        verification_tier=verification_tier,
        require_live=require_live,
        metadata=merged_meta,
    )
    report_meta = dict(report.metadata)
    report_meta["world_fabric_receipt"] = {
        "schema_version": SCHEMA_VERSION,
        "tiles_per_round": tiles_per_round,
        "hosted_jev_latency_ms": hosted_jev_latency_ms,
        "hosted_jev_cost_usd": hosted_jev_cost_usd,
        "tiers": [tier_results[s] for s in sorted(tier_results)],
    }
    return evaluate_multi_seat_scaling(
        report.tiers,
        harness_id=report.harness_id,
        verification_tier=report.verification_tier,
        require_live=require_live,
        stage_b_paused=report.stage_b_paused,
        metadata=report_meta,
    )


__all__ = [
    "DEFAULT_CONCURRENCY_TIERS",
    "SCHEMA_VERSION",
    "STAGE_B_ISSUE",
    "CompoundingDelta",
    "LatencyPercentiles",
    "MultiSeatScalingReport",
    "ResourceSnapshot",
    "TierMeasurement",
    "capture_resource_snapshot",
    "compute_compounding_deltas",
    "compute_latency_percentiles",
    "evaluate_multi_seat_scaling",
    "evaluate_multi_seat_scaling_report",
    "run_multi_seat_scaling_harness",
    "run_world_fabric_scaling_benchmark",
]
