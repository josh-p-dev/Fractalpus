"""Anytime-valid sequential e-value betting martingale for paired loss tests."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite number, got {value!r}")
    try:
        val = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return val


@dataclass(frozen=True)
class EValueStep:
    """Single step in a sequential e-process betting martingale."""

    index: int
    diff: float
    lambda_t: float
    factor: float
    e_value: float
    running_max: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": int(self.index),
            "diff": float(self.diff),
            "lambda_t": float(self.lambda_t),
            "factor": float(self.factor),
            "e_value": float(self.e_value),
            "running_max": float(self.running_max),
        }


@dataclass(frozen=True)
class EValueReport:
    """Summary report of a sequential e-value test."""

    e_value: float
    max_e_value: float
    n_steps: int
    threshold: float
    promoted: bool
    stopped_early: bool
    stop_reason: str | None
    history: list[EValueStep] = field(default_factory=list)

    @property
    def anytime_p_value(self) -> float:
        """Anytime-valid p-value upper bound via Ville's inequality."""
        if not math.isfinite(self.max_e_value) or self.max_e_value < 0.0:
            raise ValueError(f"max_e_value must be finite and >= 0, got {self.max_e_value!r}")
        return min(1.0, 1.0 / max(self.max_e_value, 1e-12))

    def to_dict(self) -> dict[str, Any]:
        return {
            "e_value": float(self.e_value),
            "max_e_value": float(self.max_e_value),
            "anytime_p_value": float(self.anytime_p_value),
            "n_steps": int(self.n_steps),
            "threshold": float(self.threshold),
            "promoted": bool(self.promoted),
            "stopped_early": bool(self.stopped_early),
            "stop_reason": self.stop_reason,
            "history": [step.to_dict() for step in self.history],
        }


class SequentialEProcess:
    """Predictable betting martingale E_t = prod_{i=1..t} (1 + lambda_i * d_i).

    Operates on bounded paired loss improvements d_i = loss_baseline_i - loss_candidate_i
    clamped strictly to [-1.0, 1.0]. Because lambda_i in [0.0, lambda_max] depends ONLY
    on past observations d_1..d_{i-1}, E_t is a non-negative supermartingale under the
    null hypothesis H0: E[d_i] <= 0, so E_{H0}[E_tau] <= 1 for all stopping times tau.
    """

    def __init__(self, *, threshold: float = 20.0, lambda_max: float = 0.5) -> None:
        thresh_f = _require_finite_float(threshold, "threshold")
        if thresh_f <= 0.0:
            raise ValueError(f"threshold must be finite and > 0, got {threshold}")
        lam_f = _require_finite_float(lambda_max, "lambda_max")
        if not (0.0 < lam_f < 1.0):
            raise ValueError(f"lambda_max must be finite and strictly in (0, 1), got {lambda_max}")
        self.threshold = thresh_f
        self.lambda_max = lam_f
        self.reset()

    def reset(self) -> None:
        """Reset martingale state to E_0 = 1.0."""
        self._e_value: float = 1.0
        self._running_max: float = 1.0
        self._past_diffs: list[float] = []
        self._history: list[EValueStep] = []

    @property
    def e_value(self) -> float:
        return self._e_value

    @property
    def max_e_value(self) -> float:
        return self._running_max

    @property
    def anytime_p_value(self) -> float:
        """Anytime-valid p-value upper bound via Ville's inequality."""
        if not math.isfinite(self._running_max) or self._running_max < 0.0:
            raise ValueError(f"max_e_value must be finite and >= 0, got {self._running_max!r}")
        return min(1.0, 1.0 / max(self._running_max, 1e-12))

    @property
    def n_steps(self) -> int:
        return len(self._history)

    def _predictable_lambda(self) -> float:
        """Compute predictable bet lambda_t using ONLY d_1..d_{t-1}."""
        n = len(self._past_diffs)
        if n == 0:
            return 0.0
        mean_prev = sum(self._past_diffs) / n
        if mean_prev <= 0.0:
            return 0.0
        var_prev = sum((x - mean_prev) ** 2 for x in self._past_diffs) / n
        kelly = mean_prev / (var_prev + 0.05)
        return min(self.lambda_max, max(0.0, kelly))

    def update(self, diff: float) -> EValueStep:
        """Observe one paired difference d_t = loss_base_t - loss_cand_t and advance E_t."""
        val = _require_finite_float(diff, "diff")
        clamped = min(1.0, max(-1.0, val))
        lambda_t = self._predictable_lambda()
        factor = 1.0 + lambda_t * clamped
        factor = max(factor, 0.0)
        next_e = self._e_value * factor
        if not math.isfinite(next_e):
            raise ValueError(f"e-value overflowed to non-finite value: {next_e!r}")
        self._e_value = next_e
        self._running_max = max(self._running_max, self._e_value)
        step = EValueStep(
            index=len(self._history),
            diff=clamped,
            lambda_t=lambda_t,
            factor=factor,
            e_value=self._e_value,
            running_max=self._running_max,
        )
        self._past_diffs.append(clamped)
        self._history.append(step)
        return step

    def report(
        self,
        *,
        stopped_early: bool = False,
        stop_reason: str | None = None,
    ) -> EValueReport:
        """Return an immutable EValueReport snapshot."""
        return EValueReport(
            e_value=self._e_value,
            max_e_value=self._running_max,
            n_steps=len(self._history),
            threshold=self.threshold,
            promoted=self._running_max >= self.threshold,
            stopped_early=stopped_early,
            stop_reason=stop_reason,
            history=list(self._history),
        )


def run_paired_evalue_test(
    baseline_losses: Sequence[float],
    candidate_losses: Sequence[float],
    *,
    threshold: float = 20.0,
    lambda_max: float = 0.5,
    min_steps: int = 5,
    futility_threshold: float = 0.05,
    early_stop: bool = True,
) -> EValueReport:
    """Run an anytime-valid sequential paired e-value test on bounded losses."""
    if len(baseline_losses) != len(candidate_losses):
        raise ValueError(
            f"Length mismatch: {len(baseline_losses)} baseline vs {len(candidate_losses)} candidate losses"
        )
    if not baseline_losses:
        raise ValueError("run_paired_evalue_test requires at least one sample")
    if isinstance(min_steps, bool) or not isinstance(min_steps, int) or min_steps < 1:
        raise ValueError(f"min_steps must be an integer >= 1, got {min_steps!r}")
    futility_f = _require_finite_float(futility_threshold, "futility_threshold")
    if futility_f < 0.0:
        raise ValueError(f"futility_threshold must be >= 0, got {futility_threshold}")

    proc = SequentialEProcess(threshold=threshold, lambda_max=lambda_max)
    stopped_early = False
    stop_reason: str | None = None
    total = len(baseline_losses)

    for idx, (loss_base, loss_cand) in enumerate(zip(baseline_losses, candidate_losses)):
        base_f = _require_finite_float(loss_base, "baseline_loss")
        cand_f = _require_finite_float(loss_cand, "candidate_loss")
        diff = base_f - cand_f
        step = proc.update(diff)
        if not early_stop:
            continue
        is_last = idx == total - 1
        if step.e_value >= threshold:
            stopped_early = not is_last
            stop_reason = "promotion_threshold_reached"
            break
        if proc.n_steps >= min_steps and step.e_value <= futility_f:
            stopped_early = not is_last
            stop_reason = "futility_threshold_reached"
            break

    return proc.report(stopped_early=stopped_early, stop_reason=stop_reason)


def run_calibration_evalue_gate(
    baseline_results: Sequence[Any],
    candidate_results: Sequence[Any],
    cases: Sequence[Mapping[str, Any]],
    *,
    metric: str = "brier",
    threshold: float = 20.0,
    lambda_max: float = 0.5,
    min_steps: int = 5,
    futility_threshold: float = 0.05,
    early_stop: bool = True,
    eps: float = 1e-12,
) -> EValueReport:
    """Run an anytime-valid sequential e-value gate on paired calibration losses."""
    if not (len(baseline_results) == len(candidate_results) == len(cases)):
        raise ValueError(
            f"Length mismatch: {len(baseline_results)} baseline, "
            f"{len(candidate_results)} candidate, {len(cases)} cases"
        )
    if not cases:
        raise ValueError("run_calibration_evalue_gate requires at least one case")

    from .calibration import item_brier_loss, item_log_loss

    if metric == "brier":
        baseline_losses = [item_brier_loss(r, c) for r, c in zip(baseline_results, cases)]
        candidate_losses = [item_brier_loss(r, c) for r, c in zip(candidate_results, cases)]
    elif metric == "log_loss":
        baseline_losses = [
            item_log_loss(r, c, eps=eps, normalized=True)
            for r, c in zip(baseline_results, cases)
        ]
        candidate_losses = [
            item_log_loss(r, c, eps=eps, normalized=True)
            for r, c in zip(candidate_results, cases)
        ]
    else:
        raise ValueError(f"Unsupported calibration metric: {metric!r}")

    return run_paired_evalue_test(
        baseline_losses,
        candidate_losses,
        threshold=threshold,
        lambda_max=lambda_max,
        min_steps=min_steps,
        futility_threshold=futility_threshold,
        early_stop=early_stop,
    )


__all__ = [
    "EValueReport",
    "EValueStep",
    "SequentialEProcess",
    "run_calibration_evalue_gate",
    "run_paired_evalue_test",
]
