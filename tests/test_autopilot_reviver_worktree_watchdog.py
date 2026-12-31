"""Behavioral resilience tests for RestartReviver and DiskWorktreeWatchdog (WR-2, #6178)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.autopilot.disk_worktree_watchdog import DiskWorktreeWatchdog
from fractalpus.autopilot.restart_reviver import UrgentInboxStore


def test_urgent_inbox_skips_schema_invalid_pending_records_keeps_valid_siblings(
    tmp_path: Path,
) -> None:
    store = UrgentInboxStore(tmp_path / ".ops")
    valid_a = {
        "message_id": "msg-valid-a",
        "recipient_cid": "cid-parent-1",
        "message": "First valid message",
        "attempts": 0,
    }
    valid_b = {
        "message_id": "msg-valid-b",
        "recipient_cid": "cid-parent-1",
        "message": "Second valid message",
        "attempts": 2,
    }
    mixed = [
        valid_a,
        "not-a-mapping",
        {"message_id": "missing-fields"},
        {"message_id": "", "recipient_cid": "cid-parent-1", "message": "empty id"},
        {"message_id": "bad-attempts-str", "recipient_cid": "cid", "message": "m", "attempts": "nope"},
        {"message_id": "bad-attempts-bool", "recipient_cid": "cid", "message": "m", "attempts": True},
        {"message_id": "bad-attempts-neg", "recipient_cid": "cid", "message": "m", "attempts": -1},
        valid_b,
    ]
    store.pending_path.write_text(json.dumps(mixed), encoding="utf-8")

    drained = store.drain_pending()
    assert [m.message_id for m in drained] == ["msg-valid-a", "msg-valid-b"]
    assert drained[1].attempts == 2


def test_urgent_inbox_acked_jsonl_tolerates_corrupt_and_invalid_lines(tmp_path: Path) -> None:
    store = UrgentInboxStore(tmp_path / ".ops")
    valid_acked = {
        "message_id": "msg-acked-1",
        "recipient_cid": "cid-parent-1",
        "message": "Already delivered",
        "idempotency_key": "idem-keep-me",
        "attempts": 0,
    }
    lines = [
        "{truncated json",
        json.dumps({"message_id": "incomplete-schema", "idempotency_key": "idem-bad"}),
        json.dumps("scalar-not-object"),
        json.dumps(valid_acked),
    ]
    store.acked_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Enqueuing with the valid acked idempotency key must deduplicate against it.
    deduped = store.enqueue(
        "cid-parent-1",
        "Already delivered retry",
        idempotency_key="idem-keep-me",
    )
    assert deduped.message_id == "msg-acked-1"
    assert store.drain_pending() == []


def test_urgent_inbox_quarantines_corrupt_pending_json_and_recovers(tmp_path: Path) -> None:
    store = UrgentInboxStore(tmp_path / ".ops")
    store.pending_path.write_bytes(b'[{"message_id":"cut\x00off')

    assert store.drain_pending() == []
    backups = list(store.inbox_dir.glob("pending.json.corrupt.*.bak"))
    assert len(backups) == 1
    assert json.loads(store.pending_path.read_text(encoding="utf-8")) == []

    # Queue remains writable after quarantine.
    msg = store.enqueue("cid-parent-1", "Fresh after repair")
    assert [m.message_id for m in store.drain_pending()] == [msg.message_id]


def test_watchdog_run_git_timeout_fails_closed(tmp_path: Path) -> None:
    watchdog = DiskWorktreeWatchdog(tmp_path)
    with patch(
        "fractalpus.autopilot.disk_worktree_watchdog.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["git", "status"], timeout=1.0),
    ):
        proc = watchdog._run_git(["status", "--porcelain"], timeout=1.0)
        assert proc.returncode == 124
        assert "timed out" in proc.stderr.lower()
        assert watchdog._classify_worktree_dirty(tmp_path) == "dirty"
        assert watchdog._is_commit_merged("deadbeef", "HEAD") is False
        assert watchdog.list_worktrees() == []


def test_watchdog_run_git_oserror_fails_closed(tmp_path: Path) -> None:
    watchdog = DiskWorktreeWatchdog(tmp_path)
    with patch(
        "fractalpus.autopilot.disk_worktree_watchdog.subprocess.run",
        side_effect=OSError("git executable not found"),
    ):
        proc = watchdog._run_git(["worktree", "list", "--porcelain"])
        assert proc.returncode == 127
        assert "git execution failed" in proc.stderr.lower()
        assert watchdog._classify_worktree_dirty(tmp_path) == "dirty"
        assert watchdog.list_worktrees() == []


def test_watchdog_check_disk_headroom_oserror_fails_closed_critical(tmp_path: Path) -> None:
    watchdog = DiskWorktreeWatchdog(tmp_path)
    with patch(
        "fractalpus.autopilot.disk_worktree_watchdog.shutil.disk_usage",
        side_effect=OSError("volume offline"),
    ):
        snapshot = watchdog.check_disk_headroom()
        assert snapshot.status == "critical"
        assert snapshot.free_gb == 0.0
        assert snapshot.used_percent == 100.0
