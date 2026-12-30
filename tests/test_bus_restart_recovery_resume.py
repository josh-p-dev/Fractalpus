"""Behavioral and live CLI entrypoint tests for ``fractalpus bus-resume``."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from fractalpus.bus.restart_recovery import WorktreeInfo, run_bus_resume
from fractalpus.commands import discover_commands
from fractalpus.commands.bus_resume_cmd import cmd_bus_resume, register_parser


def _stage_synthetic_fleet(tmp_path: Path, now: float) -> tuple[Path, Path, str]:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    brain_dir = tmp_path / "brain"
    wt_zombie = str(tmp_path / "wt-zombie")

    # 1. Zombie /swarm L3 shift card + transcript ending in SYSTEM_MESSAGE (no PLANNER_RESPONSE)
    zombie_card = {
        "conversation_id": "cid-zombie-l3",
        "level": "L3",
        "role": "l3-impl",
        "slot": "slot-3",
        "parent_cid": "cid-l0",
        "worktree": wt_zombie,
        "status": "active",
        "swarm_active": True,
        "updated_at": now - 900,
    }
    (shifts_dir / "cid-zombie-l3.json").write_text(
        json.dumps(zombie_card), encoding="utf-8"
    )
    zombie_logs = brain_dir / "cid-zombie-l3" / ".system_generated" / "logs"
    zombie_logs.mkdir(parents=True)
    (zombie_logs / "transcript.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"step_type": "PLANNER_RESPONSE", "timestamp": now - 950}),
                json.dumps({"step_type": "SYSTEM_MESSAGE", "timestamp": now - 900}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 2. Stalled L2 shift card
    stalled_card = {
        "conversation_id": "cid-stalled-l2",
        "level": "L2",
        "role": "l2-coord",
        "parent_cid": "cid-l0",
        "status": "active",
        "updated_at": now - 600,
    }
    (shifts_dir / "cid-stalled-l2.json").write_text(
        json.dumps(stalled_card), encoding="utf-8"
    )

    # 3. Healthy L1 shift card
    healthy_card = {
        "conversation_id": "cid-healthy-l1",
        "level": "L1",
        "role": "l1-lead",
        "parent_cid": "cid-l0",
        "status": "running",
        "updated_at": now - 10,
    }
    (shifts_dir / "cid-healthy-l1.json").write_text(
        json.dumps(healthy_card), encoding="utf-8"
    )

    # 4. Stopped Autopilot marker
    (ops_dir / "autopilot.json").write_text(
        json.dumps({"running": False, "pid": 999999, "status": "stopped"}),
        encoding="utf-8",
    )

    return ops_dir, brain_dir, wt_zombie


def test_dry_run_classification_and_planned_commands(tmp_path: Path) -> None:
    now = time.time()
    ops_dir, brain_dir, wt_zombie = _stage_synthetic_fleet(tmp_path, now)
    executed: list[list[str]] = []

    report = run_bus_resume(
        parent_cid="cid-l0",
        ops_dir=ops_dir,
        brain_dir=brain_dir,
        repo_root=tmp_path,
        stale_seconds=300.0,
        dry_run=True,
        auto_replace_zombies=True,
        now=now,
        command_runner=lambda cmd: executed.append(cmd),
        worktree_inspector=lambda _root: [
            WorktreeInfo(path=wt_zombie, branch="feat/zombie", dirty=True, dirty_files_count=2)
        ],
        pr_inspector=lambda _root: [],
    )

    assert report.elapsed_ms < 5000.0
    assert executed == []  # zero side effects in dry-run

    by_id = {s.conversation_id: s for s in report.shifts}
    assert by_id["cid-zombie-l3"].classification == "zombie_swarm_l3"
    assert by_id["cid-zombie-l3"].dirty is True
    assert by_id["cid-stalled-l2"].classification == "stalled_l1_l2"
    assert by_id["cid-healthy-l1"].classification == "healthy"

    assert any(
        cmd[:3] == ["fractalpus", "bus", "retire"] and "--no-worktree-cleanup" in cmd
        for cmd in report.planned_commands
    )
    assert any(
        cmd[:3] == ["fractalpus", "bus", "launch-one"] and wt_zombie in cmd
        for cmd in report.planned_commands
    )
    assert any(
        cmd[:3] == ["fractalpus", "bus", "send"] and "cid-stalled-l2" in cmd
        for cmd in report.planned_commands
    )
    assert ["fractalpus", "autopilot", "start"] in report.planned_commands


def test_apply_wakes_replaces_zombie_and_restarts_autopilot(tmp_path: Path) -> None:
    now = time.time()
    ops_dir, brain_dir, wt_zombie = _stage_synthetic_fleet(tmp_path, now)
    executed: list[list[str]] = []

    report = run_bus_resume(
        parent_cid="cid-l0",
        ops_dir=ops_dir,
        brain_dir=brain_dir,
        repo_root=tmp_path,
        stale_seconds=300.0,
        dry_run=False,
        auto_replace_zombies=True,
        now=now,
        command_runner=lambda cmd: executed.append(cmd),
        worktree_inspector=lambda _root: [
            WorktreeInfo(path=wt_zombie, branch="feat/zombie", dirty=True, dirty_files_count=1)
        ],
        pr_inspector=lambda _root: [],
    )

    assert report.elapsed_ms < 5000.0
    assert report.autopilot.restarted is True
    assert executed == report.executed_commands

    retire_cmds = [c for c in executed if c[:3] == ["fractalpus", "bus", "retire"]]
    assert len(retire_cmds) == 1
    assert "--no-worktree-cleanup" in retire_cmds[0]
    assert "--archive" in retire_cmds[0]
    assert "--no-recursive" in retire_cmds[0]
    assert "--no-reap-orphans" in retire_cmds[0]

    launch_cmds = [c for c in executed if c[:3] == ["fractalpus", "bus", "launch-one"]]
    assert len(launch_cmds) == 1
    assert "--worktree" in launch_cmds[0]
    assert wt_zombie in launch_cmds[0]
    assert "--parent" in launch_cmds[0]
    assert "cid-l0" in launch_cmds[0]
    assert "--slot" in launch_cmds[0]
    assert "slot-3" in launch_cmds[0]

    send_cmds = [c for c in executed if c[:3] == ["fractalpus", "bus", "send"]]
    assert len(send_cmds) == 1
    assert "cid-stalled-l2" in send_cmds[0]

    assert ["fractalpus", "autopilot", "start"] in executed


def test_cli_discovery_and_json_output(tmp_path: Path, capsys) -> None:
    now = time.time()
    ops_dir, brain_dir, _ = _stage_synthetic_fleet(tmp_path, now)

    registry = discover_commands()
    assert "bus-resume" in registry

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(
        [
            "bus-resume",
            "--parent",
            "cid-l0",
            "--ops-dir",
            str(ops_dir),
            "--brain-dir",
            str(brain_dir),
            "--dry-run",
            "--json",
        ]
    )
    rc = cmd_bus_resume(args)
    assert rc == 0

    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["dry_run"] is True
    assert payload["elapsed_ms"] < 5000.0
    assert len(payload["zombies"]) == 1
    assert len(payload["stalled"]) == 1
    assert payload["autopilot"]["running"] is False
