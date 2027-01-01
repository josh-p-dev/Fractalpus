"""Behavioral tests for CQ-2 (#8370): supervisor_reconciler extraction & delegation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.autopilot.supervisor_reconciler import (
    DesiredDaemonSpec,
    SupervisorReconciler,
    safe_exact_pid_kill,
    validate_exact_numeric_pid,
)


def _write_pid_lock(pid_path: Path, pid: int, repo_dir: Path) -> None:
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": pid,
        "repo_dir": str(repo_dir),
        "started_utc": "2027-01-01T00:00:00Z",
    }
    pid_path.write_text(json.dumps(payload), encoding="utf-8")


def test_dead_pid_stale_lock_heals_and_resurrects_once_with_backoff(tmp_path: Path) -> None:
    pid_path = tmp_path / ".ops" / "autopilot_daemon.pid"
    _write_pid_lock(pid_path, 99999, tmp_path)

    now = [1000.0]
    spawned: list[int] = []
    alive_pids: set[int] = set()

    def fake_spawn() -> dict[str, Any]:
        new_pid = 40000 + len(spawned)
        spawned.append(new_pid)
        return {"pid": new_pid}

    reconciler = SupervisorReconciler(
        pid_alive_fn=lambda pid: pid in alive_pids,
        identity_fn=lambda _pid: None,
        clock=lambda: now[0],
        base_backoff_sec=5.0,
        max_backoff_sec=60.0,
        backoff_multiplier=2.0,
    )
    spec = DesiredDaemonSpec(
        name="autopilot",
        pid_path=pid_path,
        expected_repo_dir=tmp_path,
    )

    # First reconcile: dead PID + stale lock -> heals lock and spawns exactly 1 replacement.
    action1 = reconciler.reconcile_one(spec, spawn_fn=fake_spawn)
    assert action1.action == "resurrected"
    assert action1.stale_lock_healed is True
    assert action1.previous_pid == 99999
    assert action1.new_pid == 40000
    assert action1.duplicate_spawns == 0
    assert spawned == [40000]
    assert not pid_path.exists()

    # Immediate retry while still dead: respects backoff (does not respawn).
    now[0] = 1002.0
    action2 = reconciler.reconcile_one(spec, spawn_fn=fake_spawn)
    assert action2.action == "backoff_waiting"
    assert action2.backoff_sec > 0.0
    assert action2.duplicate_spawns == 0
    assert spawned == [40000]

    # After backoff elapses: spawns exactly 1 more replacement and doubles backoff.
    now[0] = 1006.0
    action3 = reconciler.reconcile_one(spec, spawn_fn=fake_spawn)
    assert action3.action == "resurrected"
    assert action3.new_pid == 40001
    assert action3.duplicate_spawns == 0
    assert spawned == [40000, 40001]

    # Verify second backoff window is 10s (5 * 2^1).
    now[0] = 1015.0
    action4 = reconciler.reconcile_one(spec, spawn_fn=fake_spawn)
    assert action4.action == "backoff_waiting"
    assert action4.duplicate_spawns == 0


def test_healthy_live_pid_is_left_untouched(tmp_path: Path) -> None:
    pid_path = tmp_path / ".ops" / "autopilot_daemon.pid"
    _write_pid_lock(pid_path, 12345, tmp_path)

    spawn_calls = 0

    def fake_spawn() -> int:
        nonlocal spawn_calls
        spawn_calls += 1
        return 54321

    reconciler = SupervisorReconciler(
        pid_alive_fn=lambda pid: pid == 12345,
        identity_fn=lambda _pid: None,
        clock=lambda: 2000.0,
    )
    spec = DesiredDaemonSpec(
        name="autopilot",
        pid_path=pid_path,
        expected_repo_dir=tmp_path,
    )
    action = reconciler.reconcile_one(spec, spawn_fn=fake_spawn)
    assert action.action == "healthy"
    assert action.previous_pid == 12345
    assert action.new_pid is None
    assert action.stale_lock_healed is False
    assert action.duplicate_spawns == 0
    assert spawn_calls == 0
    assert pid_path.exists()


def test_exact_numeric_pid_kill_safety(monkeypatch: Any) -> None:
    for bad in (None, False, True, 0, -1, -999, 3.14, "", "python.exe", "123abc", 0x80000000):
        assert validate_exact_numeric_pid(bad) is None
        res = safe_exact_pid_kill(bad)
        assert res["ok"] is False
        assert res["killed"] is False
        assert res["reason"] == "invalid_pid"

    assert validate_exact_numeric_pid(4242) == 4242
    assert validate_exact_numeric_pid("4242") == 4242

    captured: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        captured.append(cmd)
        return type("Res", (), {"returncode": 0})()

    monkeypatch.setattr(subprocess, "run", fake_run)
    win_res = safe_exact_pid_kill(4242, platform="win32")
    assert win_res["ok"] is True
    assert win_res["pid"] == 4242
    assert captured == [["taskkill", "/F", "/PID", "4242"]]
    assert "/IM" not in captured[0]

    killed_pids: list[int] = []
    fn_res = safe_exact_pid_kill(7777, kill_fn=lambda p: (killed_pids.append(p), True)[1])
    assert fn_res["ok"] is True
    assert killed_pids == [7777]


def test_daemon_supervisor_delegates_to_supervisor_reconciler(tmp_path: Path) -> None:
    pid_path = tmp_path / ".ops" / "autopilot_daemon.pid"
    _write_pid_lock(pid_path, 88888, tmp_path)

    supervisor = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        pid_path=pid_path,
        pid_alive_checker=lambda _pid: False,
        identity_fn=lambda _pid: None,
        clock=lambda: 5000.0,
    )
    assert isinstance(supervisor._reconciler, SupervisorReconciler)

    spawned: list[int] = []
    result = supervisor.reconcile_desired_state(
        spawn_fn=lambda: (spawned.append(60001), {"pid": 60001})[1]
    )
    assert result["action"] == "resurrected"
    assert result["stale_lock_healed"] is True
    assert result["new_pid"] == 60001
    assert result["duplicate_spawns"] == 0
    assert spawned == [60001]


def test_supervisor_reconciler_loc_under_500() -> None:
    reconciler_path = (
        Path(__file__).resolve().parents[1]
        / "fractalpus"
        / "autopilot"
        / "supervisor_reconciler.py"
    )
    loc = len(reconciler_path.read_text(encoding="utf-8").splitlines())
    assert loc <= 500, f"supervisor_reconciler.py is {loc} LOC (must be <= 500)"
