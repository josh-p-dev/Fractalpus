"""Behavioral tests for the autonomous stall forensics engine (AT-1 #8074)."""
from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

from fractalpus.supervisor.stall import evaluate_and_rescue_stalled_daemon
from fractalpus.supervisor.stall_forensics_engine import (
    CATEGORY_BUS_LANE,
    CATEGORY_DEAD_WORKER,
    CATEGORY_PR_BLOCKER,
    CATEGORY_SUBPROCESS_LOCK,
    SEVERITY_CRITICAL,
    diagnose_dead_workers,
    diagnose_hung_locks,
    diagnose_pr_blockers,
    diagnose_stalled_lanes,
    diagnose_stalls,
    synthesize_recovery_actions,
    write_forensic_receipt,
)


def test_diagnose_stalled_lanes_idle_subtree_and_healthy() -> None:
    now = 10_000.0
    lanes = [
        {
            "slot": "l2_idle",
            "conversation_id": "cid-idle",
            "conv_state": "IDLE",
            "busy": False,
            "last_progress_ts": now - 400.0,
            "last_heartbeat_ts": now - 250.0,
        },
        {
            "slot": "l2_subtree",
            "conversation_id": "cid-sub",
            "conv_state": "IDLE",
            "children_busy": True,
            "last_subtree_progress_ts": now - 350.0,
        },
        {
            "slot": "l2_healthy",
            "conversation_id": "cid-ok",
            "conv_state": "RUNNING",
            "busy": True,
            "last_progress_ts": now - 5.0,
            "last_heartbeat_ts": now - 2.0,
        },
    ]
    findings = diagnose_stalled_lanes(lanes, now_ts=now, idle_threshold_s=180.0, subtree_threshold_s=180.0)
    kinds = {(f.target, f.kind) for f in findings}
    assert ("l2_idle", "lane_idle_stall") in kinds
    assert ("l2_idle", "stale_heartbeat") in kinds
    assert ("l2_subtree", "subtree_zero_progress") in kinds
    assert all(f.target != "l2_healthy" for f in findings)
    assert all(f.category == CATEGORY_BUS_LANE for f in findings)


def test_diagnose_hung_locks_dead_vs_alive_pid() -> None:
    now = 20_000.0
    locks = [
        {
            "lock_path": "autopilot.pid",
            "pid": 99999,
            "pid_alive": False,
            "acquired_ts": now - 60.0,
        },
        {
            "lock_path": "supervisor.pid",
            "pid": 1234,
            "pid_alive": True,
            "acquired_ts": now - 600.0,
            "worktree_path": "/repo/protected",
        },
        {
            "lock_path": "fresh.pid",
            "pid": 5678,
            "pid_alive": True,
            "acquired_ts": now - 10.0,
        },
    ]
    findings = diagnose_hung_locks(
        locks,
        now_ts=now,
        stale_lock_s=300.0,
        protected_worktrees=["/repo/protected"],
    )
    by_target = {f.target: f for f in findings}
    assert by_target["autopilot.pid"].kind == "dead_pid_lock"
    assert by_target["autopilot.pid"].severity == SEVERITY_CRITICAL
    assert by_target["autopilot.pid"].observed_facts["pid_alive"] is False
    assert by_target["supervisor.pid"].kind == "stale_pid_lock"
    assert by_target["supervisor.pid"].observed_facts["protected_worktree"] is True
    assert "fresh.pid" not in by_target
    assert all(f.category == CATEGORY_SUBPROCESS_LOCK for f in findings)


def test_diagnose_dead_workers_and_exhausted_budget() -> None:
    now = 30_000.0
    workers = [
        {
            "slot": "l3_dead",
            "conversation_id": "cid-dead",
            "pid": 4242,
            "pid_alive": False,
            "restarts_used": 3,
            "restart_budget": 3,
            "last_transcript_ts": now - 900.0,
        }
    ]
    findings = diagnose_dead_workers(workers, now_ts=now, transcript_stale_s=300.0)
    kinds = {f.kind for f in findings}
    assert "worker_pid_dead" in kinds
    assert "restart_budget_exhausted" in kinds
    assert "transcript_inactive" in kinds
    assert all(f.category == CATEGORY_DEAD_WORKER for f in findings)


def test_diagnose_pr_blockers_ci_conflict_and_dependents() -> None:
    now = 200_000.0
    prs = [
        {
            "number": 8100,
            "ci_status": "failure",
            "mergeable_state": "dirty",
            "dependent_prs": [8101, 8102],
            "last_review_ts": now - 100_000.0,
        }
    ]
    findings = diagnose_pr_blockers(prs, now_ts=now, stale_review_s=86_400.0)
    kinds = {f.kind for f in findings}
    assert "pr_ci_failing" in kinds
    assert "pr_merge_conflict" in kinds
    assert "pr_stale_review" in kinds
    ci_finding = next(f for f in findings if f.kind == "pr_ci_failing")
    assert ci_finding.severity == SEVERITY_CRITICAL
    assert ci_finding.observed_facts["dependent_pr_count"] == 2
    assert all(f.category == CATEGORY_PR_BLOCKER for f in findings)


def test_recovery_actions_deterministic_and_non_destructive() -> None:
    now = 50_000.0
    report = diagnose_stalls(
        lanes=[{"slot": "l2_a", "conv_state": "IDLE", "last_progress_ts": now - 500.0}],
        locks=[{"lock_path": "dead.lock", "pid": 111, "pid_alive": False}],
        pull_requests=[{"number": 9001, "ci_status": "failure", "dependent_prs": [9002]}],
        now_ts=now,
    )
    actions = synthesize_recovery_actions(report.findings)
    assert len(actions) == len(report.findings)
    # Sorted by ascending priority (0 = critical first).
    priorities = [a.priority for a in actions]
    assert priorities == sorted(priorities)
    for action in actions:
        assert action.non_destructive is True
        hint_low = action.command_hint.lower()
        assert "rm -rf" not in hint_low
        assert "force-push" not in hint_low
        assert "--force" not in hint_low


def test_write_forensic_receipt_atomic_round_trip(tmp_path: Path) -> None:
    report = diagnose_stalls(
        locks=[{"lock_path": "worker.lock", "pid": 777, "pid_alive": False}],
        now_ts=60_000.0,
    )
    receipt_path = tmp_path / "forensics" / "receipt.json"
    written = write_forensic_receipt(report, receipt_path)
    assert written == receipt_path
    loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert loaded["report_id"] == report.report_id
    assert loaded["observed_counts"][CATEGORY_SUBPROCESS_LOCK] == 1
    assert len(loaded["recovery_actions"]) == 1


def test_runtime_integration_with_evaluate_and_rescue_stalled_daemon(tmp_path: Path) -> None:
    audit_log = tmp_path / "rescue_audit.jsonl"
    inspector = SimpleNamespace(
        is_alive=lambda pid: False,
        inspect=lambda pid: SimpleNamespace(alive=False, pid=pid, cmdline="", create_time=0.0),
        terminate=lambda pid: True,
    )
    result = evaluate_and_rescue_stalled_daemon(
        "l3_test",
        "cid-test-8074",
        daemon_name="test-watchdog",
        audit_log=audit_log,
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=500.0,
        stall_seconds=180.0,
        target_pid=999999,
        inspector=inspector,
    )
    assert result["stalled"] is True
    assert "forensics" in result
    forensics = result["forensics"]
    assert forensics["report_id"].startswith("forensics-")
    assert forensics["observed_counts"][CATEGORY_BUS_LANE] >= 1
    assert forensics["observed_counts"][CATEGORY_DEAD_WORKER] >= 1
    assert len(forensics["recovery_actions"]) >= 1


def test_malformed_empty_and_non_finite_inputs_safe() -> None:
    report = diagnose_stalls(
        lanes=[
            {"slot": "bad_nan", "conv_state": "IDLE", "last_progress_ts": math.nan},
            {"slot": "bad_inf", "conv_state": "IDLE", "last_progress_ts": math.inf},
            {"slot": "bad_neg", "conv_state": "IDLE", "last_progress_ts": -5.0},
            {},
        ],
        locks=[{"lock_path": "weird.lock", "pid": True, "acquired_ts": "not-a-number"}],
        workers=[{"slot": "weird_worker", "pid": False, "last_transcript_ts": math.nan}],
        pull_requests=[{"number": 1, "ci_status": None, "last_review_ts": math.inf}],
        now_ts=math.nan,
    )
    assert report.report_id.startswith("forensics-")
    assert isinstance(report.summary, str)
    assert report.findings == []
    assert report.recovery_actions == []
