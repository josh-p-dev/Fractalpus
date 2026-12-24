from __future__ import annotations

import json
import math
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.pheromones import PheromoneBlackboard
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    CompiledFSMWorkflow,
    FSMExecutionResult,
    FSMState,
    FSMTransition,
    FSMWorkflowTrajectory as WorkflowTrajectory,
    InputParamSpec,
    LeakageError,
    SkillCondition,
    TrajectoryMiner,
    WorkflowStep,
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


# ---------------------------------------------------------------------------
# Pass-1 Astra P1 Regression Tests (#1-#7)
# ---------------------------------------------------------------------------


def test_p1_1_parameterization_requires_consistent_match_across_all_traces() -> None:
    traces = [
        WorkflowTrajectory(
            trajectory_id="p1-1-a",
            inputs={"target": "fixed"},
            steps=[WorkflowStep(modality="tool", action="copy_item", params={"dest": "fixed"})],
            outputs={"ok": True},
            success=True,
        ),
        WorkflowTrajectory(
            trajectory_id="p1-1-b",
            inputs={"target": "other"},
            steps=[WorkflowStep(modality="tool", action="copy_item", params={"dest": "fixed"})],
            outputs={"ok": True},
            success=True,
        ),
    ]
    wf = compile_fsm_smartscript(traces, workflow_name="p1_1_const_dest")
    first_tr = wf.states[wf.initial_state].transitions[0]
    assert first_tr.params["dest"] == "fixed"

    seen: list[dict] = []

    def copy_handler(params: dict) -> dict:
        seen.append(dict(params))
        return {"exit_code": 0, "ok": True}

    res = execute_fsm(wf, {"target": "other"}, {"copy_item": copy_handler})
    assert res.success is True
    assert seen == [{"dest": "fixed"}]


def test_p1_2_divergent_workflow_paths_rejected() -> None:
    traces = [
        WorkflowTrajectory(
            trajectory_id="r-1",
            inputs={"mode": "read"},
            steps=[WorkflowStep(modality="tool", action="read_op", params={"x": 1}, observation="obs_read")],
            outputs={"ok": True},
            success=True,
        ),
        WorkflowTrajectory(
            trajectory_id="r-2",
            inputs={"mode": "read"},
            steps=[WorkflowStep(modality="tool", action="read_op", params={"x": 2}, observation="obs_read")],
            outputs={"ok": True},
            success=True,
        ),
        WorkflowTrajectory(
            trajectory_id="w-1",
            inputs={"mode": "write"},
            steps=[WorkflowStep(modality="tool", action="write_op", params={"x": 1}, observation="obs_write")],
            outputs={"ok": True},
            success=True,
        ),
        WorkflowTrajectory(
            trajectory_id="w-2",
            inputs={"mode": "write"},
            steps=[WorkflowStep(modality="tool", action="write_op", params={"x": 2}, observation="obs_write")],
            outputs={"ok": True},
            success=True,
        ),
    ]
    with pytest.raises(CompilationGateError, match="divergent_workflow_paths"):
        TrajectoryMiner(min_support=1).mine(traces, workflow_name="divergent_flow")


def test_p1_3_handler_result_contract_fails_closed() -> None:
    wf = compile_fsm_smartscript(_det_traces(2), workflow_name="p1_3_fail_closed")
    ok_lint = lambda params: {"exit_code": 0, "ok": True}

    for bad_ret in (False, "ok", None):
        def _bad_read(params: dict, _ret=bad_ret):
            return _ret

        res = execute_fsm(wf, {"target": "a.py", "strict": True}, {"read_file": _bad_read, "lint_file": ok_lint})
        assert res.success is False
        assert res.escalate_to_llm is True
        assert res.escalation_reason == "tool_failure"


def test_p1_4_smartscript_manifest_rejects_private_paths_and_secrets() -> None:
    for sensitive_val in ("/ho" + "me/sam/events", "sk-" + "abcdefghijklmnopqrstuvwx"):
        traces = [
            WorkflowTrajectory(
                trajectory_id="s-1",
                inputs={"x": "a"},
                steps=[WorkflowStep(modality="tool", action="run_op", params={"arg": sensitive_val})],
                outputs={"ok": True},
                success=True,
            ),
        ]
        wf = compile_fsm_smartscript(traces, workflow_name="p1_4_leak")
        with pytest.raises(LeakageError):
            wf.to_smartscript_manifest()


def test_p1_5_multiline_and_unterminated_pem_fully_redacted() -> None:
    complete_pem = (
        "prefix "
        "-----BEGIN " + "RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEASECRETBODY12345\n"
        "SECONDLINEOFSECRET67890\n"
        "-----END RSA PRIVATE KEY-----\n"
        " suffix"
    )
    redacted_complete = sanitize_public_text(complete_pem, strict=False)
    assert "SECRETBODY12345" not in redacted_complete
    assert "SECONDLINEOFSECRET67890" not in redacted_complete
    assert "BEGIN RSA PRIVATE KEY" not in redacted_complete
    assert "END RSA PRIVATE KEY" not in redacted_complete

    unterminated_pem = (
        "prefix "
        "-----BEGIN " + "PRIVATE KEY-----\n"
        "UNTERMINATEDSECRETBODY99999\n"
        "MOREUNTERMINATEDKEYMATERIAL"
    )
    redacted_unterminated = sanitize_public_text(unterminated_pem, strict=False)
    assert "UNTERMINATEDSECRETBODY99999" not in redacted_unterminated
    assert "MOREUNTERMINATEDKEYMATERIAL" not in redacted_unterminated
    assert "BEGIN PRIVATE KEY" not in redacted_unterminated


def test_p1_6_pheromone_blackboard_rejects_redactable_identifiers(tmp_path: Path) -> None:
    bb = PheromoneBlackboard(tmp_path, repo_id="repo_p1_6", decay_rate=0.01)
    private_key = "/ho" + "me/sam/code"

    with pytest.raises(LeakageError):
        bb.claim_task("agent-1", [private_key], ttl_s=60.0, now=100.0)
    with pytest.raises(LeakageError):
        bb.claim_task("agent-2", [private_key], ttl_s=60.0, now=100.0)
    with pytest.raises(LeakageError):
        bb.sense(private_key, now=100.0)
    with pytest.raises(LeakageError):
        bb.release_claim("agent-1", private_key, now=100.0)


def test_p1_7_manifest_preserves_runtime_native_kinds_and_executes_in_runtime(tmp_path: Path) -> None:
    from fractalpus.smartscripts.runtime import SmartScriptRuntime

    traces = [
        WorkflowTrajectory(
            trajectory_id="k-1",
            inputs={"target": "item_a"},
            steps=[
                WorkflowStep(modality="tool", action="do_py", params={"target": "item_a"}, step_kind="callable"),
                WorkflowStep(modality="tool", action="do_cul", params={"target": "item_a"}, step_kind="cul_action"),
                WorkflowStep(modality="tool", action="do_assert", params={"passed": True}, step_kind="assertion"),
            ],
            outputs={"ok": True},
            success=True,
        ),
    ]
    wf = compile_fsm_smartscript(traces, workflow_name="p1_7_runtime_kinds")
    manifest = wf.to_smartscript_manifest()
    assert [s.step_kind for s in manifest.steps] == ["python_callable", "cul_action", "assertion"]

    runtime = SmartScriptRuntime(
        store_dir=tmp_path,
        callable_registry={"do_py": lambda target: {"exit_code": 0, "target": target}},
    )
    step_res = runtime.execute_step(
        manifest.steps[0],
        {"target": "item_a"},
        {"inputs": {"target": "item_a"}, "outputs": {}},
    )
    assert step_res["succeeded"] is True
    assert "unsupported step_kind" not in step_res["error_message"]
