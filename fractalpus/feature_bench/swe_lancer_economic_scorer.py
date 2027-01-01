"""SWE-Lancer Economic-Value Frontier Scorer (#2159, Part of #2126).

Pure-stdlib economic scoring module that ranks autonomous engineering systems
by verified deliverable value, compute/rework costs, risk-adjusted net ROI
(Sharpe ratio, profit factor), difficulty tier breakdowns, and anytime-valid
paired betting e-values against a baseline.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = "1.0"
E_VALUE_DOMINANCE_THRESHOLD = 20.0
DEFAULT_EPSILON = 1e-9

_EXP_LOG_CEILING = 700.0
_BET_FRACTION_UPPER = 0.85
_BET_VARIANCE_FLOOR = 0.05


def _require_finite_float(value: Any, name: str, *, allow_negative: bool = True) -> float:
    """Validate and convert *value* to a finite float."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a real number, not bool")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be convertible to float, got {value!r}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and numeric < 0.0:
        raise ValueError(f"{name} must be non-negative, got {numeric}")
    return numeric


def _safe_finite(value: float, default: float = 0.0) -> float:
    """Return *value* as a float when finite, otherwise *default*."""
    return float(value) if math.isfinite(value) else default


@dataclass(frozen=True)
class DifficultyTier:
    """Economic difficulty tier defined by verified deliverable value in USD."""

    tier_id: str
    label: str
    min_value_usd: float
    max_value_usd: float | None
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier_id": self.tier_id,
            "label": self.label,
            "min_value_usd": self.min_value_usd,
            "max_value_usd": self.max_value_usd,
            "description": self.description,
        }


DIFFICULTY_TIERS: dict[str, DifficultyTier] = {
    "bugfix_50": DifficultyTier(
        tier_id="bugfix_50",
        label="$50 bugfix",
        min_value_usd=0.0,
        max_value_usd=100.0,
        description="Targeted bug fixes, regression patches, and small single-file changes.",
    ),
    "feature_500": DifficultyTier(
        tier_id="feature_500",
        label="$500 feature",
        min_value_usd=100.0,
        max_value_usd=1000.0,
        description="Multi-file feature implementations, integrations, and API additions.",
    ),
    "systems_5000": DifficultyTier(
        tier_id="systems_5000",
        label="$5,000+ systems architecture",
        min_value_usd=1000.0,
        max_value_usd=None,
        description="Cross-subsystem refactors, architecture migrations, and high-value reliability work.",
    ),
}


def classify_difficulty_tier(deliverable_value_usd: float) -> str:
    """Classify a task deliverable value (USD) into a built-in difficulty tier."""
    value = _require_finite_float(
        deliverable_value_usd,
        "deliverable_value_usd",
        allow_negative=False,
    )
    if value < 100.0:
        return "bugfix_50"
    if value < 1000.0:
        return "feature_500"
    return "systems_5000"


@dataclass(frozen=True)
class EconomicTaskRecord:
    """Single task evaluation record with verified value and incurred economic cost."""

    task_id: str
    system_id: str
    verified_deliverable_value_usd: float
    compute_api_cost_usd: float
    rework_penalty_usd: float = 0.0
    difficulty_tier: str = ""
    passed: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
    regression_penalty_usd: float = 0.0
    wall_clock_seconds: float = 0.0

    def __post_init__(self) -> None:
        val = _require_finite_float(
            self.verified_deliverable_value_usd,
            "verified_deliverable_value_usd",
            allow_negative=False,
        )
        cost = _require_finite_float(
            self.compute_api_cost_usd,
            "compute_api_cost_usd",
            allow_negative=False,
        )
        rework = _require_finite_float(
            self.rework_penalty_usd,
            "rework_penalty_usd",
            allow_negative=False,
        )
        regression = _require_finite_float(
            self.regression_penalty_usd,
            "regression_penalty_usd",
            allow_negative=False,
        )
        wall_clock = _require_finite_float(
            self.wall_clock_seconds,
            "wall_clock_seconds",
            allow_negative=False,
        )
        object.__setattr__(self, "verified_deliverable_value_usd", val)
        object.__setattr__(self, "compute_api_cost_usd", cost)
        object.__setattr__(self, "rework_penalty_usd", rework)
        object.__setattr__(self, "regression_penalty_usd", regression)
        object.__setattr__(self, "wall_clock_seconds", wall_clock)
        object.__setattr__(self, "passed", bool(self.passed))
        if not self.difficulty_tier or not self.difficulty_tier.strip():
            object.__setattr__(self, "difficulty_tier", classify_difficulty_tier(val))

    @property
    def realized_value_usd(self) -> float:
        return self.verified_deliverable_value_usd if self.passed else 0.0

    @property
    def total_cost_usd(self) -> float:
        return self.compute_api_cost_usd + self.rework_penalty_usd + self.regression_penalty_usd

    @property
    def net_economic_roi_usd(self) -> float:
        return self.realized_value_usd - self.total_cost_usd

    @property
    def net_roi_per_hour_usd(self) -> float:
        if self.wall_clock_seconds <= 0.0:
            return 0.0
        hours = self.wall_clock_seconds / 3600.0
        return _safe_finite(self.net_economic_roi_usd / max(hours, DEFAULT_EPSILON), 0.0)

    @property
    def value_per_dollar(self) -> float:
        if self.realized_value_usd <= 0.0:
            return 0.0
        return _safe_finite(
            self.realized_value_usd / max(self.compute_api_cost_usd, DEFAULT_EPSILON),
            0.0,
        )

    @property
    def roi_ratio(self) -> float:
        total_cost = self.total_cost_usd
        net_roi = self.net_economic_roi_usd
        if total_cost <= 0.0 and net_roi == 0.0:
            return 0.0
        return _safe_finite(net_roi / max(total_cost, DEFAULT_EPSILON), 0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "system_id": self.system_id,
            "verified_deliverable_value_usd": self.verified_deliverable_value_usd,
            "compute_api_cost_usd": self.compute_api_cost_usd,
            "rework_penalty_usd": self.rework_penalty_usd,
            "regression_penalty_usd": self.regression_penalty_usd,
            "wall_clock_seconds": self.wall_clock_seconds,
            "difficulty_tier": self.difficulty_tier,
            "passed": self.passed,
            "metadata": dict(self.metadata),
            "realized_value_usd": self.realized_value_usd,
            "total_cost_usd": self.total_cost_usd,
            "net_economic_roi_usd": self.net_economic_roi_usd,
            "net_roi_per_hour_usd": self.net_roi_per_hour_usd,
            "value_per_dollar": self.value_per_dollar,
            "roi_ratio": self.roi_ratio,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EconomicTaskRecord:
        raw_meta = data.get("metadata")
        meta_copy = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return cls(
            task_id=str(data["task_id"]),
            system_id=str(data["system_id"]),
            verified_deliverable_value_usd=data["verified_deliverable_value_usd"],
            compute_api_cost_usd=data["compute_api_cost_usd"],
            rework_penalty_usd=data.get("rework_penalty_usd", 0.0),
            difficulty_tier=str(data.get("difficulty_tier", "")),
            passed=bool(data.get("passed", True)),
            metadata=meta_copy,
            regression_penalty_usd=data.get("regression_penalty_usd", 0.0),
            wall_clock_seconds=data.get("wall_clock_seconds", 0.0),
        )


@dataclass(frozen=True)
class TierEconomicSummary:
    """Aggregated economic metrics for a single difficulty tier."""

    tier_id: str
    task_count: int
    passed_count: int
    pass_rate: float
    gross_verified_value_usd: float
    total_compute_cost_usd: float
    total_rework_penalty_usd: float
    net_economic_roi_usd: float
    mean_net_roi_usd: float
    std_net_roi_usd: float
    value_per_dollar: float
    roi_ratio: float
    sharpe_ratio: float
    profit_factor: float
    total_regression_penalty_usd: float = 0.0
    total_wall_clock_seconds: float = 0.0
    net_roi_per_shipped_capability_usd: float = 0.0
    net_roi_per_hour_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier_id": self.tier_id,
            "task_count": self.task_count,
            "passed_count": self.passed_count,
            "pass_rate": self.pass_rate,
            "gross_verified_value_usd": self.gross_verified_value_usd,
            "total_compute_cost_usd": self.total_compute_cost_usd,
            "total_rework_penalty_usd": self.total_rework_penalty_usd,
            "total_regression_penalty_usd": self.total_regression_penalty_usd,
            "total_wall_clock_seconds": self.total_wall_clock_seconds,
            "net_economic_roi_usd": self.net_economic_roi_usd,
            "net_roi_per_shipped_capability_usd": self.net_roi_per_shipped_capability_usd,
            "net_roi_per_hour_usd": self.net_roi_per_hour_usd,
            "mean_net_roi_usd": self.mean_net_roi_usd,
            "std_net_roi_usd": self.std_net_roi_usd,
            "value_per_dollar": self.value_per_dollar,
            "roi_ratio": self.roi_ratio,
            "sharpe_ratio": self.sharpe_ratio,
            "profit_factor": self.profit_factor,
        }


@dataclass(frozen=True)
class AnytimeEValueResult:
    """Result of a strictly predictable paired betting e-process dominance test."""

    e_value: float
    log_e_value: float
    threshold: float
    alpha: float
    dominant: bool
    n_pairs: int
    mean_delta_usd: float
    wealth_trajectory: list[float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "e_value": self.e_value,
            "log_e_value": self.log_e_value,
            "threshold": self.threshold,
            "alpha": self.alpha,
            "dominant": self.dominant,
            "n_pairs": self.n_pairs,
            "mean_delta_usd": self.mean_delta_usd,
            "wealth_trajectory": list(self.wealth_trajectory),
        }


@dataclass(frozen=True)
class EconomicScoreReport:
    """Full economic frontier evaluation report for one system."""

    schema_version: str
    system_id: str
    task_count: int
    passed_count: int
    pass_rate: float
    gross_verified_value_usd: float
    total_compute_cost_usd: float
    total_rework_penalty_usd: float
    net_economic_roi_usd: float
    mean_net_roi_usd: float
    std_net_roi_usd: float
    value_per_dollar: float
    roi_ratio: float
    sharpe_ratio: float
    profit_factor: float
    tiers: dict[str, TierEconomicSummary]
    dominance: AnytimeEValueResult | None = None
    total_regression_penalty_usd: float = 0.0
    total_wall_clock_seconds: float = 0.0
    net_roi_per_shipped_capability_usd: float = 0.0
    net_roi_per_hour_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "system_id": self.system_id,
            "task_count": self.task_count,
            "passed_count": self.passed_count,
            "pass_rate": self.pass_rate,
            "gross_verified_value_usd": self.gross_verified_value_usd,
            "total_compute_cost_usd": self.total_compute_cost_usd,
            "total_rework_penalty_usd": self.total_rework_penalty_usd,
            "total_regression_penalty_usd": self.total_regression_penalty_usd,
            "total_wall_clock_seconds": self.total_wall_clock_seconds,
            "net_economic_roi_usd": self.net_economic_roi_usd,
            "net_roi_per_shipped_capability_usd": self.net_roi_per_shipped_capability_usd,
            "net_roi_per_hour_usd": self.net_roi_per_hour_usd,
            "mean_net_roi_usd": self.mean_net_roi_usd,
            "std_net_roi_usd": self.std_net_roi_usd,
            "value_per_dollar": self.value_per_dollar,
            "roi_ratio": self.roi_ratio,
            "sharpe_ratio": self.sharpe_ratio,
            "profit_factor": self.profit_factor,
            "tiers": {tid: summary.to_dict() for tid, summary in self.tiers.items()},
            "dominance": self.dominance.to_dict() if self.dominance is not None else None,
        }


@dataclass(frozen=True)
class LeaderboardEntry:
    """Ranked system entry on the SWE-Lancer economic-value leaderboard."""

    rank: int
    system_id: str
    net_economic_roi_usd: float
    value_per_dollar: float
    sharpe_ratio: float
    profit_factor: float
    pass_rate: float
    e_value_vs_baseline: float | None
    dominant_vs_baseline: bool
    report: EconomicScoreReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "system_id": self.system_id,
            "net_economic_roi_usd": self.net_economic_roi_usd,
            "value_per_dollar": self.value_per_dollar,
            "sharpe_ratio": self.sharpe_ratio,
            "profit_factor": self.profit_factor,
            "pass_rate": self.pass_rate,
            "e_value_vs_baseline": self.e_value_vs_baseline,
            "dominant_vs_baseline": self.dominant_vs_baseline,
            "report": self.report.to_dict(),
        }


def compute_sharpe_ratio(values: Sequence[float]) -> tuple[float, float, float]:
    """Compute ``(mean, std, sharpe)`` using sample std (``ddof=1``) when ``len >= 2``.

    Values are normalized by ``max(abs(v))`` before squaring so extreme finite
    inputs (e.g. ``1e200``) cannot trigger ``OverflowError`` or NaN/Inf.
    Returns ``(0.0, 0.0, 0.0)`` for empty inputs and ``sharpe = 0.0`` when
    sample standard deviation is at or below ``DEFAULT_EPSILON``.
    """
    n = len(values)
    if n == 0:
        return (0.0, 0.0, 0.0)
    numeric = [_require_finite_float(v, f"values[{idx}]") for idx, v in enumerate(values)]
    scale = max(abs(x) for x in numeric)
    if scale == 0.0:
        return (0.0, 0.0, 0.0)
    scaled = [x / scale for x in numeric]
    mean_scaled = sum(scaled) / n
    mean = _safe_finite(mean_scaled * scale, 0.0)
    if n < 2:
        return (mean, 0.0, 0.0)
    variance_scaled = sum((x - mean_scaled) ** 2 for x in scaled) / (n - 1)
    std_scaled = math.sqrt(max(variance_scaled, 0.0))
    std = _safe_finite(std_scaled * scale, 0.0)
    sharpe = (
        _safe_finite(mean_scaled / std_scaled, 0.0)
        if std_scaled > 0.0 and std > DEFAULT_EPSILON
        else 0.0
    )
    return (mean, std, sharpe)


def compute_profit_factor(
    records: Sequence[EconomicTaskRecord],
    *,
    epsilon: float = DEFAULT_EPSILON,
) -> float:
    """Compute ratio of gross realized value to total compute and rework costs."""
    safe_eps = _require_finite_float(epsilon, "epsilon", allow_negative=False)
    if safe_eps <= 0.0:
        safe_eps = DEFAULT_EPSILON
    gross_verified_gains = sum(r.realized_value_usd for r in records)
    gross_losses_and_costs = sum(r.total_cost_usd for r in records)
    if gross_verified_gains == 0.0:
        return 0.0
    return round(_safe_finite(gross_verified_gains / max(gross_losses_and_costs, safe_eps), 0.0), 6)


def compute_anytime_e_value(
    candidate_net_usd: Sequence[float],
    baseline_net_usd: Sequence[float],
    *,
    threshold: float = E_VALUE_DOMINANCE_THRESHOLD,
    loss_bound_usd: float | None = None,
    loss_bounds_usd: Sequence[float] | None = None,
) -> AnytimeEValueResult:
    """Compute a strictly predictable (``F_{i-1}``-measurable) linear betting e-process.

    Tests paired economic deltas ``d_i = candidate_i - baseline_i`` against the
    null hypothesis ``E[d_i | F_{i-1}] <= 0`` under a predeclared downside bound
    ``d_i >= -B_i`` (``B_i > 0``). Uses the exact linear wealth multiplier
    ``1 + lam_{i-1} * (d_i / B_i)`` with ``lam_{i-1} in [0, 0.85]``, guaranteeing
    a valid non-negative supermartingale.
    """
    if len(candidate_net_usd) != len(baseline_net_usd):
        raise ValueError(
            "candidate_net_usd and baseline_net_usd must have equal length "
            f"({len(candidate_net_usd)} != {len(baseline_net_usd)})"
        )
    safe_threshold = _require_finite_float(threshold, "threshold", allow_negative=False)
    if safe_threshold <= 0.0:
        raise ValueError(f"threshold must be positive, got {threshold}")

    alpha = round(1.0 / max(safe_threshold, 1.0), 6)
    n_pairs = len(candidate_net_usd)
    if n_pairs == 0:
        return AnytimeEValueResult(
            e_value=1.0,
            log_e_value=0.0,
            threshold=safe_threshold,
            alpha=alpha,
            dominant=False,
            n_pairs=0,
            mean_delta_usd=0.0,
            wealth_trajectory=[],
        )

    if loss_bound_usd is not None and loss_bounds_usd is not None:
        raise ValueError("Specify only one of loss_bound_usd or loss_bounds_usd")
    if loss_bound_usd is None and loss_bounds_usd is None:
        raise ValueError(
            "loss_bound_usd (or loss_bounds_usd) is required as a positive "
            "predeclared downside bound for anytime-valid e-value testing"
        )

    if loss_bound_usd is not None:
        scalar_bound = _require_finite_float(
            loss_bound_usd,
            "loss_bound_usd",
            allow_negative=False,
        )
        if scalar_bound <= 0.0:
            raise ValueError(f"loss_bound_usd must be positive, got {loss_bound_usd}")
        bounds = [scalar_bound] * n_pairs
    else:
        assert loss_bounds_usd is not None
        if len(loss_bounds_usd) != n_pairs:
            raise ValueError(
                "loss_bounds_usd must have same length as candidate_net_usd "
                f"({len(loss_bounds_usd)} != {n_pairs})"
            )
        bounds = []
        for idx, raw_b in enumerate(loss_bounds_usd):
            b_val = _require_finite_float(
                raw_b,
                f"loss_bounds_usd[{idx}]",
                allow_negative=False,
            )
            if b_val <= 0.0:
                raise ValueError(f"loss_bounds_usd[{idx}] must be positive, got {raw_b}")
            bounds.append(b_val)

    log_e = 0.0
    wealth_trajectory: list[float] = []
    running_mean_r = 0.0
    m2_r = 0.0
    running_var_r = 0.0
    sum_deltas = 0.0

    for i, (cand_raw, base_raw, bound) in enumerate(
        zip(candidate_net_usd, baseline_net_usd, bounds),
        start=1,
    ):
        cand = _require_finite_float(cand_raw, f"candidate_net_usd[{i - 1}]")
        base = _require_finite_float(base_raw, f"baseline_net_usd[{i - 1}]")
        delta = cand - base
        if delta < -bound:
            raise ValueError(
                f"Observation delta {delta} at index {i - 1} violates "
                f"predeclared downside bound -{bound}"
            )
        sum_deltas += delta
        r_i = delta / bound

        # Predictable (F_{i-1}-measurable) Kelly betting fraction in [0.0, 0.85]
        lam_prev = (
            0.0
            if i == 1
            else min(
                _BET_FRACTION_UPPER,
                max(0.0, running_mean_r / max(running_var_r, _BET_VARIANCE_FLOOR)),
            )
        )

        # Exact linear supermartingale wealth update: 1 + lam * (d_i / B_i) >= 0.15 > 0
        log_e += math.log1p(lam_prev * r_i)
        wealth_trajectory.append(_safe_finite(math.exp(min(log_e, _EXP_LOG_CEILING)), 1.0))

        # Update running statistics strictly after observing step i
        delta_r = r_i - running_mean_r
        running_mean_r += delta_r / i
        delta2_r = r_i - running_mean_r
        m2_r += delta_r * delta2_r
        running_var_r = (m2_r / (i - 1)) if i >= 2 else 0.0

    e_value = _safe_finite(math.exp(min(log_e, _EXP_LOG_CEILING)), 1.0)
    mean_delta = _safe_finite(sum_deltas / n_pairs, 0.0)
    return AnytimeEValueResult(
        e_value=e_value,
        log_e_value=_safe_finite(log_e, 0.0),
        threshold=safe_threshold,
        alpha=alpha,
        dominant=e_value >= safe_threshold,
        n_pairs=n_pairs,
        mean_delta_usd=mean_delta,
        wealth_trajectory=wealth_trajectory,
    )


def _summarize_tier(tier_id: str, records: Sequence[EconomicTaskRecord]) -> TierEconomicSummary:
    task_count = len(records)
    passed_count = sum(1 for r in records if r.passed)
    pass_rate = (passed_count / task_count) if task_count > 0 else 0.0
    gross_verified = sum(r.realized_value_usd for r in records)
    total_compute = sum(r.compute_api_cost_usd for r in records)
    total_rework = sum(r.rework_penalty_usd for r in records)
    total_regression = sum(r.regression_penalty_usd for r in records)
    total_wall_clock = sum(r.wall_clock_seconds for r in records)
    net_roi = sum(r.net_economic_roi_usd for r in records)
    mean_roi, std_roi, sharpe = compute_sharpe_ratio([r.net_economic_roi_usd for r in records])
    value_per_dollar = (
        _safe_finite(gross_verified / max(total_compute, DEFAULT_EPSILON), 0.0)
        if gross_verified > 0.0
        else 0.0
    )
    total_cost = total_compute + total_rework + total_regression
    roi_ratio = (
        _safe_finite(net_roi / max(total_cost, DEFAULT_EPSILON), 0.0)
        if total_cost > 0.0 or net_roi != 0.0
        else 0.0
    )
    net_roi_per_shipped = (
        _safe_finite(net_roi / passed_count, 0.0) if passed_count > 0 else 0.0
    )
    net_roi_per_hour = (
        _safe_finite(net_roi / max(total_wall_clock / 3600.0, DEFAULT_EPSILON), 0.0)
        if total_wall_clock > 0.0
        else 0.0
    )
    profit_factor = compute_profit_factor(records)
    return TierEconomicSummary(
        tier_id=tier_id,
        task_count=task_count,
        passed_count=passed_count,
        pass_rate=_safe_finite(pass_rate, 0.0),
        gross_verified_value_usd=_safe_finite(gross_verified, 0.0),
        total_compute_cost_usd=_safe_finite(total_compute, 0.0),
        total_rework_penalty_usd=_safe_finite(total_rework, 0.0),
        net_economic_roi_usd=_safe_finite(net_roi, 0.0),
        mean_net_roi_usd=mean_roi,
        std_net_roi_usd=std_roi,
        value_per_dollar=value_per_dollar,
        roi_ratio=roi_ratio,
        sharpe_ratio=sharpe,
        profit_factor=profit_factor,
        total_regression_penalty_usd=_safe_finite(total_regression, 0.0),
        total_wall_clock_seconds=_safe_finite(total_wall_clock, 0.0),
        net_roi_per_shipped_capability_usd=net_roi_per_shipped,
        net_roi_per_hour_usd=net_roi_per_hour,
    )


def score_economic_records(
    records: Sequence[EconomicTaskRecord],
    *,
    baseline_records: Sequence[EconomicTaskRecord] | None = None,
    system_id: str | None = None,
    dominance_threshold: float = E_VALUE_DOMINANCE_THRESHOLD,
    loss_bound_usd: float | None = None,
) -> EconomicScoreReport:
    """Score a system's task records across all difficulty tiers and optional baseline."""
    distinct_systems = {r.system_id for r in records}
    if len(distinct_systems) > 1:
        raise ValueError(f"Mixed system_id values in records: {sorted(distinct_systems)}")
    if system_id is not None and system_id.strip() and records:
        actual_system = next(iter(distinct_systems))
        if actual_system != system_id:
            raise ValueError(
                f"system_id mismatch: expected {system_id!r}, got {actual_system!r}"
            )

    cand_by_task: dict[str, EconomicTaskRecord] = {}
    for rec in records:
        if rec.task_id in cand_by_task:
            raise ValueError(f"Duplicate task_id detected: {rec.task_id!r}")
        cand_by_task[rec.task_id] = rec

    resolved_system_id = (
        system_id
        if system_id is not None
        else (records[0].system_id if records else "unknown")
    )

    by_tier: dict[str, list[EconomicTaskRecord]] = {tier_id: [] for tier_id in DIFFICULTY_TIERS}
    for rec in records:
        by_tier.setdefault(rec.difficulty_tier, []).append(rec)

    tiers = {tier_id: _summarize_tier(tier_id, tier_recs) for tier_id, tier_recs in by_tier.items()}
    overall = _summarize_tier("__overall__", records)

    dominance: AnytimeEValueResult | None = None
    if baseline_records is not None:
        distinct_base = {r.system_id for r in baseline_records}
        if len(distinct_base) > 1:
            raise ValueError(
                f"Mixed system_id values in baseline_records: {sorted(distinct_base)}"
            )
        base_by_task: dict[str, EconomicTaskRecord] = {}
        for rec in baseline_records:
            if rec.task_id in base_by_task:
                raise ValueError(
                    f"Duplicate task_id detected in baseline_records: {rec.task_id!r}"
                )
            base_by_task[rec.task_id] = rec

        common_task_ids = sorted(set(cand_by_task) & set(base_by_task))
        cand_net = [cand_by_task[tid].net_economic_roi_usd for tid in common_task_ids]
        base_net = [base_by_task[tid].net_economic_roi_usd for tid in common_task_ids]
        if loss_bound_usd is not None:
            dominance = compute_anytime_e_value(
                cand_net,
                base_net,
                threshold=dominance_threshold,
                loss_bound_usd=loss_bound_usd,
            )
        else:
            # Strictly pre-outcome per-task bounds derived only from deliverable values
            pre_outcome_bounds = [
                max(
                    2.0
                    * max(
                        cand_by_task[tid].verified_deliverable_value_usd,
                        base_by_task[tid].verified_deliverable_value_usd,
                    ),
                    100.0,
                )
                for tid in common_task_ids
            ]
            dominance = compute_anytime_e_value(
                cand_net,
                base_net,
                threshold=dominance_threshold,
                loss_bounds_usd=pre_outcome_bounds if common_task_ids else None,
            )

    return EconomicScoreReport(
        schema_version=SCHEMA_VERSION,
        system_id=resolved_system_id,
        task_count=overall.task_count,
        passed_count=overall.passed_count,
        pass_rate=overall.pass_rate,
        gross_verified_value_usd=overall.gross_verified_value_usd,
        total_compute_cost_usd=overall.total_compute_cost_usd,
        total_rework_penalty_usd=overall.total_rework_penalty_usd,
        net_economic_roi_usd=overall.net_economic_roi_usd,
        mean_net_roi_usd=overall.mean_net_roi_usd,
        std_net_roi_usd=overall.std_net_roi_usd,
        value_per_dollar=overall.value_per_dollar,
        roi_ratio=overall.roi_ratio,
        sharpe_ratio=overall.sharpe_ratio,
        profit_factor=overall.profit_factor,
        tiers=tiers,
        dominance=dominance,
        total_regression_penalty_usd=overall.total_regression_penalty_usd,
        total_wall_clock_seconds=overall.total_wall_clock_seconds,
        net_roi_per_shipped_capability_usd=overall.net_roi_per_shipped_capability_usd,
        net_roi_per_hour_usd=overall.net_roi_per_hour_usd,
    )


def build_leaderboard(
    records_by_system: Mapping[str, Sequence[EconomicTaskRecord]] | Sequence[EconomicTaskRecord],
    *,
    baseline_system_id: str | None = None,
    baseline_records: Sequence[EconomicTaskRecord] | None = None,
    dominance_threshold: float = E_VALUE_DOMINANCE_THRESHOLD,
    loss_bound_usd: float | None = None,
) -> list[LeaderboardEntry]:
    """Build a ranked economic-value leaderboard across candidate systems."""
    grouped: dict[str, list[EconomicTaskRecord]]
    if isinstance(records_by_system, Mapping):
        grouped = {str(sys_id): list(recs) for sys_id, recs in records_by_system.items()}
    else:
        grouped_default: dict[str, list[EconomicTaskRecord]] = defaultdict(list)
        for rec in records_by_system:
            grouped_default[rec.system_id].append(rec)
        grouped = dict(grouped_default)

    resolved_baseline: Sequence[EconomicTaskRecord] | None = baseline_records
    if resolved_baseline is None and baseline_system_id is not None:
        resolved_baseline = grouped.get(baseline_system_id)

    reports = [
        score_economic_records(
            recs,
            baseline_records=resolved_baseline,
            system_id=sys_id,
            dominance_threshold=dominance_threshold,
            loss_bound_usd=loss_bound_usd,
        )
        for sys_id, recs in grouped.items()
    ]

    reports.sort(
        key=lambda r: (
            r.net_economic_roi_usd,
            r.sharpe_ratio,
            r.profit_factor,
            r.dominance.e_value if r.dominance is not None else -1.0,
        ),
        reverse=True,
    )

    entries: list[LeaderboardEntry] = []
    for idx, report in enumerate(reports, start=1):
        e_val = report.dominance.e_value if report.dominance is not None else None
        dominant = report.dominance.dominant if report.dominance is not None else False
        entries.append(
            LeaderboardEntry(
                rank=idx,
                system_id=report.system_id,
                net_economic_roi_usd=report.net_economic_roi_usd,
                value_per_dollar=report.value_per_dollar,
                sharpe_ratio=report.sharpe_ratio,
                profit_factor=report.profit_factor,
                pass_rate=report.pass_rate,
                e_value_vs_baseline=e_val,
                dominant_vs_baseline=dominant,
                report=report,
            )
        )
    return entries


def build_demo_economic_dataset() -> tuple[dict[str, list[EconomicTaskRecord]], list[EconomicTaskRecord]]:
    """Build a deterministic realistic SWE-Lancer dataset across all three tiers.

    Returns ``(systems_records, baseline_records)`` where ``fractalpus-swarm``
    strictly dominates ``single-agent-baseline`` with e-value >= 20.0.
    """
    task_specs: list[tuple[str, float]] = [
        ("bugfix-01", 45.0),
        ("bugfix-02", 50.0),
        ("bugfix-03", 55.0),
        ("bugfix-04", 60.0),
        ("bugfix-05", 75.0),
        ("bugfix-06", 85.0),
        ("feature-01", 320.0),
        ("feature-02", 450.0),
        ("feature-03", 500.0),
        ("feature-04", 620.0),
        ("feature-05", 750.0),
        ("feature-06", 880.0),
        ("systems-01", 2400.0),
        ("systems-02", 3500.0),
        ("systems-03", 4800.0),
        ("systems-04", 5000.0),
        ("systems-05", 6200.0),
        ("systems-06", 7500.0),
    ]

    # (passed, compute_cost_usd, rework_penalty_usd) per task index
    swarm_outcomes: list[tuple[bool, float, float]] = [
        (True, 0.35, 0.0),
        (True, 0.40, 0.0),
        (True, 0.42, 0.0),
        (True, 0.48, 0.0),
        (True, 0.55, 0.0),
        (True, 0.60, 0.0),
        (True, 2.20, 0.0),
        (True, 2.80, 0.0),
        (True, 3.10, 0.0),
        (True, 3.60, 0.0),
        (True, 4.20, 0.0),
        (True, 4.80, 0.0),
        (True, 11.50, 0.0),
        (True, 14.00, 0.0),
        (True, 16.50, 0.0),
        (True, 18.00, 0.0),
        (True, 21.00, 0.0),
        (True, 24.50, 0.0),
    ]
    compact_outcomes: list[tuple[bool, float, float]] = [
        (True, 0.25, 0.0),
        (True, 0.28, 0.0),
        (True, 0.30, 0.0),
        (True, 0.32, 0.0),
        (True, 0.38, 0.0),
        (True, 0.40, 0.0),
        (True, 1.50, 10.0),
        (True, 1.80, 0.0),
        (True, 2.00, 15.0),
        (False, 2.40, 35.0),
        (True, 2.90, 20.0),
        (False, 3.10, 40.0),
        (True, 8.00, 80.0),
        (False, 9.50, 120.0),
        (True, 10.50, 60.0),
        (False, 11.00, 140.0),
        (True, 12.50, 90.0),
        (False, 14.00, 180.0),
    ]
    baseline_outcomes: list[tuple[bool, float, float]] = [
        (True, 1.40, 12.0),
        (True, 1.60, 10.0),
        (True, 1.75, 14.0),
        (True, 1.90, 16.0),
        (False, 2.10, 22.0),
        (True, 2.25, 18.0),
        (True, 5.50, 45.0),
        (False, 6.20, 60.0),
        (True, 6.80, 50.0),
        (False, 7.50, 70.0),
        (True, 8.40, 55.0),
        (False, 9.10, 80.0),
        (False, 22.00, 180.0),
        (True, 26.00, 240.0),
        (False, 29.00, 210.0),
        (False, 32.00, 260.0),
        (True, 35.00, 300.0),
        (False, 38.00, 290.0),
    ]

    def _build_records(
        system_id: str,
        outcomes: Sequence[tuple[bool, float, float]],
    ) -> list[EconomicTaskRecord]:
        return [
            EconomicTaskRecord(
                task_id=task_id,
                system_id=system_id,
                verified_deliverable_value_usd=value_usd,
                compute_api_cost_usd=compute_cost,
                rework_penalty_usd=rework_penalty,
                passed=passed,
                metadata={"source": "demo_swe_lancer"},
            )
            for (task_id, value_usd), (passed, compute_cost, rework_penalty) in zip(
                task_specs,
                outcomes,
            )
        ]

    swarm_records = _build_records("fractalpus-swarm", swarm_outcomes)
    compact_records = _build_records("compact-solo", compact_outcomes)
    baseline_records = _build_records("single-agent-baseline", baseline_outcomes)

    systems: dict[str, list[EconomicTaskRecord]] = {
        "fractalpus-swarm": swarm_records,
        "compact-solo": compact_records,
        "single-agent-baseline": baseline_records,
    }
    return systems, baseline_records


def score_economic_with_four_gear(
    records: Sequence[EconomicTaskRecord],
    four_gear_events: Sequence[Any],
    *,
    baseline_records: Sequence[EconomicTaskRecord] | None = None,
    system_id: str | None = None,
    concurrent_makespan_ms: float | None = None,
) -> dict[str, Any]:
    """Return a combined SWE-Lancer economic and multi-seat 4-gear ROI summary."""
    from fractalpus.feature_bench.four_gear_roi_scorer import score_multi_seat_four_gear

    economic_report = score_economic_records(
        records,
        baseline_records=baseline_records,
        system_id=system_id,
    )
    four_gear_report = score_multi_seat_four_gear(
        four_gear_events,
        concurrent_makespan_ms=concurrent_makespan_ms,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "economic": economic_report.to_dict(),
        "four_gear": four_gear_report.to_dict(),
    }
