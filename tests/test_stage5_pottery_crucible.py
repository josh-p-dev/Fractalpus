"""Behavioral unit & offline integration tests for Stage 5 Pottery Crucible (#2722)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks.stage5_pottery_crucible.agent_loop import (
    MAX_TABLET_BYTES,
    _parse_jev_decision_probability,
    run_blood_s0_gate,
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
        capture_output=True,
        text=True,
        timeout=90,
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

