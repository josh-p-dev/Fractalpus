from __future__ import annotations

import json
import math
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.skill_compiler import CompilationGateError, InputParamSpec, SkillCondition
from fractalpus.stigmergy_compiler import (
    CompiledFSMWorkflow,
    FSMExecutionResult,
    FSMState,
    FSMTransition,
    LeakageError,
    PheromoneBlackboard,
    TrajectoryMiner,
    WorkflowStep,
    WorkflowTrajectory,
    compile_fsm_smartscript,
    compute_behavior_freedom,
    execute_fsm,
    sanitize_public_text,
    try_compile_fsm_smartscript,
)


def _det_traces(n: int = 3) -> list[WorkflowTrajectory]:
    traces: list[WorkflowTrajectory] = []
    for i in range(n):
        target = f"file_{i}.py"
        traces.append(
            WorkflowTrajectory(
                trajectory_id=f"det-{i}",
                inputs={"target": target, "strict": True},
                steps=[
                    WorkflowStep(modality="tool", action="read_file", params={"path": target}),
                    WorkflowStep(modality="tool", action="lint_file", params={"path": target}),
                ],
                outputs={"ok": True, "summary": f"checked {target}"},
                success=True,
            )
        )
    return traces


def test_trajectory_miner_parameterization_and_fallback() -> None:
    traces = _det_traces(2)
    # Add a failed trace where read_file fails and recovers via fallback_read
    traces.append(
        WorkflowTrajectory(
            trajectory_id="fail-0",
            inputs={"target": "file_err.py", "strict": False},
            steps=[
                WorkflowStep(
                    modality="tool",
                    action="read_file",
                    params={"path": "file_err.py"},
                    success=False,
                ),
                WorkflowStep(
                    modality="tool",
                    action="fallback_read",
                    params={"path": "file_err.py"},
                    success=True,
                ),
            ],
            outputs={"ok": True},
            success=False,
        )
    )

    miner = TrajectoryMiner(min_support=2)
    fsm = miner.mine(traces, workflow_name="lint_flow")
    assert isinstance(fsm, CompiledFSMWorkflow)
    assert fsm.behavior_freedom == 0.0
    assert fsm.initial_state in fsm.states
    assert len(fsm.terminal_states) >= 1

    # Check InputParamSpec inference (bool before int)
    schema_by_name = {p.name: p for p in fsm.input_schema}
    assert "target" in schema_by_name
    assert schema_by_name["target"].param_type == "str"
    assert schema_by_name["strict"].param_type == "bool"

    # Check {{input_key}} parameterization in transitions
    init_state = fsm.states[fsm.initial_state]
    assert len(init_state.transitions) >= 1
    first_tr = init_state.transitions[0]
    assert first_tr.params.get("path") == "{{target}}"
    # Failure fallback synthesized from failed trace
    assert first_tr.failure_fallback_state is not None
    assert first_tr.failure_fallback_state in fsm.states


def test_behavior_freedom_and_gate_rejection() -> None:
    assert compute_behavior_freedom([]) == 0.0
    assert compute_behavior_freedom(_det_traces(4)) == 0.0

    # Uniform branching at step 0: 2 equally likely actions -> F = 1.0
    branching_traces = [
        WorkflowTrajectory(
            trajectory_id="b-0",
            inputs={"x": "a"},
            steps=[WorkflowStep(modality="tool", action="alpha", params={"x": "a"})],
            outputs={"ok": True},
            success=True,
        ),
        WorkflowTrajectory(
            trajectory_id="b-1",
            inputs={"x": "b"},
            steps=[WorkflowStep(modality="tool", action="beta", params={"x": "b"})],
            outputs={"ok": True},
            success=True,
        ),
    ]
    f_high = compute_behavior_freedom(branching_traces)
    assert math.isclose(f_high, 1.0, rel_tol=1e-9)

    with pytest.raises(CompilationGateError):
        compile_fsm_smartscript(branching_traces, max_freedom=0.35)

    with pytest.raises(CompilationGateError):
        compile_fsm_smartscript([], max_freedom=0.35)

    wf, rejection = try_compile_fsm_smartscript(branching_traces, max_freedom=0.35)
    assert wf is None
    assert rejection is not None
    assert rejection.reason.startswith("behavior_freedom_exceeded")
    assert rejection.behavior_freedom > 0.35


def test_compiled_fsm_manifest_and_integrity_tamper_detection() -> None:
    wf = compile_fsm_smartscript(_det_traces(3), workflow_name="det_flow")
    ok, msg = wf.verify_integrity()
    assert ok, msg

    manifest = wf.to_smartscript_manifest()
    m_ok, m_msg = manifest.verify_integrity()
    assert m_ok, m_msg
    assert len(manifest.steps) == 2

    # Tamper with workflow_name -> integrity must fail
    tampered = CompiledFSMWorkflow(
        skill_id=wf.skill_id,
        workflow_name="tampered_name",
        version=wf.version,
        behavior_freedom=wf.behavior_freedom,
        max_freedom=wf.max_freedom,
        states=wf.states,
        initial_state=wf.initial_state,
        terminal_states=wf.terminal_states,
        input_schema=wf.input_schema,
        preconditions=wf.preconditions,
        postconditions=wf.postconditions,
        source_trajectory_ids=wf.source_trajectory_ids,
        provenance=wf.provenance,
        compiled_at_utc=wf.compiled_at_utc,
        fsm_sha256=wf.fsm_sha256,
    )
    t_ok, _ = tampered.verify_integrity()
    assert not t_ok


def test_execute_fsm_zero_tokens_and_fail_closed_escalations() -> None:
    wf = compile_fsm_smartscript(_det_traces(2), workflow_name="exec_flow")

    def read_handler(params: dict) -> dict:
        return {"exit_code": 0, "content": f"data:{params['path']}"}

    def lint_handler(params: dict) -> dict:
        return {"exit_code": 0, "ok": True, "summary": f"checked {params['path']}"}

    handlers = {"read_file": read_handler, "lint_file": lint_handler}

    res = execute_fsm(wf, {"target": "a.py", "strict": True}, handlers)
    assert isinstance(res, FSMExecutionResult)
    assert res.success is True
    assert res.tokens_used == 0
    assert res.escalate_to_llm is False
    assert res.receipt_sha256

    # 1. Integrity failure
    bad_wf = CompiledFSMWorkflow(
        **{**wf.__dict__, "fsm_sha256": "0" * 64}
    )
    r_int = execute_fsm(bad_wf, {"target": "a.py", "strict": True}, handlers)
    assert not r_int.success and r_int.escalate_to_llm
    assert r_int.escalation_reason == "integrity_failed"

    # 2. Input validation failure (missing required / wrong type)
    r_inp = execute_fsm(wf, {"target": 123, "strict": True}, handlers)
    assert not r_inp.success and r_inp.escalate_to_llm
    assert r_inp.escalation_reason == "input_validation_failed"

    # 3. Precondition failure
    pre_wf = CompiledFSMWorkflow(
        **{
            **wf.__dict__,
            "preconditions": [SkillCondition(name="must_be_strict", field_path="inputs.strict", operator="equals", expected=True)],
        }
    )
    pre_wf.fsm_sha256 = pre_wf.compute_sha256()
    r_pre = execute_fsm(pre_wf, {"target": "a.py", "strict": False}, handlers)
    assert not r_pre.success and r_pre.escalate_to_llm
    assert r_pre.escalation_reason == "precondition_failed"

    # 4. Guard violation
    guard_state = FSMState(
        state_id="s0",
        transitions=[
            FSMTransition(
                from_state="s0",
                to_state="s1",
                modality="tool",
                action="read_file",
                params={"path": "{{target}}"},
                guard=SkillCondition(name="only_b", field_path="inputs.target", operator="equals", expected="b.py"),
            )
        ],
    )
    guard_wf = CompiledFSMWorkflow(
        skill_id="sk-g",
        workflow_name="g",
        version=1,
        behavior_freedom=0.0,
        max_freedom=0.35,
        states={"s0": guard_state, "s1": FSMState(state_id="s1", is_terminal=True)},
        initial_state="s0",
        terminal_states=("s1",),
        input_schema=[InputParamSpec(name="target", param_type="str", required=True)],
        preconditions=[],
        postconditions=[],
        source_trajectory_ids=["t0"],
        provenance="simulated",
        compiled_at_utc="2026-01-01T00:00:00Z",
        fsm_sha256="",
    )
    guard_wf.fsm_sha256 = guard_wf.compute_sha256()
    r_guard = execute_fsm(guard_wf, {"target": "a.py"}, handlers)
    assert not r_guard.success and r_guard.escalate_to_llm
    assert r_guard.escalation_reason == "guard_violation"

    # 5. Tool failure
    def failing_read(params: dict) -> dict:
        return {"exit_code": 2}

    r_tool = execute_fsm(wf, {"target": "a.py", "strict": True}, {"read_file": failing_read, "lint_file": lint_handler})
    assert not r_tool.success and r_tool.escalate_to_llm
    assert r_tool.escalation_reason == "tool_failure"

    # 6. Postcondition failure
    post_wf = CompiledFSMWorkflow(
        **{
            **wf.__dict__,
            "postconditions": [SkillCondition(name="must_have_magic", field_path="outputs.magic", operator="exists")],
        }
    )
    post_wf.fsm_sha256 = post_wf.compute_sha256()
    r_post = execute_fsm(post_wf, {"target": "a.py", "strict": True}, handlers)
    assert not r_post.success and r_post.escalate_to_llm
    assert r_post.escalation_reason == "postcondition_failed"


def test_pheromone_blackboard_isolation_decay_concurrency_and_repulsion(tmp_path: Path) -> None:
    # Traversal rejection
    with pytest.raises(ValueError):
        PheromoneBlackboard(tmp_path, repo_id="../escape")
    with pytest.raises(ValueError):
        PheromoneBlackboard(tmp_path, repo_id="a/b")
    with pytest.raises(ValueError):
        PheromoneBlackboard(tmp_path, repo_id="")

    bb_a = PheromoneBlackboard(tmp_path, repo_id="repo_alpha", decay_rate=0.1)
    bb_b = PheromoneBlackboard(tmp_path, repo_id="repo_beta", decay_rate=0.1)

    bb_a.deposit("task-1", 10.0, kind="attract", now=100.0)
    assert bb_b.sense("task-1", now=100.0).attract == 0.0

    # Exponential decay: 10 * exp(-0.1 * 10) = 10 * exp(-1)
    sig = bb_a.sense("task-1", now=110.0)
    assert math.isclose(sig.attract, 10.0 * math.exp(-1.0), rel_tol=1e-6)

    # Atomic claim_task concurrency with threads
    candidates = ["c0", "c1", "c2", "c3"]
    bb_conc = PheromoneBlackboard(tmp_path, repo_id="repo_conc", decay_rate=0.01)

    def worker(idx: int) -> str | None:
        return bb_conc.claim_task(f"agent-{idx}", candidates, ttl_s=60.0, now=1000.0)

    with ThreadPoolExecutor(max_workers=6) as pool:
        claimed = list(pool.map(worker, range(6)))

    non_none = [c for c in claimed if c is not None]
    assert len(non_none) == len(set(non_none)) == 4

    # Release claim and verify re-claimable
    assert bb_conc.release_claim("agent-0", non_none[0], now=1001.0) is True
    # Deposit repulsion on released key so it is skipped
    bb_conc.deposit_repulsion(non_none[0], 5.0, reason="flaky", now=1001.0)
    assert bb_conc.claim_task("agent-new", [non_none[0]], ttl_s=60.0, now=1002.0) is None


def test_zero_leakage_sanitizer() -> None:
    fake_win_path = "C:" + "\\Users\\" + "alice\\repo\\secret.py"
    fake_secret = "sk-" + "abcdefghijklmnopqrstuvwx"

    redacted = sanitize_public_text(f"error in {fake_win_path} with {fake_secret}", strict=False)
    assert "alice" not in redacted
    assert fake_secret not in redacted

    with pytest.raises(LeakageError):
        sanitize_public_text(f"path {fake_win_path}", strict=True)

    with pytest.raises(LeakageError):
        sanitize_public_text(f"token {fake_secret}", strict=True)


def test_cli_stigmergy_smoke() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", "stigmergy", "self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["tokens_used"] == 0
