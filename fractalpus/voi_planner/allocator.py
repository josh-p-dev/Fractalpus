"""Active-Inference Value-of-Information (VoI) Scout Allocator for /research-plan.

Replaces rigid fixed scout checklists with principled epistemic uncertainty
modeling: scores candidate modules/hypotheses by expected Value-of-Information
per token/second, allocates parallel read-only scouts to the highest-VoI-per-cost
targets, updates Beta-Bernoulli posteriors as scout findings arrive (including
correlated neighbor propagation), and mathematically stops scouting when
marginal VoI drops below scouting cost.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import re
from typing import Any, Callable, Sequence

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.jev_adapter import ask_pack
try:
    from fractalpus.jev_cells.craft_advisor import (
        DEFAULT_ACT_THRESHOLD,
        DEFAULT_HOLD_THRESHOLD,
    )
except Exception:
    DEFAULT_ACT_THRESHOLD = 0.72
    DEFAULT_HOLD_THRESHOLD = 0.28
from fractalpus.voi_planner.token_accounting import (
    count_tokens_exact,
    get_voi_telemetry_provenance,
)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        ".venv",
        "venv",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".ops",
        "dist",
        "build",
        ".godot",
        ".blood",
    }
)

_TEXT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".md",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".rs",
        ".go",
        ".gd",
        ".tscn",
        ".tres",
        ".godot",
        ".blood",
    }
)

_POLYGLOT_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".gd",
        ".tscn",
        ".tres",
        ".godot",
        ".blood",
    }
)

_EPIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "all",
        "not",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "can",
        "will",
        "should",
        "must",
        "add",
        "use",
        "fix",
        "update",
    }
)

_POLYGLOT_FUNC_RE = re.compile(r"\b(?:func|fn|function|def)\s+[A-Za-z_]\w*")
_POLYGLOT_ARROW_RE = re.compile(r"=>")
_POLYGLOT_DECL_TYPE_RE = re.compile(
    r"\b(?:class_name|class|struct|enum|trait|impl|interface|type|service|effect|handler|signal)\b"
)
_POLYGLOT_SECTION_RE = re.compile(r"^\s*\[(?:node|sub_resource)\b")
_POLYGLOT_BRANCH_RE = re.compile(
    r"\b(?:elif|else\s+if|if|match|switch|for|while|loop|try|catch|perform|handle|with)\b"
)
_POLYGLOT_BOOL_OP_RE = re.compile(r"&&|\|\|")

_GODOT_LOAD_RE = re.compile(r"""\b(?:preload|load)\s*\(\s*["'](res://[^"']+)["']""")
_GODOT_EXTENDS_PATH_RE = re.compile(r"""^\s*extends\s+["'](res://[^"']+)["']""")
_GODOT_EXTENDS_NAME_RE = re.compile(r"""^\s*extends\s+([A-Za-z_][A-Za-z0-9_.]*)""")
_GODOT_EXT_RESOURCE_RE = re.compile(
    r"""^\s*\[ext_resource\b[^\]]*\bpath\s*=\s*["'](res://[^"']+)["']"""
)
_GODOT_CLASS_NAME_RE = re.compile(r"""^\s*class_name\s+([A-Za-z_][A-Za-z0-9_]*)""")

_BLOOD_RUST_IMPORT_RE = re.compile(
    r"""^\s*(?:pub(?:\([^)]*\))?\s+)?(?:use|mod|import)\s+([^;{\n]+)"""
)
_BLOOD_EFFECT_CLAUSE_RE = re.compile(
    r"""\b(?:needs|fails)\s+([A-Za-z_][A-Za-z0-9_.,:\s]*)"""
)
_BLOOD_DECL_RE = re.compile(
    r"""^\s*(?:pub\s+)?(?:module|effect|service)\s+([A-Za-z_][A-Za-z0-9_.:]*)"""
)
_BLOOD_RUST_SKIP_TOKENS: frozenset[str] = frozenset(
    {"as", "pub", "self", "super", "crate", "use", "mod", "import", "mut", "dyn"}
)

_TS_JS_IMPORT_RE = re.compile(
    r"""\b(?:import|export)\s+(?:[^'"\n]*?\s+from\s+)?["']([^"']+)["']"""
)
_TS_JS_REQUIRE_RE = re.compile(r"""\brequire\s*\(\s*["']([^"']+)["']\s*\)""")

_GO_IMPORT_SINGLE_RE = re.compile(
    r"""^\s*import\s+(?:[A-Za-z_]\w*\s+)?["']([^"']+)["']"""
)
_GO_IMPORT_GROUP_RE = re.compile(r"""\bimport\s*\((.*?)\)""", re.DOTALL)
_GO_QUOTED_PATH_RE = re.compile(r"""["']([^"']+)["']""")

_BRANCH_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.ExceptHandler,
    ast.With,
    ast.AsyncWith,
    ast.BoolOp,
    ast.IfExp,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
)


def _clamp_prob(p: float, eps: float = 1e-6) -> float:
    return max(eps, min(1.0 - eps, float(p)))


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (not bool)")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _validate_non_negative_float(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result!r}")
    return result


def _validate_probability(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0 or result > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {result!r}")
    return result


def _parse_finite_unit_prob(val: Any) -> float | None:
    if isinstance(val, bool):
        return 1.0 if val else 0.0
    if isinstance(val, (int, float)):
        fval = float(val)
        if not math.isfinite(fval):
            return None
        return max(0.0, min(1.0, fval))
    return None


def _classify_jev_verdict_string(
    raw_verdict: str,
    prob_hint: float | None = None,
) -> tuple[str, float, str] | None:
    norm = raw_verdict.strip().lower()
    if norm in {"pass", "act", "affirm", "proceed"}:
        return ("PASS", prob_hint if prob_hint is not None else 0.9, "act")
    if norm in {"fail", "hold", "reject"}:
        return ("FAIL", prob_hint if prob_hint is not None else 0.1, "hold")
    if norm in {"cannot_tell", "cannot-tell", "uncertain", "escalate", "abstain"}:
        return ("CANNOT_TELL", prob_hint if prob_hint is not None else 0.5, "escalate")
    return None


def _classify_jev_prob(prob: float) -> tuple[str, float, str]:
    if not math.isfinite(prob):
        return ("CANNOT_TELL", 0.5, "escalate")
    p = max(0.0, min(1.0, float(prob)))
    if p >= DEFAULT_ACT_THRESHOLD:
        return ("PASS", p, "act")
    if p <= DEFAULT_HOLD_THRESHOLD:
        return ("FAIL", p, "hold")
    return ("CANNOT_TELL", p, "escalate")


def _extract_jev_calibration_signal(decision: Any) -> tuple[str, float, str]:
    """Extract (verdict, confidence, admission) from a hosted Jev decision object."""
    raw = getattr(decision, "answer", None)
    if raw is None:
        raw = getattr(decision, "answers", None)

    item: Any = raw
    if isinstance(raw, dict):
        if "answers" in raw and isinstance(raw["answers"], (dict, list)):
            inner = raw["answers"]
            if isinstance(inner, dict):
                item = inner.get("elevated_epistemic_risk")
            else:
                item = next(
                    (
                        entry
                        for entry in inner
                        if isinstance(entry, dict)
                        and entry.get("id") == "elevated_epistemic_risk"
                    ),
                    None,
                )
        elif "elevated_epistemic_risk" in raw:
            item = raw["elevated_epistemic_risk"]
    elif isinstance(raw, list):
        item = next(
            (
                entry
                for entry in raw
                if isinstance(entry, dict)
                and entry.get("id") == "elevated_epistemic_risk"
            ),
            None,
        )

    if item is None:
        return ("CANNOT_TELL", 0.5, "escalate")
    if isinstance(item, bool):
        return ("PASS", 1.0, "act") if item else ("FAIL", 0.0, "hold")
    if isinstance(item, (int, float)):
        return _classify_jev_prob(float(item))
    if isinstance(item, str):
        parsed = _classify_jev_verdict_string(item)
        return parsed if parsed is not None else ("CANNOT_TELL", 0.5, "escalate")
    if isinstance(item, dict):
        prob_hint: float | None = None
        for key in ("noul", "probability", "confidence", "value"):
            if key in item:
                candidate = _parse_finite_unit_prob(item[key])
                if candidate is not None:
                    prob_hint = candidate
                    break
        raw_verdict = item.get("verdict")
        if isinstance(raw_verdict, str):
            parsed = _classify_jev_verdict_string(raw_verdict, prob_hint)
            if parsed is not None:
                return parsed
        if isinstance(item.get("value"), str):
            parsed = _classify_jev_verdict_string(item["value"], prob_hint)
            if parsed is not None:
                return parsed
        if prob_hint is not None:
            return _classify_jev_prob(prob_hint)
        return ("CANNOT_TELL", 0.5, "escalate")

    return ("CANNOT_TELL", 0.5, "escalate")


def _emit_voi_decision_effect(
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.voi_planner.allocator"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    eff_provenance = provenance or get_voi_telemetry_provenance()
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
        "surface": "pre_tool_use",
        "event": "voi_scout_allocation_decision",
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": eff_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase="pre_tool_use:voi_scout_allocation_decision",
            invoked=True,
            effective=bool(effective),
            provenance=eff_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "surface": "pre_tool_use",
                "event": "voi_scout_allocation_decision",
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def shannon_entropy(p: float) -> float:
    """Exact binary Shannon entropy H(p) in bits."""
    p_val = _validate_probability(p, "p")
    if p_val <= 0.0 or p_val >= 1.0:
        return 0.0
    return -(p_val * math.log2(p_val) + (1.0 - p_val) * math.log2(1.0 - p_val))


def expected_information_gain(
    p: float,
    sensitivity: float = 0.85,
    specificity: float = 0.85,
) -> float:
    """Exact Beta-Bernoulli mutual information I(Z; Y) in bits for a noisy scout.

    Z ~ Bernoulli(p) is the unknown binary hazard/pitfall state.
    Y in {0, 1} is the scout observation with P(Y=1|Z=1) = sensitivity and
    P(Y=0|Z=0) = specificity.
    """
    p_c = _validate_probability(p, "p")
    s_raw = _validate_probability(sensitivity, "sensitivity")
    c_raw = _validate_probability(specificity, "specificity")
    if p_c <= 0.0 or p_c >= 1.0:
        return 0.0
    s = _clamp_prob(s_raw)
    c = _clamp_prob(c_raw)

    p_y1 = p_c * s + (1.0 - p_c) * (1.0 - c)
    h_y = shannon_entropy(p_y1)
    h_y_given_z = p_c * shannon_entropy(s) + (1.0 - p_c) * shannon_entropy(1.0 - c)
    return max(0.0, h_y - h_y_given_z)


def expected_value_of_sample_information(
    p: float,
    impact_weight: float,
    sensitivity: float = 0.85,
    specificity: float = 0.85,
) -> float:
    """Exact decision-theoretic EVSI for a binary mitigation decision.

    Prior expected loss of the optimal action is impact_weight * min(p, 1 - p).
    Observing Y ~ Scout(sensitivity, specificity) yields posterior p_1 or p_0,
    reducing expected loss to impact_weight * E[min(p_post, 1 - p_post)].
    """
    p_c = _validate_probability(p, "p")
    w = _validate_non_negative_float(impact_weight, "impact_weight")
    s_raw = _validate_probability(sensitivity, "sensitivity")
    c_raw = _validate_probability(specificity, "specificity")
    if w <= 0.0 or p_c <= 0.0 or p_c >= 1.0:
        return 0.0
    s = _clamp_prob(s_raw)
    c = _clamp_prob(c_raw)

    prior_loss = min(p_c, 1.0 - p_c)
    q1 = p_c * s + (1.0 - p_c) * (1.0 - c)
    q0 = 1.0 - q1

    p1 = (p_c * s / q1) if q1 > 1e-12 else p_c
    p0 = (p_c * (1.0 - s) / q0) if q0 > 1e-12 else p_c
    post_loss = q1 * min(p1, 1.0 - p1) + q0 * min(p0, 1.0 - p0)
    return max(0.0, w * (prior_loss - post_loss))


@dataclass
class ScoutTarget:
    """Epistemic state and cost model for a single candidate scout target."""

    target_id: str
    path_or_topic: str
    prior_risk_prob: float = 0.5
    impact_weight: float = 1.0
    estimated_tokens: int = 1000
    estimated_seconds: float = 5.0
    fan_in: int = 0
    ast_complexity: int = 0
    tags: tuple[str, ...] = ()
    neighbors: tuple[str, ...] = ()
    alpha: float | None = None
    beta: float | None = None
    prior_strength: float = 2.0
    observations: int = 0
    fan_out: int = 0
    centrality_score: float = 0.0
    token_accounting_method: str = "deterministic_bpe_proxy"

    def __post_init__(self) -> None:
        self.prior_risk_prob = _clamp_prob(
            _validate_probability(self.prior_risk_prob, "prior_risk_prob")
        )
        self.impact_weight = _validate_non_negative_float(
            self.impact_weight, "impact_weight"
        )
        if isinstance(self.estimated_tokens, bool) or not isinstance(
            self.estimated_tokens, int
        ):
            raise ValueError("estimated_tokens must be a positive int (not bool)")  # noqa: TRY004
        if self.estimated_tokens < 1:
            raise ValueError(
                f"estimated_tokens must be >= 1, got {self.estimated_tokens!r}"
            )
        self.estimated_seconds = _validate_non_negative_float(
            self.estimated_seconds, "estimated_seconds"
        )
        ps = _validate_finite_float(self.prior_strength, "prior_strength")
        if ps < 0.5:
            raise ValueError(f"prior_strength must be >= 0.5, got {ps!r}")
        self.prior_strength = ps
        if self.alpha is None or self.beta is None:
            self.alpha = self.prior_risk_prob * self.prior_strength
            self.beta = (1.0 - self.prior_risk_prob) * self.prior_strength
        else:
            a = _validate_finite_float(self.alpha, "alpha")
            b = _validate_finite_float(self.beta, "beta")
            if a <= 0.0:
                raise ValueError(f"alpha must be > 0.0, got {a!r}")
            if b <= 0.0:
                raise ValueError(f"beta must be > 0.0, got {b!r}")
            self.alpha = max(1e-6, a)
            self.beta = max(1e-6, b)
            self.prior_risk_prob = self.posterior_risk_prob

    @property
    def posterior_risk_prob(self) -> float:
        a = float(self.alpha or 1.0)
        b = float(self.beta or 1.0)
        return a / (a + b)

    @property
    def posterior_variance(self) -> float:
        a = float(self.alpha or 1.0)
        b = float(self.beta or 1.0)
        total = a + b
        return (a * b) / ((total * total) * (total + 1.0))

    @property
    def entropy_bits(self) -> float:
        return shannon_entropy(self.posterior_risk_prob)

    @property
    def effective_sample_size(self) -> float:
        return float(self.alpha or 1.0) + float(self.beta or 1.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "path_or_topic": self.path_or_topic,
            "prior_risk_prob": round(self.prior_risk_prob, 6),
            "posterior_risk_prob": round(self.posterior_risk_prob, 6),
            "posterior_variance": round(self.posterior_variance, 6),
            "alpha": round(float(self.alpha or 1.0), 6),
            "beta": round(float(self.beta or 1.0), 6),
            "entropy_bits": round(self.entropy_bits, 6),
            "impact_weight": round(self.impact_weight, 6),
            "estimated_tokens": self.estimated_tokens,
            "estimated_seconds": round(self.estimated_seconds, 3),
            "fan_in": self.fan_in,
            "fan_out": self.fan_out,
            "centrality_score": round(self.centrality_score, 6),
            "token_accounting_method": self.token_accounting_method,
            "ast_complexity": self.ast_complexity,
            "tags": list(self.tags),
            "neighbors": list(self.neighbors),
            "observations": self.observations,
        }


@dataclass(frozen=True)
class TargetValuation:
    """Computed VoI, EIG, cost, and ranking metrics for a single target."""

    target_id: str
    path_or_topic: str
    posterior_risk_prob: float
    entropy_bits: float
    eig_bits: float
    evsi: float
    expected_voi: float
    token_cost_usd: float
    time_cost: float
    total_cost: float
    net_voi: float
    voi_per_cost: float
    estimated_tokens: int
    estimated_seconds: float
    impact_weight: float
    observations: int
    voi_per_token: float = 0.0
    posterior_variance: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_id": self.target_id,
            "path_or_topic": self.path_or_topic,
            "posterior_risk_prob": round(self.posterior_risk_prob, 6),
            "posterior_variance": round(self.posterior_variance, 6),
            "entropy_bits": round(self.entropy_bits, 6),
            "eig_bits": round(self.eig_bits, 6),
            "evsi": round(self.evsi, 6),
            "expected_voi": round(self.expected_voi, 6),
            "token_cost_usd": round(self.token_cost_usd, 6),
            "time_cost": round(self.time_cost, 6),
            "total_cost": round(self.total_cost, 6),
            "net_voi": round(self.net_voi, 6),
            "voi_per_cost": round(self.voi_per_cost, 6),
            "voi_per_token": round(self.voi_per_token, 8),
            "estimated_tokens": self.estimated_tokens,
            "estimated_seconds": round(self.estimated_seconds, 3),
            "impact_weight": round(self.impact_weight, 6),
            "observations": self.observations,
        }


@dataclass(frozen=True)
class AllocationDecision:
    """Result of one active-inference scout allocation step."""

    selected: list[TargetValuation]
    skipped: list[TargetValuation]
    should_stop: bool
    stop_reason: str | None
    total_estimated_tokens: int
    total_estimated_seconds: float
    total_expected_voi: float
    total_cost: float
    calibration_mode: str
    jev_model: str
    jev_pricing_basis: str
    jev_call_id: str | None = None
    jev_cost_usd: float = 0.0
    jev_verdict: str | None = None
    jev_confidence: float | None = None
    jev_admission_decision: str | None = None
    jev_escalation_required: bool = False
    jev_delta_receipt: dict[str, Any] | None = None
    selection_propensity: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": [v.to_dict() for v in self.selected],
            "skipped": [v.to_dict() for v in self.skipped],
            "should_stop": self.should_stop,
            "stop_reason": self.stop_reason,
            "total_estimated_tokens": self.total_estimated_tokens,
            "total_estimated_seconds": round(self.total_estimated_seconds, 3),
            "total_expected_voi": round(self.total_expected_voi, 6),
            "total_cost": round(self.total_cost, 6),
            "calibration_mode": self.calibration_mode,
            "jev_model": self.jev_model,
            "jev_pricing_basis": self.jev_pricing_basis,
            "jev_call_id": self.jev_call_id,
            "jev_cost_usd": round(self.jev_cost_usd, 10),
            "jev_verdict": self.jev_verdict,
            "jev_confidence": (
                round(self.jev_confidence, 6)
                if self.jev_confidence is not None
                else None
            ),
            "jev_admission_decision": self.jev_admission_decision,
            "jev_escalation_required": self.jev_escalation_required,
            "jev_delta_receipt": self.jev_delta_receipt,
            "selection_propensity": round(float(self.selection_propensity), 6),
        }


@dataclass(frozen=True)
class ObservationResult:
    """Bayesian posterior update receipt for a single scout observation."""

    target_id: str
    prior_risk_prob: float
    posterior_risk_prob: float
    prior_entropy_bits: float
    posterior_entropy_bits: float
    entropy_reduction_bits: float
    neighbor_updates: dict[str, float] = field(default_factory=dict)
    selection_propensity: float = 1.0


@dataclass(frozen=True)
class StoppingReceipt:
    """Deterministic receipt documenting optimal stopping of a VoI loop."""

    stopped: bool
    stop_reason: str
    marginal_voi: float
    scouting_cost: float
    tokens_used: int
    tokens_baseline_checklist: int
    token_reduction_pct: float
    dependency_recall: float
    receipt_kind: str = "deterministic_offline_parity"

    def to_dict(self) -> dict[str, Any]:
        return {
            "stopped": self.stopped,
            "stop_reason": self.stop_reason,
            "marginal_voi": round(self.marginal_voi, 6),
            "scouting_cost": round(self.scouting_cost, 6),
            "tokens_used": self.tokens_used,
            "tokens_baseline_checklist": self.tokens_baseline_checklist,
            "token_reduction_pct": round(self.token_reduction_pct, 4),
            "dependency_recall": round(self.dependency_recall, 6),
            "receipt_kind": self.receipt_kind,
        }


@dataclass(frozen=True)
class VoILoopResult:
    """Full execution receipt for ``VoIScoutAllocator.run_active_inference_loop``."""

    scouted_target_ids: list[str]
    skipped_target_ids: list[str]
    rounds: int
    observations: list[ObservationResult]
    stopping_receipt: StoppingReceipt
    final_decision: AllocationDecision

    def to_dict(self) -> dict[str, Any]:
        return {
            "scouted_target_ids": list(self.scouted_target_ids),
            "skipped_target_ids": list(self.skipped_target_ids),
            "rounds": self.rounds,
            "observations": [
                {
                    "target_id": o.target_id,
                    "prior_risk_prob": round(o.prior_risk_prob, 6),
                    "posterior_risk_prob": round(o.posterior_risk_prob, 6),
                    "prior_entropy_bits": round(o.prior_entropy_bits, 6),
                    "posterior_entropy_bits": round(o.posterior_entropy_bits, 6),
                    "entropy_reduction_bits": round(o.entropy_reduction_bits, 6),
                    "neighbor_updates": {
                        k: round(v, 6) for k, v in o.neighbor_updates.items()
                    },
                    "selection_propensity": round(float(o.selection_propensity), 6),
                }
                for o in self.observations
            ],
            "stopping_receipt": self.stopping_receipt.to_dict(),
            "final_decision": self.final_decision.to_dict(),
        }


def _analyze_python_source(source: str) -> tuple[int, set[str], float]:
    """Return (ast_complexity, imported_modules, undocumented_ratio)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return 1, set(), 0.5

    complexity = 0
    imports: set[str] = set()
    defs_total = 0
    defs_undoc = 0

    for node in ast.walk(tree):
        if isinstance(node, _BRANCH_NODES):
            complexity += 1
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.add(node.module)
                imports.add(node.module.split(".")[0])
                imports.add(node.module.split(".")[-1])
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs_total += 1
            if not ast.get_docstring(node):
                defs_undoc += 1

    undoc_ratio = (defs_undoc / defs_total) if defs_total > 0 else 0.0
    return complexity, imports, undoc_ratio


def _add_path_refs(imports: set[str], raw_path: str) -> None:
    """Normalize a resource/module path and add relative, no-ext, and stem refs."""
    cleaned = raw_path.strip().replace("\\", "/")
    if cleaned.startswith("res://"):
        cleaned = cleaned[len("res://") :]
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    while cleaned.startswith("../"):
        cleaned = cleaned[3:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return
    imports.add(cleaned)
    no_ext = Path(cleaned).with_suffix("").as_posix()
    if no_ext and no_ext != ".":
        imports.add(no_ext)
    stem = Path(cleaned).stem
    if stem:
        imports.add(stem)


def _is_comment_line(stripped: str) -> bool:
    return (
        stripped.startswith("#")
        or stripped.startswith("//")
        or stripped.startswith("/*")
        or stripped.startswith("*")
        or stripped.startswith("///")
        or stripped.startswith("##")
    )


def _analyze_polyglot_source(suffix: str, source: str) -> tuple[int, set[str], float]:
    """Return (estimated_complexity, cross_file_refs, undocumented_ratio)."""
    ext = suffix.lower()
    complexity = 0
    imports: set[str] = set()
    defs_total = 0
    defs_undoc = 0

    lines = source.splitlines()
    prev_was_comment = False

    if ext == ".go":
        for group_match in _GO_IMPORT_GROUP_RE.finditer(source):
            for path_match in _GO_QUOTED_PATH_RE.finditer(group_match.group(1)):
                pkg = path_match.group(1).strip()
                if pkg:
                    imports.add(pkg)
                    last_seg = pkg.rstrip("/").split("/")[-1]
                    if last_seg:
                        imports.add(last_seg)

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            prev_was_comment = False
            continue
        if _is_comment_line(stripped):
            prev_was_comment = True
            continue

        # Declarations and complexity
        func_hits = len(_POLYGLOT_FUNC_RE.findall(stripped))
        arrow_hits = len(_POLYGLOT_ARROW_RE.findall(stripped))
        decl_type_hits = len(_POLYGLOT_DECL_TYPE_RE.findall(stripped))
        section_hits = 1 if _POLYGLOT_SECTION_RE.match(stripped) else 0
        branch_hits = len(_POLYGLOT_BRANCH_RE.findall(stripped))
        bool_hits = len(_POLYGLOT_BOOL_OP_RE.findall(stripped))

        complexity += (
            func_hits
            + arrow_hits
            + decl_type_hits
            + section_hits
            + branch_hits
            + bool_hits
        )

        # Count declarations for documentation ratio
        if func_hits > 0 or decl_type_hits > 0:
            # Skip bare `type` references when not at statement start if needed
            is_decl = func_hits > 0 or bool(
                re.match(
                    r"^(?:pub(?:\([^)]*\))?\s+|export\s+|default\s+|abstract\s+|async\s+)*"
                    r"(?:class_name|class|struct|enum|trait|impl|interface|type|service|effect|handler|signal)\b",
                    stripped,
                )
            )
            if is_decl:
                defs_total += 1
                if not prev_was_comment:
                    defs_undoc += 1

        # Language-specific cross-file reference extraction
        if ext in {".gd", ".tscn", ".tres", ".godot"}:
            for m in _GODOT_LOAD_RE.finditer(stripped):
                _add_path_refs(imports, m.group(1))
            m_ext_res = _GODOT_EXT_RESOURCE_RE.match(stripped)
            if m_ext_res:
                _add_path_refs(imports, m_ext_res.group(1))
            m_ext_path = _GODOT_EXTENDS_PATH_RE.match(stripped)
            if m_ext_path:
                _add_path_refs(imports, m_ext_path.group(1))
            else:
                m_ext_name = _GODOT_EXTENDS_NAME_RE.match(stripped)
                if m_ext_name:
                    ref_name = m_ext_name.group(1).strip()
                    if ref_name:
                        imports.add(ref_name)
                        imports.add(ref_name.split(".")[-1])

        elif ext in {".blood", ".rs"}:
            m_imp = _BLOOD_RUST_IMPORT_RE.match(stripped)
            if m_imp:
                expr = m_imp.group(1).strip()
                # Also strip inline comment
                expr = expr.split("//", 1)[0].split("#", 1)[0].strip()
                for part in re.split(r"[\s,]+", expr):
                    cleaned = part.strip("(){}*")
                    if not cleaned or cleaned in _BLOOD_RUST_SKIP_TOKENS:
                        continue
                    imports.add(cleaned)
                    for seg in re.split(r"::|/|\.", cleaned):
                        if seg and seg not in _BLOOD_RUST_SKIP_TOKENS:
                            imports.add(seg)
            for m_eff in _BLOOD_EFFECT_CLAUSE_RE.finditer(stripped):
                clause = m_eff.group(1).split("{", 1)[0].split(";", 1)[0]
                for seg in re.split(r"[\s,:]+", clause):
                    if seg and seg not in _BLOOD_RUST_SKIP_TOKENS:
                        imports.add(seg)

        elif ext in {".ts", ".tsx", ".js", ".jsx"}:
            for m_ts in _TS_JS_IMPORT_RE.finditer(stripped):
                _add_path_refs(imports, m_ts.group(1))
            for m_req in _TS_JS_REQUIRE_RE.finditer(stripped):
                _add_path_refs(imports, m_req.group(1))

        elif ext == ".go":
            m_go = _GO_IMPORT_SINGLE_RE.match(stripped)
            if m_go:
                pkg = m_go.group(1).strip()
                if pkg:
                    imports.add(pkg)
                    last_seg = pkg.rstrip("/").split("/")[-1]
                    if last_seg:
                        imports.add(last_seg)

        prev_was_comment = False

    undoc_ratio = (defs_undoc / defs_total) if defs_total > 0 else 0.0
    return complexity, imports, undoc_ratio


def _extract_declared_symbols(suffix: str, source: str) -> set[str]:
    """Extract GDScript class_name and Blood module/effect/service symbols."""
    ext = suffix.lower()
    symbols: set[str] = set()
    if ext == ".gd":
        for line in source.splitlines():
            m = _GODOT_CLASS_NAME_RE.match(line)
            if m:
                symbols.add(m.group(1))
    elif ext == ".blood":
        for line in source.splitlines():
            m = _BLOOD_DECL_RE.match(line)
            if m:
                full = m.group(1).strip()
                if full:
                    symbols.add(full)
                    for seg in re.split(r"::|\.", full):
                        if seg:
                            symbols.add(seg)
    return symbols


def _tokenize_epic_keywords(epic_description: str) -> frozenset[str]:
    """Tokenize meaningful lowercase keywords (len >= 3, excluding stopwords)."""
    if not epic_description or not epic_description.strip():
        return frozenset()
    tokens = re.findall(r"[a-z0-9]+", epic_description.lower())
    return frozenset(t for t in tokens if len(t) >= 3 and t not in _EPIC_STOPWORDS)


def _index_symbol(stem_to_ids: dict[str, list[str]], key: str, rel: str) -> None:
    if not key:
        return
    bucket = stem_to_ids.setdefault(key, [])
    if rel not in bucket:
        bucket.append(rel)


def scan_repo_targets(
    repo_root: str | Path,
    paths: Sequence[str | Path] | None = None,
    epic_description: str = "",
) -> list[ScoutTarget]:
    """Scan a repository and build calibrated ScoutTarget priors using stdlib ast & polyglot analyzers."""
    root = Path(repo_root).resolve()
    discovered: list[Path] = []
    epic_keywords = _tokenize_epic_keywords(epic_description)

    if paths:
        for raw in paths:
            p = Path(raw)
            full = p if p.is_absolute() else (root / p)
            if full.is_file():
                discovered.append(full.resolve())
            elif full.is_dir():
                for dirpath, dirnames, filenames in os.walk(full):
                    dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
                    for fname in sorted(filenames):
                        fpath = Path(dirpath) / fname
                        if fpath.suffix.lower() in _TEXT_EXTENSIONS:
                            discovered.append(fpath.resolve())
    elif root.is_file():
        discovered.append(root)
        root = root.parent
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.suffix.lower() in _TEXT_EXTENSIONS:
                    discovered.append(fpath.resolve())

    # Deduplicate deterministically
    unique_files = sorted(set(discovered))

    file_meta: dict[str, dict[str, Any]] = {}
    stem_to_ids: dict[str, list[str]] = {}

    for fpath in unique_files:
        try:
            rel = fpath.relative_to(root).as_posix()
        except ValueError:
            rel = fpath.name
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        ext = fpath.suffix.lower()
        est_tokens, accounting_method = count_tokens_exact(text)
        est_seconds = max(0.5, est_tokens / 400.0)
        complexity = 0
        imports: set[str] = set()
        undoc_ratio = 0.0
        tags: list[str] = [ext.lstrip(".") or "text"]

        if ext == ".py":
            complexity, imports, undoc_ratio = _analyze_python_source(text)
            if complexity >= 10:
                tags.append("high_complexity")
            if undoc_ratio >= 0.5:
                tags.append("undocumented")
        elif ext in _POLYGLOT_EXTENSIONS:
            complexity, imports, undoc_ratio = _analyze_polyglot_source(ext, text)
            if complexity >= 10:
                tags.append("high_complexity")
            if undoc_ratio >= 0.5:
                tags.append("undocumented")

        file_meta[rel] = {
            "path": rel,
            "stem": fpath.stem,
            "text": text,
            "est_tokens": est_tokens,
            "est_seconds": est_seconds,
            "token_accounting_method": accounting_method,
            "complexity": complexity,
            "imports": imports,
            "undoc_ratio": undoc_ratio,
            "tags": tuple(tags),
        }

        stem = fpath.stem
        if stem and stem != "__init__":
            _index_symbol(stem_to_ids, stem, rel)

        # Index relative POSIX paths (with and without extension) for polyglot cross-file refs
        _index_symbol(stem_to_ids, rel, rel)
        rel_no_ext = Path(rel).with_suffix("").as_posix()
        if rel_no_ext and rel_no_ext != ".":
            _index_symbol(stem_to_ids, rel_no_ext, rel)

        if ext == ".py":
            module_dotted = rel[:-3].replace("/", ".") if rel.endswith(".py") else ""
            if module_dotted:
                _index_symbol(stem_to_ids, module_dotted, rel)
        elif ext in {".gd", ".blood"}:
            for sym in _extract_declared_symbols(ext, text):
                _index_symbol(stem_to_ids, sym, rel)

    # Compute fan_in, fan_out, and undirected coupling neighbors from imports
    fan_in_map: dict[str, int] = {tid: 0 for tid in file_meta}
    fan_out_map: dict[str, set[str]] = {tid: set() for tid in file_meta}
    neighbors_map: dict[str, set[str]] = {tid: set() for tid in file_meta}

    for tid, meta in file_meta.items():
        matched_targets: set[str] = set()
        for imp in meta["imports"]:
            for target_match in stem_to_ids.get(imp, ()):
                if target_match != tid:
                    matched_targets.add(target_match)
        for target_match in matched_targets:
            fan_in_map[target_match] += 1
            fan_out_map[tid].add(target_match)
            neighbors_map[tid].add(target_match)
            neighbors_map[target_match].add(tid)

    # 2-hop undirected reachability combined with normalized fan-in hub centrality in [0.0, 1.0]
    node_count = len(file_meta)
    denom = float(max(1, node_count - 1))
    centrality_map: dict[str, float] = {}
    for tid in file_meta:
        if node_count <= 1:
            centrality_map[tid] = 0.0
            continue
        one_hop = neighbors_map[tid]
        two_hop = set(one_hop)
        for nb in one_hop:
            two_hop.update(neighbors_map[nb])
        two_hop.discard(tid)
        reach_ratio = len(two_hop) / denom
        hub_ratio = min(1.0, fan_in_map[tid] / denom)
        centrality_map[tid] = max(0.0, min(1.0, 0.5 * reach_ratio + 0.5 * hub_ratio))

    targets: list[ScoutTarget] = []
    for tid in sorted(file_meta):
        meta = file_meta[tid]
        comp = int(meta["complexity"])
        fi = int(fan_in_map[tid])
        fo = len(fan_out_map[tid])
        cent = float(centrality_map[tid])
        undoc = float(meta["undoc_ratio"])

        # Calibrate prior risk probability:
        # Trivial files (low complexity, 0 fan-in) sit near low risk (~0.04);
        # complex, high-fan-in, undocumented modules sit near max uncertainty (~0.50).
        signal_score = (
            min(1.0, comp / 18.0) * 0.55
            + min(1.0, fi / 4.0) * 0.30
            + undoc * 0.15
        )
        prior_prob = 0.04 + 0.46 * min(1.0, signal_score)
        impact_weight = 0.5 + 0.75 * fi + 0.35 * math.log1p(comp)

        tags = list(meta["tags"])
        if fi >= 2:
            tags.append("high_fan_in")

        if epic_keywords:
            path_tokens = set(
                re.findall(
                    r"[a-z0-9]+",
                    f"{tid} {meta['stem']} {' '.join(tags)}".lower(),
                )
            )
            body_tokens = set(re.findall(r"[a-z0-9]+", str(meta["text"]).lower()))
            path_hits = len(epic_keywords & path_tokens)
            body_hits = len((epic_keywords - path_tokens) & body_tokens)
            effective_overlap = path_hits + 0.35 * min(body_hits, 4)
            if effective_overlap > 0.0:
                impact_weight *= 1.0 + min(2.0, 0.35 * effective_overlap)
                if prior_prob < 0.50:
                    pull = min(0.75, 0.25 * effective_overlap)
                    prior_prob = prior_prob + (0.50 - prior_prob) * pull

        targets.append(
            ScoutTarget(
                target_id=tid,
                path_or_topic=tid,
                prior_risk_prob=prior_prob,
                impact_weight=impact_weight,
                estimated_tokens=int(meta["est_tokens"]),
                estimated_seconds=float(meta["est_seconds"]),
                fan_in=fi,
                fan_out=fo,
                centrality_score=cent,
                token_accounting_method=str(meta["token_accounting_method"]),
                ast_complexity=comp,
                tags=tuple(tags),
                neighbors=tuple(sorted(neighbors_map[tid])),
            )
        )
    return targets


class VoIScoutAllocator:
    """Active-Inference Value-of-Information scout allocator with optimal stopping."""

    def __init__(
        self,
        targets: Sequence[ScoutTarget],
        *,
        cost_per_1k_tokens: float = 0.01,
        cost_per_second: float = 0.002,
        scout_sensitivity: float = 0.85,
        scout_specificity: float = 0.85,
        neighbor_coupling: float = 0.30,
        use_jev: bool = True,
        conformal_crc: Any | None = None,
    ) -> None:
        self._targets: dict[str, ScoutTarget] = {t.target_id: t for t in targets}
        self.cost_per_1k_tokens = _validate_non_negative_float(
            cost_per_1k_tokens, "cost_per_1k_tokens"
        )
        self.cost_per_second = _validate_non_negative_float(
            cost_per_second, "cost_per_second"
        )
        self.scout_sensitivity = _clamp_prob(
            _validate_probability(scout_sensitivity, "scout_sensitivity")
        )
        self.scout_specificity = _clamp_prob(
            _validate_probability(scout_specificity, "scout_specificity")
        )
        self.neighbor_coupling = _validate_probability(
            neighbor_coupling, "neighbor_coupling"
        )
        self.use_jev = bool(use_jev)
        self.conformal_crc = conformal_crc

        self.spent_tokens: int = 0
        self.spent_seconds: float = 0.0
        self.calibration_mode: str = "deterministic_fallback"
        self.jev_model: str = HOSTED_JEV_MODEL_ID
        self.jev_pricing_basis: str = HOSTED_JEV_PRICING_BASIS
        self.jev_call_id: str | None = None
        self.jev_cost_usd: float = 0.0
        self.jev_verdict: str | None = None
        self.jev_confidence: float | None = None
        self.jev_admission_decision: str | None = None
        self.jev_escalation_required: bool = False
        self.jev_delta_receipt: dict[str, Any] | None = None

        self._maybe_calibrate_with_jev()

    @property
    def targets(self) -> dict[str, ScoutTarget]:
        return self._targets

    def _maybe_calibrate_with_jev(self) -> None:
        """Optionally calibrate priors via hosted Jev; fall back cleanly if unavailable."""
        if not self.use_jev or not self._targets:
            self.calibration_mode = "deterministic_fallback"
            return
        api_key = os.environ.get("JEV_API_KEY", "").strip()
        if not api_key:
            self.calibration_mode = "deterministic_fallback"
            return

        top_targets = sorted(
            self._targets.values(),
            key=lambda t: (t.impact_weight * t.entropy_bits),
            reverse=True,
        )[:5]
        state = {
            "task": "voi_scout_prior_calibration",
            "targets": [
                {
                    "id": t.target_id,
                    "prior_risk": round(t.posterior_risk_prob, 3),
                    "impact": round(t.impact_weight, 3),
                    "fan_in": t.fan_in,
                    "ast_complexity": t.ast_complexity,
                }
                for t in top_targets
            ],
        }
        questions = [
            {
                "id": "elevated_epistemic_risk",
                "type": "noul",
                "instructions": (
                    "Are the highest-complexity modules likely to harbor hidden "
                    "architectural coupling risks warranting deeper scouting?"
                ),
            }
        ]
        try:
            decision = ask_pack(
                state,
                questions,
                model=HOSTED_JEV_MODEL_ID,
                caller_scope="fractalpus.voi_planner.calibrate",
                emit_receipt=False,
            )
        except Exception:
            self.calibration_mode = "deterministic_fallback"
            return

        if getattr(decision, "status", None) != "ok":
            self.calibration_mode = "deterministic_fallback"
            return

        self.calibration_mode = "hosted_jev"
        self.jev_call_id = getattr(decision, "call_id", None)
        est_cost = estimate_hosted_jev_cost_usd(
            getattr(decision, "input_tokens", None),
            getattr(decision, "output_tokens", 0),
        )
        self.jev_cost_usd = float(est_cost or 0.0)

        verdict, conf, admission = _extract_jev_calibration_signal(decision)
        if not math.isfinite(conf):
            conf = 0.5
        conf = max(0.0, min(1.0, float(conf)))

        before_expected_voi = sum(
            self.evaluate_target(t).expected_voi for t in top_targets
        )
        before_net_voi = sum(self.evaluate_target(t).net_voi for t in top_targets)

        if admission == "act":
            scale = 1.0 + 0.35 * max(0.5, conf)
            alpha_nudge = 0.5 * max(0.5, conf)
            for t in top_targets:
                t.impact_weight = max(1e-6, float(t.impact_weight) * scale)
                if t.posterior_risk_prob < 0.50:
                    t.alpha = max(1e-6, float(t.alpha or 1.0) + alpha_nudge)
            self.jev_escalation_required = False
        elif admission == "hold":
            scale = max(0.25, 0.45 + 0.25 * conf)
            beta_nudge = 4.0 * max(0.5, 1.0 - conf)
            for t in top_targets:
                t.impact_weight = max(1e-6, float(t.impact_weight) * scale)
                t.beta = max(1e-6, float(t.beta or 1.0) + beta_nudge)
            self.jev_escalation_required = False
        else:
            for t in top_targets:
                t.impact_weight = max(1e-6, float(t.impact_weight) * 1.05)
            self.jev_escalation_required = True

        after_expected_voi = sum(
            self.evaluate_target(t).expected_voi for t in top_targets
        )
        after_net_voi = sum(self.evaluate_target(t).net_voi for t in top_targets)
        valuation_delta = after_expected_voi - before_expected_voi
        net_voi_delta = after_net_voi - before_net_voi

        self.jev_verdict = verdict
        self.jev_confidence = conf
        self.jev_admission_decision = admission
        self.jev_delta_receipt = {
            "schema_version": "VoIJevDeltaReceiptV1",
            "calibration_mode": "hosted_jev",
            "jev_call_id": self.jev_call_id,
            "jev_model": self.jev_model,
            "jev_verdict": verdict,
            "jev_confidence": round(conf, 6),
            "admission_decision": admission,
            "escalation_required": self.jev_escalation_required,
            "affected_target_ids": [t.target_id for t in top_targets],
            "before_expected_voi": round(before_expected_voi, 6),
            "after_expected_voi": round(after_expected_voi, 6),
            "valuation_delta": round(valuation_delta, 6),
            "before_net_voi": round(before_net_voi, 6),
            "after_net_voi": round(after_net_voi, 6),
            "net_voi_delta": round(net_voi_delta, 6),
        }
        _emit_voi_decision_effect(
            consumer_id="research_plan.voi_scout_manifest_consumer",
            activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator._maybe_calibrate_with_jev",
            before=(
                f"expected_voi={before_expected_voi:.6f}:net_voi={before_net_voi:.6f}"
            ),
            after=(
                f"expected_voi={after_expected_voi:.6f}:net_voi={after_net_voi:.6f}:"
                f"admission={admission}:verdict={verdict}"
            ),
            receipt_id=(
                f"voi_jev_calibrate:{self.jev_call_id or 'none'}:"
                f"{admission}:{verdict}:delta={valuation_delta:.6f}"
            ),
            effective=(abs(valuation_delta) > 0.0 or admission != "act"),
            crashed=False,
            detail=self.jev_delta_receipt,
        )

    def evaluate_target(self, target: ScoutTarget) -> TargetValuation:
        """Compute exact EIG, EVSI, VoI, cost, and VoI-per-cost for a target."""
        p = target.posterior_risk_prob
        ent = shannon_entropy(p)
        eig = expected_information_gain(
            p,
            sensitivity=self.scout_sensitivity,
            specificity=self.scout_specificity,
        )
        evsi = expected_value_of_sample_information(
            p,
            impact_weight=target.impact_weight,
            sensitivity=self.scout_sensitivity,
            specificity=self.scout_specificity,
        )

        # Diminishing epistemic returns as effective sample size grows
        epistemic_scale = 2.0 / max(2.0, target.effective_sample_size)
        expected_voi = max(evsi, target.impact_weight * eig * 0.5) * epistemic_scale

        token_cost_usd = (target.estimated_tokens / 1000.0) * self.cost_per_1k_tokens
        time_cost = target.estimated_seconds * self.cost_per_second
        total_cost = token_cost_usd + time_cost
        net_voi = expected_voi - total_cost
        voi_per_cost = expected_voi / max(total_cost, 1e-12)
        voi_per_token = expected_voi / max(1, target.estimated_tokens)

        return TargetValuation(
            target_id=target.target_id,
            path_or_topic=target.path_or_topic,
            posterior_risk_prob=p,
            entropy_bits=ent,
            eig_bits=eig,
            evsi=evsi,
            expected_voi=expected_voi,
            token_cost_usd=token_cost_usd,
            time_cost=time_cost,
            total_cost=total_cost,
            net_voi=net_voi,
            voi_per_cost=voi_per_cost,
            estimated_tokens=target.estimated_tokens,
            estimated_seconds=target.estimated_seconds,
            impact_weight=target.impact_weight,
            observations=target.observations,
            voi_per_token=voi_per_token,
            posterior_variance=target.posterior_variance,
        )

    def select_next_batch(
        self,
        *,
        budget_tokens: int | None = None,
        budget_seconds: float | None = None,
        min_net_voi: float = 0.0,
    ) -> AllocationDecision:
        """Select all positive-net-VoI targets ranked by VoI-per-cost.

        Zero invented parallelism caps: selects every independent target whose
        marginal net VoI exceeds min_net_voi, subject only to optional caller
        token/time budgets. Stops mathematically when no target has positive
        marginal net VoI.
        """
        if budget_tokens is not None:
            if isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int) or budget_tokens < 0:
                raise ValueError(f"budget_tokens must be an int >= 0, got {budget_tokens!r}")
        if budget_seconds is not None:
            budget_seconds = _validate_non_negative_float(budget_seconds, "budget_seconds")
        min_net_voi = _validate_finite_float(min_net_voi, "min_net_voi")
        valuations = [self.evaluate_target(t) for t in self._targets.values()]
        valuations.sort(
            key=lambda v: (-v.voi_per_cost, -v.net_voi, v.target_id),
        )

        positive = [v for v in valuations if v.net_voi > min_net_voi]
        non_positive = [v for v in valuations if v.net_voi <= min_net_voi]

        if not positive:
            _emit_voi_decision_effect(
                consumer_id="research_plan.voi_scout_manifest_consumer",
                activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator.select_next_batch",
                before=f"candidates={len(valuations)}:min_net_voi={min_net_voi}",
                after="stop:marginal_voi_below_cost:selected=0",
                receipt_id=(
                    f"voi_select:stop:marginal_voi_below_cost:"
                    f"candidates={len(valuations)}:skipped={len(valuations)}"
                ),
                effective=False,
                crashed=False,
                detail={
                    "action": "select_next_batch",
                    "selected_count": 0,
                    "skipped_count": len(valuations),
                    "should_stop": True,
                    "stop_reason": "marginal_voi_below_cost",
                },
            )
            return AllocationDecision(
                selected=[],
                skipped=valuations,
                should_stop=True,
                stop_reason="marginal_voi_below_cost",
                total_estimated_tokens=0,
                total_estimated_seconds=0.0,
                total_expected_voi=0.0,
                total_cost=0.0,
                calibration_mode=self.calibration_mode,
                jev_model=self.jev_model,
                jev_pricing_basis=self.jev_pricing_basis,
                jev_call_id=self.jev_call_id,
                jev_cost_usd=self.jev_cost_usd,
                jev_verdict=self.jev_verdict,
                jev_confidence=self.jev_confidence,
                jev_admission_decision=self.jev_admission_decision,
                jev_escalation_required=self.jev_escalation_required,
                jev_delta_receipt=self.jev_delta_receipt,
            )

        selected: list[TargetValuation] = []
        skipped: list[TargetValuation] = list(non_positive)
        used_tokens = 0
        used_seconds = 0.0

        for val in positive:
            fits_tokens = (
                budget_tokens is None
                or (used_tokens + val.estimated_tokens) <= budget_tokens
            )
            fits_seconds = (
                budget_seconds is None
                or (used_seconds + val.estimated_seconds) <= budget_seconds
            )
            if fits_tokens and fits_seconds:
                selected.append(val)
                used_tokens += val.estimated_tokens
                used_seconds += val.estimated_seconds
            else:
                skipped.append(val)

        if not selected:
            _emit_voi_decision_effect(
                consumer_id="research_plan.voi_scout_manifest_consumer",
                activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator.select_next_batch",
                before=f"candidates={len(valuations)}:positive={len(positive)}",
                after="stop:budget_exhausted:selected=0",
                receipt_id=(
                    f"voi_select:stop:budget_exhausted:"
                    f"candidates={len(valuations)}:skipped={len(valuations)}"
                ),
                effective=False,
                crashed=False,
                detail={
                    "action": "select_next_batch",
                    "selected_count": 0,
                    "skipped_count": len(valuations),
                    "should_stop": True,
                    "stop_reason": "budget_exhausted",
                },
            )
            return AllocationDecision(
                selected=[],
                skipped=valuations,
                should_stop=True,
                stop_reason="budget_exhausted",
                total_estimated_tokens=0,
                total_estimated_seconds=0.0,
                total_expected_voi=0.0,
                total_cost=0.0,
                calibration_mode=self.calibration_mode,
                jev_model=self.jev_model,
                jev_pricing_basis=self.jev_pricing_basis,
                jev_call_id=self.jev_call_id,
                jev_cost_usd=self.jev_cost_usd,
                jev_verdict=self.jev_verdict,
                jev_confidence=self.jev_confidence,
                jev_admission_decision=self.jev_admission_decision,
                jev_escalation_required=self.jev_escalation_required,
                jev_delta_receipt=self.jev_delta_receipt,
            )

        _emit_voi_decision_effect(
            consumer_id="research_plan.voi_scout_manifest_consumer",
            activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator.select_next_batch",
            before=f"candidates={len(valuations)}:positive={len(positive)}",
            after=f"selected={len(selected)}:skipped={len(skipped)}",
            receipt_id=(
                f"voi_select:batch:selected={len(selected)}:"
                f"skipped={len(skipped)}:est_tok={used_tokens}"
            ),
            effective=bool(selected),
            crashed=False,
            detail={
                "action": "select_next_batch",
                "selected_count": len(selected),
                "skipped_count": len(skipped),
                "should_stop": False,
                "stop_reason": None,
            },
        )
        return AllocationDecision(
            selected=selected,
            skipped=skipped,
            should_stop=False,
            stop_reason=None,
            total_estimated_tokens=used_tokens,
            total_estimated_seconds=used_seconds,
            total_expected_voi=sum(v.expected_voi for v in selected),
            total_cost=sum(v.total_cost for v in selected),
            calibration_mode=self.calibration_mode,
            jev_model=self.jev_model,
            jev_pricing_basis=self.jev_pricing_basis,
            jev_call_id=self.jev_call_id,
            jev_cost_usd=self.jev_cost_usd,
            jev_verdict=self.jev_verdict,
            jev_confidence=self.jev_confidence,
            jev_admission_decision=self.jev_admission_decision,
            jev_escalation_required=self.jev_escalation_required,
            jev_delta_receipt=self.jev_delta_receipt,
        )

    def observe(
        self,
        target_id: str,
        finding_signal: float,
        *,
        confidence: float = 0.85,
        actual_tokens: int | None = None,
        actual_seconds: float | None = None,
    ) -> ObservationResult:
        """Apply a Bayesian Beta posterior update and propagate to coupled neighbors."""
        if target_id not in self._targets:
            raise KeyError(f"Unknown scout target: {target_id!r}")

        target = self._targets[target_id]
        signal = _validate_probability(finding_signal, "finding_signal")
        conf = max(0.05, _validate_probability(confidence, "confidence"))
        if actual_tokens is not None:
            if isinstance(actual_tokens, bool) or not isinstance(actual_tokens, int) or actual_tokens < 0:
                raise ValueError(f"actual_tokens must be an int >= 0, got {actual_tokens!r}")
        if actual_seconds is not None:
            actual_seconds = _validate_non_negative_float(actual_seconds, "actual_seconds")

        prior_p = target.posterior_risk_prob
        prior_ent = target.entropy_bits

        # Effective pseudo-count strength scales with scout confidence
        strength = 4.0 * conf
        target.alpha = float(target.alpha or 1.0) + strength * signal
        target.beta = float(target.beta or 1.0) + strength * (1.0 - signal)
        target.observations += 1

        self.spent_tokens += (
            int(actual_tokens) if actual_tokens is not None else target.estimated_tokens
        )
        self.spent_seconds += (
            float(actual_seconds)
            if actual_seconds is not None
            else target.estimated_seconds
        )

        # Propagate correlated evidence to coupled neighbor modules
        neighbor_updates: dict[str, float] = {}
        if self.neighbor_coupling > 0.0:
            prop_strength = strength * self.neighbor_coupling
            for nid in target.neighbors:
                neighbor = self._targets.get(nid)
                if neighbor is None:
                    continue
                n_prior_ent = neighbor.entropy_bits
                neighbor.alpha = float(neighbor.alpha or 1.0) + prop_strength * signal
                neighbor.beta = float(neighbor.beta or 1.0) + prop_strength * (
                    1.0 - signal
                )
                neighbor_updates[nid] = n_prior_ent - neighbor.entropy_bits

        post_p = target.posterior_risk_prob
        post_ent = target.entropy_bits
        return ObservationResult(
            target_id=target_id,
            prior_risk_prob=prior_p,
            posterior_risk_prob=post_p,
            prior_entropy_bits=prior_ent,
            posterior_entropy_bits=post_ent,
            entropy_reduction_bits=prior_ent - post_ent,
            neighbor_updates=neighbor_updates,
        )

    def run_active_inference_loop(
        self,
        oracle_fn: Callable[[ScoutTarget], Any],
        *,
        budget_tokens: int | None = None,
        min_net_voi: float = 0.0,
        max_rounds: int | None = None,
        critical_target_ids: Sequence[str] | None = None,
    ) -> VoILoopResult:
        """Sequentially select and observe targets until VoI optimal stopping triggers.

        ``oracle_fn(target)`` may return:
        - ``float`` / ``int``: finding signal in ``[0.0, 1.0]``
        - ``(signal, confidence)`` tuple/list
        - ``dict`` with keys ``signal`` (or ``finding_signal``), optional
          ``confidence``, and optional ``actual_tokens`` / ``actual_seconds``.
        """
        if budget_tokens is not None:
            if isinstance(budget_tokens, bool) or not isinstance(budget_tokens, int) or budget_tokens < 0:
                raise ValueError(f"budget_tokens must be an int >= 0, got {budget_tokens!r}")
        min_net_voi = _validate_finite_float(min_net_voi, "min_net_voi")
        if max_rounds is not None:
            if isinstance(max_rounds, bool) or not isinstance(max_rounds, int) or max_rounds < 0:
                raise ValueError(f"max_rounds must be an int >= 0, got {max_rounds!r}")
        tokens_baseline_checklist = sum(
            t.estimated_tokens for t in self._targets.values()
        )
        scouted_ids: list[str] = []
        scouted_set: set[str] = set()
        observations: list[ObservationResult] = []
        tokens_used = 0
        rounds = 0
        stop_reason = "all_targets_scouted"
        marginal_voi = 0.0
        scouting_cost = 0.0

        while True:
            unscouted = [
                self.evaluate_target(t)
                for tid, t in self._targets.items()
                if tid not in scouted_set
            ]
            if not unscouted:
                stop_reason = "all_targets_scouted"
                marginal_voi = 0.0
                scouting_cost = 0.0
                break

            unscouted.sort(key=lambda v: (-v.voi_per_cost, -v.net_voi, v.target_id))
            positive = [v for v in unscouted if v.net_voi > min_net_voi]
            if not positive:
                best_rejected = max(
                    unscouted, key=lambda v: (v.net_voi, v.expected_voi, -v.total_cost)
                )
                stop_reason = "marginal_voi_below_cost"
                marginal_voi = best_rejected.expected_voi
                scouting_cost = best_rejected.total_cost
                break

            if max_rounds is not None and rounds >= max_rounds:
                stop_reason = "max_rounds_reached"
                marginal_voi = positive[0].expected_voi
                scouting_cost = positive[0].total_cost
                break

            remaining_budget = (
                None if budget_tokens is None else max(0, budget_tokens - tokens_used)
            )
            fitting = [
                v
                for v in positive
                if remaining_budget is None or v.estimated_tokens <= remaining_budget
            ]
            if not fitting:
                stop_reason = "budget_exhausted"
                marginal_voi = positive[0].expected_voi
                scouting_cost = positive[0].total_cost
                break

            chosen = fitting[0]
            target = self._targets[chosen.target_id]
            raw_result = oracle_fn(target)

            actual_tokens: int | None = None
            actual_seconds: float | None = None
            if isinstance(raw_result, dict):
                signal = float(
                    raw_result.get("signal", raw_result.get("finding_signal", 0.0))
                )
                confidence = float(
                    raw_result.get("confidence", self.scout_sensitivity)
                )
                if raw_result.get("actual_tokens") is not None:
                    actual_tokens = int(raw_result["actual_tokens"])
                if raw_result.get("actual_seconds") is not None:
                    actual_seconds = float(raw_result["actual_seconds"])
            elif isinstance(raw_result, (tuple, list)) and len(raw_result) >= 2:
                signal = float(raw_result[0])
                confidence = float(raw_result[1])
            else:
                signal = float(raw_result)
                confidence = self.scout_sensitivity

            obs = self.observe(
                chosen.target_id,
                signal,
                confidence=confidence,
                actual_tokens=actual_tokens,
                actual_seconds=actual_seconds,
            )
            observations.append(obs)
            scouted_ids.append(chosen.target_id)
            scouted_set.add(chosen.target_id)
            tokens_used += (
                actual_tokens if actual_tokens is not None else target.estimated_tokens
            )
            rounds += 1

        skipped_ids = sorted(tid for tid in self._targets if tid not in scouted_set)
        token_reduction_pct = (
            ((tokens_baseline_checklist - tokens_used) / tokens_baseline_checklist)
            * 100.0
            if tokens_baseline_checklist > 0
            else 0.0
        )
        if critical_target_ids:
            crit_set = set(critical_target_ids)
            dependency_recall = len(crit_set & scouted_set) / len(crit_set)
        elif self._targets:
            dependency_recall = len(scouted_set) / len(self._targets)
        else:
            dependency_recall = 1.0

        remaining_after = (
            None if budget_tokens is None else max(0, budget_tokens - tokens_used)
        )
        final_decision = self.select_next_batch(
            budget_tokens=remaining_after,
            min_net_voi=min_net_voi,
        )
        receipt = StoppingReceipt(
            stopped=True,
            stop_reason=stop_reason,
            marginal_voi=marginal_voi,
            scouting_cost=scouting_cost,
            tokens_used=tokens_used,
            tokens_baseline_checklist=tokens_baseline_checklist,
            token_reduction_pct=token_reduction_pct,
            dependency_recall=dependency_recall,
            receipt_kind="deterministic_offline_parity",
        )
        loop_effective = bool(
            (max_rounds is None or max_rounds > 0)
            and rounds > 0
            and len(scouted_ids) > 0
        )
        _emit_voi_decision_effect(
            consumer_id="research_plan.voi_scout_manifest_consumer",
            activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator.run_active_inference_loop",
            before=f"targets={len(self._targets)}:max_rounds={max_rounds}",
            after=f"stop:{stop_reason}:scouted={len(scouted_ids)}:rounds={rounds}",
            receipt_id=(
                f"voi_loop:stop:{stop_reason}:rounds={rounds}:"
                f"scouted={len(scouted_ids)}:skipped={len(skipped_ids)}"
            ),
            effective=loop_effective,
            crashed=False,
            detail={
                "action": "run_active_inference_loop",
                "rounds": rounds,
                "scouted_count": len(scouted_ids),
                "skipped_count": len(skipped_ids),
                "should_stop": True,
                "stop_reason": stop_reason,
            },
        )
        return VoILoopResult(
            scouted_target_ids=scouted_ids,
            skipped_target_ids=skipped_ids,
            rounds=rounds,
            observations=observations,
            stopping_receipt=receipt,
            final_decision=final_decision,
        )

    def design_verification_experiment(
        self,
        initial_risk_prob: float,
        observe_fn: Callable[[Any], bool] | None = None,
        *,
        domain: str = "scout_allocation",
        probes: Sequence[Any] | None = None,
        record_activation: bool = False,
        ops_dir: Path | str | None = None,
    ) -> Any:
        """Design (and optionally execute) a sequential VoI verification experiment."""
        init_risk = _validate_probability(initial_risk_prob, "initial_risk_prob")
        from fractalpus.voi_planner.active_experiment_designer import (
            ActiveExperimentDesigner,
        )

        consumer_id = "voi_planner.allocator.VoIScoutAllocator"
        designer = ActiveExperimentDesigner(
            probes=probes,
            conformal_crc=self.conformal_crc,
        )
        if observe_fn is None:
            preview = designer.design_plan_preview(init_risk, domain=domain)
            if record_activation:
                _emit_voi_decision_effect(
                    consumer_id=consumer_id,
                    activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator.design_verification_experiment",
                    before=f"initial_risk_prob={init_risk:.6f}:domain={domain}",
                    after=f"preview:domain={domain}",
                    receipt_id=f"voi_experiment_preview:{domain}:{init_risk:.6f}",
                    effective=True,
                    crashed=False,
                    provenance="live_execution",
                    ops_dir=ops_dir,
                    detail={
                        "action": "design_verification_experiment",
                        "mode": "preview",
                        "domain": domain,
                    },
                )
            return preview

        receipt = designer.run_sequential_plan(
            init_risk,
            observe_fn,
            domain=domain,
            record_activation=False,
            ops_dir=ops_dir,
        )
        dc = getattr(receipt, "decision_contract", None)
        if isinstance(dc, dict):
            dc["identified_consumer"] = consumer_id
        if record_activation:
            _emit_voi_decision_effect(
                consumer_id=consumer_id,
                activation_mechanism="fractalpus.voi_planner.allocator:VoIScoutAllocator.design_verification_experiment",
                before=f"initial_risk_prob={float(initial_risk_prob):.6f}:domain={domain}",
                after=f"sequential_plan:domain={domain}",
                receipt_id=f"voi_experiment_run:{domain}:{float(initial_risk_prob):.6f}",
                effective=True,
                crashed=False,
                provenance="live_execution",
                ops_dir=ops_dir,
                detail={
                    "action": "design_verification_experiment",
                    "mode": "sequential_plan",
                    "domain": domain,
                },
            )
        return receipt

    def schedule_smartscript_dispatch(
        self,
        *,
        task_id: str,
        uncertainty: float,
        risk: float = 0.0,
        irreversible: bool = False,
        value_weight: float = 1.0,
        estimated_complexity: float = 1.0,
        budget: Any = None,
        backpressure: Any = None,
        tier_history: Any = None,
        provenance_mode: str = "dry_run",
    ) -> dict[str, Any]:
        """Dispatch a task through the 4-tier cost-aware VOI SmartScript scheduler."""
        from fractalpus.voi_planner.cost_aware_scheduler import (
            CostAwareVOIScheduler,
            DispatchTask,
            ProvenanceMode,
        )

        scheduler = CostAwareVOIScheduler(
            tier_history=tier_history,
            provenance_mode=ProvenanceMode(provenance_mode),
        )
        task = DispatchTask(
            task_id=task_id,
            uncertainty=uncertainty,
            risk=risk,
            irreversible=irreversible,
            value_weight=value_weight,
            estimated_complexity=estimated_complexity,
        )
        receipt = scheduler.schedule(
            task,
            budget=budget,
            backpressure=backpressure,
            provenance_mode=ProvenanceMode(provenance_mode),
        )
        return receipt.to_dict()

    def format_markdown(self, decision: AllocationDecision) -> str:
        """Render a crisp /research-plan scout allocation schedule in Markdown."""
        lines: list[str] = [
            "# Active-Inference VoI Scout Allocation Plan",
            "",
            f"- **Calibration Mode:** `{decision.calibration_mode}` "
            f"(model: `{decision.jev_model}`, pricing: `{decision.jev_pricing_basis}`)",
            f"- **Should Stop:** `{decision.should_stop}`"
            + (f" (`{decision.stop_reason}`)" if decision.stop_reason else ""),
            f"- **Selected Scouts:** `{len(decision.selected)}` "
            f"| **Estimated Tokens:** `{decision.total_estimated_tokens}` "
            f"| **Expected VoI:** `{decision.total_expected_voi:.4f}` "
            f"| **Total Cost:** `{decision.total_cost:.4f}`",
            "",
        ]
        if decision.selected:
            lines.extend(
                [
                    "## Selected Parallel Read-Only Scouts (Ranked by VoI / Cost)",
                    "",
                    "| Rank | Target | Posterior Risk | EIG (bits) | Expected VoI | Cost | Net VoI | VoI/Cost |",
                    "|---:|---|---:|---:|---:|---:|---:|---:|",
                ]
            )
            for idx, v in enumerate(decision.selected, start=1):
                lines.append(
                    f"| {idx} | `{v.target_id}` | {v.posterior_risk_prob:.3f} | "
                    f"{v.eig_bits:.3f} | {v.expected_voi:.4f} | {v.total_cost:.4f} | "
                    f"{v.net_voi:.4f} | {v.voi_per_cost:.2f} |"
                )
            lines.append("")
        else:
            lines.extend(
                [
                    "## Optimal Stopping Triggered",
                    "",
                    f"Scouting stopped (`{decision.stop_reason}`): no remaining target has "
                    "positive marginal Value-of-Information above observation cost.",
                    "",
                ]
            )
        return "\n".join(lines)


from fractalpus.voi_planner.manifest_compiler import (  # noqa: E402, F401
    compile_voi_scout_manifest,
)
