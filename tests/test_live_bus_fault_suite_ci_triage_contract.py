"""Honest Chaos Contract tests for live_bus_fault_suite CI triage scenario."""

from __future__ import annotations

from pathlib import Path

from fractalpus.chaos.live_bus_fault_suite import (
    BusChaosSuite,
    _run_simulated_ci_failure_auto_triage,
    _validate_bus_launch_argv,
    verify_report_chain,
)


def test_chaos_ci_triage_validates_real_bus_parser_and_jev_schema(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(
        tmp_path / "chaos_ci_triage",
        scenarios=("simulated_ci_failure_auto_triage",),
        enable_recovery=True,
    )

    assert report.passed is True
    assert verify_report_chain(report) is True
    assert len(report.receipts) == 1
    receipt = report.receipts[0]
    assert receipt.recovered is True
    assert receipt.details["argv_parser_valid"] is True
    assert receipt.details["jev_criteria_valid"] is True
    assert receipt.details["jev_answer_consumed"] is True
    assert receipt.details["parser_errors"] == []
    assert "bus_launch_argv_parser_validated" in receipt.invariants_preserved
    assert "jev_choice_criteria_and_answer_verified" in receipt.invariants_preserved
    parsed = receipt.details["parsed_launch"]
    assert isinstance(parsed, dict)
    assert parsed["cmd"] == "launch-sniper"
    assert parsed["sniper"] is True
    assert parsed["sniper_files"] == ["tests/test_bus_io.py"]


def test_validate_bus_launch_argv_rejects_obsolete_invalid_flags(tmp_path: Path) -> None:
    obsolete_cmd = [
        "fractalpus",
        "bus",
        "launch-sniper",
        "--role",
        "ci-triage-sniper",
        "--prompt",
        "legacy invalid flag",
        "--worktree",
        str(tmp_path),
    ]
    rc, parsed, err = _validate_bus_launch_argv(obsolete_cmd)
    assert rc == 2
    assert parsed == {}
    assert err


def test_chaos_ci_triage_negative_control_fails_when_recovery_disabled(tmp_path: Path) -> None:
    receipt = _run_simulated_ci_failure_auto_triage(
        tmp_path / "chaos_neg", enable_recovery=False
    )
    assert receipt.recovered is False


def test_chaos_ci_triage_does_not_contaminate_inherited_ops_dir(
    tmp_path: Path, monkeypatch
) -> None:
    external_ops = tmp_path / "external_live_ops"
    external_ops.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(external_ops))

    receipt = _run_simulated_ci_failure_auto_triage(
        tmp_path / "chaos_isolated", enable_recovery=True
    )
    assert receipt.recovered is True
    assert list(external_ops.iterdir()) == []

