"""FSM workflow models, zero-leakage validator, and behavior freedom metric."""

from __future__ import annotations

import copy
import math
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from fractalpus.stigmergic_board.privacy import LeakageError, sanitize_public_text

from .common import (
    CompilationGateError,
    _STEP_KIND_ALIASES,
    _canonical_json,
    _sha256_hex,
    _utc_now_iso,
)
from .skill_models import InputParamSpec, SkillCondition

__all__ = [
    "LeakageError",
    "sanitize_public_text",
    "_validate_public_value",
    "WorkflowStep",
    "FSMWorkflowTrajectory",
    "FSMTransition",
    "FSMState",
    "CompiledFSMWorkflow",
    "FSMExecutionResult",
    "FreedomGateRejection",
    "compute_behavior_freedom",
]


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
