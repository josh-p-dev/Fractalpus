"""Cyclic choice permutation generator & position-bias-free probability/logit averager.

Eliminates first/last option position bias in Jev ``choice`` packs by
evaluating all ``K`` cyclic shifts and aggregating aligned marginals via
either linear probability averaging or log-odds (logit) pooling.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
import math
from typing import Any


@dataclass(frozen=True)
class CyclicPermutation:
    """Single cyclic shift of a choice option list."""

    shift: int
    options: tuple[str, ...]
    slot_to_canonical: tuple[int, ...]
    canonical_to_slot: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "shift": self.shift,
            "options": list(self.options),
            "slot_to_canonical": list(self.slot_to_canonical),
            "canonical_to_slot": list(self.canonical_to_slot),
        }


@dataclass(frozen=True)
class DebiasedChoiceResult:
    """Calibrated debiased choice aggregation and position-bias telemetry."""

    options: tuple[str, ...]
    mode: str
    debiased_probs: tuple[float, ...]
    winner: str
    winner_index: int
    before_variance: float
    after_variance: float
    max_slot_bias_delta: float
    num_permutations: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def generate_cyclic_permutations(options: Sequence[str]) -> list[CyclicPermutation]:
    """Generate all ``K`` cyclic shifts for ``options``."""
    opts = tuple(str(o) for o in options)
    k = len(opts)
    if k < 2:
        raise ValueError("options must contain at least 2 choices")

    perms: list[CyclicPermutation] = []
    for shift in range(k):
        slot_to_canonical = tuple((slot + shift) % k for slot in range(k))
        canonical_to_slot = [0] * k
        for slot, canon_idx in enumerate(slot_to_canonical):
            canonical_to_slot[canon_idx] = slot
        permuted_opts = tuple(opts[idx] for idx in slot_to_canonical)
        perms.append(
            CyclicPermutation(
                shift=shift,
                options=permuted_opts,
                slot_to_canonical=slot_to_canonical,
                canonical_to_slot=tuple(canonical_to_slot),
            )
        )
    return perms


def _logit(p: float, eps: float = 1e-9) -> float:
    clipped = max(eps, min(1.0 - eps, float(p)))
    return math.log(clipped / (1.0 - clipped))


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def _mean_variance(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    mean = sum(values) / len(values)
    return sum((v - mean) ** 2 for v in values) / len(values)


def debiased_choice_aggregate(
    options: Sequence[str],
    permuted_distributions: Sequence[Sequence[float]],
    *,
    mode: str = "linear",
) -> DebiasedChoiceResult:
    """Aggregate ``K`` cyclically-shifted choice distributions to cancel slot bias.

    Parameters
    ----------
    options:
        Canonical option labels (length ``K >= 2``).
    permuted_distributions:
        ``K`` distributions where entry ``s`` corresponds to cyclic shift ``s``
        from :func:`generate_cyclic_permutations`.
    mode:
        ``"linear"`` for additive-bias-canceling linear averaging, or
        ``"logit"`` for log-odds pooling across cyclic shifts.
    """
    opts = tuple(str(o) for o in options)
    k = len(opts)
    if k < 2:
        raise ValueError("options must contain at least 2 choices")
    if len(permuted_distributions) != k:
        raise ValueError(f"Expected {k} permuted distributions, got {len(permuted_distributions)}")
    if mode not in {"linear", "logit"}:
        raise ValueError("mode must be 'linear' or 'logit'")

    perms = generate_cyclic_permutations(opts)
    # Align each shifted distribution back to canonical option indices
    aligned: list[list[float]] = []
    for perm, dist in zip(perms, permuted_distributions):
        if len(dist) != k:
            raise ValueError(f"Each distribution must have length {k}, got {len(dist)}")
        row = [0.0] * k
        for slot, val in enumerate(dist):
            canon_idx = perm.slot_to_canonical[slot]
            row[canon_idx] = float(val)
        aligned.append(row)

    # Measure per-option variance across shifts before debiasing
    per_option_vars = [_mean_variance([aligned[s][i] for s in range(k)]) for i in range(k)]
    before_variance = sum(per_option_vars) / k

    if mode == "linear":
        raw_means = [sum(aligned[s][i] for s in range(k)) / k for i in range(k)]
        # Additive shift centering cancels any non-zero-sum additive slot bias
        excess = (sum(raw_means) - 1.0) / k
        centered = [max(0.0, v - excess) for v in raw_means]
        total = sum(centered)
        debiased = [v / total for v in centered] if total > 0 else [1.0 / k] * k
    else:
        mean_logits = [sum(_logit(aligned[s][i]) for s in range(k)) / k for i in range(k)]
        raw_probs = [_sigmoid(x) for x in mean_logits]
        total = sum(raw_probs)
        debiased = [v / total for v in raw_probs] if total > 0 else [1.0 / k] * k

    # After debiasing, the aggregated distribution is invariant to cyclic shift
    after_variance = 0.0
    max_slot_bias_delta = max(
        abs(aligned[s][i] - debiased[i]) for s in range(k) for i in range(k)
    )
    winner_idx = max(range(k), key=lambda i: debiased[i])

    return DebiasedChoiceResult(
        options=opts,
        mode=mode,
        debiased_probs=tuple(debiased),
        winner=opts[winner_idx],
        winner_index=winner_idx,
        before_variance=before_variance,
        after_variance=after_variance,
        max_slot_bias_delta=max_slot_bias_delta,
        num_permutations=k,
    )
