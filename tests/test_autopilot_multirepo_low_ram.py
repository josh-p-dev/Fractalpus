"""Live tests for Issue #4700: Unified Multi-Repo Single-Process Autopilot Hub."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.autopilot.cross_os_proc import is_pid_alive
from fractalpus.autopilot.multi_repo_hub import (
    MultiRepoAutopilotHub,
    enroll_repo,
    get_process_rss_mb,
    inspect_hub_status,
    list_enrolled_repos,
    start_hub_daemon,
    stop_hub,
    unenroll_repo,
)


def _init_temp_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".ops").mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q"],
        cwd=str(path),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return path


def _run_cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cli", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )


def test_zero_invented_repo_cap_in_registry(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    for i in range(25):
        repo = tmp_path / f"repo_{i}"
        repo.mkdir()
        enroll_repo(repo, interval=5.0, dry_run=True, hub_dir=hub_dir)
    enrolled = list_enrolled_repos(hub_dir=hub_dir)
    assert len(enrolled) == 25


def test_fault_isolation_single_hub_three_repos(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repos = [_init_temp_repo(tmp_path / f"repo_{i}") for i in (1, 2, 3)]
    for r in repos:
        enroll_repo(r, interval=0.05, dry_run=True, subsystems=["heartbeat"], hub_dir=hub_dir)

    fault_repo_name = repos[1].name
    tick_calls: dict[str, int] = {r.name: 0 for r in repos}

    def _faulty_tick(repo_dir: Path, _entry: object) -> dict[str, object]:
        tick_calls[repo_dir.name] += 1
        if repo_dir.name == fault_repo_name:
            raise RuntimeError("injected_repo_2_boom")
        return {"status": "running", "last_errors": []}

    hub = MultiRepoAutopilotHub(hub_dir=hub_dir, poll_interval=0.05, tick_fn=_faulty_tick)
    receipts = hub.run_once()
    assert len(receipts) == 3

    hb1 = json.loads((repos[0] / ".ops" / "autopilot_daemon.json").read_text(encoding="utf-8"))
    hb2 = json.loads((repos[1] / ".ops" / "autopilot_daemon.json").read_text(encoding="utf-8"))
    hb3 = json.loads((repos[2] / ".ops" / "autopilot_daemon.json").read_text(encoding="utf-8"))

    assert hb1["hub_mode"] is True and hb1["status"] == "running" and hb1["tick_count"] == 1
    assert hb3["hub_mode"] is True and hb3["status"] == "running" and hb3["tick_count"] == 1
    assert hb2["hub_mode"] is True and hb2["status"] == "degraded" and hb2["tick_count"] == 1
    assert any("injected_repo_2_boom" in e for e in hb2["last_errors"])
    assert hb1["hub_pid"] == hb2["hub_pid"] == hb3["hub_pid"] == os.getpid()


def test_live_hub_daemon_three_repos_low_ram_and_clean_stop(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    env = os.environ.copy()
    env["FRACTALPUS_AUTOPILOT_HUB_DIR"] = str(hub_dir)

    repos = [_init_temp_repo(tmp_path / f"live_repo_{i}") for i in (1, 2, 3)]
    hub_pid: int | None = None

    try:
        pids: list[int] = []
        for r in repos:
            enroll_repo(
                r,
                interval=0.5,
                dry_run=True,
                subsystems=["heartbeat"],
                hub_dir=hub_dir,
            )
            res = start_hub_daemon(hub_dir=hub_dir, poll_interval=0.1, wait_timeout=8.0)
            assert res["ok"] is True, res
            pids.append(int(res["hub_pid"]))

        # All 3 repos MUST share ONE single OS PID
        assert len(set(pids)) == 1
        hub_pid = pids[0]
        assert is_pid_alive(hub_pid)

        # Wait briefly for all 3 repos to produce hub heartbeats
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            ready = 0
            for r in repos:
                hb_path = r / ".ops" / "autopilot_daemon.json"
                if hb_path.is_file():
                    data = json.loads(hb_path.read_text(encoding="utf-8"))
                    if data.get("hub_mode") is True and data.get("hub_pid") == hub_pid:
                        ready += 1
            if ready == 3:
                break
            time.sleep(0.2)

        for r in repos:
            hb_path = r / ".ops" / "autopilot_daemon.json"
            assert hb_path.is_file(), f"Missing hub heartbeat for {r}"
            hb = json.loads(hb_path.read_text(encoding="utf-8"))
            assert hb["hub_mode"] is True
            assert hb["hub_pid"] == hub_pid
            assert hb["tick_count"] >= 1

        rss_mb = get_process_rss_mb(hub_pid)
        assert rss_mb is not None and rss_mb > 0.0
        assert rss_mb < 250.0, f"Hub RSS too high: {rss_mb} MiB"

        status_proc = _run_cli(
            env,
            "autopilot",
            "status",
            "--repo",
            str(repos[0]),
            "--all-repos",
            "--json",
        )
        assert status_proc.returncode == 0, status_proc.stderr
        status_json = json.loads(status_proc.stdout)
        assert status_json["hub_mode"] is True
        assert status_json["hub_pid"] == hub_pid
        assert status_json["hub_alive"] is True
        assert status_json["enrolled_repos_count"] == 3
        assert len(status_json["enrolled_repos"]) == 3

        # Stop repo 1 and repo 2 -> hub MUST stay alive for repo 3
        stop1 = _run_cli(env, "autopilot", "stop", "--repo", str(repos[0]), "--json")
        assert stop1.returncode == 0
        assert json.loads(stop1.stdout)["remaining_enrolled_repos"] == 2
        assert is_pid_alive(hub_pid)

        stop2 = _run_cli(env, "autopilot", "stop", "--repo", str(repos[1]), "--json")
        assert stop2.returncode == 0
        assert json.loads(stop2.stdout)["remaining_enrolled_repos"] == 1
        assert is_pid_alive(hub_pid)

        # Stop repo 3 -> 0 remaining, hub shuts down cleanly
        stop3 = _run_cli(env, "autopilot", "stop", "--repo", str(repos[2]), "--json")
        assert stop3.returncode == 0
        stop3_json = json.loads(stop3.stdout)
        assert stop3_json["remaining_enrolled_repos"] == 0
        assert stop3_json["hub_stopped"] is True
        assert not is_pid_alive(hub_pid)
        hub_pid = None

        info = inspect_hub_status(hub_dir=hub_dir)
        assert info["hub_alive"] is False
        assert info["enrolled_repos_count"] == 0
    finally:
        for r in repos:
            unenroll_repo(r, hub_dir=hub_dir)
        stop_hub(timeout=3.0, hub_dir=hub_dir)
        if hub_pid is not None and is_pid_alive(hub_pid):
            pytest.fail(f"Orphan hub PID still alive after cleanup: {hub_pid}")
