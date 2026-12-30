"""Statistical tests, bootstrap CIs, FDR correction, and amortization."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .core import AMORTIZATION_MAX_TASKS, DEFAULT_FDR_Q, DEFAULT_RESAMPLES
from .oracle import OracleGradeResult

# ---------------------------------------------------------------------------
# §1.5 Pillar 2 — 4-Arm Matrix & Pure-Stdlib Statistical Verifier
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairedTask:
    """A single paired benchmark task shared across all 4 matrix arms."""

    task_id: str
    domain: str
    seed: int
    difficulty: float
    baseline_cost: float


@dataclass(frozen=True)
class ArmObservation:
    """Graded observation for one arm on one paired task."""

    arm: str
    task_id: str
    domain: str
    seed: int
    metrics: Mapping[str, float]
    passed: bool
    grade: OracleGradeResult


@dataclass(frozen=True)
class BootstrapCI:
    """Paired bootstrap confidence interval summary."""

    mean_diff: float
    ci_low: float
    ci_high: float
    n_pairs: int
    n_resamples: int
    seed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mean_diff": self.mean_diff,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "n_pairs": self.n_pairs,
            "n_resamples": self.n_resamples,
            "seed": self.seed,
        }


@dataclass(frozen=True)
class ContrastStats:
    """Statistical evidence bundle for one paired contrast."""

    contrast_name: str
    metric: str
    bootstrap: BootstrapCI
    wilcoxon_p: float
    mcnemar_p: float | None
    adjusted_p_bh: float
    fdr_rejected: bool
    passes_ci: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "contrast_name": self.contrast_name,
            "metric": self.metric,
            "bootstrap": self.bootstrap.to_dict(),
            "wilcoxon_p": self.wilcoxon_p,
            "mcnemar_p": self.mcnemar_p,
            "adjusted_p_bh": self.adjusted_p_bh,
            "fdr_rejected": self.fdr_rejected,
            "passes_ci": self.passes_ci,
        }


@dataclass(frozen=True)
class AmortizationResult:
    """Break-even task horizon T* for amortizing meta-improvement overhead."""

    meta_cost: float
    cost_gen_0: float
    cost_gen_n_plus_1: float
    savings_per_task: float
    t_star: float | None
    t_star_infinite: bool
    max_horizon: float
    within_horizon: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "meta_cost": self.meta_cost,
            "cost_gen_0": self.cost_gen_0,
            "cost_gen_n_plus_1": self.cost_gen_n_plus_1,
            "savings_per_task": self.savings_per_task,
            "t_star": self.t_star,
            "t_star_infinite": self.t_star_infinite,
            "max_horizon": self.max_horizon,
            "within_horizon": self.within_horizon,
        }


def _percentile_sorted(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("Cannot compute percentile of empty sequence")
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = q * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac)


def paired_bootstrap_ci(
    values_x: Sequence[float],
    values_y: Sequence[float],
    *,
    n_resamples: int = DEFAULT_RESAMPLES,
    alpha: float = 0.05,
    seed: int = 2026,
) -> BootstrapCI:
    """Compute a deterministic paired percentile bootstrap CI for ``mean(x - y)``."""
    if len(values_x) != len(values_y):
        raise ValueError("values_x and values_y must have equal length")
    n = len(values_x)
    if n == 0:
        raise ValueError("values_x and values_y must be non-empty")
    if n_resamples < 1:
        raise ValueError("n_resamples must be >= 1")
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must be strictly between 0 and 1")

    diffs = [float(x) - float(y) for x, y in zip(values_x, values_y)]
    mean_diff = sum(diffs) / n
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        sample = rng.choices(diffs, k=n)
        means.append(sum(sample) / n)
    means.sort()
    ci_low = _percentile_sorted(means, alpha / 2.0)
    ci_high = _percentile_sorted(means, 1.0 - alpha / 2.0)
    return BootstrapCI(
        mean_diff=mean_diff,
        ci_low=ci_low,
        ci_high=ci_high,
        n_pairs=n,
        n_resamples=n_resamples,
        seed=seed,
    )


def wilcoxon_signed_rank_test(
    values_x: Sequence[float], values_y: Sequence[float]
) -> float:
    """Two-sided Wilcoxon signed-rank test (exact DP for n<=20 untied, else normal approx)."""
    if len(values_x) != len(values_y):
        raise ValueError("values_x and values_y must have equal length")
    if len(values_x) == 0:
        raise ValueError("values_x and values_y must be non-empty")

    nonzero: list[tuple[float, float]] = []
    for x, y in zip(values_x, values_y):
        d = float(x) - float(y)
        if d != 0.0:
            nonzero.append((abs(d), d))

    n = len(nonzero)
    if n == 0:
        return 1.0

    nonzero.sort(key=lambda item: item[0])
    ranks: list[float] = [0.0] * n
    tie_counts: list[int] = []
    has_ties = False
    i = 0
    while i < n:
        j = i + 1
        while j < n and nonzero[j][0] == nonzero[i][0]:
            j += 1
        count = j - i
        if count > 1:
            has_ties = True
            tie_counts.append(count)
        avg_rank = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks[k] = avg_rank
        i = j

    w_plus = sum(rank for (_, d), rank in zip(nonzero, ranks) if d > 0.0)
    total_rank_sum = n * (n + 1) / 2.0
    w_minus = total_rank_sum - w_plus
    w_min = min(w_plus, w_minus)

    if n <= 20 and not has_ties:
        target = round(w_min)
        dp = [0] * (target + 1)
        dp[0] = 1
        for r in range(1, n + 1):
            for s in range(target, r - 1, -1):
                dp[s] += dp[s - r]
        tail_count = sum(dp)
        p_val = 2.0 * tail_count / float(1 << n)
        return max(0.0, min(1.0, p_val))

    mean_w = n * (n + 1) / 4.0
    tie_corr = sum((t**3 - t) for t in tie_counts) / 48.0
    var_w = (n * (n + 1) * (2 * n + 1)) / 24.0 - tie_corr
    if var_w <= 0.0:
        return 1.0
    diff = abs(w_plus - mean_w) - 0.5
    if diff <= 0.0:
        return 1.0
    z = diff / math.sqrt(var_w)
    p_val = math.erfc(z / math.sqrt(2.0))
    return max(0.0, min(1.0, p_val))


def mcnemar_exact_test(
    passed_x: Sequence[bool], passed_y: Sequence[bool]
) -> float:
    """Exact two-sided McNemar binomial test on discordant pairs."""
    if len(passed_x) != len(passed_y):
        raise ValueError("passed_x and passed_y must have equal length")
    if len(passed_x) == 0:
        raise ValueError("passed_x and passed_y must be non-empty")

    b = 0
    c = 0
    for x, y in zip(passed_x, passed_y):
        bx = bool(x)
        by = bool(y)
        if bx and not by:
            b += 1
        elif by and not bx:
            c += 1

    n = b + c
    if n == 0:
        return 1.0

    k = min(b, c)
    if k == 0:
        return max(0.0, min(1.0, math.ldexp(1.0, -(n - 1))))
    if n <= 1000:
        numerator = sum(math.comb(n, i) for i in range(k + 1))
        return max(0.0, min(1.0, float(numerator) / float(1 << (n - 1))))
    log_denom = (n - 1) * math.log(2.0)
    log_n_fact = math.lgamma(n + 1.0)
    two_sided = 0.0
    for i in range(k + 1):
        log_prob = (
            log_n_fact
            - math.lgamma(i + 1.0)
            - math.lgamma(n - i + 1.0)
            - log_denom
        )
        two_sided += math.exp(log_prob)
    return max(0.0, min(1.0, two_sided))


def benjamini_hochberg_fdr(
    p_values: Sequence[float], q: float = DEFAULT_FDR_Q
) -> tuple[list[float], list[bool]]:
    """Step-up Benjamini-Hochberg FDR adjustment returning ``(adjusted_p, rejected)``."""
    m = len(p_values)
    if m == 0:
        return ([], [])
    if not (0.0 < q <= 1.0):
        raise ValueError("q must be in (0.0, 1.0]")

    indexed: list[tuple[float, int]] = []
    for idx, p in enumerate(p_values):
        pf = float(p)
        if not math.isfinite(pf) or pf < 0.0 or pf > 1.0:
            raise ValueError(f"p-value must be finite in [0.0, 1.0], got {p!r}")
        indexed.append((pf, idx))

    indexed.sort(key=lambda item: item[0])
    adj_sorted = [0.0] * m
    running_min = 1.0
    for rank_idx in range(m - 1, -1, -1):
        p_val, _ = indexed[rank_idx]
        candidate = p_val * float(m) / float(rank_idx + 1)
        running_min = min(running_min, candidate)
        adj_sorted[rank_idx] = max(0.0, min(1.0, running_min))

    adjusted = [0.0] * m
    for rank_idx, (_, orig_idx) in enumerate(indexed):
        adjusted[orig_idx] = adj_sorted[rank_idx]
    rejected = [val <= q for val in adjusted]
    return (adjusted, rejected)


def compute_amortization_horizon(
    meta_cost: float,
    cost_gen_0: float,
    cost_gen_n_plus_1: float,
    *,
    max_horizon: float = AMORTIZATION_MAX_TASKS,
) -> AmortizationResult:
    """Compute break-even task count ``T* = meta_cost / (cost_gen_0 - cost_gen_n_plus_1)``."""
    mc = float(meta_cost)
    c0 = float(cost_gen_0)
    cn1 = float(cost_gen_n_plus_1)
    mh = float(max_horizon)
    savings = c0 - cn1
    if savings <= 0.0:
        return AmortizationResult(
            meta_cost=mc,
            cost_gen_0=c0,
            cost_gen_n_plus_1=cn1,
            savings_per_task=savings,
            t_star=None,
            t_star_infinite=True,
            max_horizon=mh,
            within_horizon=False,
        )
    t_star = mc / savings
    if not math.isfinite(t_star):
        return AmortizationResult(
            meta_cost=mc,
            cost_gen_0=c0,
            cost_gen_n_plus_1=cn1,
            savings_per_task=savings,
            t_star=None,
            t_star_infinite=True,
            max_horizon=mh,
            within_horizon=False,
        )
    return AmortizationResult(
        meta_cost=mc,
        cost_gen_0=c0,
        cost_gen_n_plus_1=cn1,
        savings_per_task=savings,
        t_star=t_star,
        t_star_infinite=False,
        max_horizon=mh,
        within_horizon=t_star <= mh,
    )

