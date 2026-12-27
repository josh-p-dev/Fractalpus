"""Self-optimizing rubric evaluation, diagnosis, rewrite, and promotion gate.

Pure Python 3.10+ stdlib implementation with zero network calls during
default/offline execution. Reuses ``craft_advisor.lint_jev_pack`` and
``craft_advisor.JEV_1_16_MODEL`` as the single source of truth.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from .craft_advisor import (
    JEV_1_16_MODEL,
    _max_score_from_qspec,
    lint_jev_pack,
)

DEFAULT_JEV_MODEL: str = JEV_1_16_MODEL
PRODUCER_ID: str = "fractalpus.jev_cells.rubric_self_optimizer"
DEFAULT_E_VALUE_BETTING_LAMBDAS: tuple[float, ...] = (
    0.05,
    0.1,
    0.2,
    0.35,
    0.5,
    0.75,
    0.9,
)

_NEGATION_REWRITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bcannot\s+fail\s+to\b", re.IGNORECASE), "must"),
    (re.compile(r"\bfails?(?:ed)?\s+to\s+not\b", re.IGNORECASE), "does"),
    (re.compile(r"\bwithout\s+failing\s+to\b", re.IGNORECASE), "while ensuring to"),
    (re.compile(r"\bnever\s+not\b", re.IGNORECASE), "always"),
    (re.compile(r"\bnot\s+missing\b", re.IGNORECASE), "present"),
    (re.compile(r"\bnot\s+absent\b", re.IGNORECASE), "present"),
    (re.compile(r"\bnot\s+invalid\b", re.IGNORECASE), "valid"),
    (re.compile(r"\bnot\s+false\b", re.IGNORECASE), "true"),
    (re.compile(r"\bnot\s+unlikely\b", re.IGNORECASE), "likely"),
    (re.compile(r"\bnot\s+incomplete\b", re.IGNORECASE), "complete"),
    (re.compile(r"\bnot\s+incorrect\b", re.IGNORECASE), "correct"),
    (re.compile(r"\bnot\s+inactive\b", re.IGNORECASE), "active"),
)

_COMPOUND_SPLIT_RE = re.compile(
    r"(?:\s*;\s*"
    r"|\s+in\s+addition\b,?\s*"
    r"|\s+as\s+well\s+as\s+whether\b\s*"
    r"|\s+(?:and|or)\s+(?:is|does|has|have|are|was|were|can|could|will|would|should|whether|also)\b\s*)",
    re.IGNORECASE,
)

_VAGUE_REWRITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\buse\s+your\s+judgment\b", re.IGNORECASE), "cite explicit evidence in the state"),
    (re.compile(r"\bread\s+between\s+the\s+lines\b", re.IGNORECASE), "use only explicitly stated facts"),
    (re.compile(r"\boverall\s+impression\b", re.IGNORECASE), "explicit observed criteria"),
    (re.compile(r"\bspirit\s+of\b", re.IGNORECASE), "explicit text of"),
    (re.compile(r"\bcommon\s+sense\b", re.IGNORECASE), "documented rules"),
    (re.compile(r"\bimplicit(?:ly)?\b", re.IGNORECASE), "explicitly"),
    (re.compile(r"\bunstated\b", re.IGNORECASE), "explicitly stated"),
    (re.compile(r"\blooks?\s+good\b", re.IGNORECASE), "meets all specified criteria"),
    (re.compile(r"\bseems?\s+fine\b", re.IGNORECASE), "meets all specified criteria"),
    (re.compile(r"\bfeels?\s+right\b", re.IGNORECASE), "matches explicit evidence"),
    (re.compile(r"\bgood\s+enough\b", re.IGNORECASE), "satisfies the required threshold"),
    (re.compile(r"\bwell[\s-]+written\b", re.IGNORECASE), "grammatically clear and complete"),
    (re.compile(r"\bappropriate\s+enough\b", re.IGNORECASE), "compliant with the stated policy"),
    (re.compile(r"\breasonable\s+enough\b", re.IGNORECASE), "within the stated bounds"),
    (re.compile(r"\bvibes?\b", re.IGNORECASE), "explicit observable cues"),
)

_FILLER_REWRITES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bplease\s+", re.IGNORECASE), ""),
    (re.compile(r"\bcarefully\s+", re.IGNORECASE), ""),
    (re.compile(r"\bin\s+order\s+to\b", re.IGNORECASE), "to"),
    (re.compile(r"\bit\s+is\s+important\s+(?:that|to)\s+", re.IGNORECASE), ""),
    (re.compile(r"\bmake\s+sure\s+(?:that|to)\s+", re.IGNORECASE), ""),
    (re.compile(r"\s{2,}"), " "),
)

_INVERTED_TRUE_PREFIX_RE = re.compile(
    r"^\s*(?:no\b|not\b|false\b|absent\b|missing\b|none\b)",
    re.IGNORECASE,
)


@dataclass
class RubricSpec:
    """Declarative specification for a single Jev rubric question."""

    rubric_id: str
    version: str
    wire_type: str
    instructions: str
    criteria: dict[str, Any] | str | None = None
    options: tuple[str, ...] = ()
    model: str = DEFAULT_JEV_MODEL
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_jev_pack(self) -> dict[str, Any]:
        """Serialize this rubric into a Jev pack mapping for linting/evaluation."""
        question: dict[str, Any] = {
            "id": self.rubric_id,
            "type": self.wire_type,
            "wire_type": self.wire_type,
            "instructions": self.instructions,
        }
        if self.criteria is not None:
            question["criteria"] = copy.deepcopy(self.criteria)
        if self.options:
            question["options"] = list(self.options)
        if self.metadata.get("permuted") or self.metadata.get("order_invariant"):
            question["permuted"] = True
        return {
            "model": self.model,
            "questions": {self.rubric_id: question},
            "metadata": {
                "rubric_id": self.rubric_id,
                "version": self.version,
                **copy.deepcopy(self.metadata),
            },
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "rubric_id": self.rubric_id,
            "version": self.version,
            "wire_type": self.wire_type,
            "instructions": self.instructions,
            "criteria": copy.deepcopy(self.criteria),
            "options": list(self.options),
            "model": self.model,
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RubricSpec:
        """Deserialize from a dictionary produced by ``to_dict``."""
        raw_options = data.get("options") or ()
        return cls(
            rubric_id=str(data["rubric_id"]),
            version=str(data["version"]),
            wire_type=str(data["wire_type"]),
            instructions=str(data["instructions"]),
            criteria=copy.deepcopy(data.get("criteria")),
            options=tuple(str(item) for item in raw_options),
            model=str(data.get("model") or DEFAULT_JEV_MODEL),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass
class RubricObservation:
    """Single prediction/outcome observation for a rubric evaluation."""

    obs_id: str
    rubric_id: str
    rubric_version: str
    wire_type: str
    prediction: Any
    outcome: Any
    latency_ms: float = 0.0
    input_tokens: int = 0
    outcome_source: str = "ci"
    split: str = "train"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class RubricMetrics:
    """Calibration, discrimination, and efficiency metrics for a rubric."""

    rubric_id: str
    rubric_version: str
    count: int
    brier_score: float
    log_loss: float
    ece: float
    accuracy: float
    f1: float
    pearson_r: float | None
    spearman_r: float | None
    base_rate_brier: float
    mean_input_tokens: float
    p50_latency_ms: float
    within_latency_target: bool
    bins: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "rubric_id": self.rubric_id,
            "rubric_version": self.rubric_version,
            "count": self.count,
            "brier_score": self.brier_score,
            "log_loss": self.log_loss,
            "ece": self.ece,
            "accuracy": self.accuracy,
            "f1": self.f1,
            "pearson_r": self.pearson_r,
            "spearman_r": self.spearman_r,
            "base_rate_brier": self.base_rate_brier,
            "mean_input_tokens": self.mean_input_tokens,
            "p50_latency_ms": self.p50_latency_ms,
            "within_latency_target": self.within_latency_target,
            "bins": copy.deepcopy(self.bins),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RubricMetrics:
        """Deserialize from a dictionary produced by ``to_dict``."""
        return cls(
            rubric_id=str(data["rubric_id"]),
            rubric_version=str(data["rubric_version"]),
            count=int(data["count"]),
            brier_score=float(data["brier_score"]),
            log_loss=float(data["log_loss"]),
            ece=float(data["ece"]),
            accuracy=float(data["accuracy"]),
            f1=float(data["f1"]),
            pearson_r=None if data.get("pearson_r") is None else float(data["pearson_r"]),
            spearman_r=None if data.get("spearman_r") is None else float(data["spearman_r"]),
            base_rate_brier=float(data["base_rate_brier"]),
            mean_input_tokens=float(data["mean_input_tokens"]),
            p50_latency_ms=float(data["p50_latency_ms"]),
            within_latency_target=bool(data["within_latency_target"]),
            bins=[dict(b) for b in (data.get("bins") or [])],
        )


@dataclass
class JaggednessDiagnosis:
    """Diagnostic summary combining empirical calibration and static pack linting."""

    rubric_id: str
    rubric_version: str
    is_anti_correlated: bool
    is_miscalibrated: bool
    is_jagged: bool
    reasons: list[str]
    lint_findings: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "rubric_id": self.rubric_id,
            "rubric_version": self.rubric_version,
            "is_anti_correlated": self.is_anti_correlated,
            "is_miscalibrated": self.is_miscalibrated,
            "is_jagged": self.is_jagged,
            "reasons": list(self.reasons),
            "lint_findings": copy.deepcopy(self.lint_findings),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> JaggednessDiagnosis:
        """Deserialize from a dictionary produced by ``to_dict``."""
        return cls(
            rubric_id=str(data["rubric_id"]),
            rubric_version=str(data["rubric_version"]),
            is_anti_correlated=bool(data["is_anti_correlated"]),
            is_miscalibrated=bool(data["is_miscalibrated"]),
            is_jagged=bool(data["is_jagged"]),
            reasons=[str(r) for r in (data.get("reasons") or [])],
            lint_findings=[dict(f) for f in (data.get("lint_findings") or [])],
        )


@dataclass
class RubricPromotionVerdict:
    """Fail-closed held-out promotion gate verdict with bus decision contracts."""

    candidate_id: str
    candidate_version: str
    incumbent_id: str
    incumbent_version: str
    promoted: bool
    heldout_count: int
    incumbent_heldout_brier: float | None
    candidate_heldout_brier: float | None
    heldout_brier_delta: float
    e_value: float
    e_value_threshold: float
    reasons: list[str]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]


@dataclass
class ParetoEntry:
    """Entry stored in a ``ParetoArchive``."""

    rubric_spec: RubricSpec
    metrics: RubricMetrics
    diagnosis: JaggednessDiagnosis

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-compatible dictionary."""
        return {
            "rubric_spec": self.rubric_spec.to_dict(),
            "metrics": self.metrics.to_dict(),
            "diagnosis": self.diagnosis.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParetoEntry:
        """Deserialize from a dictionary produced by ``to_dict``."""
        return cls(
            rubric_spec=RubricSpec.from_dict(data["rubric_spec"]),
            metrics=RubricMetrics.from_dict(data["metrics"]),
            diagnosis=JaggednessDiagnosis.from_dict(data["diagnosis"]),
        )


def _require_finite_float(
    value: Any,
    name: str,
    *,
    allow_bool: bool = False,
) -> float:
    if isinstance(value, bool):
        if not allow_bool:
            raise ValueError(f"{name} must be a real number, not bool")
        fval = 1.0 if value else 0.0
    elif isinstance(value, (int, float)):
        try:
            fval = float(value)
        except OverflowError as exc:
            raise ValueError(f"{name} overflows float range") from exc
    else:
        raise ValueError(f"{name} must be a real number, got {type(value).__name__}")
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return fval


def _validate_unit_prob(
    value: Any,
    name: str,
    *,
    allow_bool: bool = False,
) -> float:
    fval = _require_finite_float(value, name, allow_bool=allow_bool)
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {fval}")
    return fval


def _validate_choice_prob_dict(
    probs: Any,
    name: str,
) -> dict[str, float]:
    if not isinstance(probs, Mapping):
        raise ValueError(f"{name} must be a probability mapping, got {type(probs).__name__}")
    if not probs:
        raise ValueError(f"{name} must be a non-empty probability mapping")
    cleaned: dict[str, float] = {}
    for k, v in probs.items():
        cleaned[str(k)] = _validate_unit_prob(v, f"{name}[{k!r}]", allow_bool=False)
    total_mass = sum(cleaned.values())
    if not math.isfinite(total_mass) or abs(total_mass - 1.0) > 1e-3:
        raise ValueError(
            f"{name} probability mass must sum to 1.0 (+/- 1e-3), got {total_mass}"
        )
    return cleaned


def brier_score_binary(probs: Sequence[float], outcomes: Sequence[float]) -> float:
    """Compute mean binary Brier score in ``[0.0, 1.0]``."""
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have equal length")
    if not probs:
        raise ValueError("probs and outcomes must be non-empty")
    total = 0.0
    for idx, (p_raw, y_raw) in enumerate(zip(probs, outcomes)):
        p = _validate_unit_prob(p_raw, f"probs[{idx}]", allow_bool=False)
        y = _validate_unit_prob(y_raw, f"outcomes[{idx}]", allow_bool=True)
        diff = p - y
        total += diff * diff
    return total / len(probs)


def brier_score_multiclass(
    prob_dicts: Sequence[Mapping[str, float]],
    outcomes: Sequence[str],
    classes: Sequence[str] | None = None,
) -> float:
    """Compute mean multiclass Brier score in ``[0.0, 2.0]``."""
    if len(prob_dicts) != len(outcomes):
        raise ValueError("prob_dicts and outcomes must have equal length")
    if not prob_dicts:
        raise ValueError("prob_dicts and outcomes must be non-empty")
    validated_dicts = [
        _validate_choice_prob_dict(probs_raw, f"prob_dicts[{idx}]")
        for idx, probs_raw in enumerate(prob_dicts)
    ]
    if classes is None:
        label_set: set[str] = {str(y) for y in outcomes}
        for d in validated_dicts:
            label_set.update(d.keys())
        class_list = sorted(label_set)
    else:
        class_list = [str(c) for c in classes]
    if not class_list:
        raise ValueError("classes must be non-empty")

    total = 0.0
    for probs, y_raw in zip(validated_dicts, outcomes):
        y = str(y_raw)
        sample_loss = 0.0
        for cls_name in class_list:
            p = probs.get(cls_name, 0.0)
            target = 1.0 if cls_name == y else 0.0
            diff = p - target
            sample_loss += diff * diff
        total += sample_loss
    return total / len(validated_dicts)


def log_loss_binary(
    probs: Sequence[float],
    outcomes: Sequence[float],
    eps: float = 1e-15,
) -> float:
    """Compute mean binary cross-entropy log loss."""
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have equal length")
    if not probs:
        raise ValueError("probs and outcomes must be non-empty")
    if not (0.0 < eps < 0.5):
        raise ValueError("eps must satisfy 0.0 < eps < 0.5")
    total = 0.0
    for idx, (p_raw, y_raw) in enumerate(zip(probs, outcomes)):
        p = min(max(_validate_unit_prob(p_raw, f"probs[{idx}]", allow_bool=False), eps), 1.0 - eps)
        y = _validate_unit_prob(y_raw, f"outcomes[{idx}]", allow_bool=True)
        total += -(y * math.log(p) + (1.0 - y) * math.log(1.0 - p))
    return total / len(probs)


def log_loss_multiclass(
    prob_dicts: Sequence[Mapping[str, float]],
    outcomes: Sequence[str],
    eps: float = 1e-15,
) -> float:
    """Compute mean multiclass negative log-likelihood."""
    if len(prob_dicts) != len(outcomes):
        raise ValueError("prob_dicts and outcomes must have equal length")
    if not prob_dicts:
        raise ValueError("prob_dicts and outcomes must be non-empty")
    if not (0.0 < eps < 0.5):
        raise ValueError("eps must satisfy 0.0 < eps < 0.5")
    total = 0.0
    for idx, (probs_raw, y_raw) in enumerate(zip(prob_dicts, outcomes)):
        probs = _validate_choice_prob_dict(probs_raw, f"prob_dicts[{idx}]")
        y = str(y_raw)
        p_raw = probs.get(y, 0.0)
        p = min(max(p_raw, eps), 1.0 - eps)
        total += -math.log(p)
    return total / len(prob_dicts)


def _compute_calibration_bins(
    confidences: Sequence[float],
    correctness: Sequence[float],
    num_bins: int = 10,
) -> tuple[float, list[dict[str, Any]]]:
    if len(confidences) != len(correctness):
        raise ValueError("confidences and correctness must have equal length")
    if num_bins < 1:
        raise ValueError("num_bins must be >= 1")
    bins_data: list[list[tuple[float, float]]] = [[] for _ in range(num_bins)]
    n = len(confidences)
    for idx, (c_raw, y_raw) in enumerate(zip(confidences, correctness)):
        c = _validate_unit_prob(c_raw, f"confidences[{idx}]")
        y = _validate_unit_prob(y_raw, f"correctness[{idx}]")
        bin_idx = min(int(c * num_bins), num_bins - 1)
        bins_data[bin_idx].append((c, y))

    ece = 0.0
    summary_bins: list[dict[str, Any]] = []
    for bin_idx, items in enumerate(bins_data):
        lo = bin_idx / num_bins
        hi = (bin_idx + 1) / num_bins
        count = len(items)
        if count > 0:
            mean_conf = sum(c for c, _ in items) / count
            mean_acc = sum(y for _, y in items) / count
            gap = abs(mean_acc - mean_conf)
            ece += (count / n) * gap
        else:
            mean_conf = 0.0
            mean_acc = 0.0
            gap = 0.0
        summary_bins.append({
            "bin_index": bin_idx,
            "lower": round(lo, 6),
            "upper": round(hi, 6),
            "count": count,
            "mean_confidence": round(mean_conf, 6),
            "mean_accuracy": round(mean_acc, 6),
            "gap": round(gap, 6),
        })
    return ece, summary_bins


def expected_calibration_error(
    confidences: Sequence[float],
    correctness: Sequence[float],
    num_bins: int = 10,
) -> float:
    """Compute equal-width Expected Calibration Error (ECE)."""
    if not confidences and not correctness:
        return 0.0
    ece, _ = _compute_calibration_bins(confidences, correctness, num_bins=num_bins)
    return ece


def compute_f1_accuracy(
    probs: Sequence[float],
    outcomes: Sequence[float],
    threshold: float = 0.5,
) -> tuple[float, float]:
    """Compute binary ``(f1, accuracy)`` at the given probability threshold."""
    if len(probs) != len(outcomes):
        raise ValueError("probs and outcomes must have equal length")
    if not probs:
        return 0.0, 0.0
    tp = fp = tn = fn = 0
    for idx, (p_raw, y_raw) in enumerate(zip(probs, outcomes)):
        p = _validate_unit_prob(p_raw, f"probs[{idx}]")
        y = _validate_unit_prob(y_raw, f"outcomes[{idx}]")
        pred_pos = p >= threshold
        true_pos = y >= 0.5
        if pred_pos and true_pos:
            tp += 1
        elif pred_pos and not true_pos:
            fp += 1
        elif not pred_pos and true_pos:
            fn += 1
        else:
            tn += 1
    accuracy = (tp + tn) / len(probs)
    denom = 2 * tp + fp + fn
    f1 = (2.0 * tp / denom) if denom > 0 else 0.0
    return f1, accuracy


def pearson_correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Compute Pearson correlation coefficient, or ``None`` if undefined."""
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have equal length")
    n = len(xs)
    if n < 2:
        return None
    x_vals = [_require_finite_float(v, f"xs[{i}]") for i, v in enumerate(xs)]
    y_vals = [_require_finite_float(v, f"ys[{i}]") for i, v in enumerate(ys)]
    mean_x = sum(x_vals) / n
    mean_y = sum(y_vals) / n
    cov = sum((x - mean_x) * (y - mean_y) for x, y in zip(x_vals, y_vals))
    var_x = sum((x - mean_x) ** 2 for x in x_vals)
    var_y = sum((y - mean_y) ** 2 for y in y_vals)
    if var_x <= 0.0 or var_y <= 0.0:
        return None
    r = cov / math.sqrt(var_x * var_y)
    return max(-1.0, min(1.0, r))


def _average_ranks(values: Sequence[float]) -> list[float]:
    indexed = sorted(enumerate(values), key=lambda pair: pair[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def spearman_correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Compute Spearman rank correlation with average tie handling."""
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have equal length")
    if len(xs) < 2:
        return None
    x_vals = [_require_finite_float(v, f"xs[{i}]") for i, v in enumerate(xs)]
    y_vals = [_require_finite_float(v, f"ys[{i}]") for i, v in enumerate(ys)]
    return pearson_correlation(_average_ranks(x_vals), _average_ranks(y_vals))


def compute_log_e_value_brier_diff(
    incumbent_briers: Sequence[float],
    candidate_briers: Sequence[float],
    *,
    is_multiclass: bool = False,
) -> float:
    """Compute ``log(e_value)`` for the mixture-betting e-value under ``H0``.

    Sequential validity requires conditionally nonpositive expected gains
    ``E[d_i | F_{i-1}] <= 0`` over unique precommitted evidence units
    ``d_i = (incumbent_i - candidate_i) / scale`` bounded in ``[-1, 1]``
    (``scale=2.0`` for multiclass Brier in ``[0, 2]``, ``1.0`` for binary
    Brier in ``[0, 1]``). Duplicate ``obs_id`` rows are rejected by
    ``evaluate_promotion_gate``.
    """
    if len(incumbent_briers) != len(candidate_briers):
        raise ValueError("incumbent_briers and candidate_briers must have equal length")
    if not incumbent_briers:
        return 0.0

    scale = 2.0 if is_multiclass else 1.0
    diffs: list[float] = []
    for idx, (inc_raw, cand_raw) in enumerate(zip(incumbent_briers, candidate_briers)):
        inc_v = _require_finite_float(inc_raw, f"incumbent_briers[{idx}]")
        cand_v = _require_finite_float(cand_raw, f"candidate_briers[{idx}]")
        d = (inc_v - cand_v) / scale
        diffs.append(max(-1.0, min(1.0, d)))

    log_wealths: list[float] = []
    for lam in DEFAULT_E_VALUE_BETTING_LAMBDAS:
        log_w = sum(math.log(1.0 + lam * d) for d in diffs)
        log_wealths.append(log_w)

    max_lw = max(log_wealths)
    return (
        max_lw
        + math.log(sum(math.exp(lw - max_lw) for lw in log_wealths))
        - math.log(len(log_wealths))
    )


def compute_e_value_brier_diff(
    incumbent_briers: Sequence[float],
    candidate_briers: Sequence[float],
    *,
    is_multiclass: bool = False,
) -> float:
    """Compute a valid sequential mixture-betting e-value under ``H0: E[d] <= 0``.

    Returns a JSON-safe finite float clamped at ``exp(709.0)`` on extreme
    evidence; callers comparing against large thresholds should use
    ``compute_log_e_value_brier_diff``.
    """
    log_e = compute_log_e_value_brier_diff(
        incumbent_briers,
        candidate_briers,
        is_multiclass=is_multiclass,
    )
    return math.exp(min(log_e, 709.0))


def _load_outcomes_index(
    outcomes_path: str | Path,
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    by_obs: dict[str, Mapping[str, Any]] = {}
    by_call: dict[str, Mapping[str, Any]] = {}
    by_digest: dict[str, Mapping[str, Any]] = {}
    path = Path(outcomes_path)
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(rec, Mapping):
                continue
            if rec.get("obs_id") is not None:
                by_obs[str(rec["obs_id"])] = rec
            if rec.get("call_id") is not None:
                by_call[str(rec["call_id"])] = rec
            if rec.get("state_digest") is not None:
                by_digest[str(rec["state_digest"])] = rec
    return by_obs, by_call, by_digest


def load_observations_jsonl(
    path: str | Path,
    *,
    outcomes_path: str | Path | None = None,
) -> tuple[list[RubricObservation], int]:
    """Load rubric observations from JSONL, safely skipping corrupt lines.

    When ``outcomes_path`` is provided, joins receipt/prediction records with
    outcome records by ``obs_id``, ``call_id``, or ``state_digest``.
    Returns ``(observations, skipped_count)``.
    """
    by_obs: dict[str, Mapping[str, Any]] = {}
    by_call: dict[str, Mapping[str, Any]] = {}
    by_digest: dict[str, Mapping[str, Any]] = {}
    if outcomes_path is not None:
        by_obs, by_call, by_digest = _load_outcomes_index(outcomes_path)

    observations: list[RubricObservation] = []
    skipped = 0
    file_path = Path(path)

    with file_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                skipped += 1
                continue
            if not isinstance(rec, Mapping):
                skipped += 1
                continue

            obs_id_raw = rec.get("obs_id") or rec.get("call_id") or rec.get("state_digest")
            if obs_id_raw is None:
                skipped += 1
                continue
            obs_id = str(obs_id_raw)

            matched_outcome: Mapping[str, Any] | None = None
            if outcomes_path is not None:
                if rec.get("obs_id") is not None and str(rec["obs_id"]) in by_obs:
                    matched_outcome = by_obs[str(rec["obs_id"])]
                elif rec.get("call_id") is not None and str(rec["call_id"]) in by_call:
                    matched_outcome = by_call[str(rec["call_id"])]
                elif rec.get("state_digest") is not None and str(rec["state_digest"]) in by_digest:
                    matched_outcome = by_digest[str(rec["state_digest"])]

            outcome = (
                matched_outcome["outcome"]
                if matched_outcome is not None and "outcome" in matched_outcome
                else rec.get("outcome")
            )
            if outcome is None:
                skipped += 1
                continue

            if "prediction" in rec:
                prediction = rec["prediction"]
            elif "probability" in rec:
                prediction = rec["probability"]
            elif "answer" in rec:
                prediction = rec["answer"]
            else:
                skipped += 1
                continue

            rubric_id = str(rec.get("rubric_id") or rec.get("judgment_key") or "unknown")
            rubric_version = str(rec.get("rubric_version") or "v0")
            wire_type = str(rec.get("wire_type") or "noul").lower()
            outcome_source = str(
                (matched_outcome.get("outcome_source") if matched_outcome else None)
                or rec.get("outcome_source")
                or "ci"
            )

            # Reject split conflicts between receipt and outcome records to prevent holdout leakage.
            rec_split_raw = rec.get("split")
            out_split_raw = matched_outcome.get("split") if matched_outcome is not None else None
            rec_split = str(rec_split_raw).strip().lower() if rec_split_raw is not None and str(rec_split_raw).strip() else None
            out_split = str(out_split_raw).strip().lower() if out_split_raw is not None and str(out_split_raw).strip() else None
            if rec_split is not None and out_split is not None and rec_split != out_split:
                skipped += 1
                continue
            split = out_split or rec_split or "train"

            raw_latency = rec.get("latency_ms", 0.0)
            raw_tokens = rec.get("input_tokens", 0)
            raw_meta = rec.get("metadata")
            try:
                latency_ms = _require_finite_float(0.0 if raw_latency is None else raw_latency, "latency_ms")
                if latency_ms < 0.0:
                    raise ValueError("latency_ms must be >= 0")
                if raw_tokens is None:
                    input_tokens = 0
                elif isinstance(raw_tokens, bool) or not isinstance(raw_tokens, int):
                    raise ValueError("input_tokens must be an int")
                else:
                    input_tokens = raw_tokens
                if input_tokens < 0:
                    raise ValueError("input_tokens must be >= 0")
                _require_finite_float(input_tokens, "input_tokens")
                if raw_meta is not None and not isinstance(raw_meta, Mapping):
                    raise ValueError("metadata must be a mapping")
                if wire_type == "choice":
                    _coerce_choice_probs(prediction)
                else:
                    pred_val = prediction
                    if isinstance(pred_val, Mapping):
                        for key in ("probability", "noul", "score", "expected_score"):
                            if key in pred_val:
                                pred_val = pred_val[key]
                                break
                    _require_finite_float(pred_val, "prediction", allow_bool=False)
                    if wire_type == "noul":
                        _validate_unit_prob(pred_val, "prediction", allow_bool=False)
                        _validate_unit_prob(outcome, "outcome", allow_bool=True)
            except (TypeError, ValueError, OverflowError):
                skipped += 1
                continue

            meta = dict(raw_meta or {})
            for extra_key in ("call_id", "state_digest", "requested_model", "answered_model"):
                if extra_key in rec and extra_key not in meta:
                    meta[extra_key] = rec[extra_key]

            observations.append(
                RubricObservation(
                    obs_id=obs_id,
                    rubric_id=rubric_id,
                    rubric_version=rubric_version,
                    wire_type=wire_type,
                    prediction=prediction,
                    outcome=outcome,
                    latency_ms=latency_ms,
                    input_tokens=input_tokens,
                    outcome_source=outcome_source,
                    split=split,
                    metadata=meta,
                )
            )

    return observations, skipped


def _normalize_scalar(
    value: Any,
    max_score: float | None,
    name: str,
    *,
    allow_bool: bool = False,
) -> float:
    fval = _require_finite_float(value, name, allow_bool=allow_bool)
    if max_score is not None and max_score > 1.0:
        if fval < 0.0 or fval > max_score:
            raise ValueError(f"{name} must be in [0.0, {max_score}], got {fval}")
        return fval / max_score
    if fval < 0.0 or fval > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {fval}")
    return fval


def _coerce_choice_probs(pred: Any) -> dict[str, float]:
    if pred is None or not isinstance(pred, Mapping):
        raise ValueError("choice prediction must be a probability mapping")
    if "probabilities" in pred:
        probs_node = pred["probabilities"]
        if not isinstance(probs_node, Mapping):
            raise ValueError("choice prediction 'probabilities' must be a mapping")
        return _validate_choice_prob_dict(probs_node, "prediction.probabilities")
    return _validate_choice_prob_dict(pred, "prediction")


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def evaluate_rubric(
    spec: RubricSpec,
    observations: Sequence[RubricObservation],
    *,
    num_bins: int = 10,
    latency_target_ms: float = 150.0,
) -> RubricMetrics:
    """Evaluate a ``RubricSpec`` across ``observations`` (noul, score, or choice)."""
    if not observations:
        raise ValueError("observations must be non-empty")

    wire = spec.wire_type.strip().lower()
    latencies = [_require_finite_float(obs.latency_ms, "latency_ms") for obs in observations]
    tokens = [int(obs.input_tokens) for obs in observations]
    mean_input_tokens = sum(tokens) / len(tokens)
    p50_latency_ms = _median(latencies)
    within_latency_target = p50_latency_ms <= latency_target_ms

    if wire == "choice":
        prob_dicts = [_coerce_choice_probs(obs.prediction) for obs in observations]
        outcomes_str = [str(obs.outcome) for obs in observations]
        classes = _collect_choice_classes(spec, observations)

        brier = brier_score_multiclass(prob_dicts, outcomes_str, classes=classes)
        ll = log_loss_multiclass(prob_dicts, outcomes_str)

        confs: list[float] = []
        correct: list[float] = []
        preds_top: list[str] = []
        true_class_probs: list[float] = []
        for probs, y in zip(prob_dicts, outcomes_str):
            if probs:
                top_label, top_prob = max(probs.items(), key=lambda kv: (kv[1], kv[0]))
            else:
                top_label, top_prob = "", 0.0
            preds_top.append(top_label)
            confs.append(max(0.0, min(1.0, float(top_prob))))
            correct.append(1.0 if top_label == y else 0.0)
            true_class_probs.append(max(0.0, min(1.0, float(probs.get(y, 0.0)))))

        ece, bins = _compute_calibration_bins(confs, correct, num_bins=num_bins)
        accuracy = sum(correct) / len(correct)

        per_class_f1: list[float] = []
        for cls_name in classes:
            tp = sum(1 for p, y in zip(preds_top, outcomes_str) if p == cls_name and y == cls_name)
            fp = sum(1 for p, y in zip(preds_top, outcomes_str) if p == cls_name and y != cls_name)
            fn = sum(1 for p, y in zip(preds_top, outcomes_str) if p != cls_name and y == cls_name)
            denom = 2 * tp + fp + fn
            per_class_f1.append((2.0 * tp / denom) if denom > 0 else 0.0)
        f1 = sum(per_class_f1) / len(per_class_f1) if per_class_f1 else 0.0

        pearson_r = pearson_correlation(true_class_probs, correct)
        spearman_r = spearman_correlation(true_class_probs, correct)

        counts: dict[str, int] = {c: 0 for c in classes}
        for y in outcomes_str:
            counts[y] = counts.get(y, 0) + 1
        base_dist = {c: counts[c] / len(outcomes_str) for c in classes}
        base_rate_brier = brier_score_multiclass(
            [base_dist] * len(outcomes_str),
            outcomes_str,
            classes=classes,
        )
    else:
        qspec = spec.to_jev_pack()["questions"][spec.rubric_id]
        max_score = _max_score_from_qspec(qspec) if wire == "score" else None
        probs: list[float] = []
        outcomes: list[float] = []
        for idx, obs in enumerate(observations):
            pred_raw = obs.prediction
            if isinstance(pred_raw, Mapping):
                if "probability" in pred_raw:
                    pred_raw = pred_raw["probability"]
                elif "noul" in pred_raw:
                    pred_raw = pred_raw["noul"]
                elif "score" in pred_raw:
                    pred_raw = pred_raw["score"]
                elif "expected_score" in pred_raw:
                    pred_raw = pred_raw["expected_score"]
            p = _normalize_scalar(pred_raw, max_score, f"prediction[{idx}]", allow_bool=False)
            y = _normalize_scalar(obs.outcome, max_score, f"outcome[{idx}]", allow_bool=(wire != "score"))
            probs.append(p)
            outcomes.append(y)

        brier = brier_score_binary(probs, outcomes)
        ll = log_loss_binary(probs, outcomes)
        ece, bins = _compute_calibration_bins(probs, outcomes, num_bins=num_bins)
        f1, accuracy = compute_f1_accuracy(probs, outcomes)
        pearson_r = pearson_correlation(probs, outcomes)
        spearman_r = spearman_correlation(probs, outcomes)
        base_rate = sum(outcomes) / len(outcomes)
        base_rate_brier = brier_score_binary([base_rate] * len(outcomes), outcomes)

    return RubricMetrics(
        rubric_id=spec.rubric_id,
        rubric_version=spec.version,
        count=len(observations),
        brier_score=brier,
        log_loss=ll,
        ece=ece,
        accuracy=accuracy,
        f1=f1,
        pearson_r=pearson_r,
        spearman_r=spearman_r,
        base_rate_brier=base_rate_brier,
        mean_input_tokens=mean_input_tokens,
        p50_latency_ms=p50_latency_ms,
        within_latency_target=within_latency_target,
        bins=bins,
    )


def diagnose_rubric(
    spec: RubricSpec,
    metrics: RubricMetrics,
    *,
    ece_threshold: float = 0.15,
) -> JaggednessDiagnosis:
    """Diagnose anti-correlation, miscalibration, and static jaggedness."""
    reasons: list[str] = []
    anti_correlated = False

    if metrics.pearson_r is not None and metrics.pearson_r < 0.0:
        anti_correlated = True
        reasons.append(f"negative pearson_r={metrics.pearson_r:.4f}")
    if metrics.spearman_r is not None and metrics.spearman_r < 0.0:
        anti_correlated = True
        reasons.append(f"negative spearman_r={metrics.spearman_r:.4f}")
    if metrics.brier_score > metrics.base_rate_brier:
        anti_correlated = True
        reasons.append(
            f"brier_score ({metrics.brier_score:.4f}) exceeds base_rate_brier ({metrics.base_rate_brier:.4f})"
        )
    if spec.wire_type.strip().lower() == "noul" and metrics.brier_score > 0.25:
        anti_correlated = True
        reasons.append(f"binary noul brier_score ({metrics.brier_score:.4f}) exceeds 0.25 coin-flip")

    is_miscalibrated = metrics.ece > ece_threshold
    if is_miscalibrated:
        reasons.append(f"ece ({metrics.ece:.4f}) exceeds threshold ({ece_threshold:.4f})")

    lint_result = lint_jev_pack(spec.to_jev_pack())
    lint_findings = list(lint_result.get("findings") or [])
    is_jagged = not bool(lint_result.get("ok", True))
    if is_jagged:
        codes = sorted({str(f.get("code") or "lint_issue") for f in lint_findings if f.get("severity") in ("error", "warning")})
        reasons.append(f"lint flagged jaggedness: {', '.join(codes)}")

    return JaggednessDiagnosis(
        rubric_id=spec.rubric_id,
        rubric_version=spec.version,
        is_anti_correlated=anti_correlated,
        is_miscalibrated=is_miscalibrated,
        is_jagged=is_jagged,
        reasons=reasons,
        lint_findings=lint_findings,
    )


def _apply_rewrites(text: str, rules: Sequence[tuple[re.Pattern[str], str]]) -> str:
    out = text
    for pattern, repl in rules:
        out = pattern.sub(repl, out)
    return re.sub(r"\s{2,}", " ", out).strip()


def _split_compound_instruction(text: str) -> str:
    """Decompose compound instructions into explicit numbered checks without dropping clauses."""
    stripped = text.strip()
    if stripped.count("?") >= 2:
        clauses = [c.strip().rstrip("?") for c in stripped.split("?") if c.strip()]
        if len(clauses) >= 2:
            numbered = "; ".join(f"({i}) {c}?" for i, c in enumerate(clauses, start=1))
            return f"Verify ALL required conditions independently: {numbered}"
    parts = [p.strip().rstrip(",;:") for p in _COMPOUND_SPLIT_RE.split(stripped) if p.strip()]
    if len(parts) >= 2:
        numbered = "; ".join(f"({i}) {c}" for i, c in enumerate(parts, start=1))
        suffix = "?" if stripped.endswith("?") and not numbered.endswith("?") else ""
        return f"Verify ALL required conditions independently: {numbered}{suffix}"
    return stripped


def _normalize_criteria_text(
    criteria: dict[str, Any] | str | None,
    rules: Sequence[tuple[re.Pattern[str], str]],
) -> dict[str, Any] | str | None:
    if criteria is None:
        return None
    if isinstance(criteria, str):
        return _apply_rewrites(criteria, rules)
    updated: dict[str, Any] = {}
    for k, v in criteria.items():
        updated[k] = _apply_rewrites(v, rules) if isinstance(v, str) else copy.deepcopy(v)
    return updated


def propose_non_jagged_variants(
    spec: RubricSpec,
    *,
    llm_rewriter: Callable[[RubricSpec, JaggednessDiagnosis | None], Sequence[RubricSpec]] | None = None,
    diagnosis: JaggednessDiagnosis | None = None,
) -> list[RubricSpec]:
    """Propose deterministic non-jagged rubric variants plus optional LLM rewrites."""
    variants: list[RubricSpec] = []
    seen_signatures: set[tuple[str, str, bool]] = {
        (spec.instructions, json.dumps(spec.criteria, sort_keys=True), bool(spec.metadata.get("permuted")))
    }

    def _maybe_add(tag: str, instructions: str, criteria: dict[str, Any] | str | None, extra_meta: dict[str, Any] | None = None) -> None:
        meta = {**copy.deepcopy(spec.metadata), **(extra_meta or {}), "rewrite_transform": tag}
        sig = (instructions, json.dumps(criteria, sort_keys=True), bool(meta.get("permuted")))
        if sig in seen_signatures:
            return
        seen_signatures.add(sig)
        variants.append(
            RubricSpec(
                rubric_id=spec.rubric_id,
                version=f"{spec.version}-{tag}",
                wire_type=spec.wire_type,
                instructions=instructions,
                criteria=criteria,
                options=spec.options,
                model=spec.model,
                metadata=meta,
            )
        )

    # 1. Simplify double negatives without inverting polarity.
    neg_instr = _apply_rewrites(spec.instructions, _NEGATION_REWRITES)
    neg_crit = _normalize_criteria_text(spec.criteria, _NEGATION_REWRITES)
    _maybe_add("pos", neg_instr, neg_crit)

    # 2. Split compound clauses into explicit conjunctive checks.
    split_instr = _split_compound_instruction(spec.instructions)
    _maybe_add("atomic", split_instr, copy.deepcopy(spec.criteria))

    # 3. Replace vague subjective adjectives with observable criteria.
    obs_instr = _apply_rewrites(spec.instructions, _VAGUE_REWRITES)
    obs_crit = _normalize_criteria_text(spec.criteria, _VAGUE_REWRITES)
    _maybe_add("observable", obs_instr, obs_crit)

    # 4. Tighten token footprint.
    tight_instr = _apply_rewrites(spec.instructions, _FILLER_REWRITES)
    tight_crit = _normalize_criteria_text(spec.criteria, _FILLER_REWRITES)
    _maybe_add("concise", tight_instr, tight_crit)

    # 5. Combined clean pass across all transforms.
    combo_instr = _apply_rewrites(
        _split_compound_instruction(
            _apply_rewrites(
                _apply_rewrites(spec.instructions, _NEGATION_REWRITES),
                _VAGUE_REWRITES,
            )
        ),
        _FILLER_REWRITES,
    )
    combo_crit = _normalize_criteria_text(
        _normalize_criteria_text(
            _normalize_criteria_text(spec.criteria, _NEGATION_REWRITES),
            _VAGUE_REWRITES,
        ),
        _FILLER_REWRITES,
    )
    _maybe_add("clean", combo_instr, combo_crit)

    # 6. Enable cyclic permutation metadata on choice rubrics with 3+ options.
    choice_count = len(spec.options) or (len(spec.criteria) if isinstance(spec.criteria, Mapping) else 0)
    if spec.wire_type.strip().lower() == "choice" and choice_count >= 3 and not spec.metadata.get("permuted"):
        _maybe_add(
            "permuted",
            combo_instr,
            combo_crit,
            extra_meta={"permuted": True, "order_invariant": True},
        )

    # Optional offline-safe LLM rewriter hook.
    if llm_rewriter is not None:
        try:
            proposed = llm_rewriter(spec, diagnosis)
        except Exception:
            proposed = ()
        for item in proposed or ():
            if isinstance(item, RubricSpec):
                sig = (
                    item.instructions,
                    json.dumps(item.criteria, sort_keys=True),
                    bool(item.metadata.get("permuted")),
                )
                if sig not in seen_signatures:
                    seen_signatures.add(sig)
                    variants.append(item)

    return variants


def _dominates(a: ParetoEntry, b: ParetoEntry) -> bool:
    """Return True if ``a`` Pareto-dominates ``b``.

    Minimizes ``(brier_score, mean_input_tokens, p50_latency_ms)`` and maximizes ``f1``.
    """
    a_m, b_m = a.metrics, b.metrics
    no_worse = (
        a_m.brier_score <= b_m.brier_score
        and a_m.mean_input_tokens <= b_m.mean_input_tokens
        and a_m.p50_latency_ms <= b_m.p50_latency_ms
        and a_m.f1 >= b_m.f1
    )
    strictly_better = (
        a_m.brier_score < b_m.brier_score
        or a_m.mean_input_tokens < b_m.mean_input_tokens
        or a_m.p50_latency_ms < b_m.p50_latency_ms
        or a_m.f1 > b_m.f1
    )
    return no_worse and strictly_better


class ParetoArchive:
    """Archive maintaining the multi-objective Pareto frontier of evaluated rubrics."""

    def __init__(self, entries: Sequence[ParetoEntry] | None = None) -> None:
        self.entries: list[ParetoEntry] = list(entries) if entries else []

    def add(
        self,
        spec: RubricSpec,
        metrics: RubricMetrics,
        diagnosis: JaggednessDiagnosis,
    ) -> bool:
        """Insert an evaluated rubric and return whether it lies on the frontier."""
        new_entry = ParetoEntry(rubric_spec=spec, metrics=metrics, diagnosis=diagnosis)
        self.entries = [
            e
            for e in self.entries
            if not (e.rubric_spec.rubric_id == spec.rubric_id and e.rubric_spec.version == spec.version)
        ]
        self.entries.append(new_entry)
        return any(
            e.rubric_spec.rubric_id == spec.rubric_id and e.rubric_spec.version == spec.version
            for e in self.frontier()
        )

    def frontier(self) -> list[ParetoEntry]:
        """Return all non-dominated entries in deterministic order."""
        non_dominated = [
            candidate
            for i, candidate in enumerate(self.entries)
            if not any(j != i and _dominates(other, candidate) for j, other in enumerate(self.entries))
        ]
        return sorted(
            non_dominated,
            key=lambda e: (
                e.metrics.brier_score,
                -e.metrics.f1,
                e.metrics.mean_input_tokens,
                e.metrics.p50_latency_ms,
                e.rubric_spec.rubric_id,
                e.rubric_spec.version,
            ),
        )

    def save_json(self, path: str | Path) -> None:
        """Atomically persist the archive to JSON via tempfile + ``os.replace``."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": "ParetoArchiveV1",
            "entries": [entry.to_dict() for entry in self.entries],
        }
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(payload, fh, indent=2, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @classmethod
    def load_json(cls, path: str | Path) -> ParetoArchive:
        """Load a ``ParetoArchive`` from a JSON file created by ``save_json``."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        entries = [ParetoEntry.from_dict(item) for item in (raw.get("entries") or [])]
        return cls(entries=entries)


def _collect_choice_classes(
    spec: RubricSpec,
    observations: Sequence[RubricObservation],
) -> list[str]:
    """Return sorted union of declared options, observed outcomes, and predicted keys."""
    classes_set: set[str] = set(spec.options)
    for obs in observations:
        classes_set.add(str(obs.outcome))
        prob_dict = _coerce_choice_probs(obs.prediction)
        classes_set.update(prob_dict.keys())
    return sorted(classes_set)


def _observation_brier(
    spec: RubricSpec,
    obs: RubricObservation,
    *,
    classes: Sequence[str] | None = None,
) -> float:
    wire = spec.wire_type.strip().lower()
    if wire == "choice":
        probs = _coerce_choice_probs(obs.prediction)
        effective_classes = (
            list(classes)
            if classes is not None
            else sorted(set(spec.options) | {str(obs.outcome)} | set(probs.keys()))
        )
        return brier_score_multiclass([probs], [str(obs.outcome)], classes=effective_classes)
    qspec = spec.to_jev_pack()["questions"][spec.rubric_id]
    max_score = _max_score_from_qspec(qspec) if wire == "score" else None
    pred_raw = obs.prediction
    if isinstance(pred_raw, Mapping):
        for key in ("probability", "noul", "score", "expected_score"):
            if key in pred_raw:
                pred_raw = pred_raw[key]
                break
    p = _normalize_scalar(pred_raw, max_score, "prediction", allow_bool=False)
    y = _normalize_scalar(obs.outcome, max_score, "outcome", allow_bool=(wire != "score"))
    return (p - y) ** 2


def _index_unique_heldout(
    observations: Sequence[RubricObservation],
    label: str,
) -> tuple[dict[str, RubricObservation], list[str]]:
    indexed: dict[str, RubricObservation] = {}
    duplicates: list[str] = []
    for obs in observations:
        if obs.split != "heldout":
            continue
        if obs.obs_id in indexed:
            duplicates.append(obs.obs_id)
        else:
            indexed[obs.obs_id] = obs
    if duplicates:
        return {}, [f"fail-closed: duplicate obs_id(s) in {label} heldout observations: {sorted(set(duplicates))}"]
    return indexed, []


def _outcomes_match(
    incumbent: RubricSpec,
    candidate: RubricSpec,
    inc_obs: RubricObservation,
    cand_obs: RubricObservation,
) -> bool:
    wire = incumbent.wire_type.strip().lower()
    if wire == "choice":
        return str(inc_obs.outcome) == str(cand_obs.outcome)
    inc_qspec = incumbent.to_jev_pack()["questions"][incumbent.rubric_id]
    cand_qspec = candidate.to_jev_pack()["questions"][candidate.rubric_id]
    inc_max = _max_score_from_qspec(inc_qspec) if wire == "score" else None
    cand_max = _max_score_from_qspec(cand_qspec) if wire == "score" else None
    if inc_max != cand_max:
        return False
    inc_y = _normalize_scalar(inc_obs.outcome, inc_max, "incumbent.outcome", allow_bool=(wire != "score"))
    cand_y = _normalize_scalar(cand_obs.outcome, cand_max, "candidate.outcome", allow_bool=(wire != "score"))
    return math.isclose(inc_y, cand_y, rel_tol=0.0, abs_tol=1e-9)


def evaluate_promotion_gate(
    incumbent: RubricSpec,
    candidate: RubricSpec,
    heldout_incumbent_obs: Sequence[RubricObservation],
    heldout_candidate_obs: Sequence[RubricObservation],
    *,
    e_value_threshold: float = 20.0,
    num_bins: int = 10,
    latency_target_ms: float = 150.0,
    consumer_id: str = "fractalpus.jev_cells.rubric_gate",
    downstream_applied: bool = False,
    provenance: str = "dry_run",
) -> RubricPromotionVerdict:
    """Apply fail-closed held-out sequential e-value promotion gate.

    Compares ``log_e_value >= math.log(e_value_threshold)`` directly in log-space
    to stay exact across thousands of consecutive wins. Rejects duplicate
    ``obs_id``s, unmatched held-out sets, mismatched ``wire_type``, and
    conflicting normalized outcomes on any paired observation.
    """
    if e_value_threshold <= 0.0 or not math.isfinite(e_value_threshold):
        raise ValueError("e_value_threshold must be positive and finite")

    inc_by_id, inc_errs = _index_unique_heldout(heldout_incumbent_obs, "incumbent")
    cand_by_id, cand_errs = _index_unique_heldout(heldout_candidate_obs, "candidate")

    inc_wire = incumbent.wire_type.strip().lower()
    cand_wire = candidate.wire_type.strip().lower()

    reasons: list[str] = []
    inc_brier: float | None = None
    cand_brier: float | None = None
    brier_delta = 0.0
    log_e_value = 0.0
    e_value = 1.0
    promoted = False
    paired_ids: list[str] = []

    if inc_errs or cand_errs:
        reasons.extend(inc_errs)
        reasons.extend(cand_errs)
    elif inc_wire != cand_wire:
        reasons.append(f"fail-closed: wire_type mismatch ({inc_wire!r} != {cand_wire!r})")
    elif not inc_by_id or not cand_by_id:
        reasons.append("fail-closed: no paired heldout observations available")
    elif set(inc_by_id) != set(cand_by_id):
        reasons.append("fail-closed: unmatched heldout obs_id(s) between incumbent and candidate")
    else:
        paired_ids = sorted(inc_by_id)
        inc_paired = [inc_by_id[oid] for oid in paired_ids]
        cand_paired = [cand_by_id[oid] for oid in paired_ids]

        outcome_mismatch = False
        wire_mismatch = False
        for oid, io, co in zip(paired_ids, inc_paired, cand_paired):
            if io.wire_type.strip().lower() != inc_wire or co.wire_type.strip().lower() != cand_wire:
                wire_mismatch = True
                reasons.append(f"fail-closed: observation wire_type mismatch for obs_id={oid!r}")
                break
            if not _outcomes_match(incumbent, candidate, io, co):
                outcome_mismatch = True
                reasons.append(f"fail-closed: conflicting outcomes for obs_id={oid!r}")
                break

        if not outcome_mismatch and not wire_mismatch:
            inc_metrics = evaluate_rubric(
                incumbent,
                inc_paired,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
            cand_metrics = evaluate_rubric(
                candidate,
                cand_paired,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
            is_multiclass = inc_wire == "choice"
            shared_classes = (
                sorted(
                    set(_collect_choice_classes(incumbent, inc_paired))
                    | set(_collect_choice_classes(candidate, cand_paired))
                )
                if is_multiclass
                else None
            )
            inc_briers = [_observation_brier(incumbent, obs, classes=shared_classes) for obs in inc_paired]
            cand_briers = [_observation_brier(candidate, obs, classes=shared_classes) for obs in cand_paired]
            inc_brier = sum(inc_briers) / len(inc_briers) if is_multiclass else inc_metrics.brier_score
            cand_brier = sum(cand_briers) / len(cand_briers) if is_multiclass else cand_metrics.brier_score
            brier_delta = inc_brier - cand_brier
            log_e_value = compute_log_e_value_brier_diff(
                inc_briers,
                cand_briers,
                is_multiclass=is_multiclass,
            )
            e_value = math.exp(min(log_e_value, 709.0))
            log_threshold = math.log(e_value_threshold)
            promoted = (
                len(paired_ids) > 0
                and brier_delta > 0.0
                and log_e_value >= log_threshold
            )
            if promoted:
                reasons.append(
                    f"promoted on {len(paired_ids)} paired heldout obs: "
                    f"brier_delta={brier_delta:.6f}, log_e={log_e_value:.4f} >= {log_threshold:.4f}"
                )
            else:
                if brier_delta <= 0.0:
                    reasons.append(f"heldout_brier_delta ({brier_delta:.6f}) must be > 0.0")
                if log_e_value < log_threshold:
                    reasons.append(
                        f"e_value ({e_value:.4f}) below threshold ({e_value_threshold:.4f})"
                    )

    receipt_seed = (
        f"{incumbent.rubric_id}@{incumbent.version}->{candidate.rubric_id}@{candidate.version}"
        f":{len(paired_ids)}:{brier_delta:.8f}:{log_e_value:.8f}:{promoted}"
    )
    receipt_id = f"rubric-gate:{hashlib.sha256(receipt_seed.encode('utf-8')).hexdigest()[:16]}"

    effective = bool(promoted and downstream_applied and provenance == "live_execution")
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": PRODUCER_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"{PRODUCER_ID}:evaluate_promotion_gate",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": PRODUCER_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 0,
        "behavioral_delta": {
            "changed": effective,
            "before": f"{incumbent.rubric_id}@{incumbent.version}",
            "after": (
                f"{candidate.rubric_id}@{candidate.version}"
                if effective
                else f"{incumbent.rubric_id}@{incumbent.version}"
            ),
            "receipt_id": receipt_id,
        },
    }

    return RubricPromotionVerdict(
        candidate_id=candidate.rubric_id,
        candidate_version=candidate.version,
        incumbent_id=incumbent.rubric_id,
        incumbent_version=incumbent.version,
        promoted=promoted,
        heldout_count=len(paired_ids),
        incumbent_heldout_brier=inc_brier,
        candidate_heldout_brier=cand_brier,
        heldout_brier_delta=brier_delta,
        e_value=e_value,
        e_value_threshold=e_value_threshold,
        reasons=reasons,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def optimize_rubric(
    incumbent: RubricSpec,
    observations: Sequence[RubricObservation],
    *,
    llm_rewriter: Callable[[RubricSpec, JaggednessDiagnosis | None], Sequence[RubricSpec]] | None = None,
    archive: ParetoArchive | None = None,
    e_value_threshold: float = 20.0,
    num_bins: int = 10,
    latency_target_ms: float = 150.0,
) -> dict[str, Any]:
    """Run train-only diagnosis/selection followed by a single held-out gate check.

    Prevents holdout leakage and multiple testing:
    - Evaluates, diagnoses, generates variants, and selects AT MOST ONE best
      candidate using ``split == "train"`` observations ONLY.
    - Runs ``evaluate_promotion_gate`` once on the untouched ``split == "heldout"``
      split for that single selected candidate.
    """
    active_archive = archive if archive is not None else ParetoArchive()
    train_obs = [obs for obs in observations if obs.split == "train"]
    heldout_obs = [obs for obs in observations if obs.split == "heldout"]

    inc_train = [
        obs
        for obs in train_obs
        if obs.rubric_id == incumbent.rubric_id and obs.rubric_version == incumbent.version
    ]
    if not inc_train:
        return {
            "incumbent": incumbent.to_dict(),
            "incumbent_metrics": None,
            "incumbent_diagnosis": None,
            "variants": [],
            "selected_candidate": None,
            "verdicts": [],
            "best_verdict": None,
            "promoted": False,
            "reasons": ["fail-closed: no incumbent train observations available"],
            "archive_frontier": [entry.to_dict() for entry in active_archive.frontier()],
        }

    inc_metrics = evaluate_rubric(
        incumbent,
        inc_train,
        num_bins=num_bins,
        latency_target_ms=latency_target_ms,
    )
    inc_diagnosis = diagnose_rubric(incumbent, inc_metrics)
    active_archive.add(incumbent, inc_metrics, inc_diagnosis)

    variants = propose_non_jagged_variants(
        incumbent,
        llm_rewriter=llm_rewriter,
        diagnosis=inc_diagnosis,
    )

    scored_candidates: list[tuple[RubricSpec, RubricMetrics]] = []
    for variant in variants:
        cand_train = [
            obs
            for obs in train_obs
            if obs.rubric_id == variant.rubric_id and obs.rubric_version == variant.version
        ]
        if cand_train:
            cand_metrics = evaluate_rubric(
                variant,
                cand_train,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
            cand_diag = diagnose_rubric(variant, cand_metrics)
            active_archive.add(variant, cand_metrics, cand_diag)
            scored_candidates.append((variant, cand_metrics))

    selected_candidate: RubricSpec | None = None
    verdicts: list[RubricPromotionVerdict] = []
    if scored_candidates:
        selected_candidate, _ = min(
            scored_candidates,
            key=lambda pair: (
                pair[1].brier_score,
                -pair[1].f1,
                pair[1].mean_input_tokens,
                pair[1].p50_latency_ms,
                pair[0].rubric_id,
                pair[0].version,
            ),
        )
        heldout_inc = [
            obs
            for obs in heldout_obs
            if obs.rubric_id == incumbent.rubric_id and obs.rubric_version == incumbent.version
        ]
        heldout_cand = [
            obs
            for obs in heldout_obs
            if obs.rubric_id == selected_candidate.rubric_id
            and obs.rubric_version == selected_candidate.version
        ]
        verdicts.append(
            evaluate_promotion_gate(
                incumbent,
                selected_candidate,
                heldout_inc,
                heldout_cand,
                e_value_threshold=e_value_threshold,
                num_bins=num_bins,
                latency_target_ms=latency_target_ms,
            )
        )

    best_verdict = verdicts[0] if verdicts and verdicts[0].promoted else None

    return {
        "incumbent": incumbent.to_dict(),
        "incumbent_metrics": inc_metrics.to_dict(),
        "incumbent_diagnosis": inc_diagnosis.to_dict(),
        "variants": [v.to_dict() for v in variants],
        "selected_candidate": selected_candidate.to_dict() if selected_candidate is not None else None,
        "verdicts": verdicts,
        "best_verdict": best_verdict,
        "promoted": best_verdict is not None,
        "archive_frontier": [entry.to_dict() for entry in active_archive.frontier()],
    }


__all__ = [
    "DEFAULT_E_VALUE_BETTING_LAMBDAS",
    "DEFAULT_JEV_MODEL",
    "JaggednessDiagnosis",
    "PRODUCER_ID",
    "ParetoArchive",
    "ParetoEntry",
    "RubricMetrics",
    "RubricObservation",
    "RubricPromotionVerdict",
    "RubricSpec",
    "brier_score_binary",
    "brier_score_multiclass",
    "compute_e_value_brier_diff",
    "compute_f1_accuracy",
    "compute_log_e_value_brier_diff",
    "diagnose_rubric",
    "evaluate_promotion_gate",
    "evaluate_rubric",
    "expected_calibration_error",
    "load_observations_jsonl",
    "log_loss_binary",
    "log_loss_multiclass",
    "optimize_rubric",
    "pearson_correlation",
    "propose_non_jagged_variants",
    "spearman_correlation",
]
