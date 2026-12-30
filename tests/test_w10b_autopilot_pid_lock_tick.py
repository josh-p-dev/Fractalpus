"""Deterministic regression tests for Wave 10B Lane 1 autopilot fixes.

Covers:
- B2-01 (P1): Recycled PID / foreign-repo ownership guard across start, stop, status, and CLI.
- B2-02 (P1): OS-backed interprocess mutex preventing TOCTOU double-acquisition of PID lock.
- Stale in-flight heartbeat lease eviction (expired thread lease evicted so next tick recovers).
- Tick latency hygiene (cached git worktree probe avoids spawning subprocess every tick).
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot import cross_os_proc, daemon_supervisor
from fractalpus.autopilot.cross_os_proc import (
    ProcessIdentity,
    atomic_write_lockfile,
    inspect_pid_lock,
    interprocess_file_lock,
    verify_process_ownership,
)
from fractalpus.autopilot.daemon_supervisor import (
    AutopilotDaemonSupervisor,
    _terminate_pid,
)
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.commands import autopilot_cmd


def _healthy_governor(repo_dir: Path, clock: Any = None) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=clock or (lambda: 1000.0),
    )


# ---------------------------------------------------------------------------
# B2-01: Recycled PID / foreign-repo ownership checks
# ---------------------------------------------------------------------------


def test_b2_01_recycled_pid_rejected_by_start_status_stop_and_cli(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    (repo_a / ".ops").mkdir()
    (repo_b / ".ops").mkdir()

    recycled_pid = 7654321
    lock_a = repo_a / ".ops" / "autopilot_daemon.pid"
    atomic_write_lockfile(
        lock_a,
        {
            "pid": recycled_pid,
            "create_time": 100.0,
            "cmdline": ["python", "-m", "fractalpus", "autopilot", "start", "--repo", str(repo_a)],
            "repo_dir": str(repo_a),
            "started_utc": "2026-12-29T00:00:00Z",
        },
    )

    def _fake_identity(pid: int) -> ProcessIdentity | None:
        if pid == recycled_pid:
            return ProcessIdentity(
                pid=recycled_pid,
                create_time=200.0,
                cmdline=("python", "-m", "fractalpus", "autopilot", "start", "--repo", str(repo_b)),
            )
        return ProcessIdentity(
            pid=pid,
            create_time=300.0,
            cmdline=("python", "-m", "fractalpus", "autopilot", "start", "--repo", str(repo_a)),
        )

    terminated: list[int] = []
    monkeypatch.setattr(cross_os_proc, "get_process_identity", _fake_identity)
    monkeypatch.setattr(daemon_supervisor, "get_process_identity", _fake_identity)
    monkeypatch.setattr(
        daemon_supervisor,
        "_terminate_pid",
        lambda pid, **kwargs: terminated.append(pid) or True,
    )

    # 1. inspect_pid_lock detects create_time mismatch.
    insp = inspect_pid_lock(
        lock_a,
        expected_repo_dir=repo_a,
        pid_alive_fn=lambda pid: pid == recycled_pid,
        identity_fn=_fake_identity,
    )
    assert insp.status == "pid_reused_create_time_mismatch"
    assert insp.is_stale is True
    assert insp.is_active is False

    sup_a = AutopilotDaemonSupervisor(
        repo_dir=repo_a,
        subsystems=("stigmergic_reaper",),
        governor=_healthy_governor(repo_a),
        pid_alive_checker=lambda pid: pid == recycled_pid,
        identity_fn=_fake_identity,
        clock=lambda: 1000.0,
    )

    # 2. status() must NOT report repo B's daemon as alive/running for repo A.
    st = sup_a.status()
    assert st["alive"] is False
    assert st["status"] == "stopped"

    # 3. stop() must refuse to terminate repo B's recycled PID and clean repo A's stale lock.
    stop_res = sup_a.stop(timeout=0.1)
    assert stop_res["ok"] is True
    assert stop_res["was_running"] is False
    assert stop_res["stopped_pid"] is None
    assert terminated == []
    assert not lock_a.exists()
    assert not (repo_a / ".ops" / "autopilot_daemon.stop").exists()

    # 4. Re-create stale lock and verify start() reclaims it instead of reporting already_running.
    atomic_write_lockfile(
        lock_a,
        {
            "pid": recycled_pid,
            "create_time": 100.0,
            "cmdline": ["python", "-m", "fractalpus", "autopilot", "start", "--repo", str(repo_a)],
            "repo_dir": str(repo_a),
            "started_utc": "2026-12-29T00:00:00Z",
        },
    )
    lock_info = sup_a.acquire_pid_lock()
    assert lock_info.already_running is False
    assert lock_info.stale_recovered is True
    assert lock_info.recovery_reason == "pid_reused_create_time_mismatch"
    sup_a.release_pid_lock()

    # 5. CLI _start_detached_background must reclaim stale lock instead of returning already_running.
    atomic_write_lockfile(
        lock_a,
        {
            "pid": recycled_pid,
            "create_time": 100.0,
            "cmdline": ["python", "-m", "fractalpus", "autopilot", "start", "--repo", str(repo_a)],
            "repo_dir": str(repo_a),
            "started_utc": "2026-12-29T00:00:00Z",
        },
    )

    class _DummyProc:
        pid = 999999
        def poll(self) -> int | None:
            return None

    monkeypatch.setattr(cross_os_proc, "is_pid_alive", lambda pid: pid == recycled_pid)
    monkeypatch.setattr(
        autopilot_cmd,
        "spawn_detached_autopilot",
        lambda cmd, cwd: (_DummyProc(), {"detached": True}),
    )
    cli_res = autopilot_cmd._start_detached_background(
        repo_dir=repo_a,
        interval=10.0,
        dry_run=True,
        max_ticks=1,
        subsystems=["stigmergic_reaper"],
        shifts_dir=None,
    )
    assert cli_res["already_running"] is False
    assert cli_res["stale_pid_cleaned"] is True


def test_b2_01_verify_process_ownership_and_terminate_guard(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"

    # Repo mismatch even when create_time matches.
    ok, reason = verify_process_ownership(
        4242,
        {
            "pid": 4242,
            "create_time": 100.0,
            "cmdline": ["python", "-m", "fractalpus", "autopilot", "--repo", str(repo_a)],
            "repo_dir": str(repo_a),
        },
        expected_repo_dir=repo_a,
        identity_fn=lambda pid: ProcessIdentity(
            pid=pid,
            create_time=100.0,
            cmdline=("python", "-m", "fractalpus", "autopilot", "--repo", str(repo_b)),
        ),
    )
    assert ok is False
    assert reason == "pid_reused_repo_mismatch"

    # Unknown ownership when live identity cannot be read.
    ok_u, reason_u = verify_process_ownership(
        4242,
        {"pid": 4242, "create_time": 100.0, "repo_dir": str(repo_a)},
        expected_repo_dir=repo_a,
        identity_fn=lambda _pid: None,
    )
    assert ok_u is False
    assert reason_u == "ownership_unknown"

    # _terminate_pid refuses when ownership fails verification.
    assert (
        _terminate_pid(
            4242,
            lock_data={"pid": 4242, "create_time": 100.0, "repo_dir": str(repo_a)},
            expected_repo_dir=repo_a,
            identity_fn=lambda pid: ProcessIdentity(pid=pid, create_time=200.0, cmdline=()),
        )
        is False
    )


# ---------------------------------------------------------------------------
# B2-02: OS-backed interprocess lock prevents TOCTOU double-acquisition
# ---------------------------------------------------------------------------


def test_b2_02_concurrent_acquire_pid_lock_strictly_single_winner(
    tmp_path: Path, monkeypatch: Any
) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    pid_path = repo / ".ops" / "autopilot_daemon.pid"

    # Simulate two distinct OS PIDs competing to acquire the same lockfile.
    orig_getpid = daemon_supervisor.os.getpid
    orig_build = daemon_supervisor.build_pid_lock_payload
    real_reclaim = daemon_supervisor.reclaim_stale_lockfile
    barrier = threading.Barrier(2)

    pid_map = {threading.get_ident(): orig_getpid()}
    tls = threading.local()

    def _fake_getpid() -> int:
        return getattr(tls, "fake_pid", orig_getpid())

    def _barrier_reclaim(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # Only pause when inside acquire_pid_lock with a fake_pid assigned.
        if hasattr(tls, "fake_pid"):
            # Even with a slow inspect inside the mutex, the second thread cannot enter until
            # the first finishes writing the lockfile and releases the OS mutex.
            time.sleep(0.05)
        return real_reclaim(*args, **kwargs)

    def _fake_identity(pid: int) -> ProcessIdentity:
        return ProcessIdentity(
            pid=pid,
            create_time=500.0 + float(pid),
            cmdline=("python", "-m", "fractalpus", "autopilot", "start", "--repo", str(repo)),
        )

    monkeypatch.setattr(daemon_supervisor.os, "getpid", _fake_getpid)
    monkeypatch.setattr(daemon_supervisor, "reclaim_stale_lockfile", _barrier_reclaim)
    monkeypatch.setattr(
        daemon_supervisor,
        "build_pid_lock_payload",
        lambda pid, **kw: orig_build(pid, **kw),
    )

    results: list[dict[str, Any]] = []
    lock = threading.Lock()
    alive_pids = {11111, 22222}

    def _runner(fake_pid: int) -> None:
        tls.fake_pid = fake_pid
        sup = AutopilotDaemonSupervisor(
            repo_dir=repo,
            subsystems=("stigmergic_reaper",),
            governor=_healthy_governor(repo),
            pid_alive_checker=lambda pid: pid in alive_pids,
            identity_fn=_fake_identity,
            clock=lambda: 1000.0,
        )
        barrier.wait(timeout=3.0)
        res = sup.acquire_pid_lock().to_dict()
        with lock:
            results.append(res)

    t1 = threading.Thread(target=_runner, args=(11111,))
    t2 = threading.Thread(target=_runner, args=(22222,))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(results) == 2
    winners = [r for r in results if not r["already_running"]]
    losers = [r for r in results if r["already_running"]]
    assert len(winners) == 1
    assert len(losers) == 1
    assert losers[0]["pid"] == winners[0]["pid"]
    assert pid_path.exists()
    persisted = json.loads(pid_path.read_text(encoding="utf-8"))
    assert persisted["pid"] == winners[0]["pid"]
    _ = pid_map


def test_b2_02_interprocess_file_lock_times_out_when_held(tmp_path: Path) -> None:
    mutex = tmp_path / "test.pid.mutex"
    entered = threading.Event()
    release = threading.Event()

    def _holder() -> None:
        with interprocess_file_lock(mutex, timeout_sec=2.0):
            entered.set()
            release.wait(timeout=3.0)

    t = threading.Thread(target=_holder)
    t.start()
    assert entered.wait(timeout=2.0)
    try:
        try:
            with interprocess_file_lock(mutex, timeout_sec=0.15):
                raise AssertionError("Second lock acquisition should have timed out")
        except TimeoutError:
            pass
    finally:
        release.set()
        t.join(timeout=2.0)

    # Mutex file stays in place (never unlinked) and can be reacquired cleanly.
    assert mutex.exists()
    with interprocess_file_lock(mutex, timeout_sec=1.0):
        pass


# ---------------------------------------------------------------------------
# Stale in-flight heartbeat lease eviction
# ---------------------------------------------------------------------------


def test_expired_in_flight_thread_lease_evicted_and_recovers_ok(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        subsystems=("stigmergic_reaper",),
        governor=_healthy_governor(repo),
        clock=lambda: 1000.0,
    )

    started_evt = threading.Event()
    release_evt = threading.Event()

    def _hung_worker() -> None:
        started_evt.set()
        release_evt.wait(timeout=5.0)

    t = threading.Thread(target=_hung_worker, daemon=True)
    t.start()
    assert started_evt.wait(timeout=2.0)

    cancel_evt = threading.Event()
    old_state: dict[str, Any] = {
        "name": "stigmergic_reaper",
        "thread": t,
        "t0_mono": time.monotonic() - 120.0,
        "lease_ttl_s": 60.0,
        "lease_expires_mono": time.monotonic() - 60.0,
        "cancel_event": cancel_evt,
        "evicted": False,
    }
    sup._in_flight["stigmergic_reaper"] = old_state

    try:
        evicted = sup.evict_expired_in_flight("stigmergic_reaper")
        assert evicted == ["stigmergic_reaper"]
        assert cancel_evt.is_set() is True
        assert old_state["evicted"] is True
        assert "stigmergic_reaper" not in sup._in_flight
        health = sup.lease_health()
        assert health["evicted_counts"]["stigmergic_reaper"] == 1
        assert health["total_evicted"] == 1

        # Subsequent tick runs cleanly instead of staying stuck at previous_execution_still_running.
        sup._subsystem_handlers = lambda: {
            "stigmergic_reaper": lambda *, dry_run=False: {"ok": True, "status": "ok"}
        }
        tick = sup.tick(dry_run=True, force_all=True)
        rec = tick["subsystems"]["stigmergic_reaper"]
        assert rec["ok"] is True
        assert rec["status"] == "dry_run"
        assert rec["summary"]["recovered_after_lease_evictions"] == 1
    finally:
        release_evt.set()
        t.join(timeout=2.0)


# ---------------------------------------------------------------------------
# Tick latency: cached git worktree probe
# ---------------------------------------------------------------------------


def test_fast_worktree_probe_caches_within_ttl(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".ops").mkdir(parents=True)

    now = [1000.0]
    calls = [0]

    def _fake_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(cmd, list) and "worktree" in cmd:
            calls[0] += 1
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="worktree /repo\nworktree /repo-wt1\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(daemon_supervisor.subprocess, "run", _fake_run)
    sup = AutopilotDaemonSupervisor(
        repo_dir=repo,
        subsystems=("stigmergic_reaper",),
        clock=lambda: now[0],
    )

    assert sup.evaluate_backpressure()["active_worktrees"] == 2
    assert calls[0] == 1

    # Repeated ticks inside 15s TTL reuse cached count.
    now[0] = 1005.0
    assert sup.evaluate_backpressure()["active_worktrees"] == 2
    assert calls[0] == 1

    # After 15s TTL expires, probe refreshes.
    now[0] = 1020.0
    assert sup.evaluate_backpressure()["active_worktrees"] == 2
    assert calls[0] == 2
