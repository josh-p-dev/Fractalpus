"""Stigmergy & FSM SmartScript Compiler (`fractalpus.stigmergy_compiler`).

Pure Python 3.10+ stdlib implementation providing:
- ``TrajectoryMiner``: mines repeated deterministic action sequences from
  execution trajectories into finite-state machines (FSMs), synthesizing
  ``InputParamSpec``, ``SkillCondition`` guards, and failure fallbacks.
- ``compute_behavior_freedom``: normalized conditional entropy $F \\in [0, 1]$
  of successful action paths conditioned on state.
- ``compile_fsm_smartscript`` & ``try_compile_fsm_smartscript``: $F$-gate
  compiler that compiles only when $F \\le \\text{max\\_freedom}$ (default 0.35).
- ``execute_fsm``: zero-token deterministic FSM executor with fail-closed
  integrity, input schema, precondition, guard, tool, and postcondition checks.
- ``PheromoneBlackboard``: repo-isolated, exponentially decaying stigmergic
  blackboard with atomic lockfile + fsync + ``os.replace`` task claiming.
- ``sanitize_public_text`` & ``LeakageError``: zero-leakage sanitizer for
  local paths, usernames, and secret tokens.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from fractalpus.skill_compiler import (
    CompilationGateError,
    InputParamSpec,
    SkillCondition,
    _evaluate_condition,
    _infer_type_name,
    _matches_param_type,
    _slugify,
    _strict_equal,
)
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    validate_step_safety,
)

__all__ = [
    "CompilationGateError",
    "LeakageError",
    "WorkflowStep",
    "WorkflowTrajectory",
    "FSMTransition",
    "FSMState",
    "CompiledFSMWorkflow",
    "FSMExecutionResult",
    "FreedomGateRejection",
    "TrajectoryMiner",
    "compute_behavior_freedom",
    "compile_fsm_smartscript",
    "try_compile_fsm_smartscript",
    "execute_fsm",
    "PheromoneEntry",
    "PheromoneSignal",
    "PheromoneBlackboard",
    "sanitize_public_text",
]

_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_SAFE_REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VALID_PHEROMONE_KINDS = frozenset({"attract", "repel", "claim"})

# Zero-leakage patterns
_WINDOWS_USER_PATH_RE = re.compile(
    r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)([A-Za-z0-9._<>-]+)"
)
_POSIX_HOME_PATH_RE = re.compile(r"/(?:Users|home)/([A-Za-z0-9._<>-]+)")
_DRIVE_LOCAL_PATH_RE = re.compile(r"[A-Za-z]:(?:\\{1,2}|/)[^\s\"'`<>|]+")
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*)"
        r"|-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
)

_STEP_KIND_ALIASES: dict[str, str] = {
    "callable": "python_callable",
    "python_callable": "python_callable",
    "shell": "shell",
    "cul_action": "cul_action",
    "assertion": "assertion",
}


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


class LeakageError(ValueError):
    """Raised when public text contains local paths, secrets, or private terms."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Zero-Leakage Sanitizer
# ---------------------------------------------------------------------------


def sanitize_public_text(
    text: str,
    *,
    strict: bool = False,
    private_terms: Sequence[str] = (),
) -> str:
    """Strip or reject local user paths, drive paths, secrets, and private terms."""
    if not isinstance(text, str):
        raise TypeError(f"text must be str, got {type(text).__name__}")

    def _handle(reason: str, current: str, pattern: re.Pattern[str], repl: str) -> str:
        if pattern.search(current):
            if strict:
                raise LeakageError(f"Leakage detected: {reason}")
            return pattern.sub(repl, current)
        return current

    out = text
    out = _handle("windows_user_path", out, _WINDOWS_USER_PATH_RE, "<USER_HOME>")
    out = _handle("posix_home_path", out, _POSIX_HOME_PATH_RE, "/<USER_HOME>")
    out = _handle("drive_local_path", out, _DRIVE_LOCAL_PATH_RE, "<LOCAL_PATH>")
    for idx, pat in enumerate(_SECRET_PATTERNS):
        out = _handle(f"secret_pattern_{idx}", out, pat, "<REDACTED_SECRET>")

    for term in private_terms:
        if term and term in out:
            if strict:
                raise LeakageError("Leakage detected: private_term")
            out = out.replace(term, "<REDACTED_TERM>")
    return out


# ---------------------------------------------------------------------------
# Trajectory & FSM Dataclasses
# ---------------------------------------------------------------------------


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
class WorkflowTrajectory:
    trajectory_id: str
    inputs: dict[str, Any] = field(default_factory=dict)
    steps: list[WorkflowStep] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    success: bool = True
    source_trajectory_ids: list[str] = field(default_factory=list)

    @classmethod
    def from_any(cls, item: WorkflowTrajectory | Mapping[str, Any]) -> WorkflowTrajectory:
        if isinstance(item, WorkflowTrajectory):
            return item
        if not isinstance(item, Mapping):
            raise TypeError(f"Expected WorkflowTrajectory or Mapping, got {type(item).__name__}")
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
    ) -> SmartScriptManifest:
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


# ---------------------------------------------------------------------------
# Behavior-Outcome Freedom & Trajectory Mining
# ---------------------------------------------------------------------------


def compute_behavior_freedom(
    traces: Sequence[WorkflowTrajectory | Mapping[str, Any]],
) -> float:
    """Compute normalized conditional entropy F in [0.0, 1.0] over successful traces."""
    normalized = [WorkflowTrajectory.from_any(t) for t in traces]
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
        traces: Sequence[WorkflowTrajectory | Mapping[str, Any]],
        *,
        workflow_name: str = "compiled_fsm",
        version: int = 1,
        max_freedom: float = 0.35,
    ) -> CompiledFSMWorkflow:
        normalized = [WorkflowTrajectory.from_any(t) for t in traces]
        successful = [t for t in normalized if t.success and t.steps]
        if not successful:
            raise CompilationGateError("no successful trajectories")

        freedom = compute_behavior_freedom(normalized)
        if freedom > max_freedom:
            raise CompilationGateError(
                f"behavior_freedom_exceeded: F={freedom:.4f} > max_freedom={max_freedom:.4f}"
            )

        # Infer input schema from successful trajectories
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

        # Build canonical FSM from the most frequent successful path
        path_counts: Counter[tuple[tuple[str, str, tuple[str, ...]], ...]] = Counter()
        path_examples: dict[tuple[tuple[str, str, tuple[str, ...]], ...], list[WorkflowTrajectory]] = defaultdict(list)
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

    def _infer_input_schema(self, trajs: list[WorkflowTrajectory]) -> list[InputParamSpec]:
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

    def _infer_postconditions(self, trajs: list[WorkflowTrajectory]) -> list[SkillCondition]:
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
        trajs: list[WorkflowTrajectory],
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
    traces: Sequence[WorkflowTrajectory | Mapping[str, Any]],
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
    traces: Sequence[WorkflowTrajectory | Mapping[str, Any]],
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


# ---------------------------------------------------------------------------
# Zero-Token FSM Executor
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# PheromoneBlackboard (Stigmergy)
# ---------------------------------------------------------------------------


@dataclass
class PheromoneEntry:
    key: str
    kind: str
    strength: float
    deposited_at: float
    agent_id: str = "system"
    reason: str = ""
    ttl_s: float | None = None

    def decayed_strength(self, now: float, decay_rate: float) -> float:
        dt = max(0.0, float(now) - float(self.deposited_at))
        if self.ttl_s is not None and dt >= self.ttl_s:
            return 0.0
        return float(self.strength) * math.exp(-float(decay_rate) * dt)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "strength": float(self.strength),
            "deposited_at": float(self.deposited_at),
            "agent_id": self.agent_id,
            "reason": self.reason,
            "ttl_s": self.ttl_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PheromoneEntry:
        return cls(
            key=str(data["key"]),
            kind=str(data["kind"]),
            strength=float(data["strength"]),
            deposited_at=float(data["deposited_at"]),
            agent_id=str(data.get("agent_id", "system")),
            reason=str(data.get("reason", "")),
            ttl_s=float(data["ttl_s"]) if data.get("ttl_s") is not None else None,
        )


@dataclass
class PheromoneSignal:
    key: str
    attract: float
    repel: float
    claim: float
    net_score: float
    active_claims: list[dict[str, Any]]
    is_claimed: bool


class PheromoneBlackboard:
    """Repo-isolated, exponentially decaying stigmergic blackboard."""

    def __init__(
        self,
        store_dir: str | Path,
        repo_id: str,
        *,
        decay_rate: float = 0.05,
        prune_threshold: float = 1e-6,
    ) -> None:
        if not isinstance(repo_id, str) or not _SAFE_REPO_ID_RE.fullmatch(repo_id):
            raise ValueError(f"Invalid repo_id: {repo_id!r}")
        if decay_rate < 0.0 or not math.isfinite(decay_rate):
            raise ValueError(f"Invalid decay_rate: {decay_rate!r}")
        self.store_dir = Path(store_dir)
        self.store_dir.mkdir(parents=True, exist_ok=True)
        self.repo_id = repo_id
        self.decay_rate = float(decay_rate)
        self.prune_threshold = float(prune_threshold)
        self.store_path = self.store_dir / f"{repo_id}.pheromones.json"
        self.lock_path = self.store_dir / f"{repo_id}.pheromones.lock"

    @staticmethod
    def _is_pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                try:
                    exit_code = ctypes.c_ulong()
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                        return exit_code.value == STILL_ACTIVE
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            err = kernel32.GetLastError()
            return err == 5  # ERROR_ACCESS_DENIED => process exists
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def _acquire_lock(self, timeout_s: float = 5.0, stale_after_s: float = 30.0) -> int:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                try:
                    os.write(fd, f"{os.getpid()}:{time.time()}\n".encode("utf-8"))
                    os.fsync(fd)
                except OSError:
                    pass
                return fd
            except FileExistsError:
                is_stale = False
                try:
                    st = self.lock_path.stat()
                    if time.time() - st.st_mtime > stale_after_s:
                        is_stale = True
                    else:
                        content = self.lock_path.read_text(encoding="utf-8").strip()
                        pid_str = content.split(":", 1)[0]
                        if pid_str.isdigit() and not self._is_pid_alive(int(pid_str)):
                            is_stale = True
                except (FileNotFoundError, OSError, ValueError):
                    pass
                if is_stale:
                    try:
                        os.unlink(self.lock_path)
                    except (FileNotFoundError, OSError):
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {self.lock_path}")
                time.sleep(0.01)

    def _release_lock(self, fd: int) -> None:
        try:
            os.close(fd)
        finally:
            for _ in range(10):
                try:
                    os.unlink(self.lock_path)
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    time.sleep(0.002)
                except OSError:
                    break

    def _read_entries(self) -> list[PheromoneEntry]:
        if not self.store_path.exists():
            return []
        raw = json.loads(self.store_path.read_text(encoding="utf-8"))
        return [PheromoneEntry.from_dict(e) for e in raw.get("entries", [])]

    def _write_entries_atomic(self, entries: list[PheromoneEntry], now: float) -> None:
        kept = [
            e.to_dict()
            for e in entries
            if e.decayed_strength(now, self.decay_rate) >= self.prune_threshold
        ]
        payload = json.dumps({"repo_id": self.repo_id, "entries": kept}, sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.store_dir),
            prefix=f".{self.repo_id}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.store_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def deposit(
        self,
        key: str,
        strength: float,
        kind: str = "attract",
        *,
        agent_id: str = "system",
        reason: str = "",
        ttl_s: float | None = None,
        now: float | None = None,
    ) -> PheromoneEntry:
        if kind not in _VALID_PHEROMONE_KINDS:
            raise ValueError(f"Invalid pheromone kind: {kind!r}")
        if not math.isfinite(strength) or strength < 0.0:
            raise ValueError(f"Invalid strength: {strength!r}")
        ts = time.time() if now is None else float(now)
        safe_key = sanitize_public_text(key)
        safe_reason = sanitize_public_text(reason)
        entry = PheromoneEntry(
            key=safe_key,
            kind=kind,
            strength=float(strength),
            deposited_at=ts,
            agent_id=sanitize_public_text(agent_id),
            reason=safe_reason,
            ttl_s=ttl_s,
        )
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            entries.append(entry)
            self._write_entries_atomic(entries, ts)
        finally:
            self._release_lock(lock_fd)
        return entry

    def deposit_repulsion(
        self,
        key: str,
        strength: float,
        *,
        reason: str = "",
        agent_id: str = "system",
        now: float | None = None,
    ) -> PheromoneEntry:
        return self.deposit(
            key,
            strength,
            kind="repel",
            agent_id=agent_id,
            reason=reason,
            now=now,
        )

    def _sense_from_entries(
        self,
        entries: list[PheromoneEntry],
        key: str,
        now: float,
    ) -> PheromoneSignal:
        attract = 0.0
        repel = 0.0
        claim = 0.0
        active_claims: list[dict[str, Any]] = []
        for e in entries:
            if e.key != key:
                continue
            val = e.decayed_strength(now, self.decay_rate)
            if val <= 0.0:
                continue
            if e.kind == "attract":
                attract += val
            elif e.kind == "repel":
                repel += val
            elif e.kind == "claim":
                claim += val
                active_claims.append(
                    {
                        "agent_id": e.agent_id,
                        "strength": val,
                        "deposited_at": e.deposited_at,
                        "ttl_s": e.ttl_s,
                    }
                )
        return PheromoneSignal(
            key=key,
            attract=attract,
            repel=repel,
            claim=claim,
            net_score=attract - repel,
            active_claims=active_claims,
            is_claimed=len(active_claims) > 0,
        )

    def sense(self, key: str, *, now: float | None = None) -> PheromoneSignal:
        safe_key = sanitize_public_text(key, strict=True)
        ts = time.time() if now is None else float(now)
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
        finally:
            self._release_lock(lock_fd)
        return self._sense_from_entries(entries, safe_key, ts)

    def claim_task(
        self,
        agent_id: str,
        candidates: Sequence[str],
        *,
        ttl_s: float = 60.0,
        now: float | None = None,
    ) -> str | None:
        safe_agent_id = sanitize_public_text(agent_id, strict=True)
        safe_candidates = [sanitize_public_text(c, strict=True) for c in candidates]
        ts = time.time() if now is None else float(now)
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            best_key: str | None = None
            best_score = -math.inf

            for cand in safe_candidates:
                sig = self._sense_from_entries(entries, cand, ts)
                claimed_by_other = any(
                    c["agent_id"] != safe_agent_id for c in sig.active_claims
                )
                if claimed_by_other:
                    continue
                if sig.repel > 0.0 and sig.repel > sig.attract:
                    continue
                if sig.net_score > best_score:
                    best_score = sig.net_score
                    best_key = cand

            if best_key is None:
                return None

            entries.append(
                PheromoneEntry(
                    key=best_key,
                    kind="claim",
                    strength=1.0,
                    deposited_at=ts,
                    agent_id=safe_agent_id,
                    reason="task_claim",
                    ttl_s=float(ttl_s),
                )
            )
            self._write_entries_atomic(entries, ts)
            return best_key
        finally:
            self._release_lock(lock_fd)

    def release_claim(
        self,
        agent_id: str,
        key: str,
        *,
        now: float | None = None,
    ) -> bool:
        safe_agent_id = sanitize_public_text(agent_id, strict=True)
        safe_key = sanitize_public_text(key, strict=True)
        ts = time.time() if now is None else float(now)
        lock_fd = self._acquire_lock()
        try:
            entries = self._read_entries()
            new_entries = [
                e
                for e in entries
                if not (e.key == safe_key and e.kind == "claim" and e.agent_id == safe_agent_id)
            ]
            removed = len(new_entries) != len(entries)
            if removed:
                self._write_entries_atomic(new_entries, ts)
            return removed
        finally:
            self._release_lock(lock_fd)


# ---------------------------------------------------------------------------
# Self-Test & CLI Entrypoint
# ---------------------------------------------------------------------------


def run_self_test() -> dict[str, Any]:
    """Run deterministic self-tests for stigmergy_compiler."""
    det_traces = [
        {
            "trajectory_id": "t1",
            "inputs": {"target": "alpha"},
            "steps": [
                {"modality": "tool", "action": "fetch", "params": {"q": "alpha"}, "observation": "ok"},
                {"modality": "tool", "action": "save", "params": {"q": "alpha"}, "observation": "done"},
            ],
            "outputs": {"status": "ok"},
            "success": True,
        },
        {
            "trajectory_id": "t2",
            "inputs": {"target": "beta"},
            "steps": [
                {"modality": "tool", "action": "fetch", "params": {"q": "beta"}, "observation": "ok"},
                {"modality": "tool", "action": "save", "params": {"q": "beta"}, "observation": "done"},
            ],
            "outputs": {"status": "ok"},
            "success": True,
        },
    ]
    f_det = compute_behavior_freedom(det_traces)
    assert f_det == 0.0, f"expected 0.0, got {f_det}"
    assert compute_behavior_freedom([]) == 0.0

    high_entropy_traces = [
        {
            "trajectory_id": "h1",
            "inputs": {},
            "steps": [{"modality": "tool", "action": "act_a", "params": {}, "observation": "s0"}],
            "outputs": {},
            "success": True,
        },
        {
            "trajectory_id": "h2",
            "inputs": {},
            "steps": [{"modality": "tool", "action": "act_b", "params": {}, "observation": "s0"}],
            "outputs": {},
            "success": True,
        },
    ]
    f_high = compute_behavior_freedom(high_entropy_traces)
    assert abs(f_high - 1.0) < 1e-9, f"expected 1.0, got {f_high}"

    rejected = False
    try:
        compile_fsm_smartscript(high_entropy_traces, max_freedom=0.35)
    except CompilationGateError:
        rejected = True
    assert rejected, "expected CompilationGateError for F=1.0"

    wf = compile_fsm_smartscript(det_traces, workflow_name="self_test_fsm")
    ok_int, msg_int = wf.verify_integrity()
    assert ok_int, f"integrity failed: {msg_int}"
    manifest = wf.to_smartscript_manifest()
    ok_man, msg_man = manifest.verify_integrity()
    assert ok_man, f"manifest integrity failed: {msg_man}"

    res = execute_fsm(
        wf,
        {"target": "gamma"},
        {
            "fetch": lambda p: {"fetched": p["q"], "exit_code": 0},
            "save": lambda p: {"status": "ok", "exit_code": 0},
        },
    )
    assert res.success and res.tokens_used == 0 and not res.escalate_to_llm

    with tempfile.TemporaryDirectory() as tmpdir:
        bb = PheromoneBlackboard(tmpdir, "test_repo", decay_rate=0.1)
        bb.deposit("task_1", 2.0, "attract", now=100.0)
        claimed = bb.claim_task("agent_a", ["task_1"], ttl_s=30.0, now=100.0)
        assert claimed == "task_1"
        blocked = bb.claim_task("agent_b", ["task_1"], ttl_s=30.0, now=105.0)
        assert blocked is None
        sig_later = bb.sense("task_1", now=110.0)
        assert sig_later.attract < 2.0

    sample_win = "C:" + "\\Users\\" + "sample_user\\repo"
    assert "<USER_HOME>" in sanitize_public_text(sample_win)

    return {
        "ok": True,
        "f_det": f_det,
        "f_high": f_high,
        "gate_rejected_high_entropy": rejected,
        "tokens_used": res.tokens_used,
        "receipt_sha256": res.receipt_sha256,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fractalpus.stigmergy_compiler")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.self_test:
        try:
            receipt = run_self_test()
            print(json.dumps(receipt, sort_keys=True))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
            return 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
