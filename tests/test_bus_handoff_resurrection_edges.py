"""Behavioral edge tests for fail-closed validation in handoff_verifier and fleet_resurrection."""

from __future__ import annotations

import json
import math
import pathlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fractalpus.bus.fleet_resurrection import (
    CLASS_CORRUPTED_SHIFT_STATE,
    CLASS_HEALTHY,
    CLASS_STALLED,
    CLASS_ZOMBIE_SWARM_L3,
    build_resurrection_plan,
    execute_resurrection_plan,
    is_corrupted_state_bytes,
)
from fractalpus.bus.handoff_verifier import verify_shift_handoff


def _setup_valid_repo(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "superseded_by": None,
                "scope_repo": tmp_path.name,
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "CURRENT.md").write_text("# Current State\nAll good.\n", encoding="utf-8")
    (shifts_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps({"active_children": ["cid-child-1"]}),
        encoding="utf-8",
    )
    (shifts_dir / "SHIFT_HANDOFF.md").write_text(
        "# Shift Handoff\n- cid-child-1\n",
        encoding="utf-8",
    )
    (shifts_dir / "child1.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-child-1",
                "level": "L2",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    return ops_dir, shifts_dir


def test_handoff_verifier_valid_baseline(tmp_path: pathlib.Path) -> None:
    _ops_dir, shifts_dir = _setup_valid_repo(tmp_path)
    report = verify_shift_handoff(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        git_status_fn=lambda _p: (0, "", ""),
        now_utc=datetime.now(timezone.utc),
    )
    assert report.ready is True
    assert report.failing_checks == []


def test_handoff_verifier_missing_child_cid_fails_closed(tmp_path: pathlib.Path) -> None:
    _ops_dir, shifts_dir = _setup_valid_repo(tmp_path)
    (shifts_dir / "child2.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-unaccounted-2",
                "level": "L2",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )
    report = verify_shift_handoff(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "live_child_cid_accounting" in report.failing_checks


def test_handoff_verifier_corrupt_shift_handoff_md_bytes(tmp_path: pathlib.Path) -> None:
    _ops_dir, shifts_dir = _setup_valid_repo(tmp_path)
    (shifts_dir / "SHIFT_HANDOFF.md").write_bytes(b"\xff\xfe\x00\x80invalid")
    report = verify_shift_handoff(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "live_child_cid_accounting" in report.failing_checks


def test_handoff_verifier_corrupt_current_md_bytes(tmp_path: pathlib.Path) -> None:
    ops_dir, shifts_dir = _setup_valid_repo(tmp_path)
    (ops_dir / "CURRENT.md").write_bytes(b"\xff\xfe\x00\x80invalid")
    report = verify_shift_handoff(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "current_mission_sync" in report.failing_checks


@pytest.mark.parametrize(
    "bad_age",
    [True, False, float("nan"), float("inf"), float("-inf"), -1.0],
)
def test_handoff_verifier_rejects_invalid_max_current_age_hours(
    tmp_path: pathlib.Path,
    bad_age: object,
) -> None:
    _ops_dir, shifts_dir = _setup_valid_repo(tmp_path)
    report = verify_shift_handoff(
        repo_root=tmp_path,
        handoff_dir=shifts_dir,
        shifts_dir=shifts_dir,
        max_current_age_hours=bad_age,  # type: ignore[arg-type]
        git_status_fn=lambda _p: (0, "", ""),
    )
    assert report.ready is False
    assert "current_mission_sync" in report.failing_checks


def test_fleet_resurrection_healthy_and_corrupted_bytes(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    assert is_corrupted_state_bytes(b"")[0] is True
    assert is_corrupted_state_bytes(b"\x00\x00")[0] is True
    assert is_corrupted_state_bytes(b"{bad json")[0] is True
    assert is_corrupted_state_bytes(b"[]")[0] is True
    assert is_corrupted_state_bytes(b'{"status": "active"}')[0] is False

    (shifts_dir / "healthy.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-ok",
                "level": "L2",
                "status": "active",
                "pid": 1234,
                "heartbeat_age_seconds": 5.0,
            }
        ),
        encoding="utf-8",
    )
    (shifts_dir / "corrupt.json").write_bytes(b"\x00\x00\x00")

    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        pid_checker=lambda pid: pid == 1234,
        worktree_inspector=lambda _p: {},
    )
    assert len(plan.healthy) == 1
    assert plan.healthy[0].classification == CLASS_HEALTHY
    assert len(plan.corrupted_shift_states) == 1
    assert plan.corrupted_shift_states[0].classification == CLASS_CORRUPTED_SHIFT_STATE


@pytest.mark.parametrize(
    "bad_hb",
    [True, False, float("nan"), float("inf"), float("-inf"), -5.0, "not-a-timestamp"],
)
def test_fleet_resurrection_invalid_heartbeat_fails_closed(
    tmp_path: pathlib.Path,
    bad_hb: object,
) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    if isinstance(bad_hb, float) and (math.isnan(bad_hb) or math.isinf(bad_hb)):
        hb_json = "NaN" if math.isnan(bad_hb) else ("Infinity" if bad_hb > 0 else "-Infinity")
        payload_text = (
            '{"conversation_id": "cid-bad-hb", "level": "L2", "status": "active", '
            f'"pid": 100, "heartbeat_age_seconds": {hb_json}}}'
        )
    else:
        payload_text = json.dumps(
            {
                "conversation_id": "cid-bad-hb",
                "level": "L2",
                "status": "active",
                "pid": 100,
                "heartbeat_age_seconds": bad_hb,
            }
        )
    (shifts_dir / "bad_hb.json").write_text(payload_text, encoding="utf-8")

    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        pid_checker=lambda _pid: True,
        worktree_inspector=lambda _p: {},
    )
    assert len(plan.healthy) == 0
    assert len(plan.stalled_shifts) == 1
    assert plan.stalled_shifts[0].classification == CLASS_STALLED


def test_fleet_resurrection_zombie_l3_and_invalid_stale_seconds(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (shifts_dir / "l3_zombie.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l3-z",
                "level": "L3",
                "status": "active",
                "pid": 999,
                "heartbeat_age_seconds": 10.0,
            }
        ),
        encoding="utf-8",
    )

    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        pid_checker=lambda _pid: False,
        worktree_inspector=lambda _p: {},
    )
    assert len(plan.zombie_swarm_l3) == 1
    assert plan.zombie_swarm_l3[0].classification == CLASS_ZOMBIE_SWARM_L3

    for bad_stale in (True, False, float("nan"), float("inf"), -1.0):
        with pytest.raises(ValueError):
            build_resurrection_plan(
                ops_dir=ops_dir,
                repo_dir=tmp_path,
                shifts_dir=shifts_dir,
                stale_seconds=bad_stale,  # type: ignore[arg-type]
                pid_checker=lambda _pid: True,
                worktree_inspector=lambda _p: {},
            )


def test_execute_resurrection_plan_rejects_bool_returncode(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)
    (shifts_dir / "l3_z.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-l3-bool",
                "level": "L3",
                "status": "active",
                "pid": 999,
                "heartbeat_age_seconds": 10.0,
            }
        ),
        encoding="utf-8",
    )
    plan = build_resurrection_plan(
        ops_dir=ops_dir,
        repo_dir=tmp_path,
        shifts_dir=shifts_dir,
        pid_checker=lambda _pid: False,
        worktree_inspector=lambda _p: {},
        dry_run=False,
    )
    res = execute_resurrection_plan(
        plan,
        dry_run=False,
        command_runner=lambda _cmd: SimpleNamespace(returncode=False),
    )
    assert len(res.executed_actions) == 1
    assert res.executed_actions[0]["returncode"] is None
