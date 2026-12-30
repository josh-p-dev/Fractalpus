"""Tests for Hard Anti-Desktop-1-Leak & Zero-Zombie-Window Job-Object Guard."""

from __future__ import annotations

import sys
import time

import pytest

from fractalpus.ghost_hands.errors import GhostHandsError
from fractalpus.ghost_hands.window_isolation_guard import (
    IS_WINDOWS,
    Desktop1Snapshot,
    DesktopLeakError,
    HungWindowError,
    IsolatedDesktopProvisionError,
    IsolatedDesktopSession,
    WindowIsolationError,
    WindowIsolationGuard,
    WindowSnapshot,
    detect_desktop1_leaks,
    is_pid_alive,
    probe_window_responsiveness,
    snapshot_desktop1_windows,
)


def test_exception_hierarchy() -> None:
    assert issubclass(WindowIsolationError, GhostHandsError)
    assert issubclass(IsolatedDesktopProvisionError, WindowIsolationError)
    assert issubclass(DesktopLeakError, WindowIsolationError)
    assert issubclass(HungWindowError, WindowIsolationError)


def test_detect_desktop1_leaks_clean() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="Editor"),),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(
            WindowSnapshot(hwnd=100, pid=10, title="Editor"),
            WindowSnapshot(hwnd=200, pid=20, title="Other App"),
        ),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    report = detect_desktop1_leaks(before, after, tracked_pids={999})
    assert not report.has_leak
    assert report.leaked_windows == ()
    assert report.foreground_stolen_by_pid is None


def test_detect_desktop1_leaks_by_tracked_pid() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="Editor"),),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(
            WindowSnapshot(hwnd=100, pid=10, title="Editor"),
            WindowSnapshot(hwnd=300, pid=999, title="Leaked Window"),
        ),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    report = detect_desktop1_leaks(before, after, tracked_pids={999})
    assert report.has_leak
    assert [w.hwnd for w in report.leaked_windows] == [300]
    assert report.foreground_stolen_by_pid is None


def test_detect_desktop1_leaks_by_suspect_title() -> None:
    before = Desktop1Snapshot(windows=(), foreground_hwnd=0, foreground_pid=0)
    after = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=400, pid=42, title="tk Crucible"),),
        foreground_hwnd=0,
        foreground_pid=0,
    )
    report = detect_desktop1_leaks(
        before, after, tracked_pids={999}, suspect_title_substrings=("crucible",)
    )
    assert report.has_leak
    assert [w.hwnd for w in report.leaked_windows] == [400]


def test_detect_desktop1_leaks_foreground_focus_steal() -> None:
    before = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="Editor"),),
        foreground_hwnd=100,
        foreground_pid=10,
    )
    after = Desktop1Snapshot(
        windows=(WindowSnapshot(hwnd=100, pid=10, title="Editor"),),
        foreground_hwnd=500,
        foreground_pid=777,
    )
    report = detect_desktop1_leaks(before, after, tracked_pids={777})
    assert report.has_leak
    assert report.foreground_stolen_by_pid == 777
    assert report.foreground_stolen_hwnd == 500


def test_probe_window_responsiveness_mocked() -> None:
    ok = probe_window_responsiveness(
        123,
        is_hung_fn=lambda _h: False,
        send_msg_fn=lambda _h, _t: (True, 0),
    )
    assert ok.responsive is True
    assert ok.is_hung_flag is False
    assert ok.send_message_ok is True

    hung_flag = probe_window_responsiveness(
        123,
        is_hung_fn=lambda _h: True,
        send_msg_fn=lambda _h, _t: (True, 0),
    )
    assert hung_flag.responsive is False
    assert hung_flag.is_hung_flag is True

    timeout = probe_window_responsiveness(
        123,
        is_hung_fn=lambda _h: False,
        send_msg_fn=lambda _h, _t: (False, 1460),
    )
    assert timeout.responsive is False
    assert timeout.send_message_ok is False
    assert timeout.error_code == 1460


def test_guard_dry_run_mode() -> None:
    snaps = iter(
        [
            Desktop1Snapshot(windows=(), foreground_hwnd=1, foreground_pid=1),
            Desktop1Snapshot(windows=(), foreground_hwnd=1, foreground_pid=1),
        ]
    )
    with WindowIsolationGuard(dry_run=True, snapshot_fn=lambda: next(snaps)) as guard:
        proc = guard.launch([sys.executable, "-c", "pass"])
        assert proc.desktop_name == guard.desktop_name
        assert proc.closed is True
    assert guard.last_leak_report is not None
    assert not guard.last_leak_report.has_leak


@pytest.mark.skipif(not IS_WINDOWS, reason="Live Win32 HDESK/JobObject test requires Windows")
def test_live_win32_snapshot_and_probe_safety() -> None:
    snap = snapshot_desktop1_windows()
    assert isinstance(snap, Desktop1Snapshot)
    assert isinstance(snap.foreground_hwnd, int)
    # Invalid HWND 0 must fail cleanly without crashing.
    res = probe_window_responsiveness(0, timeout_ms=50)
    assert isinstance(res.responsive, bool)


@pytest.mark.skipif(not IS_WINDOWS, reason="Live Win32 HDESK/JobObject test requires Windows")
def test_live_isolated_hdesk_and_job_object_kill_on_close() -> None:
    spawned_pid = 0
    with WindowIsolationGuard() as guard:
        proc = guard.launch(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            hide_window=True,
        )
        spawned_pid = proc.pid
        assert spawned_pid > 0
        assert proc.desktop_name == guard.desktop_name
        assert is_pid_alive(spawned_pid), "Child should be running inside isolated session"

        report = guard.check_leaks()
        assert not report.has_leak
        assert report.leaked_windows == ()
        assert report.foreground_stolen_by_pid is None

    # After context exit, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE must have killed the child.
    deadline = time.time() + 3.0
    while time.time() < deadline and is_pid_alive(spawned_pid):
        time.sleep(0.05)
    assert not is_pid_alive(spawned_pid), f"Orphaned PID {spawned_pid} survived guard close"


@pytest.mark.skipif(not IS_WINDOWS, reason="Live Win32 HDESK test requires Windows")
def test_session_closed_raises_on_reuse() -> None:
    session = IsolatedDesktopSession()
    session.provision()
    session.close()
    with pytest.raises(IsolatedDesktopProvisionError):
        session.provision()
