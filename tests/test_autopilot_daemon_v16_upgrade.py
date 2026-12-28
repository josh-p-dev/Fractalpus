"""Behavioral tests for V16-1: WinError 183 wheel isolation, non-blocking async ticks, and lockfile sync."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.daemon_supervisor import AutopilotDaemonSupervisor
from fractalpus.local_self_upgrade import build_wheel_once
from fractalpus.upgrade_cells.local_main_sync import sync_ops_lockfile


def test_build_wheel_once_isolates_build_dirs_via_dist_extra_config(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify build_wheel_once passes isolated per-invocation build-base and bdist-dir."""
    repo = tmp_path / "repo"
    repo.mkdir()
    wheel_dir = tmp_path / "wheels"
    captured: dict[str, Any] = {}

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env") or {}
        cfg_path = Path(env["DIST_EXTRA_CONFIG"])
        captured["cfg_exists"] = cfg_path.is_file()
        captured["cfg_text"] = cfg_path.read_text(encoding="utf-8")
        captured["cmd"] = list(cmd)
        whl = wheel_dir / "fractalpus-5.3.7-py3-none-any.whl"
        whl.write_bytes(b"fake-wheel-bytes")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    res = build_wheel_once(repo, wheel_dir)

    assert captured["cfg_exists"] is True
    assert "[build]" in captured["cfg_text"]
    assert "build-base =" in captured["cfg_text"]
    assert "[bdist_wheel]" in captured["cfg_text"]
    assert "bdist-dir =" in captured["cfg_text"]
    assert str(repo / "build") not in captured["cfg_text"]
    assert res["wheel_name"] == "fractalpus-5.3.7-py3-none-any.whl"


def test_tick_runs_local_self_upgrade_async_without_blocking_siblings(tmp_path: Path) -> None:
    """Slow local_self_upgrade must not stall tick() or starve sibling subsystems."""
    release_evt = threading.Event()
    started_evt = threading.Event()

    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=["heartbeat", "local_self_upgrade"],
        cadences={"heartbeat": 0.0, "local_self_upgrade": 60.0},
    )
    sup._async_grace_seconds = 0.02

    def _fast_heartbeat(*, dry_run: bool) -> dict[str, Any]:
        _ = dry_run
        return {"ok": True, "heartbeat": "alive"}

    def _slow_upgrade(*, dry_run: bool) -> dict[str, Any]:
        _ = dry_run
        started_evt.set()
        release_evt.wait(timeout=5.0)
        return {"ok": True, "upgraded": True}

    sup._subsystem_handlers = lambda: {  # type: ignore[method-assign]
        "heartbeat": _fast_heartbeat,
        "local_self_upgrade": _slow_upgrade,
    }

    t0 = time.perf_counter()
    tick1 = sup.tick(dry_run=False, force_all=True)
    elapsed1 = time.perf_counter() - t0

    assert started_evt.wait(timeout=2.0)
    assert elapsed1 < 1.0, f"tick1 blocked for {elapsed1:.2f}s"
    assert tick1["status"] == "running"
    assert tick1["subsystems"]["heartbeat"]["ok"] is True
    assert tick1["subsystems"]["local_self_upgrade"]["ok"] is True
    assert tick1["subsystems"]["local_self_upgrade"]["status"] == "running_async"

    # Second tick while still running: stays non-blocking and healthy
    tick2 = sup.tick(dry_run=False, force_all=False)
    assert tick2["status"] == "running"
    assert tick2["subsystems"]["local_self_upgrade"]["status"] == "running_async"
    assert tick2["subsystems"]["heartbeat"]["ok"] is True

    # Let the background upgrade complete, then verify next tick harvests its receipt
    release_evt.set()
    deadline = time.perf_counter() + 2.0
    while time.perf_counter() < deadline:
        pending = sup._async_pending.get("local_self_upgrade")
        if pending is None or pending["done"].is_set():
            break
        time.sleep(0.01)

    tick3 = sup.tick(dry_run=False, force_all=False)
    assert tick3["status"] == "running"
    assert tick3["subsystems"]["local_self_upgrade"]["ok"] is True
    assert tick3["subsystems"]["local_self_upgrade"]["status"] == "ok"
    assert tick3["subsystems"]["local_self_upgrade"]["summary"]["upgraded"] is True


def test_sync_ops_lockfile_updates_version_and_commit_sha(tmp_path: Path) -> None:
    """sync_ops_lockfile updates .ops/fractalpus.lock.json atomically when present."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    lock_path = ops_dir / "fractalpus.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "installed_version": "4.0.0",
                "repo": "josh-p-dev/Fractalpus",
                "ref": "v4.0.0",
                "commit_sha": "oldsha",
            }
        ),
        encoding="utf-8",
    )

    res = sync_ops_lockfile(tmp_path, installed_version="5.3.7", commit_sha="2f384551")
    assert res["ok"] is True
    assert res["updated"] is True

    updated = json.loads(lock_path.read_text(encoding="utf-8"))
    assert updated["installed_version"] == "5.3.7"
    assert updated["previous_version"] == "4.0.0"
    assert updated["ref"] == "v5.3.7"
    assert updated["commit_sha"] == "2f384551"
    assert updated["repo"] == "josh-p-dev/Fractalpus"
    assert "updated_utc" in updated


def test_sync_ops_lockfile_noop_when_absent(tmp_path: Path) -> None:
    """sync_ops_lockfile is a clean no-op when .ops/fractalpus.lock.json does not exist."""
    res = sync_ops_lockfile(tmp_path, installed_version="5.3.7", commit_sha="2f384551")
    assert res["ok"] is True
    assert res["updated"] is False
    assert res["reason"] == "lockfile_not_present"
