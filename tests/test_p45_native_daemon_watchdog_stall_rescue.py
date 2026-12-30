"""Tests for P45-3: Zero-Poll Native Daemon Watchdog, Stall-Detection & Crash-Rescue Hardening."""

from __future__ import annotations

import threading
import time
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from fractalpus.supervisor.native_daemon_watchdog import (
    CrashRescueReceipt,
    PidLockRecord,
    ProcessIdentity,
    SingletonPidLock,
    ZeroPollCrashRescueWatchdog,
    rescue_wedged_or_dead_daemon,
    verify_audit_chain,
)
from fractalpus.supervisor.stall import (
    RestartBudget,
    ZeroPollStallDetector,
    evaluate_and_rescue_stalled_daemon,
)


class _FakeProcessInspector:
    """In-memory ProcessInspector recording exact numeric PID terminations."""

    def __init__(self, identities: dict[int, ProcessIdentity] | None = None) -> None:
        self.identities: dict[int, ProcessIdentity] = dict(identities or {})
        self.terminated_pids: list[int] = []

    def inspect(self, pid: int) -> ProcessIdentity:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return ProcessIdentity(pid=-1, alive=False)
        return self.identities.get(pid, ProcessIdentity(pid=pid, alive=False))

    def terminate(self, pid: int) -> bool:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        ident = self.identities.get(pid)
        if ident is None or not ident.alive:
            return False
        self.terminated_pids.append(pid)
        self.identities[pid] = ProcessIdentity(
            pid=pid,
            alive=False,
            start_time_ns=ident.start_time_ns,
            cmdline=ident.cmdline,
            executable=ident.executable,
        )
        return True


class _FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def terminate(self) -> None:
        pass


def _make_lock(
    tmp_path: Path,
    inspector: _FakeProcessInspector,
    *,
    pid: int = 4242,
    start_time_ns: int = 999_001,
    daemon_name: str = "autopilot-daemon",
) -> SingletonPidLock:
    lock_path = tmp_path / f"{daemon_name}.pid.json"
    lock = SingletonPidLock(lock_path, daemon_name=daemon_name, inspector=inspector)
    lock.write_lock(
        PidLockRecord(
            pid=pid,
            start_time_ns=start_time_ns,
            cmdline=["python", "-m", "fractalpus.autopilot"],
            executable="/usr/bin/python3",
            created_at_utc="2026-12-30T00:00:00Z",
            daemon_name=daemon_name,
        )
    )
    return lock


def test_crash_rescue_receipt_immutability_and_audit_chain(tmp_path: Path) -> None:
    """CrashRescueReceipt is frozen and every rescue appends a verifiable SHA-256 audit receipt."""
    audit_log = tmp_path / "audit.jsonl"
    inspector = _FakeProcessInspector(
        {
            4242: ProcessIdentity(
                pid=4242,
                alive=True,
                start_time_ns=999_001,
                cmdline=("python", "-m", "fractalpus.autopilot"),
                executable="/usr/bin/python3",
            )
        }
    )
    lock = _make_lock(tmp_path, inspector, pid=4242, start_time_ns=999_001)

    receipt = rescue_wedged_or_dead_daemon(
        "autopilot-daemon",
        audit_log,
        target_pid=4242,
        pid_lock=lock,
        inspector=inspector,
        wedged=True,
        reason="wedged_heartbeat",
    )

    assert isinstance(receipt, CrashRescueReceipt)
    assert receipt.action == "rescued"
    assert receipt.target_pid == 4242
    assert receipt.receipt_hash
    assert inspector.terminated_pids == [4242]

    with pytest.raises(FrozenInstanceError):
        receipt.action = "tampered"  # type: ignore[misc]

    chain = verify_audit_chain(audit_log)
    assert chain["valid"] is True
    assert chain["count"] == 1


def test_exact_numeric_pid_targeting_rejects_invalid_and_mismatched_pids(tmp_path: Path) -> None:
    """Invalid, bool, <=0, and mismatched PIDs are rejected without terminating any process."""
    audit_log = tmp_path / "audit.jsonl"
    inspector = _FakeProcessInspector(
        {
            5001: ProcessIdentity(
                pid=5001,
                alive=True,
                start_time_ns=111_222,
                cmdline=("python", "-m", "other_app"),
                executable="/usr/bin/other",
            )
        }
    )
    lock = _make_lock(tmp_path, inspector, pid=5001, start_time_ns=999_999)

    for bad_pid in (True, False, 0, -7, "5001"):  # type: ignore[arg-type]
        rec = rescue_wedged_or_dead_daemon(
            "autopilot-daemon",
            audit_log,
            target_pid=bad_pid,  # type: ignore[arg-type]
            pid_lock=lock,
            inspector=inspector,
            wedged=True,
        )
        assert rec.action == "skipped_invalid_pid"

    # Mismatched start_time_ns / cmdline -> skipped_pid_mismatch
    mismatch_rec = rescue_wedged_or_dead_daemon(
        "autopilot-daemon",
        audit_log,
        target_pid=5001,
        pid_lock=lock,
        inspector=inspector,
        wedged=True,
    )
    assert mismatch_rec.action == "skipped_pid_mismatch"
    assert inspector.terminated_pids == []

    # Different target_pid vs lock_record.pid -> skipped_pid_mismatch
    diff_pid_rec = rescue_wedged_or_dead_daemon(
        "autopilot-daemon",
        audit_log,
        target_pid=5002,
        pid_lock=lock,
        inspector=inspector,
        wedged=True,
    )
    assert diff_pid_rec.action == "skipped_pid_mismatch"
    assert inspector.terminated_pids == []

    chain = verify_audit_chain(audit_log)
    assert chain["valid"] is True
    assert chain["count"] == 7


def test_active_worktrees_preserved_during_crash_rescue(tmp_path: Path) -> None:
    """Crash rescue never removes or mutates active worktrees and records them in the receipt."""
    audit_log = tmp_path / "audit.jsonl"
    wt_dir = tmp_path / "active-worktree"
    wt_dir.mkdir()
    sentinel = wt_dir / "in_progress.py"
    sentinel.write_text("# active work\n", encoding="utf-8")

    inspector = _FakeProcessInspector(
        {
            7777: ProcessIdentity(
                pid=7777,
                alive=True,
                start_time_ns=555_000,
                cmdline=("python", "-m", "fractalpus.autopilot"),
                executable="/usr/bin/python3",
            )
        }
    )
    lock = _make_lock(tmp_path, inspector, pid=7777, start_time_ns=555_000)

    receipt = rescue_wedged_or_dead_daemon(
        "autopilot-daemon",
        audit_log,
        target_pid=7777,
        pid_lock=lock,
        inspector=inspector,
        protected_worktrees=[wt_dir],
        wedged=True,
        reason="stalled_worker",
    )

    assert receipt.action == "rescued"
    assert wt_dir.is_dir()
    assert sentinel.read_text(encoding="utf-8") == "# active work\n"
    assert str(wt_dir.resolve()) in receipt.worktrees_preserved


def test_zero_poll_event_driven_wakeup_detector_and_watchdog(tmp_path: Path) -> None:
    """ZeroPollStallDetector and ZeroPollCrashRescueWatchdog wake via threading.Event without polling."""
    audit_log = tmp_path / "audit.jsonl"
    stall_events: list[dict[str, Any]] = []
    rescue_receipts: list[CrashRescueReceipt] = []

    detector = ZeroPollStallDetector(
        slot="l3-p45-3",
        cid="cid-001",
        stall_seconds=10.0,
        last_progress_ts=100.0,
        on_stall=stall_events.append,
    )
    inspector = _FakeProcessInspector(
        {
            8888: ProcessIdentity(
                pid=8888,
                alive=True,
                start_time_ns=888_000,
                cmdline=("python", "-m", "fractalpus.autopilot"),
                executable="/usr/bin/python3",
            )
        }
    )
    lock = _make_lock(tmp_path, inspector, pid=8888, start_time_ns=888_000)
    watchdog = ZeroPollCrashRescueWatchdog(
        "autopilot-daemon",
        audit_log,
        pid_lock=lock,
        inspector=inspector,
        on_rescue=rescue_receipts.append,
    )

    # Signal detector from a background thread to verify event-driven wakeup
    def _signal_soon() -> None:
        time.sleep(0.02)
        detector.notify_event("heartbeat_check")
        watchdog.notify_event("wedged_daemon", target_pid=8888, wedged=True, reason="idle_stall")

    t = threading.Thread(target=_signal_soon, daemon=True)
    t.start()

    assert detector.wait_for_event(timeout_s=2.0) is True
    assert watchdog.wait_for_event(timeout_s=2.0) is True
    t.join(timeout=2.0)

    stall_evt = detector.check_stall(conv_state="IDLE", now_ts=125.0)
    assert stall_evt is not None
    assert len(stall_events) == 1

    drained = watchdog.drain_and_rescue()
    assert len(drained) == 1
    assert drained[0].action == "rescued"
    assert len(rescue_receipts) == 1
    assert len(watchdog.receipts) == 1
    assert verify_audit_chain(audit_log)["valid"] is True


def test_evaluate_and_rescue_stalled_daemon_end_to_end(tmp_path: Path) -> None:
    """Real runtime integration: stall.evaluate_and_rescue_stalled_daemon -> watchdog -> restart."""
    audit_log = tmp_path / "audit.jsonl"
    wt_dir = tmp_path / "wt-preserved"
    wt_dir.mkdir()

    inspector = _FakeProcessInspector(
        {
            9001: ProcessIdentity(
                pid=9001,
                alive=True,
                start_time_ns=900_100,
                cmdline=("python", "-m", "fractalpus.autopilot"),
                executable="/usr/bin/python3",
            ),
            9002: ProcessIdentity(
                pid=9002,
                alive=True,
                start_time_ns=900_200,
                cmdline=("python", "-m", "fractalpus.autopilot"),
                executable="/usr/bin/python3",
            ),
        }
    )
    lock = _make_lock(tmp_path, inspector, pid=9001, start_time_ns=900_100)
    watchdog = ZeroPollCrashRescueWatchdog(
        "autopilot-daemon",
        audit_log,
        pid_lock=lock,
        inspector=inspector,
        protected_worktrees=[wt_dir],
    )

    def _fake_popen(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc(9002)

    entry: dict[str, Any] = {"slot": "l3-p45-3", "conversation_id": "old-cid-9001"}
    budget = RestartBudget(max_restarts=2)

    result = evaluate_and_rescue_stalled_daemon(
        "l3-p45-3",
        "old-cid-9001",
        daemon_name="autopilot-daemon",
        audit_log=audit_log,
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=500.0,
        stall_seconds=60.0,
        target_pid=9001,
        pid_lock=lock,
        inspector=inspector,
        protected_worktrees=[wt_dir],
        restart_argv=["python", "-m", "fractalpus.autopilot"],
        popen_factory=_fake_popen,
        watchdog=watchdog,
        entry=entry,
        restart_budget=budget,
        restart_fn=lambda _entry, _reason: "new-cid-9002",
    )

    assert result["stalled"] is True
    assert result["stall_event"] is not None
    receipt = result["rescue_receipt"]
    assert isinstance(receipt, CrashRescueReceipt)
    assert receipt.action == "restarted"
    assert receipt.target_pid == 9001
    assert receipt.new_pid == 9002
    assert str(wt_dir.resolve()) in receipt.worktrees_preserved
    assert inspector.terminated_pids == [9001]
    assert result["restart_event"] is not None
    assert entry["conversation_id"] == "new-cid-9002"
    assert wt_dir.is_dir()
    assert verify_audit_chain(audit_log)["valid"] is True
