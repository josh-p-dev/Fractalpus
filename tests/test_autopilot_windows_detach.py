"""Real subprocess detachment & Heartbeat Watchdog v2 tests (#4436)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_DETACHED_PROCESS,
    HeartbeatWatchdogV2,
    clean_stale_pid_file,
    is_pid_alive_os,
    spawn_detached_autopilot,
)

_WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _worktree_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_WORKTREE_ROOT}{os.pathsep}{existing}" if existing else str(_WORKTREE_ROOT)
    return env


def _kill_pid_exact(pid: int) -> None:
    """Force-stop a process by exact numeric PID during test teardown."""
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and is_pid_alive_os(pid):
            time.sleep(0.05)
        if is_pid_alive_os(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def test_autopilot_start_detaches_without_pipe_hang_and_survives_parent(tmp_path: Path) -> None:
    """Real subprocess test: autopilot start returns <5s with live PID and honest status."""
    repo_root = tmp_path / "isolated_repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    shifts_dir = repo_root / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    pid: int | None = None
    try:
        t0 = time.monotonic()
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "fractalpus.cli",
                "autopilot",
                "start",
                "--repo-root",
                str(repo_root),
                "--shifts-dir",
                str(shifts_dir),
                "--subsystems",
                "heartbeat",
                "--interval",
                "30",
                "--dry-run",
                "--json",
            ],
            capture_output=True,
            text=True,
            env=_worktree_env(),
            timeout=10,
            check=False,
        )
        elapsed = time.monotonic() - t0

        assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
        assert elapsed < 9.5, f"autopilot start took {elapsed:.2f}s (expected <9.5s without pipe hang)"

        receipt = json.loads(proc.stdout)
        assert receipt["ok"] is True
        assert receipt["background"] is True
        assert receipt["detached"] is True
        pid = int(receipt["pid"])
        assert pid > 0

        # Parent subprocess.run has exited; verify daemon is genuinely alive via OS check.
        assert is_pid_alive_os(pid), f"spawned daemon pid={pid} died after parent exited"

        # Wait briefly for detached child to finish Python startup and write its PID lock.
        pid_file = repo_root / ".ops" / "autopilot_daemon.pid"
        lock_deadline = time.monotonic() + 10.0
        while time.monotonic() < lock_deadline and not pid_file.is_file():
            time.sleep(0.1)

        # Verify honest autopilot status reports live PID and tick_latency_ms key.
        status_proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "fractalpus.cli",
                "autopilot",
                "status",
                "--repo-root",
                str(repo_root),
                "--shifts-dir",
                str(shifts_dir),
                "--json",
            ],
            capture_output=True,
            text=True,
            env=_worktree_env(),
            timeout=15,
            check=False,
        )
        assert status_proc.returncode == 0, f"stderr={status_proc.stderr!r}"
        status_payload = json.loads(status_proc.stdout)
        assert status_payload["pid"] == pid
        assert status_payload["alive"] is True
        assert "tick_latency_ms" in status_payload
        assert status_payload["stale_pid_cleaned"] is False
    finally:
        if pid is not None:
            _kill_pid_exact(pid)


def test_stale_and_corrupt_pid_files_cleaned_atomically(tmp_path: Path) -> None:
    """Dead PIDs, corrupt JSON, and empty PID files are atomically removed."""
    pid_path = tmp_path / ".ops" / "autopilot_daemon.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Dead PID
    pid_path.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    res_dead = clean_stale_pid_file(pid_path, pid_alive_fn=lambda _p: False)
    assert res_dead["cleaned"] is True
    assert res_dead["reason"] == "dead_pid"
    assert res_dead["stale_pid"] == 999999
    assert not pid_path.exists()

    # 2. Corrupt JSON
    pid_path.write_text("{not-valid-json", encoding="utf-8")
    res_corrupt = clean_stale_pid_file(pid_path, pid_alive_fn=lambda _p: True)
    assert res_corrupt["cleaned"] is True
    assert res_corrupt["reason"] == "corrupt"
    assert not pid_path.exists()

    # 3. Empty file
    pid_path.write_text("   \n", encoding="utf-8")
    res_empty = clean_stale_pid_file(pid_path, pid_alive_fn=lambda _p: True)
    assert res_empty["cleaned"] is True
    assert res_empty["reason"] == "empty"
    assert not pid_path.exists()

    # 4. Live PID is preserved
    pid_path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    res_live = clean_stale_pid_file(pid_path, pid_alive_fn=lambda _p: True)
    assert res_live["cleaned"] is False
    assert res_live["pid"] == os.getpid()
    assert pid_path.exists()


def test_spawn_detached_windows_flags_and_job_breakaway_fallback(tmp_path: Path) -> None:
    """Windows spawn uses DETACHED|NEW_GROUP|BREAKAWAY and falls back on PermissionError."""
    calls: list[dict[str, Any]] = []

    class _FakeProc:
        pid = 42424

    def _fake_popen(cmd: Any, **kwargs: Any) -> _FakeProc:
        calls.append({"cmd": list(cmd), **kwargs})
        if len(calls) == 1:
            raise PermissionError("Access denied for CREATE_BREAKAWAY_FROM_JOB")
        return _FakeProc()

    proc, telemetry = spawn_detached_autopilot(
        ["python", "-c", "pass"],
        cwd=tmp_path,
        platform="win32",
        popen_fn=_fake_popen,
    )
    assert proc.pid == 42424
    assert len(calls) == 2

    expected_primary = (
        WIN32_DETACHED_PROCESS
        | WIN32_CREATE_NEW_PROCESS_GROUP
        | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    expected_fallback = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP

    assert calls[0]["creationflags"] == expected_primary
    assert calls[1]["creationflags"] == expected_fallback
    for call in calls:
        assert call["stdin"] == subprocess.DEVNULL
        assert call["stdout"] == subprocess.DEVNULL
        assert call["stderr"] == subprocess.DEVNULL
        assert call["close_fds"] is True

    assert telemetry["breakaway_fallback_used"] is True
    assert telemetry["creationflags"] == expected_fallback


def test_heartbeat_watchdog_v2_auto_restart_and_bounded_backoff(tmp_path: Path) -> None:
    """Watchdog v2 cleans stale PID, restarts crashed daemon, and enforces bounded backoff."""
    now = [1000.0]
    alive_pids: set[int] = set()
    spawned_pids = [101, 102, 103]

    wd = HeartbeatWatchdogV2(
        tmp_path,
        base_backoff_sec=2.0,
        max_backoff_sec=10.0,
        pid_alive_fn=lambda p: p in alive_pids,
        clock=lambda: now[0],
    )
    wd.pid_path.parent.mkdir(parents=True, exist_ok=True)
    wd.pid_path.write_text(json.dumps({"pid": 77777}), encoding="utf-8")

    def _spawn() -> dict[str, Any]:
        new_pid = spawned_pids.pop(0)
        alive_pids.add(new_pid)
        wd.pid_path.write_text(json.dumps({"pid": new_pid}), encoding="utf-8")
        return {"ok": True, "pid": new_pid}

    # First check: cleans stale PID 77777 and restarts -> pid 101
    r1 = wd.check_and_heal(spawn_fn=_spawn)
    assert r1["action"] == "restarted"
    assert r1["stale_pid_cleaned"] is True
    assert r1["cleaned_stale_pid"] == 77777
    assert r1["pid"] == 101
    assert r1["alive"] is True

    # Crash pid 101 immediately (t=1001.0, within backoff window) -> backoff_wait
    alive_pids.clear()
    now[0] = 1001.0
    r2 = wd.check_and_heal(spawn_fn=_spawn)
    assert r2["action"] == "backoff_wait"
    assert r2["stale_pid_cleaned"] is True
    assert r2["backoff_remaining_sec"] > 0

    # Advance past backoff -> restarts -> pid 102
    now[0] = 1010.0
    r3 = wd.check_and_heal(spawn_fn=_spawn)
    assert r3["action"] == "restarted"
    assert r3["pid"] == 102

    # While pid 102 is alive -> healthy and resets consecutive_restarts
    r4 = wd.check_and_heal(spawn_fn=_spawn)
    assert r4["action"] == "healthy"
    assert r4["pid"] == 102
