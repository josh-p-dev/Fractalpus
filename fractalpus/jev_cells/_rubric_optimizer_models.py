"""Constants, rewrite patterns, and dataclasses for rubric self-optimization.

Pure Python 3.10+ stdlib cell split from ``rubric_self_optimizer.py`` so every
module under ``fractalpus/jev_cells/`` stays strictly under 900 LOC.
"""

from __future__ import annotations

from collections.abc import Mapping
import copy
from dataclasses import dataclass, field
import re
from typing import Any

from .craft_advisor import JEV_1_16_MODEL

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
