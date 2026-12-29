from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

VERDICT_VERIFIED_WIN = "VERIFIED_WIN"
VERDICT_FALSIFIED_PRUNE_OVERHEAD = "FALSIFIED_PRUNE_OVERHEAD"
VERDICT_INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

DEFAULT_Z_95 = 1.959963984540054
DEFAULT_ALPHA = 0.05


@dataclass(frozen=True)
class WilsonInterval:
    rate: float
    lower: float
    upper: float
    successes: int
    total: int
    z: float = DEFAULT_Z_95

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def wilson_interval(
    successes: int,
    total: int,
    z: float = DEFAULT_Z_95,
) -> WilsonInterval:
    """Compute the exact Wilson score confidence interval for a binomial proportion."""
    if total < 0 or successes < 0 or successes > total or z <= 0:
        raise ValueError(
            f"Invalid inputs for Wilson interval: successes={successes}, total={total}, z={z}"
        )
    if total == 0:
        return WilsonInterval(
            rate=0.0,
            lower=0.0,
            upper=1.0,
            successes=0,
            total=0,
            z=z,
        )

    p = successes / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    margin = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    lower = 0.0 if successes == 0 else max(0.0, min(1.0, center - margin))
    upper = 1.0 if successes == total else max(0.0, min(1.0, center + margin))

    return WilsonInterval(
        rate=p,
        lower=lower,
        upper=upper,
        successes=successes,
        total=total,
        z=z,
    )


@dataclass(frozen=True)
class SequentialEValueResult:
    e_value_win: float
    e_value_loss: float
    threshold: float
    alpha: float
    discordant_wins: int
    discordant_losses: int
    ties: int
    total_pairs: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_sequential_e_values(
    treatment_outcomes: Sequence[bool],
    baseline_outcomes: Sequence[bool],
    *,
    alpha: float = DEFAULT_ALPHA,
    p_alt: float = 0.75,
) -> SequentialEValueResult:
    """Compute paired sequential likelihood-ratio e-values on discordant cluster outcomes."""
    if len(treatment_outcomes) != len(baseline_outcomes):
        raise ValueError(
            f"Outcome sequence lengths must match: "
            f"{len(treatment_outcomes)} != {len(baseline_outcomes)}"
        )
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must be in (0.0, 1.0), got {alpha}")
    if not (0.5 < p_alt < 1.0):
        raise ValueError(f"p_alt must be in (0.5, 1.0), got {p_alt}")

    discordant_wins = 0
    discordant_losses = 0
    ties = 0

    for treat, base in zip(treatment_outcomes, baseline_outcomes):
        treat_b = bool(treat)
        base_b = bool(base)
        if treat_b and not base_b:
            discordant_wins += 1
        elif not treat_b and base_b:
            discordant_losses += 1
        else:
            ties += 1

    lr_win = 2.0 * p_alt
    lr_loss = 2.0 * (1.0 - p_alt)
    e_value_win = (lr_win**discordant_wins) * (lr_loss**discordant_losses)
    e_value_loss = (lr_loss**discordant_wins) * (lr_win**discordant_losses)
    threshold = 1.0 / alpha

    return SequentialEValueResult(
        e_value_win=e_value_win,
        e_value_loss=e_value_loss,
        threshold=threshold,
        alpha=alpha,
        discordant_wins=discordant_wins,
        discordant_losses=discordant_losses,
        ties=ties,
        total_pairs=len(treatment_outcomes),
    )


@dataclass(frozen=True)
class CrucibleVerdict:
    verdict: str
    reason: str
    live_verified: bool
    is_dry_run: bool
    prune_overhead: bool
    simulated_signal: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def evaluate_crucible_verdict(
    *,
    execution_mode: str,
    budget_parity_ok: bool,
    wilson_treatment: WilsonInterval,
    wilson_baseline: WilsonInterval,
    e_values: SequentialEValueResult,
) -> CrucibleVerdict:
    """Evaluate the Crucible verdict from Wilson intervals, sequential e-values, and run gates."""
    if (
        e_values.e_value_win >= e_values.threshold
        and wilson_treatment.rate > wilson_baseline.rate
    ):
        signal = VERDICT_VERIFIED_WIN
        signal_reason = (
            f"Treatment outperformed baseline "
            f"(rate {wilson_treatment.rate:.4f} > {wilson_baseline.rate:.4f}, "
            f"e_value_win={e_values.e_value_win:.4f} >= threshold={e_values.threshold:.4f})."
        )
    elif (
        e_values.e_value_loss >= e_values.threshold
        or wilson_treatment.upper < wilson_baseline.lower
    ):
        signal = VERDICT_FALSIFIED_PRUNE_OVERHEAD
        signal_reason = (
            f"Treatment failed against baseline "
            f"(CI [{wilson_treatment.lower:.4f}, {wilson_treatment.upper:.4f}] vs "
            f"[{wilson_baseline.lower:.4f}, {wilson_baseline.upper:.4f}], "
            f"e_value_loss={e_values.e_value_loss:.4f}, threshold={e_values.threshold:.4f})."
        )
    else:
        signal = VERDICT_INSUFFICIENT_EVIDENCE
        signal_reason = (
            f"Evidence does not cross sequential threshold or separate CIs "
            f"(e_value_win={e_values.e_value_win:.4f}, e_value_loss={e_values.e_value_loss:.4f}, "
            f"threshold={e_values.threshold:.4f})."
        )

    if execution_mode != "live":
        return CrucibleVerdict(
            verdict=VERDICT_INSUFFICIENT_EVIDENCE,
            reason=(
                f"Dry-run mode ({execution_mode!r}) cannot claim live verification; "
                f"simulated signal was {signal}."
            ),
            live_verified=False,
            is_dry_run=True,
            prune_overhead=False,
            simulated_signal=signal,
        )

    if not budget_parity_ok:
        return CrucibleVerdict(
            verdict=VERDICT_INSUFFICIENT_EVIDENCE,
            reason="Budget parity check failed; verdict withheld pending parity restoration.",
            live_verified=True,
            is_dry_run=False,
            prune_overhead=False,
            simulated_signal=None,
        )

    return CrucibleVerdict(
        verdict=signal,
        reason=signal_reason,
        live_verified=True,
        is_dry_run=False,
        prune_overhead=(signal == VERDICT_FALSIFIED_PRUNE_OVERHEAD),
        simulated_signal=None,
    )
