"""Behavioral tests for autopilot daemon PID validation, timeout honesty, and boot watchdog."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    _apply_silent_popen_kwargs,
    _is_autopilot_process,
    _parse_valid_pid,
    _terminate_pid,
)
from fractalpus.autopilot.fast_boot_watchdog import _parse_timestamp, scan_boot_stalls
from fractalpus.subprocess_utils import WIN32_CREATE_NEW_CONSOLE, WIN32_CREATE_NO_WINDOW


@pytest.mark.parametrize(
    "bad_pid",
    [
        True,
        False,
        None,
        0,
        -1,
        -99999,
        1.0,
        123.45,
        "",
        "   ",
        "123abc",
        "12.34",
        "-42",
        "0",
        "²",
        2**31,
        2**64,
        "99999999999999999999",
        [123],
        {"pid": 123},
    ],
)
def test_parse_valid_pid_rejects_invalid_values(bad_pid: Any) -> None:
    assert _parse_valid_pid(bad_pid) is None


@pytest.mark.parametrize(
    ("raw_pid", "expected"),
    [
        (1, 1),
        (4242, 4242),
        (0x7FFFFFFF, 0x7FFFFFFF),
        ("1234", 1234),
        ("  567  ", 567),
    ],
)
def test_parse_valid_pid_accepts_valid_values(raw_pid: Any, expected: int) -> None:
    assert _parse_valid_pid(raw_pid) == expected


@pytest.mark.parametrize("bad_pid", [True, False, 0, -5, 12.5, "99x", 2**32])
def test_terminate_pid_fails_closed_on_invalid_pid(bad_pid: Any) -> None:
    assert _terminate_pid(bad_pid) is False
    assert _is_autopilot_process(bad_pid) is None


def test_read_pid_lock_rejects_corrupt_or_overflow_pid(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path)
    sup.pid_path.parent.mkdir(parents=True, exist_ok=True)
    for bad in (True, 0, -10, 42.5, "123junk", 2**31 + 1):
        sup.pid_path.write_text(json.dumps({"pid": bad}), encoding="utf-8")
        assert sup._read_pid_lock() is None

    sup.pid_path.write_text(json.dumps({"pid": 12345}), encoding="utf-8")
    assert sup._read_pid_lock() == {"pid": 12345}


def test_dispatch_async_expired_lease_not_reported_ok(tmp_path: Path) -> None:
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path, subsystems=("heartbeat",))
    now_mono = time.monotonic()
    done_evt = threading.Event()
    sup._async_pending["heartbeat"] = {
        "name": "heartbeat",
        "cadence": 15.0,
        "now_ts": 1000.0,
        "t0": time.perf_counter() - 120.0,
        "t0_mono": now_mono - 120.0,
        "lease_ttl_s": 30.0,
        "lease_expires_mono": now_mono - 90.0,
        "cancel_event": threading.Event(),
        "evicted": False,
        "done": done_evt,
        "process": None,
        "thread": threading.Thread(target=done_evt.wait, daemon=True),
    }
    sup._async_pending["heartbeat"]["thread"].start()
    try:
        # Simulate eviction failing to clear the pending entry so the expiry check runs.
        orig_evict = sup._evict_if_expired_locked
        sup._evict_if_expired_locked = lambda *a, **kw: False  # type: ignore[method-assign]
        try:
            receipt = sup._dispatch_async_subsystem(
                "heartbeat",
                lambda *, dry_run: {"ok": True},
                dry_run=False,
                now_ts=1120.0,
                now_iso="2026-12-31T00:00:00Z",
                force=False,
            )
        finally:
            sup._evict_if_expired_locked = orig_evict  # type: ignore[method-assign]
        assert receipt.ok is False
        assert receipt.status == "in_flight_timeout"
        assert receipt.error == "previous_execution_still_running"
    finally:
        done_evt.set()


def test_apply_silent_popen_kwargs_enforces_create_no_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", raising=False)
    kwargs = _apply_silent_popen_kwargs({"creationflags": WIN32_CREATE_NEW_CONSOLE})
    assert kwargs["creationflags"] & WIN32_CREATE_NO_WINDOW
    assert not (kwargs["creationflags"] & WIN32_CREATE_NEW_CONSOLE)
    if hasattr(subprocess, "STARTUPINFO"):
        assert kwargs.get("startupinfo") is not None


def test_fast_boot_watchdog_rejects_non_finite_timestamps() -> None:
    assert _parse_timestamp(float("nan")) is None
    assert _parse_timestamp(float("inf")) is None
    assert _parse_timestamp(float("-inf")) is None
    assert _parse_timestamp("nan") is None
    assert _parse_timestamp("inf") is None
    assert _parse_timestamp(True) is None


def test_fast_boot_watchdog_emits_nudge_and_restart_directives() -> None:
    now_ts = 1000.0
    cards = [
        {"conversation_id": "cid-nudge", "status": "running", "launched_at": now_ts - 200.0},
        {"conversation_id": "cid-restart", "status": "running", "launched_at": now_ts - 400.0},
        {"conversation_id": "cid-done", "status": "completed", "launched_at": now_ts - 500.0},
    ]
    report = scan_boot_stalls(cards, stall_threshold_sec=180.0, now=now_ts)
    actions = {d.conversation_id: d.action for d in report.directives}
    assert actions == {"cid-nudge": "nudge", "cid-restart": "restart"}
    assert report.stalled_count == 2
    assert report.scanned_count == 3
