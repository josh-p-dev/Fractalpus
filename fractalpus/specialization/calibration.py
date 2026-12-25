"""Calibration and DyLAN importance metrics for specialization scorecards.

Layer 3 (calibration) in the ``fractalpus.specialization`` acyclic DAG.
May import only from stdlib, L0, L1, and L2.
"""

from __future__ import annotations

import math
from typing import Sequence

from ._helpers import _as_float, _clamp, _validate_prob_bool_pairs
from .constants import DEFAULT_BASELINE_COST_USD, _WILSON_Z_95
from .models import RoleScorecardV1


__all__ = [
    "wilson_ci_95",
    "compute_brier_score",
    "compute_ece_10bin",
    "compute_dylan_importance",
]


def wilson_ci_95(successes: int, total: int) -> tuple[float, float]:
    """Compute the exact 95% Wilson score confidence interval clamped to [0, 1]."""
    if isinstance(successes, bool) or isinstance(total, bool):
        raise TypeError("successes and total must be integers, not bool")
    if total <= 0:
        return (0.0, 1.0)
    if successes < 0 or successes > total:
        raise ValueError(f"successes ({successes}) must satisfy 0 <= successes <= total ({total})")

    p_hat = successes / total
    z = _WILSON_Z_95
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p_hat + z2 / (2.0 * total)) / denom
    radicand = (p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / total
    half = (z * math.sqrt(max(0.0, radicand))) / denom
    low = _clamp(center - half, 0.0, 1.0)
    high = _clamp(center + half, 0.0, 1.0)
    return (low, high)


def compute_brier_score(pairs: Sequence[tuple[float, bool]]) -> float:
    """Compute Brier score over (predicted_probability, bool_outcome) pairs."""
    validated = _validate_prob_bool_pairs(pairs)
    if not validated:
        return 0.0
    total = sum((p - (1.0 if y else 0.0)) ** 2 for p, y in validated)
    return _clamp(total / len(validated), 0.0, 1.0)


def compute_ece_10bin(pairs: Sequence[tuple[float, bool]]) -> float:
    """Compute 10-bin Expected Calibration Error over (prob, bool_outcome) pairs."""
    validated = _validate_prob_bool_pairs(pairs)
    if not validated:
        return 0.0

    n = len(validated)
    bin_confs: list[list[float]] = [[] for _ in range(10)]
    bin_accs: list[list[float]] = [[] for _ in range(10)]
    for p, y in validated:
        idx = min(int(p * 10.0), 9)
        bin_confs[idx].append(p)
        bin_accs[idx].append(1.0 if y else 0.0)

    ece = 0.0
    for confs, accs in zip(bin_confs, bin_accs):
        if not confs:
            continue
        avg_conf = sum(confs) / len(confs)
        avg_acc = sum(accs) / len(accs)
        ece += (len(confs) / n) * abs(avg_conf - avg_acc)
    return _clamp(ece, 0.0, 1.0)


def compute_dylan_importance(
    role_scorecard: RoleScorecardV1,
    baseline_pass_rate: float,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
) -> float:
    """Compute cost-adjusted marginal verified-pass lift relative to baseline.

    Safely guards against zero-cost division and returns a finite float in [-10, 10].
    """
    base_rate = _as_float(baseline_pass_rate, 0.5)
    if role_scorecard.n_attempts > 0:
        pass_rate = role_scorecard.n_verified / role_scorecard.n_attempts
    else:
        pass_rate = base_rate
    delta = pass_rate - base_rate
    cost = max(_as_float(role_scorecard.mean_token_cost, 0.0), 1e-6)
    base_cost = max(_as_float(baseline_cost_usd, DEFAULT_BASELINE_COST_USD), 1e-6)
    cost_ratio = min(max(base_cost / cost, 0.1), 10.0)
    raw = delta * cost_ratio
    if not math.isfinite(raw):
        return 0.0
    return _clamp(raw, -10.0, 10.0)
