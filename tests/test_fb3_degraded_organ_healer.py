"""Behavioral and adversarial tests for FB-3 degraded-organ self-triage healer."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.autopilot.degraded_organ_healer import (
    DegradedOrganFinding,
    run_degraded_organ_recovery,
    summarize_recovery_receipts,
)
from fractalpus.vitals.live_reality_census import (
    format_census_report,
    run_live_reality_census,
)


def _assert_valid_utc_iso(timestamp: str) -> None:
    parsed = datetime.fromisoformat(timestamp)
    assert parsed.tzinfo is not None


def test_stale_lockfile_reclaimed_and_probe_passes(tmp_path: Path) -> None:
    lock_path = tmp_path / ".ops" / "worker.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(json.dumps({"pid": 999999999}), encoding="utf-8")

    finding = DegradedOrganFinding(
        organ_id="autopilot_lock",
        check_id="stale_lock_check",
        status="fail",
        severity="high",
        fault_kind="stale_lockfile",
        detail="stale lock left behind",
        target_path=str(lock_path.relative_to(tmp_path)),
    )
    receipts = run_degraded_organ_recovery([finding], repo_root=tmp_path)
    assert len(receipts) == 1
    r = receipts[0]
    assert r.allowlisted is True
    assert r.action_executed is True
    assert r.probe_passed is True
    assert r.healed is True
    assert r.escalated is False
    assert not lock_path.exists()
    _assert_valid_utc_iso(r.timestamp_utc)


def test_expired_cache_cleared_and_probe_passes(tmp_path: Path) -> None:
    cache_path = tmp_path / ".ops" / "cache" / "stale.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text('{"expired": true}', encoding="utf-8")

    finding = DegradedOrganFinding(
        organ_id="metrics_cache",
        check_id="cache_expiry",
        status="warn",
        severity="medium",
        fault_kind="expired_cache",
        detail="cache TTL exceeded",
        target_path=str(cache_path.relative_to(tmp_path)),
    )
    receipts = run_degraded_organ_recovery([finding], repo_root=tmp_path)
    assert len(receipts) == 1
    r = receipts[0]
    assert r.allowlisted is True
    assert r.action_executed is True
    assert r.probe_passed is True
    assert r.healed is True
    assert r.escalated is False
    assert not cache_path.exists()
    _assert_valid_utc_iso(r.timestamp_utc)


def test_module_import_error_reimport_succeeds(tmp_path: Path) -> None:
    finding = DegradedOrganFinding(
        organ_id="daemon_lock_healer",
        check_id="zero_unresolved_module_not_found",
        status="fail",
        severity="high",
        fault_kind="module_import_error",
        detail="transient import cache miss",
        metadata={"module_name": "fractalpus.autopilot.daemon_lock_healer"},
    )
    receipts = run_degraded_organ_recovery([finding], repo_root=tmp_path)
    assert len(receipts) == 1
    r = receipts[0]
    assert r.allowlisted is True
    assert r.action_executed is True
    assert r.probe_passed is True
    assert r.healed is True
    assert r.escalated is False
    _assert_valid_utc_iso(r.timestamp_utc)


def test_post_recovery_probe_failure_fails_closed(tmp_path: Path) -> None:
    cache_path = tmp_path / ".ops" / "cache" / "sticky.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text('{"sticky": true}', encoding="utf-8")

    finding = DegradedOrganFinding(
        organ_id="sticky_cache",
        check_id="cache_expiry",
        status="fail",
        severity="high",
        fault_kind="expired_cache",
        detail="cache keeps coming back",
        target_path=str(cache_path.relative_to(tmp_path)),
    )

    def _always_failing_probe(_finding: DegradedOrganFinding, _root: Path) -> bool:
        return False

    receipts = run_degraded_organ_recovery(
        [finding],
        repo_root=tmp_path,
        probes={"sticky_cache": _always_failing_probe},
    )
    r = receipts[0]
    assert r.allowlisted is True
    assert r.action_executed is True
    assert r.probe_passed is False
    assert r.healed is False
    assert r.escalated is True
    assert "post_recovery_probe_failed" in r.reason


def test_post_recovery_probe_exception_fails_closed(tmp_path: Path) -> None:
    cache_path = tmp_path / ".ops" / "cache" / "exploding.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text("{}", encoding="utf-8")

    finding = DegradedOrganFinding(
        organ_id="exploding_cache",
        check_id="cache_expiry",
        status="fail",
        severity="high",
        fault_kind="expired_cache",
        detail="probe crashes",
        target_path=str(cache_path.relative_to(tmp_path)),
    )

    def _raising_probe(_finding: DegradedOrganFinding, _root: Path) -> bool:
        raise RuntimeError("probe boom")

    receipts = run_degraded_organ_recovery(
        [finding],
        repo_root=tmp_path,
        probes={"exploding_cache": _raising_probe},
    )
    r = receipts[0]
    assert r.action_executed is True
    assert r.probe_passed is False
    assert r.healed is False
    assert r.escalated is True
    assert "probe_error:RuntimeError" in r.reason


@pytest.mark.parametrize(
    "fault_kind",
    ["unknown", "external_spend", "external_service", "production_db", "arbitrary_shell"],
)
def test_non_allowlisted_fault_kinds_never_execute_even_with_override(
    tmp_path: Path,
    fault_kind: str,
) -> None:
    executed: list[str] = []

    def _unsafe_playbook(finding: DegradedOrganFinding, _root: Path) -> tuple[bool, str]:
        executed.append(finding.fault_kind)
        return (True, "should_never_run")

    finding = DegradedOrganFinding(
        organ_id=f"organ_{fault_kind}",
        check_id="safety_check",
        status="fail",
        severity="critical",
        fault_kind=fault_kind,
        detail="blocked fault",
    )
    receipts = run_degraded_organ_recovery(
        [finding],
        repo_root=tmp_path,
        playbooks={fault_kind: _unsafe_playbook},
    )
    r = receipts[0]
    assert executed == []
    assert r.allowlisted is False
    assert r.action_executed is False
    assert r.probe_passed is False
    assert r.healed is False
    assert r.escalated is True


def test_auto_execute_false_records_triage_without_side_effects(tmp_path: Path) -> None:
    cache_path = tmp_path / ".ops" / "cache" / "keep.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text('{"keep": true}', encoding="utf-8")

    finding = DegradedOrganFinding(
        organ_id="metrics_cache",
        check_id="cache_expiry",
        status="warn",
        severity="medium",
        fault_kind="expired_cache",
        detail="triage only",
        target_path=str(cache_path.relative_to(tmp_path)),
    )
    receipts = run_degraded_organ_recovery(
        [finding],
        repo_root=tmp_path,
        auto_execute=False,
    )
    r = receipts[0]
    assert cache_path.exists()
    assert r.allowlisted is True
    assert r.action_executed is False
    assert r.probe_passed is False
    assert r.healed is False
    assert r.escalated is True


def test_path_escape_outside_repo_root_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.lock"
    outside.write_text(json.dumps({"pid": 999999999}), encoding="utf-8")

    finding = DegradedOrganFinding(
        organ_id="escape_lock",
        check_id="stale_lock_check",
        status="fail",
        severity="high",
        fault_kind="stale_lockfile",
        detail="attempt path traversal",
        target_path="../outside.lock",
    )
    receipts = run_degraded_organ_recovery([finding], repo_root=repo)
    r = receipts[0]
    assert outside.exists()
    assert r.healed is False
    assert r.escalated is True
    assert "path_escape_outside_repo_root" in r.reason


def test_symlink_escape_target_fails_closed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside_cache.json"
    outside.write_text('{"secret": true}', encoding="utf-8")
    link = repo / "link_cache.json"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("symlinks not permitted on this OS configuration")

    finding = DegradedOrganFinding(
        organ_id="symlink_cache",
        check_id="cache_expiry",
        status="fail",
        severity="high",
        fault_kind="expired_cache",
        detail="attempt symlink escape",
        target_path="link_cache.json",
    )
    receipts = run_degraded_organ_recovery([finding], repo_root=repo)
    r = receipts[0]
    assert outside.exists()
    assert link.is_symlink()
    assert r.healed is False
    assert r.escalated is True
    assert "symlink_target_denied" in r.reason


def test_live_reality_census_surfaces_degraded_organ_recovery(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "autopilot_daemon.json").write_text(json.dumps({"tick_count": 0}), encoding="utf-8")

    report = run_live_reality_census(tmp_path)
    assert report["overall_ok"] is False
    assert "degraded_organ_recovery" in report
    recovery = report["degraded_organ_recovery"]
    assert recovery["total"] >= 1
    assert recovery["escalated"] >= 1
    assert recovery["actions_executed"] == 0
    assert recovery["healed"] == 0

    rendered = format_census_report(report)
    assert "[RECOVERY" in rendered

    summary = summarize_recovery_receipts([])
    assert summary["total"] == 0
    assert summary["healed"] == 0
