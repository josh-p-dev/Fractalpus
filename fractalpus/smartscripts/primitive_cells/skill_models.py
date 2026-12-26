"""Skill compiler dataclasses and manifest models."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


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
        # common imports these models for runtime annotation resolution.
        from .common import _canonical_json, _sha256_hex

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
