"""SING-10A (#9760): autopilot_hub.pid cold-boot race, 0-byte log & clean RSS/age recycling."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

from fractalpus.autopilot import multi_repo_hub as hub_mod
from fractalpus.autopilot.cross_os_proc import (
    atomic_write_lockfile,
    build_pid_lock_payload,
)
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    list_enrolled_repos,
    resolve_hub_paths,
    start_hub_daemon,
)


class _FakeProc:
    def __init__(self, pid: int) -> None:
        self.pid = pid

    def poll(self) -> int | None:
        return None


def test_concurrent_start_hub_daemon_single_owner_under_2s(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".ops"
    paths = resolve_hub_paths(hub_dir=hub_dir)
    spawn_calls: list[int] = []
    spawn_lock = threading.Lock()

    def _fake_spawn(cmd: list[str], *, cwd: Path, silent_no_window: bool = True) -> tuple[_FakeProc, dict[str, Any]]:
        del cmd, cwd, silent_no_window
        with spawn_lock:
            fake_pid = 424200 + len(spawn_calls)
            spawn_calls.append(fake_pid)
        # Simulate child acquiring pid lock promptly
        payload = build_pid_lock_payload(
            pid=fake_pid,
            extra={"hub_mode": True, "state_path": str(paths["state"])},
        )
        atomic_write_lockfile(paths["pid"], payload)
        return _FakeProc(fake_pid), {"spawned": True}

    results: list[dict[str, Any]] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            results.append(start_hub_daemon(hub_dir=hub_dir, wait_timeout=1.5))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t0 = time.monotonic()
    with (
        mock.patch(
            "fractalpus.autopilot.heartbeat_cells.watchdog_v2.spawn_detached_autopilot",
            side_effect=_fake_spawn,
        ),
        mock.patch(
            "fractalpus.autopilot.cross_os_proc.is_pid_alive",
            side_effect=lambda pid: pid in spawn_calls,
        ),
    ):
        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3.0)
    elapsed = time.monotonic() - t0

    assert not errors
    assert elapsed < 2.0, f"concurrent cold-boot took {elapsed:.3f}s (>= 2.0s)"
    assert len(results) == 4
    assert len(spawn_calls) == 1, f"expected 1 spawned owner, got {spawn_calls}"
    assert all(r["ok"] is True for r in results)
    assert len({r["hub_pid"] for r in results}) == 1
    assert sum(1 for r in results if not r["already_running"]) == 1
    assert sum(1 for r in results if r["already_running"]) == 3
    assert paths["log"].is_file()
    assert paths["log"].stat().st_size > 0


def test_stale_dead_pid_lock_auto_recovery(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".ops"
    paths = resolve_hub_paths(hub_dir=hub_dir)
    paths["dir"].mkdir(parents=True, exist_ok=True)
    stale_pid = 999991
    atomic_write_lockfile(paths["pid"], {"pid": stale_pid, "hub_mode": True})

    def _fake_spawn(cmd: list[str], *, cwd: Path, silent_no_window: bool = True) -> tuple[_FakeProc, dict[str, Any]]:
        del cmd, cwd, silent_no_window
        new_pid = 434300
        atomic_write_lockfile(
            paths["pid"],
            build_pid_lock_payload(pid=new_pid, extra={"hub_mode": True}),
        )
        return _FakeProc(new_pid), {"spawned": True}

    with (
        mock.patch(
            "fractalpus.autopilot.heartbeat_cells.watchdog_v2.spawn_detached_autopilot",
            side_effect=_fake_spawn,
        ),
        mock.patch(
            "fractalpus.autopilot.cross_os_proc.is_pid_alive",
            side_effect=lambda pid: pid == 434300,
        ),
    ):
        res = start_hub_daemon(hub_dir=hub_dir, wait_timeout=1.5)

    assert res["ok"] is True
    assert res["stale_pid_cleaned"] is True
    assert res["hub_pid"] == 434300
    assert paths["log"].is_file()
    assert paths["log"].stat().st_size > 0
    log_text = paths["log"].read_text(encoding="utf-8")
    assert "stale_pid_cleaned=True" in log_text


def test_hub_run_forever_rss_recycle_preserves_state_and_removes_pid(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".ops"
    repo_dir = tmp_path / "repo_alpha"
    repo_dir.mkdir(parents=True)
    enroll_repo(repo_dir, hub_dir=hub_dir, interval=0.05)

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        poll_interval=0.05,
        tick_fn=lambda _r, _e: {"status": "running"},
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
        max_rss_mb=128.0,
    )

    with mock.patch.object(hub_mod, "get_process_rss_mb", return_value=256.5):
        res = hub.run_forever(max_cycles=10)

    assert res["ok"] is True
    assert res["status"] == "recycled"
    assert res["recycled"] is True
    assert "rss_exceeded:256.5>=128.0" == res["recycle_reason"]
    assert res["cycles"] == 1
    assert not hub.paths["pid"].exists()
    assert hub.paths["log"].is_file()
    assert hub.paths["log"].stat().st_size > 0
    log_text = hub.paths["log"].read_text(encoding="utf-8")
    assert "hub started" in log_text
    assert "hub recycling cleanly" in log_text
    assert "rss_exceeded" in log_text

    # State preserved without dropping enrolled repo
    enrolled = list_enrolled_repos(hub_dir=hub_dir)
    assert len(enrolled) == 1
    assert enrolled[0]["repo_dir"] == str(repo_dir.resolve())
    saved = json.loads(hub.paths["state"].read_text(encoding="utf-8"))
    assert saved["last_recycle_reason"] == "rss_exceeded:256.5>=128.0"
    assert saved["last_recycle_cycles"] == 1


def test_hub_run_forever_age_recycle_preserves_state_and_removes_pid(tmp_path: Path) -> None:
    hub_dir = tmp_path / ".ops"
    repo_dir = tmp_path / "repo_beta"
    repo_dir.mkdir(parents=True)
    enroll_repo(repo_dir, hub_dir=hub_dir, interval=0.05)

    hub = MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        poll_interval=0.05,
        tick_fn=lambda _r, _e: {"status": "running"},
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
        max_age_seconds=0.001,
    )
    hub._started_monotonic = time.monotonic() - 10.0

    res = hub.run_forever(max_cycles=10)

    assert res["ok"] is True
    assert res["status"] == "recycled"
    assert res["recycled"] is True
    assert str(res["recycle_reason"]).startswith("age_exceeded:")
    assert res["cycles"] == 1
    assert not hub.paths["pid"].exists()
    assert hub.paths["log"].is_file()
    assert hub.paths["log"].stat().st_size > 0
    enrolled = list_enrolled_repos(hub_dir=hub_dir)
    assert len(enrolled) == 1
    assert enrolled[0]["repo_dir"] == str(repo_dir.resolve())
