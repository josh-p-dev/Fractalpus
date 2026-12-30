"""Standalone 1-5 turn ``:floor`` DeepSeek + Jev Micro-Mind Blueprint Compiler.

Compiles recurring multi-turn cognitive chores from repo traces or specs into
standalone, auto-dissolving ``MicroMindBlueprintV1`` blueprints backed by
:class:`fractalpus.sovereign.ephemeral_mind.EphemeralMindSpec`, OpenRouter
``deepseek/deepseek-v4.1-flash-1214:floor`` (``provider.sort="price"``, zero
invented caps), and hosted ``jev-1.16.0`` verification gates.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
)
from fractalpus.intel.openrouter_client import redact_egress_text
from fractalpus.onboarding.starter_config import build_starter_config
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindReceipt,
    EphemeralMindSpec,
    IndividualCartridge,
    run_ephemeral_mind,
)

BLUEPRINT_SCHEMA_VERSION: str = "micro_mind_blueprint.v1"
DEFAULT_FLOOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
DEFAULT_JEV_MODEL: str = HOSTED_JEV_MODEL_ID
MIN_BLUEPRINT_TURNS: int = 1
MAX_BLUEPRINT_TURNS: int = 5
DEFAULT_BLUEPRINTS_REL_DIR: str = ".ops/distill_mind_blueprints"

_VALID_JEV_QUESTION_TYPES = frozenset({"noul", "choice", "score", "box"})
_VALID_ROUTING_MODES = frozenset({"standard", "fast", "batch", "tee"})
_VALID_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high"})
_BANNED_MODEL_FRAGMENTS = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(value: str, *, fallback: str = "micro-mind") -> str:
    slug = _SLUG_RE.sub("-", value.strip().lower()).strip("-")
    return slug[:64] if slug else fallback


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _parse_strict_int(value: Any, *, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {value!r}")
    return value


def _check_additional_properties(value: Any, schema: Mapping[str, Any]) -> list[str]:
    """Enforce ``additionalProperties: false`` recursively for object schemas."""
    violations: list[str] = []
    if schema.get("type") == "object" and isinstance(value, Mapping):
        props = schema.get("properties")
        prop_keys = set(props.keys()) if isinstance(props, Mapping) else set()
        if schema.get("additionalProperties") is False:
            extra = sorted(str(k) for k in value.keys() if k not in prop_keys)
            if extra:
                violations.append(f"unexpected additional properties: {extra}")
        if isinstance(props, Mapping):
            for key, subschema in props.items():
                if key in value and isinstance(subschema, Mapping):
                    violations.extend(_check_additional_properties(value[key], subschema))
    elif schema.get("type") == "array" and isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for item in value:
                violations.extend(_check_additional_properties(item, item_schema))
    return violations


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _canonical_digest(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class JevVerificationGateV1:
    """Hosted ``jev-1.16.0`` verification gate attached to a micro-mind blueprint."""

    gate_id: str
    instructions: str
    question_type: str = "noul"
    model: str = DEFAULT_JEV_MODEL
    threshold: float = 0.7
    required: bool = True
    caller_scope: str = "fractalpus.pilots.distill_mind"

    def __post_init__(self) -> None:
        if not self.gate_id.strip():
            raise ValueError("gate_id must be non-empty")
        if not self.instructions.strip():
            raise ValueError("instructions must be non-empty")
        if self.question_type not in _VALID_JEV_QUESTION_TYPES:
            raise ValueError(
                f"question_type must be one of {sorted(_VALID_JEV_QUESTION_TYPES)}, "
                f"got {self.question_type!r}"
            )
        if not isinstance(self.threshold, (int, float)) or isinstance(self.threshold, bool):
            raise ValueError(f"threshold must be numeric, got {self.threshold!r}")
        if not math.isfinite(float(self.threshold)) or not (0.0 <= float(self.threshold) <= 1.0):
            raise ValueError(f"threshold must be finite and in [0.0, 1.0], got {self.threshold!r}")
        if not self.model.strip():
            raise ValueError("Jev gate model must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "model": self.model,
            "question_type": self.question_type,
            "instructions": self.instructions,
            "threshold": float(self.threshold),
            "required": bool(self.required),
            "caller_scope": self.caller_scope,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> JevVerificationGateV1:
        return cls(
            gate_id=str(data["gate_id"]),
            instructions=str(data["instructions"]),
            question_type=str(data.get("question_type", "noul")),
            model=str(data.get("model", DEFAULT_JEV_MODEL)),
            threshold=float(data.get("threshold", 0.7)),
            required=bool(data.get("required", True)),
            caller_scope=str(data.get("caller_scope", "fractalpus.pilots.distill_mind")),
        )


@dataclass(frozen=True, slots=True)
class MicroMindBlueprintV1:
    """Standalone, auto-dissolving 1-5 turn micro-mind blueprint contract."""

    blueprint_id: str
    title: str
    task_kind: str
    specialty: str
    system_prompt: str
    max_turns: int
    output_schema: dict[str, Any]
    jev_gates: tuple[JevVerificationGateV1, ...] = field(default_factory=tuple)
    schema_version: str = BLUEPRINT_SCHEMA_VERSION
    model: str = DEFAULT_FLOOR_MODEL
    provider_sort: str = "price"
    allow_fallbacks: bool = True
    allowed_tools: tuple[str, ...] = field(default_factory=tuple)
    routing_mode: str = "standard"
    reasoning_effort: str | None = None
    temperature: float = 0.0
    max_tokens: int | None = None
    budget_cap_usd: float | None = None
    redact_egress: bool = True
    standalone_outside_ide: bool = True
    zero_context_rot: bool = True
    auto_dissolve: bool = True
    source_trace_digest: str = ""
    compiled_from_turns: int = 0
    evolved_scars: tuple[str, ...] = field(default_factory=tuple)
    falsification_criteria: tuple[str, ...] = field(default_factory=tuple)
    version: str = "1.0.0"
    created_at: str = ""
    name: str | None = None

    def __post_init__(self) -> None:
        if not self.blueprint_id.strip():
            raise ValueError("blueprint_id must be non-empty")
        if not self.title.strip():
            raise ValueError("title must be non-empty")
        if not self.task_kind.strip():
            raise ValueError("task_kind must be non-empty")
        if not self.specialty.strip():
            raise ValueError("specialty must be non-empty")
        if not self.system_prompt.strip():
            raise ValueError("system_prompt must be non-empty")
        if isinstance(self.max_turns, bool) or not isinstance(self.max_turns, int):
            raise ValueError(f"max_turns must be an integer, got {self.max_turns!r}")
        if not (MIN_BLUEPRINT_TURNS <= self.max_turns <= MAX_BLUEPRINT_TURNS):
            raise ValueError(
                f"max_turns must be in [{MIN_BLUEPRINT_TURNS}, {MAX_BLUEPRINT_TURNS}], "
                f"got {self.max_turns}"
            )
        if self.routing_mode not in _VALID_ROUTING_MODES:
            raise ValueError(
                f"routing_mode must be one of {sorted(_VALID_ROUTING_MODES)}, "
                f"got {self.routing_mode!r}"
            )
        if self.reasoning_effort is not None and self.reasoning_effort not in _VALID_REASONING_EFFORTS:
            raise ValueError(
                f"reasoning_effort must be one of {sorted(_VALID_REASONING_EFFORTS)}, "
                f"got {self.reasoning_effort!r}"
            )
        if not isinstance(self.output_schema, Mapping):
            raise ValueError("output_schema must be a JSON object mapping")

    def to_ephemeral_mind_spec(
        self,
        *,
        context_slice: Any = "",
        endpoint: str = OPENROUTER_ENDPOINT,
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        api_key: str | None = None,
        mind_id: str | None = None,
    ) -> EphemeralMindSpec:
        """Convert this blueprint into a runnable :class:`EphemeralMindSpec`."""
        cartridge = IndividualCartridge(
            cartridge_id=self.blueprint_id,
            specialty=self.specialty,
            system_prompt=self.system_prompt,
            allowed_tools=self.allowed_tools,
            # IndividualCartridge uses "none" as its internal sentinel to omit payload.reasoning.
            reasoning_effort=self.reasoning_effort if self.reasoning_effort is not None else "none",
            routing_mode=self.routing_mode,
            evolved_scars=self.evolved_scars,
            version=self.version,
        )
        return EphemeralMindSpec(
            cartridge=cartridge,
            context_slice=context_slice,
            max_turns=self.max_turns,
            output_schema=dict(self.output_schema),
            model=self.model,
            endpoint=endpoint,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            redact_egress=self.redact_egress,
            api_key=api_key,
            mind_id=mind_id,
        )

    @classmethod
    def from_ephemeral_mind_spec(
        cls,
        spec: EphemeralMindSpec,
        *,
        blueprint_id: str | None = None,
        title: str | None = None,
        task_kind: str = "recurring_chore",
        jev_gates: Sequence[JevVerificationGateV1] = (),
        provider_sort: str = "price",
        allow_fallbacks: bool = True,
        budget_cap_usd: float | None = None,
        source_trace_digest: str = "",
        compiled_from_turns: int = 0,
        created_at: str | None = None,
    ) -> MicroMindBlueprintV1:
        """Construct a ``MicroMindBlueprintV1`` from an existing :class:`EphemeralMindSpec`."""
        resolved_id = (blueprint_id or spec.cartridge.cartridge_id).strip()
        resolved_title = (title or spec.cartridge.specialty).strip()
        raw_schema = dict(spec.output_schema) if spec.output_schema is not None else {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        }
        return cls(
            blueprint_id=resolved_id,
            title=resolved_title,
            task_kind=task_kind,
            specialty=spec.cartridge.specialty,
            system_prompt=spec.cartridge.system_prompt,
            max_turns=spec.max_turns,
            output_schema=raw_schema,
            jev_gates=tuple(jev_gates),
            model=spec.model,
            provider_sort=provider_sort,
            allow_fallbacks=allow_fallbacks,
            allowed_tools=tuple(spec.cartridge.allowed_tools),
            routing_mode=spec.cartridge.routing_mode,
            reasoning_effort=(
                None if spec.cartridge.reasoning_effort == "none" else spec.cartridge.reasoning_effort
            ),
            temperature=spec.temperature,
            max_tokens=spec.max_tokens,
            budget_cap_usd=budget_cap_usd,
            redact_egress=spec.redact_egress,
            evolved_scars=tuple(spec.cartridge.evolved_scars),
            version=spec.cartridge.version,
            source_trace_digest=source_trace_digest,
            compiled_from_turns=compiled_from_turns,
            created_at=created_at or _utc_now_iso(),
        )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "blueprint_id": self.blueprint_id,
            "title": self.title,
            "task_kind": self.task_kind,
            "specialty": self.specialty,
            "system_prompt": self.system_prompt,
            "max_turns": self.max_turns,
            "model": self.model,
            "provider": {
                "sort": self.provider_sort,
                "allow_fallbacks": self.allow_fallbacks,
            },
            "allowed_tools": list(self.allowed_tools),
            "output_schema": dict(self.output_schema),
            "jev_gates": [g.to_dict() for g in self.jev_gates],
            "routing_mode": self.routing_mode,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "budget_cap_usd": self.budget_cap_usd,
            "redact_egress": self.redact_egress,
            "standalone_outside_ide": self.standalone_outside_ide,
            "zero_context_rot": self.zero_context_rot,
            "auto_dissolve": self.auto_dissolve,
            "source_trace_digest": self.source_trace_digest,
            "compiled_from_turns": self.compiled_from_turns,
            "evolved_scars": list(self.evolved_scars),
            "falsification_criteria": list(self.falsification_criteria),
            "version": self.version,
            "created_at": self.created_at,
        }
        if self.name is not None:
            payload["name"] = self.name
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MicroMindBlueprintV1:
        provider_raw = data.get("provider")
        if isinstance(provider_raw, Mapping):
            provider_sort = str(provider_raw.get("sort", "price"))
            allow_fallbacks = bool(provider_raw.get("allow_fallbacks", True))
        else:
            provider_sort = str(data.get("provider_sort", "price"))
            allow_fallbacks = bool(data.get("allow_fallbacks", True))

        raw_gates = data.get("jev_gates") or ()
        gates = tuple(
            g if isinstance(g, JevVerificationGateV1) else JevVerificationGateV1.from_dict(g)
            for g in raw_gates
        )
        raw_tools = data.get("allowed_tools") or ()
        raw_scars = data.get("evolved_scars") or ()
        raw_effort = data.get("reasoning_effort")
        reasoning_effort = (
            None
            if raw_effort is None or str(raw_effort).strip() == ""
            else str(raw_effort).strip()
        )
        raw_name = data.get("name")
        name = None if raw_name is None or str(raw_name).strip() == "" else str(raw_name).strip()
        return cls(
            schema_version=str(data.get("schema_version", BLUEPRINT_SCHEMA_VERSION)),
            blueprint_id=str(data["blueprint_id"]),
            title=str(data["title"]),
            name=name,
            task_kind=str(data["task_kind"]),
            specialty=str(data.get("specialty") or data["task_kind"]),
            system_prompt=str(data["system_prompt"]),
            max_turns=_parse_strict_int(data["max_turns"], field_name="max_turns"),
            model=str(data.get("model", DEFAULT_FLOOR_MODEL)),
            provider_sort=provider_sort,
            allow_fallbacks=allow_fallbacks,
            allowed_tools=tuple(str(t) for t in raw_tools),
            output_schema=dict(data["output_schema"]),
            jev_gates=gates,
            routing_mode=str(data.get("routing_mode", "standard")),
            reasoning_effort=reasoning_effort,
            temperature=float(data.get("temperature", 0.0)),
            max_tokens=(
                None
                if data.get("max_tokens") is None
                else _parse_strict_int(data["max_tokens"], field_name="max_tokens")
            ),
            budget_cap_usd=(
                None if data.get("budget_cap_usd") is None else float(data["budget_cap_usd"])
            ),
            redact_egress=bool(data.get("redact_egress", True)),
            standalone_outside_ide=bool(data.get("standalone_outside_ide", True)),
            zero_context_rot=bool(data.get("zero_context_rot", True)),
            auto_dissolve=bool(data.get("auto_dissolve", True)),
            source_trace_digest=str(data.get("source_trace_digest", "")),
            compiled_from_turns=int(data.get("compiled_from_turns", 0)),
            evolved_scars=tuple(str(s) for s in raw_scars),
            falsification_criteria=tuple(
                str(c).strip()
                for c in (data.get("falsification_criteria") or ())
                if str(c).strip()
            ),
            version=str(data.get("version", "1.0.0")),
            created_at=str(data.get("created_at", "")),
        )

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> MicroMindBlueprintV1:
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            raise ValueError("Blueprint JSON root must be an object")
        return cls.from_dict(parsed)


@dataclass(frozen=True, slots=True)
class BlueprintValidationResult:
    """Structured fail-closed validation result for a ``MicroMindBlueprintV1``."""

    ok: bool
    blueprint_id: str
    errors: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "blueprint_id": self.blueprint_id,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class CompiledBlueprintReceipt:
    """Receipt returned by :func:`compile_blueprint`."""

    blueprint: MicroMindBlueprintV1
    validation: BlueprintValidationResult
    ephemeral_spec_preview: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "blueprint": self.blueprint.to_dict(),
            "validation": self.validation.to_dict(),
            "ephemeral_spec_preview": dict(self.ephemeral_spec_preview),
        }


_TASK_PRESETS: dict[str, dict[str, Any]] = {
    "pr_forensic_summary": {
        "specialty": "pr-forensic-summary",
        "default_max_turns": 3,
        "instructions": (
            "Inspect the pull request diff, CI receipts, and changed file paths. "
            "Produce a concise, evidence-grounded forensic summary identifying behavioral "
            "changes, risk hotspots, missing tests, and exact merge readiness verdict."
        ),
        "output_schema": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["ready", "needs_work", "blocked"]},
                "summary": {"type": "string"},
                "changed_subsystems": {"type": "array", "items": {"type": "string"}},
                "risk_findings": {"type": "array", "items": {"type": "string"}},
                "missing_checks": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["verdict", "summary", "risk_findings"],
            "additionalProperties": False,
        },
        "jev_gates": (
            JevVerificationGateV1(
                gate_id="grounded_verdict",
                question_type="noul",
                instructions=(
                    "Does the PR forensic verdict directly match the cited diff and check receipts "
                    "without unsupported claims?"
                ),
                threshold=0.75,
            ),
        ),
    },
    "dependency_cve_audit": {
        "specialty": "dependency-cve-audit",
        "default_max_turns": 4,
        "instructions": (
            "Audit declared dependencies and lockfile versions against known vulnerability "
            "advisories. Emit affected packages, severity, exploitability context, and minimal "
            "upgrade paths."
        ),
        "output_schema": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["clean", "advisory_found", "critical"]},
                "summary": {"type": "string"},
                "findings": {"type": "array", "items": {"type": "object"}},
                "recommended_upgrades": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["verdict", "summary", "findings"],
            "additionalProperties": False,
        },
        "jev_gates": (
            JevVerificationGateV1(
                gate_id="cve_severity_calibrated",
                question_type="noul",
                instructions=(
                    "Are CVE findings backed by explicit package names and version evidence "
                    "with calibrated severity ratings?"
                ),
                threshold=0.8,
            ),
        ),
    },
    "log_root_cause_triage": {
        "specialty": "log-root-cause-triage",
        "default_max_turns": 4,
        "instructions": (
            "Analyze failure logs and stack traces to isolate the primary root cause, "
            "distinguish symptoms from triggering faults, and recommend the smallest fix."
        ),
        "output_schema": {
            "type": "object",
            "properties": {
                "root_cause": {"type": "string"},
                "confidence": {"type": "number"},
                "evidence_lines": {"type": "array", "items": {"type": "string"}},
                "suggested_fix": {"type": "string"},
            },
            "required": ["root_cause", "confidence", "evidence_lines"],
            "additionalProperties": False,
        },
        "jev_gates": (
            JevVerificationGateV1(
                gate_id="root_cause_supported",
                question_type="noul",
                instructions=(
                    "Does the stated root cause follow directly from the quoted log evidence lines?"
                ),
                threshold=0.75,
            ),
        ),
    },
    "doc_drift_check": {
        "specialty": "doc-drift-check",
        "default_max_turns": 3,
        "instructions": (
            "Compare documentation claims against the actual repository source and CLI/API "
            "surfaces. Report stale flags, renamed symbols, broken paths, and exact drift fixes."
        ),
        "output_schema": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["in_sync", "drift_detected"]},
                "summary": {"type": "string"},
                "drift_items": {"type": "array", "items": {"type": "object"}},
            },
            "required": ["verdict", "summary", "drift_items"],
            "additionalProperties": False,
        },
        "jev_gates": (
            JevVerificationGateV1(
                gate_id="drift_evidence_verified",
                question_type="noul",
                instructions=(
                    "Is every reported doc-drift item grounded in both a doc claim and "
                    "a contradicting source fact?"
                ),
                threshold=0.75,
            ),
        ),
    },
    "reopen_idea_revival": {
        "specialty": "reopen-idea-revival",
        "default_max_turns": 4,
        "instructions": (
            "Evaluate a reopened engineering idea against its trigger conditions and "
            "falsification criteria. Verify each criterion with concrete evidence before "
            "recommending whether to revive, defer, or archive the idea."
        ),
        "output_schema": {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["revive", "defer", "archive"]},
                "summary": {"type": "string"},
                "falsification_checks": {"type": "array", "items": {"type": "string"}},
                "recommended_action": {"type": "string"},
            },
            "required": ["verdict", "summary", "falsification_checks", "recommended_action"],
            "additionalProperties": False,
        },
        "jev_gates": (
            JevVerificationGateV1(
                gate_id="reopen_idea_falsification",
                question_type="noul",
                instructions=(
                    "Are the reopen idea verdict and recommended action strictly supported by "
                    "evidence-backed falsification checks against the trigger conditions?"
                ),
                threshold=0.75,
            ),
        ),
    },
}

_DEFAULT_PRESET: dict[str, Any] = {
    "specialty": "recurring-chore-micro-mind",
    "default_max_turns": 3,
    "instructions": (
        "Execute the recurring engineering task using only the provided context slice and "
        "allowlisted tools. Emit concise, evidence-backed JSON conforming to the output schema."
    ),
    "output_schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["ok", "needs_attention", "error"]},
            "summary": {"type": "string"},
            "findings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["verdict", "summary"],
        "additionalProperties": False,
    },
    "jev_gates": (
        JevVerificationGateV1(
            gate_id="output_grounded",
            question_type="noul",
            instructions=(
                "Is the micro-mind JSON output concise, schema-compliant, and grounded in input facts?"
            ),
            threshold=0.7,
        ),
    ),
}


def _infer_task_kind(task_spec: Mapping[str, Any]) -> str:
    explicit = str(task_spec.get("task_kind") or "").strip()
    if explicit:
        return _slugify(explicit, fallback="recurring_chore").replace("-", "_")
    corpus_parts = [
        str(task_spec.get("title") or ""),
        str(task_spec.get("name") or ""),
        str(task_spec.get("description") or ""),
        str(task_spec.get("goal") or ""),
        str(task_spec.get("specialty") or ""),
        str(task_spec.get("system_prompt") or ""),
    ]
    for msg in task_spec.get("turns") or task_spec.get("messages") or ():
        if isinstance(msg, Mapping):
            corpus_parts.append(str(msg.get("content") or ""))
        else:
            corpus_parts.append(str(msg))
    corpus = " ".join(corpus_parts).lower()
    if any(k in corpus for k in ("cve", "advisory", "vulnerab", "lockfile", "dependency")):
        return "dependency_cve_audit"
    if any(k in corpus for k in ("traceback", "stack trace", "root cause", "root-cause", "crash log")):
        return "log_root_cause_triage"
    if any(k in corpus for k in ("doc drift", "doc-drift", "stale doc", "documentation")):
        return "doc_drift_check"
    if any(k in corpus for k in ("pull request", "pr triage", "pr forensic", "diff summary", "pr-triage")):
        return "pr_forensic_summary"
    return "recurring_chore"


def _extract_tools(task_spec: Mapping[str, Any]) -> tuple[str, ...]:
    """Return explicit ``allowed_tools`` verbatim, or infer from history only if absent."""
    if "allowed_tools" in task_spec and task_spec["allowed_tools"] is not None:
        explicit: list[str] = []
        for raw in task_spec["allowed_tools"]:
            name = str(raw).strip()
            if name and name not in explicit:
                explicit.append(name)
        return tuple(explicit)

    inferred: list[str] = []
    for msg in task_spec.get("turns") or task_spec.get("messages") or ():
        if not isinstance(msg, Mapping):
            continue
        for tc in msg.get("tool_calls") or ():
            if isinstance(tc, Mapping):
                fn = tc.get("function")
                name = str(
                    (fn.get("name") if isinstance(fn, Mapping) else None)
                    or tc.get("name")
                    or ""
                ).strip()
                if name and name not in inferred:
                    inferred.append(name)
    return tuple(inferred)


def _extract_turn_count(task_spec: Mapping[str, Any]) -> int:
    turns = task_spec.get("turns") or task_spec.get("messages") or ()
    return len(turns) if isinstance(turns, Sequence) and not isinstance(turns, (str, bytes)) else 0


_JSON_SCHEMA_TYPES = frozenset({"string", "number", "integer", "boolean", "array", "object"})


def _format_spec_items(raw: Any, *, redact: bool) -> list[str]:
    """Normalize custom spec fields (inputs, constraints) into clean bullet lines."""
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            items.append(cleaned)
    elif isinstance(raw, Mapping):
        for key, value in raw.items():
            key_s = str(key).strip()
            if not key_s:
                continue
            if isinstance(value, (Mapping, list)):
                rendered = json.dumps(value, ensure_ascii=False, sort_keys=True)
            else:
                rendered = str(value).strip()
            items.append(f"{key_s}: {rendered}" if rendered else key_s)
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        for entry in raw:
            if isinstance(entry, Mapping):
                items.append(json.dumps(dict(entry), ensure_ascii=False, sort_keys=True))
            else:
                cleaned = str(entry).strip()
                if cleaned:
                    items.append(cleaned)
    else:
        cleaned = str(raw).strip()
        if cleaned:
            items.append(cleaned)
    return [redact_egress_text(item) if redact else item for item in items]


def _normalize_output_schema(raw_outputs: Any) -> dict[str, Any] | None:
    """Convert a custom ``outputs`` spec into a valid JSON Schema object, if possible."""
    if not raw_outputs:
        return None
    if isinstance(raw_outputs, Mapping):
        if raw_outputs.get("type") == "object" and isinstance(raw_outputs.get("properties"), Mapping):
            return dict(raw_outputs)
        properties: dict[str, Any] = {}
        for field_name, field_spec in raw_outputs.items():
            key = str(field_name).strip()
            if not key:
                continue
            if isinstance(field_spec, Mapping):
                properties[key] = dict(field_spec)
            elif isinstance(field_spec, str):
                cleaned = field_spec.strip()
                if cleaned.lower() in _JSON_SCHEMA_TYPES:
                    properties[key] = {"type": cleaned.lower()}
                else:
                    properties[key] = {"type": "string", "description": cleaned}
            elif isinstance(field_spec, list):
                if field_spec and all(isinstance(v, str) for v in field_spec):
                    properties[key] = {"type": "string", "enum": list(field_spec)}
                else:
                    properties[key] = {"type": "array"}
            else:
                properties[key] = {"description": str(field_spec)}
        if properties:
            return {
                "type": "object",
                "properties": properties,
                "required": list(properties.keys()),
                "additionalProperties": False,
            }
        return None
    if isinstance(raw_outputs, Sequence) and not isinstance(raw_outputs, (str, bytes, bytearray)):
        properties = {}
        for entry in raw_outputs:
            if isinstance(entry, str):
                key = entry.strip()
                if key:
                    properties[key] = {"type": "string"}
            elif isinstance(entry, Mapping):
                key = str(entry.get("name") or "").strip()
                if not key:
                    continue
                prop: dict[str, Any] = {}
                raw_type = str(entry.get("type") or "string").strip().lower()
                prop["type"] = raw_type if raw_type in _JSON_SCHEMA_TYPES else "string"
                if entry.get("description"):
                    prop["description"] = str(entry["description"]).strip()
                if isinstance(entry.get("enum"), list):
                    prop["enum"] = list(entry["enum"])
                properties[key] = prop
        if properties:
            return {
                "type": "object",
                "properties": properties,
                "required": list(properties.keys()),
                "additionalProperties": False,
            }
    return None


def _format_condition_criterion(cond: Any) -> str:
    """Format a TriggerCondition object or mapping as an explicit falsification criterion."""
    if isinstance(cond, Mapping):
        metric_key = str(cond.get("metric_key") or "").strip()
        operator = str(cond.get("operator") or "").strip()
        threshold = cond.get("threshold")
        unit = str(cond.get("unit") or "").strip()
        description = str(cond.get("description") or "").strip()
    else:
        metric_key = str(getattr(cond, "metric_key", "") or "").strip()
        operator = str(getattr(cond, "operator", "") or "").strip()
        threshold = getattr(cond, "threshold", None)
        unit = str(getattr(cond, "unit", "") or "").strip()
        description = str(getattr(cond, "description", "") or "").strip()
    parts = [p for p in (metric_key, operator, "" if threshold is None else str(threshold), unit) if p]
    expr = " ".join(parts)
    if expr and description:
        return f"condition:{expr} ({description})"
    if expr:
        return f"condition:{expr}"
    return description


def _compile_system_prompt(
    *,
    title: str,
    task_kind: str,
    description: str,
    goal: str = "",
    spec_inputs: Sequence[str] = (),
    constraints: Sequence[str] = (),
    falsification_criteria: Sequence[str] = (),
    preset_instructions: str,
    explicit_prompt: str,
    trace_notes: Sequence[str],
    allowed_tools: Sequence[str],
    redact: bool,
) -> str:
    sections = [
        f"Mission: {title} ({task_kind}).",
        "Execution Contract: Standalone ephemeral micro-mind (zero parent chat history, auto-dissolve on exit).",
    ]
    cleaned_desc = description.strip()
    if cleaned_desc:
        sections.append(f"Task Scope: {cleaned_desc}")
    cleaned_goal = goal.strip()
    if cleaned_goal:
        sections.append(f"Goal: {cleaned_goal}")
    sections.append(explicit_prompt.strip() or preset_instructions)
    if spec_inputs:
        input_lines = "\n".join(f"- {item}" for item in spec_inputs)
        sections.append(f"Inputs:\n{input_lines}")
    if allowed_tools:
        sections.append(f"Allowlisted Tools: {', '.join(allowed_tools)}.")
    if constraints:
        constraint_lines = "\n".join(f"- {item}" for item in constraints)
        sections.append(f"Constraints:\n{constraint_lines}")
    if falsification_criteria:
        criteria_lines = "\n".join(f"- {item}" for item in falsification_criteria)
        sections.append(f"Falsification Criteria:\n{criteria_lines}")
    if trace_notes:
        distilled = "\n".join(f"- {note}" for note in trace_notes[:6])
        sections.append(f"Distilled Recurring Rules:\n{distilled}")
    sections.append("Return ONLY valid JSON matching required_output_schema.")
    rendered = "\n\n".join(sections)
    return redact_egress_text(rendered) if redact else rendered


def _extract_trace_notes(task_spec: Mapping[str, Any], *, redact: bool) -> list[str]:
    notes: list[str] = []
    for raw in task_spec.get("rules") or task_spec.get("invariants") or ():
        cleaned = str(raw).strip()
        if cleaned:
            notes.append(redact_egress_text(cleaned) if redact else cleaned)
    if notes:
        return notes
    for msg in task_spec.get("turns") or task_spec.get("messages") or ():
        if not isinstance(msg, Mapping):
            continue
        role = str(msg.get("role") or "").strip().lower()
        content = str(msg.get("content") or "").strip()
        if not content or role == "tool":
            continue
        first_line = content.splitlines()[0].strip()
        if len(first_line) > 220:
            first_line = f"{first_line[:217]}..."
        if first_line and first_line not in notes:
            notes.append(redact_egress_text(first_line) if redact else first_line)
        if len(notes) >= 4:
            break
    return notes


def validate_blueprint(
    blueprint_or_data: MicroMindBlueprintV1 | Mapping[str, Any],
    *,
    require_falsification_criteria: bool = False,
) -> BlueprintValidationResult:
    """Fail-closed validation of a ``MicroMindBlueprintV1`` or raw mapping."""
    errors: list[str] = []
    warnings: list[str] = []

    if isinstance(blueprint_or_data, Mapping):
        bp_id = str(blueprint_or_data.get("blueprint_id") or "<missing>")
        try:
            bp = MicroMindBlueprintV1.from_dict(blueprint_or_data)
        except Exception as exc:
            return BlueprintValidationResult(
                ok=False,
                blueprint_id=bp_id,
                errors=(f"schema_parse_error: {exc}",),
            )
    else:
        bp = blueprint_or_data
        bp_id = bp.blueprint_id

    if bp.schema_version != BLUEPRINT_SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {BLUEPRINT_SCHEMA_VERSION!r}, got {bp.schema_version!r}"
        )
    if not (MIN_BLUEPRINT_TURNS <= bp.max_turns <= MAX_BLUEPRINT_TURNS):
        errors.append(
            f"max_turns must be within [{MIN_BLUEPRINT_TURNS}, {MAX_BLUEPRINT_TURNS}], got {bp.max_turns}"
        )

    model_lower = bp.model.strip().lower()
    if not model_lower:
        errors.append("model must be non-empty")
    for frag in _BANNED_MODEL_FRAGMENTS:
        if frag in model_lower:
            errors.append(f"model uses banned fragment {frag!r}: {bp.model!r}")
    if model_lower == OPENROUTER_DEEPSEEK_V41_1214_MODEL.lower():
        errors.append(
            f"model must include ':floor' suffix for floor-price routing, got {bp.model!r}"
        )
    elif ":floor" not in model_lower:
        warnings.append(f"model {bp.model!r} does not specify ':floor' routing suffix")

    if bp.provider_sort != "price":
        errors.append(f"provider.sort must be 'price', got {bp.provider_sort!r}")
    if not bp.allow_fallbacks:
        errors.append(
            "allow_fallbacks=False is unsupported by run_ephemeral_mind runtime "
            "(which sets provider.allow_fallbacks=True)"
        )
    if bp.routing_mode != "standard" and ":floor" in model_lower:
        errors.append(
            f"routing_mode={bp.routing_mode!r} conflicts with explicit ':floor' model "
            f"{bp.model!r} (suffixed model bypasses EphemeralMindSpec routing resolution)"
        )

    if bp.max_tokens is not None and bp.max_tokens < 1:
        errors.append(f"max_tokens must be None (uncapped) or >= 1, got {bp.max_tokens!r}")
    if bp.budget_cap_usd is not None:
        errors.append(
            f"budget_cap_usd must be None (zero-cap default; non-null cap {bp.budget_cap_usd!r} "
            "cannot be enforced by the standalone runtime yet)"
        )

    if bp.output_schema.get("type") != "object":
        errors.append("output_schema.type must be 'object'")
    props = bp.output_schema.get("properties")
    if not isinstance(props, Mapping) or not props:
        errors.append("output_schema.properties must be a non-empty object mapping")

    if not bp.jev_gates:
        warnings.append("no jev_gates attached; add at least one hosted jev-1.16.0 gate")
    for gate in bp.jev_gates:
        if gate.model != DEFAULT_JEV_MODEL:
            errors.append(
                f"jev gate {gate.gate_id!r} must target hosted {DEFAULT_JEV_MODEL!r}, got {gate.model!r}"
            )

    if bp.falsification_criteria:
        for idx, entry in enumerate(bp.falsification_criteria):
            if not isinstance(entry, str) or not entry.strip():
                errors.append(f"falsification_criteria[{idx}] must be a non-empty string")
    elif require_falsification_criteria:
        errors.append("falsification_criteria must be non-empty")
    else:
        warnings.append(
            "no falsification_criteria attached; attach explicit criteria for fail-closed verification"
        )

    if not bp.standalone_outside_ide:
        errors.append("standalone_outside_ide must be True")
    if not bp.zero_context_rot:
        errors.append("zero_context_rot must be True")
    if not bp.auto_dissolve:
        errors.append("auto_dissolve must be True")

    try:
        spec = bp.to_ephemeral_mind_spec()
        if spec.max_turns != bp.max_turns:
            errors.append("EphemeralMindSpec round-trip max_turns mismatch")
    except Exception as exc:
        errors.append(f"ephemeral_mind_spec_roundtrip_failed: {exc}")

    return BlueprintValidationResult(
        ok=len(errors) == 0,
        blueprint_id=bp_id,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


def compile_blueprint(
    task_spec: Mapping[str, Any],
    *,
    blueprint_id: str | None = None,
    max_turns: int | None = None,
    task_kind: str | None = None,
    redact_egress: bool = True,
    jev_gates: Sequence[JevVerificationGateV1] | None = None,
) -> CompiledBlueprintReceipt:
    """Compile a recurring multi-turn task spec/trace into a ``MicroMindBlueprintV1``."""
    if not isinstance(task_spec, Mapping):
        raise ValueError(f"task_spec must be a mapping, got {type(task_spec).__name__}")

    resolved_kind = (
        _slugify(task_kind, fallback="recurring_chore").replace("-", "_")
        if task_kind
        else _infer_task_kind(task_spec)
    )
    preset = _TASK_PRESETS.get(resolved_kind, _DEFAULT_PRESET)

    trace_digest = _canonical_digest(task_spec)

    raw_name = str(task_spec.get("name") or "").strip()
    raw_title = str(
        task_spec.get("title")
        or raw_name
        or resolved_kind.replace("_", " ").title()
    ).strip()
    name = (redact_egress_text(raw_name) if redact_egress else raw_name) if raw_name else None
    title = redact_egress_text(raw_title) if redact_egress else raw_title
    raw_description = str(task_spec.get("description") or "").strip()
    description = redact_egress_text(raw_description) if redact_egress else raw_description
    raw_goal = str(task_spec.get("goal") or "").strip()
    goal = redact_egress_text(raw_goal) if redact_egress else raw_goal
    if blueprint_id:
        resolved_id = _slugify(blueprint_id)
    elif task_spec.get("blueprint_id"):
        resolved_id = _slugify(str(task_spec["blueprint_id"]))
    else:
        base_id = _slugify(f"{resolved_kind}-{title}")
        resolved_id = f"{base_id[:55].rstrip('-')}-{trace_digest[:8]}"
    default_specialty = (
        preset["specialty"]
        if resolved_kind in _TASK_PRESETS
        else _slugify(raw_name or raw_title, fallback=preset["specialty"])
    )
    specialty = str(task_spec.get("specialty") or default_specialty).strip()
    source_turns = _extract_turn_count(task_spec)

    if max_turns is not None:
        resolved_max_turns = _parse_strict_int(max_turns, field_name="max_turns")
    elif task_spec.get("max_turns") is not None:
        resolved_max_turns = _parse_strict_int(task_spec["max_turns"], field_name="max_turns")
    else:
        resolved_max_turns = int(preset["default_max_turns"])

    if not (MIN_BLUEPRINT_TURNS <= resolved_max_turns <= MAX_BLUEPRINT_TURNS):
        raise ValueError(
            f"max_turns must be in [{MIN_BLUEPRINT_TURNS}, {MAX_BLUEPRINT_TURNS}], "
            f"got {resolved_max_turns}"
        )

    if jev_gates is not None:
        resolved_gates = tuple(jev_gates)
    elif task_spec.get("jev_gates"):
        resolved_gates = tuple(
            g if isinstance(g, JevVerificationGateV1) else JevVerificationGateV1.from_dict(g)
            for g in task_spec["jev_gates"]
        )
    else:
        resolved_gates = tuple(preset["jev_gates"])

    raw_criteria = task_spec.get("falsification_criteria")
    if raw_criteria:
        derived_criteria = [str(c).strip() for c in raw_criteria if str(c).strip()]
    else:
        derived_criteria = []
        for cond in task_spec.get("conditions") or ():
            formatted = _format_condition_criterion(cond)
            if formatted:
                derived_criteria.append(formatted)
        for gate in resolved_gates:
            derived_criteria.append(
                f"jev_gate:{gate.gate_id} ({gate.question_type} >= {gate.threshold}): {gate.instructions}"
            )
    falsification_criteria = tuple(
        redact_egress_text(c) if redact_egress else c for c in derived_criteria
    )

    allowed_tools = _extract_tools(task_spec)
    spec_inputs = _format_spec_items(task_spec.get("inputs"), redact=redact_egress)
    constraints = _format_spec_items(task_spec.get("constraints"), redact=redact_egress)
    trace_notes = _extract_trace_notes(task_spec, redact=redact_egress)
    explicit_prompt = str(task_spec.get("system_prompt") or "")
    system_prompt = _compile_system_prompt(
        title=title,
        task_kind=resolved_kind,
        description=description,
        goal=goal,
        spec_inputs=spec_inputs,
        constraints=constraints,
        falsification_criteria=falsification_criteria,
        preset_instructions=str(preset["instructions"]),
        explicit_prompt=explicit_prompt,
        trace_notes=trace_notes,
        allowed_tools=allowed_tools,
        redact=redact_egress,
    )

    raw_schema = task_spec.get("output_schema")
    if isinstance(raw_schema, Mapping):
        output_schema = dict(raw_schema)
    else:
        normalized_outputs = _normalize_output_schema(task_spec.get("outputs"))
        output_schema = (
            normalized_outputs
            if normalized_outputs is not None
            else json.loads(json.dumps(preset["output_schema"]))
        )

    raw_scars = task_spec.get("evolved_scars") or ()
    evolved_scars = tuple(
        (redact_egress_text(str(s).strip()) if redact_egress else str(s).strip())
        for s in raw_scars
        if str(s).strip()
    )

    trace_digest_already_set = trace_digest

    raw_effort = task_spec.get("reasoning_effort")
    reasoning_effort = (
        None
        if raw_effort is None or str(raw_effort).strip() == ""
        else str(raw_effort).strip()
    )

    blueprint = MicroMindBlueprintV1(
        blueprint_id=resolved_id,
        title=title,
        name=name,
        task_kind=resolved_kind,
        specialty=specialty,
        system_prompt=system_prompt,
        max_turns=resolved_max_turns,
        output_schema=output_schema,
        jev_gates=resolved_gates,
        model=str(task_spec.get("model") or DEFAULT_FLOOR_MODEL),
        provider_sort=str(task_spec.get("provider_sort") or "price"),
        allow_fallbacks=bool(task_spec.get("allow_fallbacks", True)),
        allowed_tools=allowed_tools,
        routing_mode=str(task_spec.get("routing_mode") or "standard"),
        reasoning_effort=reasoning_effort,
        temperature=float(task_spec.get("temperature", 0.0)),
        max_tokens=(
            None
            if task_spec.get("max_tokens") is None
            else _parse_strict_int(task_spec["max_tokens"], field_name="max_tokens")
        ),
        budget_cap_usd=(
            None
            if task_spec.get("budget_cap_usd") is None
            else float(task_spec["budget_cap_usd"])
        ),
        redact_egress=redact_egress,
        standalone_outside_ide=True,
        zero_context_rot=True,
        auto_dissolve=True,
        source_trace_digest=trace_digest_already_set,
        compiled_from_turns=source_turns,
        evolved_scars=evolved_scars,
        falsification_criteria=falsification_criteria,
        version=str(task_spec.get("version") or "1.0.0"),
        created_at=_utc_now_iso(),
    )

    validation = validate_blueprint(blueprint)
    spec = blueprint.to_ephemeral_mind_spec()
    starter_defaults = build_starter_config(org_name=specialty)
    preview = {
        "cartridge_id": spec.cartridge.cartridge_id,
        "specialty": spec.cartridge.specialty,
        "model": spec.resolved_model(),
        "max_turns": spec.max_turns,
        "max_tokens": spec.max_tokens,
        "allowed_tools": list(spec.cartridge.allowed_tools),
        "redact_egress": spec.redact_egress,
        "starter_schema_version": starter_defaults["schema_version"],
        "starter_topology_mode": starter_defaults["topology"].get("l2_enforce_mode"),
    }
    return CompiledBlueprintReceipt(
        blueprint=blueprint,
        validation=validation,
        ephemeral_spec_preview=preview,
    )


def execute_blueprint(
    blueprint: MicroMindBlueprintV1,
    task_input: Any,
    *,
    context_slice: Any = "",
    tool_registry: Mapping[str, Callable[..., Any]] | None = None,
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    jev_evaluator: Callable[[JevVerificationGateV1, Any], Mapping[str, Any]] | None = None,
    api_key: str | None = None,
    timeout_seconds: float = 30.0,
    max_retries: int = 3,
    tool_semaphore: threading.Semaphore | None = None,
) -> dict[str, Any]:
    """Execute a ``MicroMindBlueprintV1`` standalone and return dissolution + Jev gate receipts."""
    validation = validate_blueprint(blueprint)
    if not validation.ok:
        raise ValueError(f"Blueprint validation failed: {'; '.join(validation.errors)}")

    spec = blueprint.to_ephemeral_mind_spec(
        context_slice=context_slice,
        api_key=api_key,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
    )
    receipt: EphemeralMindReceipt = run_ephemeral_mind(
        spec,
        task_input,
        tool_registry=tool_registry,
        client_fn=client_fn,
        tool_semaphore=tool_semaphore,
    )

    additional_prop_errors = (
        _check_additional_properties(receipt.output, blueprint.output_schema)
        if receipt.ok and receipt.output_schema_ok
        else []
    )
    strict_schema_ok = bool(receipt.output_schema_ok and not additional_prop_errors)

    gate_results: list[dict[str, Any]] = []
    gates_ok = True
    if receipt.ok and strict_schema_ok:
        for gate in blueprint.jev_gates:
            if jev_evaluator is None:
                gate_results.append(
                    {
                        "gate_id": gate.gate_id,
                        "model": gate.model,
                        "threshold": gate.threshold,
                        "passed": False,
                        "detail": {"error": "jev_evaluator_missing"},
                    }
                )
                if gate.required:
                    gates_ok = False
                continue

            try:
                eval_res = dict(jev_evaluator(gate, receipt.output))
            except Exception as exc:
                gate_results.append(
                    {
                        "gate_id": gate.gate_id,
                        "model": gate.model,
                        "threshold": gate.threshold,
                        "passed": False,
                        "detail": {"error": f"{type(exc).__name__}: {exc}"},
                    }
                )
                if gate.required:
                    gates_ok = False
                continue

            raw_passed = eval_res.get("passed")
            raw_score = eval_res.get("score")
            if isinstance(raw_passed, bool):
                passed = raw_passed
            elif (
                raw_passed is None
                and isinstance(raw_score, (int, float))
                and not isinstance(raw_score, bool)
                and math.isfinite(float(raw_score))
            ):
                passed = float(raw_score) >= gate.threshold
            else:
                passed = False
                eval_res.setdefault("error", "invalid_gate_verdict")

            gate_results.append(
                {
                    "gate_id": gate.gate_id,
                    "model": gate.model,
                    "threshold": gate.threshold,
                    "passed": passed,
                    "detail": eval_res,
                }
            )
            if gate.required and not passed:
                gates_ok = False
    elif any(g.required for g in blueprint.jev_gates):
        gates_ok = False

    receipt_dict = receipt.to_dict()
    if additional_prop_errors:
        receipt_dict["output_schema_ok"] = False
        receipt_dict["schema_violations"] = additional_prop_errors

    return {
        "blueprint_id": blueprint.blueprint_id,
        "schema_version": blueprint.schema_version,
        "ok": bool(receipt.ok and strict_schema_ok and gates_ok),
        "dissolved": bool(receipt.dissolved),
        "receipt": receipt_dict,
        "jev_gate_results": gate_results,
        "jev_gates_ok": gates_ok,
    }


def save_blueprint(
    blueprint: MicroMindBlueprintV1,
    store_dir: Path | str = DEFAULT_BLUEPRINTS_REL_DIR,
    *,
    filename: str | None = None,
) -> Path:
    """Persist a validated ``MicroMindBlueprintV1`` JSON file atomically to ``store_dir``."""
    validation = validate_blueprint(blueprint)
    if not validation.ok:
        raise ValueError(f"Refusing to save invalid blueprint: {'; '.join(validation.errors)}")
    root = Path(store_dir)
    target = root / (filename or f"{blueprint.blueprint_id}.json")
    _atomic_write_text(target, blueprint.to_json(indent=2) + "\n")
    return target


def load_blueprint(path: Path | str) -> MicroMindBlueprintV1:
    """Load a ``MicroMindBlueprintV1`` from a JSON file."""
    return MicroMindBlueprintV1.from_json(Path(path).read_text(encoding="utf-8"))


def list_blueprints(store_dir: Path | str = DEFAULT_BLUEPRINTS_REL_DIR) -> list[dict[str, Any]]:
    """List blueprint JSON files in ``store_dir`` with validation summaries."""
    root = Path(store_dir)
    if not root.exists():
        return []
    entries: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            validation = validate_blueprint(raw)
            entries.append(
                {
                    "path": str(path),
                    "blueprint_id": str(raw.get("blueprint_id", path.stem)),
                    "task_kind": str(raw.get("task_kind", "")),
                    "max_turns": raw.get("max_turns"),
                    "model": raw.get("model"),
                    "ok": validation.ok,
                    "errors": list(validation.errors),
                }
            )
        except Exception as exc:
            entries.append(
                {
                    "path": str(path),
                    "blueprint_id": path.stem,
                    "task_kind": "",
                    "max_turns": None,
                    "model": None,
                    "ok": False,
                    "errors": [str(exc)],
                }
            )
    return entries


def compile_blueprint_from_reopen_idea(
    idea: Any,
    *,
    max_turns: int | None = None,
    blueprint_id: str | None = None,
    redact_egress: bool = True,
) -> CompiledBlueprintReceipt:
    """Compile a ``ReopenIdeaV1`` object or mapping into a ``MicroMindBlueprintV1``."""
    is_mapping = isinstance(idea, Mapping)
    getter = (lambda k, d=None: idea.get(k, d)) if is_mapping else (lambda k, d=None: getattr(idea, k, d))

    idea_id = str(getter("idea_id", "") or "").strip()
    title = str(getter("title", "") or idea_id or "Reopen Idea Revival").strip()
    description = str(getter("description", "") or getter("summary", "") or "").strip()
    conditions = list(getter("conditions", None) or ())
    explicit_criteria = [
        str(c).strip() for c in (getter("falsification_criteria", None) or ()) if str(c).strip()
    ]

    criteria: list[str] = list(explicit_criteria)
    for cond in conditions:
        formatted = _format_condition_criterion(cond)
        if formatted and formatted not in criteria:
            criteria.append(formatted)

    preset_gates = tuple(_TASK_PRESETS["reopen_idea_revival"]["jev_gates"])
    for gate in preset_gates:
        gate_criterion = (
            f"jev_gate:{gate.gate_id} ({gate.question_type} >= {gate.threshold}): {gate.instructions}"
        )
        if gate_criterion not in criteria:
            criteria.append(gate_criterion)

    task_spec: dict[str, Any] = {
        "title": title,
        "description": description,
        "conditions": conditions,
        "falsification_criteria": criteria,
        "jev_gates": preset_gates,
    }
    if idea_id and not blueprint_id:
        blueprint_id = f"reopen-{idea_id}"

    return compile_blueprint(
        task_spec,
        blueprint_id=blueprint_id,
        max_turns=max_turns,
        task_kind="reopen_idea_revival",
        redact_egress=redact_egress,
        jev_gates=preset_gates,
    )


def compile_from_intake_report(
    report: Any,
    *,
    max_turns: int | None = None,
    redact_egress: bool = True,
) -> list[CompiledBlueprintReceipt]:
    """Compile all ideas from an ``IntakeReport`` or mapping with zero invented caps."""
    ideas = report.get("ideas") if isinstance(report, Mapping) else getattr(report, "ideas", None)
    return [
        compile_blueprint_from_reopen_idea(
            idea,
            max_turns=max_turns,
            redact_egress=redact_egress,
        )
        for idea in (ideas or ())
    ]
