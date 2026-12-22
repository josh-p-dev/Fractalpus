"""System-2 -> System-1 WAL/Workflow Skill Compiler and guarded executor.

Pure Python 3.10+ stdlib implementation providing:
- Typed trajectory, verification receipt, condition, and skill manifest records.
- ``SkillCompiler``: ingests WAL JSONL trajectories, enforces strict deterministic
  verification gating, checks step signature consistency, infers typed input
  schemas (distinguishing ``bool`` from ``int``), parameterizes step params into
  ``{{input}}`` templates, and emits deterministic SHA-256-sealed manifests.
- ``SkillExecutor``: executes compiled manifests through a strict validation
  pipeline (rollback/enabled flags -> input schema -> preconditions -> template
  rendering & step execution -> postconditions) with automatic receipt-logged
  System-2 fallback on any failure.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

__all__ = [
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
]

VALID_PARAM_TYPES: frozenset[str] = frozenset({"str", "int", "float", "bool", "list", "dict"})
VALID_OPERATORS: frozenset[str] = frozenset(
    {"exists", "non_empty", "equals", "in", "gt", "gte", "lt", "lte", "type_is"}
)
_FULL_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class CompilationGateError(ValueError):
    """Raised when a workflow fails deterministic compilation gating."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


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
    """Resolve a dot-path rooted at ``inputs.<k>`` or ``outputs.<k>``."""
    if not isinstance(field_path, str) or not field_path.strip():
        return False, None
    parts = field_path.split(".")
    if parts[0] not in {"inputs", "outputs"} or len(parts) < 2:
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
    op = cond.operator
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

    # Single-key consistent interpolation check first.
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

    # Multi-key consistent interpolation fallback (longest needle in run 0 first).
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

    # Full-value exact match against a common input key (strict bool vs int).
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

    # String interpolation match.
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


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Skill Compiler
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Executor & Receipts
# ---------------------------------------------------------------------------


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

        # 1. Rollback disabled flag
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

        # 2. Skill enabled flag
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

        # 2b. Manifest integrity verification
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

        # 3. Input schema validation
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

        # 4. Preconditions check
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

        # 5. Parameterized step execution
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

        # 6. Postconditions check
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


# ---------------------------------------------------------------------------
# Runs 1-5 Operational Lifecycle Helper (Addendum II §III)
# ---------------------------------------------------------------------------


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
    """Execute the end-to-end Runs 1-5 skill compiler lifecycle on a real workflow.

    Enforces:
      - Distinct training inputs (``run1_target != run2_target``)
      - Non-empty extracted parameter list (``{{target_name}}``)
      - Unseen held-out target and unique lane identities
      - Strict independent verification of observed outputs during training
      - Real repair + re-execution + postcondition verification in Run 4
      - Actual instrumented reasoning invocation counters for baseline vs compiled runs
    """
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

    # Run 1 — Reasoning capture
    traj_1 = _capture_run(f"{workflow_name}-r1", run1_target)
    # Run 2 — Variable extraction input trajectory
    traj_2 = _capture_run(f"{workflow_name}-r2", run2_target)

    # Compile with explicit preconditions and postconditions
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

    # Optionally persist and reload manifest so held-out & cross-lane operators use persisted artifact
    if manifest_out_path is not None:
        mp = Path(manifest_out_path)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(manifest.to_dict(), sort_keys=True, indent=2) + "\n", encoding="utf-8")
        reloaded_manifest = CompiledSkillManifest.from_dict(json.loads(mp.read_text(encoding="utf-8")))
    else:
        reloaded_manifest = CompiledSkillManifest.from_dict(manifest.to_dict())

    # Run 3 — Fresh held-out operator on unseen 3rd target
    heldout_operator = SkillExecutor(step_runner=step_runner, receipt_log_path=receipt_log_path)
    run3_receipt = heldout_operator.execute(reloaded_manifest, {"target_name": heldout_target})
    if run3_receipt.fallback_to_system2:
        compiled_reasoning_calls += 1

    # Run 4 — Injected invalid assumption & verified System-2 repair recovery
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

    # Run 5 — Cross-lane reuse & actual measured reasoning-call savings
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
    # Actual measured counters (not hardcoded 0 or synthetic multiplication)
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
