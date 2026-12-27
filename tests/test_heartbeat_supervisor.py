"""Regression tests for HeartbeatSupervisorDaemon waiting-parent & standing-by protection."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from test_rsi_tighten_reaper_prgate_bloodgate import (
    _init_temp_git_repo_with_worktree,
    _set_git_index_mtime,
)

from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
)


def _completed(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def _write_card_and_transcript(
    shifts_dir: Path,
    brain_dir: Path,
    *,
    cid: str,
    silence_sec: float,
    now: float,
    role: str = "sniper",
    level: str = "L2",
    status: str = "active",
    parent_cid: str = "",
    standing_by: bool = False,
    worktree: Path | None = None,
    issue: int | None = None,
) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    log_file = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text('{"event": "turn"}\n', encoding="utf-8")
    mtime = now - silence_sec
    os.utime(log_file, (mtime, mtime))

    card: dict[str, Any] = {
        "cid": cid,
        "role": role,
        "level": level,
        "status": status,
    }
    if parent_cid:
        card["parent_cid"] = parent_cid
    if standing_by:
        card["standing_by"] = True
    if worktree is not None:
        worktree.mkdir(parents=True, exist_ok=True)
        card["worktree"] = str(worktree)
    if issue is not None:
        card["issue"] = issue

    card_path = shifts_dir / f"{cid}.json"
    card_path.write_text(json.dumps(card), encoding="utf-8")
    os.utime(card_path, (mtime, mtime))
    return card_path


def _make_daemon(
    tmp_path: Path,
    shifts_dir: Path,
    brain_dir: Path,
    *,
    clock_now: list[float],
    invoked: list[list[str]],
    active_proc_worktrees: set[str] | None = None,
    parent_pushes: list[tuple[str, dict[str, Any]]] | None = None,
) -> HeartbeatSupervisorDaemon:
    active_wts = active_proc_worktrees or set()

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        invoked.append(cmd)
        return _completed()

    def fake_proc_check(wt: str | Path | None) -> bool:
        return bool(wt and str(wt) in active_wts)

    gov = DynamicResourceGovernor(
        repo_root=tmp_path,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 15.0,
        worktree_probe=lambda: 2,
        clock=lambda: clock_now[0],
    )
    return HeartbeatSupervisorDaemon(
        repo_root=tmp_path,
        shifts_dir=shifts_dir,
        brain_dir=brain_dir,
        nudge_sec=120,
        rescue_sec=240,
        dry_run=False,
        use_jev=False,
        governor=gov,
        subprocess_runner=fake_runner,
        active_process_checker=fake_proc_check,
        live_state_checker=lambda _cid: "IDLE",
        parent_push_dispatcher=(
            (lambda pcid, payload: parent_pushes.append((pcid, payload)))
            if parent_pushes is not None
            else None
        ),
        clock=lambda: clock_now[0],
    )


def test_waiting_parent_with_live_direct_child_is_never_nudged_or_retired(tmp_path: Path) -> None:
    clock_now = [1_700_001_000.0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l1-parent-1",
        silence_sec=320.0,
        now=clock_now[0],
        role="coordinator",
        level="L1",
    )
    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="sniper-child-1",
        silence_sec=25.0,
        now=clock_now[0],
        role="builder",
        level="L2",
        parent_cid="l1-parent-1",
    )

    invoked: list[list[str]] = []
    pushes: list[tuple[str, dict[str, Any]]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
        parent_pushes=pushes,
    )

    res = daemon.run_once()
    by_cid = {a["cid"]: a for a in res["actions"]}
    assert "l1-parent-1" in by_cid
    assert by_cid["l1-parent-1"]["action"] == "skip_waiting_on_active_child"
    assert by_cid["l1-parent-1"]["status"] == "waiting_on_active_child"
    assert by_cid["l1-parent-1"]["active_child_cids"] == ["sniper-child-1"]
    assert invoked == []
    assert pushes == []


def test_waiting_ancestors_with_live_indirect_grandchild_and_subprocess(tmp_path: Path) -> None:
    clock_now = [1_700_001_000.0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"
    l3_wt = tmp_path / "wt" / "l3-worker"

    # L1 and L2 are both silent > 240s; L3 grandchild is silent 300s BUT has an active pytest subprocess.
    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l1-root",
        silence_sec=400.0,
        now=clock_now[0],
        role="coordinator",
        level="L1",
    )
    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l2-mid",
        silence_sec=350.0,
        now=clock_now[0],
        role="builder",
        level="L2",
        parent_cid="l1-root",
    )
    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l3-leaf",
        silence_sec=300.0,
        now=clock_now[0],
        role="worker",
        level="L3",
        parent_cid="l2-mid",
        worktree=l3_wt,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
        active_proc_worktrees={str(l3_wt)},
    )

    res = daemon.run_once()
    by_cid = {a["cid"]: a for a in res["actions"]}
    assert by_cid["l1-root"]["status"] == "waiting_on_active_child"
    assert by_cid["l1-root"]["active_child_cids"] == ["l3-leaf"]
    assert by_cid["l2-mid"]["status"] == "waiting_on_active_child"
    assert by_cid["l2-mid"]["active_child_cids"] == ["l3-leaf"]
    assert by_cid["l3-leaf"]["action"] == "skip_active_subprocess"
    assert invoked == []


def test_chief_of_staff_and_standing_by_cards_are_never_retired(tmp_path: Path) -> None:
    clock_now = [1_700_001_000.0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l1-cos",
        silence_sec=500.0,
        now=clock_now[0],
        role="chief_of_staff",
        level="L1",
    )
    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l1-standby-flag",
        silence_sec=500.0,
        now=clock_now[0],
        role="coordinator",
        level="L1",
        standing_by=True,
    )
    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="l1-standby-status",
        silence_sec=500.0,
        now=clock_now[0],
        role="coordinator",
        level="L1",
        status="standing_by",
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    # Sweep twice to prove neither nudge nor rescue/retire ever fires.
    for _ in range(2):
        res = daemon.run_once()
        by_cid = {a["cid"]: a for a in res["actions"]}
        for cid in ("l1-cos", "l1-standby-flag", "l1-standby-status"):
            assert by_cid[cid]["action"] == "skip_standing_by"
            assert by_cid[cid]["status"] == "standing_by"
        clock_now[0] += 150.0

    assert invoked == []


def test_genuinely_stalled_leaf_is_nudged_then_rescued_retired_and_escalated(tmp_path: Path) -> None:
    clock_now = [1_700_001_000.0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"
    _, wt = _init_temp_git_repo_with_worktree(tmp_path / "wt")
    _set_git_index_mtime(wt, clock_now[0] - 140)

    _write_card_and_transcript(
        shifts_dir,
        brain_dir,
        cid="leaf-stalled-1",
        silence_sec=140.0,
        now=clock_now[0],
        role="builder",
        level="L2",
        parent_cid="l1-coord-parent",
        worktree=wt,
        issue=2283,
    )

    invoked: list[list[str]] = []
    pushes: list[tuple[str, dict[str, Any]]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
        parent_pushes=pushes,
    )

    # Pass 1: >= 120s -> nudge
    r1 = daemon.run_once()
    assert len(r1["actions"]) == 1
    assert r1["actions"][0]["action"] == "nudge"
    assert invoked[0][:7] == [
        "fractalpus",
        "bus",
        "send",
        "--to",
        "leaf-stalled-1",
        "--kind",
        "HEARTBEAT_ALERT",
    ]
    assert pushes == []

    # Pass 2: advance 120s (total 260s >= 240s) -> rescue + retire + parent push escalation
    clock_now[0] += 120.0
    r2 = daemon.run_once()
    assert len(r2["actions"]) == 1
    assert r2["actions"][0]["action"] == "rescue_and_retire"
    assert invoked[1][:3] == ["fractalpus", "bus", "launch-sniper"]
    assert str(wt) in invoked[1]
    assert invoked[2] == [
        "fractalpus",
        "bus",
        "retire",
        "--cid",
        "leaf-stalled-1",
        "--no-recursive",
        "--archive",
    ]
    assert len(pushes) == 1
    assert pushes[0][0] == "l1-coord-parent"
    assert pushes[0][1]["child_cid"] == "leaf-stalled-1"
