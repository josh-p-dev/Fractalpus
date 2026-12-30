"""Tests for p48 atomic doctor self-repair engine and handlers."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.doctor_repair.cards_leases import scan_and_repair_cards_and_leases
from fractalpus.doctor_repair.engine import run_self_repair
from fractalpus.doctor_repair.pid_locks import is_pid_alive, scan_and_repair_pid_locks

_DEAD_PID = 99999999


def _write_json(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_is_pid_alive_strict_numeric_checks() -> None:
    assert is_pid_alive(os.getpid()) is True
    assert is_pid_alive(False) is False
    assert is_pid_alive(-1) is False
    assert is_pid_alive(0) is False
    assert is_pid_alive(_DEAD_PID) is False


def test_stale_and_torn_pid_lockfiles_reclaimed_atomically(tmp_path: Path) -> None:
    plain_pid = _write_text(tmp_path / ".ops" / "autopilot.pid", str(_DEAD_PID))
    json_lock = _write_json(
        tmp_path / ".ops" / "daemon.lock.json",
        {"pid": _DEAD_PID, "name": "daemon"},
    )
    dir_lock = _write_json(
        tmp_path / ".ops" / "locks" / "worker.json",
        {"owner_pid": _DEAD_PID},
    )
    torn_lock = _write_text(tmp_path / ".ops" / "locks" / "torn.lock.json", '{"pid": ')

    findings, repairs, skips = scan_and_repair_pid_locks(tmp_path, dry_run=False)

    assert not plain_pid.exists()
    assert not json_lock.exists()
    assert not dir_lock.exists()
    assert not torn_lock.exists()
    assert len(findings) >= 4
    assert len(repairs) >= 4
    assert skips == []

    by_name = {Path(r.path).name: r for r in repairs}
    for name in ("autopilot.pid", "daemon.lock.json", "worker.json", "torn.lock.json"):
        action = by_name[name]
        assert action.applied is True
        assert action.metadata.get("reclaimed_atomically") is True

    assert by_name["torn.lock.json"].metadata.get("was_torn_json") is True
    assert by_name["autopilot.pid"].metadata.get("was_torn_json") is False
    assert by_name["daemon.lock.json"].metadata.get("was_torn_json") is False
    assert by_name["worker.json"].metadata.get("was_torn_json") is False

    # Second pass is idempotent
    findings2, repairs2, _ = scan_and_repair_pid_locks(tmp_path, dry_run=False)
    assert findings2 == []
    assert repairs2 == []


def test_live_pid_lockfiles_preserved(tmp_path: Path) -> None:
    live_pid = os.getpid()
    plain_live = _write_text(tmp_path / ".ops" / "live.pid", str(live_pid))
    json_live = _write_json(
        tmp_path / ".ops" / "locks" / "live.lock.json",
        {"pid": live_pid, "role": "test"},
    )

    findings, repairs, skips = scan_and_repair_pid_locks(tmp_path, dry_run=False)

    assert plain_live.exists()
    assert json_live.exists()
    assert findings == []
    assert repairs == []
    skipped_paths = {Path(s.path).name for s in skips}
    assert "live.pid" in skipped_paths
    assert "live.lock.json" in skipped_paths
    assert all(s.code == "live_pid_lock_protected" for s in skips)


def test_orphaned_and_active_card_leases(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    past_iso = (now - timedelta(hours=2)).isoformat()
    future_iso = (now + timedelta(hours=2)).isoformat()
    live_pid = os.getpid()

    expired_lease = _write_json(
        tmp_path / ".ops" / "leases" / "expired_ts.json",
        {"expires_at": past_iso, "owner": "old"},
    )
    ttl_lease = _write_json(
        tmp_path / ".ops" / "leases" / "exceeded_ttl.json",
        {"updated_at": past_iso, "ttl_seconds": 60},
    )
    dead_pid_lease = _write_json(
        tmp_path / ".ops" / "leases" / "dead_pid.json",
        {"owner_pid": _DEAD_PID, "expires_at": future_iso},
    )
    active_lease = _write_json(
        tmp_path / ".ops" / "leases" / "active.json",
        {"owner_pid": live_pid, "expires_at": future_iso},
    )
    active_wt_dir = tmp_path / "active_worktree"
    active_wt_dir.mkdir(parents=True, exist_ok=True)
    active_wt_lease = _write_json(
        tmp_path / ".ops" / "leases" / "active_worktree.json",
        {
            "owner_pid": live_pid,
            "expires_at": future_iso,
            "worktree_path": str(active_wt_dir),
        },
    )

    findings, repairs, skips, _ = scan_and_repair_cards_and_leases(
        tmp_path, quarantine_ts="20261230T000000Z", dry_run=False
    )

    assert not expired_lease.exists()
    assert not ttl_lease.exists()
    assert not dead_pid_lease.exists()
    assert active_lease.exists()
    assert active_wt_lease.exists()

    assert len(findings) >= 3
    assert len(repairs) >= 3
    skipped_names = {Path(s.path).name for s in skips}
    assert "active.json" in skipped_names
    assert "active_worktree.json" in skipped_names

    # Second pass is idempotent
    findings2, repairs2, skips2, _ = scan_and_repair_cards_and_leases(
        tmp_path, quarantine_ts="20261230T000001Z", dry_run=False
    )
    assert findings2 == []
    assert repairs2 == []
    skipped_names2 = {Path(s.path).name for s in skips2}
    assert "active.json" in skipped_names2
    assert "active_worktree.json" in skipped_names2


def test_torn_shift_card_and_ops_state_quarantined_and_removed(tmp_path: Path) -> None:
    torn_card = _write_text(
        tmp_path / ".ops" / "shifts" / "card_broken.json",
        '{"card_id": "broken"',
    )
    torn_state = _write_text(
        tmp_path / ".ops" / "state" / "broken_state.json",
        '{"state": ',
    )

    receipt = run_self_repair(tmp_path, dry_run=False)

    assert not torn_card.exists()
    assert not torn_state.exists()
    assert receipt.healthy is True
    assert receipt.after_fault_count == 0
    assert len(receipt.quarantined_paths) >= 2

    quarantine_dir = tmp_path / ".ops" / "quarantine"
    assert quarantine_dir.is_dir()
    quarantined_files = list(quarantine_dir.rglob("*.json"))
    quarantined_names = {p.name for p in quarantined_files}
    assert any("card_broken.json" in name for name in quarantined_names)
    assert any("broken_state.json" in name for name in quarantined_names)


def test_idempotent_dry_run_apply_and_receipt_persistence(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    past_iso = (now - timedelta(hours=1)).isoformat()
    future_iso = (now + timedelta(hours=1)).isoformat()

    stale_pid = _write_text(tmp_path / ".ops" / "stale.pid", str(_DEAD_PID))
    torn_lock = _write_text(tmp_path / ".ops" / "locks" / "bad.lock.json", '{"pid": ')
    expired_lease = _write_json(
        tmp_path / ".ops" / "leases" / "expired.json",
        {"expires_at": past_iso},
    )
    torn_card = _write_text(
        tmp_path / ".ops" / "shifts" / "card_broken.json",
        '{"id": ',
    )
    torn_state = _write_text(
        tmp_path / ".ops" / "state" / "broken_state.json",
        '{"ok": ',
    )
    live_pid_lock = _write_text(tmp_path / ".ops" / "live.pid", str(os.getpid()))
    active_lease = _write_json(
        tmp_path / ".ops" / "leases" / "active.json",
        {"owner_pid": os.getpid(), "expires_at": future_iso},
    )

    # Dry run mutates nothing
    dry_receipt = run_self_repair(tmp_path, dry_run=True)
    assert dry_receipt.dry_run is True
    assert dry_receipt.before_fault_count >= 5
    assert dry_receipt.summary["mode"] == "dry_run"
    assert dry_receipt.summary["idempotent"] is True
    assert dry_receipt.summary["receipt_version"] == "p48.atomic.v1"
    assert stale_pid.exists()
    assert torn_lock.exists()
    assert expired_lease.exists()
    assert torn_card.exists()
    assert torn_state.exists()
    assert not (tmp_path / ".ops" / "doctor_repair_receipt.json").exists()

    # First apply repairs all faults and writes receipt atomically
    apply_receipt = run_self_repair(tmp_path, dry_run=False, write_receipt=True)
    assert apply_receipt.dry_run is False
    assert apply_receipt.healthy is True
    assert apply_receipt.after_fault_count == 0
    assert apply_receipt.summary["mode"] == "apply"
    assert apply_receipt.summary["idempotent"] is True
    assert apply_receipt.summary["receipt_version"] == "p48.atomic.v1"
    assert not stale_pid.exists()
    assert not torn_lock.exists()
    assert not expired_lease.exists()
    assert not torn_card.exists()
    assert not torn_state.exists()
    assert live_pid_lock.exists()
    assert active_lease.exists()

    receipt_path = tmp_path / ".ops" / "doctor_repair_receipt.json"
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["healthy"] is True
    assert persisted["after_fault_count"] == 0
    assert persisted["summary"]["receipt_version"] == "p48.atomic.v1"

    # Second apply is completely idempotent
    second_receipt = run_self_repair(tmp_path, dry_run=False)
    assert second_receipt.before_fault_count == 0
    assert second_receipt.summary["repaired_count"] == 0
    assert second_receipt.healthy is True
    assert second_receipt.summary["idempotent"] is True
    assert live_pid_lock.exists()
    assert active_lease.exists()
