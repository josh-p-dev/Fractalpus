"""High-signal behavioral tests for fractalpus.arena_v2.bus_chaos_suite."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.arena_v2.bus_chaos_suite import (
    SCENARIO_IDS,
    BusChaosSuite,
    verify_report_chain,
)


def test_run_all_six_chaos_scenarios_recover_cleanly(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(tmp_path / "chaos_pass")

    assert report.passed is True
    assert report.total_scenarios == 6
    assert report.recovered_count == 6
    assert report.failed_count == 0
    assert report.total_recovery_ms >= 0.0
    assert verify_report_chain(report) is True

    by_id = {r.scenario_id: r for r in report.receipts}
    assert set(SCENARIO_IDS).issubset(by_id)

    # 1. HTTP 429 loopback backoff
    r429 = by_id["http_429_rate_limit_backoff"]
    assert r429.recovered is True
    assert r429.details["status"] == 200
    assert r429.details["attempts"] == 3
    assert len(r429.details["backoff_delays_s"]) == 2
    assert "zero_silent_data_loss" in r429.invariants_preserved

    # 2. HTTP 404 orphan marking & sibling preservation
    r404 = by_id["http_404_missing_conversation_or_pr"]
    assert r404.recovered is True
    assert r404.details["http_status"] == 404
    assert r404.details["attempts"] == 1
    assert r404.details["classified_404"] is True
    assert "no_infinite_retry_loop" in r404.invariants_preserved

    # 3. Corrupt shift cards + stale lock recovery
    rcorrupt = by_id["corrupt_shift_card_and_manifest"]
    assert rcorrupt.recovered is True
    assert rcorrupt.details["stale_lock_broken"] is True
    assert len(rcorrupt.details["quarantined_cards"]) == 3
    assert rcorrupt.details["preserved_ids"] == ["shift-valid-001"]

    # 4. Stalled stream & exact child PID reap
    rstall = by_id["stalled_stream_and_zombie_process"]
    assert rstall.recovered is True
    assert rstall.details["stall_detected"] is True
    assert rstall.details["reaped_cleanly"] is True
    assert rstall.details["child_pid"] != rstall.details["parent_pid"]
    assert "zero_collateral_process_kills" in rstall.invariants_preserved

    # 5. Disk pressure fail-closed guard
    rdisk = by_id["disk_pressure_fail_closed"]
    assert rdisk.recovered is True
    assert rdisk.details["guard_blocked"] is True
    assert rdisk.details["partial_write_prevented"] is True

    # 6. Merge-Train conflict isolation & clean main
    rmerge = by_id["merge_train_conflict_and_partial_failure"]
    assert rmerge.recovered is True
    assert rmerge.details["merged_branches"] == ["feat/green-disjoint"]
    assert rmerge.details["quarantined_branches"] == ["feat/conflict-branch"]
    assert rmerge.details["clean_index"] is True
    assert rmerge.details["main_intact"] is True


def test_negative_control_reports_unrecovered_when_recovery_disabled(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(tmp_path / "chaos_neg", enable_recovery=False)

    assert report.passed is False
    assert report.recovered_count == 0
    assert report.failed_count == len(SCENARIO_IDS)
    assert all(r.recovered is False for r in report.receipts)
    # Even failed reports must maintain cryptographic chain integrity
    assert verify_report_chain(report) is True


def test_report_chain_detects_tampering(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    report = suite.run_all(
        tmp_path / "chaos_tamper",
        scenarios=["http_429_rate_limit_backoff", "disk_pressure_fail_closed"],
    )
    payload = report.to_dict()
    assert verify_report_chain(payload) is True

    # Tamper with a receipt field
    tampered_receipt = copy.deepcopy(payload)
    tampered_receipt["receipts"][0]["recovered"] = False
    assert verify_report_chain(tampered_receipt) is False

    # Tamper with the chain hash
    tampered_chain = copy.deepcopy(payload)
    tampered_chain["chain_sha256"] = "0" * 64
    assert verify_report_chain(tampered_chain) is False


def test_unknown_scenario_raises_value_error(tmp_path: Path) -> None:
    suite = BusChaosSuite()
    with pytest.raises(ValueError, match="Unknown chaos scenario"):
        suite.run_all(tmp_path / "chaos_bad", scenarios=["nonexistent_scenario"])


def test_cli_json_entrypoint(tmp_path: Path) -> None:
    sandbox = tmp_path / "cli_sandbox"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.arena_v2.bus_chaos_suite",
            "--sandbox",
            str(sandbox),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["passed"] is True
    assert data["total_scenarios"] == 6
    assert verify_report_chain(data) is True
