"""Unified SmartScript primitives rescued from skill_compiler, stigmergy_compiler, and trace_jit.

Includes Stack-Descent Tracing JIT v3.0 upgrades:
- Commit-Point OSR Deopt (`commit_point_index`, `classify_step_effect`,
  `compute_commit_point_index`, `evaluate_deopt_disposition`, `build_non_replay_receipt`)
- V8 `K_MAX=4` Polymorphic Inline Cache (`PolymorphicInlineCache`)
- TraceMonkey `MAX_ABORTS=3` Blacklist (`TraceAbortTracker`)

Name collisions resolved:
- `WorkflowTrajectory`: `skill_compiler.py`'s dataclass keeps the canonical name
  `WorkflowTrajectory`; `stigmergy_compiler.py`'s lighter FSM trajectory dataclass
  is exposed as `FSMWorkflowTrajectory`.
- `_utc_now_iso`, `_canonical_json`, `_sha256_hex`: identical helpers defined once.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import tempfile
import time
import uuid
import random
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    canonical_digest,
    safe_exc_str,
)
from fractalpus.pheromones import LeakageError, sanitize_public_text

__all__ = [
    # skill_compiler constants & helpers
    "VALID_PARAM_TYPES",
    "VALID_OPERATORS",
    "CompilationGateError",
    "TrajectoryStep",
    "VerificationReceipt",
    "WorkflowTrajectory",
    "InputParamSpec",
    "SkillCondition",
    "CompiledSkillManifest",
    "SkillCompiler",
    "SkillExecutionReceipt",
    "SkillExecutor",
    "extract_parameter_names",
    "run_skill_compiler_r1_5",
    # stigmergy_compiler (non-pheromone)
    "LeakageError",
    "sanitize_public_text",
    "WorkflowStep",
    "FSMWorkflowTrajectory",
    "FSMTransition",
    "FSMState",
    "CompiledFSMWorkflow",
    "FSMExecutionResult",
    "FreedomGateRejection",
    "compute_behavior_freedom",
    "TrajectoryMiner",
    "compile_fsm_smartscript",
    "try_compile_fsm_smartscript",
    "execute_fsm",
    # trace_jit
    "ReadSetMemoGraph",
    "IRTGuard",
    "non_null_guard",
    "schema_guard",
    "range_guard",
    "digest_guard",
    "TraceStep",
    "SnapBailout",
    "TraceExecutionResult",
    "GuardedTrace",
    "AblationArmMetrics",
    "AblationReport",
    "run_stack_descent_ablation",
    # v3.0 Stack-Descent Tracing JIT upgrades
    "VALID_SIDE_EFFECTS",
    "classify_step_effect",
    "compute_commit_point_index",
    "evaluate_deopt_disposition",
    "build_non_replay_receipt",
    "PIC_K_MAX",
    "TRACE_MAX_ABORTS",
    "TraceAbortTracker",
    "PolymorphicInlineCache",
]

# ===========================================================================
# Shared Constants & Helpers (from skill_compiler & stigmergy_compiler)
# ===========================================================================

VALID_PARAM_TYPES: frozenset[str] = frozenset({"str", "int", "float", "bool", "list", "dict"})
VALID_OPERATORS: frozenset[str] = frozenset(
    {"exists", "non_empty", "equals", "in", "gt", "gte", "lt", "lte", "type_is"}
)
_FULL_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_STEP_KIND_ALIASES: dict[str, str] = {
    "callable": "python_callable",
    "python_callable": "python_callable",
    "shell": "shell",
    "cul_action": "cul_action",
    "assertion": "assertion",
}


class CompilationGateError(ValueError):
    """Raised when a workflow fails deterministic compilation gating."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _slugify(name: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", name.strip().lower()).strip("-")
    return slug or "skill"


def _strict_equal(left: Any, right: Any) -> bool:
    """Compare values for equality without ever equating ``bool`` and ``int``/``float``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_strict_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(_strict_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, tuple) and isinstance(right, tuple):
        if len(left) != len(right):
            return False
        return all(_strict_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if type(left) is not type(right):
        return False
    return bool(left == right)


def _infer_type_name(value: Any) -> str | None:
    """Infer schema param type name, checking ``bool`` before ``int``."""
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "dict"
    return None


def _matches_param_type(value: Any, param_type: str) -> bool:
    if param_type == "bool":
        return isinstance(value, bool)
    if param_type == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if param_type == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if param_type == "str":
        return isinstance(value, str)
    if param_type == "list":
        return isinstance(value, list)
    if param_type == "dict":
        return isinstance(value, dict)
    return False


def _is_strict_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _resolve_dot_path(context: dict[str, Any], field_path: str) -> tuple[bool, Any]:
    """Resolve a dot-path rooted at ``inputs``, ``outputs``, ``inputs.<k>``, or ``outputs.<k>``."""
    if not isinstance(field_path, str) or not field_path.strip():
        return False, None
    parts = field_path.split(".")
    if parts[0] not in {"inputs", "outputs"}:
        return False, None
    current: Any = context
    for part in parts:
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
        elif isinstance(current, list):
            if not part.isdigit():
                return False, None
            idx = int(part)
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None
    return True, current


def _evaluate_condition(cond: SkillCondition, context: dict[str, Any]) -> tuple[bool, str]:
    """Evaluate a single ``SkillCondition`` against ``{"inputs": ..., "outputs": ...}``."""
    op = "equals" if cond.operator == "eq" else cond.operator
    if op not in VALID_OPERATORS:
        return False, f"unsupported operator {op!r}"
    found, value = _resolve_dot_path(context, cond.field_path)
    if op == "exists":
        return (True, "") if found else (False, f"field {cond.field_path!r} does not exist")
    if op == "non_empty":
        if not found:
            return False, f"field {cond.field_path!r} does not exist"
        if value is None:
            return False, f"field {cond.field_path!r} is None"
        if isinstance(value, (str, bytes, list, dict, tuple, set)):
            if len(value) == 0:
                return False, f"field {cond.field_path!r} is empty"
        return True, ""
    if not found:
        return False, f"field {cond.field_path!r} does not exist"
    if op == "equals":
        if _strict_equal(value, cond.expected):
            return True, ""
        return False, f"{cond.field_path!r}={value!r} != {cond.expected!r}"
    if op == "in":
        expected = cond.expected
        if isinstance(expected, (list, tuple, set)):
            if any(_strict_equal(value, item) for item in expected):
                return True, ""
            return False, f"{cond.field_path!r}={value!r} not in {expected!r}"
        if isinstance(expected, str) and isinstance(value, str):
            if value in expected:
                return True, ""
            return False, f"{cond.field_path!r}={value!r} not in {expected!r}"
        if isinstance(expected, dict):
            if any(_strict_equal(value, k) for k in expected.keys()):
                return True, ""
            return False, f"{cond.field_path!r}={value!r} not in dict keys"
        return False, f"operator 'in' expected container, got {type(expected).__name__}"
    if op in {"gt", "gte", "lt", "lte"}:
        if not (_is_strict_number(value) and _is_strict_number(cond.expected)):
            return (
                False,
                f"operator {op!r} requires numeric operands (non-bool), "
                f"got {type(value).__name__} and {type(cond.expected).__name__}",
            )
        if op == "gt":
            ok = value > cond.expected
        elif op == "gte":
            ok = value >= cond.expected
        elif op == "lt":
            ok = value < cond.expected
        else:
            ok = value <= cond.expected
        return (True, "") if ok else (False, f"{cond.field_path!r}={value!r} failed {op} {cond.expected!r}")
    if op == "type_is":
        expected_type = str(cond.expected)
        if expected_type == "none":
            ok = value is None
        else:
            ok = _matches_param_type(value, expected_type)
        if ok:
            return True, ""
        return (
            False,
            f"{cond.field_path!r} expected type {expected_type!r}, got {type(value).__name__}",
        )
    return False, f"unsupported operator {op!r}"


def _parameterize_string(values: list[str], trajectories: Sequence[WorkflowTrajectory]) -> str | None:
    """Attempt to turn varying string values into a consistent ``{{k}}`` template."""
    if not values:
        return None
    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())

    candidates: list[str] = []
    for key in sorted(common_keys):
        valid = True
        for traj in trajectories:
            raw = traj.inputs[key]
            if isinstance(raw, (bool, dict, list)) or raw is None:
                valid = False
                break
            if not str(raw):
                valid = False
                break
        if valid:
            candidates.append(key)

    for key in candidates:
        token = f"{{{{{key}}}}}"
        templated: list[str] = []
        matched_any = False
        for val, traj in zip(values, trajectories):
            needle = str(traj.inputs[key])
            if needle in val:
                matched_any = True
                templated.append(val.replace(needle, token))
            else:
                templated.append(val)
        if matched_any and all(t == templated[0] for t in templated[1:]):
            if templated[0] == token and any(
                not isinstance(traj.inputs[key], str) for traj in trajectories
            ):
                continue
            return templated[0]

    if len(candidates) > 1:
        ordered = sorted(
            candidates,
            key=lambda k: len(str(trajectories[0].inputs[k])),
            reverse=True,
        )
        templated = list(values)
        substituted_any = False
        for key in ordered:
            token = f"{{{{{key}}}}}"
            present_all = all(
                str(traj.inputs[key]) in cur
                for cur, traj in zip(templated, trajectories)
            )
            if present_all:
                templated = [
                    cur.replace(str(traj.inputs[key]), token)
                    for cur, traj in zip(templated, trajectories)
                ]
                substituted_any = True
        if substituted_any and all(t == templated[0] for t in templated[1:]):
            bare_non_str = any(
                templated[0] == f"{{{{{key}}}}}"
                and any(not isinstance(traj.inputs[key], str) for traj in trajectories)
                for key in ordered
            )
            if not bare_non_str:
                return templated[0]

    return None


def _parameterize_value(values: list[Any], trajectories: Sequence[WorkflowTrajectory]) -> Any:
    """Parameterize a parameter value aligned across all verified trajectories."""
    first = values[0]
    if all(_strict_equal(v, first) for v in values[1:]):
        return copy.deepcopy(first)

    common_keys = set(trajectories[0].inputs.keys())
    for traj in trajectories[1:]:
        common_keys &= set(traj.inputs.keys())
    for key in sorted(common_keys):
        if all(_strict_equal(val, traj.inputs[key]) for val, traj in zip(values, trajectories)):
            return f"{{{{{key}}}}}"

    if all(isinstance(v, dict) for v in values):
        first_keys = set(first.keys())
        if all(set(v.keys()) == first_keys for v in values[1:]):
            return {
                k: _parameterize_value([v[k] for v in values], trajectories)
                for k in sorted(first_keys)
            }

    if all(isinstance(v, list) for v in values):
        first_len = len(first)
        if all(len(v) == first_len for v in values[1:]):
            return [
                _parameterize_value([v[i] for v in values], trajectories)
                for i in range(first_len)
            ]

    if all(isinstance(v, str) for v in values):
        template = _parameterize_string(values, trajectories)
        if template is not None:
            return template

    raise CompilationGateError(
        f"Cannot parameterize incompatible varying values across trajectories: {values!r}"
    )


def _render_value(value: Any, inputs: dict[str, Any]) -> Any:
    """Render ``{{key}}`` templates in nested dicts/lists/strings using typed inputs."""
    if isinstance(value, str):
        full_match = _FULL_PLACEHOLDER_RE.fullmatch(value)
        if full_match is not None:
            key = full_match.group(1)
            if key not in inputs:
                raise KeyError(f"missing template input key {key!r}")
            return copy.deepcopy(inputs[key])

        def _replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in inputs:
                raise KeyError(f"missing template input key {key!r}")
            return str(inputs[key])

        return _FULL_PLACEHOLDER_RE.sub(_replace, value)

    if isinstance(value, dict):
        return {k: _render_value(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_value(item, inputs) for item in value]
    return copy.deepcopy(value)


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")


# ===========================================================================
# Skill Compiler Dataclasses & Engine (from skill_compiler.py)
# ===========================================================================


@dataclass
class TrajectoryStep:
    step_index: int
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    expected_exit_code: int = 0
    latency_ms: float = 0.0
    tokens_used: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "expected_exit_code": int(self.expected_exit_code),
            "latency_ms": float(self.latency_ms),
            "tokens_used": int(self.tokens_used),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrajectoryStep:
        if not isinstance(data, dict):
            raise ValueError("TrajectoryStep must be a dict")
        raw_exit_code = data.get("expected_exit_code", 0)
        if type(raw_exit_code) is not int:
            raise ValueError(
                f"TrajectoryStep.expected_exit_code must be an exact int (non-bool), "
                f"got {raw_exit_code!r}"
            )
        return cls(
            step_index=int(data["step_index"]),
            modality=str(data["modality"]),
            action=str(data["action"]),
            params=copy.deepcopy(data.get("params") or {}),
            expected_exit_code=raw_exit_code,
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=int(data.get("tokens_used", 0)),
        )


@dataclass
class VerificationReceipt:
    verified: bool
    exit_code: int
    assertions_passed: int
    assertions_total: int
    abstained: bool = False
    receipt_hash: str = ""

    def is_deterministically_verified(self) -> bool:
        return (
            type(self.verified) is bool
            and self.verified is True
            and type(self.abstained) is bool
            and self.abstained is False
            and type(self.exit_code) is int
            and self.exit_code == 0
            and type(self.assertions_total) is int
            and self.assertions_total > 0
            and type(self.assertions_passed) is int
            and self.assertions_passed == self.assertions_total
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "verified": self.verified,
            "exit_code": self.exit_code,
            "assertions_passed": self.assertions_passed,
            "assertions_total": self.assertions_total,
            "abstained": self.abstained,
            "receipt_hash": str(self.receipt_hash),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VerificationReceipt:
        if not isinstance(data, dict):
            raise ValueError("VerificationReceipt must be a dict")
        return cls(
            verified=data["verified"],
            exit_code=data["exit_code"],
            assertions_passed=data["assertions_passed"],
            assertions_total=data["assertions_total"],
            abstained=data.get("abstained", False),
            receipt_hash=str(data.get("receipt_hash", "")),
        )


@dataclass
class WorkflowTrajectory:
    trajectory_id: str
    workflow_name: str
    inputs: dict[str, Any]
    steps: list[TrajectoryStep]
    outputs: dict[str, Any]
    verification: VerificationReceipt
    source_tier: str = "system2_llm"
    total_latency_ms: float = 0.0
    total_tokens: int = 0
    timestamp_utc: str = ""
    provenance: str = "live_execution"

    def to_dict(self) -> dict[str, Any]:
        return {
            "trajectory_id": str(self.trajectory_id),
            "workflow_name": str(self.workflow_name),
            "inputs": copy.deepcopy(self.inputs),
            "steps": [s.to_dict() for s in self.steps],
            "outputs": copy.deepcopy(self.outputs),
            "verification": self.verification.to_dict(),
            "source_tier": str(self.source_tier),
            "total_latency_ms": float(self.total_latency_ms),
            "total_tokens": int(self.total_tokens),
            "timestamp_utc": str(self.timestamp_utc),
            "provenance": str(self.provenance),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkflowTrajectory:
        if not isinstance(data, dict):
            raise ValueError("WorkflowTrajectory must be a dict")
        return cls(
            trajectory_id=str(data["trajectory_id"]),
            workflow_name=str(data["workflow_name"]),
            inputs=copy.deepcopy(data.get("inputs") or {}),
            steps=[TrajectoryStep.from_dict(s) for s in data.get("steps") or []],
            outputs=copy.deepcopy(data.get("outputs") or {}),
            verification=VerificationReceipt.from_dict(data["verification"]),
            source_tier=str(data.get("source_tier", "system2_llm")),
            total_latency_ms=float(data.get("total_latency_ms", 0.0)),
            total_tokens=int(data.get("total_tokens", 0)),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            provenance=str(data.get("provenance", "live_execution")),
        )


@dataclass
class InputParamSpec:
    name: str
    param_type: str
    required: bool = True
    default: Any = None
    allowed_values: list[Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": str(self.name),
            "param_type": str(self.param_type),
            "required": bool(self.required),
            "default": copy.deepcopy(self.default),
            "allowed_values": copy.deepcopy(self.allowed_values),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InputParamSpec:
        if not isinstance(data, dict):
            raise ValueError("InputParamSpec must be a dict")
        return cls(
            name=str(data["name"]),
            param_type=str(data["param_type"]),
            required=bool(data.get("required", True)),
            default=copy.deepcopy(data.get("default")),
            allowed_values=copy.deepcopy(data.get("allowed_values")),
        )


@dataclass
class SkillCondition:
    name: str
    field_path: str
    operator: str
    expected: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": str(self.name),
            "field_path": str(self.field_path),
            "operator": str(self.operator),
            "expected": copy.deepcopy(self.expected),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SkillCondition:
        if not isinstance(data, dict):
            raise ValueError("SkillCondition must be a dict")
        return cls(
            name=str(data["name"]),
            field_path=str(data["field_path"]),
            operator=str(data["operator"]),
            expected=copy.deepcopy(data.get("expected")),
        )


@dataclass
class CompiledSkillManifest:
    skill_id: str
    workflow_name: str
    version: str
    schema_version: str = "1.0"
    input_schema: list[InputParamSpec] = field(default_factory=list)
    preconditions: list[SkillCondition] = field(default_factory=list)
    steps: list[TrajectoryStep] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    source_trajectory_ids: list[str] = field(default_factory=list)
    verified_run_count: int = 0
    enabled: bool = True
    rollback_disabled: bool = False
    rollback_reason: str = ""
    compiled_at_utc: str = ""
    manifest_sha256: str = ""

    def is_active(self) -> bool:
        return bool(self.enabled and not self.rollback_disabled)

    def disable(self, reason: str = "operator_rollback") -> None:
        self.rollback_disabled = True
        self.rollback_reason = str(reason or "operator_rollback")

    def enable(self) -> None:
        self.rollback_disabled = False
        self.enabled = True
        self.rollback_reason = ""

    def compute_sha256(self) -> str:
        content = {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "version": self.version,
            "schema_version": self.schema_version,
            "input_schema": [spec.to_dict() for spec in self.input_schema],
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "steps": [step.to_dict() for step in self.steps],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "verified_run_count": int(self.verified_run_count),
        }
        return _sha256_hex(_canonical_json(content))

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": str(self.skill_id),
            "workflow_name": str(self.workflow_name),
            "version": str(self.version),
            "schema_version": str(self.schema_version),
            "input_schema": [spec.to_dict() for spec in self.input_schema],
            "preconditions": [cond.to_dict() for cond in self.preconditions],
            "steps": [step.to_dict() for step in self.steps],
            "postconditions": [cond.to_dict() for cond in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "verified_run_count": int(self.verified_run_count),
            "enabled": bool(self.enabled),
            "rollback_disabled": bool(self.rollback_disabled),
            "rollback_reason": str(self.rollback_reason),
            "compiled_at_utc": str(self.compiled_at_utc),
            "manifest_sha256": str(self.manifest_sha256),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CompiledSkillManifest:
        if not isinstance(data, dict):
            raise ValueError("CompiledSkillManifest must be a dict")
        return cls(
            skill_id=str(data["skill_id"]),
            workflow_name=str(data["workflow_name"]),
            version=str(data["version"]),
            schema_version=str(data.get("schema_version", "1.0")),
            input_schema=[InputParamSpec.from_dict(s) for s in data.get("input_schema") or []],
            preconditions=[SkillCondition.from_dict(c) for c in data.get("preconditions") or []],
            steps=[TrajectoryStep.from_dict(s) for s in data.get("steps") or []],
            postconditions=[SkillCondition.from_dict(c) for c in data.get("postconditions") or []],
            source_trajectory_ids=[str(t) for t in data.get("source_trajectory_ids") or []],
            verified_run_count=int(data.get("verified_run_count", 0)),
            enabled=bool(data.get("enabled", True)),
            rollback_disabled=bool(data.get("rollback_disabled", False)),
            rollback_reason=str(data.get("rollback_reason", "")),
            compiled_at_utc=str(data.get("compiled_at_utc", "")),
            manifest_sha256=str(data.get("manifest_sha256", "")),
        )

    def save(self, path: Path | str) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return target

    @classmethod
    def load(cls, path: Path | str) -> CompiledSkillManifest:
        target = Path(path)
        data = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(data)


def _rejection_reason(receipt: VerificationReceipt) -> str:
    reasons: list[str] = []
    if not (type(receipt.verified) is bool and receipt.verified is True):
        reasons.append(f"verified={receipt.verified!r}")
    if not (type(receipt.abstained) is bool and receipt.abstained is False):
        reasons.append(f"abstained={receipt.abstained!r}")
    if not (type(receipt.exit_code) is int and receipt.exit_code == 0):
        reasons.append(f"exit_code={receipt.exit_code!r}")
    if not (type(receipt.assertions_total) is int and receipt.assertions_total > 0):
        reasons.append(f"assertions_total={receipt.assertions_total!r}")
    if not (
        type(receipt.assertions_passed) is int
        and type(receipt.assertions_total) is int
        and receipt.assertions_passed == receipt.assertions_total
    ):
        reasons.append(
            f"assertions_passed={receipt.assertions_passed!r}/{receipt.assertions_total!r}"
        )
    return ", ".join(reasons) or "unverified"


class SkillCompiler:
    """Compiles deterministically verified WAL trajectories into skill manifests."""

    def __init__(
        self,
        min_verified_runs: int = 2,
        require_live_provenance: bool = False,
    ) -> None:
        if type(min_verified_runs) is bool or not isinstance(min_verified_runs, int) or min_verified_runs < 2:
            raise ValueError(
                f"min_verified_runs must be an integer >= 2, got {min_verified_runs!r}"
            )
        self.min_verified_runs = min_verified_runs
        self.require_live_provenance = bool(require_live_provenance)

    def ingest_wal_jsonl(self, wal_path: Path | str) -> list[WorkflowTrajectory]:
        path = Path(wal_path)
        trajectories: list[WorkflowTrajectory] = []
        with path.open("r", encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    data = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in WAL {path} at line {line_no}: {exc}") from exc
                if not isinstance(data, dict):
                    raise ValueError(
                        f"Expected JSON object in WAL {path} at line {line_no}, got {type(data).__name__}"
                    )
                trajectories.append(WorkflowTrajectory.from_dict(data))
        return trajectories

    def compile_workflow(
        self,
        workflow_name: str,
        trajectories: Sequence[WorkflowTrajectory],
        preconditions: list[SkillCondition] | None = None,
        postconditions: list[SkillCondition] | None = None,
        version: str = "1.0.0",
    ) -> CompiledSkillManifest:
        matching = [t for t in trajectories if t.workflow_name == workflow_name]
        verified: list[WorkflowTrajectory] = []
        rejected: list[str] = []
        for traj in matching:
            if (
                self.require_live_provenance
                and getattr(traj, "provenance", "live_execution") == "synthetic_test"
            ):
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} rejected trajectory {traj.trajectory_id!r}: "
                    f"synthetic_test provenance is not allowed when require_live_provenance=True"
                )
            if traj.verification.is_deterministically_verified():
                verified.append(traj)
            else:
                rejected.append(f"{traj.trajectory_id}: {_rejection_reason(traj.verification)}")

        if len(verified) < self.min_verified_runs:
            detail = "; ".join(rejected) if rejected else "no rejected runs"
            raise CompilationGateError(
                f"Workflow {workflow_name!r} failed compilation gate: "
                f"verified={len(verified)}, rejected={len(rejected)}, "
                f"required={self.min_verified_runs} ({detail})"
            )

        seen_ids: set[str] = set()
        for traj in verified:
            if traj.trajectory_id in seen_ids:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} has duplicate verified trajectory_id "
                    f"{traj.trajectory_id!r}"
                )
            seen_ids.add(traj.trajectory_id)

        self._validate_step_signatures(workflow_name, verified)
        input_schema = self._infer_input_schema(workflow_name, verified)
        compiled_steps = self._parameterize_steps(verified)

        skill_id = f"{_slugify(workflow_name)}-v{_slugify(version)}"
        manifest = CompiledSkillManifest(
            skill_id=skill_id,
            workflow_name=workflow_name,
            version=version,
            schema_version="1.0",
            input_schema=input_schema,
            preconditions=copy.deepcopy(preconditions) if preconditions else [],
            steps=compiled_steps,
            postconditions=copy.deepcopy(postconditions) if postconditions else [],
            source_trajectory_ids=[t.trajectory_id for t in verified],
            verified_run_count=len(verified),
            enabled=True,
            rollback_disabled=False,
            rollback_reason="",
            compiled_at_utc=_utc_now_iso(),
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        return manifest

    def compile_from_wal(
        self,
        wal_path: Path | str,
        version: str = "1.0.0",
    ) -> list[CompiledSkillManifest]:
        trajectories = self.ingest_wal_jsonl(wal_path)
        grouped: dict[str, list[WorkflowTrajectory]] = {}
        for traj in trajectories:
            grouped.setdefault(traj.workflow_name, []).append(traj)
        return [
            self.compile_workflow(workflow_name, grouped[workflow_name], version=version)
            for workflow_name in sorted(grouped.keys())
        ]

    @staticmethod
    def _validate_step_signatures(
        workflow_name: str,
        verified: Sequence[WorkflowTrajectory],
    ) -> None:
        base = verified[0]
        base_len = len(base.steps)
        if base_len == 0:
            raise CompilationGateError(
                f"Workflow {workflow_name!r} cannot be compiled with empty steps"
            )
        for traj in verified[1:]:
            if len(traj.steps) != base_len:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} step count mismatch: "
                    f"{base.trajectory_id} has {base_len} steps, "
                    f"{traj.trajectory_id} has {len(traj.steps)} steps"
                )
            for idx, (b_step, t_step) in enumerate(zip(base.steps, traj.steps)):
                if (
                    type(b_step.expected_exit_code) is not int
                    or type(t_step.expected_exit_code) is not int
                ):
                    raise CompilationGateError(
                        f"Workflow {workflow_name!r} step {idx} expected_exit_code must be "
                        f"an exact int (non-bool)"
                    )
                b_sig = (b_step.modality, b_step.action, b_step.expected_exit_code)
                t_sig = (t_step.modality, t_step.action, t_step.expected_exit_code)
                if b_sig != t_sig:
                    raise CompilationGateError(
                        f"Workflow {workflow_name!r} step {idx} signature mismatch between "
                        f"{base.trajectory_id} {b_sig!r} and {traj.trajectory_id} {t_sig!r}"
                    )
                b_keys = set(b_step.params.keys())
                t_keys = set(t_step.params.keys())
                if b_keys != t_keys:
                    raise CompilationGateError(
                        f"Workflow {workflow_name!r} step {idx} params key mismatch between "
                        f"{base.trajectory_id} {sorted(b_keys)!r} and "
                        f"{traj.trajectory_id} {sorted(t_keys)!r}"
                    )

    @staticmethod
    def _infer_input_schema(
        workflow_name: str,
        verified: Sequence[WorkflowTrajectory],
    ) -> list[InputParamSpec]:
        all_keys: set[str] = set()
        for traj in verified:
            all_keys.update(traj.inputs.keys())

        specs: list[InputParamSpec] = []
        total_runs = len(verified)
        for key in sorted(all_keys):
            observed_values = [t.inputs[key] for t in verified if key in t.inputs]
            required = len(observed_values) == total_runs
            observed_types: set[str] = set()
            for val in observed_values:
                inferred = _infer_type_name(val)
                if inferred is None:
                    observed_types.add(type(val).__name__)
                else:
                    observed_types.add(inferred)

            if observed_types == {"int", "float"}:
                param_type = "float"
            elif len(observed_types) == 1 and next(iter(observed_types)) in VALID_PARAM_TYPES:
                param_type = next(iter(observed_types))
            else:
                raise CompilationGateError(
                    f"Workflow {workflow_name!r} input parameter {key!r} has incompatible "
                    f"or unsupported types: {sorted(observed_types)!r}"
                )

            specs.append(
                InputParamSpec(
                    name=key,
                    param_type=param_type,
                    required=required,
                    default=None,
                    allowed_values=None,
                )
            )
        return specs

    @staticmethod
    def _parameterize_steps(verified: Sequence[WorkflowTrajectory]) -> list[TrajectoryStep]:
        base = verified[0]
        compiled_steps: list[TrajectoryStep] = []
        for idx, base_step in enumerate(base.steps):
            aligned_params = [t.steps[idx].params for t in verified]
            parameterized_params = {
                key: _parameterize_value([p[key] for p in aligned_params], verified)
                for key in sorted(base_step.params.keys())
            }
            for traj in verified:
                try:
                    rendered = _render_value(parameterized_params, traj.inputs)
                except Exception as exc:
                    raise CompilationGateError(
                        f"Workflow {base.workflow_name!r} step {idx} failed render-back "
                        f"for trajectory {traj.trajectory_id!r}: {exc}"
                    ) from exc
                if not _strict_equal(rendered, traj.steps[idx].params):
                    raise CompilationGateError(
                        f"Workflow {base.workflow_name!r} step {idx} failed strict "
                        f"render-back equivalence for trajectory {traj.trajectory_id!r}: "
                        f"rendered={rendered!r} != actual={traj.steps[idx].params!r}"
                    )
            avg_latency = sum(t.steps[idx].latency_ms for t in verified) / len(verified)
            avg_tokens = round(sum(t.steps[idx].tokens_used for t in verified) / len(verified))
            compiled_steps.append(
                TrajectoryStep(
                    step_index=base_step.step_index,
                    modality=base_step.modality,
                    action=base_step.action,
                    params=parameterized_params,
                    expected_exit_code=base_step.expected_exit_code,
                    latency_ms=avg_latency,
                    tokens_used=int(avg_tokens),
                )
            )
        return compiled_steps


@dataclass
class SkillExecutionReceipt:
    receipt_id: str
    timestamp_utc: str
    skill_id: str
    skill_version: str
    workflow_name: str
    execution_mode: str
    hit_or_miss: str
    fallback_to_system2: bool
    fallback_reason: str | None
    error_details: dict[str, Any] | None
    success: bool
    outputs: dict[str, Any] | None
    latency_ms: float
    tokens_used: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": str(self.receipt_id),
            "timestamp_utc": str(self.timestamp_utc),
            "skill_id": str(self.skill_id),
            "skill_version": str(self.skill_version),
            "workflow_name": str(self.workflow_name),
            "execution_mode": str(self.execution_mode),
            "hit_or_miss": str(self.hit_or_miss),
            "fallback_to_system2": bool(self.fallback_to_system2),
            "fallback_reason": self.fallback_reason,
            "error_details": copy.deepcopy(self.error_details),
            "success": bool(self.success),
            "outputs": copy.deepcopy(self.outputs),
            "latency_ms": float(self.latency_ms),
            "tokens_used": int(self.tokens_used),
        }


StepRunner = Callable[[TrajectoryStep, dict[str, Any]], dict[str, Any]]
System2Fallback = Callable[
    [CompiledSkillManifest, dict[str, Any], str, dict[str, Any]], dict[str, Any]
]


class SkillExecutor:
    """Executes compiled System-1 skills with strict gating and System-2 fallback."""

    def __init__(
        self,
        step_runner: StepRunner,
        system2_fallback: System2Fallback | None = None,
        receipt_log_path: Path | str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.step_runner = step_runner
        self.system2_fallback = system2_fallback
        self.receipt_log_path = Path(receipt_log_path) if receipt_log_path is not None else None
        self._clock = clock if clock is not None else time.perf_counter

    def execute(
        self,
        manifest: CompiledSkillManifest,
        inputs: dict[str, Any],
    ) -> SkillExecutionReceipt:
        start = self._clock()
        receipt_id = uuid.uuid4().hex
        timestamp_utc = _utc_now_iso()
        raw_inputs = copy.deepcopy(inputs) if isinstance(inputs, dict) else {}

        if manifest.rollback_disabled:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="rollback_disabled",
                error_details={
                    "reason": manifest.rollback_reason or "operator_rollback",
                    "skill_id": manifest.skill_id,
                },
                tokens_used=0,
            )

        if not manifest.enabled:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="skill_disabled",
                error_details={
                    "reason": "skill is disabled",
                    "skill_id": manifest.skill_id,
                },
                tokens_used=0,
            )

        computed_sha256 = manifest.compute_sha256()
        if not manifest.manifest_sha256 or manifest.manifest_sha256 != computed_sha256:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="runtime_error",
                error_details={
                    "stage": "manifest_integrity",
                    "expected_sha256": manifest.manifest_sha256,
                    "computed_sha256": computed_sha256,
                },
                tokens_used=0,
            )

        effective_inputs, schema_errors = self._validate_inputs(manifest, inputs)
        if schema_errors:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="schema_mismatch",
                error_details={"violations": schema_errors},
                tokens_used=0,
            )

        pre_errors = self._check_conditions(
            manifest.preconditions, {"inputs": effective_inputs, "outputs": {}}
        )
        if pre_errors:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="precondition_failed",
                error_details={"violations": pre_errors},
                tokens_used=0,
            )

        outputs: dict[str, Any] = {}
        tokens_used = 0
        for step in manifest.steps:
            if type(step.expected_exit_code) is not int:
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "expected_exit_code",
                        "expected_exit_code": step.expected_exit_code,
                    },
                    tokens_used=tokens_used,
                )

            try:
                resolved_params = _render_value(step.params, effective_inputs)
            except Exception as exc:
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "template_render",
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    },
                    tokens_used=tokens_used,
                )

            try:
                result = self.step_runner(step, resolved_params)
            except Exception as exc:
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "step_runner",
                        "error_type": type(exc).__name__,
                        "error_message": str(exc),
                    },
                    tokens_used=tokens_used,
                )

            if not isinstance(result, dict):
                return self._fallback(
                    manifest=manifest,
                    raw_inputs=raw_inputs,
                    receipt_id=receipt_id,
                    timestamp_utc=timestamp_utc,
                    start=start,
                    fallback_reason="runtime_error",
                    error_details={
                        "step_index": step.step_index,
                        "action": step.action,
                        "stage": "step_result",
                        "error_type": "TypeError",
                        "error_message": (
                            f"step_runner must return dict, got {type(result).__name__}"
                        ),
                    },
                    tokens_used=tokens_used,
                )

            step_tokens = result.get("tokens_used")
            if isinstance(step_tokens, int) and not isinstance(step_tokens, bool):
                tokens_used += step_tokens

            if "exit_code" in result:
                exit_code = result["exit_code"]
                if type(exit_code) is not int or exit_code != step.expected_exit_code:
                    return self._fallback(
                        manifest=manifest,
                        raw_inputs=raw_inputs,
                        receipt_id=receipt_id,
                        timestamp_utc=timestamp_utc,
                        start=start,
                        fallback_reason="runtime_error",
                        error_details={
                            "step_index": step.step_index,
                            "action": step.action,
                            "stage": "exit_code",
                            "expected_exit_code": step.expected_exit_code,
                            "actual_exit_code": exit_code,
                        },
                        tokens_used=tokens_used,
                    )

            outputs.update(copy.deepcopy(result))

        post_errors = self._check_conditions(
            manifest.postconditions, {"inputs": effective_inputs, "outputs": outputs}
        )
        if post_errors:
            return self._fallback(
                manifest=manifest,
                raw_inputs=raw_inputs,
                receipt_id=receipt_id,
                timestamp_utc=timestamp_utc,
                start=start,
                fallback_reason="postcondition_failed",
                error_details={"violations": post_errors},
                tokens_used=tokens_used,
            )

        receipt = SkillExecutionReceipt(
            receipt_id=receipt_id,
            timestamp_utc=timestamp_utc,
            skill_id=manifest.skill_id,
            skill_version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="system1_compiled",
            hit_or_miss="hit",
            fallback_to_system2=False,
            fallback_reason=None,
            error_details=None,
            success=True,
            outputs=outputs,
            latency_ms=max(0.0, (self._clock() - start) * 1000.0),
            tokens_used=tokens_used,
        )
        self._write_receipt(receipt)
        return receipt

    @staticmethod
    def _validate_inputs(
        manifest: CompiledSkillManifest,
        inputs: Any,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if not isinstance(inputs, dict):
            return {}, [
                {
                    "field": "__inputs__",
                    "error": f"expected dict, got {type(inputs).__name__}",
                }
            ]

        effective = copy.deepcopy(inputs)
        errors: list[dict[str, Any]] = []
        for spec in manifest.input_schema:
            if spec.name not in effective:
                if spec.required:
                    errors.append(
                        {"field": spec.name, "error": "missing required parameter"}
                    )
                    continue
                if spec.default is not None:
                    effective[spec.name] = copy.deepcopy(spec.default)
                else:
                    continue

            value = effective[spec.name]
            if not _matches_param_type(value, spec.param_type):
                errors.append(
                    {
                        "field": spec.name,
                        "error": (
                            f"expected type {spec.param_type!r}, "
                            f"got {type(value).__name__}"
                        ),
                    }
                )
                continue

            if spec.allowed_values is not None and not any(
                _strict_equal(value, allowed) for allowed in spec.allowed_values
            ):
                errors.append(
                    {
                        "field": spec.name,
                        "error": (
                            f"value {value!r} not in allowed_values {spec.allowed_values!r}"
                        ),
                    }
                )

        return effective, errors

    @staticmethod
    def _check_conditions(
        conditions: Sequence[SkillCondition],
        context: dict[str, Any],
    ) -> list[dict[str, Any]]:
        violations: list[dict[str, Any]] = []
        for cond in conditions:
            ok, reason = _evaluate_condition(cond, context)
            if not ok:
                violations.append(
                    {
                        "name": cond.name,
                        "field_path": cond.field_path,
                        "operator": cond.operator,
                        "reason": reason,
                    }
                )
        return violations

    def _fallback(
        self,
        *,
        manifest: CompiledSkillManifest,
        raw_inputs: dict[str, Any],
        receipt_id: str,
        timestamp_utc: str,
        start: float,
        fallback_reason: str,
        error_details: dict[str, Any],
        tokens_used: int,
    ) -> SkillExecutionReceipt:
        details = copy.deepcopy(error_details)
        success = False
        hit_or_miss = "miss"
        outputs: dict[str, Any] | None = None

        if self.system2_fallback is not None:
            try:
                fb_result = self.system2_fallback(
                    manifest,
                    copy.deepcopy(raw_inputs),
                    fallback_reason,
                    copy.deepcopy(details),
                )
            except Exception as exc:
                details["fallback_error"] = {
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                }
            else:
                if isinstance(fb_result, dict):
                    fb_tokens = fb_result.get("tokens_used")
                    if isinstance(fb_tokens, int) and not isinstance(fb_tokens, bool):
                        tokens_used += fb_tokens
                    if "exit_code" in fb_result and (
                        type(fb_result["exit_code"]) is not int or fb_result["exit_code"] != 0
                    ):
                        details["fallback_error"] = {
                            "error_type": "FallbackExitCodeError",
                            "error_message": (
                                f"system2_fallback returned non-zero or non-int "
                                f"exit_code {fb_result['exit_code']!r}"
                            ),
                        }
                    else:
                        success = True
                        hit_or_miss = "fallback_hit"
                        outputs = copy.deepcopy(fb_result)
                else:
                    details["fallback_error"] = {
                        "error_type": "TypeError",
                        "error_message": (
                            f"system2_fallback must return dict, got {type(fb_result).__name__}"
                        ),
                    }

        receipt = SkillExecutionReceipt(
            receipt_id=receipt_id,
            timestamp_utc=timestamp_utc,
            skill_id=manifest.skill_id,
            skill_version=manifest.version,
            workflow_name=manifest.workflow_name,
            execution_mode="system2_fallback",
            hit_or_miss=hit_or_miss,
            fallback_to_system2=True,
            fallback_reason=fallback_reason,
            error_details=details,
            success=success,
            outputs=outputs,
            latency_ms=max(0.0, (self._clock() - start) * 1000.0),
            tokens_used=tokens_used,
        )
        self._write_receipt(receipt)
        return receipt

    def _write_receipt(self, receipt: SkillExecutionReceipt) -> None:
        if self.receipt_log_path is not None:
            _append_jsonl(self.receipt_log_path, receipt.to_dict())


def extract_parameter_names(manifest: CompiledSkillManifest) -> list[str]:
    """Return sorted unique ``{{param}}`` placeholder names found in compiled steps."""
    found: set[str] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            for match in _FULL_PLACEHOLDER_RE.finditer(obj):
                found.add(match.group(1))
        elif isinstance(obj, dict):
            for value in obj.values():
                _walk(value)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    for step in manifest.steps:
        _walk(step.params)
    return sorted(found)


def run_skill_compiler_r1_5(
    *,
    workflow_name: str,
    step_action: str,
    step_runner: StepRunner,
    modality_for_step: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    run1_target: str = "repo",
    run2_target: str = "worktree",
    heldout_target: str = "heldout_release_branch",
    lane_targets: Sequence[tuple[str, str]] = (
        ("lane_alpha", "alpha_pr_check"),
        ("lane_beta", "beta_pr_check"),
    ),
    baseline_reasoning_steps: Sequence[str] = (
        "inspect_workspace_prerequisites",
        "select_deterministic_modality_tier",
        "verify_exit_code_and_assertions",
    ),
    invalid_assumption_inputs: dict[str, Any] | None = None,
    repair_action: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    expected_failure_prefixes: tuple[str, ...] = (
        "precondition_failed",
        "schema_mismatch",
        "postcondition_failed",
        "runtime_error",
    ),
    reasoning_hook: Callable[[str, str], None] | None = None,
    manifest_out_path: Path | str | None = None,
    receipt_log_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute the end-to-end Runs 1-5 skill compiler lifecycle on a real workflow."""
    if run1_target == run2_target:
        raise CompilationGateError(
            f"run1_target and run2_target must be distinct, got {run1_target!r}"
        )
    if heldout_target in {run1_target, run2_target}:
        raise CompilationGateError(
            f"heldout_target {heldout_target!r} must be unseen (distinct from training targets)"
        )
    seen_lanes: set[str] = set()
    for lane_id, _lane_target in lane_targets:
        if lane_id in seen_lanes:
            raise CompilationGateError(f"duplicate lane_id {lane_id!r} in lane_targets")
        seen_lanes.add(lane_id)

    baseline_reasoning_calls = 0
    compiled_reasoning_calls = 0

    def _record_baseline_reasoning(step_name: str, target_name: str) -> None:
        nonlocal baseline_reasoning_calls
        baseline_reasoning_calls += 1
        if reasoning_hook is not None:
            reasoning_hook(step_name, target_name)

    def _evaluate_independent_checks(result: dict[str, Any]) -> tuple[bool, int, int, int | None]:
        raw_exit = result.get("exit_code")
        exit_ok = type(raw_exit) is int and raw_exit == 0
        status_ok = result.get("status") == "ok"
        assertions_passed = int(exit_ok) + int(status_ok)
        assertions_total = 2
        verified = exit_ok and status_ok
        normalized_exit = raw_exit if type(raw_exit) is int else None
        return verified, assertions_passed, assertions_total, normalized_exit

    def _capture_run(run_id: str, target_name: str) -> WorkflowTrajectory:
        params = {"target": target_name}
        for r_step in baseline_reasoning_steps:
            _record_baseline_reasoning(r_step, target_name)
        modality_decision = (
            modality_for_step(step_action, params)
            if modality_for_step is not None
            else {"modality_selected": "cli_api", "hit_or_miss": "hit", "fallback_to_system2": False}
        )
        selected_modality = str(modality_decision.get("modality_selected") or "cli_api")
        step = TrajectoryStep(
            step_index=0,
            modality=selected_modality,
            action=step_action,
            params=params,
            expected_exit_code=0,
            latency_ms=float(modality_decision.get("latency_ms", 1.0)),
            tokens_used=0,
        )
        result = step_runner(step, params)
        if not isinstance(result, dict):
            result = {}
        verified, assertions_passed, assertions_total, exit_code = _evaluate_independent_checks(result)
        payload_hash = _sha256_hex(
            _canonical_json(
                {
                    "run_id": run_id,
                    "target": target_name,
                    "action": step_action,
                    "exit_code": exit_code,
                    "verified": verified,
                }
            )
        )
        return WorkflowTrajectory(
            trajectory_id=run_id,
            workflow_name=workflow_name,
            inputs={"target_name": target_name},
            steps=[step],
            outputs={
                **result,
                "exit_code": exit_code,
                "status": result.get("status"),
                "reasoning_steps": list(baseline_reasoning_steps),
                "modality_routing": dict(modality_decision),
            },
            verification=VerificationReceipt(
                verified=verified,
                exit_code=exit_code if exit_code is not None else -1,
                assertions_passed=assertions_passed,
                assertions_total=assertions_total,
                abstained=False,
                receipt_hash=payload_hash,
            ),
            source_tier=selected_modality,
            total_latency_ms=float(modality_decision.get("latency_ms", 1.0)),
            total_tokens=0,
            timestamp_utc=_utc_now_iso(),
            provenance="live_execution",
        )

    traj_1 = _capture_run(f"{workflow_name}-r1", run1_target)
    traj_2 = _capture_run(f"{workflow_name}-r2", run2_target)

    preconditions = [
        SkillCondition(
            name="target_name_non_empty",
            field_path="inputs.target_name",
            operator="non_empty",
        ),
    ]
    postconditions = [
        SkillCondition(
            name="exit_code_zero",
            field_path="outputs.exit_code",
            operator="equals",
            expected=0,
        ),
        SkillCondition(
            name="status_ok",
            field_path="outputs.status",
            operator="equals",
            expected="ok",
        ),
    ]
    compiler = SkillCompiler(min_verified_runs=2, require_live_provenance=True)
    manifest = compiler.compile_workflow(
        workflow_name=workflow_name,
        trajectories=[traj_1, traj_2],
        preconditions=preconditions,
        postconditions=postconditions,
        version="1.0.0",
    )
    extracted_params = extract_parameter_names(manifest)
    if not extracted_params:
        raise CompilationGateError(
            f"Workflow {workflow_name!r} extracted no parameterized variables from Runs 1-2"
        )

    if manifest_out_path is not None:
        mp = Path(manifest_out_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n", encoding="utf-8")
        reloaded_manifest = CompiledSkillManifest.from_dict(json.loads(mp.read_text(encoding="utf-8")))
    else:
        reloaded_manifest = CompiledSkillManifest.from_dict(manifest.to_dict())

    heldout_operator = SkillExecutor(step_runner=step_runner, receipt_log_path=receipt_log_path)
    run3_receipt = heldout_operator.execute(reloaded_manifest, {"target_name": heldout_target})
    if run3_receipt.fallback_to_system2:
        compiled_reasoning_calls += 1

    bad_inputs = (
        dict(invalid_assumption_inputs)
        if invalid_assumption_inputs is not None
        else {"target_name": ""}
    )
    recovery_called: list[str] = []

    def _recovery_fallback(
        _manifest: CompiledSkillManifest,
        inputs: dict[str, Any],
        reason: str,
        error_details: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal compiled_reasoning_calls
        compiled_reasoning_calls += 1
        recovery_called.append(reason)
        error_type = str((error_details or {}).get("error_type") or "")
        if error_type == "RuntimeError" or not any(
            reason.startswith(prefix) for prefix in expected_failure_prefixes
        ):
            return {
                "exit_code": 1,
                "status": "error",
                "detected_reason": reason,
                "error_message": f"unexpected failure reason: {reason} ({error_type})",
            }
        repaired_inputs = (
            repair_action(inputs, reason)
            if repair_action is not None
            else {"target_name": str(inputs.get("target_name") or "").strip() or heldout_target}
        )
        repaired_target = str(repaired_inputs.get("target_name") or "").strip()
        if not repaired_target:
            return {
                "exit_code": 1,
                "status": "error",
                "detected_reason": reason,
                "error_message": "repair produced empty target_name",
            }
        repair_step = TrajectoryStep(
            step_index=0,
            modality=reloaded_manifest.steps[0].modality,
            action=step_action,
            params={"target": repaired_target},
            expected_exit_code=0,
        )
        re_exec_result = step_runner(repair_step, {"target": repaired_target})
        if not isinstance(re_exec_result, dict):
            return {"exit_code": 1, "status": "error", "detected_reason": reason}
        verified_ok, _passed, _total, re_exit = _evaluate_independent_checks(re_exec_result)
        return {
            "exit_code": 0 if verified_ok else (re_exit if re_exit is not None else 1),
            "status": "recovered" if verified_ok else "error",
            "repaired_target": repaired_target,
            "detected_reason": reason,
            "postconditions_verified": verified_ok,
        }

    recovery_operator = SkillExecutor(
        step_runner=step_runner,
        system2_fallback=_recovery_fallback,
        receipt_log_path=receipt_log_path,
    )
    run4_receipt = recovery_operator.execute(reloaded_manifest, bad_inputs)

    lane_receipts: list[dict[str, Any]] = []
    cross_lane_hits = 0
    for lane_id, lane_target in lane_targets:
        lane_executor = SkillExecutor(step_runner=step_runner, receipt_log_path=receipt_log_path)
        rcpt = lane_executor.execute(reloaded_manifest, {"target_name": lane_target})
        if rcpt.fallback_to_system2:
            compiled_reasoning_calls += 1
        is_hit = bool(rcpt.success and rcpt.execution_mode == "system1_compiled")
        if is_hit:
            cross_lane_hits += 1
        lane_receipts.append(
            {
                "lane_id": lane_id,
                "target_name": lane_target,
                "success": rcpt.success,
                "execution_mode": rcpt.execution_mode,
                "hit_or_miss": rcpt.hit_or_miss,
                "fallback_to_system2": rcpt.fallback_to_system2,
                "receipt_id": rcpt.receipt_id,
            }
        )

    total_compiled_hits = int(
        run3_receipt.success and run3_receipt.execution_mode == "system1_compiled"
    ) + cross_lane_hits
    baseline_per_training_run = baseline_reasoning_calls / 2.0
    compiled_hits_reasoning_calls = compiled_reasoning_calls - (1 if run4_receipt.fallback_to_system2 else 0)
    compiled_hits_reasoning_calls = max(0, compiled_hits_reasoning_calls)
    reasoning_calls_eliminated = max(0, baseline_reasoning_calls - compiled_reasoning_calls)

    return {
        "workflow_name": workflow_name,
        "skill_id": manifest.skill_id,
        "manifest_sha256": manifest.manifest_sha256,
        "manifest": manifest.to_dict(),
        "run_1_reasoning_capture": {
            "trajectory_id": traj_1.trajectory_id,
            "target_name": run1_target,
            "reasoning_steps": list(baseline_reasoning_steps),
            "modality_routing": traj_1.outputs.get("modality_routing", {}),
            "verified": traj_1.verification.is_deterministically_verified(),
        },
        "run_2_variable_extraction": {
            "trajectory_id": traj_2.trajectory_id,
            "target_name": run2_target,
            "extracted_params": extracted_params,
            "verified": traj_2.verification.is_deterministically_verified(),
        },
        "compile": {
            "skill_id": manifest.skill_id,
            "version": manifest.version,
            "preconditions": [c.to_dict() for c in manifest.preconditions],
            "postconditions": [c.to_dict() for c in manifest.postconditions],
            "verified_run_count": manifest.verified_run_count,
            "manifest_sha256": manifest.manifest_sha256,
        },
        "run_3_held_out_operator": {
            "target_name": heldout_target,
            "success": run3_receipt.success,
            "execution_mode": run3_receipt.execution_mode,
            "hit_or_miss": run3_receipt.hit_or_miss,
            "fallback_to_system2": run3_receipt.fallback_to_system2,
            "receipt_id": run3_receipt.receipt_id,
        },
        "run_4_invalid_assumption_recovery": {
            "injected_inputs": bad_inputs,
            "detected": bool(run4_receipt.fallback_to_system2 and run4_receipt.fallback_reason),
            "recovered": bool(
                run4_receipt.success
                and run4_receipt.hit_or_miss == "fallback_hit"
                and isinstance(run4_receipt.outputs, dict)
                and run4_receipt.outputs.get("postconditions_verified") is True
            ),
            "fallback_reason": run4_receipt.fallback_reason,
            "recovery_callback_count": len(recovery_called),
            "receipt_id": run4_receipt.receipt_id,
        },
        "run_5_cross_lane_reuse": {
            "lanes": lane_receipts,
            "cross_lane_hits": cross_lane_hits,
            "total_compiled_hits": total_compiled_hits,
            "baseline_reasoning_calls_per_run": baseline_per_training_run,
            "baseline_reasoning_calls": baseline_reasoning_calls,
            "compiled_reasoning_calls": compiled_reasoning_calls,
            "compiled_hits_reasoning_calls": compiled_hits_reasoning_calls,
            "reasoning_calls_eliminated": reasoning_calls_eliminated,
        },
    }


# ===========================================================================
# Zero-Leakage Sanitizer & FSM Compiler (from stigmergy_compiler.py)
# ===========================================================================


def _validate_public_value(value: Any, *, field_path: str = "root") -> None:
    """Recursively validate that public artifact fields contain no secrets or local paths."""
    if isinstance(value, str):
        sanitize_public_text(value, strict=True)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                sanitize_public_text(k, strict=True)
            _validate_public_value(v, field_path=f"{field_path}.{k}")
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _validate_public_value(item, field_path=f"{field_path}[{i}]")


@dataclass
class WorkflowStep:
    modality: str
    action: str
    params: dict[str, Any] = field(default_factory=dict)
    step_kind: str = "python_callable"
    expected_exit_code: int = 0
    observation: str = ""
    success: bool = True

    def signature(self) -> tuple[str, str, tuple[str, ...]]:
        return (
            str(self.modality),
            str(self.action),
            tuple(sorted(str(k) for k in self.params.keys())),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "modality": str(self.modality),
            "action": str(self.action),
            "params": copy.deepcopy(self.params),
            "step_kind": str(self.step_kind),
            "expected_exit_code": int(self.expected_exit_code),
            "observation": str(self.observation),
            "success": bool(self.success),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowStep:
        return cls(
            modality=str(data.get("modality", "tool")),
            action=str(data["action"]),
            params=copy.deepcopy(dict(data.get("params") or {})),
            step_kind=str(data.get("step_kind", "python_callable")),
            expected_exit_code=int(data.get("expected_exit_code", 0)),
            observation=str(data.get("observation", "")),
            success=bool(data.get("success", True)),
        )


@dataclass
class FSMWorkflowTrajectory:
    """Lighter trajectory record used by the FSM / stigmergy compiler."""

    trajectory_id: str
    inputs: dict[str, Any] = field(default_factory=dict)
    steps: list[WorkflowStep] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    success: bool = True
    source_trajectory_ids: list[str] = field(default_factory=list)

    @classmethod
    def from_any(cls, item: FSMWorkflowTrajectory | Mapping[str, Any]) -> FSMWorkflowTrajectory:
        if isinstance(item, FSMWorkflowTrajectory):
            return item
        if not isinstance(item, Mapping):
            raise TypeError(f"Expected FSMWorkflowTrajectory or Mapping, got {type(item).__name__}")
        raw_steps = item.get("steps") or []
        steps = [
            s if isinstance(s, WorkflowStep) else WorkflowStep.from_dict(s)
            for s in raw_steps
        ]
        tid = str(item.get("trajectory_id") or "")
        src_ids = [str(x) for x in (item.get("source_trajectory_ids") or ([tid] if tid else []))]
        return cls(
            trajectory_id=tid,
            inputs=copy.deepcopy(dict(item.get("inputs") or {})),
            steps=steps,
            outputs=copy.deepcopy(dict(item.get("outputs") or {})),
            success=bool(item.get("success", True)),
            source_trajectory_ids=src_ids,
        )


@dataclass
class FSMTransition:
    from_state: str
    to_state: str
    modality: str
    action: str
    step_kind: str = "python_callable"
    params: dict[str, Any] = field(default_factory=dict)
    guard: SkillCondition | None = None
    post_guard: SkillCondition | None = None
    expected_exit_code: int = 0
    failure_fallback_state: str | None = None
    support: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_state": str(self.from_state),
            "to_state": str(self.to_state),
            "modality": str(self.modality),
            "action": str(self.action),
            "step_kind": str(self.step_kind),
            "params": copy.deepcopy(self.params),
            "guard": self.guard.to_dict() if self.guard is not None else None,
            "post_guard": self.post_guard.to_dict() if self.post_guard is not None else None,
            "expected_exit_code": int(self.expected_exit_code),
            "failure_fallback_state": self.failure_fallback_state,
            "support": int(self.support),
        }


@dataclass
class FSMState:
    state_id: str
    is_terminal: bool = False
    transitions: list[FSMTransition] = field(default_factory=list)
    fallback_state: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state_id": str(self.state_id),
            "is_terminal": bool(self.is_terminal),
            "transitions": [t.to_dict() for t in self.transitions],
            "fallback_state": self.fallback_state,
        }


@dataclass
class CompiledFSMWorkflow:
    skill_id: str
    workflow_name: str
    version: int
    behavior_freedom: float
    max_freedom: float
    states: dict[str, FSMState]
    initial_state: str
    terminal_states: tuple[str, ...]
    input_schema: list[InputParamSpec] = field(default_factory=list)
    preconditions: list[SkillCondition] = field(default_factory=list)
    postconditions: list[SkillCondition] = field(default_factory=list)
    source_trajectory_ids: list[str] = field(default_factory=list)
    provenance: str = "stigmergy_compiler"
    compiled_at_utc: str = field(default_factory=_utc_now_iso)
    fsm_sha256: str = ""

    def compute_sha256(self) -> str:
        payload = {
            "skill_id": self.skill_id,
            "workflow_name": self.workflow_name,
            "version": int(self.version),
            "behavior_freedom": round(float(self.behavior_freedom), 12),
            "states": {k: self.states[k].to_dict() for k in sorted(self.states.keys())},
            "initial_state": self.initial_state,
            "terminal_states": list(self.terminal_states),
            "input_schema": [p.to_dict() for p in self.input_schema],
            "preconditions": [c.to_dict() for c in self.preconditions],
            "postconditions": [c.to_dict() for c in self.postconditions],
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "provenance": self.provenance,
        }
        return _sha256_hex(_canonical_json(payload))

    def verify_integrity(self) -> tuple[bool, str]:
        if not self.fsm_sha256:
            return False, "missing fsm_sha256"
        expected = self.compute_sha256()
        if self.fsm_sha256 != expected:
            return False, f"fsm_sha256 mismatch: {self.fsm_sha256} != {expected}"
        return True, ""

    def to_smartscript_manifest(
        self,
        *,
        script_filename: str = "",
        script_sha256: str = "",
    ) -> Any:
        from fractalpus.smartscripts.compiler import (
            SmartScriptManifest,
            SmartScriptStep,
            validate_step_safety,
        )

        steps: list[SmartScriptStep] = []
        visited: set[str] = set()
        curr = self.initial_state
        idx = 0
        while curr not in visited and curr in self.states:
            visited.add(curr)
            state = self.states[curr]
            if state.is_terminal or not state.transitions:
                break
            tr = state.transitions[0]
            step_kind = _STEP_KIND_ALIASES.get(tr.step_kind)
            if step_kind is None:
                raise CompilationGateError(
                    f"Unsupported step_kind {tr.step_kind!r} at step {idx}"
                )
            step = SmartScriptStep(
                step_index=idx,
                step_kind=step_kind,
                modality=tr.modality,
                action=tr.action,
                params=copy.deepcopy(tr.params),
                expected_exit_code=tr.expected_exit_code,
                when=tr.guard,
                avg_tokens_used=0,
            )
            ok, reason = validate_step_safety(step)
            if not ok:
                raise CompilationGateError(f"Unsafe SmartScript step {idx}: {reason}")
            steps.append(step)
            idx += 1
            curr = tr.to_state

        manifest = SmartScriptManifest(
            skill_id=self.skill_id,
            workflow_name=self.workflow_name,
            version=self.version,
            input_schema=copy.deepcopy(self.input_schema),
            preconditions=copy.deepcopy(self.preconditions),
            steps=steps,
            postconditions=copy.deepcopy(self.postconditions),
            source_trajectory_ids=list(self.source_trajectory_ids),
            provenance=self.provenance,
            compiled_at_utc=self.compiled_at_utc,
            script_filename=script_filename,
            script_sha256=script_sha256,
        )
        _validate_public_value(
            {
                "skill_id": manifest.skill_id,
                "workflow_name": manifest.workflow_name,
                "provenance": manifest.provenance,
                "script_filename": manifest.script_filename,
                "source_trajectory_ids": manifest.source_trajectory_ids,
                "input_schema": [p.to_dict() for p in manifest.input_schema],
                "preconditions": [c.to_dict() for c in manifest.preconditions],
                "postconditions": [c.to_dict() for c in manifest.postconditions],
                "steps": [s.to_dict() for s in manifest.steps],
            },
            field_path="manifest",
        )
        manifest.manifest_sha256 = manifest.compute_sha256()
        return manifest


@dataclass
class FSMExecutionResult:
    success: bool
    tokens_used: int
    escalate_to_llm: bool
    escalation_reason: str | None
    visited_states: tuple[str, ...]
    outputs: dict[str, Any]
    receipt_sha256: str


@dataclass
class FreedomGateRejection:
    rejected: bool
    reason: str
    behavior_freedom: float
    max_freedom: float


def compute_behavior_freedom(
    traces: Sequence[FSMWorkflowTrajectory | Mapping[str, Any]],
) -> float:
    """Compute normalized conditional entropy F in [0.0, 1.0] over successful traces."""
    normalized = [FSMWorkflowTrajectory.from_any(t) for t in traces]
    successful = [t for t in normalized if t.success and t.steps]
    if not successful:
        return 0.0

    state_action_counts: dict[str, Counter[tuple[str, str, tuple[str, ...]]]] = defaultdict(Counter)
    total_transitions = 0

    for traj in successful:
        for step_idx, step in enumerate(traj.steps):
            state_key = f"s{step_idx}:{step.observation}"
            state_action_counts[state_key][step.signature()] += 1
            total_transitions += 1

    if total_transitions == 0:
        return 0.0

    freedom = 0.0
    for counts in state_action_counts.values():
        n_s = sum(counts.values())
        k_s = len(counts)
        if k_s <= 1 or n_s <= 0:
            h_norm = 0.0
        else:
            h_s = -sum((c / n_s) * math.log2(c / n_s) for c in counts.values() if c > 0)
            h_norm = h_s / math.log2(k_s)
        freedom += (n_s / total_transitions) * h_norm

    return max(0.0, min(1.0, freedom))


class TrajectoryMiner:
    """Mines repeated deterministic sequences from trajectories into an FSM."""

    def __init__(self, *, min_support: int = 1) -> None:
        self.min_support = max(1, int(min_support))

    def mine(
        self,
        traces: Sequence[FSMWorkflowTrajectory | Mapping[str, Any]],
        *,
        workflow_name: str = "compiled_fsm",
        version: int = 1,
        max_freedom: float = 0.35,
    ) -> CompiledFSMWorkflow:
        normalized = [FSMWorkflowTrajectory.from_any(t) for t in traces]
        successful = [t for t in normalized if t.success and t.steps]
        if not successful:
            raise CompilationGateError("no successful trajectories")

        freedom = compute_behavior_freedom(normalized)
        if freedom > max_freedom:
            raise CompilationGateError(
                f"behavior_freedom_exceeded: F={freedom:.4f} > max_freedom={max_freedom:.4f}"
            )

        input_schema = self._infer_input_schema(successful)
        preconditions = [
            SkillCondition(
                name=f"req_{spec.name}",
                field_path=f"inputs.{spec.name}",
                operator="exists",
            )
            for spec in input_schema
            if spec.required
        ]
        postconditions = self._infer_postconditions(successful)

        path_counts: Counter[tuple[tuple[str, str, tuple[str, ...]], ...]] = Counter()
        path_examples: dict[tuple[tuple[str, str, tuple[str, ...]], ...], list[FSMWorkflowTrajectory]] = defaultdict(list)
        for traj in successful:
            sig_path = tuple(s.signature() for s in traj.steps)
            path_counts[sig_path] += 1
            path_examples[sig_path].append(traj)

        if len(path_counts) > 1:
            raise CompilationGateError(
                f"divergent_workflow_paths: {len(path_counts)} distinct successful paths "
                "cannot be represented by a single canonical FSM"
            )

        canonical_sig, support_count = path_counts.most_common(1)[0]
        if support_count < self.min_support:
            raise CompilationGateError(
                f"insufficient trajectory support: {support_count} < {self.min_support}"
            )

        rep_trajs = path_examples[canonical_sig]
        states: dict[str, FSMState] = {}
        num_steps = len(canonical_sig)

        for i in range(num_steps):
            state_id = f"s{i}"
            next_state_id = f"s{i + 1}" if i + 1 < num_steps else "terminal"
            step_samples = [t.steps[i] for t in rep_trajs]
            first_step = step_samples[0]
            param_templates = self._parameterize_params(step_samples, rep_trajs)

            fallback_state_id: str | None = None
            for ft in [t for t in normalized if not t.success]:
                for idx_f, fstep in enumerate(ft.steps):
                    if (
                        fstep.action == first_step.action
                        and not fstep.success
                        and idx_f + 1 < len(ft.steps)
                        and ft.steps[idx_f + 1].success
                    ):
                        rec = ft.steps[idx_f + 1]
                        fallback_state_id = f"fallback_{i}"
                        if fallback_state_id not in states:
                            rec_params = self._parameterize_params([rec], [ft])
                            states[fallback_state_id] = FSMState(
                                state_id=fallback_state_id,
                                is_terminal=False,
                                transitions=[
                                    FSMTransition(
                                        from_state=fallback_state_id,
                                        to_state=next_state_id,
                                        modality=rec.modality,
                                        action=rec.action,
                                        step_kind=rec.step_kind,
                                        params=rec_params,
                                        expected_exit_code=rec.expected_exit_code,
                                        support=1,
                                    )
                                ],
                            )
                        break
                if fallback_state_id is not None:
                    break

            transition = FSMTransition(
                from_state=state_id,
                to_state=next_state_id,
                modality=first_step.modality,
                action=first_step.action,
                step_kind=first_step.step_kind,
                params=param_templates,
                guard=preconditions[0] if (i == 0 and preconditions) else None,
                post_guard=postconditions[0] if (i == num_steps - 1 and postconditions) else None,
                expected_exit_code=first_step.expected_exit_code,
                failure_fallback_state=fallback_state_id,
                support=support_count,
            )
            states[state_id] = FSMState(
                state_id=state_id,
                is_terminal=False,
                transitions=[transition],
            )

        states["terminal"] = FSMState(state_id="terminal", is_terminal=True, transitions=[])
        source_ids = sorted({t.trajectory_id for t in successful if t.trajectory_id})
        skill_id = _slugify(workflow_name)

        wf = CompiledFSMWorkflow(
            skill_id=skill_id,
            workflow_name=workflow_name,
            version=version,
            behavior_freedom=freedom,
            max_freedom=max_freedom,
            states=states,
            initial_state="s0",
            terminal_states=("terminal",),
            input_schema=input_schema,
            preconditions=preconditions,
            postconditions=postconditions,
            source_trajectory_ids=source_ids,
        )
        wf.fsm_sha256 = wf.compute_sha256()
        return wf

    def _infer_input_schema(self, trajs: list[FSMWorkflowTrajectory]) -> list[InputParamSpec]:
        all_keys: set[str] = set()
        for t in trajs:
            all_keys.update(t.inputs.keys())
        specs: list[InputParamSpec] = []
        for key in sorted(all_keys):
            present_vals = [t.inputs[key] for t in trajs if key in t.inputs]
            required = len(present_vals) == len(trajs)
            inferred_types = {_infer_type_name(v) for v in present_vals} - {None}
            param_type = next(iter(inferred_types)) if len(inferred_types) == 1 else "str"
            specs.append(InputParamSpec(name=key, param_type=param_type, required=required))
        return specs

    def _infer_postconditions(self, trajs: list[FSMWorkflowTrajectory]) -> list[SkillCondition]:
        if not trajs:
            return []
        common_keys = set(trajs[0].outputs.keys())
        for t in trajs[1:]:
            common_keys &= set(t.outputs.keys())
        return [
            SkillCondition(
                name=f"out_{k}",
                field_path=f"outputs.{k}",
                operator="exists",
            )
            for k in sorted(common_keys)
        ]

    def _parameterize_params(
        self,
        steps: list[WorkflowStep],
        trajs: list[FSMWorkflowTrajectory],
    ) -> dict[str, Any]:
        base = copy.deepcopy(steps[0].params)
        if not steps or not trajs:
            return base
        pairs = list(zip(trajs, steps))
        common_input_keys = set(pairs[0][0].inputs.keys())
        for traj, _ in pairs[1:]:
            common_input_keys &= set(traj.inputs.keys())
        sorted_input_keys = sorted(common_input_keys)
        for k in list(base.keys()):
            for in_key in sorted_input_keys:
                if all(
                    k in step.params and _strict_equal(step.params[k], traj.inputs[in_key])
                    for traj, step in pairs
                ):
                    base[k] = f"{{{{{in_key}}}}}"
                    break
        return base


def compile_fsm_smartscript(
    traces: Sequence[FSMWorkflowTrajectory | Mapping[str, Any]],
    *,
    max_freedom: float = 0.35,
    min_support: int = 1,
    workflow_name: str = "compiled_fsm",
    version: int = 1,
) -> CompiledFSMWorkflow:
    """Compile trajectories into a SHA-256-sealed FSM iff F <= max_freedom."""
    miner = TrajectoryMiner(min_support=min_support)
    return miner.mine(
        traces,
        workflow_name=workflow_name,
        version=version,
        max_freedom=max_freedom,
    )


def try_compile_fsm_smartscript(
    traces: Sequence[FSMWorkflowTrajectory | Mapping[str, Any]],
    *,
    max_freedom: float = 0.35,
    min_support: int = 1,
    workflow_name: str = "compiled_fsm",
    version: int = 1,
) -> tuple[CompiledFSMWorkflow | None, FreedomGateRejection | None]:
    """Non-throwing variant of ``compile_fsm_smartscript``."""
    freedom = compute_behavior_freedom(traces)
    try:
        wf = compile_fsm_smartscript(
            traces,
            max_freedom=max_freedom,
            min_support=min_support,
            workflow_name=workflow_name,
            version=version,
        )
        return wf, None
    except CompilationGateError as exc:
        return None, FreedomGateRejection(
            rejected=True,
            reason=str(exc),
            behavior_freedom=freedom,
            max_freedom=max_freedom,
        )


def _render_params(params: dict[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    rendered: dict[str, Any] = {}
    for k, v in params.items():
        if isinstance(v, str):
            m = _PLACEHOLDER_RE.fullmatch(v.strip())
            if m and m.group(1) in inputs:
                rendered[k] = copy.deepcopy(inputs[m.group(1)])
                continue
            rendered[k] = _PLACEHOLDER_RE.sub(
                lambda match: str(inputs.get(match.group(1), match.group(0))),
                v,
            )
        else:
            rendered[k] = copy.deepcopy(v)
    return rendered


def execute_fsm(
    workflow: CompiledFSMWorkflow,
    inputs: Mapping[str, Any],
    tool_handlers: Mapping[str, Callable[[dict[str, Any]], Any]],
    *,
    max_steps: int = 64,
) -> FSMExecutionResult:
    """Execute a compiled FSM deterministically with zero LLM tokens."""
    visited: list[str] = []
    outputs: dict[str, Any] = {}

    def _finish(success: bool, escalate: bool, reason: str | None) -> FSMExecutionResult:
        receipt = _sha256_hex(
            _canonical_json(
                {
                    "skill_id": workflow.skill_id,
                    "success": success,
                    "escalate_to_llm": escalate,
                    "escalation_reason": reason,
                    "visited_states": visited,
                    "outputs": outputs,
                }
            )
        )
        return FSMExecutionResult(
            success=success,
            tokens_used=0,
            escalate_to_llm=escalate,
            escalation_reason=reason,
            visited_states=tuple(visited),
            outputs=outputs,
            receipt_sha256=receipt,
        )

    ok_integrity, _ = workflow.verify_integrity()
    if not ok_integrity:
        return _finish(False, True, "integrity_failed")

    for spec in workflow.input_schema:
        if spec.name not in inputs:
            if spec.required:
                return _finish(False, True, "input_validation_failed")
            continue
        if not _matches_param_type(inputs[spec.name], spec.param_type):
            return _finish(False, True, "input_validation_failed")

    ctx: dict[str, Any] = {"inputs": dict(inputs), "outputs": outputs}
    for cond in workflow.preconditions:
        ok_cond, _ = _evaluate_condition(cond, ctx)
        if not ok_cond:
            return _finish(False, True, "precondition_failed")

    curr = workflow.initial_state
    steps_taken = 0

    while True:
        visited.append(curr)
        state = workflow.states.get(curr)
        if state is None:
            return _finish(False, True, "invalid_state")
        if state.is_terminal or curr in workflow.terminal_states:
            break
        if steps_taken >= max_steps:
            return _finish(False, True, "max_steps_exceeded")

        chosen: FSMTransition | None = None
        for tr in state.transitions:
            if tr.guard is None:
                chosen = tr
                break
            ok_g, _ = _evaluate_condition(tr.guard, ctx)
            if ok_g:
                chosen = tr
                break

        if chosen is None:
            if state.fallback_state and state.fallback_state in workflow.states:
                curr = state.fallback_state
                steps_taken += 1
                continue
            return _finish(False, True, "guard_violation")

        handler = tool_handlers.get(chosen.action)
        if handler is None:
            return _finish(False, True, "tool_failure")

        rendered = _render_params(chosen.params, inputs)
        try:
            res = handler(rendered)
            if isinstance(res, dict):
                exit_code = res.get("exit_code", chosen.expected_exit_code)
                if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                    raise RuntimeError(f"invalid exit_code type: {type(exit_code).__name__}")
                if exit_code != chosen.expected_exit_code:
                    raise RuntimeError(f"exit_code={exit_code}")
                if "success" in res and not bool(res["success"]):
                    raise RuntimeError("handler reported success=False")
                if "succeeded" in res and not bool(res["succeeded"]):
                    raise RuntimeError("handler reported succeeded=False")
                outputs.update(res)
            elif isinstance(res, bool):
                if not res or chosen.expected_exit_code != 0:
                    raise RuntimeError(f"handler returned {res!r}")
            elif isinstance(res, int):
                if res != chosen.expected_exit_code:
                    raise RuntimeError(f"exit_code={res}")
            else:
                raise RuntimeError(f"unsupported handler result type: {type(res).__name__}")
        except Exception:
            if chosen.failure_fallback_state and chosen.failure_fallback_state in workflow.states:
                curr = chosen.failure_fallback_state
                steps_taken += 1
                continue
            return _finish(False, True, "tool_failure")

        if chosen.post_guard is not None:
            ok_pg, _ = _evaluate_condition(chosen.post_guard, ctx)
            if not ok_pg:
                return _finish(False, True, "postcondition_failed")

        curr = chosen.to_state
        steps_taken += 1

    for cond in workflow.postconditions:
        ok_post, _ = _evaluate_condition(cond, ctx)
        if not ok_post:
            return _finish(False, True, "postcondition_failed")

    return _finish(True, False, None)


# ===========================================================================
# Tier 1: Salsa-style Read-Set Memoization Graph (from trace_jit.py)
# ===========================================================================


@dataclass
class _MemoNode:
    node_id: str
    read_set: tuple[str, ...]
    compute_fn: Callable[[dict[str, Any]], Any]
    dirty: bool = True
    has_value: bool = False
    value: Any = None
    output_digest: str | None = None
    last_read_digest: str | None = None
    recompute_count: int = 0
    cache_hits: int = 0
    early_cutoffs: int = 0
    backdated_count: int = 0


class ReadSetMemoGraph:
    """Dependency graph with Salsa-style early-cutoff and transitive invalidation."""

    def __init__(self) -> None:
        self._inputs: dict[str, Any] = {}
        self._input_digests: dict[str, str] = {}
        self._nodes: dict[str, _MemoNode] = {}
        self._dependents: dict[str, set[str]] = {}

    def set_input(self, key: str, value: Any) -> bool:
        """Store an input value; return True iff its canonical digest changed."""
        value_copy = copy.deepcopy(value)
        new_digest = canonical_digest(value_copy)
        if key in self._input_digests and self._input_digests[key] == new_digest:
            return False
        self._inputs[key] = value_copy
        self._input_digests[key] = new_digest
        self._invalidate_transitive(key)
        return True

    def define_node(
        self,
        node_id: str,
        read_set: Sequence[str],
        compute_fn: Callable[[dict[str, Any]], Any],
    ) -> None:
        """Define or redefine a derived memo node with cycle detection."""
        deduped = tuple(dict.fromkeys(read_set))
        if node_id in deduped:
            raise ValueError(f"Cycle detected: node {node_id!r} reads from itself")

        if self._would_create_cycle(node_id, deduped):
            raise ValueError(f"Cycle detected while defining node {node_id!r}")

        if node_id in self._nodes:
            old_node = self._nodes[node_id]
            for dep in old_node.read_set:
                deps = self._dependents.get(dep)
                if deps is not None:
                    deps.discard(node_id)

        self._nodes[node_id] = _MemoNode(
            node_id=node_id,
            read_set=deduped,
            compute_fn=compute_fn,
            dirty=True,
        )
        for dep in deduped:
            self._dependents.setdefault(dep, set()).add(node_id)

        self._invalidate_transitive(node_id)

    def _would_create_cycle(self, node_id: str, read_set: Sequence[str]) -> bool:
        visited: set[str] = set()
        stack = list(read_set)
        while stack:
            current = stack.pop()
            if current == node_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            upstream_node = self._nodes.get(current)
            if upstream_node is not None:
                stack.extend(upstream_node.read_set)
        return False

    def _invalidate_transitive(self, key: str) -> None:
        queue: deque[str] = deque(self._dependents.get(key, ()))
        visited: set[str] = set()
        while queue:
            dep_node_id = queue.popleft()
            if dep_node_id in visited:
                continue
            visited.add(dep_node_id)
            node = self._nodes.get(dep_node_id)
            if node is not None:
                node.dirty = True
            queue.extend(self._dependents.get(dep_node_id, ()))

    def get(self, node_id: str) -> Any:
        """Return a deep-copied value for a node or input, evaluating dirty upstream nodes."""
        if node_id not in self._nodes:
            if node_id in self._inputs:
                return copy.deepcopy(self._inputs[node_id])
            raise KeyError(f"Unknown memo node or input: {node_id!r}")

        node = self._nodes[node_id]
        if not node.dirty and node.has_value:
            node.cache_hits += 1
            return copy.deepcopy(node.value)

        read_snapshot: dict[str, Any] = {}
        dep_digests: list[tuple[str, str | None]] = []
        for dep in node.read_set:
            if dep in self._nodes:
                dep_val = self.get(dep)
                read_snapshot[dep] = dep_val
                dep_digests.append((dep, self._nodes[dep].output_digest))
            elif dep in self._inputs:
                read_snapshot[dep] = copy.deepcopy(self._inputs[dep])
                dep_digests.append((dep, self._input_digests[dep]))
            else:
                raise KeyError(f"Missing dependency {dep!r} for node {node_id!r}")

        read_digest = canonical_digest(dep_digests)
        if node.has_value and node.last_read_digest == read_digest:
            node.early_cutoffs += 1
            node.dirty = False
            return copy.deepcopy(node.value)

        new_value = copy.deepcopy(node.compute_fn(read_snapshot))
        new_output_digest = canonical_digest(new_value)
        node.recompute_count += 1
        node.last_read_digest = read_digest

        if node.has_value and node.output_digest == new_output_digest:
            node.backdated_count += 1
        else:
            node.output_digest = new_output_digest

        node.value = new_value
        node.has_value = True
        node.dirty = False
        return copy.deepcopy(node.value)

    def recompute_count(self, node_id: str) -> int:
        return self._nodes[node_id].recompute_count

    def is_dirty(self, node_id: str) -> bool:
        return self._nodes[node_id].dirty

    def node_digest(self, node_id: str) -> str | None:
        if node_id in self._nodes:
            return self._nodes[node_id].output_digest
        return self._input_digests.get(node_id)

    def stats(self, node_id: str | None = None) -> dict[str, Any]:
        if node_id is not None:
            node = self._nodes[node_id]
            return {
                "node_id": node.node_id,
                "dirty": node.dirty,
                "has_value": node.has_value,
                "output_digest": node.output_digest,
                "recompute_count": node.recompute_count,
                "cache_hits": node.cache_hits,
                "early_cutoffs": node.early_cutoffs,
                "backdated_count": node.backdated_count,
            }
        return {
            "total_nodes": len(self._nodes),
            "total_inputs": len(self._inputs),
            "total_recomputes": self.total_recomputes,
            "total_cache_hits": self.total_cache_hits,
            "total_early_cutoffs": self.total_early_cutoffs,
            "total_backdated": self.total_backdated,
        }

    @property
    def total_early_cutoffs(self) -> int:
        return sum(n.early_cutoffs for n in self._nodes.values())

    @property
    def total_cache_hits(self) -> int:
        return sum(n.cache_hits for n in self._nodes.values())

    @property
    def total_recomputes(self) -> int:
        return sum(n.recompute_count for n in self._nodes.values())

    @property
    def total_backdated(self) -> int:
        return sum(n.backdated_count for n in self._nodes.values())


# ===========================================================================
# Tier 2: LuaJIT-style Guarded Trace (from trace_jit.py)
# ===========================================================================


@dataclass(frozen=True)
class IRTGuard:
    """Single runtime assumption check executed before a trace step."""

    name: str
    predicate: Callable[[dict[str, Any]], bool]
    expected_description: str
    observe_fn: Callable[[dict[str, Any]], Any] | None = None


def non_null_guard(key: str, *, name: str | None = None) -> IRTGuard:
    """Guard requiring that state[key] exists and is not None."""
    guard_name = name or f"non_null:{key}"
    return IRTGuard(
        name=guard_name,
        predicate=lambda state: key in state and state[key] is not None,
        expected_description=f"state[{key!r}] is present and not None",
        observe_fn=lambda state: state.get(key, "<MISSING>"),
    )


def _matches_expected_type(value: Any, expected_type: type | tuple[type, ...]) -> bool:
    types = expected_type if isinstance(expected_type, tuple) else (expected_type,)
    for t in types:
        if t is int and isinstance(value, bool):
            continue
        if isinstance(value, t):
            return True
    return False


def schema_guard(
    key: str,
    expected_type: type | tuple[type, ...],
    *,
    name: str | None = None,
) -> IRTGuard:
    """Guard checking isinstance while rejecting bool when int is expected."""
    guard_name = name or f"schema:{key}"
    type_label = (
        tuple(t.__name__ for t in expected_type)
        if isinstance(expected_type, tuple)
        else expected_type.__name__
    )
    return IRTGuard(
        name=guard_name,
        predicate=lambda state: key in state and _matches_expected_type(state[key], expected_type),
        expected_description=f"state[{key!r}] matches type {type_label}",
        observe_fn=lambda state: (
            "<MISSING>" if key not in state else f"{type(state[key]).__name__}({state[key]!r})"
        ),
    )


def range_guard(
    key: str,
    *,
    min_value: int | float | None = None,
    max_value: int | float | None = None,
    name: str | None = None,
) -> IRTGuard:
    """Guard checking a numeric value is within [min_value, max_value], rejecting bool."""
    for bound_name, bound_val in (("min_value", min_value), ("max_value", max_value)):
        if bound_val is None:
            continue
        if isinstance(bound_val, bool) or not isinstance(bound_val, (int, float)):
            raise TypeError(f"{bound_name} must be a non-bool int or float")
        if isinstance(bound_val, float) and (math.isnan(bound_val) or math.isinf(bound_val)):
            raise ValueError(f"{bound_name} must be finite, got {bound_val!r}")
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError(
            f"min_value ({min_value!r}) must be <= max_value ({max_value!r})"
        )

    guard_name = name or f"range:{key}"

    def _check(state: dict[str, Any]) -> bool:
        if key not in state:
            return False
        val = state[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return False
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return False
        if min_value is not None and val < min_value:
            return False
        if max_value is not None and val > max_value:
            return False
        return True

    bounds = f"[{min_value if min_value is not None else '-inf'}, {max_value if max_value is not None else '+inf'}]"
    return IRTGuard(
        name=guard_name,
        predicate=_check,
        expected_description=f"state[{key!r}] is numeric (not bool) in {bounds}",
        observe_fn=lambda state: state.get(key, "<MISSING>"),
    )


def digest_guard(
    key: str,
    expected_digest: str,
    *,
    name: str | None = None,
) -> IRTGuard:
    """Guard verifying that canonical_digest(state[key]) equals expected_digest."""
    guard_name = name or f"digest:{key}"
    return IRTGuard(
        name=guard_name,
        predicate=lambda state: key in state and canonical_digest(state[key]) == expected_digest,
        expected_description=f"canonical_digest(state[{key!r}]) == {expected_digest}",
        observe_fn=lambda state: (
            "<MISSING>" if key not in state else canonical_digest(state[key])
        ),
    )


@dataclass(frozen=True)
class TraceStep:
    """A single step in a GuardedTrace with pre-execution guards."""

    name: str
    guards: tuple[IRTGuard, ...]
    action: Callable[[dict[str, Any]], dict[str, Any]]

    def __init__(
        self,
        name: str,
        guards: Sequence[IRTGuard],
        action: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "guards", tuple(guards))
        object.__setattr__(self, "action", action)


@dataclass(frozen=True)
class SnapBailout:
    """Snapshot captured on a guard failure or exception (LuaJIT SNAP side-exit)."""

    step_index: int
    guard_name: str
    expected: str
    observed: Any
    snapshot_state: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "guard_name": self.guard_name,
            "expected": self.expected,
            "observed": self.observed,
            "snapshot_state": copy.deepcopy(self.snapshot_state),
        }


@dataclass(frozen=True)
class TraceExecutionResult:
    """Result of executing a GuardedTrace."""

    succeeded: bool
    final_state: dict[str, Any]
    steps_executed: int
    guard_result: str
    bailout: SnapBailout | None
    tokens_used: int
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": self.succeeded,
            "final_state": copy.deepcopy(self.final_state),
            "steps_executed": self.steps_executed,
            "guard_result": self.guard_result,
            "bailout": self.bailout.to_dict() if self.bailout is not None else None,
            "tokens_used": self.tokens_used,
            "wall_clock_ms": self.wall_clock_ms,
        }


class GuardedTrace:
    """Linear sequence of guarded steps with SNAP side-exit bailout to T4."""

    def __init__(
        self,
        name: str,
        steps: Sequence[TraceStep],
        *,
        trace_signature_hash: str | None = None,
    ) -> None:
        self.name = name
        self.steps: tuple[TraceStep, ...] = tuple(steps)
        self.trace_signature_hash = trace_signature_hash or canonical_digest(
            [(step.name, [g.name for g in step.guards]) for step in self.steps]
        )

    def execute(
        self,
        initial_state: dict[str, Any],
        fallback_t4: Callable[[SnapBailout], dict[str, Any]] | None = None,
        *,
        fallback_tokens: int = 1000,
    ) -> TraceExecutionResult:
        """Execute all guards before each step's action; bail out on first failure."""
        start = time.perf_counter()
        state = copy.deepcopy(initial_state)
        steps_executed = 0

        for step_index, step in enumerate(self.steps):
            for guard in step.guards:
                try:
                    ok = bool(guard.predicate(copy.deepcopy(state)))
                except Exception as exc:
                    observed = f"<EXCEPTION: {safe_exc_str(exc)}>"
                    bailout = SnapBailout(
                        step_index=step_index,
                        guard_name=guard.name,
                        expected=guard.expected_description,
                        observed=observed,
                        snapshot_state=copy.deepcopy(state),
                    )
                    if fallback_t4 is not None:
                        final_state = copy.deepcopy(fallback_t4(copy.deepcopy(bailout)))
                        tokens_used = fallback_tokens
                    else:
                        final_state = copy.deepcopy(state)
                        tokens_used = 0
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
                    return TraceExecutionResult(
                        succeeded=fallback_t4 is not None,
                        final_state=final_state,
                        steps_executed=steps_executed,
                        guard_result="bailout",
                        bailout=bailout,
                        tokens_used=tokens_used,
                        wall_clock_ms=elapsed_ms,
                    )

                if not ok:
                    raw_observed: Any = None
                    obs_called = False
                    try:
                        if guard.observe_fn is not None:
                            raw_observed = guard.observe_fn(copy.deepcopy(state))
                            obs_called = True
                            observed = copy.deepcopy(raw_observed)
                        else:
                            observed = "<GUARD_FALSE>"
                    except Exception as obs_exc:
                        if obs_called:
                            try:
                                observed = repr(raw_observed)
                            except Exception:
                                observed = f"<unserializable:{type(raw_observed).__name__}>"
                        else:
                            observed = f"<OBSERVE_ERROR: {safe_exc_str(obs_exc)}>"
                    bailout = SnapBailout(
                        step_index=step_index,
                        guard_name=guard.name,
                        expected=guard.expected_description,
                        observed=observed,
                        snapshot_state=copy.deepcopy(state),
                    )
                    if fallback_t4 is not None:
                        final_state = copy.deepcopy(fallback_t4(copy.deepcopy(bailout)))
                        tokens_used = fallback_tokens
                    else:
                        final_state = copy.deepcopy(state)
                        tokens_used = 0
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
                    return TraceExecutionResult(
                        succeeded=fallback_t4 is not None,
                        final_state=final_state,
                        steps_executed=steps_executed,
                        guard_result="bailout",
                        bailout=bailout,
                        tokens_used=tokens_used,
                        wall_clock_ms=elapsed_ms,
                    )

            state = copy.deepcopy(step.action(state))
            steps_executed += 1

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return TraceExecutionResult(
            succeeded=True,
            final_state=state,
            steps_executed=steps_executed,
            guard_result="pass",
            bailout=None,
            tokens_used=0,
            wall_clock_ms=elapsed_ms,
        )


@dataclass(frozen=True)
class AblationArmMetrics:
    """Metrics for a single arm of the stack-descent ablation benchmark."""

    arm_name: str
    id_accuracy: float
    ood_accuracy: float
    id_tokens_total: int
    ood_tokens_total: int
    total_tokens: int
    id_bailout_rate: float
    ood_bailout_rate: float
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AblationReport:
    """Falsification report comparing Baseline A, C2, and C3."""

    seed: int
    id_count: int
    ood_count: int
    t4_tokens_per_call: int
    baseline_a: AblationArmMetrics
    c2_guarded_jit: AblationArmMetrics
    c3_unguarded_t2: AblationArmMetrics
    c2_id_token_reduction_pct: float
    c2_vs_c3_ood_accuracy_delta: float
    c2_ood_bailout_rate: float
    c2_id_bailout_rate: float
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "id_count": self.id_count,
            "ood_count": self.ood_count,
            "t4_tokens_per_call": self.t4_tokens_per_call,
            "baseline_a": self.baseline_a.to_dict(),
            "c2_guarded_jit": self.c2_guarded_jit.to_dict(),
            "c3_unguarded_t2": self.c3_unguarded_t2.to_dict(),
            "c2_id_token_reduction_pct": self.c2_id_token_reduction_pct,
            "c2_vs_c3_ood_accuracy_delta": self.c2_vs_c3_ood_accuracy_delta,
            "c2_ood_bailout_rate": self.c2_ood_bailout_rate,
            "c2_id_bailout_rate": self.c2_id_bailout_rate,
            "passed": self.passed,
        }


def _oracle_t4_compute(state: dict[str, Any]) -> dict[str, Any]:
    kind = state.get("kind")
    if kind == "scale":
        value = state.get("value")
        factor = state.get("factor", 2)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"result": 0, "tier": "T4", "handled": True}
        return {"result": round(value * factor, 4), "tier": "T4", "handled": True}
    if kind == "offset":
        value = state.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"result": 0, "tier": "T4", "handled": True}
        return {"result": round(value + 100.0, 4), "tier": "T4", "handled": True}
    return {"result": -1, "tier": "T4", "handled": True}


def _run_ablation_with_ledger(
    ledger: CognitiveTraceLedger,
    *,
    seed: int,
    id_count: int,
    ood_count: int,
    t4_tokens_per_call: int,
) -> AblationReport:
    rng = random.Random(seed)

    id_cases: list[dict[str, Any]] = [
        {"case_id": f"id-{i}", "kind": "scale", "value": rng.randint(1, 50), "factor": 2}
        for i in range(id_count)
    ]
    ood_cases: list[dict[str, Any]] = []
    for i in range(ood_count):
        if i % 3 == 0:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "offset", "value": rng.randint(1, 50), "factor": 2})
        elif i % 3 == 1:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "scale", "value": True, "factor": 2})
        else:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "scale", "value": rng.randint(500, 900), "factor": 2})

    expected_id = [_oracle_t4_compute(c)["result"] for c in id_cases]
    expected_ood = [_oracle_t4_compute(c)["result"] for c in ood_cases]

    def _fast_scale_step(state: dict[str, Any]) -> dict[str, Any]:
        out = dict(state)
        out["result"] = round(state["value"] * state["factor"], 4)
        out["tier"] = "T2"
        out["handled"] = True
        return out

    guarded_trace = GuardedTrace(
        name="scale_fast_path",
        steps=[
            TraceStep(
                name="check_and_scale",
                guards=[
                    non_null_guard("value"),
                    schema_guard("value", (int, float)),
                    range_guard("value", min_value=0, max_value=100),
                    IRTGuard(
                        name="kind_is_scale",
                        predicate=lambda s: s.get("kind") == "scale",
                        expected_description="state['kind'] == 'scale'",
                        observe_fn=lambda s: s.get("kind", "<MISSING>"),
                    ),
                ],
                action=_fast_scale_step,
            )
        ],
    )

    unguarded_trace = GuardedTrace(
        name="scale_unguarded",
        steps=[TraceStep(name="blind_scale", guards=(), action=_fast_scale_step)],
    )

    memo = ReadSetMemoGraph()
    memo.define_node(
        "scaled_result",
        read_set=("value", "factor"),
        compute_fn=lambda snap: round(snap["value"] * snap["factor"], 4),
    )

    def _fallback_t4(bailout: SnapBailout) -> dict[str, Any]:
        return _oracle_t4_compute(bailout.snapshot_state)

    t0 = time.perf_counter()
    a_id_correct = sum(
        1 for c, exp in zip(id_cases, expected_id) if _oracle_t4_compute(c)["result"] == exp
    )
    a_ood_correct = sum(
        1 for c, exp in zip(ood_cases, expected_ood) if _oracle_t4_compute(c)["result"] == exp
    )
    a_id_tokens = id_count * t4_tokens_per_call
    a_ood_tokens = ood_count * t4_tokens_per_call
    a_ms = (time.perf_counter() - t0) * 1000.0
    baseline_a = AblationArmMetrics(
        arm_name="baseline_a_all_t4",
        id_accuracy=a_id_correct / max(id_count, 1),
        ood_accuracy=a_ood_correct / max(ood_count, 1),
        id_tokens_total=a_id_tokens,
        ood_tokens_total=a_ood_tokens,
        total_tokens=a_id_tokens + a_ood_tokens,
        id_bailout_rate=0.0,
        ood_bailout_rate=0.0,
        wall_clock_ms=a_ms,
    )

    t0 = time.perf_counter()
    c2_id_correct = 0
    c2_ood_correct = 0
    c2_id_tokens = 0
    c2_ood_tokens = 0
    c2_id_bailouts = 0
    c2_ood_bailouts = 0

    for c, exp in zip(id_cases, expected_id):
        res = guarded_trace.execute(c, fallback_t4=_fallback_t4, fallback_tokens=t4_tokens_per_call)
        if res.guard_result == "bailout":
            c2_id_bailouts += 1
        else:
            memo.set_input("value", c["value"])
            memo.set_input("factor", c["factor"])
            res_val = memo.get("scaled_result")
            trace_val = res.final_state.get("result")
            is_correct = trace_val == exp and res_val == exp
            if is_correct:
                c2_id_correct += 1
            c2_id_tokens += res.tokens_used
            ledger.record_safely(
                CognitiveTraceRecord(
                    trace_signature_hash=guarded_trace.trace_signature_hash,
                    tier="T2",
                    perception_input_hash=canonical_digest(c),
                    perception_diff_bytes=len(str(c).encode("utf-8")),
                    read_set_keys=("value", "factor"),
                    binding_classification=BindingClassification(
                        constants=["factor"],
                        inputs=["value"],
                        transforms=["scale_fast_path"],
                        residual_llm_slots=0,
                    ),
                    guard_result=res.guard_result,
                    tokens_in=res.tokens_used,
                    tokens_out=0,
                    wall_clock_ms=res.wall_clock_ms,
                    outcome_verified=is_correct,
                )
            )
            continue
        c2_id_tokens += res.tokens_used
        is_bailout_correct = res.final_state.get("result") == exp
        if is_bailout_correct:
            c2_id_correct += 1
        ledger.record_safely(
            CognitiveTraceRecord(
                trace_signature_hash=guarded_trace.trace_signature_hash,
                tier="T4",
                perception_input_hash=canonical_digest(c),
                perception_diff_bytes=len(str(c).encode("utf-8")),
                read_set_keys=("value", "factor"),
                binding_classification=BindingClassification(
                    constants=["factor"],
                    inputs=["value"],
                    transforms=["scale_fast_path"],
                    residual_llm_slots=1,
                ),
                guard_result=res.guard_result,
                bailout_reason=(res.bailout.guard_name if res.bailout else None),
                tokens_in=res.tokens_used,
                tokens_out=0,
                wall_clock_ms=res.wall_clock_ms,
                outcome_verified=is_bailout_correct,
            )
        )

    for c, exp in zip(ood_cases, expected_ood):
        res = guarded_trace.execute(c, fallback_t4=_fallback_t4, fallback_tokens=t4_tokens_per_call)
        if res.guard_result == "bailout":
            c2_ood_bailouts += 1
        c2_ood_tokens += res.tokens_used
        if res.final_state.get("result") == exp:
            c2_ood_correct += 1
        ledger.record_safely(
            CognitiveTraceRecord(
                trace_signature_hash=guarded_trace.trace_signature_hash,
                tier="T4" if res.guard_result == "bailout" else "T2",
                perception_input_hash=canonical_digest(c),
                perception_diff_bytes=len(str(c).encode("utf-8")),
                read_set_keys=("value", "factor"),
                binding_classification=BindingClassification(
                    constants=["factor"],
                    inputs=["value"],
                    transforms=["scale_fast_path"],
                    residual_llm_slots=1 if res.guard_result == "bailout" else 0,
                ),
                guard_result=res.guard_result,
                bailout_reason=(res.bailout.guard_name if res.bailout else None),
                tokens_in=res.tokens_used,
                tokens_out=0,
                wall_clock_ms=res.wall_clock_ms,
                outcome_verified=(res.final_state.get("result") == exp),
            )
        )

    c2_ms = (time.perf_counter() - t0) * 1000.0
    c2_id_bailout_rate = c2_id_bailouts / max(id_count, 1)
    c2_ood_bailout_rate = c2_ood_bailouts / max(ood_count, 1)
    c2_metrics = AblationArmMetrics(
        arm_name="c2_guarded_jit_salsa",
        id_accuracy=c2_id_correct / max(id_count, 1),
        ood_accuracy=c2_ood_correct / max(ood_count, 1),
        id_tokens_total=c2_id_tokens,
        ood_tokens_total=c2_ood_tokens,
        total_tokens=c2_id_tokens + c2_ood_tokens,
        id_bailout_rate=c2_id_bailout_rate,
        ood_bailout_rate=c2_ood_bailout_rate,
        wall_clock_ms=c2_ms,
    )

    t0 = time.perf_counter()
    c3_id_correct = 0
    c3_ood_correct = 0
    for c, exp in zip(id_cases, expected_id):
        res = unguarded_trace.execute(c)
        if res.final_state.get("result") == exp:
            c3_id_correct += 1
    for c, exp in zip(ood_cases, expected_ood):
        res = unguarded_trace.execute(c)
        if res.final_state.get("result") == exp:
            c3_ood_correct += 1
    c3_ms = (time.perf_counter() - t0) * 1000.0
    c3_metrics = AblationArmMetrics(
        arm_name="c3_unguarded_t2",
        id_accuracy=c3_id_correct / max(id_count, 1),
        ood_accuracy=c3_ood_correct / max(ood_count, 1),
        id_tokens_total=0,
        ood_tokens_total=0,
        total_tokens=0,
        id_bailout_rate=0.0,
        ood_bailout_rate=0.0,
        wall_clock_ms=c3_ms,
    )

    c2_id_token_reduction_pct = (
        ((baseline_a.id_tokens_total - c2_metrics.id_tokens_total) / baseline_a.id_tokens_total) * 100.0
        if baseline_a.id_tokens_total > 0
        else 0.0
    )
    c2_vs_c3_ood_accuracy_delta = c2_metrics.ood_accuracy - c3_metrics.ood_accuracy

    passed = (
        c2_id_token_reduction_pct >= 50.0
        and c2_vs_c3_ood_accuracy_delta >= 0.15
        and c2_ood_bailout_rate > 0.0
        and c2_id_bailout_rate < 0.10
    )

    return AblationReport(
        seed=seed,
        id_count=id_count,
        ood_count=ood_count,
        t4_tokens_per_call=t4_tokens_per_call,
        baseline_a=baseline_a,
        c2_guarded_jit=c2_metrics,
        c3_unguarded_t2=c3_metrics,
        c2_id_token_reduction_pct=c2_id_token_reduction_pct,
        c2_vs_c3_ood_accuracy_delta=c2_vs_c3_ood_accuracy_delta,
        c2_ood_bailout_rate=c2_ood_bailout_rate,
        c2_id_bailout_rate=c2_id_bailout_rate,
        passed=passed,
    )


def run_stack_descent_ablation(
    *,
    ledger_path: str | Path | None = None,
    seed: int = 42,
    id_count: int = 40,
    ood_count: int = 20,
    t4_tokens_per_call: int = 1000,
) -> AblationReport:
    """Run the deterministic stack-descent falsification benchmark."""
    if ledger_path is None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = CognitiveTraceLedger(Path(tmpdir) / "ablation_ledger.jsonl")
            return _run_ablation_with_ledger(
                ledger,
                seed=seed,
                id_count=id_count,
                ood_count=ood_count,
                t4_tokens_per_call=t4_tokens_per_call,
            )

    ledger = CognitiveTraceLedger(Path(ledger_path))
    return _run_ablation_with_ledger(
        ledger,
        seed=seed,
        id_count=id_count,
        ood_count=ood_count,
        t4_tokens_per_call=t4_tokens_per_call,
    )


# ===========================================================================
# Stack-Descent Tracing JIT v3.0 Upgrades
# ===========================================================================

VALID_SIDE_EFFECTS: tuple[str, ...] = ("PURE", "IDEMPOTENT", "COMMIT_MUTATING")

_COMMIT_MUTATING_KEYWORDS: tuple[str, ...] = (
    "git push",
    "gh pr merge",
    "commit_mutating",
    "write",
    "delete",
    "submit",
    "post",
    "deploy",
    "merge",
    "push",
    "unlink",
    "overwrite",
    "remove",
    "destroy",
    "publish",
    "release",
)

_PURE_KEYWORDS: tuple[str, ...] = (
    "read",
    "get",
    "list",
    "check",
    "verify",
    "assert",
    "inspect",
    "stat",
    "status",
    "diff",
    "log",
    "show",
    "exists",
    "hash",
    "digest",
    "compute",
    "search",
    "find",
    "grep",
    "cat",
)

PIC_K_MAX: int = 4
TRACE_MAX_ABORTS: int = 3


def _extract_step_field(step: Any, name: str, default: Any = None) -> Any:
    if isinstance(step, Mapping):
        return step.get(name, default)
    return getattr(step, name, default)


def classify_step_effect(step: Any) -> str:
    """Classify a step dict/object as ``PURE``, ``IDEMPOTENT``, or ``COMMIT_MUTATING``."""
    explicit = _extract_step_field(step, "side_effect")
    if isinstance(explicit, str):
        norm = explicit.strip().upper()
        if norm in VALID_SIDE_EFFECTS:
            return norm

    step_kind = str(_extract_step_field(step, "step_kind", "") or "").lower()
    action = str(_extract_step_field(step, "action", "") or "").lower()
    params = _extract_step_field(step, "params", {})
    argv = _extract_step_field(step, "argv", None)

    text_parts = [step_kind, action]
    if isinstance(argv, (list, tuple)):
        text_parts.append(" ".join(str(a) for a in argv).lower())
    elif isinstance(argv, str):
        text_parts.append(argv.lower())
    if isinstance(params, Mapping):
        for k, v in params.items():
            if k in {"cmd", "command", "argv", "args", "method", "operation", "op"}:
                if isinstance(v, (list, tuple)):
                    text_parts.append(" ".join(str(a) for a in v).lower())
                else:
                    text_parts.append(str(v).lower())
    elif isinstance(params, (list, tuple)):
        text_parts.append(" ".join(str(a) for a in params).lower())

    haystack = " ".join(p for p in text_parts if p).strip()

    for kw in _COMMIT_MUTATING_KEYWORDS:
        if kw in haystack:
            return "COMMIT_MUTATING"

    if step_kind == "assertion":
        return "PURE"

    for kw in _PURE_KEYWORDS:
        if kw in action or kw in step_kind:
            return "PURE"

    return "IDEMPOTENT"


def compute_commit_point_index(steps: Sequence[Any]) -> int | None:
    """Return ``c* = min{j | classify_step_effect(steps[j]) == 'COMMIT_MUTATING'}``, or ``None``."""
    for idx, step in enumerate(steps):
        if classify_step_effect(step) == "COMMIT_MUTATING":
            return idx
    return None


def evaluate_deopt_disposition(
    failed_step_index: int,
    commit_point_index: int | None,
) -> str:
    """Return ``'DEOPT_BAILOUT'`` before/at commit point, ``'POST_COMMIT_DEOPT'`` after."""
    if commit_point_index is None or failed_step_index <= commit_point_index:
        return "DEOPT_BAILOUT"
    return "POST_COMMIT_DEOPT"


def build_non_replay_receipt(
    skill_id: str,
    version: str | int,
    failed_step_index: int,
    commit_point_index: int | None,
    reason: str,
    executed_steps: Sequence[Any],
) -> dict[str, Any]:
    """Build a structured non-replay receipt for a post-commit deoptimization."""
    executed_mutating_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(executed_steps):
        effect = classify_step_effect(step)
        if effect == "COMMIT_MUTATING":
            executed_mutating_steps.append(
                {
                    "step_index": int(_extract_step_field(step, "step_index", idx)),
                    "action": str(_extract_step_field(step, "action", "")),
                    "side_effect": effect,
                }
            )
    return {
        "event": "POST_COMMIT_DEOPT",
        "skill_id": str(skill_id),
        "version": str(version),
        "failed_step_index": int(failed_step_index),
        "commit_point_index": int(commit_point_index) if commit_point_index is not None else None,
        "reason": str(reason),
        "non_replay": True,
        "replay_allowed": False,
        "fallback_triggered": True,
        "executed_mutating_steps": executed_mutating_steps,
        "timestamp_utc": _utc_now_iso(),
    }


class TraceAbortTracker:
    """TraceMonkey ``MAX_ABORTS=3`` tracker with exponential cooldown and nested forgiveness."""

    def __init__(
        self,
        *,
        max_aborts: int = TRACE_MAX_ABORTS,
        base_cooldown_s: float = 30.0,
        forgiveness_streak: int = 3,
    ) -> None:
        self.max_aborts = max(1, int(max_aborts))
        self.base_cooldown_s = float(base_cooldown_s)
        self.forgiveness_streak = max(1, int(forgiveness_streak))
        self.abort_count: int = 0
        self.consecutive_successes: int = 0
        self.blacklisted_until_s: float | None = None

    def record_abort(self, now_s: float | None = None) -> str:
        """Record a trace abort and blacklist with exponential cooldown if threshold reached."""
        ts = time.time() if now_s is None else float(now_s)
        self.abort_count += 1
        self.consecutive_successes = 0
        if self.abort_count >= self.max_aborts:
            exponent = max(0, self.abort_count - self.max_aborts)
            cooldown = self.base_cooldown_s * (2 ** exponent)
            self.blacklisted_until_s = ts + cooldown
        return self.state

    def record_success(self, nested_depth: int = 0) -> str:
        """Record a clean execution; nested forgiveness decays/resets abort count."""
        self.consecutive_successes += 1
        depth = max(0, int(nested_depth))
        if depth > 0:
            self.abort_count = max(0, self.abort_count - depth)
            if self.abort_count < self.max_aborts:
                self.blacklisted_until_s = None
        if self.consecutive_successes >= self.forgiveness_streak:
            self.abort_count = max(0, self.abort_count - 1)
            self.consecutive_successes = 0
            if self.abort_count < self.max_aborts:
                self.blacklisted_until_s = None
        return self.state

    def is_blacklisted(self, now_s: float | None = None) -> bool:
        if self.blacklisted_until_s is None:
            return False
        ts = time.time() if now_s is None else float(now_s)
        return ts < self.blacklisted_until_s

    def cooldown_remaining_s(self, now_s: float | None = None) -> float:
        if self.blacklisted_until_s is None:
            return 0.0
        ts = time.time() if now_s is None else float(now_s)
        return max(0.0, self.blacklisted_until_s - ts)

    @property
    def state(self) -> str:
        if self.is_blacklisted():
            return "BLACKLISTED"
        if self.abort_count > 0:
            return "DEGRADED"
        return "HEALTHY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_aborts": self.max_aborts,
            "base_cooldown_s": self.base_cooldown_s,
            "forgiveness_streak": self.forgiveness_streak,
            "abort_count": self.abort_count,
            "consecutive_successes": self.consecutive_successes,
            "blacklisted_until_s": self.blacklisted_until_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TraceAbortTracker:
        tracker = cls(
            max_aborts=int(data.get("max_aborts", TRACE_MAX_ABORTS)),
            base_cooldown_s=float(data.get("base_cooldown_s", 30.0)),
            forgiveness_streak=int(data.get("forgiveness_streak", 3)),
        )
        tracker.abort_count = int(data.get("abort_count", 0))
        tracker.consecutive_successes = int(data.get("consecutive_successes", 0))
        raw_until = data.get("blacklisted_until_s")
        tracker.blacklisted_until_s = float(raw_until) if raw_until is not None else None
        return tracker


class PolymorphicInlineCache:
    """V8 ``K_MAX=4`` Polymorphic Inline Cache (PIC) state machine.

    Transitions:
        UNINIT -> PROFILING -> MONOMORPHIC -> PIC (up to K_MAX=4) -> MEGAMORPHIC
        (+ BLACKLISTED when linked TraceAbortTracker is blacklisted)
    """

    def __init__(
        self,
        *,
        k_max: int = PIC_K_MAX,
        abort_tracker: TraceAbortTracker | None = None,
    ) -> None:
        self.k_max = max(1, int(k_max))
        self.abort_tracker = abort_tracker
        self._state: str = "UNINIT"
        self._shapes: dict[str, str] = {}
        self._observations: int = 0

    @property
    def state(self) -> str:
        if self.abort_tracker is not None and self.abort_tracker.is_blacklisted():
            return "BLACKLISTED"
        return self._state

    @property
    def shapes(self) -> dict[str, str]:
        return dict(self._shapes)

    def observe(self, shape_key: str, handler_id: str) -> str:
        """Observe a (shape_key, handler_id) pair and advance the PIC state machine."""
        if self.abort_tracker is not None and self.abort_tracker.is_blacklisted():
            return "BLACKLISTED"

        self._observations += 1
        key = str(shape_key)
        handler = str(handler_id)

        if self._state == "MEGAMORPHIC":
            self._shapes[key] = handler
            return self._state

        self._shapes[key] = handler
        count = len(self._shapes)

        if count == 1:
            if self._state == "UNINIT":
                self._state = "PROFILING"
            elif self._state == "PROFILING":
                self._state = "MONOMORPHIC"
        elif count <= self.k_max:
            self._state = "PIC"
        else:
            self._state = "MEGAMORPHIC"

        return self.state

    def lookup(self, shape_key: str, *, now_s: float | None = None) -> str | None:
        """Return cached handler_id for shape_key, or None if MEGAMORPHIC/BLACKLISTED/miss."""
        if self.abort_tracker is not None and self.abort_tracker.is_blacklisted(now_s=now_s):
            return None
        if self._state == "MEGAMORPHIC":
            return None
        return self._shapes.get(str(shape_key))

    def to_dict(self) -> dict[str, Any]:
        return {
            "k_max": self.k_max,
            "state": self._state,
            "shapes": dict(self._shapes),
            "observations": self._observations,
            "abort_tracker": (
                self.abort_tracker.to_dict() if self.abort_tracker is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PolymorphicInlineCache:
        raw_tracker = data.get("abort_tracker")
        tracker = TraceAbortTracker.from_dict(raw_tracker) if raw_tracker is not None else None
        pic = cls(
            k_max=int(data.get("k_max", PIC_K_MAX)),
            abort_tracker=tracker,
        )
        pic._state = str(data.get("state", "UNINIT"))
        pic._shapes = {str(k): str(v) for k, v in (data.get("shapes") or {}).items()}
        pic._observations = int(data.get("observations", 0))
        return pic
