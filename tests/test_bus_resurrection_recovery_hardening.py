"""Behavioral hardening tests for bus fleet resurrection & restart recovery (#6323)."""

from __future__ import annotations

import json
import types
from pathlib import Path

from fractalpus.bus.fleet_resurrection import (
    CLASS_CORRUPTED_SHIFT_STATE,
    CLASS_HEALTHY,
    CLASS_ZOMBIE_SWARM_L3,
    ResurrectionAction,
    build_resurrection_plan,
    execute_resurrection_plan,
)
from fractalpus.bus.restart_recovery import (
    AutopilotStatus,
    inspect_shifts,
    run_bus_resume,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_fleet_resurrection_deduplicates_duplicate_cids(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    card = {
        "conversation_id": "cid-dup-1",
        "level": "L3",
        "role": "builder",
        "status": "active",
        "pid": 4242,
        "heartbeat_age_seconds": 999.0,
        "swarm_active": True,
    }
    _write_json(shifts / "a.json", card)
    _write_json(shifts / "b.json", card)

    plan = build_resurrection_plan(
        ops_dir=ops,
        repo_dir=tmp_path,
        shifts_dir=shifts,
        pid_checker=lambda _pid: False,
        worktree_inspector=lambda _repo: {},
    )
    assert len(plan.zombie_swarm_l3) == 1
    assert len(plan.actions) == 1
    assert plan.actions[0].target_cid == "cid-dup-1"


def test_fleet_resurrection_preserves_human_takeover(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    _write_json(
        shifts / "human_flag.json",
        {
            "conversation_id": "cid-human-1",
            "level": "L3",
            "status": "active",
            "pid": 1111,
            "heartbeat_age_seconds": 9999.0,
            "human_takeover": True,
        },
    )
    _write_json(
        shifts / "human_status.json",
        {
            "conversation_id": "cid-human-2",
            "level": "L2",
            "status": "human_takeover",
            "pid": -1,
            "heartbeat_age_seconds": 9999.0,
        },
    )
    _write_json(
        shifts / "human_owner.json",
        {
            "conversation_id": "cid-human-3",
            "level": "L3",
            "status": "active",
            "owner_mode": "human",
            "heartbeat_age_seconds": 9999.0,
        },
    )

    plan = build_resurrection_plan(
        ops_dir=ops,
        repo_dir=tmp_path,
        shifts_dir=shifts,
        pid_checker=lambda _pid: False,
        worktree_inspector=lambda _repo: {},
    )
    assert {r.conversation_id for r in plan.healthy} == {
        "cid-human-1",
        "cid-human-2",
        "cid-human-3",
    }
    assert all(r.classification == CLASS_HEALTHY for r in plan.healthy)
    assert plan.zombie_swarm_l3 == []
    assert plan.stalled_shifts == []
    assert plan.actions == []


def test_fleet_resurrection_flags_invalid_pid_fail_closed(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    _write_json(
        shifts / "bad_pid.json",
        {
            "conversation_id": "cid-bad-pid",
            "level": "L3",
            "status": "active",
            "pid": 0,
            "heartbeat_age_seconds": 1.0,
        },
    )
    # Even if a custom pid_checker erroneously returns True, pid <= 0 fails closed.
    plan = build_resurrection_plan(
        ops_dir=ops,
        repo_dir=tmp_path,
        shifts_dir=shifts,
        pid_checker=lambda _pid: True,
        worktree_inspector=lambda _repo: {},
    )
    assert len(plan.zombie_swarm_l3) == 1
    assert plan.zombie_swarm_l3[0].classification == CLASS_ZOMBIE_SWARM_L3
    assert "invalid PID 0" in plan.zombie_swarm_l3[0].reason


def test_fleet_resurrection_corrupt_quarantine_and_idempotent_execute(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    shifts.mkdir(parents=True, exist_ok=True)
    corrupt_file = shifts / "corrupt.json"
    corrupt_file.write_bytes(b"\x00\x00\x00")
    array_file = shifts / "array.json"
    array_file.write_text("[1, 2, 3]", encoding="utf-8")

    plan = build_resurrection_plan(
        ops_dir=ops,
        repo_dir=tmp_path,
        shifts_dir=shifts,
        worktree_inspector=lambda _repo: {},
        dry_run=False,
    )
    assert len(plan.corrupted_shift_states) == 2
    assert all(r.classification == CLASS_CORRUPTED_SHIFT_STATE for r in plan.corrupted_shift_states)

    # Inject duplicate action to verify execute_resurrection_plan deduplicates.
    dup_action = ResurrectionAction(
        action_kind="retire_zombie_and_relaunch",
        target_cid="cid-once",
        command=["echo", "once"],
    )
    plan.actions = [dup_action, dup_action]

    calls: list[list[str]] = []

    def _runner(cmd: list[str]) -> types.SimpleNamespace:
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0)

    result = execute_resurrection_plan(plan, dry_run=False, command_runner=_runner)
    assert result.errors == []
    assert len(result.quarantined_files) == 2
    assert len(calls) == 1
    assert not corrupt_file.exists()
    assert not array_file.exists()


def test_restart_recovery_preserves_human_takeover_and_skips_corrupt(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    brain = tmp_path / "brain"
    shifts.mkdir(parents=True, exist_ok=True)
    brain.mkdir(parents=True, exist_ok=True)

    (shifts / "broken.json").write_text("{truncated", encoding="utf-8")
    _write_json(
        shifts / "human.json",
        {
            "conversation_id": "cid-takeover",
            "level": "L3",
            "status": "active",
            "human_takeover": True,
            "started_before_restart": True,
            "last_heartbeat": 1.0,
        },
    )

    results = inspect_shifts(
        ops_dir=ops,
        brain_dir=brain,
        worktrees=[],
        now=1000.0,
    )
    assert len(results) == 1
    assert results[0].conversation_id == "cid-takeover"
    assert results[0].classification == "healthy"


def test_restart_recovery_skips_launch_when_retire_fails(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    brain = tmp_path / "brain"
    _write_json(
        shifts / "zombie.json",
        {
            "conversation_id": "cid-zombie-fail",
            "level": "L3",
            "role": "builder",
            "status": "active",
            "started_before_restart": True,
            "last_heartbeat": 1.0,
        },
    )

    calls: list[list[str]] = []

    def _failing_retire_runner(cmd: list[str]) -> types.SimpleNamespace:
        calls.append(cmd)
        if "retire" in cmd:
            return types.SimpleNamespace(returncode=1)
        return types.SimpleNamespace(returncode=0)

    report = run_bus_resume(
        ops_dir=ops,
        brain_dir=brain,
        repo_root=tmp_path,
        now=1000.0,
        dry_run=False,
        auto_replace_zombies=True,
        command_runner=_failing_retire_runner,
        worktree_inspector=lambda _repo: [],
        pr_inspector=lambda _repo: [],
        autopilot_checker=lambda _ops, _stale, _now: AutopilotStatus(running=True),
    )
    assert len(report.zombies) == 1
    assert len(calls) == 1
    assert "retire" in calls[0]
    assert not any("launch-one" in c for c in calls)
