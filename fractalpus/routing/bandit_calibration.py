# wiring-exempt: reason=CLI-invoked calibration evaluator; runtime hook/autopilot wiring tracked separately expiry=2027-06-30
"""Closed-loop Thompson/Pareto posterior calibration evaluator.

Reads ``routing_ledger.jsonl`` outcomes (or deterministic offline replay JSONL
ledgers) and computes empirical posterior calibration metrics:

* Brier score
* Expected Calibration Error (ECE) across equal-width probability bins
* Posterior-vs-flat-prior lift on CI first-pass rate
* Empirical cost per merged PR
* Structured calibration verdict (``calibrated``, ``under_confident``,
  ``over_confident``, ``insufficient_data``) with per-arm posterior diagnostics.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.ledger import (
    _clamp_unit_float,
    _parse_strict_outcome_bool,
    _safe_float,
)
from fractalpus.routing.decision_ledger import resolve_routing_ledger_path

VERDICT_CALIBRATED = "calibrated"
VERDICT_UNDER_CONFIDENT = "under_confident"
VERDICT_OVER_CONFIDENT = "over_confident"
VERDICT_INSUFFICIENT_DATA = "insufficient_data"

_OUTCOME_KEYS: tuple[str, ...] = (
    "verified_pass",
    "pass_at_1",
    "ci_passed",
    "passed",
    "first_pass_merge",
    "first_pass_ci",
    "merged",
    "outcome",
    "status",
)
_MERGED_KEYS: tuple[str, ...] = (
    "first_pass_merge",
    "merged",
    "pr_merged",
)
_PREDICTED_PROB_KEYS: tuple[str, ...] = (
    "predicted_prob",
    "posterior_mean",
    "p_hat",
    "expected_pass_prob",
    "confidence",
)
_COST_KEYS: tuple[str, ...] = (
    "token_cost_usd",
    "actual_cost_usd",
    "cost_usd",
    "estimated_cost_usd",
)


@dataclass(frozen=True)
class CalibrationObservation:
    """Normalized routing ledger outcome for calibration evaluation."""

    arm_id: str
    passed: bool
    merged: bool
    predicted_prob: float | None = None
    cost_usd: float = 0.0


@dataclass(frozen=True)
class CalibrationBin:
    """Single equal-width probability bin for Expected Calibration Error."""

    bin_index: int
    lower: float
    upper: float
    count: int
    avg_confidence: float
    empirical_accuracy: float
    gap: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "bin_index": self.bin_index,
            "lower": round(self.lower, 6),
            "upper": round(self.upper, 6),
            "count": self.count,
            "avg_confidence": round(self.avg_confidence, 6),
            "empirical_accuracy": round(self.empirical_accuracy, 6),
            "gap": round(self.gap, 6),
        }


@dataclass(frozen=True)
class ArmPosteriorDiagnostic:
    """Per-arm Beta posterior and empirical calibration diagnostics."""

    arm_id: str
    trials: int
    successes: int
    merged_prs: int
    alpha: float
    beta: float
    posterior_mean: float
    empirical_pass_rate: float
    mean_predicted_prob: float
    brier_score: float
    total_cost_usd: float
    cost_per_merged_pr_usd: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "trials": self.trials,
            "successes": self.successes,
            "merged_prs": self.merged_prs,
            "alpha": round(self.alpha, 6),
            "beta": round(self.beta, 6),
            "posterior_mean": round(self.posterior_mean, 6),
            "empirical_pass_rate": round(self.empirical_pass_rate, 6),
            "mean_predicted_prob": round(self.mean_predicted_prob, 6),
            "brier_score": round(self.brier_score, 6),
            "total_cost_usd": round(self.total_cost_usd, 6),
            "cost_per_merged_pr_usd": (
                round(self.cost_per_merged_pr_usd, 6)
                if self.cost_per_merged_pr_usd is not None
                else None
            ),
        }


@dataclass(frozen=True)
class CalibrationReport:
    """Structured calibration evaluation report."""

    verdict: str
    ledger_path: str
    replay_mode: bool
    total_rows: int
    valid_observations: int
    malformed_rows: int
    skipped_rows: int
    brier_score: float | None
    ece: float | None
    mean_confidence: float | None
    empirical_ci_first_pass_rate: float | None
    flat_prior_ci_first_pass_rate: float | None
    posterior_policy_ci_first_pass_rate: float | None
    posterior_vs_flat_prior_lift: float | None
    empirical_vs_flat_prior_lift: float | None
    total_cost_usd: float
    merged_prs: int
    empirical_cost_per_merged_pr_usd: float | None
    flat_prior_cost_per_merged_pr_usd: float | None
    bins: tuple[CalibrationBin, ...]
    arms: tuple[ArmPosteriorDiagnostic, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "ledger_path": self.ledger_path,
            "replay_mode": self.replay_mode,
            "total_rows": self.total_rows,
            "valid_observations": self.valid_observations,
            "malformed_rows": self.malformed_rows,
            "skipped_rows": self.skipped_rows,
            "brier_score": (
                round(self.brier_score, 6) if self.brier_score is not None else None
            ),
            "ece": round(self.ece, 6) if self.ece is not None else None,
            "mean_confidence": (
                round(self.mean_confidence, 6)
                if self.mean_confidence is not None
                else None
            ),
            "empirical_ci_first_pass_rate": (
                round(self.empirical_ci_first_pass_rate, 6)
                if self.empirical_ci_first_pass_rate is not None
                else None
            ),
            "flat_prior_ci_first_pass_rate": (
                round(self.flat_prior_ci_first_pass_rate, 6)
                if self.flat_prior_ci_first_pass_rate is not None
                else None
            ),
            "posterior_policy_ci_first_pass_rate": (
                round(self.posterior_policy_ci_first_pass_rate, 6)
                if self.posterior_policy_ci_first_pass_rate is not None
                else None
            ),
            "posterior_vs_flat_prior_lift": (
                round(self.posterior_vs_flat_prior_lift, 6)
                if self.posterior_vs_flat_prior_lift is not None
                else None
            ),
            "empirical_vs_flat_prior_lift": (
                round(self.empirical_vs_flat_prior_lift, 6)
                if self.empirical_vs_flat_prior_lift is not None
                else None
            ),
            "total_cost_usd": round(self.total_cost_usd, 6),
            "merged_prs": self.merged_prs,
            "empirical_cost_per_merged_pr_usd": (
                round(self.empirical_cost_per_merged_pr_usd, 6)
                if self.empirical_cost_per_merged_pr_usd is not None
                else None
            ),
            "flat_prior_cost_per_merged_pr_usd": (
                round(self.flat_prior_cost_per_merged_pr_usd, 6)
                if self.flat_prior_cost_per_merged_pr_usd is not None
                else None
            ),
            "bins": [b.to_dict() for b in self.bins],
            "arms": [a.to_dict() for a in self.arms],
        }


def _extract_arm_id(row: Mapping[str, Any]) -> str:
    raw_arm = row.get("arm_id") or row.get("arm")
    if isinstance(raw_arm, str) and raw_arm.strip():
        return raw_arm.strip()
    role = str(row.get("role") or "").strip()
    tier = str(row.get("model_tier") or row.get("tier") or "").strip()
    model = str(row.get("model") or "").strip()
    if role and tier:
        return f"{role}:{tier}"
    if tier:
        return tier
    if model:
        return model
    if role:
        return role
    return "default"


def _extract_passed(row: Mapping[str, Any]) -> bool | None:
    if row.get("rolled_back") is True:
        return False
    for key in _OUTCOME_KEYS:
        if key in row and row[key] is not None:
            parsed = _parse_strict_outcome_bool(row[key])
            if parsed is not None:
                return parsed
    raw_reward = row.get("reward")
    if raw_reward is not None and not isinstance(raw_reward, bool):
        try:
            val = float(raw_reward)
        except (TypeError, ValueError, OverflowError):
            return None
        if math.isfinite(val):
            return val > 0.0
    return None


def _extract_merged(row: Mapping[str, Any], default_passed: bool) -> bool:
    for key in _MERGED_KEYS:
        if key in row and row[key] is not None:
            parsed = _parse_strict_outcome_bool(row[key])
            if parsed is not None:
                return parsed
    return default_passed


def _extract_predicted_prob(row: Mapping[str, Any]) -> float | None:
    for key in _PREDICTED_PROB_KEYS:
        if key in row and row[key] is not None:
            parsed = _clamp_unit_float(row[key])
            if parsed is not None:
                return parsed
    return None


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-finite JSON constant rejected: {token}")


def _extract_cost_usd(row: Mapping[str, Any]) -> float | None:
    for key in _COST_KEYS:
        if key in row and row[key] is not None:
            parsed = _safe_float(row[key])
            if parsed is None or not math.isfinite(parsed) or parsed < 0.0:
                return None
            return parsed
    return 0.0


def parse_observation_row(row: Mapping[str, Any]) -> CalibrationObservation | None:
    """Convert a raw JSON dict into a :class:`CalibrationObservation`, or ``None`` if unusable."""
    passed = _extract_passed(row)
    if passed is None:
        return None
    arm_id = _extract_arm_id(row)
    merged = _extract_merged(row, passed)
    predicted_prob = _extract_predicted_prob(row)
    cost_usd = _extract_cost_usd(row)
    if cost_usd is None:
        return None
    return CalibrationObservation(
        arm_id=arm_id,
        passed=passed,
        merged=merged,
        predicted_prob=predicted_prob,
        cost_usd=cost_usd,
    )


_LEDGER_LOAD_CACHE: dict[
    str,
    tuple[int, int, tuple[CalibrationObservation, ...], int, int, int],
] = {}
_CALIBRATION_REPORT_CACHE: dict[
    tuple[Any, ...],
    tuple[int, int, CalibrationReport],
] = {}


def load_calibration_observations(
    path: Path | str,
) -> tuple[list[CalibrationObservation], int, int, int]:
    """Load observations from a JSONL ledger file.

    Returns ``(observations, total_rows, malformed_rows, skipped_rows)``.
    """
    ledger = Path(path)
    if not ledger.exists():
        return [], 0, 0, 0

    try:
        st = ledger.stat()
        stat_key = (st.st_mtime_ns, st.st_size)
        cache_key = str(ledger.resolve())
    except OSError:
        stat_key = None
        cache_key = ""

    if stat_key is not None:
        cached = _LEDGER_LOAD_CACHE.get(cache_key)
        if cached is not None and cached[0] == stat_key[0] and cached[1] == stat_key[1]:
            return list(cached[2]), cached[3], cached[4], cached[5]

    observations: list[CalibrationObservation] = []
    total_rows = 0
    malformed_rows = 0
    skipped_rows = 0

    for raw_line in ledger.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        total_rows += 1
        try:
            obj = json.loads(line, parse_constant=_reject_json_constant)
        except ValueError:
            malformed_rows += 1
            continue
        if not isinstance(obj, dict):
            malformed_rows += 1
            continue
        obs = parse_observation_row(obj)
        if obs is None:
            skipped_rows += 1
            continue
        observations.append(obs)

    if stat_key is not None:
        _LEDGER_LOAD_CACHE[cache_key] = (
            stat_key[0],
            stat_key[1],
            tuple(observations),
            total_rows,
            malformed_rows,
            skipped_rows,
        )

    return observations, total_rows, malformed_rows, skipped_rows


def _classify_verdict(
    *,
    valid_observations: int,
    min_samples: int,
    brier_score: float | None,
    ece: float | None,
    mean_confidence: float | None,
    empirical_pass_rate: float | None,
    ece_threshold: float,
    brier_threshold: float,
) -> str:
    if (
        valid_observations < min_samples
        or brier_score is None
        or ece is None
        or mean_confidence is None
        or empirical_pass_rate is None
    ):
        return VERDICT_INSUFFICIENT_DATA
    if ece <= ece_threshold and brier_score <= brier_threshold:
        return VERDICT_CALIBRATED
    if mean_confidence > empirical_pass_rate:
        return VERDICT_OVER_CONFIDENT
    return VERDICT_UNDER_CONFIDENT


def evaluate_observations(
    observations: Sequence[CalibrationObservation],
    *,
    ledger_path: str = "",
    replay_mode: bool = False,
    total_rows: int | None = None,
    malformed_rows: int = 0,
    skipped_rows: int = 0,
    num_bins: int = 10,
    min_samples: int = 5,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
    ece_threshold: float = 0.10,
    brier_threshold: float = 0.25,
) -> CalibrationReport:
    """Compute closed-loop posterior calibration metrics over an observation sequence."""
    if isinstance(num_bins, bool) or not isinstance(num_bins, int) or num_bins < 1:
        raise ValueError("num_bins must be a positive integer")
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 0:
        raise ValueError("min_samples must be a non-negative integer")
    if (
        isinstance(prior_alpha, bool)
        or not math.isfinite(float(prior_alpha))
        or float(prior_alpha) <= 0.0
    ):
        raise ValueError("prior_alpha must be a finite positive float")
    if (
        isinstance(prior_beta, bool)
        or not math.isfinite(float(prior_beta))
        or float(prior_beta) <= 0.0
    ):
        raise ValueError("prior_beta must be a finite positive float")
    if (
        isinstance(ece_threshold, bool)
        or not math.isfinite(float(ece_threshold))
        or float(ece_threshold) < 0.0
    ):
        raise ValueError("ece_threshold must be a finite non-negative float")
    if (
        isinstance(brier_threshold, bool)
        or not math.isfinite(float(brier_threshold))
        or float(brier_threshold) < 0.0
    ):
        raise ValueError("brier_threshold must be a finite non-negative float")

    n_bins = num_bins
    alpha_0 = float(prior_alpha)
    beta_0 = float(prior_beta)
    n_obs = len(observations)
    effective_total = total_rows if total_rows is not None else n_obs

    if n_obs == 0:
        return CalibrationReport(
            verdict=VERDICT_INSUFFICIENT_DATA,
            ledger_path=ledger_path,
            replay_mode=replay_mode,
            total_rows=effective_total,
            valid_observations=0,
            malformed_rows=malformed_rows,
            skipped_rows=skipped_rows,
            brier_score=None,
            ece=None,
            mean_confidence=None,
            empirical_ci_first_pass_rate=None,
            flat_prior_ci_first_pass_rate=None,
            posterior_policy_ci_first_pass_rate=None,
            posterior_vs_flat_prior_lift=None,
            empirical_vs_flat_prior_lift=None,
            total_cost_usd=0.0,
            merged_prs=0,
            empirical_cost_per_merged_pr_usd=None,
            flat_prior_cost_per_merged_pr_usd=None,
            bins=(),
            arms=(),
        )

    arm_state: dict[str, dict[str, Any]] = {}
    bin_counts: list[int] = [0] * n_bins
    bin_conf_sums: list[float] = [0.0] * n_bins
    bin_acc_sums: list[float] = [0.0] * n_bins

    total_brier = 0.0
    total_conf = 0.0
    total_passed = 0
    total_merged = 0
    total_cost = 0.0

    for obs in observations:
        if not isinstance(obs.arm_id, str) or not obs.arm_id.strip():
            raise ValueError("observation.arm_id must be a non-empty string")
        if not isinstance(obs.passed, bool) or not isinstance(obs.merged, bool):
            raise TypeError("observation.passed and observation.merged must be bool")
        if obs.predicted_prob is not None and (
            isinstance(obs.predicted_prob, bool)
            or not math.isfinite(float(obs.predicted_prob))
            or not (0.0 <= float(obs.predicted_prob) <= 1.0)
        ):
            raise ValueError("observation.predicted_prob must be a finite float in [0.0, 1.0]")
        if (
            isinstance(obs.cost_usd, bool)
            or not math.isfinite(float(obs.cost_usd))
            or float(obs.cost_usd) < 0.0
        ):
            raise ValueError("observation.cost_usd must be a finite non-negative float")

        state = arm_state.get(obs.arm_id)
        if state is None:
            state = {
                "alpha": alpha_0,
                "beta": beta_0,
                "trials": 0,
                "successes": 0,
                "merged_prs": 0,
                "brier_sum": 0.0,
                "pred_sum": 0.0,
                "cost_sum": 0.0,
            }
            arm_state[obs.arm_id] = state

        p_hat = (
            obs.predicted_prob
            if obs.predicted_prob is not None
            else state["alpha"] / (state["alpha"] + state["beta"])
        )
        y = 1.0 if obs.passed else 0.0
        sq_err = (p_hat - y) ** 2

        total_brier += sq_err
        total_conf += p_hat
        total_passed += 1 if obs.passed else 0
        total_merged += 1 if obs.merged else 0
        total_cost += obs.cost_usd

        bin_idx = min(n_bins - 1, int(p_hat * n_bins))
        bin_counts[bin_idx] += 1
        bin_conf_sums[bin_idx] += p_hat
        bin_acc_sums[bin_idx] += y

        state["trials"] += 1
        state["successes"] += 1 if obs.passed else 0
        state["merged_prs"] += 1 if obs.merged else 0
        state["brier_sum"] += sq_err
        state["pred_sum"] += p_hat
        state["cost_sum"] += obs.cost_usd
        state["alpha"] += y
        state["beta"] += 1.0 - y

    brier_score = total_brier / n_obs
    mean_confidence = total_conf / n_obs
    empirical_pass_rate = total_passed / n_obs

    bins: list[CalibrationBin] = []
    ece = 0.0
    for idx in range(n_bins):
        count = bin_counts[idx]
        lower = idx / n_bins
        upper = (idx + 1) / n_bins
        if count == 0:
            bins.append(
                CalibrationBin(
                    bin_index=idx,
                    lower=lower,
                    upper=upper,
                    count=0,
                    avg_confidence=0.0,
                    empirical_accuracy=0.0,
                    gap=0.0,
                )
            )
            continue
        avg_conf = bin_conf_sums[idx] / count
        emp_acc = bin_acc_sums[idx] / count
        gap = abs(avg_conf - emp_acc)
        ece += (count / n_obs) * gap
        bins.append(
            CalibrationBin(
                bin_index=idx,
                lower=lower,
                upper=upper,
                count=count,
                avg_confidence=avg_conf,
                empirical_accuracy=emp_acc,
                gap=gap,
            )
        )

    arm_diagnostics: list[ArmPosteriorDiagnostic] = []
    for arm_id in sorted(arm_state):
        st = arm_state[arm_id]
        trials = int(st["trials"])
        successes = int(st["successes"])
        merged_prs = int(st["merged_prs"])
        alpha = float(st["alpha"])
        beta = float(st["beta"])
        post_mean = alpha / (alpha + beta)
        emp_rate = successes / trials if trials > 0 else 0.0
        mean_pred = st["pred_sum"] / trials if trials > 0 else 0.0
        arm_brier = st["brier_sum"] / trials if trials > 0 else 0.0
        arm_cost = float(st["cost_sum"])
        cost_per_merged = arm_cost / merged_prs if merged_prs > 0 else None
        arm_diagnostics.append(
            ArmPosteriorDiagnostic(
                arm_id=arm_id,
                trials=trials,
                successes=successes,
                merged_prs=merged_prs,
                alpha=alpha,
                beta=beta,
                posterior_mean=post_mean,
                empirical_pass_rate=emp_rate,
                mean_predicted_prob=mean_pred,
                brier_score=arm_brier,
                total_cost_usd=arm_cost,
                cost_per_merged_pr_usd=cost_per_merged,
            )
        )

    num_arms = len(arm_diagnostics)
    flat_prior_pass_rate = (
        sum(a.empirical_pass_rate for a in arm_diagnostics) / num_arms
        if num_arms > 0
        else 0.0
    )

    # Deterministic posterior-weighted policy expected CI first-pass rate
    # (proportional to posterior_mean^2 to concentrate mass on stronger arms).
    raw_weights = [max(1e-9, a.posterior_mean ** 2) for a in arm_diagnostics]
    weight_sum = sum(raw_weights)
    posterior_policy_pass_rate = (
        sum(
            (w / weight_sum) * a.empirical_pass_rate
            for w, a in zip(raw_weights, arm_diagnostics, strict=True)
        )
        if weight_sum > 0.0
        else empirical_pass_rate
    )

    posterior_lift = posterior_policy_pass_rate - flat_prior_pass_rate
    empirical_lift = empirical_pass_rate - flat_prior_pass_rate

    empirical_cost_per_merged = (
        total_cost / total_merged if total_merged > 0 else None
    )
    flat_prior_mean_cost_per_trial = (
        sum(a.total_cost_usd / a.trials for a in arm_diagnostics if a.trials > 0)
        / num_arms
        if num_arms > 0
        else 0.0
    )
    flat_prior_merge_rate = (
        sum(a.merged_prs / a.trials for a in arm_diagnostics if a.trials > 0)
        / num_arms
        if num_arms > 0
        else 0.0
    )
    flat_prior_cost_per_merged = (
        flat_prior_mean_cost_per_trial / flat_prior_merge_rate
        if flat_prior_merge_rate > 0.0
        else None
    )

    verdict = _classify_verdict(
        valid_observations=n_obs,
        min_samples=min_samples,
        brier_score=brier_score,
        ece=ece,
        mean_confidence=mean_confidence,
        empirical_pass_rate=empirical_pass_rate,
        ece_threshold=ece_threshold,
        brier_threshold=brier_threshold,
    )

    return CalibrationReport(
        verdict=verdict,
        ledger_path=ledger_path,
        replay_mode=replay_mode,
        total_rows=effective_total,
        valid_observations=n_obs,
        malformed_rows=malformed_rows,
        skipped_rows=skipped_rows,
        brier_score=brier_score,
        ece=ece,
        mean_confidence=mean_confidence,
        empirical_ci_first_pass_rate=empirical_pass_rate,
        flat_prior_ci_first_pass_rate=flat_prior_pass_rate,
        posterior_policy_ci_first_pass_rate=posterior_policy_pass_rate,
        posterior_vs_flat_prior_lift=posterior_lift,
        empirical_vs_flat_prior_lift=empirical_lift,
        total_cost_usd=total_cost,
        merged_prs=total_merged,
        empirical_cost_per_merged_pr_usd=empirical_cost_per_merged,
        flat_prior_cost_per_merged_pr_usd=flat_prior_cost_per_merged,
        bins=tuple(bins),
        arms=tuple(arm_diagnostics),
    )


def evaluate_calibration(
    ledger_path: Path | str | None = None,
    *,
    ops_dir: Path | str | None = None,
    replay_mode: bool = False,
    num_bins: int = 10,
    min_samples: int = 5,
    prior_alpha: float = 1.0,
    prior_beta: float = 1.0,
    ece_threshold: float = 0.10,
    brier_threshold: float = 0.25,
) -> CalibrationReport:
    """Evaluate closed-loop Thompson posterior calibration from a JSONL ledger."""
    resolved = resolve_routing_ledger_path(ops_dir, ledger_path=ledger_path)
    report_key: tuple[Any, ...] | None = None
    stat_key: tuple[int, int] | None = None
    try:
        st = Path(resolved).stat()
        stat_key = (st.st_mtime_ns, st.st_size)
        report_key = (
            str(Path(resolved).resolve()),
            bool(replay_mode),
            num_bins,
            min_samples,
            float(prior_alpha),
            float(prior_beta),
            float(ece_threshold),
            float(brier_threshold),
        )
        cached = _CALIBRATION_REPORT_CACHE.get(report_key)
        if cached is not None and cached[0] == stat_key[0] and cached[1] == stat_key[1]:
            return cached[2]
    except OSError:
        report_key = None
        stat_key = None

    observations, total_rows, malformed_rows, skipped_rows = (
        load_calibration_observations(resolved)
    )
    report = evaluate_observations(
        observations,
        ledger_path=str(resolved),
        replay_mode=replay_mode,
        total_rows=total_rows,
        malformed_rows=malformed_rows,
        skipped_rows=skipped_rows,
        num_bins=num_bins,
        min_samples=min_samples,
        prior_alpha=prior_alpha,
        prior_beta=prior_beta,
        ece_threshold=ece_threshold,
        brier_threshold=brier_threshold,
    )
    if report_key is not None and stat_key is not None:
        _CALIBRATION_REPORT_CACHE[report_key] = (stat_key[0], stat_key[1], report)
    return report


def _fmt_opt(value: float | None, precision: int = 4, prefix: str = "") -> str:
    if value is None:
        return "n/a"
    return f"{prefix}{value:.{precision}f}"


def format_calibration_summary(report: CalibrationReport) -> str:
    """Render a concise plain-English calibration summary."""
    mode = "offline-replay" if report.replay_mode else "live-ledger"
    lines = [
        f"Routing Calibration Verdict: {report.verdict} ({mode})",
        f"Ledger: {report.ledger_path}",
        (
            f"Observations: valid={report.valid_observations} "
            f"total={report.total_rows} malformed={report.malformed_rows} "
            f"skipped={report.skipped_rows}"
        ),
        (
            f"Calibration: brier={_fmt_opt(report.brier_score)} "
            f"ece={_fmt_opt(report.ece)} "
            f"mean_confidence={_fmt_opt(report.mean_confidence)}"
        ),
        (
            f"CI First-Pass Rate: empirical={_fmt_opt(report.empirical_ci_first_pass_rate)} "
            f"flat_prior={_fmt_opt(report.flat_prior_ci_first_pass_rate)} "
            f"posterior_policy={_fmt_opt(report.posterior_policy_ci_first_pass_rate)} "
            f"lift={_fmt_opt(report.posterior_vs_flat_prior_lift)}"
        ),
        (
            f"Cost per Merged PR: empirical={_fmt_opt(report.empirical_cost_per_merged_pr_usd, prefix='$')} "
            f"flat_prior={_fmt_opt(report.flat_prior_cost_per_merged_pr_usd, prefix='$')} "
            f"(merged_prs={report.merged_prs}, total_cost=${report.total_cost_usd:.4f})"
        ),
    ]
    if report.arms:
        lines.append("Arms:")
        for arm in report.arms:
            lines.append(
                f"  - {arm.arm_id}: n={arm.trials} pass_rate={arm.empirical_pass_rate:.4f} "
                f"posterior_mean={arm.posterior_mean:.4f} brier={arm.brier_score:.4f} "
                f"cost_per_merged={_fmt_opt(arm.cost_per_merged_pr_usd, prefix='$')}"
            )
    return "\n".join(lines)
