"""Trace-Mined & Interactive Workflow-to-Hybrid-SmartScript Compiler.

Pure Python 3.10+ stdlib module reusing ``fractalpus.smartscripts.dag`` and
``fractalpus.octopus_ledger.emitter`` (fail-open) to compile single traces,
multi-trace bundles, or raw DAG dicts into validated, Bucket-A-safe,
canonical ``smartscript.v2`` Hybrid DAGs.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shlex
from typing import Any

from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    PROVENANCE_LIVE,
    record_organ_activation,
)
from fractalpus.smartscripts.dag import (
    ALLOWED_JEV_WIRE_TYPES,
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    DagValidationError,
    _check_g9_no_timer_triggers,
    canonical_json_dumps,
    compile_dag,
    resolve_embedded_s2_default_model,
)

# ---------------------------------------------------------------------------
# 1. Public Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = PLAN_SCHEMA_VERSION
HYBRID_COMPILER_VERSION: str = "1.0"
ORGAN_ID: str = "fractalpus.smartscripts.hybrid_workflow_compiler"
CONSUMER_ID: str = "fractalpus.cli.smartscript_compile"

GEAR_BLOOD_S0: str = "blood_s0"
GEAR_JEV_S1: str = "jev_s1"
GEAR_EMBEDDED_S2: str = "embedded_s2"
GEAR_AGENTIC_ESCALATE: str = "agentic_escalate"

VALID_GEARS: tuple[str, ...] = (
    GEAR_BLOOD_S0,
    GEAR_JEV_S1,
    GEAR_EMBEDDED_S2,
    GEAR_AGENTIC_ESCALATE,
)

GEAR_TO_DAG_KIND: dict[str, str] = {
    GEAR_BLOOD_S0: "det",
    GEAR_JEV_S1: "jev_s1",
    GEAR_EMBEDDED_S2: "embedded_s2",
    GEAR_AGENTIC_ESCALATE: "escalate_s2",
}

_DAG_KIND_TO_GEAR: dict[str, str] = {
    "det": GEAR_BLOOD_S0,
    "command": GEAR_BLOOD_S0,
    "shell": GEAR_BLOOD_S0,
    "tool": GEAR_BLOOD_S0,
    "call": GEAR_BLOOD_S0,
    "seq": GEAR_BLOOD_S0,
    "parallel": GEAR_BLOOD_S0,
    "map": GEAR_BLOOD_S0,
    "try_fallback": GEAR_BLOOD_S0,
    "jev_s1": GEAR_JEV_S1,
    "jev": GEAR_JEV_S1,
    "branch": GEAR_JEV_S1,
    "embedded_s2": GEAR_EMBEDDED_S2,
    "llm_s2": GEAR_EMBEDDED_S2,
    "escalate_s2": GEAR_AGENTIC_ESCALATE,
    "agentic_escalate": GEAR_AGENTIC_ESCALATE,
    "escalate": GEAR_AGENTIC_ESCALATE,
}

_GEAR_ALIASES: dict[str, str] = {
    "blood_s0": GEAR_BLOOD_S0,
    "det": GEAR_BLOOD_S0,
    "s0": GEAR_BLOOD_S0,
    "jev_s1": GEAR_JEV_S1,
    "jev": GEAR_JEV_S1,
    "s1": GEAR_JEV_S1,
    "embedded_s2": GEAR_EMBEDDED_S2,
    "llm_s2": GEAR_EMBEDDED_S2,
    "s2": GEAR_EMBEDDED_S2,
    "agentic_escalate": GEAR_AGENTIC_ESCALATE,
    "escalate_s2": GEAR_AGENTIC_ESCALATE,
    "escalate": GEAR_AGENTIC_ESCALATE,
}

DEFAULT_JEV_MODEL: str = "jev-1.16.0"
DEFAULT_EMBEDDED_S2_MODEL: str = resolve_embedded_s2_default_model()

VALID_EDGE_CONDITION_TYPES: frozenset[str] = frozenset(
    {
        "always",
        "on_success",
        "on_failure",
        "noul",
        "choice",
        "score",
        "box",
        "escalate",
        "confidence_below",
    }
)

VALID_PARAM_TYPES: frozenset[str] = frozenset(
    {"str", "int", "float", "bool", "path", "enum"}
)

_JEV_CONDITION_TYPES: frozenset[str] = frozenset({"noul", "choice", "score", "box"})
_ESCALATE_CONDITION_TYPES: frozenset[str] = frozenset({"escalate", "confidence_below"})

__all__ = [
    "SCHEMA_VERSION",
    "HYBRID_COMPILER_VERSION",
    "ORGAN_ID",
    "CONSUMER_ID",
    "GEAR_BLOOD_S0",
    "GEAR_JEV_S1",
    "GEAR_EMBEDDED_S2",
    "GEAR_AGENTIC_ESCALATE",
    "VALID_GEARS",
    "GEAR_TO_DAG_KIND",
    "DEFAULT_JEV_MODEL",
    "DEFAULT_EMBEDDED_S2_MODEL",
    "VALID_EDGE_CONDITION_TYPES",
    "VALID_PARAM_TYPES",
    "HybridCompilerError",
    "BucketAViolationError",
    "DagSchemaValidationError",
    "TemplateParam",
    "HybridEdge",
    "HybridNode",
    "HybridValidationResult",
    "HybridCompileResult",
    "classify_step_gear",
    "scan_bucket_a_violations",
    "detect_cycles",
    "validate_hybrid_dag",
    "generalize_multi_trace",
    "emit_compiler_telemetry",
    "compile_workflow",
    "validate_workflow",
    "explain_workflow",
]

# ---------------------------------------------------------------------------
# 2. Exceptions
# ---------------------------------------------------------------------------


class HybridCompilerError(ValueError):
    """Base error raised by the hybrid workflow compiler."""

    def __init__(
        self,
        message: str,
        *,
        diagnostics: Sequence[Mapping[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.diagnostics: list[dict[str, Any]] = [
            dict(item) for item in (diagnostics or ())
        ]


class BucketAViolationError(HybridCompilerError):
    """Raised when a workflow fails Bucket-A static safety rails."""


class DagSchemaValidationError(HybridCompilerError):
    """Raised when a compiled or input Hybrid DAG fails schema/cycle/edge validation."""


# ---------------------------------------------------------------------------
# 3. Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemplateParam:
    """Typed parameter extracted during multi-trace generalization."""

    name: str
    param_type: str
    default: Any
    values_seen: tuple[Any, ...] = ()
    constraints: dict[str, Any] = field(default_factory=dict)
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "param_type": self.param_type,
            "default": copy.deepcopy(self.default),
            "values_seen": [copy.deepcopy(v) for v in self.values_seen],
            "constraints": copy.deepcopy(dict(self.constraints)),
            "description": self.description,
        }


@dataclass(frozen=True)
class HybridEdge:
    """Typed conditional edge between two Hybrid DAG nodes."""

    source: str
    target: str
    condition_type: str = "always"
    condition_expr: str | None = None
    input_binding: str | None = None
    output_binding: str | None = None
    value_type: str = "any"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "condition_type": self.condition_type,
            "condition_expr": self.condition_expr,
            "input_binding": self.input_binding,
            "output_binding": self.output_binding,
            "value_type": self.value_type,
            "metadata": copy.deepcopy(dict(self.metadata)),
        }


@dataclass(frozen=True)
class HybridNode:
    """Classified hybrid workflow node before/alongside canonical DAG lowering."""

    id: str
    gear: str
    dag_kind: str
    label: str
    command: str | None = None
    tool: str | None = None
    prompt: str | None = None
    wire_type: str | None = None
    model: str | None = None
    depends_on: tuple[str, ...] = ()
    input_schema: dict[str, Any] = field(default_factory=dict)
    output_schema: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    confidence: float | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "gear": self.gear,
            "dag_kind": self.dag_kind,
            "label": self.label,
            "command": self.command,
            "tool": self.tool,
            "prompt": self.prompt,
            "wire_type": self.wire_type,
            "model": self.model,
            "depends_on": list(self.depends_on),
            "input_schema": copy.deepcopy(dict(self.input_schema)),
            "output_schema": copy.deepcopy(dict(self.output_schema)),
            "params": copy.deepcopy(dict(self.params)),
            "metadata": copy.deepcopy(dict(self.metadata)),
            "confidence": self.confidence,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class HybridValidationResult:
    """Structured result of ``validate_hybrid_dag``."""

    valid: bool
    errors: tuple[dict[str, Any], ...] = ()
    warnings: tuple[dict[str, Any], ...] = ()
    bucket_a_violations: tuple[dict[str, Any], ...] = ()
    cycle_paths: tuple[tuple[str, ...], ...] = ()
    topo_order: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "errors": [copy.deepcopy(e) for e in self.errors],
            "warnings": [copy.deepcopy(w) for w in self.warnings],
            "bucket_a_violations": [copy.deepcopy(v) for v in self.bucket_a_violations],
            "cycle_paths": [list(p) for p in self.cycle_paths],
            "topo_order": list(self.topo_order),
        }


@dataclass(frozen=True)
class HybridCompileResult:
    """Result envelope returned by ``compile_workflow``."""

    ok: bool
    workflow_id: str
    schema_version: str
    dag: dict[str, Any] | None
    edges: tuple[dict[str, Any], ...] = ()
    parameters: tuple[dict[str, Any], ...] = ()
    gear_summary: dict[str, int] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    bucket_a_violations: tuple[dict[str, Any], ...] = ()
    telemetry: dict[str, Any] = field(default_factory=dict)
    canonical_hash: str | None = None
    template_generalized: bool = False
    source_trace_count: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "workflow_id": self.workflow_id,
            "schema_version": self.schema_version,
            "dag": copy.deepcopy(self.dag) if self.dag is not None else None,
            "edges": [copy.deepcopy(e) for e in self.edges],
            "parameters": [copy.deepcopy(p) for p in self.parameters],
            "gear_summary": dict(self.gear_summary),
            "validation": copy.deepcopy(dict(self.validation)),
            "bucket_a_violations": [copy.deepcopy(v) for v in self.bucket_a_violations],
            "telemetry": copy.deepcopy(dict(self.telemetry)),
            "canonical_hash": self.canonical_hash,
            "template_generalized": self.template_generalized,
            "source_trace_count": self.source_trace_count,
        }


# ---------------------------------------------------------------------------
# 4. Internal Helpers
# ---------------------------------------------------------------------------

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_PARAM_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}")

_JEV_KEYWORDS: tuple[str, ...] = (
    "branch",
    "gate",
    "decision",
    "decide",
    "triage",
    "classify",
    "classifier",
    "route",
    "routing",
    "judge",
    "verdict",
    "check_yes_no",
    "yes_no",
    "binary_gate",
    "score",
    "scoring",
    "rank",
    "bbox",
    "locate_box",
    "bounding_box",
    "jev",
)

_S2_KEYWORDS: tuple[str, ...] = (
    "synthesize",
    "synthesis",
    "summarize",
    "summary",
    "summarise",
    "prose",
    "draft",
    "explain",
    "explanation",
    "rewrite",
    "analyze",
    "analyse",
    "analysis",
    "plan",
    "planning",
    "report",
    "compose",
    "author",
    "narrative",
    "llm",
    "generate_text",
    "write_summary",
)

_ESCALATE_KEYWORDS: tuple[str, ...] = (
    "escalate",
    "agentic",
    "open_ended",
    "open-ended",
    "novel",
    "ambiguous",
    "investigate",
    "debug_unknown",
    "manual_agent",
    "subagent",
    "remediate",
)

_DET_TOOLS: frozenset[str] = frozenset(
    {
        "shell",
        "bash",
        "sh",
        "pwsh",
        "powershell",
        "cmd",
        "exec",
        "run_command",
        "python",
        "python3",
        "pytest",
        "ruff",
        "mypy",
        "cargo",
        "rustc",
        "npm",
        "npx",
        "node",
        "go",
        "git",
        "grep",
        "rg",
        "glob",
        "find",
        "read",
        "read_file",
        "write",
        "write_file",
        "edit",
        "edit_file",
        "fs",
        "ast",
        "lint",
        "test",
        "build",
        "compile",
        "cat",
        "ls",
        "echo",
        "jq",
        "blood",
    }
)


def _slugify_id(raw: Any, fallback: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return fallback
    cleaned = _SAFE_ID_RE.sub("_", text).strip("_")
    return cleaned or fallback


def _extract_confidence(step: Mapping[str, Any]) -> float | None:
    raw = step.get("confidence")
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    return None


def _is_truthy_flag(step: Mapping[str, Any], *keys: str) -> bool:
    for key in keys:
        if bool(step.get(key)):
            return True
    meta = step.get("metadata")
    if isinstance(meta, Mapping):
        for key in keys:
            if bool(meta.get(key)):
                return True
    return False


def _infer_jev_wire_type(step: Mapping[str, Any], text_blob: str) -> str:
    raw_wt = step.get("wire_type")
    if isinstance(raw_wt, str) and raw_wt.strip().lower() in ALLOWED_JEV_WIRE_TYPES:
        return raw_wt.strip().lower()
    spec = step.get("spec")
    if isinstance(spec, Mapping):
        swt = spec.get("wire_type")
        if isinstance(swt, str) and swt.strip().lower() in ALLOWED_JEV_WIRE_TYPES:
            return swt.strip().lower()

    if any(tok in text_blob for tok in ("box", "bbox", "bounding", "coords", "region", "locate")):
        return "box"
    if any(tok in text_blob for tok in ("score", "rating", "rubric", "priority_score", "rank")):
        return "score"
    if any(
        tok in text_blob
        for tok in ("noul", "yes_no", "yes/no", "bool", "boolean", "binary", "is_", "should_", "pass_fail")
    ):
        return "noul"
    return "choice"


def _step_text_blob(step: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in ("kind", "type", "action", "tool", "tool_name", "label", "name", "description", "prompt", "prompt_template", "decision_type", "output_type"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip().lower())
    tags = step.get("tags")
    if isinstance(tags, (list, tuple, set)):
        for t in tags:
            if isinstance(t, str):
                parts.append(t.strip().lower())
    return " ".join(parts)


# ---------------------------------------------------------------------------
# 5. Gear Classification
# ---------------------------------------------------------------------------


def classify_step_gear(step: Mapping[str, Any]) -> dict[str, Any]:
    """Classify a workflow step into one of the four Hybrid SmartScript gears.

    Returns a dict with keys: ``gear``, ``dag_kind``, ``model``, ``wire_type``,
    ``reason``, ``confidence``.
    """
    if not isinstance(step, Mapping):
        raise HybridCompilerError(f"step must be a mapping, got {type(step).__name__}")

    confidence = _extract_confidence(step)
    text_blob = _step_text_blob(step)
    raw_kind = str(step.get("kind") or step.get("type") or "").strip().lower()
    raw_tool = str(step.get("tool") or step.get("tool_name") or "").strip().lower()
    raw_model = step.get("model")
    custom_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

    # Low confidence ALWAYS routes to agentic_escalate.
    if confidence is not None and confidence < 0.6:
        return {
            "gear": GEAR_AGENTIC_ESCALATE,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_AGENTIC_ESCALATE],
            "model": custom_model,
            "wire_type": None,
            "reason": f"low_confidence:{confidence:.3f}<0.6",
            "confidence": confidence,
        }

    # Explicit gear override honored (with canonical aliases).
    raw_gear = step.get("gear")
    if isinstance(raw_gear, str) and raw_gear.strip():
        norm_gear = _GEAR_ALIASES.get(raw_gear.strip().lower())
        if norm_gear is None:
            raise HybridCompilerError(
                f"Unknown gear override {raw_gear!r}; valid gears={VALID_GEARS}"
            )
        if norm_gear == GEAR_JEV_S1:
            return {
                "gear": GEAR_JEV_S1,
                "dag_kind": GEAR_TO_DAG_KIND[GEAR_JEV_S1],
                "model": DEFAULT_JEV_MODEL,
                "wire_type": _infer_jev_wire_type(step, text_blob),
                "reason": "explicit_gear_override",
                "confidence": confidence,
            }
        if norm_gear == GEAR_EMBEDDED_S2:
            return {
                "gear": GEAR_EMBEDDED_S2,
                "dag_kind": GEAR_TO_DAG_KIND[GEAR_EMBEDDED_S2],
                "model": custom_model or DEFAULT_EMBEDDED_S2_MODEL,
                "wire_type": None,
                "reason": "explicit_gear_override",
                "confidence": confidence,
            }
        if norm_gear == GEAR_AGENTIC_ESCALATE:
            return {
                "gear": GEAR_AGENTIC_ESCALATE,
                "dag_kind": GEAR_TO_DAG_KIND[GEAR_AGENTIC_ESCALATE],
                "model": custom_model,
                "wire_type": None,
                "reason": "explicit_gear_override",
                "confidence": confidence,
            }
        return {
            "gear": GEAR_BLOOD_S0,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_BLOOD_S0],
            "model": None,
            "wire_type": None,
            "reason": "explicit_gear_override",
            "confidence": confidence,
        }

    # Agentic escalation flags / kinds / unresolved failures.
    if _is_truthy_flag(step, "novel", "ambiguous", "escalate", "requires_agent"):
        return {
            "gear": GEAR_AGENTIC_ESCALATE,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_AGENTIC_ESCALATE],
            "model": custom_model,
            "wire_type": None,
            "reason": "escalation_flag",
            "confidence": confidence,
        }

    if raw_kind in {"escalate", "escalate_s2", "agentic", "agentic_escalate", "agent"}:
        return {
            "gear": GEAR_AGENTIC_ESCALATE,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_AGENTIC_ESCALATE],
            "model": custom_model,
            "wire_type": None,
            "reason": f"escalation_kind:{raw_kind}",
            "confidence": confidence,
        }

    error_text = str(step.get("error") or step.get("failure_reason") or "").strip().lower()
    exit_code = step.get("exit_code")
    failed = (
        step.get("ok") is False
        or (isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0)
    )
    if failed and (
        bool(step.get("unresolved"))
        or any(tok in error_text for tok in ("unknown", "ambiguous", "unresolved", "unhandled"))
    ):
        return {
            "gear": GEAR_AGENTIC_ESCALATE,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_AGENTIC_ESCALATE],
            "model": custom_model,
            "wire_type": None,
            "reason": "unresolved_ambiguous_failure",
            "confidence": confidence,
        }

    if any(kw in text_blob for kw in _ESCALATE_KEYWORDS) and not step.get("command"):
        return {
            "gear": GEAR_AGENTIC_ESCALATE,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_AGENTIC_ESCALATE],
            "model": custom_model,
            "wire_type": None,
            "reason": "escalation_keyword",
            "confidence": confidence,
        }

    # Jev S1: calibrated yes/no, choice, score, box decision/gate/triage/classify steps.
    if (
        raw_kind in {"jev", "jev_s1", "branch", "gate", "decision", "triage", "classify", "judge"}
        or (
            isinstance(step.get("wire_type"), str)
            and step["wire_type"].strip().lower() in ALLOWED_JEV_WIRE_TYPES
        )
        or (not step.get("command") and any(kw in text_blob for kw in _JEV_KEYWORDS))
    ):
        wire_type = _infer_jev_wire_type(step, text_blob)
        return {
            "gear": GEAR_JEV_S1,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_JEV_S1],
            "model": DEFAULT_JEV_MODEL,
            "wire_type": wire_type,
            "reason": f"calibrated_decision:{wire_type}",
            "confidence": confidence,
        }

    # Embedded S2: synthesis, summarization, prose, draft, explain, rewrite, analyze, plan, llm.
    has_prompt = bool(
        (isinstance(step.get("prompt"), str) and step["prompt"].strip())
        or (isinstance(step.get("prompt_template"), str) and step["prompt_template"].strip())
    )
    if (
        raw_kind in {"embedded_s2", "llm_s2", "llm", "synthesis", "summarize", "summary", "prose", "draft", "explain", "rewrite", "analyze", "plan"}
        or (has_prompt and not step.get("command"))
        or (not step.get("command") and any(kw in text_blob for kw in _S2_KEYWORDS))
    ):
        return {
            "gear": GEAR_EMBEDDED_S2,
            "dag_kind": GEAR_TO_DAG_KIND[GEAR_EMBEDDED_S2],
            "model": custom_model or DEFAULT_EMBEDDED_S2_MODEL,
            "wire_type": None,
            "reason": "embedded_s2_synthesis",
            "confidence": confidence,
        }

    # Default: deterministic Blood S0 ($0).
    reason = "deterministic_command" if step.get("command") else (
        f"deterministic_tool:{raw_tool}" if raw_tool in _DET_TOOLS else "deterministic_default"
    )
    return {
        "gear": GEAR_BLOOD_S0,
        "dag_kind": GEAR_TO_DAG_KIND[GEAR_BLOOD_S0],
        "model": None,
        "wire_type": None,
        "reason": reason,
        "confidence": confidence,
    }


# ---------------------------------------------------------------------------
# 6. Bucket-A Static Safety Rail Scanner
# ---------------------------------------------------------------------------

_FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "env_file",
        re.compile(
            r"(?<![A-Za-z0-9_./-])\.env(?:\.[A-Za-z0-9_-]+)?(?![A-Za-z0-9_.-])",
            re.IGNORECASE,
        ),
    ),
    (
        "private_key_ext",
        re.compile(
            r"(?<![A-Za-z0-9_])[A-Za-z0-9_.-]+\.(?:pem|key|p12|pfx)(?![A-Za-z0-9_.-])",
            re.IGNORECASE,
        ),
    ),
    (
        "ssh_dir_or_key",
        re.compile(
            r"(?<![A-Za-z0-9_.-])(?:\.ssh(?:[\\/]|$|\s)|id_(?:rsa|ed25519|ecdsa|dsa)(?![A-Za-z0-9_.-]))",
            re.IGNORECASE,
        ),
    ),
    (
        "credentials_file",
        re.compile(
            r"(?<![A-Za-z0-9_.-])(?:application_default_credentials\.json|credentials\.json|\.aws(?:[\\/]|$|\s)|\.netrc|\.npmrc|\.pypirc)(?![A-Za-z0-9_.-])",
            re.IGNORECASE,
        ),
    ),
    (
        "secrets_dir",
        re.compile(r"(?<![A-Za-z0-9_.-])secrets[\\/]", re.IGNORECASE),
    ),
)

_SECRET_LITERAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    (
        "pem_private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b"),
    ),
)

_DESTRUCTIVE_DELETE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "rm_rf",
        re.compile(
            r"(?<![A-Za-z0-9_])rm\s+(?:(?:-\w*r\w*f\w*|-\w*f\w*r\w*)|(?:-\w*r\w*|--recursive)\s+(?:-\w*f\w*|--force)|(?:-\w*f\w*|--force)\s+(?:-\w*r\w*|--recursive))(?=\s|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "shutil_rmtree",
        re.compile(r"(?<![A-Za-z0-9_])shutil\.rmtree\s*\("),
    ),
    (
        "remove_item_recurse_force",
        re.compile(
            r"(?<![A-Za-z0-9_])Remove-Item\b(?=[^\n]*-Recurse\b)(?=[^\n]*-Force\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "rd_s_q",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:rd|rmdir)\s+(?=[^\n]*/s\b)(?=[^\n]*/q\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "del_s_q",
        re.compile(
            r"(?<![A-Za-z0-9_])del\s+(?=[^\n]*/s\b)(?=[^\n]*/q\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "mkfs",
        re.compile(r"(?<![A-Za-z0-9_])mkfs(?:\.[A-Za-z0-9_-]+)?(?=\s|$)", re.IGNORECASE),
    ),
    (
        "dd_if",
        re.compile(r"(?<![A-Za-z0-9_])dd\s+if=", re.IGNORECASE),
    ),
)

_GIT_FORCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "git_push_force",
        re.compile(
            r"(?<![A-Za-z0-9_])git\s+push\b[^\n]*(?:--force-with-lease|--force|(?<!\S)-f(?=\s|$))",
            re.IGNORECASE,
        ),
    ),
    (
        "git_push_plus_ref",
        re.compile(
            r"(?<![A-Za-z0-9_])git\s+push\s+[A-Za-z0-9._:/-]+\s+\+[A-Za-z0-9._:/-]+",
            re.IGNORECASE,
        ),
    ),
    (
        "git_reset_hard",
        re.compile(r"(?<![A-Za-z0-9_])git\s+reset\b[^\n]*--hard(?=\s|$)", re.IGNORECASE),
    ),
    (
        "git_filter_branch_or_repo",
        re.compile(r"(?<![A-Za-z0-9_])git\s+filter-(?:branch|repo)(?=\s|$)", re.IGNORECASE),
    ),
    (
        "git_rebase_interactive",
        re.compile(
            r"(?<![A-Za-z0-9_])git\s+rebase\b[^\n]*(?:--interactive|(?<!\S)-i(?=\s|$))",
            re.IGNORECASE,
        ),
    ),
    (
        "git_commit_amend",
        re.compile(r"(?<![A-Za-z0-9_])git\s+commit\b[^\n]*--amend(?=\s|$)", re.IGNORECASE),
    ),
)

_NO_VERIFY_RE = re.compile(r"(?<![A-Za-z0-9_-])--no-verify(?![A-Za-z0-9_-])", re.IGNORECASE)

_DANGEROUS_EXEC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("eval_call", re.compile(r"(?<![A-Za-z0-9_])eval\s*\(")),
    ("exec_call", re.compile(r"(?<![A-Za-z0-9_])exec\s*\(")),
    (
        "curl_wget_pipe_shell",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:curl|wget)\b[^\n|]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh)(?=\s|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "iwr_pipe_iex",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:iwr|Invoke-WebRequest)\b[^\n|]*\|\s*(?:iex|Invoke-Expression)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "invoke_expression",
        re.compile(r"(?<![A-Za-z0-9_])Invoke-Expression\b", re.IGNORECASE),
    ),
)


def _redact_secret(text: str) -> str:
    if len(text) <= 8:
        return "[REDACTED]"
    return f"{text[:4]}...[REDACTED]"


_EXEC_OR_PATH_KEYS: frozenset[str] = frozenset(
    {
        "command",
        "argv",
        "args",
        "cmd",
        "script",
        "code",
        "path",
        "file",
        "file_path",
        "target_path",
        "paths",
        "env_file",
        "cwd",
        "env",
    }
)
_DESCRIPTIVE_KEYS: frozenset[str] = frozenset(
    {"label", "description", "reason", "summary", "workflow_id", "id", "title", "name"}
)


def _load_extra_forbidden_patterns(
    repo_root: Path | None,
) -> tuple[list[re.Pattern[str]], list[dict[str, Any]]]:
    if repo_root is None:
        return [], []
    cfg_path = Path(repo_root) / "fractalpus.config.json"
    if not cfg_path.is_file():
        return [], []
    try:
        import json

        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], [
            {
                "code": "invalid_config_json",
                "category": "config_error",
                "node_id": None,
                "evidence": str(cfg_path.name),
                "message": f"Failed to parse fractalpus.config.json: {exc}",
            }
        ]
    if not isinstance(data, Mapping):
        return [], []
    rails = data.get("safety_rails")
    if not isinstance(rails, Mapping):
        return [], []
    raw_patterns = rails.get("forbidden_path_patterns")
    if raw_patterns is None:
        return [], []
    if not isinstance(raw_patterns, Sequence) or isinstance(raw_patterns, (str, bytes)):
        return [], [
            {
                "code": "invalid_forbidden_path_patterns_type",
                "category": "config_error",
                "node_id": None,
                "evidence": type(raw_patterns).__name__,
                "message": "safety_rails.forbidden_path_patterns must be a list of regex strings",
            }
        ]
    compiled: list[re.Pattern[str]] = []
    config_errors: list[dict[str, Any]] = []
    for idx, pat in enumerate(raw_patterns):
        if not isinstance(pat, str) or not pat.strip():
            config_errors.append(
                {
                    "code": "invalid_forbidden_path_regex",
                    "category": "config_error",
                    "node_id": None,
                    "evidence": repr(pat)[:120],
                    "message": f"Invalid non-string or empty pattern at index {idx} in safety_rails.forbidden_path_patterns",
                }
            )
            continue
        try:
            compiled.append(re.compile(pat, re.IGNORECASE))
        except re.error as exc:
            config_errors.append(
                {
                    "code": "invalid_forbidden_path_regex",
                    "category": "config_error",
                    "node_id": None,
                    "evidence": pat[:120],
                    "message": f"Invalid regex at index {idx} in safety_rails.forbidden_path_patterns: {exc}",
                }
            )
    return compiled, config_errors


def _scan_string_bucket_a(
    text: str,
    *,
    node_id: str | None,
    extra_path_patterns: Sequence[re.Pattern[str]],
    out: list[dict[str, Any]],
    secret_literals_only: bool = False,
) -> None:
    if not text:
        return

    for code, pattern in _SECRET_LITERAL_PATTERNS:
        m = pattern.search(text)
        if m:
            out.append(
                {
                    "code": code,
                    "category": "secret_literal",
                    "node_id": node_id,
                    "evidence": _redact_secret(m.group(0)),
                    "message": f"Secret literal detected ({code}); raw value redacted",
                }
            )

    if secret_literals_only:
        return

    for code, pattern in _FORBIDDEN_PATH_PATTERNS:
        m = pattern.search(text)
        if m:
            out.append(
                {
                    "code": code,
                    "category": "secret_read",
                    "node_id": node_id,
                    "evidence": m.group(0)[:120],
                    "message": f"Forbidden secret/credential path access detected ({code})",
                }
            )

    for idx, pattern in enumerate(extra_path_patterns):
        m = pattern.search(text)
        if m:
            out.append(
                {
                    "code": f"config_forbidden_path_{idx}",
                    "category": "forbidden_path",
                    "node_id": node_id,
                    "evidence": m.group(0)[:120],
                    "message": "Forbidden path matched safety_rails.forbidden_path_patterns",
                }
            )

    for code, pattern in _DESTRUCTIVE_DELETE_PATTERNS:
        m = pattern.search(text)
        if m:
            out.append(
                {
                    "code": code,
                    "category": "destructive_delete",
                    "node_id": node_id,
                    "evidence": m.group(0)[:120],
                    "message": f"Destructive delete operation blocked ({code})",
                }
            )

    for code, pattern in _GIT_FORCE_PATTERNS:
        m = pattern.search(text)
        if m:
            out.append(
                {
                    "code": code,
                    "category": "git_force_or_rewrite",
                    "node_id": node_id,
                    "evidence": m.group(0)[:120],
                    "message": f"Git force/history-rewrite operation blocked ({code})",
                }
            )

    m_nv = _NO_VERIFY_RE.search(text)
    if m_nv:
        out.append(
            {
                "code": "no_verify",
                "category": "no_verify",
                "node_id": node_id,
                "evidence": m_nv.group(0),
                "message": "Bypassing verification hooks (--no-verify) is blocked",
            }
        )

    for code, pattern in _DANGEROUS_EXEC_PATTERNS:
        m = pattern.search(text)
        if m:
            out.append(
                {
                    "code": code,
                    "category": "dangerous_exec",
                    "node_id": node_id,
                    "evidence": m.group(0)[:120],
                    "message": f"Dangerous dynamic/remote execution blocked ({code})",
                }
            )


def scan_bucket_a_violations(
    payload: Any,
    *,
    node_id: str | None = None,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Recursively scan ``payload`` for Bucket-A safety rail violations.

    Returns a deduplicated list of dicts with keys:
    ``code``, ``category``, ``node_id``, ``evidence``, ``message``.
    """
    extra_patterns, config_errors = _load_extra_forbidden_patterns(repo_root)
    raw_violations: list[dict[str, Any]] = list(config_errors)

    def _walk(obj: Any, cur_node_id: str | None, *, in_descriptive: bool = False) -> None:
        if isinstance(obj, str):
            _scan_string_bucket_a(
                obj,
                node_id=cur_node_id,
                extra_path_patterns=extra_patterns,
                out=raw_violations,
                secret_literals_only=in_descriptive,
            )
            return
        if isinstance(obj, Mapping):
            next_node_id = cur_node_id
            if isinstance(obj.get("id"), str) and obj["id"].strip() and (
                "command" in obj
                or "tool" in obj
                or "kind" in obj
                or "gear" in obj
                or "spec" in obj
                or "prompt" in obj
            ):
                next_node_id = obj["id"].strip()
            elif isinstance(obj.get("source"), str) and isinstance(obj.get("target"), str):
                next_node_id = f"{obj['source']}->{obj['target']}"
            for k, v in obj.items():
                key_l = k.lower() if isinstance(k, str) else ""
                if key_l in _EXEC_OR_PATH_KEYS:
                    _walk(v, next_node_id, in_descriptive=False)
                elif key_l in _DESCRIPTIVE_KEYS:
                    _walk(v, next_node_id, in_descriptive=True)
                elif isinstance(v, (str, Mapping, list, tuple, set)):
                    _walk(v, next_node_id, in_descriptive=in_descriptive)
            return
        if isinstance(obj, (list, tuple, set)):
            for item in obj:
                _walk(item, cur_node_id, in_descriptive=in_descriptive)

    _walk(payload, node_id, in_descriptive=False)

    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for v in raw_violations:
        key = (v["code"], v["category"], v["node_id"], v["evidence"])
        if key not in seen:
            seen.add(key)
            deduped.append(v)
    return deduped


# ---------------------------------------------------------------------------
# 7. Cycle Detection (DFS 3-color)
# ---------------------------------------------------------------------------


def _canonicalize_cycle(cycle: list[str]) -> tuple[str, ...]:
    if not cycle:
        return ()
    core = cycle[:-1] if len(cycle) > 1 and cycle[0] == cycle[-1] else list(cycle)
    if not core:
        return ()
    min_idx = min(range(len(core)), key=lambda i: core[i])
    rotated = core[min_idx:] + core[:min_idx]
    rotated.append(rotated[0])
    return tuple(rotated)


def detect_cycles(
    node_ids: Sequence[str],
    edges: Sequence[Mapping[str, Any]],
) -> list[tuple[str, ...]]:
    """Detect all cycles via iterative 3-color DFS and return sorted canonical cycle paths."""
    if not isinstance(node_ids, Sequence) or isinstance(node_ids, (str, bytes)):
        return []
    if not isinstance(edges, Sequence) or isinstance(edges, (str, bytes)):
        return []

    adj: dict[str, list[str]] = {str(nid): [] for nid in node_ids}
    for edge in edges:
        if not isinstance(edge, Mapping):
            continue
        src = str(edge.get("source") or edge.get("from") or "").strip()
        dst = str(edge.get("target") or edge.get("to") or "").strip()
        if not src or not dst:
            continue
        adj.setdefault(src, []).append(dst)
        adj.setdefault(dst, [])

    for nid in adj:
        adj[nid] = sorted(set(adj[nid]))

    color: dict[str, int] = {nid: 0 for nid in adj}  # 0=white, 1=gray, 2=black
    found: set[tuple[str, ...]] = set()

    for start_node in sorted(adj.keys()):
        if color[start_node] != 0:
            continue
        # Explicit stack entries: (node, next_neighbor_index)
        color[start_node] = 1
        path: list[str] = [start_node]
        path_pos: dict[str, int] = {start_node: 0}
        frames: list[tuple[str, int]] = [(start_node, 0)]

        while frames:
            u, idx = frames[-1]
            neighbors = adj.get(u, ())
            if idx < len(neighbors):
                frames[-1] = (u, idx + 1)
                v = neighbors[idx]
                c = color.get(v, 0)
                if c == 1:
                    start_i = path_pos[v]
                    cyc = path[start_i:] + [v]
                    canon = _canonicalize_cycle(cyc)
                    if canon:
                        found.add(canon)
                elif c == 0:
                    color[v] = 1
                    path_pos[v] = len(path)
                    path.append(v)
                    frames.append((v, 0))
            else:
                frames.pop()
                path.pop()
                path_pos.pop(u, None)
                color[u] = 2

    return sorted(found)


# ---------------------------------------------------------------------------
# 8. Hybrid DAG Validation
# ---------------------------------------------------------------------------


def _types_compatible(out_type: Any, in_type: Any) -> bool:
    o = str(out_type or "any").strip().lower()
    i = str(in_type or "any").strip().lower()
    if o == "any" or i == "any" or o == i:
        return True
    if o == "int" and i == "float":
        return True
    return False


def _resolve_node_gear(node: Mapping[str, Any]) -> str | None:
    raw_gear = node.get("gear")
    if isinstance(raw_gear, str) and raw_gear.strip():
        return _GEAR_ALIASES.get(raw_gear.strip().lower())
    raw_kind = node.get("kind") or node.get("dag_kind")
    if isinstance(raw_kind, str) and raw_kind.strip():
        return _DAG_KIND_TO_GEAR.get(raw_kind.strip().lower())
    return None


_G9_TRIGGER_KEYS: tuple[str, ...] = (
    "trigger",
    "triggers",
    "gate",
    "cron",
    "interval",
    "interval_s",
    "interval_ms",
    "schedule",
    "scheduled_at",
    "sleep_s",
    "delay_s",
    "timeout_poll",
    "timer",
    "timer_s",
    "clock_trigger",
    "wall_clock_trigger",
    "tick_s",
)


def _check_step_g9(step_id: str, step: Mapping[str, Any]) -> None:
    """Fail closed if a step declares banned clock/timer triggers in top-level or spec."""
    spec = step.get("spec")
    merged_spec: dict[str, Any] = dict(spec) if isinstance(spec, Mapping) else {}
    for g9_key in _G9_TRIGGER_KEYS:
        if g9_key in step and g9_key not in merged_spec:
            merged_spec[g9_key] = step[g9_key]
    raw_kind = str(step.get("dag_kind") or step.get("kind") or "").strip().lower()
    raw_gear = _resolve_node_gear(step)
    node_kind = raw_kind or (GEAR_TO_DAG_KIND[raw_gear] if raw_gear else "jev_s1")
    if raw_kind in {"jev_s1", "embedded_s2", "llm_s2"} or raw_gear in {GEAR_JEV_S1, GEAR_EMBEDDED_S2} or any(k in merged_spec for k in _G9_TRIGGER_KEYS):
        _check_g9_no_timer_triggers(step_id, merged_spec, node_kind=node_kind)


def _edge_predecessors_map(
    node_ids: Sequence[str],
    edges: Sequence[Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Build target -> ordered unique source predecessors from explicit edges."""
    valid_ids = set(node_ids)
    preds: dict[str, list[str]] = {nid: [] for nid in node_ids}
    if not isinstance(edges, Sequence) or isinstance(edges, (str, bytes)):
        return preds
    for edge in edges:
        if not isinstance(edge, Mapping):
            continue
        src = str(edge.get("source") or edge.get("from") or "").strip()
        dst = str(edge.get("target") or edge.get("to") or "").strip()
        if src in valid_ids and dst in valid_ids and src not in preds[dst]:
            preds[dst].append(src)
    return preds


def _normalize_kind_pair(kind_val: Any) -> str:
    s = str(kind_val or "").strip().lower()
    if s == "llm_s2":
        return "embedded_s2"
    return s


def _build_dag_node_from_mapping(
    node: Mapping[str, Any],
    *,
    extra_depends_on: Sequence[str] = (),
) -> DagNode:
    nid = str(node["id"])
    raw_kind_a = _normalize_kind_pair(node.get("kind"))
    raw_kind_b = _normalize_kind_pair(node.get("dag_kind"))
    if raw_kind_a and raw_kind_b and raw_kind_a != raw_kind_b:
        raise DagValidationError(
            f"Node '{nid}' has conflicting kind={raw_kind_a!r} and dag_kind={raw_kind_b!r}"
        )
    raw_kind = raw_kind_b or raw_kind_a
    gear = _resolve_node_gear(node)
    if not raw_kind and gear is not None:
        raw_kind = GEAR_TO_DAG_KIND[gear]
    if not raw_kind:
        raw_kind = "det"

    raw_deps = node.get("depends_on", ())
    dep_list: list[str] = []
    if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes)):
        for d in raw_deps:
            ds = str(d).strip()
            if ds and ds not in dep_list:
                dep_list.append(ds)
    for d in extra_depends_on:
        ds = str(d).strip()
        if ds and ds not in dep_list:
            dep_list.append(ds)
    deps = tuple(dep_list)

    spec = copy.deepcopy(dict(node.get("spec") if isinstance(node.get("spec"), Mapping) else {}))

    # Preserve top-level trigger/triggers for G9 traceability.
    for t_key in ("trigger", "triggers"):
        if t_key in node and t_key not in spec:
            spec[t_key] = copy.deepcopy(node[t_key])

    # Preserve top-level input_schema/output_schema in spec (never overwrite explicit spec values).
    if isinstance(node.get("input_schema"), Mapping) and "input_schema" not in spec:
        spec["input_schema"] = copy.deepcopy(dict(node["input_schema"]))
    if isinstance(node.get("output_schema"), Mapping) and "output_schema" not in spec:
        spec["output_schema"] = copy.deepcopy(dict(node["output_schema"]))

    if raw_kind == "det":
        if not any(spec.get(k) for k in ("command", "callable", "ref")):
            cmd = node.get("command")
            ref = node.get("ref") or node.get("tool") or nid
            if isinstance(cmd, str) and cmd.strip():
                spec["command"] = cmd
            else:
                spec["ref"] = str(ref)
    elif raw_kind == "jev_s1":
        if "wire_type" in spec:
            wt_val = spec["wire_type"]
            if isinstance(wt_val, str):
                spec["wire_type"] = wt_val.strip().lower()
        elif "wire_type" in node and node["wire_type"] is not None:
            wt_val = node["wire_type"]
            spec["wire_type"] = wt_val.strip().lower() if isinstance(wt_val, str) else wt_val
        else:
            spec["wire_type"] = "choice"
    elif raw_kind == "embedded_s2":
        if not (
            (isinstance(spec.get("prompt_template"), str) and spec["prompt_template"].strip())
            or (isinstance(spec.get("prompt"), str) and spec["prompt"].strip())
        ):
            prompt = node.get("prompt") or node.get("prompt_template") or node.get("label") or f"Synthesize step {nid}"
            spec["prompt_template"] = str(prompt)
        if not spec.get("model"):
            spec["model"] = str(node.get("model") or DEFAULT_EMBEDDED_S2_MODEL)
        # Preserve embedded_s2 output_schema mode ("json_object" / "text" / dict).
        if "output_schema" not in spec and node.get("output_schema") is not None:
            out_s = node["output_schema"]
            spec["output_schema"] = copy.deepcopy(dict(out_s)) if isinstance(out_s, Mapping) else out_s

    return DagNode(id=nid, kind=raw_kind, depends_on=deps, spec=spec)


def validate_hybrid_dag(
    dag_or_payload: Mapping[str, Any],
    *,
    repo_root: Path | None = None,
    check_bucket_a: bool = True,
) -> HybridValidationResult:
    """Validate a Hybrid DAG dict for schema, gears, G9, typed edges, cycles, and Bucket-A safety."""
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    bucket_a_violations: list[dict[str, Any]] = []

    if not isinstance(dag_or_payload, Mapping):
        return HybridValidationResult(
            valid=False,
            errors=({"code": "invalid_payload", "message": "DAG payload must be a mapping"},),
        )

    schema_ver = dag_or_payload.get("schema_version")
    if schema_ver is not None and schema_ver != PLAN_SCHEMA_VERSION:
        errors.append(
            {
                "code": "invalid_schema_version",
                "message": f"Expected schema_version {PLAN_SCHEMA_VERSION!r}, got {schema_ver!r}",
            }
        )

    raw_nodes = dag_or_payload.get("nodes")
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes)):
        errors.append(
            {
                "code": "missing_nodes",
                "message": "DAG payload must include a 'nodes' list",
            }
        )
        raw_nodes = ()

    nodes_by_id: dict[str, Mapping[str, Any]] = {}
    node_gears: dict[str, str | None] = {}
    node_kinds: dict[str, str] = {}
    node_ids: list[str] = []

    for idx, node in enumerate(raw_nodes):
        if not isinstance(node, Mapping):
            errors.append(
                {
                    "code": "invalid_node",
                    "message": f"Node at index {idx} must be a mapping",
                }
            )
            continue
        raw_id = node.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            errors.append(
                {
                    "code": "invalid_node_id",
                    "message": f"Node at index {idx} has missing or empty 'id'",
                }
            )
            continue
        nid = raw_id.strip()
        if nid in nodes_by_id:
            errors.append(
                {
                    "code": "duplicate_node_id",
                    "node_id": nid,
                    "message": f"Duplicate node id '{nid}'",
                }
            )
            continue
        nodes_by_id[nid] = node
        node_ids.append(nid)

        gear = _resolve_node_gear(node)
        if node.get("gear") is not None and gear not in VALID_GEARS:
            errors.append(
                {
                    "code": "invalid_gear",
                    "node_id": nid,
                    "message": f"Node '{nid}' has invalid gear {node.get('gear')!r}",
                }
            )
        node_gears[nid] = gear

        raw_kind_a = _normalize_kind_pair(node.get("kind"))
        raw_kind_b = _normalize_kind_pair(node.get("dag_kind"))
        if raw_kind_a and raw_kind_b and raw_kind_a != raw_kind_b:
            errors.append(
                {
                    "code": "conflicting_node_kind",
                    "node_id": nid,
                    "message": f"Node '{nid}' has conflicting kind={raw_kind_a!r} and dag_kind={raw_kind_b!r}",
                }
            )
        raw_kind = raw_kind_b or raw_kind_a
        if not raw_kind and gear is not None:
            raw_kind = GEAR_TO_DAG_KIND[gear]
        node_kinds[nid] = raw_kind

        if gear is not None and raw_kind:
            expected_kind = GEAR_TO_DAG_KIND[gear]
            if gear == GEAR_BLOOD_S0 and raw_kind not in {"det", "call", "seq", "parallel", "map", "try_fallback"}:
                errors.append(
                    {
                        "code": "gear_kind_mismatch",
                        "node_id": nid,
                        "message": f"Node '{nid}' gear '{gear}' incompatible with kind '{raw_kind}'",
                    }
                )
            elif gear != GEAR_BLOOD_S0 and raw_kind not in {expected_kind, "llm_s2" if gear == GEAR_EMBEDDED_S2 else expected_kind, "branch" if gear == GEAR_JEV_S1 else expected_kind}:
                errors.append(
                    {
                        "code": "gear_kind_mismatch",
                        "node_id": nid,
                        "message": f"Node '{nid}' gear '{gear}' incompatible with kind '{raw_kind}'",
                    }
                )

        # Reject forbidden jev_s1 wire_type explicitly (never silently rewrite to 'choice').
        if raw_kind == "jev_s1" or gear == GEAR_JEV_S1:
            spec_m = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
            wt_check = spec_m.get("wire_type") if "wire_type" in spec_m else node.get("wire_type")
            if wt_check is not None:
                norm_wt = wt_check.strip().lower() if isinstance(wt_check, str) else wt_check
                if norm_wt not in ALLOWED_JEV_WIRE_TYPES:
                    errors.append(
                        {
                            "code": "invalid_wire_type",
                            "node_id": nid,
                            "message": f"Node '{nid}' has invalid jev_s1 wire_type {wt_check!r}; allowed={sorted(ALLOWED_JEV_WIRE_TYPES)}",
                        }
                    )

        # G9 no timer triggers check on jev_s1 / embedded_s2 nodes (and any banned trigger key).
        try:
            _check_step_g9(nid, node)
        except DagValidationError as exc:
            errors.append(
                {
                    "code": "g9_timer_trigger_violation",
                    "node_id": nid,
                    "message": str(exc),
                }
            )

    # Collect depends_on edges + explicit edges.
    combined_edges: list[dict[str, str]] = []
    for nid, node in nodes_by_id.items():
        deps = node.get("depends_on", ())
        if deps is not None and (not isinstance(deps, Sequence) or isinstance(deps, (str, bytes))):
            errors.append(
                {
                    "code": "invalid_depends_on",
                    "node_id": nid,
                    "message": f"Node '{nid}' depends_on must be a list/sequence",
                }
            )
            continue
        if isinstance(deps, Sequence) and not isinstance(deps, (str, bytes)):
            for dep in deps:
                if not isinstance(dep, str):
                    errors.append(
                        {
                            "code": "invalid_depends_on_entry",
                            "node_id": nid,
                            "message": f"Node '{nid}' depends_on entry must be a string, got {type(dep).__name__}",
                        }
                    )
                    continue
                dep_id = dep.strip()
                if not dep_id:
                    continue
                if dep_id not in nodes_by_id:
                    errors.append(
                        {
                            "code": "missing_dependency",
                            "node_id": nid,
                            "message": f"Node '{nid}' depends_on unknown node '{dep_id}'",
                        }
                    )
                else:
                    combined_edges.append({"source": dep_id, "target": nid})

    metadata = dag_or_payload.get("metadata")
    raw_edges = dag_or_payload.get("edges")
    if raw_edges is None and isinstance(metadata, Mapping):
        raw_edges = metadata.get("edges")
    if raw_edges is None:
        raw_edges = ()
    elif not isinstance(raw_edges, Sequence) or isinstance(raw_edges, (str, bytes)):
        errors.append(
            {
                "code": "invalid_edges_container",
                "message": f"'edges' must be a list/sequence of edge mappings, got {type(raw_edges).__name__}",
            }
        )
        raw_edges = ()

    for idx, edge in enumerate(raw_edges):
        if not isinstance(edge, Mapping):
            errors.append(
                {
                    "code": "invalid_edge",
                    "message": f"Edge at index {idx} must be a mapping",
                }
            )
            continue
        src = str(edge.get("source") or edge.get("from") or "").strip()
        dst = str(edge.get("target") or edge.get("to") or "").strip()
        if src not in nodes_by_id:
            errors.append(
                {
                    "code": "missing_edge_source",
                    "message": f"Edge {idx} references unknown source '{src}'",
                }
            )
            continue
        if dst not in nodes_by_id:
            errors.append(
                {
                    "code": "missing_edge_target",
                    "message": f"Edge {idx} references unknown target '{dst}'",
                }
            )
            continue

        combined_edges.append({"source": src, "target": dst})

        cond_type = str(edge.get("condition_type") or "always").strip().lower()
        if cond_type not in VALID_EDGE_CONDITION_TYPES:
            errors.append(
                {
                    "code": "invalid_edge_condition",
                    "node_id": src,
                    "message": f"Edge '{src}->{dst}' has invalid condition_type {cond_type!r}",
                }
            )
        else:
            src_gear = node_gears.get(src)
            src_kind = node_kinds.get(src)
            dst_gear = node_gears.get(dst)

            if cond_type in _JEV_CONDITION_TYPES:
                if src_gear != GEAR_JEV_S1 and src_kind not in {"jev_s1", "branch"}:
                    errors.append(
                        {
                            "code": "incompatible_edge_condition",
                            "node_id": src,
                            "message": (
                                f"Edge '{src}->{dst}' uses calibrated condition '{cond_type}' "
                                f"but source '{src}' is gear={src_gear!r}, kind={src_kind!r}"
                            ),
                        }
                    )
            elif cond_type in _ESCALATE_CONDITION_TYPES:
                if (
                    src_gear not in {GEAR_JEV_S1, GEAR_AGENTIC_ESCALATE}
                    and dst_gear != GEAR_AGENTIC_ESCALATE
                ):
                    errors.append(
                        {
                            "code": "incompatible_edge_condition",
                            "node_id": src,
                            "message": (
                                f"Edge '{src}->{dst}' uses escalation condition '{cond_type}' "
                                f"without jev_s1/agentic_escalate endpoint"
                            ),
                        }
                    )

        # Typed input/output binding checks.
        out_bind = edge.get("output_binding")
        in_bind = edge.get("input_binding")
        src_node = nodes_by_id[src]
        dst_node = nodes_by_id[dst]
        src_spec = src_node.get("spec") if isinstance(src_node.get("spec"), Mapping) else {}
        dst_spec = dst_node.get("spec") if isinstance(dst_node.get("spec"), Mapping) else {}
        src_out_schema = src_node.get("output_schema")
        if not isinstance(src_out_schema, Mapping):
            src_out_schema = src_spec.get("output_schema")
        dst_in_schema = dst_node.get("input_schema")
        if not isinstance(dst_in_schema, Mapping):
            dst_in_schema = dst_spec.get("input_schema")

        edge_vtype: Any = edge.get("value_type", "any")
        src_type: Any = None
        dst_type: Any = None

        if out_bind and isinstance(src_out_schema, Mapping) and src_out_schema:
            if out_bind not in src_out_schema:
                errors.append(
                    {
                        "code": "missing_output_binding",
                        "node_id": src,
                        "message": f"Edge '{src}->{dst}' output_binding '{out_bind}' not in source output_schema",
                    }
                )
            else:
                src_type = src_out_schema[out_bind]

        if in_bind and isinstance(dst_in_schema, Mapping) and dst_in_schema:
            if in_bind not in dst_in_schema:
                errors.append(
                    {
                        "code": "missing_input_binding",
                        "node_id": dst,
                        "message": f"Edge '{src}->{dst}' input_binding '{in_bind}' not in target input_schema",
                    }
                )
            else:
                dst_type = dst_in_schema[in_bind]

        # Validate source_type -> edge.value_type -> target_type chain.
        if src_type is not None and not _types_compatible(src_type, edge_vtype):
            errors.append(
                {
                    "code": "edge_type_mismatch",
                    "node_id": src,
                    "message": (
                        f"Edge '{src}->{dst}' source type mismatch: "
                        f"{out_bind}:{src_type!r} -> edge:{edge_vtype!r}"
                    ),
                }
            )
        if dst_type is not None and not _types_compatible(edge_vtype, dst_type):
            errors.append(
                {
                    "code": "edge_type_mismatch",
                    "node_id": src,
                    "message": (
                        f"Edge '{src}->{dst}' target type mismatch: "
                        f"edge:{edge_vtype!r} -> {in_bind}:{dst_type!r}"
                    ),
                }
            )
        if src_type is not None and dst_type is not None and not _types_compatible(src_type, dst_type):
            errors.append(
                {
                    "code": "edge_type_mismatch",
                    "node_id": src,
                    "message": (
                        f"Edge '{src}->{dst}' type mismatch: "
                        f"{out_bind}:{src_type!r} -> {in_bind}:{dst_type!r}"
                    ),
                }
            )

    # Cycle detection across combined depends_on + explicit edges.
    cycle_paths = tuple(detect_cycles(node_ids, combined_edges))
    for cyc in cycle_paths:
        errors.append(
            {
                "code": "cycle_detected",
                "cycle_path": list(cyc),
                "message": f"Cycle detected: {' -> '.join(cyc)}",
            }
        )

    # Bucket-A safety rail scan.
    if check_bucket_a:
        bucket_a_violations = scan_bucket_a_violations(
            dag_or_payload, repo_root=repo_root
        )
        for v in bucket_a_violations:
            errors.append(
                {
                    "code": "bucket_a_violation",
                    "category": v["category"],
                    "node_id": v["node_id"],
                    "message": v["message"],
                }
            )

    # Verify via dag.compile_dag when acyclic and structurally valid.
    # Incorporate explicit edge predecessors so topo_order respects explicit edges.
    topo_order: tuple[str, ...] = ()
    if not cycle_paths and node_ids and not any(
        e["code"]
        in {
            "invalid_node_id",
            "duplicate_node_id",
            "missing_dependency",
            "g9_timer_trigger_violation",
            "conflicting_node_kind",
            "invalid_wire_type",
            "invalid_depends_on",
            "invalid_depends_on_entry",
        }
        for e in errors
    ):
        try:
            edge_preds = _edge_predecessors_map(node_ids, raw_edges)
            dag_nodes = [
                _build_dag_node_from_mapping(
                    nodes_by_id[nid],
                    extra_depends_on=edge_preds.get(nid, ()),
                )
                for nid in node_ids
            ]
            plan_id = str(dag_or_payload.get("plan_id") or dag_or_payload.get("workflow_id") or "hybrid-dag")
            plan = compile_dag(plan_id=plan_id, nodes=dag_nodes)
            topo_order = plan.topo_order
        except DagValidationError as exc:
            errors.append(
                {
                    "code": "dag_compile_error",
                    "message": str(exc),
                }
            )

    return HybridValidationResult(
        valid=len(errors) == 0,
        errors=tuple(errors),
        warnings=tuple(warnings),
        bucket_a_violations=tuple(bucket_a_violations),
        cycle_paths=cycle_paths,
        topo_order=topo_order,
    )


# ---------------------------------------------------------------------------
# 9. Multi-Trace Generalization (LCS Spine Alignment + TemplateParams)
# ---------------------------------------------------------------------------


def _extract_trace_steps(trace: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    for key in ("steps", "trajectory", "events", "actions"):
        raw = trace.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            return [s for s in raw if isinstance(s, Mapping)]
    return []


def _step_skeleton(step: Mapping[str, Any]) -> tuple[str, str]:
    info = classify_step_gear(step)
    gear = info["gear"]
    tool = str(step.get("tool") or step.get("tool_name") or "").strip().lower()
    if not tool:
        cmd = str(step.get("command") or "").strip()
        if cmd:
            tool = cmd.split()[0].lower()
    if not tool:
        tool = str(step.get("action") or step.get("kind") or step.get("type") or step.get("label") or "step").strip().lower()
    return (tool, gear)


def _lcs_indices(seq_a: Sequence[tuple[str, str]], seq_b: Sequence[tuple[str, str]]) -> list[tuple[int, int]]:
    n, m = len(seq_a), len(seq_b)
    dp: list[list[int]] = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            if seq_a[i] == seq_b[j]:
                dp[i][j] = dp[i + 1][j + 1] + 1
            else:
                dp[i][j] = dp[i + 1][j] if dp[i + 1][j] >= dp[i][j + 1] else dp[i][j + 1]
    pairs: list[tuple[int, int]] = []
    i = j = 0
    while i < n and j < m:
        if seq_a[i] == seq_b[j]:
            pairs.append((i, j))
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _infer_param_type_and_constraints(values: Sequence[Any]) -> tuple[str, dict[str, Any]]:
    non_none = [v for v in values if v is not None]
    if not non_none:
        return "str", {}
    if all(isinstance(v, bool) for v in non_none):
        return "bool", {}
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_none):
        return "int", {"min": min(non_none), "max": max(non_none)}
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_none):
        nums = [float(v) for v in non_none]
        return "float", {"min": min(nums), "max": max(nums)}

    str_vals = [str(v) for v in non_none]
    unique_vals = sorted(set(str_vals))
    if all(re.match(r"^(?:[A-Za-z]:[\\/]|/|\./|\.\./|\S+/\S+)", s) for s in str_vals):
        if all(re.match(r"^(?:feat|fix|chore|docs|refactor|hotfix|release)/", s) for s in str_vals):
            return "enum" if len(unique_vals) <= 8 else "str", {"enum": unique_vals} if len(unique_vals) <= 8 else {"pattern": r"^(?:feat|fix|chore|docs|refactor|hotfix|release)/[A-Za-z0-9._-]+$"}
        return "path", {"pattern": r"^[^\s]+$"}
    if all(re.match(r"^#\d+$", s) for s in str_vals):
        return "str", {"pattern": r"^#\d+$"}
    if all(re.match(r"^-?\d+$", s) for s in str_vals):
        nums_i = [int(s) for s in str_vals]
        return "int", {"min": min(nums_i), "max": max(nums_i)}
    if all(re.match(r"^-?\d+\.\d+$", s) for s in str_vals):
        nums_f = [float(s) for s in str_vals]
        return "float", {"min": min(nums_f), "max": max(nums_f)}
    if 2 <= len(unique_vals) <= 8:
        return "enum", {"enum": unique_vals}
    return "str", {}


def _tokenize_command(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def _format_command_tokens(tokens: Sequence[str]) -> str:
    parts: list[str] = []
    for tok in tokens:
        if any(ch.isspace() for ch in tok):
            parts.append(shlex.quote(tok))
        else:
            parts.append(tok)
    return " ".join(parts)


def generalize_multi_trace(
    traces: Sequence[Mapping[str, Any]],
    *,
    workflow_id: str | None = None,
) -> dict[str, Any]:
    """Align 2+ execution traces via LCS spine and generalize varying literals to TemplateParams."""
    if not isinstance(traces, Sequence) or isinstance(traces, (str, bytes)) or len(traces) < 2:
        raise HybridCompilerError("generalize_multi_trace requires at least 2 traces")
    for idx, trace in enumerate(traces):
        if not isinstance(trace, Mapping):
            raise DagSchemaValidationError(
                f"Trace at index {idx} must be a mapping, got {type(trace).__name__}"
            )

    trace_steps = [_extract_trace_steps(t) for t in traces]
    # Check G9 on original raw trace steps BEFORE alignment/generalization.
    for t_idx, steps in enumerate(trace_steps):
        for s_idx, step in enumerate(steps):
            sid = _slugify_id(step.get("id") or f"t{t_idx}_step_{s_idx}", f"t{t_idx}_step_{s_idx}")
            try:
                _check_step_g9(sid, step)
            except DagValidationError as exc:
                raise DagSchemaValidationError(str(exc)) from exc

    trace_skels = [[_step_skeleton(s) for s in steps] for steps in trace_steps]

    # Fold LCS across all traces to find common recurring spine indices in each trace.
    ref_indices = list(range(len(trace_skels[0])))
    spine_per_trace: list[list[int]] = [ref_indices]

    for t_idx in range(1, len(trace_skels)):
        ref_skel = [trace_skels[0][i] for i in spine_per_trace[0]]
        pairs = _lcs_indices(ref_skel, trace_skels[t_idx])
        kept_ref_positions = [p[0] for p in pairs]
        new_t_indices = [p[1] for p in pairs]
        for prev in range(len(spine_per_trace)):
            spine_per_trace[prev] = [spine_per_trace[prev][pos] for pos in kept_ref_positions]
        spine_per_trace.append(new_t_indices)

    num_aligned = len(spine_per_trace[0]) if spine_per_trace else 0
    if num_aligned == 0:
        raise DagSchemaValidationError(
            "Disjoint traces produced an empty aligned spine; cannot generalize to a 0-node workflow"
        )

    dropped_unaligned_steps: list[dict[str, Any]] = []
    for t_idx, steps in enumerate(trace_steps):
        kept_set = set(spine_per_trace[t_idx])
        for s_idx, step in enumerate(steps):
            if s_idx not in kept_set:
                dropped_unaligned_steps.append(
                    {
                        "trace_index": t_idx,
                        "step_index": s_idx,
                        "skeleton": list(trace_skels[t_idx][s_idx]),
                        "label": str(step.get("label") or step.get("id") or step.get("tool") or f"step_{s_idx}"),
                    }
                )

    aligned_steps: list[dict[str, Any]] = []
    parameters: list[dict[str, Any]] = []
    param_names_used: set[str] = set()

    def _alloc_param_name(base: str) -> str:
        clean = re.sub(r"[^a-z0-9_]+", "_", base.strip().lower()).strip("_") or "param"
        if clean[0].isdigit():
            clean = f"p_{clean}"
        candidate = clean
        counter = 2
        while candidate in param_names_used:
            candidate = f"{clean}_{counter}"
            counter += 1
        param_names_used.add(candidate)
        return candidate

    for slot_idx in range(num_aligned):
        instances = [
            trace_steps[t_idx][spine_per_trace[t_idx][slot_idx]]
            for t_idx in range(len(trace_steps))
        ]
        base_step = copy.deepcopy(dict(instances[0]))
        step_id = _slugify_id(base_step.get("id") or base_step.get("label") or f"step_{slot_idx}", f"step_{slot_idx}")
        base_step["id"] = step_id

        # Generalize varying command tokens when executable matches (preserve trailing args via extra_args param).
        cmds = [str(inst.get("command") or "") for inst in instances]
        if all(cmds):
            tokenized = [_tokenize_command(c) for c in cmds]
            same_arity = len({len(toks) for toks in tokenized}) == 1
            same_exec = all(bool(toks) for toks in tokenized) and len({toks[0] for toks in tokenized}) == 1
            if same_exec:
                min_len = min(len(toks) for toks in tokenized)
                new_tokens: list[str] = []
                for tok_idx in range(min_len):
                    col = [toks[tok_idx] for toks in tokenized]
                    if len(set(col)) == 1:
                        new_tokens.append(col[0])
                    else:
                        p_type, constraints = _infer_param_type_and_constraints(col)
                        p_name = _alloc_param_name(f"{step_id}_arg_{tok_idx}")
                        tp = TemplateParam(
                            name=p_name,
                            param_type=p_type,
                            default=col[0],
                            values_seen=tuple(dict.fromkeys(col)),
                            constraints=constraints,
                            description=f"Generalized command token {tok_idx} for step '{step_id}'",
                        )
                        parameters.append(tp.to_dict())
                        new_tokens.append(f"{{{{{p_name}}}}}")
                if not same_arity:
                    suffixes = [_format_command_tokens(toks[min_len:]) for toks in tokenized]
                    if len(set(suffixes)) > 1:
                        p_name = _alloc_param_name(f"{step_id}_extra_args")
                        tp = TemplateParam(
                            name=p_name,
                            param_type="str",
                            default=suffixes[0],
                            values_seen=tuple(dict.fromkeys(suffixes)),
                            constraints={},
                            description=f"Optional trailing arguments for step '{step_id}'",
                        )
                        parameters.append(tp.to_dict())
                        new_tokens.append(f"{{{{{p_name}}}}}")
                    elif suffixes[0]:
                        new_tokens.append(suffixes[0])
                base_step["command"] = _format_command_tokens(new_tokens)

        # Generalize varying params/args mapping keys.
        param_dicts: list[Mapping[str, Any]] = []
        for inst in instances:
            pd = inst.get("params") if isinstance(inst.get("params"), Mapping) else inst.get("args")
            if isinstance(pd, Mapping):
                param_dicts.append(pd)
        if len(param_dicts) == len(instances) and param_dicts:
            common_keys = sorted(set.intersection(*(set(d.keys()) for d in param_dicts)))
            merged_params = dict(param_dicts[0])
            for key in common_keys:
                vals = [d[key] for d in param_dicts]
                canon_vals = [canonical_json_dumps(v) for v in vals]
                if len(set(canon_vals)) > 1:
                    p_type, constraints = _infer_param_type_and_constraints(vals)
                    p_name = _alloc_param_name(str(key))
                    dedup_vals: list[Any] = []
                    seen_canon: set[str] = set()
                    for v, cv in zip(vals, canon_vals):
                        if cv not in seen_canon:
                            seen_canon.add(cv)
                            dedup_vals.append(v)
                    tp = TemplateParam(
                        name=p_name,
                        param_type=p_type,
                        default=vals[0],
                        values_seen=tuple(dedup_vals),
                        constraints=constraints,
                        description=f"Generalized parameter '{key}' for step '{step_id}'",
                    )
                    parameters.append(tp.to_dict())
                    merged_params[key] = f"{{{{{p_name}}}}}"
            base_step["params"] = merged_params

        aligned_steps.append(base_step)

    wf_id = workflow_id or _slugify_id(traces[0].get("workflow_id") or traces[0].get("id") or "generalized_workflow", "generalized_workflow")
    return {
        "workflow_id": wf_id,
        "aligned_steps": aligned_steps,
        "parameters": parameters,
        "dropped_unaligned_steps": dropped_unaligned_steps,
        "trace_count": len(traces),
        "template_generalized": True,
    }


# ---------------------------------------------------------------------------
# 10. 4-Gate Telemetry Emitter (Fail-Open)
# ---------------------------------------------------------------------------


def emit_compiler_telemetry(
    *,
    action: str,
    receipt_id: str,
    before: Any,
    after: Any,
    effective: bool,
    ops_dir: Path | str | None = None,
    crashed: bool = False,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit 4-gate DecisionContractV1/DecisionEffectV1 telemetry fail-open."""
    is_effective = bool(effective and not crashed)
    decision_contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"smartscripts.hybrid_compiler.{action}",
        "default_on": True,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": PROVENANCE_LIVE,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": is_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }

    ledger_emitted = False
    ledger_path_str: str | None = None

    resolved_ops: Path | None = None
    if ops_dir is not None:
        resolved_ops = Path(ops_dir)
    else:
        env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
        if env_ops:
            resolved_ops = Path(env_ops)

    if resolved_ops is not None:
        ledger_file = resolved_ops / LEDGER_FILENAME
        ledger_path_str = str(ledger_file)
        try:
            resolved_ops.mkdir(parents=True, exist_ok=True)
            emitted = record_organ_activation(
                ORGAN_ID,
                phase=str(action),
                invoked=True,
                effective=is_effective,
                detail=dict(detail) if detail else {},
                ops_dir=resolved_ops,
                provenance=PROVENANCE_LIVE,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
            )
            ledger_emitted = emitted is not None
        except Exception:
            ledger_emitted = False

    return {
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
        "ledger_emitted": ledger_emitted,
        "ledger_path": ledger_path_str,
    }


# ---------------------------------------------------------------------------
# 11. Public Compiler / Validator / Explainer API
# ---------------------------------------------------------------------------


def _compute_gear_summary(nodes: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    summary: dict[str, int] = {g: 0 for g in VALID_GEARS}
    for node in nodes:
        g = _resolve_node_gear(node)
        if g in summary:
            summary[g] += 1
    return summary


def _lower_steps_to_hybrid(
    steps: Sequence[Mapping[str, Any]],
    *,
    explicit_edges: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[HybridNode], list[HybridEdge], list[DagNode]]:
    hybrid_nodes: list[HybridNode] = []
    hybrid_edges: list[HybridEdge] = []
    dag_nodes: list[DagNode] = []
    used_ids: set[str] = set()
    prev_id: str | None = None

    # Validate G9 on every raw step BEFORE lowering.
    for idx, step in enumerate(steps):
        if not isinstance(step, Mapping):
            raise DagSchemaValidationError(f"Step at index {idx} must be a mapping")
        raw_id = step.get("id") or f"step_{idx}"
        nid_check = _slugify_id(raw_id, f"step_{idx}")
        try:
            _check_step_g9(nid_check, step)
        except DagValidationError as exc:
            raise DagSchemaValidationError(str(exc)) from exc

    for idx, step in enumerate(steps):
        raw_id = step.get("id") or f"step_{idx}"
        nid = _slugify_id(raw_id, f"step_{idx}")
        if nid in used_ids:
            suffix = 2
            while f"{nid}_{suffix}" in used_ids:
                suffix += 1
            nid = f"{nid}_{suffix}"
        used_ids.add(nid)

        info = classify_step_gear(step)
        gear = info["gear"]
        dag_kind = info["dag_kind"]
        label = str(step.get("label") or step.get("name") or step.get("tool") or nid)
        command = str(step["command"]) if step.get("command") is not None else None
        tool = str(step.get("tool") or step.get("tool_name")) if (step.get("tool") or step.get("tool_name")) else None
        prompt = (
            str(step.get("prompt_template") or step.get("prompt"))
            if (step.get("prompt_template") or step.get("prompt"))
            else None
        )
        wire_type = info["wire_type"]
        model = info["model"]

        explicit_deps = step.get("depends_on")
        if explicit_deps is not None and (not isinstance(explicit_deps, Sequence) or isinstance(explicit_deps, (str, bytes))):
            raise DagSchemaValidationError(f"Step '{nid}' depends_on must be a sequence")
        if isinstance(explicit_deps, Sequence) and not isinstance(explicit_deps, (str, bytes)):
            deps = tuple(str(d).strip() for d in explicit_deps if str(d).strip())
        elif prev_id is not None and explicit_edges is None:
            deps = (prev_id,)
        else:
            deps = ()

        in_schema = dict(step.get("input_schema") or {}) if isinstance(step.get("input_schema"), Mapping) else {}
        out_schema = dict(step.get("output_schema") or {}) if isinstance(step.get("output_schema"), Mapping) else {}
        params = dict(step.get("params") or {}) if isinstance(step.get("params"), Mapping) else {}
        meta = dict(step.get("metadata") or {}) if isinstance(step.get("metadata"), Mapping) else {}
        for t_key in ("trigger", "triggers"):
            if t_key in step and t_key not in meta:
                meta[t_key] = copy.deepcopy(step[t_key])

        h_node = HybridNode(
            id=nid,
            gear=gear,
            dag_kind=dag_kind,
            label=label,
            command=command,
            tool=tool,
            prompt=prompt,
            wire_type=wire_type,
            model=model,
            depends_on=deps,
            input_schema=in_schema,
            output_schema=out_schema,
            params=params,
            metadata=meta,
            confidence=info["confidence"],
            reason=info["reason"],
        )
        hybrid_nodes.append(h_node)

        if explicit_edges is None:
            for dep in deps:
                cond_type = "always"
                if hybrid_nodes and dep == prev_id and len(hybrid_nodes) >= 2:
                    prev_node = hybrid_nodes[-2]
                    if prev_node.gear == GEAR_JEV_S1 and prev_node.wire_type in _JEV_CONDITION_TYPES:
                        cond_type = prev_node.wire_type
                hybrid_edges.append(
                    HybridEdge(
                        source=dep,
                        target=nid,
                        condition_type=cond_type,
                    )
                )

        spec: dict[str, Any] = {}
        if dag_kind == "det":
            if command:
                spec["command"] = command
            elif tool:
                spec["ref"] = tool
            else:
                spec["ref"] = nid
            if params:
                spec["params"] = params
        elif dag_kind == "jev_s1":
            spec["wire_type"] = wire_type or "choice"
            spec["model"] = model or DEFAULT_JEV_MODEL
            if prompt:
                spec["prompt"] = prompt
        elif dag_kind == "embedded_s2":
            spec["prompt_template"] = prompt or f"Execute synthesis step '{label}'"
            spec["model"] = model or DEFAULT_EMBEDDED_S2_MODEL
            if isinstance(step.get("output_schema"), str):
                spec["output_schema"] = step["output_schema"]
            elif isinstance(step.get("spec"), Mapping) and step["spec"].get("output_schema") is not None:
                spec["output_schema"] = copy.deepcopy(step["spec"]["output_schema"])
        elif dag_kind == "escalate_s2":
            spec["tier"] = str(step.get("tier") or "peer_sniper")
            spec["ordering"] = "size_before_cost"
            if prompt:
                spec["prompt"] = prompt
            if info["reason"]:
                spec["reason"] = info["reason"]

        for t_key in ("trigger", "triggers"):
            if t_key in step and t_key not in spec:
                spec[t_key] = copy.deepcopy(step[t_key])
            elif isinstance(step.get("spec"), Mapping) and t_key in step["spec"] and t_key not in spec:
                spec[t_key] = copy.deepcopy(step["spec"][t_key])

        if in_schema:
            spec["input_schema"] = in_schema
        if out_schema and "output_schema" not in spec:
            spec["output_schema"] = out_schema
        raw_portal_verb = step.get("portal_verb")
        if isinstance(raw_portal_verb, str) and raw_portal_verb.strip():
            spec["portal_verb"] = raw_portal_verb.strip()
        spec["gear"] = gear
        spec["label"] = label

        dag_nodes.append(DagNode(id=nid, kind=dag_kind, depends_on=deps, spec=spec))
        prev_id = nid

    if explicit_edges is not None:
        node_id_list = [n.id for n in hybrid_nodes]
        for e in explicit_edges:
            if not isinstance(e, Mapping):
                raise DagSchemaValidationError("Each explicit edge must be a mapping")
            hybrid_edges.append(
                HybridEdge(
                    source=str(e.get("source") or e.get("from") or "").strip(),
                    target=str(e.get("target") or e.get("to") or "").strip(),
                    condition_type=str(e.get("condition_type") or "always").strip().lower(),
                    condition_expr=e.get("condition_expr"),
                    input_binding=e.get("input_binding"),
                    output_binding=e.get("output_binding"),
                    value_type=str(e.get("value_type") or "any"),
                    metadata=dict(e.get("metadata") or {}) if isinstance(e.get("metadata"), Mapping) else {},
                )
            )
        # Incorporate explicit edge predecessors into dag_nodes depends_on (only if acyclic later).
        edge_preds = _edge_predecessors_map(node_id_list, explicit_edges)
        if not detect_cycles(node_id_list, explicit_edges):
            updated_dag_nodes: list[DagNode] = []
            for dn in dag_nodes:
                merged_deps = list(dn.depends_on)
                for p in edge_preds.get(dn.id, ()):
                    if p not in merged_deps:
                        merged_deps.append(p)
                updated_dag_nodes.append(
                    DagNode(id=dn.id, kind=dn.kind, depends_on=tuple(merged_deps), spec=dn.spec)
                )
            dag_nodes = updated_dag_nodes

    return hybrid_nodes, hybrid_edges, dag_nodes


def _estimate_savings(gear_summary: Mapping[str, int]) -> dict[str, Any]:
    s0 = int(gear_summary.get(GEAR_BLOOD_S0, 0))
    s1 = int(gear_summary.get(GEAR_JEV_S1, 0))
    s2 = int(gear_summary.get(GEAR_EMBEDDED_S2, 0))
    esc = int(gear_summary.get(GEAR_AGENTIC_ESCALATE, 0))
    total = s0 + s1 + s2 + esc
    deterministic_ratio = round(s0 / total, 4) if total > 0 else 0.0
    offloaded_ratio = round((s0 + s1 + s2) / total, 4) if total > 0 else 0.0
    return {
        "total_nodes": total,
        "blood_s0_nodes": s0,
        "jev_s1_nodes": s1,
        "embedded_s2_nodes": s2,
        "agentic_escalate_nodes": esc,
        "deterministic_ratio": deterministic_ratio,
        "agentic_offload_ratio": offloaded_ratio,
        "estimated_tokens_saved_per_run": s0 * 250 + s1 * 180 + s2 * 80,
    }


def _unwrap_compile_envelope(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Unwrap a ``HybridCompileResult``-style envelope containing ``dag.nodes``."""
    dag = payload.get("dag")
    if not isinstance(dag, Mapping):
        return None
    nodes = dag.get("nodes")
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
        return None

    unwrapped = copy.deepcopy(dict(dag))
    raw_meta = unwrapped.get("metadata")
    meta: dict[str, Any] = copy.deepcopy(dict(raw_meta)) if isinstance(raw_meta, Mapping) else {}

    env_wf_id = payload.get("workflow_id") or payload.get("plan_id") or payload.get("id")
    if env_wf_id and not unwrapped.get("workflow_id") and not unwrapped.get("plan_id"):
        unwrapped["plan_id"] = str(env_wf_id)

    if "edges" in payload and payload.get("edges") is not None:
        if "edges" not in unwrapped:
            unwrapped["edges"] = copy.deepcopy(list(payload["edges"]))
        if "edges" not in meta:
            meta["edges"] = copy.deepcopy(list(payload["edges"]))

    if "parameters" in payload and payload.get("parameters") is not None:
        if "parameters" not in unwrapped:
            unwrapped["parameters"] = copy.deepcopy(list(payload["parameters"]))
        if "parameters" not in meta:
            meta["parameters"] = copy.deepcopy(list(payload["parameters"]))

    if "template_generalized" in payload and "template_generalized" not in meta:
        meta["template_generalized"] = bool(payload["template_generalized"])

    if "source_trace_count" in payload and "source_trace_count" not in meta:
        meta["source_trace_count"] = int(payload["source_trace_count"])

    unwrapped["metadata"] = meta
    envelope_meta = {
        "workflow_id": env_wf_id,
        "template_generalized": bool(meta.get("template_generalized", False)),
        "source_trace_count": int(meta.get("source_trace_count", 1)),
    }
    return unwrapped, envelope_meta


def _finalize_compiled_dag(
    *,
    workflow_id: str,
    dag_nodes: Sequence[DagNode | Mapping[str, Any]],
    edges_out: list[dict[str, Any]],
    parameters: list[dict[str, Any]],
    gear_summary: dict[str, int],
    validation: dict[str, Any],
    ops_dir: Path | str | None,
    emit_telemetry: bool,
    telemetry_before: str,
    telemetry_detail: Mapping[str, Any],
    template_generalized: bool = False,
    source_trace_count: int = 1,
    extra_metadata: Mapping[str, Any] | None = None,
) -> HybridCompileResult:
    """Compile validated nodes via ``dag.compile_dag``, emit optional telemetry, and return envelope."""
    metadata: dict[str, Any] = {
        "compiler_version": HYBRID_COMPILER_VERSION,
        "edges": edges_out,
        "parameters": parameters,
        "gear_summary": gear_summary,
        "template_generalized": template_generalized,
        "source_trace_count": source_trace_count,
    }
    if extra_metadata:
        for key, value in extra_metadata.items():
            metadata.setdefault(key, copy.deepcopy(value))
    plan: DagPlan = compile_dag(
        plan_id=workflow_id,
        nodes=dag_nodes,
        metadata=metadata,
    )
    dag_dict = plan.to_dict()
    c_hash = plan.canonical_hash()
    telemetry: dict[str, Any] = {}
    if emit_telemetry:
        telemetry = emit_compiler_telemetry(
            action="compile",
            receipt_id=c_hash[:16],
            before=telemetry_before,
            after=f"compiled:{c_hash[:12]}",
            effective=True,
            ops_dir=ops_dir,
            detail=dict(telemetry_detail),
        )
    return HybridCompileResult(
        ok=True,
        workflow_id=workflow_id,
        schema_version=SCHEMA_VERSION,
        dag=dag_dict,
        edges=tuple(edges_out),
        parameters=tuple(parameters),
        gear_summary=gear_summary,
        validation=validation,
        bucket_a_violations=(),
        telemetry=telemetry,
        canonical_hash=c_hash,
        template_generalized=template_generalized,
        source_trace_count=source_trace_count,
    )


def _attach_portal_verbs(dag_nodes: Sequence[DagNode]) -> list[DagNode]:
    """Attach canonical ``portal_verb`` metadata when a node references a registered portal verb."""
    if not dag_nodes:
        return []
    candidates: list[tuple[int, str]] = []
    for idx, node in enumerate(dag_nodes):
        spec = node.spec
        if not isinstance(spec, Mapping):
            continue
        for key in ("portal_verb", "target_id", "ref"):
            val = spec.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append((idx, val.strip()))
                break
    if not candidates:
        return list(dag_nodes)

    from fractalpus.smartscripts.auto_composer import get_portal_verb_spec

    updated = list(dag_nodes)
    for idx, candidate in candidates:
        verb_id = candidate.split("@", 1)[0]
        pv_spec = get_portal_verb_spec(verb_id)
        if pv_spec is None:
            continue
        node = updated[idx]
        if node.spec.get("portal_verb") == pv_spec.verb_id:
            continue
        new_spec = copy.deepcopy(dict(node.spec))
        new_spec["portal_verb"] = pv_spec.verb_id
        updated[idx] = DagNode(
            id=node.id,
            kind=node.kind,
            depends_on=node.depends_on,
            spec=new_spec,
            optional_stub=node.optional_stub,
        )
    return updated


def _compile_portal_composition_payload(
    payload: Mapping[str, Any],
    *,
    workflow_id: str | None,
    ops_dir: Path | str | None,
    emit_telemetry: bool,
) -> HybridCompileResult:
    """Delegate ``portal.composition.v1`` payloads to ``auto_composer`` lazily."""
    from fractalpus.smartscripts.auto_composer import (
        render_smartscript_v2_dag,
        validate_portal_plan,
    )

    wf_id = _slugify_id(
        workflow_id
        or payload.get("composition_id")
        or payload.get("workflow_id")
        or payload.get("plan_id")
        or payload.get("id")
        or "portal_composition",
        "portal_composition",
    )
    report = validate_portal_plan(payload, raise_on_error=False)
    if not report.valid:
        errors = [{"code": "portal_validation_error", "message": msg} for msg in report.errors]
        telemetry: dict[str, Any] = {}
        if emit_telemetry:
            telemetry = emit_compiler_telemetry(
                action="compile",
                receipt_id=f"invalid:{wf_id}",
                before="portal.composition.v1",
                after=f"invalid:{len(errors)}_errors",
                effective=False,
                ops_dir=ops_dir,
                detail={"workflow_id": wf_id, "error_count": len(errors)},
            )
        return HybridCompileResult(
            ok=False,
            workflow_id=wf_id,
            schema_version=SCHEMA_VERSION,
            dag=None,
            edges=(),
            parameters=(),
            gear_summary={g: 0 for g in VALID_GEARS},
            validation={
                "valid": False,
                "errors": errors,
                "warnings": [{"code": "portal_warning", "message": w} for w in report.warnings],
                "bucket_a_violations": [],
                "cycle_paths": [],
                "topo_order": list(report.topo_order),
            },
            bucket_a_violations=(),
            telemetry=telemetry,
            canonical_hash=None,
            template_generalized=False,
            source_trace_count=1,
        )

    rendered_dag = render_smartscript_v2_dag(payload)
    raw_nodes = [n for n in rendered_dag.get("nodes", ()) if isinstance(n, Mapping)]
    dag_nodes = _attach_portal_verbs([DagNode.from_dict(n) for n in raw_nodes])
    gear_summary = _compute_gear_summary(raw_nodes)
    validation = {
        "valid": True,
        "errors": [],
        "warnings": [{"code": "portal_warning", "message": w} for w in report.warnings],
        "bucket_a_violations": [],
        "cycle_paths": [],
        "topo_order": list(report.topo_order),
    }
    rendered_meta = rendered_dag.get("metadata") if isinstance(rendered_dag.get("metadata"), Mapping) else {}
    return _finalize_compiled_dag(
        workflow_id=wf_id,
        dag_nodes=dag_nodes,
        edges_out=[],
        parameters=[],
        gear_summary=gear_summary,
        validation=validation,
        ops_dir=ops_dir,
        emit_telemetry=emit_telemetry,
        telemetry_before="portal.composition.v1",
        telemetry_detail={"workflow_id": wf_id, "node_count": len(dag_nodes)},
        template_generalized=False,
        source_trace_count=1,
        extra_metadata=rendered_meta,
    )


def _fail_closed_compile_result(
    wf_id: str,
    exc: Exception,
    *,
    ops_dir: Path | str | None,
    emit_telemetry: bool,
    template_generalized: bool = False,
    source_trace_count: int = 1,
) -> HybridCompileResult:
    msg = str(exc)
    msg_l = msg.lower()
    if "g9" in msg_l or "clock/timer" in msg_l:
        code = "g9_timer_trigger_violation"
    elif "empty aligned spine" in msg_l:
        code = "empty_aligned_spine"
    else:
        code = "dag_schema_error"
    errors = [{"code": code, "message": msg}]
    telemetry: dict[str, Any] = {}
    if emit_telemetry:
        telemetry = emit_compiler_telemetry(
            action="compile",
            receipt_id=f"failed:{wf_id}",
            before="raw_workflow",
            after=f"invalid:{code}",
            effective=False,
            ops_dir=ops_dir,
            detail={"workflow_id": wf_id, "error_code": code},
        )
    return HybridCompileResult(
        ok=False,
        workflow_id=wf_id,
        schema_version=SCHEMA_VERSION,
        dag=None,
        edges=(),
        parameters=(),
        gear_summary={g: 0 for g in VALID_GEARS},
        validation={
            "valid": False,
            "errors": errors,
            "warnings": [],
            "bucket_a_violations": [],
            "cycle_paths": [],
            "topo_order": [],
        },
        bucket_a_violations=(),
        telemetry=telemetry,
        canonical_hash=None,
        template_generalized=template_generalized,
        source_trace_count=source_trace_count,
    )


def compile_workflow(
    payload: Any,
    *,
    workflow_id: str | None = None,
    ops_dir: Path | str | None = None,
    emit_telemetry: bool = True,
    repo_root: Path | None = None,
) -> HybridCompileResult:
    """Compile a trace, multi-trace bundle, or DAG dict into a canonical ``smartscript.v2`` Hybrid DAG."""
    fallback_wf_id = _slugify_id(
        workflow_id
        or (
            payload.get("workflow_id") or payload.get("plan_id") or payload.get("id")
            if isinstance(payload, Mapping)
            else None
        )
        or "hybrid_workflow",
        "hybrid_workflow",
    )
    try:
        return _compile_workflow_inner(
            payload,
            workflow_id=workflow_id,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
            repo_root=repo_root,
        )
    except (HybridCompilerError, DagValidationError) as exc:
        src_count = (
            len(payload)
            if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes))
            else (
                len(payload["traces"])
                if isinstance(payload, Mapping)
                and isinstance(payload.get("traces"), Sequence)
                and not isinstance(payload.get("traces"), (str, bytes))
                else 1
            )
        )
        return _fail_closed_compile_result(
            fallback_wf_id,
            exc,
            ops_dir=ops_dir,
            emit_telemetry=emit_telemetry,
            template_generalized=False,
            source_trace_count=max(1, src_count),
        )


def _compile_workflow_inner(
    payload: Any,
    *,
    workflow_id: str | None = None,
    ops_dir: Path | str | None = None,
    emit_telemetry: bool = True,
    repo_root: Path | None = None,
) -> HybridCompileResult:
    # Bucket-A fail-closed FIRST.
    violations = scan_bucket_a_violations(payload, repo_root=repo_root)
    if violations:
        wf_id = _slugify_id(
            workflow_id
            or (payload.get("workflow_id") or payload.get("plan_id") or payload.get("id") if isinstance(payload, Mapping) else None)
            or "rejected_workflow",
            "rejected_workflow",
        )
        telemetry: dict[str, Any] = {}
        if emit_telemetry:
            telemetry = emit_compiler_telemetry(
                action="compile",
                receipt_id=f"bucket_a:{wf_id}",
                before="raw_workflow",
                after=f"blocked:{len(violations)}_bucket_a_violations",
                effective=False,
                ops_dir=ops_dir,
                detail={"violation_count": len(violations)},
            )
        return HybridCompileResult(
            ok=False,
            workflow_id=wf_id,
            schema_version=SCHEMA_VERSION,
            dag=None,
            edges=(),
            parameters=(),
            gear_summary={g: 0 for g in VALID_GEARS},
            validation={
                "valid": False,
                "errors": [
                    {
                        "code": "bucket_a_violation",
                        "category": v["category"],
                        "node_id": v["node_id"],
                        "message": v["message"],
                    }
                    for v in violations
                ],
                "warnings": [],
                "bucket_a_violations": violations,
                "cycle_paths": [],
                "topo_order": [],
            },
            bucket_a_violations=tuple(violations),
            telemetry=telemetry,
            canonical_hash=None,
            template_generalized=False,
            source_trace_count=1,
        )

    template_generalized = False
    source_trace_count = 1
    parameters: list[dict[str, Any]] = []
    edges_out: list[dict[str, Any]] = []

    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        if len(payload) >= 2:
            gen = generalize_multi_trace(payload, workflow_id=workflow_id)
            wf_id = gen["workflow_id"]
            steps = gen["aligned_steps"]
            parameters = gen["parameters"]
            template_generalized = True
            source_trace_count = gen["trace_count"]
            h_nodes, h_edges, dag_nodes = _lower_steps_to_hybrid(steps)
            edges_out = [e.to_dict() for e in h_edges]
            candidate_nodes = [n.to_dict() for n in h_nodes]
        elif len(payload) == 1 and isinstance(payload[0], Mapping):
            return compile_workflow(
                payload[0],
                workflow_id=workflow_id,
                ops_dir=ops_dir,
                emit_telemetry=emit_telemetry,
                repo_root=repo_root,
            )
        else:
            raise HybridCompilerError("compile_workflow received an empty sequence")
    elif isinstance(payload, Mapping):
        if payload.get("schema_version") == "portal.composition.v1":
            return _compile_portal_composition_payload(
                payload,
                workflow_id=workflow_id,
                ops_dir=ops_dir,
                emit_telemetry=emit_telemetry,
            )
        if isinstance(payload.get("traces"), Sequence) and not isinstance(payload.get("traces"), (str, bytes)):
            traces = payload["traces"]
            if len(traces) >= 2:
                gen = generalize_multi_trace(
                    traces,
                    workflow_id=workflow_id or payload.get("workflow_id") or payload.get("id"),
                )
                wf_id = gen["workflow_id"]
                steps = gen["aligned_steps"]
                parameters = gen["parameters"]
                template_generalized = True
                source_trace_count = gen["trace_count"]
                h_nodes, h_edges, dag_nodes = _lower_steps_to_hybrid(steps)
                edges_out = [e.to_dict() for e in h_edges]
                candidate_nodes = [n.to_dict() for n in h_nodes]
            elif len(traces) == 1 and isinstance(traces[0], Mapping):
                return compile_workflow(
                    traces[0],
                    workflow_id=workflow_id or payload.get("workflow_id"),
                    ops_dir=ops_dir,
                    emit_telemetry=emit_telemetry,
                    repo_root=repo_root,
                )
            else:
                raise HybridCompilerError("'traces' bundle must contain at least one trace mapping")
        elif (
            isinstance(payload.get("nodes"), Sequence)
            and not isinstance(payload.get("nodes"), (str, bytes))
        ) or (
            _unwrap_compile_envelope(payload) is not None
        ):
            unwrapped_pair = _unwrap_compile_envelope(payload)
            if unwrapped_pair is not None:
                dag_payload, env_meta = unwrapped_pair
                template_generalized = env_meta["template_generalized"]
                source_trace_count = env_meta["source_trace_count"]
                wf_id = _slugify_id(
                    workflow_id
                    or env_meta["workflow_id"]
                    or dag_payload.get("workflow_id")
                    or dag_payload.get("plan_id")
                    or dag_payload.get("id")
                    or "hybrid_workflow",
                    "hybrid_workflow",
                )
            else:
                dag_payload = dict(payload)
                wf_id = _slugify_id(
                    workflow_id or payload.get("workflow_id") or payload.get("plan_id") or payload.get("id") or "hybrid_workflow",
                    "hybrid_workflow",
                )

            if not isinstance(dag_payload.get("nodes"), Sequence) or isinstance(dag_payload.get("nodes"), (str, bytes)):
                return HybridCompileResult(
                    ok=False,
                    workflow_id=wf_id,
                    schema_version=SCHEMA_VERSION,
                    dag=None,
                    edges=(),
                    parameters=(),
                    gear_summary={g: 0 for g in VALID_GEARS},
                    validation={
                        "valid": False,
                        "errors": [{"code": "invalid_nodes_container", "message": "'nodes' must be a list of node mappings"}],
                        "warnings": [],
                        "bucket_a_violations": [],
                        "cycle_paths": [],
                        "topo_order": [],
                    },
                    bucket_a_violations=(),
                    telemetry={},
                    canonical_hash=None,
                    template_generalized=template_generalized,
                    source_trace_count=source_trace_count,
                )

            raw_nodes_seq = dag_payload["nodes"]
            raw_nodes = [n for n in raw_nodes_seq if isinstance(n, Mapping)]
            meta = dag_payload.get("metadata") if isinstance(dag_payload.get("metadata"), Mapping) else {}
            raw_edges_obj = dag_payload.get("edges") if dag_payload.get("edges") is not None else meta.get("edges", ())
            raw_params_obj = dag_payload.get("parameters") if dag_payload.get("parameters") is not None else meta.get("parameters", ())
            if not isinstance(raw_edges_obj, Sequence) or isinstance(raw_edges_obj, (str, bytes)):
                return HybridCompileResult(
                    ok=False,
                    workflow_id=wf_id,
                    schema_version=SCHEMA_VERSION,
                    dag=None,
                    edges=(),
                    parameters=(),
                    gear_summary=_compute_gear_summary(raw_nodes),
                    validation={
                        "valid": False,
                        "errors": [{"code": "invalid_edges_container", "message": f"'edges' must be a list of edge mappings, got {type(raw_edges_obj).__name__}"}],
                        "warnings": [],
                        "bucket_a_violations": [],
                        "cycle_paths": [],
                        "topo_order": [],
                    },
                    bucket_a_violations=(),
                    telemetry={},
                    canonical_hash=None,
                    template_generalized=template_generalized,
                    source_trace_count=source_trace_count,
                )
            if not isinstance(raw_params_obj, Sequence) or isinstance(raw_params_obj, (str, bytes)):
                raw_params_obj = ()
            edges_out = [dict(e) for e in raw_edges_obj if isinstance(e, Mapping)]
            parameters = [dict(p) for p in raw_params_obj if isinstance(p, Mapping)]

            if not raw_nodes:
                telemetry = {}
                if emit_telemetry:
                    telemetry = emit_compiler_telemetry(
                        action="compile",
                        receipt_id=f"empty:{wf_id}",
                        before="raw_dag",
                        after="invalid:empty_dag",
                        effective=False,
                        ops_dir=ops_dir,
                        detail={"error_count": 1},
                    )
                return HybridCompileResult(
                    ok=False,
                    workflow_id=wf_id,
                    schema_version=SCHEMA_VERSION,
                    dag=None,
                    edges=tuple(edges_out),
                    parameters=tuple(parameters),
                    gear_summary={g: 0 for g in VALID_GEARS},
                    validation={
                        "valid": False,
                        "errors": [{"code": "empty_dag", "message": "DAG must contain at least one node"}],
                        "warnings": [],
                        "bucket_a_violations": [],
                        "cycle_paths": [],
                        "topo_order": [],
                    },
                    bucket_a_violations=(),
                    telemetry=telemetry,
                    canonical_hash=None,
                    template_generalized=template_generalized,
                    source_trace_count=source_trace_count,
                )

            val = validate_hybrid_dag(dag_payload, repo_root=repo_root, check_bucket_a=False)
            gear_summary = _compute_gear_summary(raw_nodes)
            if not val.valid:
                telemetry = {}
                if emit_telemetry:
                    telemetry = emit_compiler_telemetry(
                        action="compile",
                        receipt_id=f"invalid:{wf_id}",
                        before="raw_dag",
                        after=f"invalid:{len(val.errors)}_errors",
                        effective=False,
                        ops_dir=ops_dir,
                        detail={"error_count": len(val.errors)},
                    )
                return HybridCompileResult(
                    ok=False,
                    workflow_id=wf_id,
                    schema_version=SCHEMA_VERSION,
                    dag=None,
                    edges=tuple(edges_out),
                    parameters=tuple(parameters),
                    gear_summary=gear_summary,
                    validation=val.to_dict(),
                    bucket_a_violations=(),
                    telemetry=telemetry,
                    canonical_hash=None,
                    template_generalized=template_generalized,
                    source_trace_count=source_trace_count,
                )

            node_id_list = [str(n["id"]).strip() for n in raw_nodes if isinstance(n.get("id"), str) and n["id"].strip()]
            edge_preds = _edge_predecessors_map(node_id_list, edges_out)
            dag_nodes = _attach_portal_verbs(
                [
                    _build_dag_node_from_mapping(
                        n,
                        extra_depends_on=edge_preds.get(str(n["id"]).strip(), ()),
                    )
                    for n in raw_nodes
                ]
            )
            return _finalize_compiled_dag(
                workflow_id=wf_id,
                dag_nodes=dag_nodes,
                edges_out=edges_out,
                parameters=parameters,
                gear_summary=gear_summary,
                validation=val.to_dict(),
                ops_dir=ops_dir,
                emit_telemetry=emit_telemetry,
                telemetry_before="raw_dag",
                telemetry_detail={"workflow_id": wf_id, "node_count": len(dag_nodes)},
                template_generalized=template_generalized,
                source_trace_count=source_trace_count,
            )
        else:
            wf_id = _slugify_id(
                workflow_id or payload.get("workflow_id") or payload.get("plan_id") or payload.get("id") or "hybrid_workflow",
                "hybrid_workflow",
            )
            raw_explicit_edges = payload.get("edges")
            if raw_explicit_edges is not None:
                if not isinstance(raw_explicit_edges, Sequence) or isinstance(raw_explicit_edges, (str, bytes)):
                    return HybridCompileResult(
                        ok=False,
                        workflow_id=wf_id,
                        schema_version=SCHEMA_VERSION,
                        dag=None,
                        edges=(),
                        parameters=(),
                        gear_summary={g: 0 for g in VALID_GEARS},
                        validation={
                            "valid": False,
                            "errors": [
                                {
                                    "code": "invalid_edges_container",
                                    "message": f"'edges' must be a list of edge mappings, got {type(raw_explicit_edges).__name__}",
                                }
                            ],
                            "warnings": [],
                            "bucket_a_violations": [],
                            "cycle_paths": [],
                            "topo_order": [],
                        },
                        bucket_a_violations=(),
                        telemetry={},
                        canonical_hash=None,
                        template_generalized=False,
                        source_trace_count=1,
                    )
                if any(not isinstance(e, Mapping) for e in raw_explicit_edges):
                    return HybridCompileResult(
                        ok=False,
                        workflow_id=wf_id,
                        schema_version=SCHEMA_VERSION,
                        dag=None,
                        edges=(),
                        parameters=(),
                        gear_summary={g: 0 for g in VALID_GEARS},
                        validation={
                            "valid": False,
                            "errors": [{"code": "invalid_edge", "message": "Each edge entry must be a mapping"}],
                            "warnings": [],
                            "bucket_a_violations": [],
                            "cycle_paths": [],
                            "topo_order": [],
                        },
                        bucket_a_violations=(),
                        telemetry={},
                        canonical_hash=None,
                        template_generalized=False,
                        source_trace_count=1,
                    )
            steps = _extract_trace_steps(payload)
            if not steps:
                raise HybridCompilerError(
                    "Workflow payload must contain 'steps', 'trajectory', 'traces', or 'nodes'"
                )
            h_nodes, h_edges, dag_nodes = _lower_steps_to_hybrid(
                steps,
                explicit_edges=raw_explicit_edges,
            )
            edges_out = [e.to_dict() for e in h_edges]
            candidate_nodes = [n.to_dict() for n in h_nodes]
    else:
        raise HybridCompilerError(f"Unsupported workflow payload type: {type(payload).__name__}")

    candidate_dag = {
        "schema_version": SCHEMA_VERSION,
        "plan_id": wf_id,
        "nodes": candidate_nodes,
        "edges": edges_out,
    }
    val = validate_hybrid_dag(candidate_dag, repo_root=repo_root, check_bucket_a=False)
    gear_summary = _compute_gear_summary(candidate_nodes)
    if not val.valid:
        telemetry = {}
        if emit_telemetry:
            telemetry = emit_compiler_telemetry(
                action="compile",
                receipt_id=f"invalid:{wf_id}",
                before="trace",
                after=f"invalid:{len(val.errors)}_errors",
                effective=False,
                ops_dir=ops_dir,
                detail={"error_count": len(val.errors)},
            )
        return HybridCompileResult(
            ok=False,
            workflow_id=wf_id,
            schema_version=SCHEMA_VERSION,
            dag=None,
            edges=tuple(edges_out),
            parameters=tuple(parameters),
            gear_summary=gear_summary,
            validation=val.to_dict(),
            bucket_a_violations=(),
            telemetry=telemetry,
            canonical_hash=None,
            template_generalized=template_generalized,
            source_trace_count=source_trace_count,
        )

    dag_nodes = _attach_portal_verbs(dag_nodes)
    return _finalize_compiled_dag(
        workflow_id=wf_id,
        dag_nodes=dag_nodes,
        edges_out=edges_out,
        parameters=parameters,
        gear_summary=gear_summary,
        validation=val.to_dict(),
        ops_dir=ops_dir,
        emit_telemetry=emit_telemetry,
        telemetry_before=f"traces:{source_trace_count}",
        telemetry_detail={
            "workflow_id": wf_id,
            "node_count": len(dag_nodes),
            "template_generalized": template_generalized,
        },
        template_generalized=template_generalized,
        source_trace_count=source_trace_count,
    )


def validate_workflow(
    payload: Any,
    *,
    ops_dir: Path | str | None = None,
    emit_telemetry: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Validate a workflow trace, bundle, DAG dict, or ``HybridCompileResult`` envelope without raising."""
    if isinstance(payload, Mapping):
        unwrapped_pair = _unwrap_compile_envelope(payload)
        is_raw_dag = isinstance(payload.get("nodes"), Sequence) and not isinstance(payload.get("nodes"), (str, bytes))
        if unwrapped_pair is not None or is_raw_dag:
            outer_violations = scan_bucket_a_violations(payload, repo_root=repo_root)
            if unwrapped_pair is not None:
                dag_target, env_meta = unwrapped_pair
                wf_id = _slugify_id(
                    env_meta["workflow_id"]
                    or dag_target.get("workflow_id")
                    or dag_target.get("plan_id")
                    or dag_target.get("id")
                    or "workflow",
                    "workflow",
                )
            else:
                dag_target = payload
                wf_id = _slugify_id(
                    payload.get("workflow_id") or payload.get("plan_id") or payload.get("id") or "workflow",
                    "workflow",
                )
            val = validate_hybrid_dag(dag_target, repo_root=repo_root, check_bucket_a=False)
            merged_errors = list(val.errors)
            for v in outer_violations:
                merged_errors.append(
                    {
                        "code": "bucket_a_violation",
                        "category": v["category"],
                        "node_id": v["node_id"],
                        "message": v["message"],
                    }
                )
            is_valid = len(merged_errors) == 0
            telemetry: dict[str, Any] = {}
            if emit_telemetry:
                telemetry = emit_compiler_telemetry(
                    action="validate",
                    receipt_id=f"validate:{wf_id}",
                    before="unvalidated",
                    after="valid" if is_valid else f"invalid:{len(merged_errors)}",
                    effective=is_valid,
                    ops_dir=ops_dir,
                    detail={"workflow_id": wf_id, "valid": is_valid},
                )
            result = val.to_dict()
            result["valid"] = is_valid
            result["errors"] = merged_errors
            result["bucket_a_violations"] = outer_violations
            result["ok"] = is_valid
            result["workflow_id"] = wf_id
            result["schema_version"] = SCHEMA_VERSION
            result["telemetry"] = telemetry
            return result

    compiled = compile_workflow(
        payload,
        ops_dir=ops_dir,
        emit_telemetry=False,
        repo_root=repo_root,
    )
    is_valid = bool(compiled.ok and compiled.validation.get("valid", compiled.ok))
    telemetry_v: dict[str, Any] = {}
    if emit_telemetry:
        telemetry_v = emit_compiler_telemetry(
            action="validate",
            receipt_id=f"validate:{compiled.workflow_id}",
            before="unvalidated",
            after="valid" if is_valid else f"invalid:{len(compiled.validation.get('errors', ()))}",
            effective=is_valid,
            ops_dir=ops_dir,
            detail={"workflow_id": compiled.workflow_id, "valid": is_valid},
        )
    out = dict(compiled.validation)
    out["ok"] = compiled.ok
    out["workflow_id"] = compiled.workflow_id
    out["schema_version"] = compiled.schema_version
    out["telemetry"] = telemetry_v
    return out


def explain_workflow(
    payload: Any,
    *,
    ops_dir: Path | str | None = None,
    emit_telemetry: bool = True,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Return a structured JSON-serializable explanation of gear routing, edges, params, and savings."""
    compiled = compile_workflow(
        payload,
        ops_dir=ops_dir,
        emit_telemetry=False,
        repo_root=repo_root,
    )
    gear_routing: list[dict[str, Any]] = []
    if compiled.dag is not None:
        for node in compiled.dag.get("nodes", ()):
            spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
            gear_routing.append(
                {
                    "id": node.get("id"),
                    "kind": node.get("kind"),
                    "gear": spec.get("gear") or _DAG_KIND_TO_GEAR.get(str(node.get("kind")), GEAR_BLOOD_S0),
                    "model": spec.get("model"),
                    "wire_type": spec.get("wire_type"),
                    "reason": spec.get("reason", ""),
                }
            )

    savings = _estimate_savings(compiled.gear_summary)
    val = compiled.validation
    errors = list(val.get("errors", ()))
    cycle_paths = list(val.get("cycle_paths", ()))
    bucket_a = list(compiled.bucket_a_violations)

    if compiled.ok:
        summary = (
            f"Compiled workflow '{compiled.workflow_id}' ({compiled.schema_version}) with "
            f"{savings['total_nodes']} nodes "
            f"(s0={savings['blood_s0_nodes']}, s1={savings['jev_s1_nodes']}, "
            f"s2={savings['embedded_s2_nodes']}, esc={savings['agentic_escalate_nodes']})."
        )
    elif bucket_a:
        summary = (
            f"Rejected workflow '{compiled.workflow_id}': "
            f"{len(bucket_a)} Bucket-A safety rail violation(s)."
        )
    else:
        summary = (
            f"Invalid workflow '{compiled.workflow_id}': "
            f"{len(errors)} error(s), {len(cycle_paths)} cycle(s)."
        )

    telemetry: dict[str, Any] = {}
    if emit_telemetry:
        telemetry = emit_compiler_telemetry(
            action="explain",
            receipt_id=f"explain:{compiled.workflow_id}",
            before="workflow_input",
            after="explained_ok" if compiled.ok else "explained_invalid",
            effective=compiled.ok,
            ops_dir=ops_dir,
            detail={"workflow_id": compiled.workflow_id, "ok": compiled.ok},
        )

    return {
        "ok": compiled.ok,
        "workflow_id": compiled.workflow_id,
        "schema_version": compiled.schema_version,
        "valid": bool(val.get("valid", compiled.ok)),
        "gear_summary": dict(compiled.gear_summary),
        "gear_routing": gear_routing,
        "edges": list(compiled.edges),
        "parameters": list(compiled.parameters),
        "template_generalized": compiled.template_generalized,
        "source_trace_count": compiled.source_trace_count,
        "estimated_savings": savings,
        "bucket_a_violations": bucket_a,
        "errors": errors,
        "cycle_paths": cycle_paths,
        "summary": summary,
        "telemetry": telemetry,
    }
