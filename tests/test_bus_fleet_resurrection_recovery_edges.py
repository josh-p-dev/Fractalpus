"""Edge-case behavioral tests for fleet resurrection & restart recovery (SF-2 #6407)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.bus import fleet_resurrection, restart_recovery
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_corrupt_and_partial_state_files_fail_closed(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    (shifts_dir / "empty.json").write_bytes(b"")
    (shifts_dir / "nul_filled.json").write_bytes(b"\x00\x00\x00\x00")
    (shifts_dir / "truncated.json").write_bytes(b'{"conversation_id": "abc"')
    (shifts_dir / "non_dict.json").write_bytes(b"[1, 2, 3]")
    (shifts_dir / "bad_utf8.json").write_bytes(b"\xff\xfe\x00")

    plan = fleet_resurrection.build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        worktree_inspector=lambda _p: {},
        dry_run=True,
    )
    assert len(plan.corrupted_shift_states) == 5
    assert len(plan.healthy) == 0

    shifts = restart_recovery.inspect_shifts(
        ops_dir=ops_dir,
        brain_dir=tmp_path / "brain",
        worktrees=[],
    )
    assert shifts == []


def test_human_takeover_and_active_lanes_are_never_clobbered(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"

    cases = [
        ("cid-status", {"conversation_id": "cid-status", "level": "L3", "status": "human_takeover", "pid": 999999}),
        ("cid-flag1", {"conversation_id": "cid-flag1", "level": "L3", "status": "running", "human_takeover": True, "pid": 999999}),
        ("cid-flag2", {"conversation_id": "cid-flag2", "level": "L3", "status": "running", "taken_over_by_human": True, "pid": 999999}),
        ("cid-owner", {"conversation_id": "cid-owner", "level": "L3", "status": "running", "owner_mode": "human", "pid": 999999}),
    ]
    for name, payload in cases:
        _write_json(shifts_dir / f"{name}.json", payload)

    plan = fleet_resurrection.build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        pid_checker=lambda _pid: False,
        worktree_inspector=lambda _p: {},
        dry_run=True,
    )
    assert len(plan.healthy) == 4
    assert plan.zombie_swarm_l3 == []
    assert plan.stalled_shifts == []
    assert plan.actions == []

    shifts = restart_recovery.inspect_shifts(
        ops_dir=ops_dir,
        brain_dir=tmp_path / "brain",
        worktrees=[],
    )
    assert len(shifts) == 4
    assert all(s.classification == "healthy" for s in shifts)


def test_double_spawn_prevented_for_duplicate_cid_and_live_slot(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"

    # Healthy lane owns slot "sf-2"
    _write_json(
        shifts_dir / "a_healthy.json",
        {
            "conversation_id": "cid-live",
            "level": "L3",
            "slot": "sf-2",
            "status": "running",
            "pid": 12345,
            "heartbeat_age_seconds": 5.0,
        },
    )
    # Stale/dead lane sharing the exact same slot "sf-2"
    _write_json(
        shifts_dir / "b_dead.json",
        {
            "conversation_id": "cid-dead",
            "level": "L3",
            "slot": "sf-2",
            "status": "running",
            "pid": 99999,
            "started_before_restart": True,
            "last_heartbeat": 1.0,
        },
    )

    plan = fleet_resurrection.build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        pid_checker=lambda pid: pid == 12345,
        worktree_inspector=lambda _p: {},
        dry_run=True,
    )
    assert [a.target_cid for a in plan.actions if a.slot == "sf-2"] == []

    executed: list[list[str]] = []
    report = restart_recovery.run_bus_resume(
        ops_dir=ops_dir,
        brain_dir=tmp_path / "brain",
        repo_root=tmp_path,
        dry_run=False,
        auto_replace_zombies=True,
        now=1000.0,
        command_runner=lambda cmd: executed.append(cmd) or subprocess.CompletedProcess(cmd, 0),
        worktree_inspector=lambda _p: [],
        pr_inspector=lambda _p: [],
        autopilot_checker=lambda _ops, _stale, _now: restart_recovery.AutopilotStatus(running=True),
    )
    assert report.planned_commands == []
    assert executed == []


def test_execute_resurrection_plan_deduplicates_duplicate_actions(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    dup_action = fleet_resurrection.ResurrectionAction(
        action_kind="retire_zombie_and_relaunch",
        target_cid="cid-dup",
        level="L3",
        command=["echo", "cid-dup"],
        preserve_worktree=True,
    )
    plan = fleet_resurrection.ResurrectionPlan(
        schema_version="fleet_resurrection_v1",
        generated_utc="2026-01-01T00:00:00+00:00",
        elapsed_ms=1.0,
        ops_dir=str(ops_dir),
        repo_dir=str(tmp_path),
        boot_id="",
        scanned_cards=2,
        skipped_archived=0,
        healthy=[],
        corrupted_shift_states=[],
        zombie_swarm_l3=[],
        stalled_shifts=[],
        worktrees=[],
        actions=[dup_action, dup_action],
        dispatch_budget={"parallel_workers": 1},
        dry_run=False,
    )
    seen_cmds: list[list[str]] = []
    result = fleet_resurrection.execute_resurrection_plan(
        plan,
        dry_run=False,
        command_runner=lambda cmd: seen_cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0),
    )
    assert len(seen_cmds) == 1
    assert len(result.executed_actions) == 1


def test_subprocess_calls_use_windows_silent_kwargs(tmp_path: Path) -> None:
    expected = windows_silent_subprocess_kwargs()
    captured_kwargs: list[dict[str, object]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured_kwargs.append(dict(kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("fractalpus.bus.restart_recovery.subprocess.run", side_effect=_fake_run):
        restart_recovery.inspect_worktrees(tmp_path)
        restart_recovery.inspect_open_prs(tmp_path)
        restart_recovery._default_command_runner(["echo", "ok"])

    assert len(captured_kwargs) == 3
    for kw in captured_kwargs:
        for k, v in expected.items():
            if k == "startupinfo":
                actual_si = kw.get(k)
                assert actual_si is not None
                assert actual_si.dwFlags == v.dwFlags
                assert actual_si.wShowWindow == v.wShowWindow
            else:
                assert kw.get(k) == v
