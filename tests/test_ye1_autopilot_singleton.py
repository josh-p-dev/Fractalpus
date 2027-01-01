"""Behavioral tests for YE-1 (#7562): Pure-Blood Hub PID recognition & singleton guard."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.autopilot.native_hub_bridge import (
    NATIVE_DAEMON_ENGINE,
    inspect_hub_pid_lock,
    reclaim_stale_hub_pid_lock,
    start_preferred_hub_daemon,
)


def _write_hub_pid(
    pid_path: Path,
    *,
    pid: int = 249352,
    engine: str = NATIVE_DAEMON_ENGINE,
    cmdline: list[str] | None = None,
) -> None:
    payload = {
        "pid": pid,
        "started_utc": "epoch:1798768583",
        "started_epoch": 1798768583,
        "cmdline": cmdline if cmdline is not None else ["fractalpus-native", "autopilot", "hub-run"],
        "repo_dir": "",
        "platform": "win32",
        "engine": engine,
    }
    pid_path.write_text(json.dumps(payload), encoding="utf-8")


def _fake_identity(cmdline: list[str]) -> SimpleNamespace:
    return SimpleNamespace(cmdline=cmdline, create_time=None)


def test_inspect_hub_pid_lock_matches_native_blood_short_marker(tmp_path: Path) -> None:
    pid_path = tmp_path / "autopilot_hub.pid"
    state_path = tmp_path / "autopilot_hub.json"
    _write_hub_pid(pid_path, pid=249352)

    live_cmd = [
        str(tmp_path / "bin" / "fractalpus-native.exe"),
        "autopilot",
        "hub-run",
        "--hub-state",
        str(state_path),
        "--interval",
        "5.0",
    ]
    res = inspect_hub_pid_lock(
        pid_path,
        pid_alive_fn=lambda pid: pid == 249352,
        identity_fn=lambda _pid: _fake_identity(live_cmd),
    )

    assert res["active"] is True
    assert res["pid"] == 249352
    assert res["engine"] == NATIVE_DAEMON_ENGINE
    assert res["status"] == "active"
    assert res["reason"] == "native_blood_marker_match"


def test_reclaim_stale_hub_pid_lock_preserves_live_native_hub(tmp_path: Path) -> None:
    pid_path = tmp_path / "autopilot_hub.pid"
    _write_hub_pid(pid_path, pid=249352)

    live_cmd = [
        "fractalpus-nativew.exe",
        "autopilot",
        "hub-run",
        "--interval",
        "5.0",
    ]
    res = reclaim_stale_hub_pid_lock(
        pid_path,
        pid_alive_fn=lambda pid: pid == 249352,
        identity_fn=lambda _pid: _fake_identity(live_cmd),
    )

    assert res["reclaimed"] is False
    assert res["active_pid"] == 249352
    assert pid_path.is_file()


def test_inspect_hub_pid_lock_rejects_unrelated_reused_pid(tmp_path: Path) -> None:
    pid_path = tmp_path / "autopilot_hub.pid"
    _write_hub_pid(pid_path, pid=249352)

    res = inspect_hub_pid_lock(
        pid_path,
        pid_alive_fn=lambda pid: pid == 249352,
        identity_fn=lambda _pid: _fake_identity(["python.exe", "unrelated_script.py"]),
    )

    assert res["active"] is False
    assert res["pid"] is None
    assert res["status"] == "pid_reused_cmdline_mismatch"


def test_reclaim_stale_hub_pid_lock_removes_dead_pid_file(tmp_path: Path) -> None:
    pid_path = tmp_path / "autopilot_hub.pid"
    _write_hub_pid(pid_path, pid=999999)

    res = reclaim_stale_hub_pid_lock(
        pid_path,
        pid_alive_fn=lambda _pid: False,
        identity_fn=lambda _pid: None,
    )

    assert res["reclaimed"] is True
    assert not pid_path.exists()


def test_start_preferred_hub_daemon_skips_spawn_when_native_hub_active(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    hub_dir.mkdir()
    pid_path = hub_dir / "autopilot_hub.pid"
    state_path = hub_dir / "autopilot_hub.json"
    _write_hub_pid(pid_path, pid=249352)

    fake_bin = tmp_path / "fractalpus-native.exe"
    fake_bin.write_bytes(b"")

    with (
        patch(
            "fractalpus.autopilot.native_hub_bridge.select_hub_daemon_engine",
            return_value={
                "engine": NATIVE_DAEMON_ENGINE,
                "used_native": True,
                "binary_path": str(fake_bin),
                "fallback_reason": None,
            },
        ),
        patch(
            "fractalpus.autopilot.native_hub_bridge.reclaim_stale_hub_pid_lock",
            return_value={
                "reclaimed": False,
                "active_pid": 249352,
                "inspection": {"data": {"started_utc": "epoch:1798768583"}},
            },
        ),
        patch(
            "fractalpus.autopilot.heartbeat_cells.watchdog_v2.spawn_detached_autopilot"
        ) as mock_spawn,
    ):
        result = start_preferred_hub_daemon(
            state_path=state_path,
            hub_dir=hub_dir,
            native_bin=fake_bin,
        )

    mock_spawn.assert_not_called()
    assert result["ok"] is True
    assert result["already_running"] is True
    assert result["pid"] == 249352
    assert result["hub_pid"] == 249352
    assert result["engine"] == NATIVE_DAEMON_ENGINE
    assert result["status"] == "running"
