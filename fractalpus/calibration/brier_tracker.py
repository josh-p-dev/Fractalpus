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
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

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
    "PersonaCalibrationReport",
    "aggregate_colmad_verdict",
    "append_outcome",
    "compute_colmad_weights",
    "evaluate_persona",
    "load_outcomes",
    "main",
]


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
    if sample_count <= 0:
        return round(prior_weight, 6)
    brier_skill = max(0.0, min(1.0, 1.0 - brier))
    cal_skill = max(0.0, min(1.0, 1.0 - ece))
    discrim = f1 if has_positive_activity else prior_weight
    empirical = 0.40 * brier_skill + 0.30 * cal_skill + 0.30 * discrim
    shrunk = (sample_count * empirical + prior_strength * prior_weight) / (
        sample_count + prior_strength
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
    if isinstance(prior_strength, bool) or not isinstance(prior_strength, (int, float)) or prior_strength < 0.0:
        raise ValueError("prior_strength must be a non-negative number.")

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

    return {
        "consensus_prob": round(consensus_prob, 6),
        "verdict": verdict,
        "block_threshold": thresh,
        "effective_weights": {k: round(v, 6) for k, v in eff_norm.items()},
        "votes": validated_votes,
        "breakdown": breakdown,
    }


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
