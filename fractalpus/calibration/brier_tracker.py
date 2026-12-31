"""Per-persona epistemic calibration tracker (Brier, 10-bin ECE, ColMAD weights).

Reuses canonical SSOT primitives from:
- ``fractalpus.evolve_calibration`` (``brier_score``, ``ece_10bin``)
- ``fractalpus.storage_io`` (``locked_append_jsonl``)

Persona names are intentionally open-ended (never a closed hardcoded enum) so any
dynamically observed verifier, judge, or auditor persona can be tracked and
weighted using Bayesian/Laplace shrinkage toward a neutral prior.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Iterator

from fractalpus.evolve_calibration import brier_score, ece_10bin
from fractalpus.storage_io import locked_append_jsonl

DEFAULT_OUTCOMES_PATH: Path = Path(".ops/calibration_outcomes.jsonl")
VALID_VERDICTS: frozenset[str] = frozenset({"pass", "block", "warn"})
DEFAULT_THRESHOLD: float = 0.5
DEFAULT_PRIOR_STRENGTH: float = 5.0
DEFAULT_PRIOR_WEIGHT: float = 0.5
_MIN_COLMAD_WEIGHT: float = 1e-3

__all__ = [
    "DEFAULT_OUTCOMES_PATH",
    "DEFAULT_PRIOR_STRENGTH",
    "DEFAULT_PRIOR_WEIGHT",
    "DEFAULT_THRESHOLD",
    "VALID_VERDICTS",
    "CalibrationOutcome",
    "EpistemicUncertaintyAssessment",
    "PersonaCalibrationReport",
    "TemperatureCalibrator",
    "aggregate_colmad_verdict",
    "append_outcome",
    "assess_epistemic_uncertainty",
    "compute_colmad_weights",
    "evaluate_persona",
    "load_outcomes",
    "main",
    "record_causal_blame_outcome",
    "sync_causal_blame_to_brier",
]


def _record_calibration_decision(
    producer: str,
    *,
    consumer: str,
    surface: str,
    event: str,
    before: str | bool,
    after: str | bool,
    outcomes_path: Path | str,
    provenance: str = "live_execution",
) -> None:
    """Record only changes actually made by the calibration consumer."""
    from fractalpus.effective_work import DECISION_CONTRACT_SCHEMA, DECISION_EFFECT_SCHEMA
    from fractalpus.octopus_ledger.emitter import record_organ_activation

    target = Path(outcomes_path)
    changed = before != after
    record_organ_activation(
        producer,
        ops_dir=None if target == DEFAULT_OUTCOMES_PATH else target.parent,
        phase=surface,
        invoked=True,
        effective=changed,
        provenance=provenance,
        detail={"surface": surface, "event": event},
        decision_contract={
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": producer,
            "identified_consumer": consumer,
            "activation_mechanism": surface,
            "default_on": True,
        },
        decision_effect={
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": producer,
            "behavioral_delta": {"before": before, "after": after, "changed": changed},
        },
    )


def _validate_probability(value: Any, *, field_name: str = "predicted_prob") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite numeric float in [0.0, 1.0].")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 <= fval <= 1.0):
        raise ValueError(f"{field_name} must be finite and within [0.0, 1.0], got {value!r}.")
    return fval


def _validate_actual_defect(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    raise ValueError(f"actual_defect must be a bool or 0/1 integer, got {value!r}.")


def _validate_optional_int(value: Any, *, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer or None, got {value!r}.")
    return value


def _validate_timestamp_utc(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp_utc must be a non-empty ISO-8601 UTC string.")
    text = value.strip()
    normalized = f"{text[:-1]}+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp_utc: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp_utc must include timezone offset (UTC): {value!r}")
    return text


def _safe_div(numerator: float, denominator: float) -> float:
    if denominator == 0:
        return 0.0
    return numerator / denominator


@dataclass(frozen=True)
class CalibrationOutcome:
    """Single observed calibration outcome for an open-ended persona."""

    persona: str
    predicted_prob: float
    actual_defect: bool
    verdict: str
    timestamp_utc: str
    pr_number: int | None = None
    issue_number: int | None = None
    evidence_ref: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.persona, str) or not self.persona.strip():
            raise ValueError("persona must be a non-empty string.")
        object.__setattr__(self, "persona", self.persona.strip())
        object.__setattr__(
            self, "predicted_prob", _validate_probability(self.predicted_prob)
        )
        object.__setattr__(
            self, "actual_defect", _validate_actual_defect(self.actual_defect)
        )
        if not isinstance(self.verdict, str) or self.verdict.strip().lower() not in VALID_VERDICTS:
            raise ValueError(
                f"verdict must be one of {sorted(VALID_VERDICTS)}, got {self.verdict!r}."
            )
        object.__setattr__(self, "verdict", self.verdict.strip().lower())
        object.__setattr__(
            self, "timestamp_utc", _validate_timestamp_utc(self.timestamp_utc)
        )
        object.__setattr__(
            self,
            "pr_number",
            _validate_optional_int(self.pr_number, field_name="pr_number"),
        )
        object.__setattr__(
            self,
            "issue_number",
            _validate_optional_int(self.issue_number, field_name="issue_number"),
        )
        if self.evidence_ref is not None and not isinstance(self.evidence_ref, str):
            raise ValueError("evidence_ref must be a string or None.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona": self.persona,
            "predicted_prob": self.predicted_prob,
            "actual_defect": self.actual_defect,
            "verdict": self.verdict,
            "timestamp_utc": self.timestamp_utc,
            "pr_number": self.pr_number,
            "issue_number": self.issue_number,
            "evidence_ref": self.evidence_ref,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CalibrationOutcome:
        if not isinstance(data, Mapping):
            raise ValueError(f"Expected JSON object mapping, got {type(data).__name__}.")
        required = ("persona", "predicted_prob", "actual_defect", "verdict", "timestamp_utc")
        missing = [k for k in required if k not in data]
        if missing:
            raise ValueError(f"Missing required field(s): {', '.join(missing)}")
        return cls(
            persona=data["persona"],
            predicted_prob=data["predicted_prob"],
            actual_defect=data["actual_defect"],
            verdict=data["verdict"],
            timestamp_utc=data["timestamp_utc"],
            pr_number=data.get("pr_number"),
            issue_number=data.get("issue_number"),
            evidence_ref=data.get("evidence_ref"),
        )


@dataclass(frozen=True)
class PersonaCalibrationReport:
    """Aggregated calibration and discrimination metrics for one persona."""

    persona: str
    sample_count: int
    tp: int
    fp: int
    tn: int
    fn: int
    brier_score: float
    ece_10bin: float
    reliability_bins: list[dict[str, Any]]
    precision: float
    recall: float
    f1: float
    false_alarm_rate: float
    rubber_stamp_rate: float
    colmad_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "persona": self.persona,
            "sample_count": self.sample_count,
            "tp": self.tp,
            "fp": self.fp,
            "tn": self.tn,
            "fn": self.fn,
            "brier_score": self.brier_score,
            "ece_10bin": self.ece_10bin,
            "reliability_bins": self.reliability_bins,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            "false_alarm_rate": self.false_alarm_rate,
            "rubber_stamp_rate": self.rubber_stamp_rate,
            "colmad_weight": self.colmad_weight,
        }


def append_outcome(
    outcome: CalibrationOutcome,
    outcomes_path: Path | str = DEFAULT_OUTCOMES_PATH,
) -> Path:
    """Append a validated ``CalibrationOutcome`` to the JSONL store under file lock."""
    if not isinstance(outcome, CalibrationOutcome):
        raise TypeError("outcome must be a CalibrationOutcome instance.")
    target = Path(outcomes_path)
    locked_append_jsonl(target, outcome.to_dict())
    return target


def load_outcomes(
    outcomes_path: Path | str = DEFAULT_OUTCOMES_PATH,
) -> tuple[list[CalibrationOutcome], list[dict[str, Any]]]:
    """Load valid outcomes and quarantine malformed JSONL entries without crashing."""
    target = Path(outcomes_path)
    if not target.is_file():
        return [], []
    valid: list[CalibrationOutcome] = []
    quarantined: list[dict[str, Any]] = []
    raw_text = target.read_text(encoding="utf-8", errors="replace")
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
            record = CalibrationOutcome.from_mapping(payload)
            valid.append(record)
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            quarantined.append(
                {
                    "line": line_no,
                    "error": f"{type(exc).__name__}: {exc}",
                    "raw": stripped[:240],
                }
            )
    return valid, quarantined


def _compute_colmad_weight(
    *,
    sample_count: int,
    brier: float,
    ece: float,
    f1: float,
    has_positive_activity: bool,
    prior_strength: float,
    prior_weight: float = DEFAULT_PRIOR_WEIGHT,
) -> float:
    """Compute bounded ``(0.0, 1.0]`` ColMAD weight with Bayesian shrinkage.

    Smoothly combines Brier skill (``1 - brier``), calibration quality
    (``1 - ece``), and precision/recall balance (``f1``), then shrinks toward
    the neutral prior according to ``prior_strength`` so small sample sizes
    cannot dominate calibrated veterans.
    """
    brier_val = _validate_finite_float(brier, field_name="brier")
    ece_val = _validate_finite_float(ece, field_name="ece")
    f1_val = _validate_finite_float(f1, field_name="f1")
    prior_s = _validate_finite_float(prior_strength, field_name="prior_strength")
    if prior_s < 0.0:
        raise ValueError(f"prior_strength must be >= 0.0, got {prior_strength!r}.")
    prior_w = _validate_probability(prior_weight, field_name="prior_weight")
    if sample_count <= 0:
        return round(prior_w, 6)
    brier_skill = max(0.0, min(1.0, 1.0 - brier_val))
    cal_skill = max(0.0, min(1.0, 1.0 - ece_val))
    discrim = f1_val if has_positive_activity else prior_w
    empirical = 0.40 * brier_skill + 0.30 * cal_skill + 0.30 * discrim
    shrunk = (sample_count * empirical + prior_s * prior_w) / (
        sample_count + prior_s
    )
    bounded = max(_MIN_COLMAD_WEIGHT, min(1.0, shrunk))
    return round(bounded, 6)


def evaluate_persona(
    persona: str,
    outcomes: Sequence[CalibrationOutcome],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    prior_strength: float = DEFAULT_PRIOR_STRENGTH,
) -> PersonaCalibrationReport:
    """Compute calibration, confusion matrix, and ColMAD weight for one persona.

    Confusion-matrix classification rule:
        ``pred_defect = (outcome.verdict == "block") or (outcome.predicted_prob >= threshold)``
    """
    if not isinstance(persona, str) or not persona.strip():
        raise ValueError("persona must be a non-empty string.")
    persona_key = persona.strip()
    thresh = _validate_probability(threshold, field_name="threshold")
    prior_s = _validate_finite_float(prior_strength, field_name="prior_strength")
    if prior_s < 0.0:
        raise ValueError("prior_strength must be a non-negative finite number.")

    subset = [o for o in outcomes if o.persona == persona_key]
    n = len(subset)
    if n == 0:
        return PersonaCalibrationReport(
            persona=persona_key,
            sample_count=0,
            tp=0,
            fp=0,
            tn=0,
            fn=0,
            brier_score=0.25,
            ece_10bin=0.0,
            reliability_bins=[],
            precision=0.0,
            recall=0.0,
            f1=0.0,
            false_alarm_rate=0.0,
            rubber_stamp_rate=0.0,
            colmad_weight=_compute_colmad_weight(
                sample_count=0,
                brier=0.25,
                ece=0.0,
                f1=0.0,
                has_positive_activity=False,
                prior_strength=float(prior_strength),
            ),
        )

    predictions = [float(o.predicted_prob) for o in subset]
    # SSOT contract: ece_10bin/brier_score require numeric 0/1 outcomes (not bool).
    numeric_outcomes = [int(bool(o.actual_defect)) for o in subset]

    brier = float(brier_score(predictions, numeric_outcomes))
    ece_payload = ece_10bin(predictions, numeric_outcomes, n_bins=10)
    ece_val = float(ece_payload["ece"])
    reliability_bins = list(ece_payload["bins"])

    tp = fp = tn = fn = 0
    for outcome in subset:
        pred_defect = (outcome.verdict == "block") or (outcome.predicted_prob >= thresh)
        actual = bool(outcome.actual_defect)
        if pred_defect and actual:
            tp += 1
        elif pred_defect and not actual:
            fp += 1
        elif not pred_defect and actual:
            fn += 1
        else:
            tn += 1

    precision = _safe_div(tp, tp + fp)
    recall = _safe_div(tp, tp + fn)
    f1 = _safe_div(2.0 * precision * recall, precision + recall)
    false_alarm_rate = _safe_div(fp, fp + tn)
    rubber_stamp_rate = _safe_div(fn, tp + fn)

    weight = _compute_colmad_weight(
        sample_count=n,
        brier=brier,
        ece=ece_val,
        f1=f1,
        has_positive_activity=(tp + fp + fn) > 0,
        prior_strength=float(prior_strength),
    )

    return PersonaCalibrationReport(
        persona=persona_key,
        sample_count=n,
        tp=tp,
        fp=fp,
        tn=tn,
        fn=fn,
        brier_score=round(brier, 6),
        ece_10bin=round(ece_val, 6),
        reliability_bins=reliability_bins,
        precision=round(precision, 6),
        recall=round(recall, 6),
        f1=round(f1, 6),
        false_alarm_rate=round(false_alarm_rate, 6),
        rubber_stamp_rate=round(rubber_stamp_rate, 6),
        colmad_weight=weight,
    )


def compute_colmad_weights(
    outcomes: Sequence[CalibrationOutcome],
    personas: Sequence[str] | None = None,
    *,
    threshold: float = DEFAULT_THRESHOLD,
    prior_strength: float = DEFAULT_PRIOR_STRENGTH,
) -> dict[str, Any]:
    """Compute raw weights, normalized weights summing to 1.0, and persona reports."""
    if personas is None:
        active_personas = sorted({o.persona for o in outcomes})
    else:
        seen: set[str] = set()
        active_personas = []
        for p in personas:
            if not isinstance(p, str) or not p.strip():
                raise ValueError("All persona names must be non-empty strings.")
            key = p.strip()
            if key not in seen:
                seen.add(key)
                active_personas.append(key)

    reports: dict[str, dict[str, Any]] = {}
    raw_weights: dict[str, float] = {}
    for persona in active_personas:
        rep = evaluate_persona(
            persona,
            outcomes,
            threshold=threshold,
            prior_strength=prior_strength,
        )
        reports[persona] = rep.to_dict()
        raw_weights[persona] = rep.colmad_weight

    total_weight = sum(raw_weights.values())
    if total_weight > 0.0:
        normalized_weights = {
            p: round(w / total_weight, 6) for p, w in raw_weights.items()
        }
    else:
        normalized_weights = {}

    return {
        "weights": raw_weights,
        "normalized_weights": normalized_weights,
        "reports": reports,
        "threshold": threshold,
        "prior_strength": prior_strength,
    }


def aggregate_colmad_verdict(
    votes: Mapping[str, float],
    weights: Mapping[str, float],
    *,
    block_threshold: float = DEFAULT_THRESHOLD,
    outcomes: Sequence[CalibrationOutcome] | None = None,
) -> dict[str, Any]:
    """Aggregate weighted defect-probability votes into a calibrated ColMAD verdict."""
    if not votes:
        return {
            "consensus_prob": 0.0,
            "verdict": "pass",
            "block_threshold": block_threshold,
            "effective_weights": {},
            "votes": {},
            "breakdown": [],
        }

    thresh = _validate_probability(block_threshold, field_name="block_threshold")
    validated_votes: dict[str, float] = {}
    raw_eff: dict[str, float] = {}
    for persona, prob in votes.items():
        if not isinstance(persona, str) or not persona.strip():
            raise ValueError("Vote persona keys must be non-empty strings.")
        key = persona.strip()
        validated_votes[key] = _validate_probability(prob, field_name=f"votes[{key!r}]")
        w = weights.get(key, DEFAULT_PRIOR_WEIGHT)
        if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(float(w)):
            raise ValueError(f"Weight for persona {key!r} must be a finite number.")
        raw_eff[key] = max(_MIN_COLMAD_WEIGHT, float(w))

    total = sum(raw_eff.values())
    eff_norm = {k: v / total for k, v in raw_eff.items()}
    consensus_prob = sum(eff_norm[k] * validated_votes[k] for k in validated_votes)
    verdict = "block" if consensus_prob >= thresh else "pass"

    breakdown = [
        {
            "persona": k,
            "vote_prob": validated_votes[k],
            "raw_weight": round(raw_eff[k], 6),
            "effective_weight": round(eff_norm[k], 6),
            "weighted_contribution": round(eff_norm[k] * validated_votes[k], 6),
        }
        for k in sorted(validated_votes)
    ]

    result: dict[str, Any] = {
        "consensus_prob": round(consensus_prob, 6),
        "verdict": verdict,
        "block_threshold": thresh,
        "effective_weights": {k: round(v, 6) for k, v in eff_norm.items()},
        "votes": validated_votes,
        "breakdown": breakdown,
    }
    if outcomes is not None:
        # Lazy import to avoid circular dependency with three_outcome_bands.py
        from fractalpus.calibration.three_outcome_bands import (
            calibrate_band_from_outcomes,
        )

        band = calibrate_band_from_outcomes("colmad_consensus", outcomes)
        decision = band.evaluate(1.0 - consensus_prob)
        result["three_outcome_decision"] = decision.to_dict()
    return result


def _validate_finite_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite numeric value, got {value!r}.")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{field_name} must be finite, got {value!r}.")
    return fval


_PROB_CLAMP_EPS: float = 1e-6
_GOLDEN_RATIO_INV: float = (math.sqrt(5.0) - 1.0) / 2.0


def _clamp_prob(prob: float) -> float:
    return max(_PROB_CLAMP_EPS, min(1.0 - _PROB_CLAMP_EPS, prob))


def _logit(prob: float) -> float:
    pc = _clamp_prob(prob)
    return math.log(pc / (1.0 - pc))


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def _golden_section_min(
    fn: Any,
    lo: float,
    hi: float,
    *,
    tol: float = 1e-7,
    max_iter: int = 60,
) -> float:
    """Deterministic 1D golden-section minimization on ``[lo, hi]``."""
    a, b = float(lo), float(hi)
    c = b - _GOLDEN_RATIO_INV * (b - a)
    d = a + _GOLDEN_RATIO_INV * (b - a)
    fc = fn(c)
    fd = fn(d)
    for _ in range(max_iter):
        if abs(b - a) <= tol:
            break
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - _GOLDEN_RATIO_INV * (b - a)
            fc = fn(c)
        else:
            a, c, fc = c, d, fd
            d = a + _GOLDEN_RATIO_INV * (b - a)
            fd = fn(d)
    return 0.5 * (a + b)


class TemperatureCalibrator:
    """Deterministic post-hoc temperature (+ optional intercept) calibrator.

    Fits ``sigmoid(logit(p) / T + b)`` by minimizing L2-regularized binary
    cross-entropy (NLL) in pure Python stdlib using log-spaced grid
    initialization and alternating golden-section search.
    """

    def __init__(
        self,
        *,
        fit_intercept: bool = True,
        min_temperature: float = 0.05,
        max_temperature: float = 20.0,
        l2_reg: float = 1e-4,
    ) -> None:
        min_t = _validate_finite_float(min_temperature, field_name="min_temperature")
        max_t = _validate_finite_float(max_temperature, field_name="max_temperature")
        reg = _validate_finite_float(l2_reg, field_name="l2_reg")
        if min_t <= 0.0:
            raise ValueError(f"min_temperature must be > 0, got {min_temperature!r}.")
        if max_t <= min_t:
            raise ValueError(
                f"max_temperature ({max_temperature!r}) must be > min_temperature ({min_temperature!r})."
            )
        if reg < 0.0:
            raise ValueError(f"l2_reg must be >= 0.0, got {l2_reg!r}.")

        self._fit_intercept: bool = bool(fit_intercept)
        self._min_temperature: float = min_t
        self._max_temperature: float = max_t
        self._l2_reg: float = reg

        self._temperature: float = 1.0
        self._bias: float = 0.0
        self._fitted: bool = False
        self._sample_count: int = 0
        self._ece_before: float = 0.0
        self._ece_after: float = 0.0
        self._brier_before: float = 0.0
        self._brier_after: float = 0.0

    @property
    def temperature(self) -> float:
        return self._temperature

    @property
    def bias(self) -> float:
        return self._bias

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def sample_count(self) -> int:
        return self._sample_count

    @property
    def ece_before(self) -> float:
        return self._ece_before

    @property
    def ece_after(self) -> float:
        return self._ece_after

    @property
    def brier_before(self) -> float:
        return self._brier_before

    @property
    def brier_after(self) -> float:
        return self._brier_after

    def fit(
        self,
        probs: Sequence[float],
        outcomes: Sequence[bool | int],
    ) -> TemperatureCalibrator:
        """Fit temperature (and optional intercept) on observed probabilities."""
        n = len(probs)
        if n == 0 or n != len(outcomes):
            raise ValueError(
                f"probs and outcomes must be non-empty sequences of equal length, "
                f"got {n} and {len(outcomes)}."
            )

        validated_probs = [
            _validate_probability(p, field_name=f"probs[{i}]")
            for i, p in enumerate(probs)
        ]
        numeric_outcomes = [int(_validate_actual_defect(y)) for y in outcomes]

        self._brier_before = float(brier_score(validated_probs, numeric_outcomes))
        self._ece_before = float(ece_10bin(validated_probs, numeric_outcomes, n_bins=10)["ece"])

        logits = [_logit(p) for p in validated_probs]
        reg = self._l2_reg

        def _loss(log_t: float, bias: float) -> float:
            inv_t = math.exp(-log_t)
            total = 0.0
            for lg, y in zip(logits, numeric_outcomes):
                z = lg * inv_t + bias
                total += max(z, 0.0) + math.log1p(math.exp(-abs(z))) - y * z
            return (total / n) + reg * (log_t * log_t + bias * bias)

        log_t_min = math.log(self._min_temperature)
        log_t_max = math.log(self._max_temperature)
        grid_points = 25
        step = (log_t_max - log_t_min) / (grid_points - 1)

        best_log_t = 0.0
        best_bias = 0.0
        best_loss = float("inf")
        for i in range(grid_points):
            cand_log_t = log_t_min + i * step
            cand_loss = _loss(cand_log_t, 0.0)
            if cand_loss < best_loss:
                best_loss = cand_loss
                best_log_t = cand_log_t

        for _ in range(3):
            best_log_t = _golden_section_min(
                lambda lt: _loss(lt, best_bias),
                log_t_min,
                log_t_max,
            )
            if self._fit_intercept:
                best_bias = _golden_section_min(
                    lambda b: _loss(best_log_t, b),
                    -8.0,
                    8.0,
                )
            else:
                best_bias = 0.0

        self._temperature = math.exp(best_log_t)
        self._bias = best_bias if self._fit_intercept else 0.0
        self._fitted = True
        self._sample_count = n

        calibrated = [_sigmoid(lg / self._temperature + self._bias) for lg in logits]
        self._brier_after = float(brier_score(calibrated, numeric_outcomes))
        self._ece_after = float(ece_10bin(calibrated, numeric_outcomes, n_bins=10)["ece"])
        return self

    def calibrate_one(self, prob: float) -> float:
        """Apply fitted temperature scaling to a single probability."""
        validated = _validate_probability(prob, field_name="prob")
        if not self._fitted:
            return float(validated)
        z = _logit(validated) / self._temperature + self._bias
        return _sigmoid(z)

    def calibrate(self, probs: Sequence[float]) -> list[float]:
        """Apply fitted temperature scaling to a sequence of probabilities."""
        return [self.calibrate_one(p) for p in probs]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fit_intercept": self._fit_intercept,
            "min_temperature": self._min_temperature,
            "max_temperature": self._max_temperature,
            "l2_reg": self._l2_reg,
            "temperature": round(self._temperature, 6),
            "bias": round(self._bias, 6),
            "fitted": self._fitted,
            "sample_count": self._sample_count,
            "ece_before": round(self._ece_before, 6),
            "ece_after": round(self._ece_after, 6),
            "brier_before": round(self._brier_before, 6),
            "brier_after": round(self._brier_after, 6),
        }


@dataclass(frozen=True)
class EpistemicUncertaintyAssessment:
    """Bounded epistemic uncertainty and recommended fork branching factor."""

    uncertainty: float
    brier_score: float
    ece_10bin: float
    sample_count: int
    blade_one_risk: float
    blade_two_risk: float
    should_fork: bool
    recommended_fork_k: int
    high_uncertainty_threshold: float
    max_branch_factor: int
    rationale: str
    persona: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "uncertainty": self.uncertainty,
            "brier_score": self.brier_score,
            "ece_10bin": self.ece_10bin,
            "sample_count": self.sample_count,
            "blade_one_risk": self.blade_one_risk,
            "blade_two_risk": self.blade_two_risk,
            "should_fork": self.should_fork,
            "recommended_fork_k": self.recommended_fork_k,
            "high_uncertainty_threshold": self.high_uncertainty_threshold,
            "max_branch_factor": self.max_branch_factor,
            "rationale": self.rationale,
            "persona": self.persona,
        }


def assess_epistemic_uncertainty(
    *,
    outcomes: Sequence[CalibrationOutcome] = (),
    plan_text: str = "",
    review_text: str = "",
    persona: str | None = None,
    high_uncertainty_threshold: float = 0.35,
    max_branch_factor: int = 3,
) -> EpistemicUncertaintyAssessment:
    """Assess epistemic uncertainty and recommend a branch factor ``k`` in ``[1, 3]``.

    Combines empirical calibration quality (Brier score and 10-bin ECE) with
    lazy-imported Dual-Blade structural risk signals (anti-sandbagging and
    anti-rubber-stamp / anti-theater).
    """
    thresh = _validate_probability(
        high_uncertainty_threshold,
        field_name="high_uncertainty_threshold",
    )
    if isinstance(max_branch_factor, bool) or not isinstance(max_branch_factor, int):
        raise ValueError(
            f"max_branch_factor must be an integer in [1, 3], got {max_branch_factor!r}."
        )
    if not (1 <= max_branch_factor <= 3):
        raise ValueError(
            f"max_branch_factor must be within [1, 3], got {max_branch_factor!r}."
        )

    if persona is not None:
        rep = evaluate_persona(persona, outcomes)
        sample_count = rep.sample_count
        brier_val = rep.brier_score
        ece_val = rep.ece_10bin
    elif outcomes:
        sample_count = len(outcomes)
        predictions = [float(o.predicted_prob) for o in outcomes]
        numeric_outcomes = [int(bool(o.actual_defect)) for o in outcomes]
        brier_val = float(brier_score(predictions, numeric_outcomes))
        ece_val = float(ece_10bin(predictions, numeric_outcomes, n_bins=10)["ece"])
    else:
        sample_count = 0
        brier_val = 0.25
        ece_val = 0.0

    # Lazy import to avoid circular dependency with dual_blade_scorer.py
    from fractalpus.calibration.dual_blade_scorer import (
        evaluate_blade_one_sandbagging,
        evaluate_blade_two_review,
    )

    plan_clean = plan_text.strip()
    review_clean = review_text.strip()
    blade_one_risk = (
        float(evaluate_blade_one_sandbagging(plan_text).sandbagging_score)
        if plan_clean
        else 0.0
    )
    if review_clean:
        b2 = evaluate_blade_two_review(review_text)
        blade_two_risk = float(max(b2.rubber_stamp_score, b2.nitpick_theater_score))
    else:
        blade_two_risk = 0.0

    brier_val = _validate_finite_float(brier_val, field_name="brier_score")
    ece_val = _validate_finite_float(ece_val, field_name="ece_10bin")
    blade_one_risk = _validate_finite_float(blade_one_risk, field_name="blade_one_risk")
    blade_two_risk = _validate_finite_float(blade_two_risk, field_name="blade_two_risk")
    blade_risk = max(blade_one_risk, blade_two_risk)
    if sample_count > 0:
        raw_cal_risk = min(
            1.0,
            0.55 * min(1.0, brier_val / 0.5) + 0.45 * min(1.0, ece_val / 0.4),
        )
        w_emp = sample_count / (sample_count + 5.0)
        cal_risk = w_emp * raw_cal_risk + (1.0 - w_emp) * 0.30
    else:
        if plan_clean and review_clean and blade_risk < 0.25:
            cal_risk = 0.22
        else:
            cal_risk = 0.45

    uncertainty = round(
        max(0.0, min(1.0, 1.0 - (1.0 - cal_risk) * (1.0 - 0.85 * blade_risk))),
        6,
    )

    should_fork = (uncertainty >= thresh) and (max_branch_factor >= 2)
    if not should_fork:
        recommended_fork_k = 1
    else:
        very_high_threshold = min(0.95, thresh + 0.30)
        recommended_fork_k = (
            min(3, max_branch_factor)
            if uncertainty >= very_high_threshold
            else min(2, max_branch_factor)
        )

    rationale = (
        f"uncertainty={uncertainty:.4f} (threshold={thresh:.2f}) from "
        f"brier={brier_val:.4f}, ece={ece_val:.4f}, sample_count={sample_count}, "
        f"blade_one_risk={blade_one_risk:.4f}, blade_two_risk={blade_two_risk:.4f} -> "
        f"fork_k={recommended_fork_k} (max_branch_factor={max_branch_factor})."
    )

    return EpistemicUncertaintyAssessment(
        uncertainty=uncertainty,
        brier_score=round(brier_val, 6),
        ece_10bin=round(ece_val, 6),
        sample_count=sample_count,
        blade_one_risk=round(blade_one_risk, 6),
        blade_two_risk=round(blade_two_risk, 6),
        should_fork=should_fork,
        recommended_fork_k=recommended_fork_k,
        high_uncertainty_threshold=thresh,
        max_branch_factor=max_branch_factor,
        rationale=rationale,
        persona=persona,
    )


@contextmanager
def _sync_lock(outcomes_path: Path, timeout: float = 10.0) -> Iterator[None]:
    lock_path = outcomes_path.parent / f".{outcomes_path.name}.sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fh = open(lock_path, "a+b")
    locked = False
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"\0")
            fh.flush()
        while True:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out locking {outcomes_path}")
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def record_causal_blame_outcome(
    blame_record: Mapping[str, Any],
    *,
    outcomes_path: Path | str = DEFAULT_OUTCOMES_PATH,
    default_predicted_prob: float | None = None,
) -> CalibrationOutcome | None:
    """Ingest a verified ``CausalBlameRecordV1`` into the Brier calibration store.

    Refuses bare administrative retirements and unforecasted records (no explicit
    ``predicted_prob`` or ``default_predicted_prob``) so Brier calibration never
    fabricates pseudo-forecasts.
    """
    outcome = _outcome_from_blame(blame_record, default_predicted_prob)
    if outcome is not None:
        append_outcome(outcome, outcomes_path=outcomes_path)
    _record_calibration_decision(
        "fractalpus.calibration.brier_tracker",
        consumer="fractalpus.storage_io.locked_append_jsonl",
        surface="bus_retire",
        event="calibration_outcome_appended",
        before=False,
        after=outcome is not None,
        outcomes_path=outcomes_path,
    )
    return outcome


def _outcome_from_blame(
    blame_record: Mapping[str, Any], default_predicted_prob: float | None,
) -> CalibrationOutcome | None:
    if not isinstance(blame_record, Mapping):
        return None
    if blame_record.get("outcome_verified") is not True or blame_record.get("retirement_only") is True:
        return None

    raw_prob = blame_record.get("predicted_prob")
    if raw_prob is None:
        raw_prob = default_predicted_prob
    if raw_prob is None or isinstance(raw_prob, bool):
        return None
    try:
        fprob = float(raw_prob)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fprob) or not (0.0 <= fprob <= 1.0):
        return None
    predicted_prob = fprob

    persona = str(blame_record.get("persona") or "").strip()
    if not persona:
        role = str(blame_record.get("role") or "worker").strip() or "worker"
        gear = str(blame_record.get("active_gear") or "unknown").strip() or "unknown"
        persona = f"{role}:{gear}"

    consumption_failed = bool(
        blame_record.get("decision_effect_enforced") is True
        and blame_record.get("rolled_back") is not True
        and float(blame_record.get("operational_credit") or 0.0) <= 0.0
    )
    verifier_verdict = str(blame_record.get("verifier_verdict") or "").strip().upper()
    actual_defect = bool(
        blame_record.get("actual_defect") is True
        or blame_record.get("rolled_back") is True
        or blame_record.get("verified_pass") is False
        or consumption_failed
        or verifier_verdict == "FAIL"
    )
    if verifier_verdict == "FAIL":
        verdict = "block"
    elif verifier_verdict == "PASS":
        verdict = "pass"
    else:
        verdict = "block" if predicted_prob >= DEFAULT_THRESHOLD else "pass"

    raw_ts = str(blame_record.get("recorded_utc") or "").strip()
    try:
        timestamp_utc = _validate_timestamp_utc(raw_ts)
    except ValueError:
        timestamp_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    raw_pr = blame_record.get("pr_number")
    pr_number = raw_pr if isinstance(raw_pr, int) and not isinstance(raw_pr, bool) else None
    blame_id = str(blame_record.get("blame_id") or "").strip()
    sig = str(blame_record.get("failure_signature") or "").strip()
    evidence_ref = f"causal_blame:{blame_id}" if blame_id else (sig or None)

    return CalibrationOutcome(
        persona=persona,
        predicted_prob=predicted_prob,
        actual_defect=actual_defect,
        verdict=verdict,
        timestamp_utc=timestamp_utc,
        pr_number=pr_number,
        evidence_ref=evidence_ref,
    )


def sync_causal_blame_to_brier(
    ops_dir: Path | str,
    *,
    outcomes_path: Path | str | None = None,
) -> int:
    """Atomically and idempotently ingest unrecorded verified causal blame records."""
    from fractalpus.causal_replay import load_causal_blame_records

    ops_path = Path(ops_dir)
    target = Path(outcomes_path) if outcomes_path is not None else (ops_path / "calibration_outcomes.jsonl")
    appended = 0
    with _sync_lock(target):
        existing, _ = load_outcomes(target)
        seen_refs = {o.evidence_ref for o in existing if o.evidence_ref}
        for rec in load_causal_blame_records(ops_path):
            blame_id = str(rec.get("blame_id") or "").strip()
            ref = f"causal_blame:{blame_id}" if blame_id else ""
            if ref and ref in seen_refs:
                continue
            if record_causal_blame_outcome(rec, outcomes_path=target) is not None:
                if ref:
                    seen_refs.add(ref)
                appended += 1
    return appended


def _run_demo_check() -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sample = [
        CalibrationOutcome("@skeptic", 0.9, True, "block", now, pr_number=101),
        CalibrationOutcome("@skeptic", 0.1, False, "pass", now, pr_number=102),
        CalibrationOutcome("@skeptic", 0.85, True, "block", now, pr_number=103),
        CalibrationOutcome("@skeptic", 0.15, False, "pass", now, pr_number=104),
        CalibrationOutcome("rubber_stamp_bot", 0.05, True, "pass", now, pr_number=101),
        CalibrationOutcome("rubber_stamp_bot", 0.05, False, "pass", now, pr_number=102),
        CalibrationOutcome("rubber_stamp_bot", 0.05, True, "pass", now, pr_number=103),
        CalibrationOutcome("rubber_stamp_bot", 0.05, False, "pass", now, pr_number=104),
    ]
    weights = compute_colmad_weights(sample)
    verdict = aggregate_colmad_verdict(
        {"@skeptic": 0.9, "rubber_stamp_bot": 0.1},
        weights["weights"],
    )
    return {"colmad_weights": weights, "consensus_verdict": verdict}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -B -m fractalpus.calibration.brier_tracker",
        description="Compute per-persona Brier score, 10-bin ECE, and ColMAD weights.",
    )
    parser.add_argument(
        "--outcomes-path",
        type=Path,
        default=DEFAULT_OUTCOMES_PATH,
        help="Path to calibration outcomes JSONL store.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help="Probability threshold for confusion-matrix defect classification.",
    )
    parser.add_argument(
        "--prior-strength",
        type=float,
        default=DEFAULT_PRIOR_STRENGTH,
        help="Bayesian shrinkage prior strength (pseudo-observations).",
    )
    parser.add_argument(
        "--demo-check",
        action="store_true",
        help="Include an in-memory synthetic sanity check (does not write to disk).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    outcomes, quarantined = load_outcomes(args.outcomes_path)
    summary = compute_colmad_weights(
        outcomes,
        threshold=args.threshold,
        prior_strength=args.prior_strength,
    )
    payload: dict[str, Any] = {
        "outcomes_path": str(args.outcomes_path),
        "total_outcomes": len(outcomes),
        "quarantined_count": len(quarantined),
        "quarantined": quarantined,
        "status": "ok",
        **summary,
    }
    if args.demo_check:
        payload["demo_check"] = _run_demo_check()

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"brier_tracker: {len(outcomes)} valid outcomes, "
            f"{len(quarantined)} quarantined, {len(summary['reports'])} persona(s)."
        )
        for name, rep in summary["reports"].items():
            print(
                f"  - {name}: n={rep['sample_count']} brier={rep['brier_score']:.4f} "
                f"ece={rep['ece_10bin']:.4f} f1={rep['f1']:.4f} weight={rep['colmad_weight']:.4f}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
