"""Calibrated 3-outcome decision bands (``act`` / ``escalate`` / ``hold``).

Replaces blind binary ``score >= 0.5`` cutoffs across intelligent gates with
empirically calibrated lower (``hold``) and upper (``act``) thresholds backed
by finite-sample conformal quantiles and Brier/ECE uncertainty bounds.

Reuses canonical primitives from:
- ``fractalpus.calibration.brier_tracker`` (``CalibrationOutcome``,
  ``_validate_probability``)
- ``fractalpus.calibration.conformal_pid_v2`` (``VALID_ACTIONS``)
- ``fractalpus.conformal_gate`` (``_clip``, ``_is_valid_number``)
- ``fractalpus.evolve_calibration`` (``brier_score``, ``ece_10bin``)
"""

from __future__ import annotations

import ast
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
from pathlib import Path
import re
from typing import Any

from fractalpus.calibration.brier_tracker import (
    CalibrationOutcome,
    _validate_probability as _raw_validate_probability,
)


def _validate_probability(value: Any, *, field_name: str = "predicted_prob") -> float:
    try:
        fval = _raw_validate_probability(value, field_name=field_name)
    except OverflowError as exc:
        raise ValueError(
            f"{field_name} must be a finite numeric float in [0.0, 1.0]."
        ) from exc
    return 0.0 if fval == 0.0 else fval
from fractalpus.calibration.conformal_pid_v2 import VALID_ACTIONS
from fractalpus.conformal_gate import _clip, _is_valid_number
from fractalpus.evolve_calibration import brier_score, ece_10bin

DEFAULT_ALPHA: float = 0.10
DEFAULT_MIN_SAMPLES: int = 20
DEFAULT_MIN_HALF_WIDTH: float = 0.05
DEFAULT_FALLBACK_LOWER: float = 0.0
DEFAULT_FALLBACK_UPPER: float = 1.0

_PROBABILITY_TOKENS: frozenset[str] = frozenset(
    {
        "brier",
        "cal",
        "calibrated",
        "conf",
        "confidence",
        "defect",
        "ece",
        "likelihood",
        "nitpick",
        "p",
        "phat",
        "pred",
        "predicted",
        "prediction",
        "prob",
        "probabilities",
        "probability",
        "probs",
        "risk",
        "rubber",
        "sandbag",
        "sandbagging",
        "score",
        "scores",
        "similarity",
        "theater",
    }
)

_TOKEN_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")

_COMPARISON_OPS: dict[type[ast.cmpop], str] = {
    ast.GtE: ">=",
    ast.Gt: ">",
    ast.LtE: "<=",
    ast.Lt: "<",
}

__all__ = [
    "DEFAULT_ALPHA",
    "DEFAULT_FALLBACK_LOWER",
    "DEFAULT_FALLBACK_UPPER",
    "DEFAULT_MIN_HALF_WIDTH",
    "DEFAULT_MIN_SAMPLES",
    "VALID_ACTIONS",
    "BlindThresholdFinding",
    "CalibrationReceipt",
    "ThreeOutcomeBand",
    "ThreeOutcomeDecision",
    "calibrate_band",
    "calibrate_band_from_outcomes",
    "calibrate_bands_by_organ",
    "evaluate_score",
    "find_blind_half_thresholds",
    "scan_file_for_blind_half_thresholds",
]


def _validate_open_unit(value: Any, *, field_name: str) -> float:
    if not _is_valid_number(value):
        raise ValueError(f"{field_name} must be a finite number in (0, 1), got {value!r}.")
    fval = float(value)
    if not (0.0 < fval < 1.0):
        raise ValueError(f"{field_name} must be strictly in (0, 1), got {value!r}.")
    return fval


def _validate_nonneg_int(value: Any, *, field_name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{field_name} must be an integer >= {minimum}, got {value!r}.")
    return int(value)


def _conformal_upper_quantile(values: Sequence[float], alpha: float) -> float:
    """Finite-sample conformal ``(1 - alpha)`` upper quantile of ``values``."""
    n = len(values)
    if n == 0:
        return 1.0
    ordered = sorted(float(v) for v in values)
    rank = math.ceil((n + 1) * (1.0 - alpha))
    if rank > n:
        return 1.0
    idx = max(0, rank - 1)
    return float(_clip(ordered[idx], 0.0, 1.0))


def _conformal_lower_quantile(values: Sequence[float], alpha: float) -> float:
    """Finite-sample conformal lower bound for positive scores ``values``."""
    n = len(values)
    if n == 0:
        return 0.0
    nonconformity = [1.0 - float(v) for v in values]
    q_nc = _conformal_upper_quantile(nonconformity, alpha)
    return float(_clip(1.0 - q_nc, 0.0, 1.0))


def _compute_uncertainty_margin(
    *,
    sample_count: int,
    alpha: float,
    brier: float,
    ece: float,
    min_samples: int,
    min_half_width: float,
) -> float:
    """Compute honest uncertainty half-width from sample size, Brier, and ECE."""
    if sample_count <= 0:
        return 0.5
    hoeffding = math.sqrt(math.log(2.0 / alpha) / (2.0 * sample_count))
    sample_penalty = min(0.30, 0.35 * hoeffding)
    if sample_count < min_samples:
        sparsity_ratio = (min_samples - sample_count) / float(min_samples)
        sample_penalty = min(0.40, sample_penalty + 0.15 * sparsity_ratio)
    error_penalty = 0.50 * brier + 0.25 * ece
    margin = max(min_half_width, sample_penalty + error_penalty)
    return float(_clip(margin, min_half_width, 0.5))


@dataclass(frozen=True)
class CalibrationReceipt:
    """Single empirical receipt mapping a predicted pass score to ground truth."""

    score: float
    outcome: bool
    organ: str | None = None
    timestamp_utc: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "score", _validate_probability(self.score, field_name="score")
        )
        if isinstance(self.outcome, bool):
            normalized_outcome = self.outcome
        elif isinstance(self.outcome, int) and self.outcome in (0, 1):
            normalized_outcome = bool(self.outcome)
        else:
            raise ValueError(
                f"outcome must be a bool or 0/1 integer, got {self.outcome!r}."
            )
        object.__setattr__(self, "outcome", normalized_outcome)
        if self.organ is not None:
            if not isinstance(self.organ, str) or not self.organ.strip():
                raise ValueError("organ must be a non-empty string or None.")
            object.__setattr__(self, "organ", self.organ.strip())

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "outcome": self.outcome,
            "organ": self.organ,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class ThreeOutcomeDecision:
    """Structured decision emitted when evaluating a score against a band."""

    organ: str
    score: float
    action: str
    lower: float
    upper: float
    uncertainty_margin: float
    brier_score: float
    sample_count: int
    is_fallback: bool
    reason: str
    evidence_ref: str | None = None

    def __post_init__(self) -> None:
        if self.action not in VALID_ACTIONS:
            raise ValueError(
                f"action must be one of {sorted(VALID_ACTIONS)}, got {self.action!r}."
            )

    @property
    def should_escalate(self) -> bool:
        return self.action == "escalate"

    @property
    def should_act(self) -> bool:
        return self.action == "act"

    @property
    def should_hold(self) -> bool:
        return self.action == "hold"

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ": self.organ,
            "score": self.score,
            "action": self.action,
            "lower": self.lower,
            "upper": self.upper,
            "uncertainty_margin": self.uncertainty_margin,
            "brier_score": self.brier_score,
            "sample_count": self.sample_count,
            "is_fallback": self.is_fallback,
            "reason": self.reason,
            "evidence_ref": self.evidence_ref,
        }


@dataclass(frozen=True)
class ThreeOutcomeBand:
    """Calibrated 3-outcome band for one organ.

    Decision rule (when ``sample_count > 0``):
    - ``score >= upper`` -> ``"act"``
    - ``score <= lower`` -> ``"hold"``
    - ``lower < score < upper`` -> ``"escalate"``

    When ``sample_count == 0`` (empty calibration receipts), ``is_fallback`` is
    ``True`` with ``lower=0.0``, ``upper=1.0``, and every score routes to
    ``"escalate"`` so gates never silently collapse to a blind ``0.5`` cutoff.
    """

    organ: str
    lower: float
    upper: float
    alpha: float
    sample_count: int
    positive_count: int
    negative_count: int
    brier_score: float
    ece_10bin: float
    uncertainty_margin: float
    conformal_lower: float
    conformal_upper: float
    is_fallback: bool
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.organ, str) or not self.organ.strip():
            raise ValueError("organ must be a non-empty string.")
        object.__setattr__(self, "organ", self.organ.strip())
        lo = _validate_probability(self.lower, field_name="lower")
        hi = _validate_probability(self.upper, field_name="upper")
        if lo > hi:
            raise ValueError(f"lower ({lo}) must be <= upper ({hi}).")
        object.__setattr__(self, "lower", lo)
        object.__setattr__(self, "upper", hi)
        object.__setattr__(
            self, "alpha", _validate_open_unit(self.alpha, field_name="alpha")
        )
        object.__setattr__(
            self,
            "sample_count",
            _validate_nonneg_int(self.sample_count, field_name="sample_count"),
        )
        object.__setattr__(
            self,
            "positive_count",
            _validate_nonneg_int(self.positive_count, field_name="positive_count"),
        )
        object.__setattr__(
            self,
            "negative_count",
            _validate_nonneg_int(self.negative_count, field_name="negative_count"),
        )

    @property
    def escalate_width(self) -> float:
        return round(max(0.0, self.upper - self.lower), 6)

    def evaluate(
        self,
        score: float,
        *,
        evidence_ref: str | None = None,
    ) -> ThreeOutcomeDecision:
        """Route ``score`` into ``act``, ``escalate``, or ``hold``."""
        validated = _validate_probability(score, field_name="score")
        if self.sample_count == 0:
            action = "escalate"
            reason = "empty_calibration_receipts"
        elif validated >= self.upper and not (
            self.negative_count == 0 and self.upper >= 1.0 and validated < 1.0
        ):
            if self.negative_count == 0 and self.upper >= 1.0:
                action = "escalate"
                reason = "no_negative_calibration_examples"
            else:
                action = "act"
                reason = "above_calibrated_upper_band"
        elif validated <= self.lower:
            if self.positive_count == 0 and self.lower <= 0.0:
                action = "escalate"
                reason = "no_positive_calibration_examples"
            else:
                action = "hold"
                reason = "below_calibrated_lower_band"
        else:
            action = "escalate"
            reason = "within_calibrated_uncertainty_band"

        return ThreeOutcomeDecision(
            organ=self.organ,
            score=validated,
            action=action,
            lower=self.lower,
            upper=self.upper,
            uncertainty_margin=self.uncertainty_margin,
            brier_score=self.brier_score,
            sample_count=self.sample_count,
            is_fallback=self.is_fallback,
            reason=reason,
            evidence_ref=evidence_ref,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ": self.organ,
            "lower": self.lower,
            "upper": self.upper,
            "escalate_width": self.escalate_width,
            "alpha": self.alpha,
            "sample_count": self.sample_count,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "brier_score": self.brier_score,
            "ece_10bin": self.ece_10bin,
            "uncertainty_margin": self.uncertainty_margin,
            "conformal_lower": self.conformal_lower,
            "conformal_upper": self.conformal_upper,
            "is_fallback": self.is_fallback,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ThreeOutcomeBand:
        if not isinstance(data, Mapping):
            raise ValueError(f"Expected mapping, got {type(data).__name__}.")
        return cls(
            organ=data["organ"],
            lower=data["lower"],
            upper=data["upper"],
            alpha=data.get("alpha", DEFAULT_ALPHA),
            sample_count=data["sample_count"],
            positive_count=data["positive_count"],
            negative_count=data["negative_count"],
            brier_score=data["brier_score"],
            ece_10bin=data["ece_10bin"],
            uncertainty_margin=data["uncertainty_margin"],
            conformal_lower=data.get("conformal_lower", data["lower"]),
            conformal_upper=data.get("conformal_upper", data["upper"]),
            is_fallback=bool(data.get("is_fallback", False)),
            reason=str(data.get("reason", "deserialized")),
        )


def _normalize_receipts(
    receipts: Sequence[CalibrationReceipt | tuple[float, bool | int]],
) -> list[tuple[float, int]]:
    normalized: list[tuple[float, int]] = []
    for idx, item in enumerate(receipts):
        if isinstance(item, CalibrationReceipt):
            normalized.append((item.score, int(item.outcome)))
        elif isinstance(item, tuple) and len(item) == 2:
            score_val = _validate_probability(item[0], field_name=f"receipts[{idx}][0]")
            raw_out = item[1]
            if isinstance(raw_out, bool):
                out_val = int(raw_out)
            elif isinstance(raw_out, int) and raw_out in (0, 1):
                out_val = raw_out
            else:
                raise ValueError(
                    f"receipts[{idx}][1] must be bool or 0/1, got {raw_out!r}."
                )
            normalized.append((score_val, out_val))
        else:
            raise TypeError(
                f"receipts[{idx}] must be a CalibrationReceipt or (score, outcome) tuple."
            )
    return normalized


def calibrate_band(
    organ: str,
    receipts: Sequence[CalibrationReceipt | tuple[float, bool | int]],
    *,
    alpha: float = DEFAULT_ALPHA,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_half_width: float = DEFAULT_MIN_HALF_WIDTH,
) -> ThreeOutcomeBand:
    """Calibrate an empirical 3-outcome band for ``organ`` from receipts.

    Guarantees:
    - Empty receipts return a fail-closed fallback band ``[0.0, 1.0]`` routing
      every score to ``"escalate"``.
    - Small sample sizes or high Brier/ECE error widen the ``escalate`` band
      monotonically (never collapsing to a blind ``0.5`` cutoff).
    - Conformal bounds satisfy ``lower <= conformal_lower`` and
      ``upper >= conformal_upper`` so empirical finite-sample coverage holds
      for both ``act`` (against negatives) and ``hold`` (against positives).
    """
    if not isinstance(organ, str) or not organ.strip():
        raise ValueError("organ must be a non-empty string.")
    organ_key = organ.strip()
    alpha_val = _validate_open_unit(alpha, field_name="alpha")
    min_n = _validate_nonneg_int(min_samples, field_name="min_samples", minimum=1)
    min_hw = _validate_probability(min_half_width, field_name="min_half_width")

    pairs = _normalize_receipts(receipts)
    n = len(pairs)
    if n == 0:
        return ThreeOutcomeBand(
            organ=organ_key,
            lower=DEFAULT_FALLBACK_LOWER,
            upper=DEFAULT_FALLBACK_UPPER,
            alpha=alpha_val,
            sample_count=0,
            positive_count=0,
            negative_count=0,
            brier_score=0.25,
            ece_10bin=0.0,
            uncertainty_margin=0.5,
            conformal_lower=DEFAULT_FALLBACK_LOWER,
            conformal_upper=DEFAULT_FALLBACK_UPPER,
            is_fallback=True,
            reason="empty_calibration_receipts",
        )

    scores = [s for s, _ in pairs]
    labels = [y for _, y in pairs]
    pos_scores = [s for s, y in pairs if y == 1]
    neg_scores = [s for s, y in pairs if y == 0]
    n_pos = len(pos_scores)
    n_neg = len(neg_scores)

    brier_val = float(brier_score(scores, labels))
    ece_val = float(ece_10bin(scores, labels, n_bins=10)["ece"])

    margin = _compute_uncertainty_margin(
        sample_count=n,
        alpha=alpha_val,
        brier=brier_val,
        ece=ece_val,
        min_samples=min_n,
        min_half_width=min_hw,
    )

    conf_lower = _conformal_lower_quantile(pos_scores, alpha_val)
    conf_upper = _conformal_upper_quantile(neg_scores, alpha_val)

    is_fallback = (n < min_n) or (n_pos == 0) or (n_neg == 0)

    if n_pos == 0 and n_neg > 0:
        lower = 0.0
        upper = float(_clip(conf_upper + margin, min_hw, 1.0))
        reason = "all_negative_calibration_receipts"
    elif n_neg == 0 and n_pos > 0:
        lower = float(_clip(conf_lower - margin, 0.0, 1.0 - min_hw))
        upper = 1.0
        reason = "all_positive_calibration_receipts"
    elif conf_upper >= conf_lower:
        # Overlapping conformal intervals: bracket overlap and widen by uncertainty.
        lower = float(_clip(conf_lower - margin, 0.0, 1.0))
        upper = float(_clip(conf_upper + margin, 0.0, 1.0))
        reason = "overlapping_conformal_band"
    else:
        # Cleanly separated classes: widen around the midpoint while preserving
        # conformal bounds (upper >= conf_upper and lower <= conf_lower).
        mid = 0.5 * (conf_upper + conf_lower)
        lower = float(_clip(min(conf_lower, mid - margin), 0.0, 1.0))
        upper = float(_clip(max(conf_upper, mid + margin), 0.0, 1.0))
        reason = "low_sample_widened_band" if n < min_n else "calibrated_conformal_band"

    if lower > upper:
        mid = 0.5 * (lower + upper)
        lower = mid
        upper = mid

    return ThreeOutcomeBand(
        organ=organ_key,
        lower=round(lower, 6),
        upper=round(upper, 6),
        alpha=alpha_val,
        sample_count=n,
        positive_count=n_pos,
        negative_count=n_neg,
        brier_score=round(brier_val, 6),
        ece_10bin=round(ece_val, 6),
        uncertainty_margin=round(margin, 6),
        conformal_lower=round(conf_lower, 6),
        conformal_upper=round(conf_upper, 6),
        is_fallback=is_fallback,
        reason=reason,
    )


def calibrate_band_from_outcomes(
    organ: str,
    outcomes: Sequence[CalibrationOutcome],
    *,
    persona: str | None = None,
    alpha: float = DEFAULT_ALPHA,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_half_width: float = DEFAULT_MIN_HALF_WIDTH,
) -> ThreeOutcomeBand:
    """Calibrate a pass/fail 3-outcome band from ``CalibrationOutcome`` records.

    ``CalibrationOutcome`` stores ``predicted_prob`` as defect probability and
    ``actual_defect`` as a boolean defect flag; this adapter converts them to
    pass confidence ``1.0 - predicted_prob`` and pass label ``not actual_defect``.
    """
    filtered = (
        [o for o in outcomes if o.persona == persona.strip()]
        if persona is not None
        else list(outcomes)
    )
    receipts = [
        CalibrationReceipt(
            score=1.0 - float(o.predicted_prob),
            outcome=not bool(o.actual_defect),
            organ=o.persona,
            timestamp_utc=o.timestamp_utc,
        )
        for o in filtered
    ]
    return calibrate_band(
        organ,
        receipts,
        alpha=alpha,
        min_samples=min_samples,
        min_half_width=min_half_width,
    )


def calibrate_bands_by_organ(
    receipts: Sequence[CalibrationReceipt],
    *,
    alpha: float = DEFAULT_ALPHA,
    min_samples: int = DEFAULT_MIN_SAMPLES,
    min_half_width: float = DEFAULT_MIN_HALF_WIDTH,
) -> dict[str, ThreeOutcomeBand]:
    """Group receipts by ``organ`` and calibrate an independent band for each."""
    grouped: dict[str, list[CalibrationReceipt]] = {}
    for receipt in receipts:
        if not isinstance(receipt, CalibrationReceipt):
            raise TypeError("All items must be CalibrationReceipt instances.")
        key = receipt.organ or "default"
        grouped.setdefault(key, []).append(receipt)
    return {
        organ: calibrate_band(
            organ,
            items,
            alpha=alpha,
            min_samples=min_samples,
            min_half_width=min_half_width,
        )
        for organ, items in sorted(grouped.items())
    }


def evaluate_score(
    score: float,
    band: ThreeOutcomeBand,
    *,
    evidence_ref: str | None = None,
) -> ThreeOutcomeDecision:
    """Evaluate ``score`` against ``band`` and return a ``ThreeOutcomeDecision``."""
    if not isinstance(band, ThreeOutcomeBand):
        raise TypeError("band must be a ThreeOutcomeBand instance.")
    return band.evaluate(score, evidence_ref=evidence_ref)


@dataclass(frozen=True)
class BlindThresholdFinding:
    """AST static-check finding for a blind ``0.5`` probability cutoff."""

    filename: str
    line: int
    col: int
    operator: str
    expression: str
    variable_name: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "line": self.line,
            "col": self.col,
            "operator": self.operator,
            "expression": self.expression,
            "variable_name": self.variable_name,
            "message": self.message,
        }


def _is_half_constant(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
        if isinstance(node.value, (int, float)):
            return math.isclose(float(node.value), 0.5, rel_tol=0.0, abs_tol=1e-12)
    return False


def _tokenize_identifier(name: str) -> set[str]:
    spaced = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", name)
    return {tok.lower() for tok in _TOKEN_SPLIT_RE.split(spaced) if tok}


def _extract_probability_identifier(node: ast.expr) -> str | None:
    """Return the first probability-like identifier in ``node``, if any."""
    candidates: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            candidates.append(sub.id)
        elif isinstance(sub, ast.Attribute):
            candidates.append(sub.attr)
    for ident in candidates:
        if _tokenize_identifier(ident) & _PROBABILITY_TOKENS:
            return ident
    return None


class _BlindHalfThresholdVisitor(ast.NodeVisitor):
    def __init__(self, filename: str, source: str) -> None:
        self.filename = filename
        self.source = source
        self.findings: list[BlindThresholdFinding] = []

    def visit_Compare(self, node: ast.Compare) -> None:
        left = node.left
        for op, comparator in zip(node.ops, node.comparators):
            op_symbol = _COMPARISON_OPS.get(type(op))
            if op_symbol is not None:
                matched_var: str | None = None
                if _is_half_constant(comparator):
                    matched_var = _extract_probability_identifier(left)
                elif _is_half_constant(left):
                    matched_var = _extract_probability_identifier(comparator)
                if matched_var is not None:
                    expr = ast.get_source_segment(self.source, node) or ast.unparse(node)
                    self.findings.append(
                        BlindThresholdFinding(
                            filename=self.filename,
                            line=node.lineno,
                            col=node.col_offset,
                            operator=op_symbol,
                            expression=expr,
                            variable_name=matched_var,
                            message=(
                                f"Blind binary 0.5 threshold comparison on '{matched_var}' "
                                f"({expr}); replace with a calibrated ThreeOutcomeBand."
                            ),
                        )
                    )
            left = comparator
        self.generic_visit(node)


def find_blind_half_thresholds(
    source: str,
    *,
    filename: str = "<string>",
) -> list[BlindThresholdFinding]:
    """Parse ``source`` via AST and flag blind ``0.5`` probability cutoffs.

    Pure AST inspection: comments, docstrings, string literals, calibrated band
    comparisons (e.g. ``score >= band.upper``), and unrelated math constants
    (e.g. ``timeout > 0.5``, ``radius >= 0.5``) are never flagged.
    """
    tree = ast.parse(source, filename=filename)
    visitor = _BlindHalfThresholdVisitor(filename=filename, source=source)
    visitor.visit(tree)
    return visitor.findings


def scan_file_for_blind_half_thresholds(
    path: Path | str,
) -> list[BlindThresholdFinding]:
    """Read a Python source file and return blind ``0.5`` threshold findings."""
    target = Path(path)
    source = target.read_text(encoding="utf-8")
    return find_blind_half_thresholds(source, filename=str(target))
