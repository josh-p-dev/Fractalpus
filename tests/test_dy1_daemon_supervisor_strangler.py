"""Behavioral and fault-injection tests for DY-1 daemon_supervisor Strangler-Fig extraction."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.autopilot import daemon_supervisor, supervisor_restart_cell
from fractalpus.autopilot.supervisor_restart_cell import (
    MAX_VALID_PID,
    RestartBackoffPolicy,
    RestartBackoffState,
    cleanup_orphan_pids,
    cleanup_stale_pid_lock,
    compute_restart_backoff_seconds,
    exact_pid_kill,
    is_pid_alive_cross_os,
    parse_valid_pid,
    probe_daemon_health,
    read_pid_lock_file,
    require_finite_float,
    terminate_pid,
)


def test_parse_valid_pid_accepts_positive_ints_and_ascii_digits() -> None:
    assert parse_valid_pid(1) == 1
    assert parse_valid_pid(os.getpid()) == os.getpid()
    assert parse_valid_pid(" 42 ") == 42
    assert parse_valid_pid(MAX_VALID_PID) == MAX_VALID_PID


@pytest.mark.parametrize(
    "raw",
    [None, True, False, 0, -1, -999, MAX_VALID_PID + 1, 1.5, "", "  ", "abc", "12a", "12;rm", "-5"],
)
def test_parse_valid_pid_rejects_invalid_values(raw: object) -> None:
    assert parse_valid_pid(raw) is None


def test_require_finite_float_validates_and_clamps() -> None:
    assert require_finite_float("delay", 0.1, min_value=0.5) == 0.5
    assert require_finite_float("delay", 2, min_value=0.0) == 2.0
    for bad in (True, False, float("nan"), float("inf"), float("-inf"), "nope"):
        with pytest.raises(ValueError, match="finite number"):
            require_finite_float("delay", bad)


def test_is_pid_alive_cross_os_current_and_invalid_pids() -> None:
    assert is_pid_alive_cross_os(os.getpid()) is True
    for bad in (None, True, False, 0, -1, MAX_VALID_PID + 1, "not-a-pid"):
        assert is_pid_alive_cross_os(bad) is False


def test_is_pid_alive_cross_os_posix_fault_injection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_restart_cell.sys, "platform", "linux")

    def _alive(_pid: int, _sig: int) -> None:
        return None

    def _dead(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    def _denied(_pid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(supervisor_restart_cell.os, "kill", _alive)
    assert is_pid_alive_cross_os(12345) is True

    monkeypatch.setattr(supervisor_restart_cell.os, "kill", _dead)
    assert is_pid_alive_cross_os(12345) is False

    monkeypatch.setattr(supervisor_restart_cell.os, "kill", _denied)
    assert is_pid_alive_cross_os(12345) is True


def test_is_pid_alive_cross_os_win32_access_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor_restart_cell.sys, "platform", "win32")

    class _FakeKernel32:
        def __init__(self, last_error: int) -> None:
            self._last_error = last_error

        def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> int:
            return 0

        def GetLastError(self) -> int:
            return self._last_error

    monkeypatch.setattr(
        supervisor_restart_cell.ctypes,
        "windll",
        SimpleNamespace(kernel32=_FakeKernel32(5)),
        raising=False,
    )
    assert is_pid_alive_cross_os(22222) is True

    monkeypatch.setattr(
        supervisor_restart_cell.ctypes,
        "windll",
        SimpleNamespace(kernel32=_FakeKernel32(87)),
        raising=False,
    )
    assert is_pid_alive_cross_os(22222) is False


@pytest.mark.parametrize("bad_pid", [None, True, False, 0, -42, "python.exe", "123 /IM", 3.14])
def test_exact_pid_kill_rejects_invalid_and_non_numeric_pids(bad_pid: object) -> None:
    called: list[object] = []

    def _boom(*args: object, **_kwargs: object) -> None:
        called.append(args)

    res = exact_pid_kill(bad_pid, platform="win32", runner=_boom)
    assert res["ok"] is False
    assert res["killed"] is False
    assert res["reason"] == "invalid_pid"
    assert called == []


def test_exact_pid_kill_uses_exact_pid_on_windows_and_posix() -> None:
    recorded_cmds: list[list[str]] = []

    def _fake_runner(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        recorded_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0)

    win_res = exact_pid_kill("9876", platform="win32", runner=_fake_runner)
    assert win_res["ok"] is True
    assert win_res["pid"] == 9876
    assert recorded_cmds == [["taskkill", "/F", "/PID", "9876"]]
    assert "/IM" not in recorded_cmds[0]

    posix_calls: list[tuple[int, int]] = []

    def _fake_kill(pid: int, sig: int) -> None:
        posix_calls.append((pid, sig))

    posix_res = exact_pid_kill(4321, sig=15, platform="linux", kill_fn=_fake_kill)
    assert posix_res["ok"] is True
    assert posix_res["pid"] == 4321
    assert posix_calls == [(4321, 15)]


def test_exact_pid_kill_reports_posix_errors() -> None:
    def _not_found(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    def _denied(_pid: int, _sig: int) -> None:
        raise PermissionError

    assert exact_pid_kill(1111, platform="linux", kill_fn=_not_found)["reason"] == "process_not_found"
    assert exact_pid_kill(1111, platform="linux", kill_fn=_denied)["reason"] == "permission_denied"


def test_cleanup_orphan_pids_skips_self_and_invalid() -> None:
    killed: list[int] = []

    def _fake_kill(pid: int) -> dict[str, object]:
        killed.append(pid)
        return {"ok": True, "pid": pid, "killed": True, "reason": "killed"}

    report = cleanup_orphan_pids(
        [os.getpid(), "bad", 0, 5555, 6666, 7777],
        protected_pids={6666},
        kill_fn=_fake_kill,
    )
    assert killed == [5555, 7777]
    assert report["killed_count"] == 2
    assert report["skipped_count"] == 4


def test_terminate_pid_refuses_self_and_mismatched_cmdline() -> None:
    assert terminate_pid(os.getpid()) is False
    assert (
        terminate_pid(
            99999,
            identity_fn=lambda _pid: SimpleNamespace(cmdline_str="notepad.exe unrelated.txt"),
        )
        is False
    )


def test_crash_loop_backoff_grows_monotonically_bounds_and_resets() -> None:
    policy = RestartBackoffPolicy(
        base_delay_sec=0.5,
        max_delay_sec=4.0,
        multiplier=2.0,
        jitter_fraction=0.0,
        healthy_reset_sec=30.0,
    )
    delays = [compute_restart_backoff_seconds(n, policy=policy) for n in range(1, 7)]
    assert delays == [0.5, 1.0, 2.0, 4.0, 4.0, 4.0]
    assert compute_restart_backoff_seconds(0, policy=policy) == 0.0
    assert compute_restart_backoff_seconds(5, policy=policy, last_uptime_sec=30.0) == 0.0

    jitter_policy = RestartBackoffPolicy(
        base_delay_sec=1.0,
        max_delay_sec=10.0,
        multiplier=2.0,
        jitter_fraction=0.25,
    )
    low = compute_restart_backoff_seconds(2, policy=jitter_policy, rng=lambda lo, _hi: lo)
    high = compute_restart_backoff_seconds(2, policy=jitter_policy, rng=lambda _lo, hi: hi)
    assert 1.0 <= low <= 2.0 <= high <= 10.0

    state = RestartBackoffState()
    state.record_start(100.0)
    d1 = state.record_failure(102.0, policy=policy)
    state.record_start(103.0)
    d2 = state.record_failure(105.0, policy=policy)
    assert d1 == 0.5
    assert d2 == 1.0
    assert state.consecutive_failures == 2

    state.record_start(200.0)
    d3 = state.record_failure(240.0, policy=policy)
    assert state.consecutive_failures == 1
    assert d3 == 0.5


def test_stale_pid_lock_cleanup_and_health_probe(tmp_path: Path) -> None:
    missing_path = tmp_path / "missing.pid"
    assert cleanup_stale_pid_lock(missing_path) == {
        "removed": False,
        "reason": "missing",
        "pid": None,
        "alive": False,
    }
    assert probe_daemon_health(missing_path)["state"] == "missing"

    stale_path = tmp_path / "stale.pid"
    stale_path.write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
    health_before = probe_daemon_health(stale_path, pid_alive_fn=lambda _p: False)
    assert health_before["state"] == "stale"
    assert health_before["alive"] is False
    assert stale_path.exists()

    removed = cleanup_stale_pid_lock(stale_path, pid_alive_fn=lambda _p: False)
    assert removed["removed"] is True
    assert removed["reason"] == "dead_pid"
    assert not stale_path.exists()

    live_path = tmp_path / "live.pid"
    live_path.write_text(json.dumps({"pid": os.getpid(), "started_utc": "2027-01-01T00:00:00Z"}), encoding="utf-8")
    status_path = tmp_path / "status.json"
    status_path.write_text(json.dumps({"status": "running", "tick_count": 7}), encoding="utf-8")
    live_health = probe_daemon_health(live_path, status_path, pid_alive_fn=lambda p: p == os.getpid())
    assert live_health["state"] == "running"
    assert live_health["tick_count"] == 7
    kept = cleanup_stale_pid_lock(live_path, pid_alive_fn=lambda p: p == os.getpid())
    assert kept["removed"] is False
    assert kept["reason"] == "alive"
    assert live_path.exists()

    corrupt_path = tmp_path / "corrupt.pid"
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    assert read_pid_lock_file(corrupt_path) == (None, "corrupt")
    assert cleanup_stale_pid_lock(corrupt_path)["removed"] is True
    assert not corrupt_path.exists()

    empty_path = tmp_path / "empty.pid"
    empty_path.write_text("   \n", encoding="utf-8")
    assert cleanup_stale_pid_lock(empty_path)["reason"] == "empty"
    assert not empty_path.exists()

    plain_path = tmp_path / "plain.pid"
    plain_path.write_text("424242", encoding="utf-8")
    assert read_pid_lock_file(plain_path) == ({"pid": 424242}, "ok")
    assert cleanup_stale_pid_lock(plain_path, pid_alive_fn=lambda _p: False)["removed"] is True


def test_daemon_supervisor_delegates_without_circular_imports(tmp_path: Path) -> None:
    assert daemon_supervisor._parse_valid_pid is supervisor_restart_cell.parse_valid_pid
    assert daemon_supervisor._require_finite_float is supervisor_restart_cell.require_finite_float
    assert daemon_supervisor.is_pid_alive_cross_os is supervisor_restart_cell.is_pid_alive_cross_os
    assert daemon_supervisor.cleanup_stale_pid_lock is supervisor_restart_cell.cleanup_stale_pid_lock
    assert daemon_supervisor.RestartBackoffPolicy is supervisor_restart_cell.RestartBackoffPolicy

    supervisor = daemon_supervisor.AutopilotDaemonSupervisor(repo_dir=tmp_path)
    status = supervisor.status()
    assert status["status"] == "stopped"
    assert status["alive"] is False

    stale_lock = tmp_path / ".ops" / "stale_entry.pid"
    stale_lock.parent.mkdir(parents=True, exist_ok=True)
    stale_lock.write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
    health = daemon_supervisor.probe_daemon_health(stale_lock, pid_alive_fn=lambda _p: False)
    assert health["state"] == "stale"
    assert daemon_supervisor.cleanup_stale_pid_lock(stale_lock, pid_alive_fn=lambda _p: False)["removed"] is True
    assert daemon_supervisor._parse_valid_pid("42") == 42

    cell_path = Path(supervisor_restart_cell.__file__).resolve()
    code = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('isolated_restart_cell', {str(cell_path)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules['isolated_restart_cell'] = mod; "
        "spec.loader.exec_module(mod); "
        "assert 'fractalpus.autopilot.daemon_supervisor' not in sys.modules; "
        "assert mod.parse_valid_pid(123) == 123"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
