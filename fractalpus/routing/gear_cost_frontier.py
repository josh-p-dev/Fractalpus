"""Predictive Pareto Gear Cost-Frontier Calibrator.

Computes the exact non-dominated Pareto frontier over quality-vs-cost gear
telemetry with strict fail-closed input validation and zero hardcoded model
identifiers or invented concurrency/cost caps.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .cold_start_prior_calibrator import (
    ColdStartPrior,
    HistoricalArmSummary,
    calibrate_cold_start_prior,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_finite_non_negative(name: str, value: float) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite non-negative float, got bool")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0:
        raise ValueError(f"{name} must be finite and >= 0.0, got {value!r}")
    return numeric


def _validate_quality_unit(name: str, value: float) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite float in [0.0, 1.0], got bool")
    numeric = float(value)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}")
    return numeric


@dataclass(frozen=True)
class GearCostPoint:
    """Single quality-vs-cost telemetry observation for a gear identifier."""

    gear_id: str
    unit_cost_usd: float
    quality_score: float
    latency_ms: float | None = None
    sample_count: int = 1
    observed_at_utc: str = ""

    def __post_init__(self) -> None:
        cleaned_id = str(self.gear_id or "").strip()
        if not cleaned_id:
            raise ValueError("gear_id must be a non-empty string")
        object.__setattr__(self, "gear_id", cleaned_id)
        object.__setattr__(
            self,
            "unit_cost_usd",
            _validate_finite_non_negative("unit_cost_usd", self.unit_cost_usd),
        )
        object.__setattr__(
            self,
            "quality_score",
            _validate_quality_unit("quality_score", self.quality_score),
        )
        if self.latency_ms is not None:
            object.__setattr__(
                self,
                "latency_ms",
                _validate_finite_non_negative("latency_ms", self.latency_ms),
            )
        if isinstance(self.sample_count, bool) or int(self.sample_count) < 1:
            raise ValueError(
                f"sample_count must be an integer >= 1, got {self.sample_count!r}"
            )
        object.__setattr__(self, "sample_count", int(self.sample_count))
        if not self.observed_at_utc:
            object.__setattr__(self, "observed_at_utc", _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear_id": self.gear_id,
            "unit_cost_usd": self.unit_cost_usd,
            "quality_score": self.quality_score,
            "latency_ms": self.latency_ms,
            "sample_count": self.sample_count,
            "observed_at_utc": self.observed_at_utc,
        }


@dataclass(frozen=True)
class ParetoFrontierResult:
    """Result of computing the non-dominated Pareto gear cost frontier."""

    frontier: tuple[GearCostPoint, ...]
    dominated: tuple[GearCostPoint, ...]
    pruned_reasons: dict[str, str]
    calibrated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "frontier": [pt.to_dict() for pt in self.frontier],
            "dominated": [pt.to_dict() for pt in self.dominated],
            "pruned_reasons": dict(self.pruned_reasons),
            "calibrated_at_utc": self.calibrated_at_utc,
        }


def _strictly_dominates(candidate: GearCostPoint, other: GearCostPoint) -> bool:
    """Return True iff candidate strictly dominates other in (cost, quality)."""
    return (
        candidate.unit_cost_usd <= other.unit_cost_usd
        and candidate.quality_score >= other.quality_score
        and (
            candidate.unit_cost_usd < other.unit_cost_usd
            or candidate.quality_score > other.quality_score
        )
    )


def _point_sort_key(point: GearCostPoint) -> tuple[float, float, float, str]:
    latency_key = point.latency_ms if point.latency_ms is not None else math.inf
    return (point.unit_cost_usd, -point.quality_score, latency_key, point.gear_id)


def compute_pareto_gear_frontier(
    points: Iterable[GearCostPoint],
) -> ParetoFrontierResult:
    """Compute the exact non-dominated Pareto frontier over quality vs cost.

    Raises ``ValueError`` if any point fails validation (negative or non-finite
    cost, quality outside ``[0.0, 1.0]``, negative/non-finite latency,
    ``sample_count < 1``, or empty ``gear_id``).
    """
    validated: list[GearCostPoint] = []
    for item in points:
        if not isinstance(item, GearCostPoint):
            raise TypeError(f"Expected GearCostPoint, got {type(item).__name__}")
        validated.append(
            GearCostPoint(
                gear_id=item.gear_id,
                unit_cost_usd=item.unit_cost_usd,
                quality_score=item.quality_score,
                latency_ms=item.latency_ms,
                sample_count=item.sample_count,
                observed_at_utc=item.observed_at_utc,
            )
        )

    ordered = sorted(validated, key=_point_sort_key)
    frontier: list[GearCostPoint] = []
    dominated: list[GearCostPoint] = []
    pruned_reasons: dict[str, str] = {}

    for candidate in ordered:
        dominator: GearCostPoint | None = None
        for existing in frontier:
            if _strictly_dominates(existing, candidate):
                dominator = existing
                break
        if dominator is not None:
            dominated.append(candidate)
            pruned_reasons[candidate.gear_id] = (
                f"strictly_dominated_by:{dominator.gear_id}"
                f"(cost={dominator.unit_cost_usd},quality={dominator.quality_score})"
            )
        else:
            frontier.append(candidate)

    frontier.sort(key=_point_sort_key)
    dominated.sort(key=_point_sort_key)

    return ParetoFrontierResult(
        frontier=tuple(frontier),
        dominated=tuple(dominated),
        pruned_reasons=pruned_reasons,
        calibrated_at_utc=_utc_now_iso(),
    )


def select_frontier_gear(
    frontier_or_points: ParetoFrontierResult | Iterable[GearCostPoint],
    *,
    min_quality: float | None = None,
    max_unit_cost_usd: float | None = None,
) -> GearCostPoint | None:
    """Select the optimal Pareto-frontier gear satisfying caller constraints.

    - If ``min_quality`` is provided (with or without ``max_unit_cost_usd``),
      selects the lowest-cost satisfying frontier gear (tie-break highest quality).
    - If only ``max_unit_cost_usd`` is provided, selects the highest-quality
      satisfying frontier gear (tie-break lowest cost).
    - If neither is provided, returns the lowest-cost frontier gear (or ``None``).
    - Returns ``None`` if no frontier gear satisfies the constraints.
    """
    if min_quality is not None:
        min_quality = _validate_quality_unit("min_quality", min_quality)
    if max_unit_cost_usd is not None:
        max_unit_cost_usd = _validate_finite_non_negative(
            "max_unit_cost_usd", max_unit_cost_usd
        )

    if isinstance(frontier_or_points, ParetoFrontierResult):
        candidates = frontier_or_points.frontier
    else:
        candidates = compute_pareto_gear_frontier(frontier_or_points).frontier

    satisfying = [
        pt
        for pt in candidates
        if (min_quality is None or pt.quality_score >= min_quality)
        and (max_unit_cost_usd is None or pt.unit_cost_usd <= max_unit_cost_usd)
    ]
    if not satisfying:
        return None

    if min_quality is None and max_unit_cost_usd is not None:
        return min(
            satisfying,
            key=lambda pt: (
                -pt.quality_score,
                pt.unit_cost_usd,
                pt.latency_ms if pt.latency_ms is not None else math.inf,
                pt.gear_id,
            ),
        )

    return min(satisfying, key=_point_sort_key)


def build_cold_start_gear_point(
    gear_id: str,
    history: Iterable[HistoricalArmSummary],
    *,
    tier: str,
    context_key: str,
    base_alpha: float = 1.0,
    base_beta: float = 1.0,
    damping_factor: float = 0.25,
    prior_strength_scale: float = 10.0,
    default_unit_cost_usd: float = 0.0,
    latency_ms: float | None = None,
) -> tuple[GearCostPoint, ColdStartPrior]:
    """Calibrate a cold-start prior and project it onto a ``GearCostPoint``."""
    prior = calibrate_cold_start_prior(
        history,
        tier=tier,
        context_key=context_key,
        base_alpha=base_alpha,
        base_beta=base_beta,
        damping_factor=damping_factor,
        prior_strength_scale=prior_strength_scale,
        default_unit_cost_usd=default_unit_cost_usd,
    )
    point = GearCostPoint(
        gear_id=gear_id,
        unit_cost_usd=prior.prior_expected_cost_usd,
        quality_score=prior.expected_quality,
        latency_ms=latency_ms,
        sample_count=max(1, math.ceil(prior.effective_sample_weight)),
        observed_at_utc=prior.calibrated_at_utc,
    )
    return point, prior


__all__ = [
    "ColdStartPrior",
    "GearCostPoint",
    "HistoricalArmSummary",
    "ParetoFrontierResult",
    "build_cold_start_gear_point",
    "calibrate_cold_start_prior",
    "compute_pareto_gear_frontier",
    "select_frontier_gear",
]
