"""Rev47-2B behavioral and architectural invariant tests for cerebellum_compiler split."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

# Prime fractalpus.cul before importing cerebellum_compiler to prevent the
# circular import in compiler/constants.py -> grounding_cascade from rolling
# back fractalpus.cul while leaving fractalpus.cul.browser_farm_v2 orphaned
# in sys.modules for downstream tests (e.g. test_crucible_c1_axis_b_fixes.py).
import fractalpus.cul  # noqa: F401
import fractalpus.smartscripts as smartscripts_pkg
import fractalpus.smartscripts.cerebellum_compiler as cc
from fractalpus.smartscripts.cerebellum_cells import compiler as compiler_pkg
from fractalpus.smartscripts.cerebellum_compiler import (
    ActionSpaceDemotionCompiler,
    ActionTrajectory,
    CerebellumAutoCompiler,
    CerebellumDagRunner,
    CliAnchor,
    DesktopAnchor,
    TIER_LOCAL_CODE,
    TIER_SYSTEM1_JEV,
    TIER_SYSTEM2_ESCALATE,
    TierBCompilationBlockedError,
    TrajectoryCluster,
    TrajectoryStep,
    assert_trajectory_compilation_safe,
    check_tier_b_compilation_safety,
    demote_gui_trajectory,
    factor_repeated_motifs,
    ingest_cognitive_traces,
    ingest_ghost_trace_v2,
    ingest_multi_source_traces,
    load_outcome_labels,
    replay_compiled_cerebellum,
    verify_demotion_equivalence,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FACADE_PATH = REPO_ROOT / "fractalpus" / "smartscripts" / "cerebellum_compiler.py"
CELLS_DIR = REPO_ROOT / "fractalpus" / "smartscripts" / "cerebellum_cells"
COMPILER_CELLS_DIR = CELLS_DIR / "compiler"


# ---------------------------------------------------------------------------
# 1. Architecture Invariants
# ---------------------------------------------------------------------------


def test_facade_loc_and_no_duplicate_literals() -> None:
    text = FACADE_PATH.read_text(encoding="utf-8")
    loc = len(text.splitlines())
    assert loc < 300, f"cerebellum_compiler.py facade must be < 300 LOC, got {loc}"
    assert "jev-1.16.0" not in text
    assert '"3.0.0"' not in text and "'3.0.0'" not in text
    assert '"3.1.0"' not in text and "'3.1.0'" not in text


def test_compiler_cells_loc_and_clean_imports() -> None:
    py_files = sorted(COMPILER_CELLS_DIR.glob("*.py"))
    assert py_files, "Expected modular cell files under cerebellum_cells/compiler/"
    for path in py_files:
        loc = len(path.read_text(encoding="utf-8").splitlines())
        assert loc < 900, f"{path.name} exceeds 900 LOC limit ({loc} LOC)"
        if path.stem != "__init__":
            mod = importlib.import_module(
                f"fractalpus.smartscripts.cerebellum_cells.compiler.{path.stem}"
            )
            assert mod is not None


def test_compiler_package_uses_dynamic_importlib_discovery() -> None:
    init_text = (COMPILER_CELLS_DIR / "__init__.py").read_text(encoding="utf-8")
    assert "importlib" in init_text
    assert compiler_pkg.__all__
    for name in compiler_pkg.__all__:
        assert hasattr(compiler_pkg, name), f"Missing exported symbol {name!r}"


def test_cerebellum_cells_uses_lazy_pep562_discovery() -> None:
    init_path = CELLS_DIR / "__init__.py"
    assert init_path.is_file()
    init_text = init_path.read_text(encoding="utf-8")
    assert "def __getattr__" in init_text

    # Importing trajectory_cerebellum in a fresh process must NOT eagerly pull in compiler.
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import fractalpus.smartscripts.trajectory_cerebellum; "
                "assert 'fractalpus.smartscripts.cerebellum_cells.compiler' not in sys.modules"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Lazy import failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"


# ---------------------------------------------------------------------------
# 2. Backward Compatibility
# ---------------------------------------------------------------------------


def test_smartscripts_init_symbols_resolve_identically() -> None:
    symbol_map = getattr(smartscripts_pkg, "_SYMBOL_TO_SUBMODULE", {})
    cc_symbols = [sym for sym, sub in symbol_map.items() if sub == "cerebellum_compiler"]
    assert cc_symbols, "Expected cerebellum_compiler symbols in smartscripts.__init__"
    for sym in cc_symbols:
        assert hasattr(cc, sym), f"Facade missing symbol {sym!r}"
        assert getattr(smartscripts_pkg, sym) is getattr(cc, sym)


# ---------------------------------------------------------------------------
# 3. End-to-End Behavioral Tests
# ---------------------------------------------------------------------------


def _make_clean_trajectory(traj_id: str, target_file: str = "report.txt") -> ActionTrajectory:
    return ActionTrajectory(
        trajectory_id=traj_id,
        workflow_name="generate_report",
        steps=[
            TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                params={"argv": ["echo", "hello", target_file], "cwd": "."},
                cli_anchor=CliAnchor(argv=["echo", "hello", target_file], cwd_pattern="."),
                succeeded=True,
            ),
            TrajectoryStep(
                step_index=1,
                modality="cli",
                action="exec",
                params={"argv": ["cat", target_file], "cwd": "."},
                cli_anchor=CliAnchor(argv=["cat", target_file], cwd_pattern="."),
                succeeded=True,
            ),
        ],
        verified=True,
    )


def test_multi_source_trace_ingestion_and_outcome_labels(tmp_path: Path) -> None:
    labels_path = tmp_path / "outcomes.jsonl"
    labels_path.write_text(
        json.dumps({"session_id": "g-1", "status": "ok", "verified": True}) + "\n"
        + json.dumps({"session_id": "c-1", "status": "passed", "succeeded": True}) + "\n",
        encoding="utf-8",
    )
    labels = load_outcome_labels(labels_path)
    assert "g-1" in labels and labels["g-1"].succeeded is True and labels["g-1"].verified is True
    assert "c-1" in labels and labels["c-1"].succeeded is True and labels["c-1"].verified is True

    ghost_path = tmp_path / "ghost_trace.json"
    ghost_payload = {
        "schema_version": "ghost_trace.v2",
        "session_id": "g-1",
        "workflow_name": "build_artifact",
        "status": "SUCCEEDED",
        "steps": [
            {"modality": "cli", "action": "exec", "argv": ["echo", "ok"], "status": "SUCCEEDED"},
        ],
    }
    ghost_path.write_text(json.dumps(ghost_payload), encoding="utf-8")
    ghost_trajs = ingest_ghost_trace_v2(ghost_path, outcome_labels=labels)
    assert len(ghost_trajs) == 1
    assert ghost_trajs[0].session_id == "g-1"

    cog_path = tmp_path / "cognitive_traces.jsonl"
    cog_events = [
        {
            "session_id": "c-1",
            "event_type": "tool_call",
            "tool": "run_command",
            "command": "git status",
            "exit_code": 0,
        },
        {
            "session_id": "c-1",
            "event_type": "tool_call",
            "tool": "run_command",
            "command": "git diff --stat",
            "exit_code": 0,
        },
    ]
    cog_path.write_text(
        "\n".join(json.dumps(e) for e in cog_events) + "\n",
        encoding="utf-8",
    )
    cog_trajs = ingest_cognitive_traces(cog_path, outcome_labels=labels, min_steps=2)
    assert len(cog_trajs) == 1

    direct = _make_clean_trajectory("d-1")
    combined = ingest_multi_source_traces(
        ghost_traces=[ghost_path],
        cognitive_traces=cog_path,
        trajectories=[direct],
        outcome_labels=labels_path,
    )
    assert any(t.session_id == "g-1" for t in combined)
    assert any(t.trajectory_id == "d-1" for t in combined)


def test_tier_b_safety_gate_fail_closed() -> None:
    clean = _make_clean_trajectory("clean-1")
    blocked_c, reason_c = check_tier_b_compilation_safety(clean.steps[0])
    assert blocked_c is False and reason_c == ""
    assert_trajectory_compilation_safe(clean)

    secret_step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        cli_anchor=CliAnchor(argv=["curl", "-H", "Authorization: Bearer tok_12345678", "https://example.com"]),
    )
    blocked_s, reason_s = check_tier_b_compilation_safety(secret_step)
    assert blocked_s is True and reason_s
    with pytest.raises(TierBCompilationBlockedError):
        assert_trajectory_compilation_safe(
            ActionTrajectory(trajectory_id="secret-1", workflow_name="bad_secret", steps=[secret_step])
        )

    host_path_step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        cli_anchor=CliAnchor(argv=["cat", "C:/" + "Users/" + "alice/notes.txt"]),
    )
    blocked_h, reason_h = check_tier_b_compilation_safety(host_path_step)
    assert blocked_h is True and reason_h

    external_post_step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="send_email",
        cli_anchor=CliAnchor(argv=["send-email", "--to", "user@example.com"]),
    )
    blocked_p, reason_p = check_tier_b_compilation_safety(external_post_step)
    assert blocked_p is True and reason_p


def test_motif_factoring_extracts_repeated_subplaybooks() -> None:
    t1 = _make_clean_trajectory("m-1", "report.txt")
    t2 = _make_clean_trajectory("m-2", "report.txt")
    c1 = TrajectoryCluster(
        cluster_id="c-1",
        fingerprint="fp-1",
        workflow_name="wf_a",
        trajectory_ids=[t1.trajectory_id],
        trajectories=[t1],
        support_count=1,
        verified_count=1,
        inferred_params=[],
        variable_fields={},
        invariant_step_count=2,
    )
    c2 = TrajectoryCluster(
        cluster_id="c-2",
        fingerprint="fp-2",
        workflow_name="wf_b",
        trajectory_ids=[t2.trajectory_id],
        trajectories=[t2],
        support_count=1,
        verified_count=1,
        inferred_params=[],
        variable_fields={},
        invariant_step_count=2,
    )
    subplaybooks, factored_steps = factor_repeated_motifs(
        [c1, c2], min_motif_len=2, min_motif_occurrences=2
    )
    assert len(subplaybooks) >= 1
    first_pb = next(iter(subplaybooks.values()))
    assert first_pb.dag_sha256
    assert len(first_pb.steps) >= 2
    assert len(factored_steps) == 2


def test_gui_demotion_and_equivalence_verification(tmp_path: Path) -> None:
    gui_traj = ActionTrajectory(
        trajectory_id="gui-demote-1",
        workflow_name="run_pytest_in_terminal",
        steps=[
            TrajectoryStep(
                step_index=0,
                modality="desktop",
                action="click",
                desktop_anchor=DesktopAnchor(
                    window_title_pattern="Integrated Terminal",
                    uia_name="Terminal Pane",
                ),
            ),
            TrajectoryStep(
                step_index=1,
                modality="desktop",
                action="type",
                desktop_anchor=DesktopAnchor(
                    window_title_pattern="Integrated Terminal",
                ),
                params={"text": "pytest --version"},
            ),
            TrajectoryStep(
                step_index=2,
                modality="desktop",
                action="hotkey",
                params={"keys": "enter"},
            ),
        ],
        verified=True,
    )
    demoted_traj, report = demote_gui_trajectory(gui_traj)
    assert report.demoted_sequences_count == 1
    assert "terminal_gui_to_cli" in report.demotion_rules_applied
    assert len(demoted_traj.steps) == 1
    assert demoted_traj.steps[0].modality == "cli"

    # Verify equivalence on deterministic file-creating CLI steps
    step_a = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        params={"argv": ["python", "-c", "open('out.txt','w').write('ok')"], "cwd": "."},
        cli_anchor=CliAnchor(argv=["python", "-c", "open('out.txt','w').write('ok')"], cwd_pattern="."),
    )
    receipt = verify_demotion_equivalence(
        gui_steps=[step_a],
        demoted_steps=[step_a],
        workspace_dir=tmp_path,
    )
    assert receipt.equivalent is True
    assert receipt.gui_file_hashes == receipt.demoted_file_hashes


def test_compiler_runner_and_replay_3_tier_execution_and_monkeypatch_seams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    t1 = _make_clean_trajectory("run-1", "report.txt")
    t2 = _make_clean_trajectory("run-2", "report.txt")

    auto_compiler = CerebellumAutoCompiler(store_dir=tmp_path / "store", min_support=2)
    report = auto_compiler.compile(trajectories=[t1, t2])
    assert report.compiled_dags, "Expected at least one compiled DAG"
    dag = report.compiled_dags[0]

    # Tier 1: local_code ($0)
    def ok_executor(step: TrajectoryStep, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "exit_code": 0, "step": step.step_index}

    runner = CerebellumDagRunner()
    receipt_t1 = runner.replay(dag, step_executor=ok_executor)
    assert receipt_t1.execution_tier == TIER_LOCAL_CODE
    assert receipt_t1.tokens_used == 0
    assert receipt_t1.estimated_cost_usd == 0.0
    assert receipt_t1.hosted_jev_used is False

    # Tier 2: system1_jev via monkeypatched cerebellum_compiler.propose_drift_heal
    heal_calls: list[dict[str, Any]] = []

    def fake_propose_drift_heal(*args: Any, **kwargs: Any) -> dict[str, Any]:
        heal_calls.append({"args": args, "kwargs": kwargs})
        return {
            "status": "ok",
            "model_id": cc.HOSTED_JEV_MODEL_ID,
            "call_id": "jev-test-call-1",
            "input_tokens": 120,
            "output_tokens": 40,
            "anchor_patch": {
                "answers": {
                    "heal_strategy": {"choice": "retry"},
                    "heal_confidence": {"score": 0.95},
                }
            },
        }

    monkeypatch.setattr(cc, "propose_drift_heal", fake_propose_drift_heal)

    receipt_t2 = runner.replay(
        dag,
        step_executor=ok_executor,
        inject_drift={"step_index": 0, "drift_kind": "missing_selector", "reason": "test_drift"},
        auto_heal=True,
        ask_pack_fn=lambda *a, **kw: {},
    )
    assert heal_calls, "Expected runner to invoke monkeypatched cerebellum_compiler.propose_drift_heal"
    assert receipt_t2.execution_tier == TIER_SYSTEM1_JEV
    assert receipt_t2.hosted_jev_used is True

    # Tier 3: system2_escalate via monkeypatched cerebellum_compiler.resolve_escalate_s2_route
    s2_calls: list[int] = []

    def fake_resolve_escalate_s2_route(*args: Any, **kwargs: Any) -> dict[str, Any]:
        s2_calls.append(1)
        return {"route": "system2_test_route", "reason": "forced_escalation"}

    monkeypatch.setattr(cc, "resolve_escalate_s2_route", fake_resolve_escalate_s2_route)

    receipt_t3 = runner.replay(
        dag,
        step_executor=ok_executor,
        inject_drift={"step_index": 0, "drift_kind": "missing_selector", "reason": "test_drift"},
        auto_heal=False,
    )
    assert s2_calls, "Expected runner to invoke monkeypatched cerebellum_compiler.resolve_escalate_s2_route"
    assert receipt_t3.execution_tier == TIER_SYSTEM2_ESCALATE

    # Also verify replay_compiled_cerebellum works cleanly
    replay_receipt = replay_compiled_cerebellum(dag, step_executor=ok_executor)
    assert replay_receipt.status == "ok"
    assert replay_receipt.tokens_used == 0

    # Verify real CLI execution through DemotionEquivalenceVerifier (no private monkeypatching).
    cli_step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        params={"argv": ["python", "-c", "print('seam_check')"], "cwd": "."},
        cli_anchor=CliAnchor(argv=["python", "-c", "print('seam_check')"], cwd_pattern="."),
    )
    eq_receipt = verify_demotion_equivalence(
        gui_steps=[cli_step],
        demoted_steps=[cli_step],
        workspace_dir=tmp_path / "seam_ws",
    )
    assert eq_receipt.equivalent is True
    assert eq_receipt.gui_exit_codes == [0]
    assert eq_receipt.demoted_exit_codes == [0]
    assert "seam_check" in eq_receipt.demoted_outputs[0]["stdout"]


def test_equivalence_verifier_normalizes_ephemeral_cli_durations_only(
    tmp_path: Path,
) -> None:
    """Wall-clock durations in pytest/CLI stdout must not flake equivalence, while real diffs must fail closed."""
    cli_step = TrajectoryStep(
        step_index=0,
        modality="cli",
        action="exec",
        params={"argv": ["pytest", "tests/unit", "-q"], "cwd": "."},
        cli_anchor=CliAnchor(argv=["pytest", "tests/unit", "-q"], cwd_pattern="."),
    )
    eq_same = verify_demotion_equivalence(
        gui_steps=[cli_step],
        demoted_steps=[cli_step],
        workspace_dir=tmp_path / "eq_dur_same",
        gui_executor=lambda _step, _ws: {
            "exit_code": 4,
            "ok": False,
            "stdout": "\nno tests ran in 0.02s\n",
            "stderr": "ERROR: not found\n",
        },
        demoted_executor=lambda _step, _ws: {
            "exit_code": 4,
            "ok": False,
            "stdout": "\nno tests ran in 0.01s\n",
            "stderr": "ERROR: not found\n",
        },
    )
    assert eq_same.equivalent is True
    assert eq_same.mismatches == []

    # Meaningful stdout differences (e.g. test count) MUST still fail closed.
    eq_diff = verify_demotion_equivalence(
        gui_steps=[cli_step],
        demoted_steps=[cli_step],
        workspace_dir=tmp_path / "eq_dur_diff",
        gui_executor=lambda _step, _ws: {
            "exit_code": 0,
            "ok": True,
            "stdout": "\n3 passed in 0.02s\n",
            "stderr": "",
        },
        demoted_executor=lambda _step, _ws: {
            "exit_code": 0,
            "ok": True,
            "stdout": "\n2 passed in 0.02s\n",
            "stderr": "",
        },
    )
    assert eq_diff.equivalent is False
    assert "outputs_mismatch" in eq_diff.mismatches
