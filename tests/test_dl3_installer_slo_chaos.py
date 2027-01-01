"""Tests for the 3-OS installer & upgrade fault-injection SLO chaos suite (#8579)."""

from __future__ import annotations

import json
import time
from argparse import Namespace
from pathlib import Path

from fractalpus.cli import main as cli_main
from fractalpus.commands import get_command_spec
from fractalpus.commands.installer_slo_chaos_cmd import cmd_installer_slo_chaos
from fractalpus.onboarding.installer_slo_chaos_suite import (
    DEFAULT_INSTALL_SLO_BUDGET_MS,
    DEFAULT_ROLLBACK_SLO_MS,
    SCENARIO_NAMES,
    run_installer_slo_chaos_suite,
)


def test_installer_slo_chaos_suite_happy_path(tmp_path: Path) -> None:
    report = run_installer_slo_chaos_suite(tmp_path)

    assert report["all_passed"] is True
    assert report["failure_reasons"] == []
    assert report["scenarios_passed"] == 4
    assert report["scenarios_total"] == 4
    assert report["rollback_slo_ms"] == DEFAULT_ROLLBACK_SLO_MS
    assert report["install_slo_budget_ms"] == DEFAULT_INSTALL_SLO_BUDGET_MS
    assert report["rollback_ms"] < 200.0
    assert report["install_slo_ms"] < DEFAULT_INSTALL_SLO_BUDGET_MS

    names = tuple(item["name"] for item in report["scenarios"])
    assert names == SCENARIO_NAMES
    for item in report["scenarios"]:
        assert item["passed"] is True
        assert item["elapsed_ms"] >= 0.0
        assert item["detail"]

    by_name = {item["name"]: item for item in report["scenarios"]}
    assert by_name["truncated_archive"]["metrics"]["tar_gz_rejected"] is True
    assert by_name["truncated_archive"]["metrics"]["zip_rejected"] is True
    assert by_name["truncated_archive"]["metrics"]["active_slot_intact"] is True
    assert by_name["mid_swap_crash_rollback"]["metrics"]["within_slo"] is True
    assert by_name["mid_swap_crash_rollback"]["metrics"]["active_slot_intact"] is True
    assert by_name["readonly_target_dir"]["metrics"]["write_refused"] is True
    assert by_name["readonly_target_dir"]["metrics"]["active_slot_intact"] is True
    assert by_name["stale_shim_shadowing"]["metrics"]["shadow_detected"] is True
    assert by_name["stale_shim_shadowing"]["metrics"]["remediated"] is True
    assert by_name["stale_shim_shadowing"]["metrics"]["cli_healthy"] is True


def test_broken_rollback_fails_closed(tmp_path: Path) -> None:
    def broken_rollback(active_dir: Path, _backup_dir: Path) -> None:
        # Leave corrupted partial state instead of restoring N-1 backup.
        (active_dir / "version.txt").write_text("CORRUPTED\n", encoding="utf-8")

    report = run_installer_slo_chaos_suite(tmp_path, rollback_hook=broken_rollback)

    assert report["all_passed"] is False
    by_name = {item["name"]: item for item in report["scenarios"]}
    s2 = by_name["mid_swap_crash_rollback"]
    assert s2["passed"] is False
    assert s2["metrics"]["active_slot_intact"] is False
    assert "mismatch" in s2["reason"].lower() or "corrupted" in s2["reason"].lower()
    assert any("mid_swap_crash_rollback" in reason for reason in report["failure_reasons"])


def test_slow_rollback_exceeds_slo_and_fails(tmp_path: Path) -> None:
    def slow_rollback(active_dir: Path, backup_dir: Path) -> None:
        time.sleep(0.08)
        for child in list(active_dir.iterdir()):
            if child.is_file():
                child.unlink()
        for src in backup_dir.iterdir():
            if src.is_file():
                (active_dir / src.name).write_bytes(src.read_bytes())

    report = run_installer_slo_chaos_suite(
        tmp_path,
        rollback_slo_ms=20.0,
        rollback_hook=slow_rollback,
    )

    assert report["all_passed"] is False
    by_name = {item["name"]: item for item in report["scenarios"]}
    s2 = by_name["mid_swap_crash_rollback"]
    assert s2["passed"] is False
    assert s2["metrics"]["within_slo"] is False
    assert s2["metrics"]["rollback_ms"] >= 20.0
    assert "rollback_slo_ms" in s2["reason"]


def test_raising_rollback_fails_with_diagnostic_reason(tmp_path: Path) -> None:
    def crashing_rollback(_active_dir: Path, _backup_dir: Path) -> None:
        raise OSError("disk full during rollback")

    report = run_installer_slo_chaos_suite(tmp_path, rollback_hook=crashing_rollback)

    assert report["all_passed"] is False
    by_name = {item["name"]: item for item in report["scenarios"]}
    s2 = by_name["mid_swap_crash_rollback"]
    assert s2["passed"] is False
    assert "disk full during rollback" in s2["reason"]


def test_cli_live_entrypoint_json_pass_and_budget_fail(tmp_path: Path, capsys) -> None:
    spec = get_command_spec("installer-slo-chaos")
    assert spec is not None
    assert spec.name == "installer-slo-chaos"

    rc_pass = cli_main(
        ["installer-slo-chaos", "run", "--root", str(tmp_path / "pass_run"), "--json"]
    )
    assert rc_pass == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["all_passed"] is True
    assert payload["scenarios_passed"] == 4
    assert payload["rollback_ms"] < 200.0

    rc_fail = cli_main(
        [
            "installer-slo-chaos",
            "run",
            "--root",
            str(tmp_path / "fail_run"),
            "--install-slo-budget-ms",
            "0.001",
            "--json",
        ]
    )
    assert rc_fail == 1
    captured_fail = capsys.readouterr()
    payload_fail = json.loads(captured_fail.out)
    assert payload_fail["all_passed"] is False
    assert any("install_slo_ms" in reason for reason in payload_fail["failure_reasons"])


def test_cmd_unknown_action_returns_2(capsys) -> None:
    rc = cmd_installer_slo_chaos(
        Namespace(installer_slo_chaos_action="bogus", json_output=True)
    )
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["all_passed"] is False
