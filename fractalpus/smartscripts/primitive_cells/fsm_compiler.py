"""Trajectory miner, FSM compiler, and deterministic FSM executor."""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from typing import Any, Callable, Mapping, Sequence

from .common import (
    CompilationGateError,
    _PLACEHOLDER_RE,
    _canonical_json,
    _evaluate_condition,
    _infer_type_name,
    _matches_param_type,
    _sha256_hex,
    _slugify,
    _strict_equal,
)
from .fsm_models import (
    CompiledFSMWorkflow,
    FSMExecutionResult,
    FSMState,
    FSMTransition,
    FSMWorkflowTrajectory,
    FreedomGateRejection,
    WorkflowStep,
    compute_behavior_freedom,
)
from .skill_models import InputParamSpec, SkillCondition

__all__ = [
    "TrajectoryMiner",
    "compile_fsm_smartscript",
    "try_compile_fsm_smartscript",
    "_render_params",
    "execute_fsm",
]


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
