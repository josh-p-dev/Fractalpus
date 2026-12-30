"""Real live fault-injection tests for cross-OS autopilot supervisor hardening (#4480)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.cross_os_proc import (
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_DETACHED_PROCESS,
    CrashRestartPolicy,
    atomic_write_lockfile,
    build_detached_popen_kwargs,
    build_pid_lock_payload,
    get_process_identity,
    inspect_pid_lock,
    is_pid_alive,
    reclaim_stale_lockfile,
    spawn_detached_process,
)
from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.subprocess_utils import (
    WIN32_CREATE_NO_WINDOW,
    windows_silent_subprocess_kwargs,
)

_WORKTREE_ROOT = Path(__file__).resolve().parents[1]


def _worktree_env() -> dict[str, str]:
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_WORKTREE_ROOT}{os.pathsep}{existing}" if existing else str(_WORKTREE_ROOT)
    return env


def _kill_pid_exact(pid: int, timeout: float = 5.0) -> None:
    """Force-terminate a single process by exact numeric PID and wait until OS confirms exit."""
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        term_deadline = time.monotonic() + min(1.5, timeout)
        while time.monotonic() < term_deadline:
            try:
                waited, _ = os.waitpid(pid, os.WNOHANG)
                if waited == pid:
                    return
            except ChildProcessError:
                pass
            if not is_pid_alive(pid):
                return
            time.sleep(0.05)
        if is_pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
    exit_deadline = time.monotonic() + timeout
    while time.monotonic() < exit_deadline and is_pid_alive(pid):
        time.sleep(0.05)


def _spawn_real_sleep_child(tmp_path: Path, seconds: float = 60.0) -> int:
    proc, _telemetry = spawn_detached_process(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        cwd=tmp_path,
    )
    return int(proc.pid)


def _write_lock_for_live_pid(
    pid_path: Path,
    pid: int,
    *,
    repo_dir: Path,
    create_time_offset: float = 0.0,
    override_cmdline: list[str] | None = None,
) -> dict[str, Any]:
    ident = get_process_identity(pid)
    payload = build_pid_lock_payload(pid, repo_dir=repo_dir, identity=ident)
    if create_time_offset != 0.0:
        base_ct = payload["create_time"] if isinstance(payload["create_time"], (int, float)) else 1000.0
        payload["create_time"] = float(base_ct) + create_time_offset
    if override_cmdline is not None:
        payload["cmdline"] = list(override_cmdline)
    atomic_write_lockfile(pid_path, payload)
    return payload


def test_cross_os_detachment_returns_fast_with_captured_pipes_and_live_child(tmp_path: Path) -> None:
    """Test 1: parent helper returns in <5s with captured pipes while detached child stays alive."""
    cross_os_file = _WORKTREE_ROOT / "fractalpus" / "autopilot" / "cross_os_proc.py"
    pid_record = tmp_path / "detached_child.pid"
    helper_code = (
        "import importlib.util, json, pathlib, sys, types; "
        "root = pathlib.Path(sys.argv[1]); "
        "sys.path.insert(0, str(root)); "
        # Pre-register stub package namespace so we skip unrelated autopilot/__init__.py cold import.
        "pkg = types.ModuleType('fractalpus'); pkg.__path__ = [str(root / 'fractalpus')]; "
        "sys.modules.setdefault('fractalpus', pkg); "
        "ap = types.ModuleType('fractalpus.autopilot'); "
        "ap.__path__ = [str(root / 'fractalpus' / 'autopilot')]; "
        "sys.modules.setdefault('fractalpus.autopilot', ap); "
        "spec = importlib.util.spec_from_file_location("
        "'fractalpus.autopilot.cross_os_proc', sys.argv[2]); "
        "mod = importlib.util.module_from_spec(spec); "
        "sys.modules[spec.name] = mod; spec.loader.exec_module(mod); "
        "proc, tel = mod.spawn_detached_process("
        "[sys.executable, '-c', 'import time; time.sleep(60)'], cwd=sys.argv[3]); "
        "pathlib.Path(sys.argv[4]).write_text(str(proc.pid), encoding='utf-8'); "
        "print(json.dumps({'pid': proc.pid, 'telemetry': tel}), flush=True)"
    )
    child_pid: int | None = None
    try:
        t0 = time.monotonic()
        parent = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                helper_code,
                str(_WORKTREE_ROOT),
                str(cross_os_file),
                str(tmp_path),
                str(pid_record),
            ],
            cwd=str(_WORKTREE_ROOT),
            capture_output=True,
            text=True,
            timeout=5.0,
            env=_worktree_env(),
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        elapsed = time.monotonic() - t0

        assert parent.returncode == 0, f"stderr={parent.stderr!r} stdout={parent.stdout!r}"
        assert elapsed < 5.0, f"Detached spawn parent hung for {elapsed:.2f}s"

        data = json.loads(parent.stdout.strip().splitlines()[-1])
        child_pid = int(data["pid"])
        assert child_pid > 0
        tel = data["telemetry"]
        assert tel["detached"] is True
        assert tel["platform"] == sys.platform
        assert is_pid_alive(child_pid) is True
    finally:
        if child_pid is None and pid_record.is_file():
            raw = pid_record.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                child_pid = int(raw)
        if child_pid is not None:
            _kill_pid_exact(child_pid)
            assert is_pid_alive(child_pid) is False


def test_stale_lockfile_reclamation_active_protection_and_pid_reuse_guard(tmp_path: Path) -> None:
    """Test 2: dead/corrupt/empty/reused locks reclaimed safely without killing unrelated PIDs."""
    pid_path = tmp_path / ".ops" / "autopilot_daemon.pid"
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    sup = AutopilotDaemonSupervisor(repo_dir=tmp_path, pid_path=pid_path, subsystems=("heartbeat",))

    # 2a. Dead PID lockfile -> reclaimed
    atomic_write_lockfile(pid_path, {"pid": 99999991, "started_utc": "2026-01-01T00:00:00Z"})
    r_dead = reclaim_stale_lockfile(pid_path, pid_alive_fn=lambda _p: False)
    assert r_dead["reclaimed"] is True
    assert r_dead["reason"] == "dead_pid"
    assert r_dead["stale_pid"] == 99999991
    assert not pid_path.exists()

    # 2b. Corrupt JSON lockfile -> reclaimed
    pid_path.write_text("{truncated-json", encoding="utf-8")
    r_corrupt = reclaim_stale_lockfile(pid_path)
    assert r_corrupt["reclaimed"] is True
    assert r_corrupt["reason"] == "corrupt_pid_lock"
    assert not pid_path.exists()

    # 2c. Empty lockfile -> reclaimed
    pid_path.write_text("   \n", encoding="utf-8")
    r_empty = reclaim_stale_lockfile(pid_path)
    assert r_empty["reclaimed"] is True
    assert r_empty["reason"] == "empty_pid_lock"
    assert not pid_path.exists()

    unrelated_pid: int | None = None
    try:
        unrelated_pid = _spawn_real_sleep_child(tmp_path, seconds=60.0)
        assert is_pid_alive(unrelated_pid) is True
        real_ident = get_process_identity(unrelated_pid)
        assert real_ident is not None

        # 2d. PID reuse via create_time mismatch -> stale lock reclaimed, live process NOT killed
        _write_lock_for_live_pid(
            pid_path,
            unrelated_pid,
            repo_dir=tmp_path,
            create_time_offset=-300.0,
        )
        if real_ident.create_time is not None:
            r_ct = reclaim_stale_lockfile(pid_path)
            assert r_ct["reclaimed"] is True
            assert r_ct["reason"] == "pid_reused_create_time_mismatch"
            assert r_ct["stale_pid"] == unrelated_pid
            assert not pid_path.exists()
            assert is_pid_alive(unrelated_pid) is True

        # 2e. PID reuse via cmdline mismatch -> stale lock reclaimed, live process NOT killed
        _write_lock_for_live_pid(
            pid_path,
            unrelated_pid,
            repo_dir=tmp_path,
            override_cmdline=["python", "-m", "fractalpus", "autopilot", "start", "--foreground"],
        )
        if real_ident.cmdline:
            r_cmd = reclaim_stale_lockfile(pid_path)
            assert r_cmd["reclaimed"] is True
            assert r_cmd["reason"] == "pid_reused_cmdline_mismatch"
            assert r_cmd["stale_pid"] == unrelated_pid
            assert not pid_path.exists()
            assert is_pid_alive(unrelated_pid) is True

            # expected_markers check when lock has no cmdline
            atomic_write_lockfile(pid_path, {"pid": unrelated_pid})
            insp_markers = inspect_pid_lock(pid_path, expected_markers=("fractalpus", "autopilot"))
            assert insp_markers.status == "pid_reused_cmdline_mismatch"
            assert insp_markers.is_stale is True

        # 2f. Active matching daemon lockfile -> NEVER reaped by acquire_pid_lock or self_heal_daemon
        _write_lock_for_live_pid(pid_path, unrelated_pid, repo_dir=tmp_path)
        lock_info = sup.acquire_pid_lock()
        assert lock_info.already_running is True
        assert lock_info.stale_recovered is False
        assert lock_info.pid == unrelated_pid
        assert pid_path.exists()

        heal_active = sup.self_heal_daemon(
            spawn_fn=lambda: pytest.fail("spawn_fn must never run for an active matching daemon")
        )
        assert heal_active["action"] == "healthy"
        assert heal_active["pid"] == unrelated_pid
        assert is_pid_alive(unrelated_pid) is True
    finally:
        if unrelated_pid is not None:
            _kill_pid_exact(unrelated_pid)
            assert is_pid_alive(unrelated_pid) is False


def test_live_pid_kill_and_bounded_backoff_self_heal_recovery(tmp_path: Path) -> None:
    """Test 3: kill real child PID -> self-heal reclaims & respawns with bounded exponential backoff."""
    now = [1000.0]
    spawned_pids: list[int] = []
    pid_path = tmp_path / ".ops" / "autopilot_daemon.pid"
    policy = CrashRestartPolicy(base_backoff_sec=2.0, max_backoff_sec=10.0, backoff_multiplier=2.0)
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        pid_path=pid_path,
        subsystems=("heartbeat",),
        clock=lambda: now[0],
        crash_restart_policy=policy,
    )

    def _spawn_tracked_child() -> dict[str, Any]:
        pid = _spawn_real_sleep_child(tmp_path, seconds=60.0)
        spawned_pids.append(pid)
        _write_lock_for_live_pid(pid_path, pid, repo_dir=tmp_path)
        return {"ok": True, "pid": pid}

    try:
        # Start child 1 and verify healthy
        first = _spawn_tracked_child()
        pid1 = int(first["pid"])
        assert is_pid_alive(pid1) is True
        h1 = sup.self_heal_daemon(spawn_fn=_spawn_tracked_child)
        assert h1["action"] == "healthy"
        assert h1["pid"] == pid1

        # Kill child 1 by exact PID and confirm exit -> automatic recovery spawns child 2
        _kill_pid_exact(pid1)
        assert is_pid_alive(pid1) is False

        r1 = sup.self_heal_daemon(spawn_fn=_spawn_tracked_child)
        assert r1["action"] == "restarted"
        assert r1["stale_reclaimed"] is True
        assert r1["stale_reason"] == "dead_pid"
        assert r1["stale_pid"] == pid1
        assert r1["consecutive_restarts"] == 1
        assert r1["backoff_sec"] == 2.0
        pid2 = int(r1["pid"])
        assert pid2 != pid1
        assert is_pid_alive(pid2) is True

        # Kill child 2 immediately -> within 2.0s backoff window -> backoff_wait
        _kill_pid_exact(pid2)
        assert is_pid_alive(pid2) is False
        now[0] = 1000.5

        wait_res = sup.self_heal_daemon(spawn_fn=_spawn_tracked_child)
        assert wait_res["action"] == "backoff_wait"
        assert wait_res["stale_reclaimed"] is True
        assert wait_res["stale_reason"] == "dead_pid"
        assert wait_res["stale_pid"] == pid2
        assert wait_res["consecutive_restarts"] == 1
        assert wait_res["backoff_remaining_sec"] == pytest.approx(1.5)
        assert len(spawned_pids) == 2

        # Advance clock past backoff window -> second automatic self-heal spawns child 3
        now[0] = 1002.1
        r2 = sup.self_heal_daemon(spawn_fn=_spawn_tracked_child)
        assert r2["action"] == "restarted"
        assert r2["consecutive_restarts"] == 2
        assert r2["backoff_sec"] == 4.0
        pid3 = int(r2["pid"])
        assert pid3 not in {pid1, pid2}
        assert is_pid_alive(pid3) is True

        # Healthy tick resets consecutive_restarts
        h3 = sup.self_heal_daemon(spawn_fn=_spawn_tracked_child)
        assert h3["action"] == "healthy"
        assert h3["pid"] == pid3
        assert h3["consecutive_restarts"] == 0
    finally:
        for pid in spawned_pids:
            _kill_pid_exact(pid)
        for pid in spawned_pids:
            assert is_pid_alive(pid) is False


def test_cross_os_flag_matrix_and_breakaway_fallback(tmp_path: Path) -> None:
    """Test 4: verify Windows (with fallback & non-access error re-raise) and POSIX flag matrix."""
    # Windows primary & fallback kwargs (raw detached mode)
    win_primary = build_detached_popen_kwargs(cwd=tmp_path, platform="win32", include_breakaway=True)
    assert win_primary["creationflags"] == (
        WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    assert win_primary["stdin"] is subprocess.DEVNULL
    assert win_primary["stdout"] is subprocess.DEVNULL
    assert win_primary["stderr"] is subprocess.DEVNULL
    assert win_primary["close_fds"] is True

    win_silent = build_detached_popen_kwargs(
        cwd=tmp_path, platform="win32", include_breakaway=True, silent_no_window=True
    )
    assert win_silent["creationflags"] == (
        WIN32_CREATE_NO_WINDOW | WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_BREAKAWAY_FROM_JOB
    )
    assert (win_silent["creationflags"] & WIN32_DETACHED_PROCESS) == 0

    # Windows WinError 5 / PermissionError fallback
    for exc in (
        PermissionError(13, "Access is denied"),
        OSError(13, "Job denies breakaway", None, 5),
    ):
        calls: list[dict[str, Any]] = []

        class _FakeProc:
            pid = 51515
            _handle = None

        def _fake_popen(
            _cmd: Any,
            _calls: list[dict[str, Any]] = calls,
            _exc: OSError = exc,
            **kwargs: Any,
        ) -> _FakeProc:
            _calls.append(dict(kwargs))
            if len(_calls) == 1:
                raise _exc
            return _FakeProc()

        proc, tel = spawn_detached_process(
            ["python", "-c", "pass"],
            cwd=tmp_path,
            platform="win32",
            popen_fn=_fake_popen,
        )
        assert proc.pid == 51515
        assert len(calls) == 2
        assert calls[0]["creationflags"] == (
            WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_BREAKAWAY_FROM_JOB
        )
        assert calls[1]["creationflags"] == (WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP)
        assert tel["platform"] == "win32"
        assert tel["detached"] is True
        assert tel["start_new_session"] is False
        assert tel["breakaway_requested"] is True
        assert tel["breakaway_applied"] is False
        assert tel["breakaway_fallback_used"] is True
        assert tel["breakaway_fallback_reason"] is not None

    # Unrelated OSError must never fall back silently
    def _raise_missing(_cmd: Any, **_kwargs: Any) -> Any:
        raise FileNotFoundError(2, "missing")

    with pytest.raises(FileNotFoundError):
        spawn_detached_process(
            ["nonexistent"],
            cwd=tmp_path,
            platform="win32",
            popen_fn=_raise_missing,
        )

    # POSIX (macOS / Linux) flag matrix
    for posix_plat in ("darwin", "linux"):
        posix_calls: list[dict[str, Any]] = []

        class _PosixProc:
            pid = 61616

        def _posix_popen(
            _cmd: Any,
            _calls: list[dict[str, Any]] = posix_calls,
            **kwargs: Any,
        ) -> _PosixProc:
            _calls.append(dict(kwargs))
            return _PosixProc()

        _proc, tel_posix = spawn_detached_process(
            ["python", "-c", "pass"],
            cwd=tmp_path,
            platform=posix_plat,
            popen_fn=_posix_popen,
        )
        assert len(posix_calls) == 1
        kw = posix_calls[0]
        assert kw["start_new_session"] is True
        assert kw["creationflags"] == 0
        assert kw["close_fds"] is True
        assert kw["stdin"] is subprocess.DEVNULL
        assert kw["stdout"] is subprocess.DEVNULL
        assert kw["stderr"] is subprocess.DEVNULL
        assert tel_posix == {
            "platform": posix_plat,
            "detached": True,
            "creationflags": 0,
            "start_new_session": True,
            "breakaway_requested": False,
            "breakaway_applied": False,
            "job_independent": None,
            "breakaway_fallback_used": False,
            "breakaway_fallback_reason": None,
        }


def test_posix_zombie_state_returns_false_without_psutil(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test 5: pure-stdlib POSIX zombie detection (Linux /proc and macOS/BSD ps)."""
    import fractalpus.autopilot.cross_os_proc as cop

    monkeypatch.setattr(cop, "psutil", None)
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)

    # Linux /proc/{pid}/stat (including parentheses in comm field)
    monkeypatch.setattr(sys, "platform", "linux")
    stat_values = {
        "Z": "2290 (python (3)) Z 1 2290 2290 0 -1",
        "X": "2290 (python) X 1 2290 2290 0 -1",
        "S": "2290 (python) S 1 2290 2290 0 -1",
    }
    monkeypatch.setattr(Path, "is_file", lambda self: str(self).replace("\\", "/") == "/proc/2290/stat")
    monkeypatch.setattr(Path, "read_text", lambda self, **_kw: stat_values["Z"])
    assert is_pid_alive(2290) is False
    monkeypatch.setattr(Path, "read_text", lambda self, **_kw: stat_values["X"])
    assert is_pid_alive(2290) is False
    monkeypatch.setattr(Path, "read_text", lambda self, **_kw: stat_values["S"])
    assert is_pid_alive(2290) is True

    # macOS / BSD ps -o stat= -p <pid> fallback (fail-open on error)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "is_file", lambda _self: False)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0, stdout="Z+\n", stderr=""),
    )
    assert is_pid_alive(2290) is False
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0, stdout="Ss\n", stderr=""),
    )
    assert is_pid_alive(2290) is True

    def _raise_oserror(*_a: Any, **_kw: Any) -> Any:
        raise OSError("ps unavailable")

    monkeypatch.setattr(subprocess, "run", _raise_oserror)
    assert is_pid_alive(2290) is True
