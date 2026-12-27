"""Behavioral unit & offline integration tests for Stage 5 Pottery Crucible (#2722)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.stage5_pottery_crucible.agent_loop import (
    DEFAULT_MAX_TURNS,
    MAX_TABLET_BYTES,
    ArmTelemetry,
    _build_context_membrane,
    _build_pinned_transcript,
    _classify_legible_net,
    _dedup_read_file_entries,
    _extract_json_action,
    _extract_python_code_block,
    _parse_jev_decision_probability,
    _resolve_fractalpus_native_binary,
    run_blood_s0_gate,
    run_hosted_jev_s1_gut_check,
    run_smartscript_verify,
    tool_edit_file,
    tool_git_diff,
    tool_list_files,
    tool_read_file,
    tool_run_tests,
    tool_write_file,
)
from benchmarks.stage5_pottery_crucible.crucible import (
    _check_git_status_clean_of_ops,
    _consolidate_wave1_to_wave2,
    _distill_pottery_ast_map,
    _read_federation_consent_state,
    evaluate_criteria_and_thresholds,
    render_markdown_receipt,
    run_stage5_crucible,
)
from benchmarks.stage5_pottery_crucible.pottery_repo import (
    WAVE1_PROMPT,
    WAVE2_PROMPT,
    create_pottery_repo,
    run_wave1_oracle,
    run_wave2_oracle,
    verify_zero_hint_purity,
)
from fractalpus.budget.ledger import BudgetLedger, InsufficientBudgetError
from fractalpus.epistemic.gen_crucible.lost_civ_canary import (
    plant_canaries,
    scan_for_canary_leaks,
)
from fractalpus.octopus_bootstrap.day0 import awaken_repo_day0, ensure_ops_git_excluded


def test_seed_repo_zero_hint_purity_and_baseline_tests_pass(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_seed")
    assert verify_zero_hint_purity(repo, (WAVE1_PROMPT, WAVE2_PROMPT)) == []
    res = tool_run_tests(repo)
    assert res["ok"] is True, res["output"]


def test_hidden_oracles_fail_on_unfixed_seed_repo(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_unfixed")
    w1 = run_wave1_oracle(repo)
    w2 = run_wave2_oracle(repo)
    assert w1.total >= 6
    assert w1.failed >= 4
    assert w1.pass_rate < 0.5
    assert w2.total >= 4
    assert w2.passed == 0


def test_sandbox_tools_reject_path_traversal(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_sandbox")
    with pytest.raises(ValueError, match="escapes sandbox"):
        tool_read_file(repo, "../outside.txt")
    with pytest.raises(ValueError, match="escapes sandbox"):
        tool_write_file(repo, "../../evil.py", "x = 1")
    files = tool_list_files(repo)
    assert "pottery_coop/kiln.py" in files
    assert "OK:" in tool_edit_file(repo, "README.md", "pottery_coop", "pottery_coop")


def test_day0_awakening_keeps_git_status_clean_and_consent_unasked(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_day0")
    res = awaken_repo_day0(repo, budget_seconds=3.0)
    ensure_ops_git_excluded(repo)
    assert res.within_budget is True
    ops_leaks, leaked_lines = _check_git_status_clean_of_ops(repo)
    assert ops_leaks == 0, leaked_lines
    assert _read_federation_consent_state(repo) == "unasked"


def test_lost_civ_canary_wipe_isolation(tmp_path: Path) -> None:
    wiped_scratch = tmp_path / "wiped_scratch"
    wiped_scratch.mkdir()
    canaries = plant_canaries(wiped_scratch, run_seed="stage5-test-seed")
    assert len(canaries) >= 1

    clean_successor = tmp_path / "clean_successor"
    clean_successor.mkdir()
    (clean_successor / "hello.py").write_text("print('clean')\n", encoding="utf-8")
    audit = scan_for_canary_leaks(clean_successor, canaries, fail_closed=True)
    assert audit.clean is True
    assert audit.leak_count == 0


def test_budget_ledger_enforces_hard_cap(tmp_path: Path) -> None:
    ledger = BudgetLedger(tmp_path / "budget.db", default_cap_usd=0.60, seed_default_caps=False)
    try:
        ledger.set_cap_usd("stage5_test", 0.60)
        handle = ledger.reserve("test_agent", "stage5_test", 0.40)
        ledger.commit(handle.reservation_id, actual_usd=0.40)
        with pytest.raises(InsufficientBudgetError):
            ledger.reserve("test_agent", "stage5_test", 0.30)
    finally:
        ledger.close()


def test_blood_s0_gate_catches_syntax_error(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_s0")
    mode, ok, issues = run_blood_s0_gate(repo)
    assert mode in ("fractalpus-native", "python_s0_fallback")
    assert ok is True
    assert issues == []

    (repo / "pottery_coop" / "broken.py").write_text("def oops(:\n", encoding="utf-8")
    _, ok2, issues2 = run_blood_s0_gate(repo)
    assert ok2 is False
    assert len(issues2) == 1


def test_offline_crucible_runs_end_to_end_and_sanitizes_report(tmp_path: Path) -> None:
    report = run_stage5_crucible(live=False, budget_usd=0.60, max_turns=2, skip_astra_judge=True)
    assert report["schema_version"] == "stage5_pottery_crucible.v1"
    assert report["total_live_spend_usd"] == 0.0
    assert report["hygiene"]["zero_hint_prompt_clean"] is True
    assert report["hygiene"]["untracked_ops_leaks"] == 0
    assert report["hygiene"]["federation_consent_state"] == "unasked"
    assert report["canary_audit"]["leak_count"] == 0
    assert 0 < report["consolidation"]["arrival_tablet_bytes"] <= MAX_TABLET_BYTES
    assert report["evaluation"]["criteria_total"] == 6
    assert report["evaluation"]["thresholds_total"] == 12

    md = render_markdown_receipt(report)
    assert "Stage 5 Blind Unfamiliar-Mission Crucible Receipt" in md
    assert "C:\\Users\\" not in md
    assert "sk-or-v1-" not in md


def test_cli_offline_verify_writes_report(tmp_path: Path) -> None:
    out_md = tmp_path / "receipt.md"
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root)
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "scripts/run_stage5_pottery_crucible.py",
            "--offline-verify",
            "--json",
            "--report-out",
            str(out_md),
        ],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["live"] is False
    assert out_md.exists()
    assert "C1_zero_hint_organ_discovery" in out_md.read_text(encoding="utf-8")


def test_real_smartscript_file_resolution_and_missing_fail_closed(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_ss")
    missing = run_smartscript_verify(repo, "does-not-exist")
    assert missing["ok"] is False
    assert missing["missing"] is True

    ss_dir = repo / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    (ss_dir / "pottery-domain-verify.json").write_text(
        json.dumps({"name": "pottery-domain-verify", "command": "python -B -m pytest -q"}),
        encoding="utf-8",
    )
    present = run_smartscript_verify(repo, "pottery-domain-verify")
    assert present["ok"] is True
    assert present["missing"] is False
    assert present["cost_usd"] == 0.0


def test_jev_probability_parser_never_fabricates_default() -> None:
    class _DummyDecision:
        def __init__(self, answer):
            self.answer = answer

    assert _parse_jev_decision_probability(_DummyDecision({})) is None
    assert _parse_jev_decision_probability(_DummyDecision({"answers": {"diff_safe": {"noul": 0.87}}})) == 0.87


def test_tool_git_diff_includes_untracked_python_files(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_untracked")
    (repo / "pottery_coop" / "audit.py").write_text("def audit_dispatch_cycle():\n    return {}\n", encoding="utf-8")
    diff = tool_git_diff(repo)
    assert "pottery_coop/audit.py" in diff
    assert "audit_dispatch_cycle" in diff


def test_offline_crucible_arm4_keeps_fractalpus_enabled_and_verifies_pre_wipe_canaries() -> None:
    report = run_stage5_crucible(live=False, budget_usd=0.60, max_turns=2, skip_astra_judge=True)
    assert report["canary_audit"]["pre_wipe_detected"] >= 1
    assert report["canary_audit"]["leak_count"] == 0
    arm4_organs = report["arms"]["Fractalpus_Wave2_Memory_Wiped_Ablation"]["wave2"]["telemetry"]["organs_invoked"]
    assert "day0_awakening" in arm4_organs
    assert report["evaluation"]["criteria"]["C1_zero_hint_organ_discovery"]["passed"] is False


def test_jev_adapter_instructions_schema_and_legible_net_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    ja = pytest.importorskip("scripts.jev_adapter")

    captured: dict[str, object] = {}

    class _FakeDecision:
        status = "ok"
        answer = {"answers": {"diff_wrong": {"noul": 0.72}}}
        cost_usd_est = 1.2e-5

    def _fake_ask_pack(state, questions, **kwargs):
        captured["state"] = state
        captured["questions"] = questions
        return _FakeDecision()

    monkeypatch.setattr(ja, "is_configured", lambda: True)
    monkeypatch.setattr(ja, "ask_pack", _fake_ask_pack)

    res = run_hosted_jev_s1_gut_check("diff --git a/x.py b/x.py\n+x = 1", live=True)
    assert res["invoked"] is True
    assert res["probability"] == 0.72
    assert res["verdict"] == "hold"
    assert res["cost_usd"] == pytest.approx(1.2e-5)
    questions = captured["questions"]
    assert isinstance(questions, list) and len(questions) == 1
    assert questions[0]["id"] == "diff_wrong"
    assert "instructions" in questions[0]
    assert "prompt" not in questions[0]

    assert _classify_legible_net(0.10) == "act"
    assert _classify_legible_net(0.40) == "escalate"
    assert _classify_legible_net(0.65) == "hold"
    assert DEFAULT_MAX_TURNS == 55


def test_resolve_fractalpus_native_binary_falls_back_to_local_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import shutil
    import benchmarks.stage5_pottery_crucible.agent_loop as al

    fake_home = tmp_path / "fake_home"
    bin_name = "fractalpus-native.exe" if os.name == "nt" else "fractalpus-native"
    local_bin = fake_home / ".local" / "bin" / bin_name
    local_bin.parent.mkdir(parents=True, exist_ok=True)
    local_bin.write_bytes(b"fake-native")

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    import fractalpus.native_cutover.dispatcher as disp

    monkeypatch.setattr(disp.NativeHotPathDispatcher, "resolve_verified_unified_binary", lambda self: None)

    resolved = _resolve_fractalpus_native_binary()
    assert resolved == str(local_bin)


def test_ast_derived_wave1_consolidation_tablet_has_signatures_and_no_spoilers(tmp_path: Path) -> None:
    repo = create_pottery_repo(tmp_path / "pottery_ast")
    ast_lines = _distill_pottery_ast_map(repo)
    joined_ast = "\n".join(ast_lines)
    assert "pottery_coop/models.py" in joined_ast
    assert "pottery_coop/kiln.py" in joined_ast
    assert "pottery_coop/ledger.py" in joined_ast
    assert "pottery_coop/routing.py" in joined_ast
    assert "def " in joined_ast

    w1_oracle = run_wave1_oracle(repo)
    tel = ArmTelemetry(arm_name="Fractalpus_Wave1_Cold_Day0", wave="wave1", steps=12)
    cons = _consolidate_wave1_to_wave2(repo, tel, w1_oracle, ["pottery_coop/kiln.py"])
    tablet_path = Path(cons["tablet_path"])
    assert tablet_path.is_file()
    raw = tablet_path.read_bytes()
    assert 0 < len(raw) <= MAX_TABLET_BYTES
    text = raw.decode("utf-8")
    assert "Post-Wave-1 Codebase AST Map" in text
    assert "pottery-domain-verify" in text
    assert "audit_dispatch_cycle" not in text


def test_amnesia_cure_window_dedup_batch_actions_and_membrane(tmp_path: Path) -> None:
    entries = ["TASK_ROOT"] + [f"STEP {i}" for i in range(1, 60)]
    pinned = _build_pinned_transcript(entries)
    assert len(pinned) == len(entries)
    assert pinned[0] == "TASK_ROOT"
    assert pinned[-1] == "STEP 59"

    tx = [
        "TASK_ROOT",
        "STEP 1 ACTION=read_file PATH=pottery_coop/kiln.py\nRESULT:\nold",
        "STEP 2 ACTION=list_files ARGS=[]\nRESULT:\nfiles",
    ]
    _dedup_read_file_entries(tx, "pottery_coop/kiln.py")
    assert len(tx) == 2
    assert all("PATH=pottery_coop/kiln.py" not in e for e in tx)

    batch_resp = (
        'Here is the batch:\n```json\n'
        '{"batch_actions": [{"action": "read_file", "args": {"path": "a.py"}}, {"action": "run_tests", "args": {}}]}'
        "\n```"
    )
    parsed = _extract_json_action(batch_resp)
    assert parsed is not None and len(parsed["batch_actions"]) == 2

    py_code = _extract_python_code_block("```python\ndef f() -> int:\n    return 42\n```")
    assert py_code == "def f() -> int:\n    return 42\n"

    repo = create_pottery_repo(tmp_path / "pottery_membrane")
    (repo / "pottery_coop" / "audit.py").write_text("x = 1\n", encoding="utf-8")
    membrane = _build_context_membrane(repo, "FAILED test_x", 1024)
    assert "pottery_coop/audit.py" in membrane
    assert "loaded (1024B)" in membrane
    assert "FAILED test_x" in membrane

