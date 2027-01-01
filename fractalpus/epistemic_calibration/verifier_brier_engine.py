"""Epistemic Verifier Calibration & Brier-Score Engine (#2107).

Pure Python 3.10+ standard-library engine that scores verifier probability
predictions against ground-truth merge/CI outcomes, detects overconfident
rubber-stamping, applies post-hoc probability calibration (Platt scaling,
PAVA isotonic regression, and temperature scaling), and outputs Bayesian-shrunk
quorum weights with DecisionContractV1 / DecisionEffectV1 envelopes.

Supports any dynamically observed ``verifier_id`` (no closed hardcoded enum)
and imposes no invented slot/concurrency caps.
"""

from __future__ import annotations

import json
import math
import statistics
import uuid
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.epistemic_calibration.drift_monitor import CalibrationDriftMonitor
from fractalpus.evolve_calibration import brier_score, ece_10bin
from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.storage_io import locked_append_jsonl

DEFAULT_PREDICTIONS_PATH = Path(".ops/verifier_predictions.jsonl")
VALID_VERDICTS: frozenset[str] = frozenset({"pass", "block", "warn"})
VALID_OUTCOME_TYPES: frozenset[str] = frozenset(
    {"clean_merge", "ci_failure", "revert", "post_merge_bug", "unknown"}
)
DEFECT_OUTCOME_TYPES: frozenset[str] = frozenset(
    {"ci_failure", "revert", "post_merge_bug"}
)
DEFAULT_PRIOR_STRENGTH = 5.0
DEFAULT_PRIOR_WEIGHT = 0.5
DEFAULT_RUBBER_STAMP_CONF = 0.85
DEFAULT_EPS = 1e-12

_LOGIT_CLIP = 1e-6
_MIN_QUORUM_WEIGHT = 0.001
_MIN_RUBBER_STAMP_PENALTY = 0.05
_BASELINE_BRIER = 0.25
_BASELINE_LOG_LOSS = math.log(2.0)
_PROB_PAIR_TOL = 1e-6
_VALID_RECAL_METHODS: frozenset[str] = frozenset(
    {"platt", "isotonic", "temperature", "all"}
)
_ORGAN_ID = "epistemic_verifier_brier_engine"

__all__ = [
    "DEFAULT_EPS",
    "DEFAULT_PREDICTIONS_PATH",
    "DEFAULT_PRIOR_STRENGTH",
    "DEFAULT_PRIOR_WEIGHT",
    "DEFAULT_RUBBER_STAMP_CONF",
    "DEFECT_OUTCOME_TYPES",
    "VALID_OUTCOME_TYPES",
    "VALID_VERDICTS",
    "IsotonicCalibrator",
    "OnlineVerifierBrierTracker",
    "PlattCalibrator",
    "ReliabilityBin",
    "TemperatureCalibrator",
    "VerifierBrierDriftSnapshot",
    "VerifierCalibrationReport",
    "VerifierPrediction",
    "append_prediction",
    "build_decision_envelope",
    "compute_brier_score",
    "compute_log_loss",
    "compute_reliability_bins",
    "evaluate_verifier",
    "fit_isotonic_regression",
    "fit_platt_scaling",
    "fit_temperature_scaling",
    "load_predictions",
    "make_prediction",
    "recalibrate_verifiers",
    "score_all_verifiers",
    "weighted_verifier_vote",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clip_prob(p: float, eps: float = _LOGIT_CLIP) -> float:
    pf = _validate_probability(p, "p")
    return min(1.0 - eps, max(eps, pf))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 700.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -700.0))
    return z / (1.0 + z)


def _logit(p: float, eps: float = _LOGIT_CLIP) -> float:
    pc = _clip_prob(p, eps=eps)
    return math.log(pc / (1.0 - pc))


def _validate_probability(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number in [0.0, 1.0], got {value!r}.")
    try:
        pf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite, got {value!r}.") from exc
    if not math.isfinite(pf) or not (0.0 <= pf <= 1.0):
        raise ValueError(f"{name} must be finite and in [0.0, 1.0], got {value!r}.")
    return pf


def _validate_outcome_int(value: Any, name: str = "outcome") -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be 0 or 1, got {value!r}.")
    try:
        vf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be 0 or 1, got {value!r}.") from exc
    if not math.isfinite(vf) or vf not in (0.0, 1.0):
        raise ValueError(f"{name} must be 0 or 1, got {value!r}.")
    return int(vf)


def _validate_nonneg_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}.")
    try:
        vf = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be finite, got {value!r}.") from exc
    if not math.isfinite(vf) or vf < 0.0:
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}.")
    return vf


def _validate_prob_outcome_pair(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
) -> tuple[list[float], list[int]]:
    n_pred = len(predictions)
    n_out = len(outcomes)
    if n_pred == 0:
        raise ValueError("predictions and outcomes must be non-empty.")
    if n_pred != n_out:
        raise ValueError(
            f"predictions and outcomes must have equal length, got {n_pred} and {n_out}."
        )
    probs = [_validate_probability(p, f"predictions[{i}]") for i, p in enumerate(predictions)]
    ys = [_validate_outcome_int(y, f"outcomes[{i}]") for i, y in enumerate(outcomes)]
    return probs, ys


@dataclass(frozen=True)
class VerifierPrediction:
    """Single probability prediction emitted by any verifier."""

    verifier_id: str
    p_bug: float
    p_pass: float
    verdict: str
    timestamp_utc: str
    pr_ref: str = ""
    commit_sha: str = ""
    outcome: int | None = None
    outcome_type: str = "unknown"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verifier_id": self.verifier_id,
            "p_bug": self.p_bug,
            "p_pass": self.p_pass,
            "verdict": self.verdict,
            "timestamp_utc": self.timestamp_utc,
            "pr_ref": self.pr_ref,
            "commit_sha": self.commit_sha,
            "outcome": self.outcome,
            "outcome_type": self.outcome_type,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> VerifierPrediction:
        if not isinstance(data, Mapping):
            raise ValueError("Prediction record must be a mapping.")
        # Interoperability with fractalpus.calibration.brier_tracker.CalibrationOutcome
        if "persona" in data and "verifier_id" not in data:
            meta: dict[str, Any] = {}
            raw_meta = data.get("metadata")
            if isinstance(raw_meta, Mapping):
                meta.update(raw_meta)
            if "evidence_ref" in data and data.get("evidence_ref") is not None:
                meta["evidence_ref"] = data["evidence_ref"]
            if "issue_number" in data and data.get("issue_number") is not None:
                meta["issue_number"] = data["issue_number"]
            actual_defect = data.get("actual_defect")
            if actual_defect is None:
                co_outcome: int | None = None
                co_outcome_type = str(data.get("outcome_type", "unknown"))
            else:
                co_outcome = int(bool(actual_defect))
                co_outcome_type = "post_merge_bug" if co_outcome == 1 else "clean_merge"
            pr_ref_raw = data.get("pr_ref")
            if pr_ref_raw is None and data.get("pr_number") is not None:
                pr_ref_raw = str(data["pr_number"])
            return make_prediction(
                data.get("persona"),  # type: ignore[arg-type]
                p_bug=data.get("predicted_prob", data.get("p_bug")),
                p_pass=data.get("p_pass"),
                verdict=data.get("verdict", "pass"),
                timestamp_utc=data.get("timestamp_utc"),
                pr_ref="" if pr_ref_raw is None else str(pr_ref_raw),
                commit_sha=data.get("commit_sha", ""),
                outcome=co_outcome,
                outcome_type=co_outcome_type,
                metadata=meta,
            )
        return make_prediction(
            data.get("verifier_id"),  # type: ignore[arg-type]
            p_bug=data.get("p_bug"),
            p_pass=data.get("p_pass"),
            verdict=data.get("verdict", "pass"),
            timestamp_utc=data.get("timestamp_utc"),
            pr_ref=data.get("pr_ref", ""),
            commit_sha=data.get("commit_sha", ""),
            outcome=data.get("outcome"),
            outcome_type=data.get("outcome_type", "unknown"),
            metadata=data.get("metadata"),
        )


@dataclass(frozen=True)
class ReliabilityBin:
    """Single equal-width reliability diagram bin."""

    bin_idx: int
    bin_low: float
    bin_high: float
    count: int
    mean_predicted: float | None
    empirical_rate: float | None
    gap: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "bin_idx": self.bin_idx,
            "bin_low": self.bin_low,
            "bin_high": self.bin_high,
            "count": self.count,
            "mean_predicted": self.mean_predicted,
            "empirical_rate": self.empirical_rate,
            "gap": self.gap,
        }


@dataclass(frozen=True)
class PlattCalibrator:
    """1D logistic (Platt) probability calibrator: sigmoid(a * logit(p) + b)."""

    a: float
    b: float
    fitted: bool
    sample_count: int
    nll_before: float
    nll_after: float
    brier_before: float
    brier_after: float

    def calibrate_one(self, p: float) -> float:
        pf = _validate_probability(p, "p")
        if not self.fitted:
            return pf
        return _sigmoid(self.a * _logit(pf) + self.b)

    def calibrate(self, probs: Sequence[float]) -> list[float]:
        return [self.calibrate_one(p) for p in probs]

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": "platt",
            "a": self.a,
            "b": self.b,
            "fitted": self.fitted,
            "sample_count": self.sample_count,
            "nll_before": self.nll_before,
            "nll_after": self.nll_after,
            "brier_before": self.brier_before,
            "brier_after": self.brier_after,
        }


@dataclass(frozen=True)
class IsotonicCalibrator:
    """Monotone non-decreasing PAVA step calibrator."""

    blocks: list[tuple[float, float, float]]
    fitted: bool
    sample_count: int
    nll_before: float
    nll_after: float
    brier_before: float
    brier_after: float

    def calibrate_one(self, p: float) -> float:
        pf = _validate_probability(p, "p")
        if not self.fitted or not self.blocks:
            return pf
        if pf <= self.blocks[0][1]:
            return self.blocks[0][2]
        if pf >= self.blocks[-1][0]:
            return self.blocks[-1][2]
        for idx, (x_low, x_high, y_hat) in enumerate(self.blocks):
            if x_low <= pf <= x_high:
                return y_hat
            if idx + 1 < len(self.blocks):
                next_low, _, next_y = self.blocks[idx + 1]
                if x_high < pf < next_low:
                    span = next_low - x_high
                    if span <= 0.0:
                        return next_y
                    t = (pf - x_high) / span
                    return y_hat + t * (next_y - y_hat)
        return self.blocks[-1][2]

    def calibrate(self, probs: Sequence[float]) -> list[float]:
        return [self.calibrate_one(p) for p in probs]

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": "isotonic",
            "blocks": [[x_lo, x_hi, y_hat] for x_lo, x_hi, y_hat in self.blocks],
            "fitted": self.fitted,
            "sample_count": self.sample_count,
            "nll_before": self.nll_before,
            "nll_after": self.nll_after,
            "brier_before": self.brier_before,
            "brier_after": self.brier_after,
        }


@dataclass(frozen=True)
class TemperatureCalibrator:
    """Single-parameter temperature calibrator: sigmoid(logit(p) / temperature)."""

    temperature: float
    fitted: bool
    sample_count: int
    nll_before: float
    nll_after: float
    brier_before: float
    brier_after: float

    def calibrate_one(self, p: float) -> float:
        pf = _validate_probability(p, "p")
        if not self.fitted:
            return pf
        return _sigmoid(_logit(pf) / self.temperature)

    def calibrate(self, probs: Sequence[float]) -> list[float]:
        return [self.calibrate_one(p) for p in probs]

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": "temperature",
            "temperature": self.temperature,
            "fitted": self.fitted,
            "sample_count": self.sample_count,
            "nll_before": self.nll_before,
            "nll_after": self.nll_after,
            "brier_before": self.brier_before,
            "brier_after": self.brier_after,
        }


@dataclass(frozen=True)
class VerifierCalibrationReport:
    """Calibration metrics and quorum weight for a single verifier."""

    verifier_id: str
    sample_count: int
    tp: int
    fp: int
    tn: int
    fn: int
    brier_score: float
    log_loss: float
    ece: float
    n_bins: int
    reliability_bins: list[ReliabilityBin]
    precision: float
    recall: float
    false_alarm_rate: float
    overconfidence_index: float
    rubber_stamp_count: int
    rubber_stamp_misses: int
    rubber_stamp_penalty: float
    quorum_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "verifier_id": self.verifier_id,
            "sample_count": self.sample_count,
            "tp": self.tp,
            "fp": self.fp,
            "tn": self.tn,
            "fn": self.fn,
            "brier_score": self.brier_score,
            "log_loss": self.log_loss,
            "ece": self.ece,
            "n_bins": self.n_bins,
            "reliability_bins": [b.to_dict() for b in self.reliability_bins],
            "precision": self.precision,
            "recall": self.recall,
            "false_alarm_rate": self.false_alarm_rate,
            "overconfidence_index": self.overconfidence_index,
            "rubber_stamp_count": self.rubber_stamp_count,
            "rubber_stamp_misses": self.rubber_stamp_misses,
            "rubber_stamp_penalty": self.rubber_stamp_penalty,
            "quorum_weight": self.quorum_weight,
        }


def make_prediction(
    verifier_id: str,
    *,
    p_bug: float | None = None,
    p_pass: float | None = None,
    verdict: str = "pass",
    timestamp_utc: str | None = None,
    pr_ref: str = "",
    commit_sha: str = "",
    outcome: int | None = None,
    outcome_type: str = "unknown",
    metadata: Mapping[str, Any] | None = None,
) -> VerifierPrediction:
    """Create and validate a normalized ``VerifierPrediction`` record."""
    if not isinstance(verifier_id, str) or not verifier_id.strip():
        raise ValueError("verifier_id must be a non-empty string.")
    vid = verifier_id.strip()

    if p_bug is None and p_pass is None:
        raise ValueError("At least one of p_bug or p_pass must be provided.")
    if p_bug is not None and p_pass is not None:
        pb = _validate_probability(p_bug, "p_bug")
        pp = _validate_probability(p_pass, "p_pass")
        if abs((pb + pp) - 1.0) > _PROB_PAIR_TOL:
            raise ValueError(
                f"Inconsistent probabilities: p_bug={pb} + p_pass={pp} != 1.0."
            )
        pp = 1.0 - pb
    elif p_bug is not None:
        pb = _validate_probability(p_bug, "p_bug")
        pp = 1.0 - pb
    else:
        pp = _validate_probability(p_pass, "p_pass")
        pb = 1.0 - pp
        pp = 1.0 - pb

    if not isinstance(verdict, str):
        raise ValueError(f"verdict must be a string in {sorted(VALID_VERDICTS)}.")
    norm_verdict = verdict.strip().lower()
    if norm_verdict not in VALID_VERDICTS:
        raise ValueError(
            f"Invalid verdict {verdict!r}; expected one of {sorted(VALID_VERDICTS)}."
        )

    if timestamp_utc is None:
        ts = _utc_now_iso()
    elif isinstance(timestamp_utc, str) and timestamp_utc.strip():
        ts = timestamp_utc.strip()
    else:
        raise ValueError("timestamp_utc must be a non-empty ISO-8601 UTC string.")

    if not isinstance(outcome_type, str):
        raise ValueError(
            f"outcome_type must be a string in {sorted(VALID_OUTCOME_TYPES)}."
        )
    norm_otype = outcome_type.strip().lower()
    if norm_otype not in VALID_OUTCOME_TYPES:
        raise ValueError(
            f"Invalid outcome_type {outcome_type!r}; "
            f"expected one of {sorted(VALID_OUTCOME_TYPES)}."
        )

    if outcome is None:
        if norm_otype in DEFECT_OUTCOME_TYPES:
            norm_outcome: int | None = 1
        elif norm_otype == "clean_merge":
            norm_outcome = 0
        else:
            norm_outcome = None
    else:
        norm_outcome = _validate_outcome_int(outcome, "outcome")
        if norm_otype in DEFECT_OUTCOME_TYPES and norm_outcome != 1:
            raise ValueError(
                f"outcome={norm_outcome} conflicts with defect outcome_type={norm_otype!r}."
            )
        if norm_otype == "clean_merge" and norm_outcome != 0:
            raise ValueError(
                f"outcome={norm_outcome} conflicts with outcome_type='clean_merge'."
            )

    if metadata is None:
        clean_meta: dict[str, Any] = {}
    elif isinstance(metadata, Mapping):
        clean_meta = dict(metadata)
    else:
        raise ValueError("metadata must be a mapping or None.")

    return VerifierPrediction(
        verifier_id=vid,
        p_bug=pb,
        p_pass=pp,
        verdict=norm_verdict,
        timestamp_utc=ts,
        pr_ref="" if pr_ref is None else str(pr_ref),
        commit_sha="" if commit_sha is None else str(commit_sha),
        outcome=norm_outcome,
        outcome_type=norm_otype,
        metadata=clean_meta,
    )


def compute_brier_score(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
) -> float:
    """Compute Brier score by delegating to ``evolve_calibration.brier_score``."""
    probs, ys = _validate_prob_outcome_pair(predictions, outcomes)
    return float(brier_score(probs, ys))


def compute_log_loss(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
    *,
    eps: float = DEFAULT_EPS,
) -> float:
    """Compute binary cross-entropy log-loss with safe epsilon clipping."""
    if isinstance(eps, bool) or not isinstance(eps, (int, float)) or not (0.0 < eps < 0.5):
        raise ValueError(f"eps must be a float in (0.0, 0.5), got {eps!r}.")
    probs, ys = _validate_prob_outcome_pair(predictions, outcomes)
    total = 0.0
    for p, y in zip(probs, ys):
        pc = _clip_prob(p, eps=float(eps))
        total -= y * math.log(pc) + (1 - y) * math.log(1.0 - pc)
    return total / len(probs)


def compute_reliability_bins(
    predictions: Sequence[float],
    outcomes: Sequence[int | float],
    *,
    n_bins: int = 10,
) -> tuple[float, list[ReliabilityBin]]:
    """Compute ECE and reliability bins by delegating to ``evolve_calibration.ece_10bin``."""
    probs, ys = _validate_prob_outcome_pair(predictions, outcomes)
    raw = ece_10bin(probs, ys, n_bins=n_bins)
    bins = [
        ReliabilityBin(
            bin_idx=int(b["bin_idx"]),
            bin_low=float(b["lower"]),
            bin_high=float(b["upper"]),
            count=int(b["count"]),
            mean_predicted=None if b["mean_pred"] is None else float(b["mean_pred"]),
            empirical_rate=None if b["empirical_rate"] is None else float(b["empirical_rate"]),
            gap=None if b["abs_gap"] is None else float(b["abs_gap"]),
        )
        for b in raw["bins"]
    ]
    return float(raw["ece"]), bins


def fit_platt_scaling(
    probs: Sequence[float],
    outcomes: Sequence[int | float],
    *,
    l2_reg: float = 1e-4,
    max_iter: int = 300,
    lr: float = 0.25,
) -> PlattCalibrator:
    """Fit 1D Platt scaling ``sigmoid(a * logit(p) + b)`` via damped Newton-Raphson."""
    ps, ys = _validate_prob_outcome_pair(probs, outcomes)
    n = len(ps)
    nll_before = compute_log_loss(ps, ys)
    brier_before = compute_brier_score(ps, ys)

    if n < 2 or len(set(ys)) < 2:
        return PlattCalibrator(
            a=1.0,
            b=0.0,
            fitted=False,
            sample_count=n,
            nll_before=nll_before,
            nll_after=nll_before,
            brier_before=brier_before,
            brier_after=brier_before,
        )

    zs = [_logit(p) for p in ps]
    reg = _validate_nonneg_finite(l2_reg, "l2_reg")
    lr_f = _validate_nonneg_finite(lr, "lr")
    if lr_f <= 0.0:
        raise ValueError(f"lr must be strictly positive, got {lr!r}.")

    def _obj(a: float, b: float) -> float:
        loss = 0.0
        for z, y in zip(zs, ys):
            s = a * z + b
            # Stable softplus: log(1 + exp(s)) - y * s
            if s >= 0.0:
                loss += s + math.log1p(math.exp(-min(s, 700.0))) - y * s
            else:
                loss += math.log1p(math.exp(max(s, -700.0))) - y * s
        return (loss / n) + 0.5 * reg * ((a - 1.0) ** 2 + b * b)

    a = 1.0
    b = 0.0
    cur_obj = _obj(a, b)

    for _ in range(max(1, int(max_iter))):
        ga = reg * (a - 1.0)
        gb = reg * b
        haa = reg
        hab = 0.0
        hbb = reg
        for z, y in zip(zs, ys):
            q = _sigmoid(a * z + b)
            err = q - y
            w = q * (1.0 - q)
            ga += (err * z) / n
            gb += err / n
            haa += (w * z * z) / n
            hab += (w * z) / n
            hbb += w / n

        if max(abs(ga), abs(gb)) < 1e-9:
            break

        det = haa * hbb - hab * hab
        if det > 1e-12:
            da = -(hbb * ga - hab * gb) / det
            db = -(-hab * ga + haa * gb) / det
        else:
            da = -lr * ga
            db = -lr * gb

        # Directional derivative check; fallback to gradient descent if non-descent.
        if da * ga + db * gb >= 0.0:
            da = -lr * ga
            db = -lr * gb

        step = 1.0
        accepted = False
        while step >= 1e-6:
            na = a + step * da
            nb = b + step * db
            new_obj = _obj(na, nb)
            if math.isfinite(new_obj) and new_obj < cur_obj:
                a, b, cur_obj = na, nb, new_obj
                accepted = True
                break
            step *= 0.5

        if not accepted:
            break

    candidate = PlattCalibrator(
        a=a,
        b=b,
        fitted=True,
        sample_count=n,
        nll_before=nll_before,
        nll_after=nll_before,
        brier_before=brier_before,
        brier_after=brier_before,
    )
    calibrated = candidate.calibrate(ps)
    nll_after = compute_log_loss(calibrated, ys)
    brier_after = compute_brier_score(calibrated, ys)
    if not (math.isfinite(nll_after) and nll_after <= nll_before + 1e-9):
        return PlattCalibrator(
            a=1.0,
            b=0.0,
            fitted=False,
            sample_count=n,
            nll_before=nll_before,
            nll_after=nll_before,
            brier_before=brier_before,
            brier_after=brier_before,
        )

    return PlattCalibrator(
        a=a,
        b=b,
        fitted=True,
        sample_count=n,
        nll_before=nll_before,
        nll_after=nll_after,
        brier_before=brier_before,
        brier_after=brier_after,
    )


def fit_isotonic_regression(
    probs: Sequence[float],
    outcomes: Sequence[int | float],
) -> IsotonicCalibrator:
    """Fit monotone non-decreasing isotonic regression via Pool Adjacent Violators (PAVA)."""
    ps, ys = _validate_prob_outcome_pair(probs, outcomes)
    n = len(ps)
    nll_before = compute_log_loss(ps, ys)
    brier_before = compute_brier_score(ps, ys)

    if n < 2:
        return IsotonicCalibrator(
            blocks=[],
            fitted=False,
            sample_count=n,
            nll_before=nll_before,
            nll_after=nll_before,
            brier_before=brier_before,
            brier_after=brier_before,
        )

    # Aggregate tied x values before PAVA so tied probabilities share a single block.
    grouped: dict[float, list[float]] = {}
    for p, y in zip(ps, ys):
        entry = grouped.get(p)
        if entry is None:
            grouped[p] = [1.0, float(y)]
        else:
            entry[0] += 1.0
            entry[1] += float(y)

    # Each block: [x_low, x_high, weight, y_sum]
    stack: list[list[float]] = []
    for x in sorted(grouped):
        w, y_sum = grouped[x]
        stack.append([x, x, w, y_sum])
        while len(stack) >= 2:
            prev_mean = stack[-2][3] / stack[-2][2]
            curr_mean = stack[-1][3] / stack[-1][2]
            if prev_mean > curr_mean:
                curr = stack.pop()
                stack[-1][1] = curr[1]
                stack[-1][2] += curr[2]
                stack[-1][3] += curr[3]
            else:
                break

    blocks: list[tuple[float, float, float]] = [
        (b[0], b[1], b[3] / b[2]) for b in stack
    ]
    cal = IsotonicCalibrator(
        blocks=blocks,
        fitted=True,
        sample_count=n,
        nll_before=nll_before,
        nll_after=nll_before,
        brier_before=brier_before,
        brier_after=brier_before,
    )
    calibrated = cal.calibrate(ps)
    nll_after = compute_log_loss(calibrated, ys)
    brier_after = compute_brier_score(calibrated, ys)

    return IsotonicCalibrator(
        blocks=blocks,
        fitted=True,
        sample_count=n,
        nll_before=nll_before,
        nll_after=nll_after,
        brier_before=brier_before,
        brier_after=brier_after,
    )


def fit_temperature_scaling(
    probs: Sequence[float],
    outcomes: Sequence[int | float],
    *,
    min_t: float = 0.05,
    max_t: float = 20.0,
) -> TemperatureCalibrator:
    """Fit scalar temperature T > 0 minimizing NLL of ``sigmoid(logit(p) / T)``."""
    if isinstance(min_t, bool) or isinstance(max_t, bool):
        raise ValueError(f"Invalid temperature bounds: min_t={min_t!r}, max_t={max_t!r}.")
    min_tf = _validate_nonneg_finite(min_t, "min_t")
    max_tf = _validate_nonneg_finite(max_t, "max_t")
    if min_tf <= 0.0 or max_tf < min_tf:
        raise ValueError(f"Invalid temperature bounds: min_t={min_t!r}, max_t={max_t!r}.")
    ps, ys = _validate_prob_outcome_pair(probs, outcomes)
    n = len(ps)
    nll_before = compute_log_loss(ps, ys)
    brier_before = compute_brier_score(ps, ys)

    if n < 2 or len(set(ys)) < 2 or all(abs(_logit(p)) < 1e-12 for p in ps):
        return TemperatureCalibrator(
            temperature=1.0,
            fitted=False,
            sample_count=n,
            nll_before=nll_before,
            nll_after=nll_before,
            brier_before=brier_before,
            brier_after=brier_before,
        )

    zs = [_logit(p) for p in ps]

    def _nll_for_log_t(log_t: float) -> float:
        t = math.exp(log_t)
        inv_t = 1.0 / t
        loss = 0.0
        for z, y in zip(zs, ys):
            s = z * inv_t
            if s >= 0.0:
                loss += s + math.log1p(math.exp(-min(s, 700.0))) - y * s
            else:
                loss += math.log1p(math.exp(max(s, -700.0))) - y * s
        return loss / n

    lo_log = math.log(min_tf)
    hi_log = math.log(max_tf)
    grid_n = 60
    grid_points = [
        lo_log + (hi_log - lo_log) * i / max(1, grid_n - 1)
        for i in range(grid_n)
    ]
    if lo_log <= 0.0 <= hi_log:
        grid_points.append(0.0)
        grid_points.sort()

    best_idx = min(range(len(grid_points)), key=lambda i: _nll_for_log_t(grid_points[i]))
    left = grid_points[max(0, best_idx - 1)]
    right = grid_points[min(len(grid_points) - 1, best_idx + 1)]

    phi = (math.sqrt(5.0) - 1.0) / 2.0
    for _ in range(40):
        c = right - phi * (right - left)
        d = left + phi * (right - left)
        if _nll_for_log_t(c) < _nll_for_log_t(d):
            right = d
        else:
            left = c

    best_t = math.exp(0.5 * (left + right))
    candidate = TemperatureCalibrator(
        temperature=best_t,
        fitted=True,
        sample_count=n,
        nll_before=nll_before,
        nll_after=nll_before,
        brier_before=brier_before,
        brier_after=brier_before,
    )
    calibrated = candidate.calibrate(ps)
    nll_after = compute_log_loss(calibrated, ys)
    brier_after = compute_brier_score(calibrated, ys)

    if not math.isfinite(nll_after) or (nll_before - nll_after) < 1e-9:
        return TemperatureCalibrator(
            temperature=1.0,
            fitted=False,
            sample_count=n,
            nll_before=nll_before,
            nll_after=nll_before,
            brier_before=brier_before,
            brier_after=brier_before,
        )

    return TemperatureCalibrator(
        temperature=best_t,
        fitted=True,
        sample_count=n,
        nll_before=nll_before,
        nll_after=nll_after,
        brier_before=brier_before,
        brier_after=brier_after,
    )


def append_prediction(
    record: VerifierPrediction | Mapping[str, Any],
    path: Path | str = DEFAULT_PREDICTIONS_PATH,
) -> Path:
    """Append a validated verifier prediction record to JSONL via ``locked_append_jsonl``."""
    target = Path(path)
    pred = record if isinstance(record, VerifierPrediction) else VerifierPrediction.from_mapping(record)
    locked_append_jsonl(target, pred.to_dict())
    return target


def load_predictions(
    path: Path | str = DEFAULT_PREDICTIONS_PATH,
) -> tuple[list[VerifierPrediction], list[dict[str, Any]]]:
    """Load predictions from JSONL or a JSON array, quarantining malformed entries."""
    target = Path(path)
    if not target.exists():
        return [], []

    raw_text = target.read_text(encoding="utf-8")
    stripped = raw_text.strip()
    if not stripped:
        return [], []

    valid: list[VerifierPrediction] = []
    quarantined: list[dict[str, Any]] = []

    if stripped.startswith("["):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return [], [{"index": 0, "error": str(exc), "raw": stripped[:500]}]
        if not isinstance(payload, list):
            return [], [{"index": 0, "error": "Expected JSON array.", "raw": stripped[:500]}]
        for idx, item in enumerate(payload):
            try:
                valid.append(VerifierPrediction.from_mapping(item))
            except (ValueError, TypeError) as exc:
                quarantined.append({"index": idx, "error": str(exc), "raw": item})
        return valid, quarantined

    for lineno, line in enumerate(raw_text.splitlines(), start=1):
        entry = line.strip()
        if not entry:
            continue
        try:
            parsed = json.loads(entry)
            valid.append(VerifierPrediction.from_mapping(parsed))
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            quarantined.append({"line": lineno, "error": str(exc), "raw": entry[:500]})
    return valid, quarantined


def _coerce_records(
    records: Sequence[VerifierPrediction | Mapping[str, Any]],
) -> list[VerifierPrediction]:
    coerced: list[VerifierPrediction] = []
    for rec in records:
        if isinstance(rec, VerifierPrediction):
            coerced.append(rec)
        else:
            coerced.append(VerifierPrediction.from_mapping(rec))
    return coerced


def _rubber_stamp_penalty(rubber_stamp_count: int, rubber_stamp_misses: int) -> float:
    if rubber_stamp_misses <= 0 or rubber_stamp_count <= 0:
        return 1.0
    miss_rate = rubber_stamp_misses / rubber_stamp_count
    scale = min(1.5, rubber_stamp_misses / 1.5)
    return max(_MIN_RUBBER_STAMP_PENALTY, math.exp(-3.0 * miss_rate * scale))


def evaluate_verifier(
    verifier_id: str,
    records: Sequence[VerifierPrediction | Mapping[str, Any]],
    *,
    n_bins: int = 10,
    threshold: float = 0.5,
    prior_strength: float = DEFAULT_PRIOR_STRENGTH,
    prior_weight: float = DEFAULT_PRIOR_WEIGHT,
    rubber_stamp_conf: float = DEFAULT_RUBBER_STAMP_CONF,
) -> VerifierCalibrationReport:
    """Evaluate calibration metrics, rubber-stamping penalty, and quorum weight."""
    if not isinstance(verifier_id, str) or not verifier_id.strip():
        raise ValueError("verifier_id must be a non-empty string.")
    vid = verifier_id.strip()
    thresh = _validate_probability(threshold, "threshold")
    rs_conf = _validate_probability(rubber_stamp_conf, "rubber_stamp_conf")
    p_strength = _validate_nonneg_finite(prior_strength, "prior_strength")
    p_weight = min(1.0, max(_MIN_QUORUM_WEIGHT, _validate_probability(prior_weight, "prior_weight")))

    labeled = [
        r
        for r in _coerce_records(records)
        if r.verifier_id == vid and r.outcome in (0, 1)
    ]
    n = len(labeled)
    if n == 0:
        return VerifierCalibrationReport(
            verifier_id=vid,
            sample_count=0,
            tp=0,
            fp=0,
            tn=0,
            fn=0,
            brier_score=_BASELINE_BRIER,
            log_loss=_BASELINE_LOG_LOSS,
            ece=0.0,
            n_bins=n_bins,
            reliability_bins=[],
            precision=0.0,
            recall=0.0,
            false_alarm_rate=0.0,
            overconfidence_index=0.0,
            rubber_stamp_count=0,
            rubber_stamp_misses=0,
            rubber_stamp_penalty=1.0,
            quorum_weight=p_weight,
        )

    probs = [r.p_bug for r in labeled]
    outcomes = [int(r.outcome) for r in labeled if r.outcome is not None]

    tp = fp = tn = fn = 0
    for p, y in zip(probs, outcomes):
        pred_pos = p >= thresh
        if pred_pos and y == 1:
            tp += 1
        elif pred_pos and y == 0:
            fp += 1
        elif not pred_pos and y == 1:
            fn += 1
        else:
            tn += 1

    brier = compute_brier_score(probs, outcomes)
    ll = compute_log_loss(probs, outcomes)
    ece, bins = compute_reliability_bins(probs, outcomes, n_bins=n_bins)

    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    false_alarm_rate = fp / (fp + tn) if (fp + tn) > 0 else 0.0

    rs_records = [r for r in labeled if r.p_pass >= rs_conf]
    rs_count = len(rs_records)
    rs_misses = sum(1 for r in rs_records if r.outcome == 1)
    if rs_count > 0:
        mean_pass_conf = sum(r.p_pass for r in rs_records) / rs_count
        empirical_clean = sum(1 for r in rs_records if r.outcome == 0) / rs_count
        overconfidence_index = mean_pass_conf - empirical_clean
    else:
        hb_records = [r for r in labeled if r.p_bug >= rs_conf]
        if hb_records:
            mean_bug_conf = sum(r.p_bug for r in hb_records) / len(hb_records)
            empirical_bug = sum(1 for r in hb_records if r.outcome == 1) / len(hb_records)
            overconfidence_index = mean_bug_conf - empirical_bug
        else:
            overconfidence_index = 0.0

    penalty = _rubber_stamp_penalty(rs_count, rs_misses)

    brier_skill = max(0.0, 1.0 - (brier / _BASELINE_BRIER))
    ll_skill = max(0.0, 1.0 - (ll / _BASELINE_LOG_LOSS))
    cal_skill = max(0.0, 1.0 - ece)
    raw_skill = 0.5 * brier_skill + 0.25 * ll_skill + 0.25 * cal_skill

    denom = n + p_strength
    shrunk_weight = (
        (n * raw_skill + p_strength * p_weight) / denom if denom > 0.0 else p_weight
    )
    quorum_weight = min(1.0, max(_MIN_QUORUM_WEIGHT, shrunk_weight * penalty))

    return VerifierCalibrationReport(
        verifier_id=vid,
        sample_count=n,
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        brier_score=brier,
        log_loss=ll,
        ece=ece,
        n_bins=n_bins,
        reliability_bins=bins,
        precision=precision,
        recall=recall,
        false_alarm_rate=false_alarm_rate,
        overconfidence_index=overconfidence_index,
        rubber_stamp_count=rs_count,
        rubber_stamp_misses=rs_misses,
        rubber_stamp_penalty=penalty,
        quorum_weight=quorum_weight,
    )


def build_decision_envelope(
    producer_id: str,
    consumer_id: str,
    activation_mechanism: str,
    *,
    before: Any,
    after: Any,
    receipt_id: str,
    provenance: str = "live_execution",
    effective: bool = True,
    conformal_decision: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build a 4-gate DecisionContractV1 and DecisionEffectV1 pair."""
    changed = bool(effective)
    decision_contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": producer_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": producer_id,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": changed,
            "before": before,
            "after": after,
            "receipt_id": str(receipt_id),
        },
    }
    if conformal_decision is not None:
        decision_effect["conformal_decision"] = dict(conformal_decision)
    return decision_contract, decision_effect


def _normalize_weights(weights: Mapping[str, float]) -> dict[str, float]:
    validated = {k: _validate_nonneg_finite(v, f"weights[{k!r}]") for k, v in weights.items()}
    total = sum(validated.values())
    if total <= 0.0:
        if not validated:
            return {}
        uniform = 1.0 / len(validated)
        return {k: uniform for k in validated}
    return {k: v / total for k, v in validated.items()}


def _emit_ledger_fail_open(
    *,
    ops_dir: Path | str | None,
    phase: str,
    provenance: str,
    decision_contract: dict[str, Any],
    decision_effect: dict[str, Any],
    detail: dict[str, Any],
    effective: bool = False,
) -> None:
    if ops_dir is None:
        return
    try:
        record_organ_activation(
            _ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=effective,
            ops_dir=ops_dir,
            provenance=provenance,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        return


def _compute_quorum_weight(
    *,
    n: int,
    brier: float,
    log_loss: float,
    ece: float,
    prior_strength: float,
    prior_weight: float,
    penalty: float,
) -> float:
    brier_skill = max(0.0, 1.0 - (brier / _BASELINE_BRIER))
    ll_skill = max(0.0, 1.0 - (log_loss / _BASELINE_LOG_LOSS))
    cal_skill = max(0.0, 1.0 - ece)
    raw_skill = 0.5 * brier_skill + 0.25 * ll_skill + 0.25 * cal_skill
    denom = n + prior_strength
    shrunk_weight = (
        (n * raw_skill + prior_strength * prior_weight) / denom if denom > 0.0 else prior_weight
    )
    return min(1.0, max(_MIN_QUORUM_WEIGHT, shrunk_weight * penalty))


def _fit_single_method(
    method_name: str,
    probs: Sequence[float],
    outcomes: Sequence[int],
) -> PlattCalibrator | IsotonicCalibrator | TemperatureCalibrator:
    if method_name == "platt":
        return fit_platt_scaling(probs, outcomes)
    if method_name == "isotonic":
        return fit_isotonic_regression(probs, outcomes)
    return fit_temperature_scaling(probs, outcomes)


def _loo_predictions(
    method_name: str,
    probs: Sequence[float],
    outcomes: Sequence[int],
) -> list[float]:
    n = len(probs)
    oof: list[float] = []
    for i in range(n):
        tr_p = list(probs[:i]) + list(probs[i + 1 :])
        tr_y = list(outcomes[:i]) + list(outcomes[i + 1 :])
        if len(set(tr_y)) < 2:
            oof.append(probs[i])
            continue
        cal = _fit_single_method(method_name, tr_p, tr_y)
        oof.append(cal.calibrate_one(probs[i]) if cal.fitted else probs[i])
    return oof


def score_all_verifiers(
    records: Sequence[VerifierPrediction | Mapping[str, Any]],
    *,
    n_bins: int = 10,
    threshold: float = 0.5,
    prior_strength: float = DEFAULT_PRIOR_STRENGTH,
    prior_weight: float = DEFAULT_PRIOR_WEIGHT,
    rubber_stamp_conf: float = DEFAULT_RUBBER_STAMP_CONF,
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Score every dynamically observed verifier in ``records``."""
    _validate_nonneg_finite(prior_strength, "prior_strength")
    _validate_probability(prior_weight, "prior_weight")
    coerced = _coerce_records(records)
    grouped: dict[str, list[VerifierPrediction]] = defaultdict(list)
    for rec in coerced:
        grouped[rec.verifier_id].append(rec)

    reports: dict[str, dict[str, Any]] = {}
    quorum_weights: dict[str, float] = {}
    scored_records = 0

    for vid in sorted(grouped):
        report = evaluate_verifier(
            vid,
            grouped[vid],
            n_bins=n_bins,
            threshold=threshold,
            prior_strength=prior_strength,
            prior_weight=prior_weight,
            rubber_stamp_conf=rubber_stamp_conf,
        )
        reports[vid] = report.to_dict()
        quorum_weights[vid] = report.quorum_weight
        scored_records += report.sample_count

    normalized_weights = _normalize_weights(quorum_weights)
    is_effective = bool(scored_records > 0)
    decision_contract, decision_effect = build_decision_envelope(
        _ORGAN_ID,
        "merge_quorum_gate",
        "epistemic_verifier_calibration_scoring",
        before={"verifiers": sorted(grouped), "weighting": "uniform"},
        after={"quorum_weights": quorum_weights, "normalized_weights": normalized_weights},
        receipt_id=f"brier-score-{uuid.uuid4().hex[:12]}",
        provenance=provenance,
        effective=is_effective,
    )
    _emit_ledger_fail_open(
        ops_dir=ops_dir,
        phase="calibration_score",
        provenance=provenance,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        effective=is_effective,
        detail={
            "total_records": len(coerced),
            "scored_records": scored_records,
            "verifier_count": len(reports),
        },
    )

    return {
        "reports": reports,
        "quorum_weights": quorum_weights,
        "normalized_weights": normalized_weights,
        "total_records": len(coerced),
        "scored_records": scored_records,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def recalibrate_verifiers(
    records: Sequence[VerifierPrediction | Mapping[str, Any]],
    *,
    method: str = "all",
    n_bins: int = 10,
    threshold: float = 0.5,
    prior_strength: float = DEFAULT_PRIOR_STRENGTH,
    prior_weight: float = DEFAULT_PRIOR_WEIGHT,
    rubber_stamp_conf: float = DEFAULT_RUBBER_STAMP_CONF,
    ops_dir: Path | str | None = None,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Fit post-hoc calibrators per verifier and return updated reports & weights."""
    if not isinstance(method, str) or method.strip().lower() not in _VALID_RECAL_METHODS:
        raise ValueError(
            f"Invalid method {method!r}; expected one of {sorted(_VALID_RECAL_METHODS)}."
        )
    p_strength = _validate_nonneg_finite(prior_strength, "prior_strength")
    p_weight = min(1.0, max(_MIN_QUORUM_WEIGHT, _validate_probability(prior_weight, "prior_weight")))
    norm_method = method.strip().lower()
    coerced = _coerce_records(records)
    grouped: dict[str, list[VerifierPrediction]] = defaultdict(list)
    for rec in coerced:
        grouped[rec.verifier_id].append(rec)

    baseline_weights: dict[str, float] = {}
    quorum_weights: dict[str, float] = {}
    verifiers_out: dict[str, Any] = {}
    total_scored = 0

    for vid in sorted(grouped):
        v_recs = grouped[vid]
        labeled = [r for r in v_recs if r.outcome in (0, 1)]
        base_report = evaluate_verifier(
            vid,
            v_recs,
            n_bins=n_bins,
            threshold=threshold,
            prior_strength=p_strength,
            prior_weight=p_weight,
            rubber_stamp_conf=rubber_stamp_conf,
        )
        baseline_weights[vid] = base_report.quorum_weight
        total_scored += base_report.sample_count

        if len(labeled) < 2:
            quorum_weights[vid] = base_report.quorum_weight
            verifiers_out[vid] = {
                "status": "insufficient_samples",
                "sample_count": len(labeled),
                "baseline_report": base_report.to_dict(),
                "calibrators": {},
                "selected_method": None,
                "recalibrated_report": base_report.to_dict(),
            }
            continue

        probs = [r.p_bug for r in labeled]
        outcomes = [int(r.outcome) for r in labeled if r.outcome is not None]

        calibrators: dict[str, PlattCalibrator | IsotonicCalibrator | TemperatureCalibrator] = {}
        if norm_method in ("platt", "all"):
            calibrators["platt"] = fit_platt_scaling(probs, outcomes)
        if norm_method in ("isotonic", "all"):
            calibrators["isotonic"] = fit_isotonic_regression(probs, outcomes)
        if norm_method in ("temperature", "all"):
            calibrators["temperature"] = fit_temperature_scaling(probs, outcomes)

        fitted_names = [name for name, cal in calibrators.items() if cal.fitted]
        if not fitted_names:
            quorum_weights[vid] = base_report.quorum_weight
            verifiers_out[vid] = {
                "status": "unfitted",
                "sample_count": len(labeled),
                "baseline_report": base_report.to_dict(),
                "calibrators": {k: v.to_dict() for k, v in calibrators.items()},
                "selected_method": None,
                "recalibrated_report": base_report.to_dict(),
            }
            continue

        use_oof = len(labeled) >= 4 and len(set(outcomes)) >= 2
        if use_oof:
            oof_by_method: dict[str, list[float]] = {
                name: _loo_predictions(name, probs, outcomes) for name in fitted_names
            }
            selected_name = min(
                fitted_names,
                key=lambda name: (
                    compute_log_loss(oof_by_method[name], outcomes),
                    compute_brier_score(oof_by_method[name], outcomes),
                ),
            )
            eval_probs = oof_by_method[selected_name]
        else:
            selected_name = min(
                fitted_names,
                key=lambda name: (calibrators[name].nll_after, calibrators[name].brier_after),
            )
            selected_cal = calibrators[selected_name]
            eval_probs = [selected_cal.calibrate_one(r.p_bug) for r in labeled]

        recal_records = [
            make_prediction(
                r.verifier_id,
                p_bug=p_hat,
                verdict=r.verdict,
                timestamp_utc=r.timestamp_utc,
                pr_ref=r.pr_ref,
                commit_sha=r.commit_sha,
                outcome=r.outcome,
                outcome_type=r.outcome_type,
                metadata=r.metadata,
            )
            for r, p_hat in zip(labeled, eval_probs)
        ]
        raw_recal_report = evaluate_verifier(
            vid,
            recal_records,
            n_bins=n_bins,
            threshold=threshold,
            prior_strength=p_strength,
            prior_weight=p_weight,
            rubber_stamp_conf=rubber_stamp_conf,
        )

        # Preserve historical rubber-stamp counts/misses/penalties from raw records.
        preserved_rs_count = base_report.rubber_stamp_count
        preserved_rs_misses = base_report.rubber_stamp_misses
        preserved_penalty = min(
            base_report.rubber_stamp_penalty, raw_recal_report.rubber_stamp_penalty
        )
        adjusted_weight = _compute_quorum_weight(
            n=raw_recal_report.sample_count,
            brier=raw_recal_report.brier_score,
            log_loss=raw_recal_report.log_loss,
            ece=raw_recal_report.ece,
            prior_strength=p_strength,
            prior_weight=p_weight,
            penalty=preserved_penalty,
        )
        if preserved_rs_misses > 0:
            adjusted_weight = min(base_report.quorum_weight, adjusted_weight)

        recal_report = VerifierCalibrationReport(
            verifier_id=raw_recal_report.verifier_id,
            sample_count=raw_recal_report.sample_count,
            tp=raw_recal_report.tp,
            fp=raw_recal_report.fp,
            tn=raw_recal_report.tn,
            fn=raw_recal_report.fn,
            brier_score=raw_recal_report.brier_score,
            log_loss=raw_recal_report.log_loss,
            ece=raw_recal_report.ece,
            n_bins=raw_recal_report.n_bins,
            reliability_bins=raw_recal_report.reliability_bins,
            precision=raw_recal_report.precision,
            recall=raw_recal_report.recall,
            false_alarm_rate=raw_recal_report.false_alarm_rate,
            overconfidence_index=raw_recal_report.overconfidence_index,
            rubber_stamp_count=preserved_rs_count,
            rubber_stamp_misses=preserved_rs_misses,
            rubber_stamp_penalty=preserved_penalty,
            quorum_weight=adjusted_weight,
        )
        quorum_weights[vid] = recal_report.quorum_weight
        verifiers_out[vid] = {
            "status": "calibrated",
            "sample_count": len(labeled),
            "baseline_report": base_report.to_dict(),
            "calibrators": {k: v.to_dict() for k, v in calibrators.items()},
            "selected_method": selected_name,
            "recalibrated_report": recal_report.to_dict(),
        }

    normalized_weights = _normalize_weights(quorum_weights)
    is_effective = any(v["status"] == "calibrated" for v in verifiers_out.values())
    decision_contract, decision_effect = build_decision_envelope(
        _ORGAN_ID,
        "merge_quorum_gate",
        "epistemic_verifier_recalibration",
        before={"method": norm_method, "quorum_weights": baseline_weights},
        after={"method": norm_method, "quorum_weights": quorum_weights, "normalized_weights": normalized_weights},
        receipt_id=f"brier-recal-{uuid.uuid4().hex[:12]}",
        provenance=provenance,
        effective=is_effective,
    )
    _emit_ledger_fail_open(
        ops_dir=ops_dir,
        phase="calibration_recalibrate",
        provenance=provenance,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        effective=is_effective,
        detail={
            "method": norm_method,
            "total_records": len(coerced),
            "scored_records": total_scored,
            "verifier_count": len(verifiers_out),
        },
    )

    return {
        "method": norm_method,
        "verifiers": verifiers_out,
        "quorum_weights": quorum_weights,
        "normalized_weights": normalized_weights,
        "total_records": len(coerced),
        "scored_records": total_scored,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


@dataclass(frozen=True)
class VerifierBrierDriftSnapshot:
    """Online rolling Brier-score and drift down-weighting snapshot for one verifier."""

    verifier_id: str
    observation_count: int
    rolling_brier: float
    baseline_brier: float
    peer_median_brier: float
    brier_drift: float
    drift_detected: bool
    drift_multiplier: float
    quorum_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "verifier_id": self.verifier_id,
            "observation_count": self.observation_count,
            "rolling_brier": self.rolling_brier,
            "baseline_brier": self.baseline_brier,
            "peer_median_brier": self.peer_median_brier,
            "brier_drift": self.brier_drift,
            "drift_detected": self.drift_detected,
            "drift_multiplier": self.drift_multiplier,
            "quorum_weight": self.quorum_weight,
        }


@dataclass
class _OnlineVerifierState:
    observation_count: int = 0
    ewma_brier: float = _BASELINE_BRIER
    window: deque[float] | None = None
    initial_sq_errs: list[float] = field(default_factory=list)

    @property
    def rolling_brier(self) -> float:
        if self.window is not None and self.window:
            return sum(self.window) / len(self.window)
        return self.ewma_brier

    @property
    def initial_baseline(self) -> float:
        if not self.initial_sq_errs:
            return _BASELINE_BRIER
        return sum(self.initial_sq_errs) / len(self.initial_sq_errs)


class OnlineVerifierBrierTracker:
    """Online rolling Brier-score tracker with smooth drift down-weighting.

    Tracks arbitrary dynamically observed ``verifier_id``s with no hard cap on
    verifier count. Computes EWMA or fixed-window rolling Brier scores, detects
    degradation relative to the baseline/peer median, and smoothly decays quorum
    weights via ``exp(-drift_sensitivity * brier_drift)``.
    """

    def __init__(
        self,
        *,
        ewma_decay: float = 0.9,
        window_size: int | None = None,
        baseline_brier: float = _BASELINE_BRIER,
        drift_threshold: float = 0.05,
        drift_sensitivity: float = 6.0,
        min_weight: float = _MIN_QUORUM_WEIGHT,
        prior_strength: float = DEFAULT_PRIOR_STRENGTH,
        prior_weight: float = DEFAULT_PRIOR_WEIGHT,
    ) -> None:
        ewma_decay_f = _validate_probability(ewma_decay, "ewma_decay")
        if not (0.0 < ewma_decay_f < 1.0):
            raise ValueError(
                f"ewma_decay must be a finite number in (0.0, 1.0), got {ewma_decay!r}."
            )
        if window_size is not None and (
            isinstance(window_size, bool) or not isinstance(window_size, int) or window_size < 1
        ):
            raise ValueError(
                f"window_size must be a positive integer or None, got {window_size!r}."
            )
        baseline_brier_f = _validate_probability(baseline_brier, "baseline_brier")
        if baseline_brier_f <= 0.0:
            raise ValueError(
                f"baseline_brier must be a finite number in (0.0, 1.0], got {baseline_brier!r}."
            )
        min_weight_f = _validate_probability(min_weight, "min_weight")
        if min_weight_f <= 0.0:
            raise ValueError(
                f"min_weight must be a finite number in (0.0, 1.0], got {min_weight!r}."
            )

        self.ewma_decay: float = ewma_decay_f
        self.window_size: int | None = window_size
        self.baseline_brier: float = baseline_brier_f
        self.drift_threshold: float = _validate_nonneg_finite(drift_threshold, "drift_threshold")
        self.drift_sensitivity: float = _validate_nonneg_finite(
            drift_sensitivity, "drift_sensitivity"
        )
        self.min_weight: float = min_weight_f
        self.prior_strength: float = _validate_nonneg_finite(prior_strength, "prior_strength")
        self.prior_weight: float = min(
            1.0,
            max(self.min_weight, _validate_probability(prior_weight, "prior_weight")),
        )
        self._states: dict[str, _OnlineVerifierState] = {}

    def _peer_median_brier(self) -> float:
        active = [
            st.rolling_brier for st in self._states.values() if st.observation_count >= 1
        ]
        if not active:
            return self.baseline_brier
        return float(statistics.median(active))

    def _record_observation(
        self, verifier_id: str, predicted_prob: float, outcome: float
    ) -> str:
        if not isinstance(verifier_id, str) or not verifier_id.strip():
            raise ValueError("verifier_id must be a non-empty string.")
        vid = verifier_id.strip()
        p = _validate_probability(predicted_prob, "predicted_prob")
        y = _validate_outcome_int(outcome, "outcome")
        sq_err = (p - y) ** 2

        state = self._states.get(vid)
        if state is None:
            state = _OnlineVerifierState(
                observation_count=0,
                ewma_brier=sq_err,
                window=deque(maxlen=self.window_size) if self.window_size is not None else None,
            )
            self._states[vid] = state

        if state.observation_count == 0:
            state.ewma_brier = sq_err
        else:
            state.ewma_brier = (
                self.ewma_decay * state.ewma_brier + (1.0 - self.ewma_decay) * sq_err
            )
        state.observation_count += 1
        if state.window is not None:
            state.window.append(sq_err)
        if len(state.initial_sq_errs) < 5:
            state.initial_sq_errs.append(sq_err)
        return vid

    def _build_snapshot(self, vid: str) -> VerifierBrierDriftSnapshot:
        state = self._states.get(vid)
        peer_median = self._peer_median_brier()
        if state is None or state.observation_count == 0:
            return VerifierBrierDriftSnapshot(
                verifier_id=vid,
                observation_count=0,
                rolling_brier=self.baseline_brier,
                baseline_brier=self.baseline_brier,
                peer_median_brier=peer_median,
                brier_drift=0.0,
                drift_detected=False,
                drift_multiplier=1.0,
                quorum_weight=self.prior_weight,
            )

        rolling = state.rolling_brier
        active_count = sum(1 for st in self._states.values() if st.observation_count >= 1)
        if active_count > 1:
            reference_brier = min(self.baseline_brier, peer_median)
        else:
            reference_brier = min(self.baseline_brier, state.initial_baseline)

        brier_drift = max(0.0, rolling - reference_brier)
        drift_detected = brier_drift > self.drift_threshold
        drift_multiplier = math.exp(-self.drift_sensitivity * brier_drift)

        brier_skill = max(0.0, 1.0 - (rolling / _BASELINE_BRIER))
        n = state.observation_count
        denom = n + self.prior_strength
        shrunk = (
            (n * brier_skill + self.prior_strength * self.prior_weight) / denom
            if denom > 0.0
            else self.prior_weight
        )
        quorum_weight = min(1.0, max(self.min_weight, shrunk * drift_multiplier))

        return VerifierBrierDriftSnapshot(
            verifier_id=vid,
            observation_count=n,
            rolling_brier=rolling,
            baseline_brier=self.baseline_brier,
            peer_median_brier=peer_median,
            brier_drift=brier_drift,
            drift_detected=drift_detected,
            drift_multiplier=drift_multiplier,
            quorum_weight=quorum_weight,
        )

    def update(
        self,
        verifier_id: str,
        predicted_prob: float,
        outcome: float,
    ) -> VerifierBrierDriftSnapshot:
        """Record a single (predicted_prob, outcome) observation and return updated snapshot."""
        vid = self._record_observation(verifier_id, predicted_prob, outcome)
        return self._build_snapshot(vid)

    def update_batch(
        self,
        verifier_probs: Mapping[str, float],
        outcome: float,
    ) -> dict[str, VerifierBrierDriftSnapshot]:
        """Record observations for multiple verifiers against a shared ground-truth outcome."""
        if not isinstance(verifier_probs, Mapping):
            raise TypeError("verifier_probs must be a mapping of verifier_id -> predicted_prob.")
        y = _validate_outcome_int(outcome, "outcome")
        updated_vids: list[str] = []
        for vid, prob in verifier_probs.items():
            updated_vids.append(self._record_observation(vid, prob, y))
        return {vid: self._build_snapshot(vid) for vid in updated_vids}

    def get_snapshot(self, verifier_id: str) -> VerifierBrierDriftSnapshot:
        """Return the current drift snapshot for ``verifier_id`` (or prior snapshot if unseen)."""
        if not isinstance(verifier_id, str) or not verifier_id.strip():
            raise ValueError("verifier_id must be a non-empty string.")
        return self._build_snapshot(verifier_id.strip())

    def get_weights(
        self,
        verifier_ids: Sequence[str] | None = None,
        *,
        normalize: bool = False,
    ) -> dict[str, float]:
        """Return quorum weights for tracked or specified verifiers."""
        ids = sorted(self._states) if verifier_ids is None else list(verifier_ids)
        raw = {self.get_snapshot(vid).verifier_id: self.get_snapshot(vid).quorum_weight for vid in ids}
        if normalize:
            return _normalize_weights(raw)
        return raw

    def summary(self) -> dict[str, Any]:
        """Return a serializable summary of all tracked verifiers and drift status."""
        snapshots = {vid: self._build_snapshot(vid) for vid in sorted(self._states)}
        weights = {vid: snap.quorum_weight for vid, snap in snapshots.items()}
        drifting = [vid for vid, snap in snapshots.items() if snap.drift_detected]
        total_obs = sum(snap.observation_count for snap in snapshots.values())
        return {
            "verifier_count": len(snapshots),
            "total_observations": total_obs,
            "peer_median_brier": self._peer_median_brier(),
            "drifting_verifiers": drifting,
            "weights": weights,
            "normalized_weights": _normalize_weights(weights),
            "snapshots": {vid: snap.to_dict() for vid, snap in snapshots.items()},
            "config": {
                "ewma_decay": self.ewma_decay,
                "window_size": self.window_size,
                "baseline_brier": self.baseline_brier,
                "drift_threshold": self.drift_threshold,
                "drift_sensitivity": self.drift_sensitivity,
                "min_weight": self.min_weight,
                "prior_strength": self.prior_strength,
                "prior_weight": self.prior_weight,
            },
        }


def weighted_verifier_vote(
    votes: Mapping[str, float] | Sequence[VerifierPrediction | Mapping[str, Any]],
    weights: Mapping[str, float],
    *,
    block_threshold: float = 0.5,
    conformal_crc: Any | None = None,
    brier_tracker: OnlineVerifierBrierTracker | None = None,
    drift_monitor: CalibrationDriftMonitor | None = None,
    domain: str = "verifier_vote",
    record_activation: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compute a quorum-weighted vote across any set of dynamically observed verifiers."""
    if not isinstance(weights, Mapping):
        raise ValueError("weights must be a mapping of verifier_id -> weight.")
    thresh = _validate_probability(block_threshold, "block_threshold")
    vote_probs: dict[str, float] = {}

    if isinstance(votes, Mapping):
        for vid, p in votes.items():
            if not isinstance(vid, str) or not vid.strip():
                raise ValueError("verifier_id keys in votes must be non-empty strings.")
            norm_vid = vid.strip()
            if norm_vid in vote_probs:
                raise ValueError(f"Duplicate verifier_id after stripping whitespace: {norm_vid!r}.")
            vote_probs[norm_vid] = _validate_probability(p, f"votes[{vid!r}]")
    else:
        for item in votes:
            if isinstance(item, VerifierPrediction):
                vote_probs[item.verifier_id] = item.p_bug
            elif isinstance(item, Mapping):
                pred = VerifierPrediction.from_mapping(item)
                vote_probs[pred.verifier_id] = pred.p_bug
            else:
                raise ValueError(f"Unsupported vote entry type: {type(item).__name__}.")

    if not vote_probs:
        raise ValueError("votes must be non-empty.")

    tracker_weights: dict[str, float] | None = (
        brier_tracker.get_weights(list(vote_probs)) if brier_tracker is not None else None
    )

    contributions: dict[str, dict[str, float]] = {}
    total_weight = 0.0
    weighted_sum = 0.0
    for vid, p_bug in vote_probs.items():
        if tracker_weights is not None:
            tw = tracker_weights[vid]
            if vid in weights:
                w = _validate_nonneg_finite(weights[vid], f"weights[{vid!r}]") * tw
            else:
                w = tw
        else:
            raw_w = weights.get(vid, DEFAULT_PRIOR_WEIGHT)
            w = _validate_nonneg_finite(raw_w, f"weights[{vid!r}]")
        total_weight += w
        contrib = w * p_bug
        weighted_sum += contrib
        contributions[vid] = {
            "p_bug": p_bug,
            "weight": w,
            "weighted_p_bug": contrib,
        }

    if total_weight <= 0.0:
        weighted_p_bug = min(1.0, max(0.0, sum(vote_probs.values()) / len(vote_probs)))
    else:
        weighted_p_bug = min(1.0, max(0.0, weighted_sum / total_weight))

    weighted_p_pass = 1.0 - weighted_p_bug
    verdict = "block" if weighted_p_bug >= thresh else "pass"
    result: dict[str, Any] = {
        "weighted_p_bug": weighted_p_bug,
        "weighted_p_pass": weighted_p_pass,
        "verdict": verdict,
        "block_threshold": thresh,
        "total_weight": total_weight,
        "voters": sorted(vote_probs),
        "contributions": contributions,
    }
    if brier_tracker is not None:
        result["brier_drift_snapshots"] = {
            vid: brier_tracker.get_snapshot(vid).to_dict() for vid in sorted(vote_probs)
        }
    if drift_monitor is not None:
        active_monitor = (
            drift_monitor
            if isinstance(drift_monitor, CalibrationDriftMonitor)
            else CalibrationDriftMonitor()
        )
        result["calibration_drift_receipts"] = {
            vid: active_monitor.evaluate(vid).to_dict() for vid in sorted(vote_probs)
        }
    if conformal_crc is not None:
        decision = conformal_crc.calibrate_jev_outcome(
            weighted_p_pass,
            domain=domain,
            execution_kind="verifier_quorum_vote",
            consumer_id="verifier_brier_engine.weighted_verifier_vote",
            record_activation=record_activation,
            ops_dir=ops_dir,
        )
        result["conformal_decision"] = decision.to_dict()
        result["conformal_tau"] = decision.tau
        result["grapa_log_wealth"] = decision.log_wealth
        result["grapa_alarm"] = decision.alarm_triggered
    return result
