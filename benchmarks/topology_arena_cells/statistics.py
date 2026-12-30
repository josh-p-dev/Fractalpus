"""Exact McNemar, paired sign-flip, bootstrap CI, BH-FDR, Kill/Pivot, and width scaling."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from typing import Any

from .budget import BudgetSpec
from .constants import REGIME_ROUTING_TABLE


def _log_binom_pmf(k: int, n: int, p: float = 0.5) -> float:
    return (
        math.lgamma(n + 1)
        - math.lgamma(k + 1)
        - math.lgamma(n - k + 1)
        + k * math.log(p)
        + (n - k) * math.log(1.0 - p)
    )


def mcnemar_exact_p_value(b: int, c: int) -> float:
    """Exact two-sided binomial McNemar p-value on discordant pairs (b, c)."""
    if isinstance(b, bool) or isinstance(c, bool) or not isinstance(b, int) or not isinstance(c, int):
        raise ValueError("b and c must be non-negative integers")  # noqa: TRY004
    if b < 0 or c < 0:
        raise ValueError(f"b and c must be >= 0, got b={b}, c={c}")
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    # Sum probabilities in log-space for numerical stability on large n.
    tail = 0.0
    for i in range(k + 1):
        tail += math.exp(_log_binom_pmf(i, n, 0.5))
    return float(min(1.0, max(0.0, 2.0 * tail)))


def _paired_sign_flip_p_value(
    diffs: Sequence[int | float],
    *,
    seed: int = 42,
    n_resamples: int = 2000,
) -> float:
    """Two-sided null-calibrated paired sign-flip randomization p-value.

    Uses exact enumeration for n <= 12 non-zero differences (so a single pair
    yields p = 1.0) and seeded Monte Carlo sign flips for larger n.
    """
    nonzero = [d for d in diffs if d != 0]
    m = len(nonzero)
    if m == 0:
        return 1.0
    obs = abs(sum(nonzero))
    tol = 1e-12
    if m <= 12:
        total = 1 << m
        extreme = 0
        for mask in range(total):
            s = 0.0
            for idx, val in enumerate(nonzero):
                s += val if (mask >> idx) & 1 else -val
            if abs(s) >= obs - tol:
                extreme += 1
        return float(min(1.0, max(0.0, extreme / total)))
    rng = random.Random(seed)
    extreme = 0
    for _ in range(n_resamples):
        s = 0.0
        for val in nonzero:
            s += val if rng.getrandbits(1) else -val
        if abs(s) >= obs - tol:
            extreme += 1
    return float(min(1.0, max(0.0, (extreme + 1) / (n_resamples + 1))))


def paired_bootstrap_ci(
    arm_outcomes: Sequence[int],
    baseline_outcomes: Sequence[int],
    seed: int = 42,
    n_resamples: int = 2000,
) -> dict[str, float]:
    """Compute paired mean delta, bootstrap 95% CI, and null-calibrated two-sided p-value."""
    arm = [int(x) for x in arm_outcomes]
    base = [int(x) for x in baseline_outcomes]
    if not arm or len(arm) != len(base):
        raise ValueError("arm_outcomes and baseline_outcomes must be non-empty and equal length")
    if isinstance(n_resamples, bool) or not isinstance(n_resamples, int) or n_resamples <= 0:
        raise ValueError("n_resamples must be a positive integer")
    n = len(arm)
    diffs = [a - b for a, b in zip(arm, base)]
    delta = sum(diffs) / n
    if all(d == 0 for d in diffs):
        return {
            "delta": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "p_value": 1.0,
        }
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_resamples):
        total = 0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        means.append(total / n)
    means.sort()
    low_idx = int(0.025 * (n_resamples - 1))
    high_idx = int(0.975 * (n_resamples - 1))
    p_value = _paired_sign_flip_p_value(diffs, seed=seed, n_resamples=n_resamples)
    return {
        "delta": round(float(delta), 6),
        "ci_low": round(float(means[low_idx]), 6),
        "ci_high": round(float(means[high_idx]), 6),
        "p_value": round(float(p_value), 6),
    }


def evaluate_kill_pivot(
    arm_outcomes: Sequence[int],
    baseline_outcomes: Sequence[int],
    min_delta: float = 0.05,
    alpha: float = 0.05,
    seed: int = 42,
) -> dict[str, Any]:
    """Apply Kill/Pivot gate against matched_budget_best_of_n baseline."""
    arm = [1 if int(x) else 0 for x in arm_outcomes]
    base = [1 if int(x) else 0 for x in baseline_outcomes]
    if not arm or len(arm) != len(base):
        raise ValueError("arm_outcomes and baseline_outcomes must be non-empty and equal length")
    diffs = [a - r for a, r in zip(arm, base)]
    raw_delta = sum(diffs) / len(diffs)
    b = sum(1 for d in diffs if d == 1)
    c = sum(1 for d in diffs if d == -1)
    mcnemar_p = mcnemar_exact_p_value(b, c)
    bootstrap = paired_bootstrap_ci(arm, base, seed=seed)
    bootstrap_p_raw = _paired_sign_flip_p_value(diffs, seed=seed, n_resamples=2000)
    dominated = (raw_delta < min_delta) or (mcnemar_p >= alpha) or (bootstrap_p_raw >= alpha)
    return {
        "delta": round(raw_delta, 6),
        "min_delta": round(float(min_delta), 6),
        "alpha": round(float(alpha), 6),
        "b": b,
        "c": c,
        "mcnemar_p_value": round(mcnemar_p, 6),
        "bootstrap": bootstrap,
        "ci_low": bootstrap["ci_low"],
        "ci_high": bootstrap["ci_high"],
        "bootstrap_p_value": round(bootstrap_p_raw, 6),
        "coordination_tax_dominated": bool(dominated),
        "status": "coordination_tax_dominated" if dominated else "validated",
    }


def benjamini_hochberg_fdr(
    p_values: Sequence[float], q: float = 0.05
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


def _apply_bh_fdr_to_kill_pivot(
    kp_map: dict[str, dict[str, Any]], fdr_q: float = 0.05
) -> dict[str, dict[str, Any]]:
    """Apply BH FDR adjustment across topologies in a regime's kill_pivot_summary.

    Rule: ``fdr_rejected`` is True iff ``mcnemar_fdr_q <= fdr_q`` and (when
    ``bootstrap_p_value`` is present) ``bootstrap_fdr_q <= fdr_q``.
    """
    topos = sorted(kp_map.keys())
    if not topos:
        return {}
    mcnemar_ps = [float(kp_map[t]["mcnemar_p_value"]) for t in topos]
    mcnemar_adj, _ = benjamini_hochberg_fdr(mcnemar_ps, q=fdr_q)

    has_bootstrap = all("bootstrap_p_value" in kp_map[t] for t in topos)
    bootstrap_adj: list[float] | None = None
    if has_bootstrap:
        bootstrap_ps = [float(kp_map[t]["bootstrap_p_value"]) for t in topos]
        bootstrap_adj, _ = benjamini_hochberg_fdr(bootstrap_ps, q=fdr_q)

    summary_by_topo: dict[str, dict[str, Any]] = {}
    for idx, topo in enumerate(topos):
        m_q = round(mcnemar_adj[idx], 6)
        kp_map[topo]["mcnemar_fdr_q"] = m_q
        if bootstrap_adj is not None:
            b_q = round(bootstrap_adj[idx], 6)
            kp_map[topo]["bootstrap_fdr_q"] = b_q
            rejected = (m_q <= fdr_q) and (b_q <= fdr_q)
        else:
            rejected = m_q <= fdr_q
        kp_map[topo]["fdr_rejected"] = bool(rejected)
        entry: dict[str, Any] = {
            "mcnemar_fdr_q": m_q,
            "fdr_rejected": bool(rejected),
        }
        if bootstrap_adj is not None:
            entry["bootstrap_fdr_q"] = kp_map[topo]["bootstrap_fdr_q"]
        summary_by_topo[topo] = entry
    return summary_by_topo


def select_topology_for_regime(regime: str) -> str:
    """Return the validated topology selector string for a given regime."""
    if regime not in REGIME_ROUTING_TABLE:
        raise ValueError(f"Unknown regime {regime!r}; expected one of {tuple(REGIME_ROUTING_TABLE)}")
    return REGIME_ROUTING_TABLE[regime]["selector"]


def compute_dynamic_width(
    disjoint_slices: int,
    budget: BudgetSpec,
    tokens_per_slice: int,
    host_concurrency_limit: int,
) -> int:
    """Physics-driven dynamic width scaling with zero static width caps."""
    if isinstance(disjoint_slices, bool) or not isinstance(disjoint_slices, int):
        raise ValueError("disjoint_slices must be an integer")  # noqa: TRY004
    if isinstance(tokens_per_slice, bool) or not isinstance(tokens_per_slice, int):
        raise ValueError("tokens_per_slice must be an integer")  # noqa: TRY004
    if isinstance(host_concurrency_limit, bool) or not isinstance(host_concurrency_limit, int):
        raise ValueError("host_concurrency_limit must be an integer")  # noqa: TRY004
    slice_cap = max(1, int(disjoint_slices))
    budget_cap = max(1, budget.max_tokens // max(1, int(tokens_per_slice)))
    host_cap = max(1, int(host_concurrency_limit))
    return max(1, min(slice_cap, budget_cap, host_cap))
