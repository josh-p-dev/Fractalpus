"""Behavioral tests for heartbeat duplicate-L0 race guard, ci_triage_v2 @l0 routing, and release_train tag sync."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2, resolve_live_l0_cid
from fractalpus.autopilot.heartbeat_supervisor import HeartbeatSupervisorDaemon
from fractalpus.autopilot.subsystems.release_train import (
    STATE_REL_PATH,
    get_release_train_status,
    run_release_train_tick,
)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_heartbeat_skips_duplicate_l0_when_active_successor_card_exists(tmp_path: Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    old_cid = "b7d221fd-shift10"
    new_cid = "5038ac21-shift11"

    _write_json(
        shifts_dir / f"{old_cid}.json",
        {
            "cid": old_cid,
            "level": "L0",
            "role": "coordinator",
            "slot": "l0_shift10",
            "status": "active",
            "watchdog_zone": "RED",
            "compactions": 1,
        },
    )
    _write_json(
        shifts_dir / f"{new_cid}.json",
        {
            "cid": new_cid,
            "level": "L0",
            "role": "coordinator",
            "slot": "l0_shift11",
            "parent_cid": old_cid,
            "status": "active",
        },
    )

    spawned_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        spawned_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"conversation_id": "dup-cid"}', stderr="")

    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=tmp_path / "brain",
        subprocess_runner=fake_runner,
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "IDLE",
        use_jev=False,
        clock=lambda: 1_700_000_000.0,
    )

    res = daemon.run_once()
    skip_events = [
        e for e in res["actions"]
        if e.get("reason") == "rotation_already_in_progress" and e.get("cid") == old_cid
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["existing_successor_cid"] == new_cid
    assert skip_events[0]["match_source"] == "active_successor_card"
    assert not any("launch-one" in cmd for cmd in spawned_cmds)


def test_heartbeat_skips_duplicate_l0_when_bus_directory_already_rebound(tmp_path: Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    old_cid = "b7d221fd-shift10"
    new_cid = "5038ac21-shift11"

    _write_json(
        shifts_dir / f"{old_cid}.json",
        {
            "cid": old_cid,
            "level": "L0",
            "role": "coordinator",
            "slot": "l0_shift10",
            "status": "active",
            "watchdog_zone": "RED",
            "compactions": 1,
        },
    )
    _write_json(
        tmp_path / ".ops" / "bus_directory.json",
        {
            "entries": {
                "@l0": {
                    "conversation_id": new_cid,
                    "level": "L0",
                    "role": "coordinator",
                }
            }
        },
    )

    spawned_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        spawned_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"conversation_id": "dup-cid"}', stderr="")

    daemon = HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=tmp_path / "brain",
        subprocess_runner=fake_runner,
        active_process_checker=lambda _wt: False,
        live_state_checker=lambda _cid: "IDLE",
        use_jev=False,
        clock=lambda: 1_700_000_000.0,
    )

    res = daemon.run_once()
    skip_events = [
        e for e in res["actions"]
        if e.get("reason") == "rotation_already_in_progress" and e.get("cid") == old_cid
    ]
    assert len(skip_events) == 1
    assert skip_events[0]["existing_successor_cid"] == new_cid
    assert skip_events[0]["match_source"] == "bus_directory_l0_rebound"
    assert not any("launch-one" in cmd for cmd in spawned_cmds)


def test_ci_triage_v2_resolves_live_l0_parent_and_caches_worktree_list(tmp_path: Path) -> None:
    live_l0 = "5038ac21-a978-4a82-8fd4-6eb8c762cbea"
    _write_json(
        tmp_path / ".ops" / "bus_directory.json",
        {"entries": {"@l0": {"conversation_id": live_l0, "level": "L0"}}},
    )
    assert resolve_live_l0_cid(tmp_path) == live_l0

    prs_payload = [
        {
            "number": 3710,
            "headRefName": "feat/pr-3710",
            "headRefOid": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "statusCheckRollup": [
                {
                    "name": "pytest",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/101/job/201",
                }
            ],
            "files": [{"path": "fractalpus/a.py"}],
        },
        {
            "number": 3711,
            "headRefName": "feat/pr-3711",
            "headRefOid": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "statusCheckRollup": [
                {
                    "name": "ruff",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/org/repo/actions/runs/102/job/202",
                }
            ],
            "files": [{"path": "fractalpus/b.py"}],
        },
    ]

    worktree_calls = 0
    launch_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        nonlocal worktree_calls
        if cmd[:3] == ["gh", "pr", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(prs_payload), stderr="")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="FAILED tests/test_x.py::test_ok", stderr="")
        if "worktree" in cmd and "list" in cmd:
            worktree_calls += 1
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "launch-sniper" in cmd:
            launch_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    sniper = CITriageSniperV2(
        repo_root=tmp_path,
        subprocess_runner=fake_runner,
        comms_emitter=lambda *_a, **_kw: {"ok": True},
        use_jev=False,
        clock=lambda: 1_700_000_000.0,
    )
    res = sniper.run_once()
    assert res["ok"] is True
    assert len(launch_cmds) == 2
    assert worktree_calls == 1
    for cmd in launch_cmds:
        assert "--parent-cid" in cmd
        idx = cmd.index("--parent-cid")
        assert cmd[idx + 1] == live_l0


def test_release_train_reconciles_stale_state_to_newer_published_tag(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Bot")

    (repo / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "5.3.7"\n', encoding="utf-8")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: initial 5.3.5")
    sha_535 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v5.3.5")

    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix: intermediate")

    (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: release 5.3.7")
    sha_537 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v5.3.7")

    (repo / "app.py").write_text("x = 4\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: post-5.3.7 change")

    _write_json(
        repo / ".ops" / "fractalpus.json",
        {
            "release_train": {
                "enabled": True,
                "min_commits": 3,
                "cooldown_minutes": 0,
                "require_green_ci": False,
            }
        },
    )
    _write_json(
        repo / STATE_REL_PATH,
        {
            "last_released_version": "5.3.5",
            "last_released_sha": sha_535,
            "last_tag": "v5.3.7",
        },
    )

    status = get_release_train_status(repo, base_ref="HEAD")
    assert status["ok"] is True
    assert status["last_released_version"] == "5.3.7"
    assert status["last_released_sha"] == sha_537
    assert status["unreleased_commits"] == 1
    assert status["user_facing_commits"] == 1
    assert status["next_version"] == "5.3.8"

    tick = run_release_train_tick(repo, dry_run=True, base_ref="HEAD")
    assert tick["ok"] is True
    assert tick["last_released_version"] == "5.3.7"
    assert tick["last_released_sha"] == sha_537
    assert tick["unreleased_commits"] == 1
    assert tick["skip_reason"] == "threshold_not_met"
