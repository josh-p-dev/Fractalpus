"""Real-disk behavioral tests for HeartbeatSupervisorDaemon post_child_done_grace protection.

Ports the Blood-1D `.Proved` `post_child_done_grace_race` invariant verification suite
onto the Python `HeartbeatSupervisorDaemon` runtime using real shift cards, real
transcripts, real `DONE.json` sentinels, and real manifest files.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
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


def _make_daemon(
    tmp_path: Path,
    shifts_dir: Path,
    brain_dir: Path,
    *,
    clock_now: list[float],
    invoked: list[list[str]],
    nudge_sec: int = 120,
    rescue_sec: int = 240,
    max_watch_age_sec: int = 3600,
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
        nudge_sec=nudge_sec,
        rescue_sec=rescue_sec,
        max_watch_age_sec=max_watch_age_sec,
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


def _write_card(
    shifts_dir: Path,
    filename: str,
    data: dict[str, Any],
    *,
    mtime: float | None = None,
) -> Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / filename
    card_path.write_text(json.dumps(data), encoding="utf-8")
    if mtime is not None:
        os.utime(card_path, (mtime, mtime))
    return card_path


def _write_transcript(
    brain_dir: Path,
    cid: str,
    *,
    mtime: float,
    content: str = '{"event": "turn"}\n',
) -> Path:
    log_file = brain_dir / cid / ".system_generated" / "logs" / "transcript.jsonl"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(content, encoding="utf-8")
    os.utime(log_file, (mtime, mtime))
    return log_file


def _action_by_cid(receipt: dict[str, Any], cid: str) -> dict[str, Any]:
    for act in receipt.get("actions", []):
        if act.get("cid") == cid:
            return act
    raise AssertionError(f"Missing action for {cid} in receipt: {receipt}")


def test_exact_2026_12_26_post_child_done_grace_race_replay(tmp_path: Path) -> None:
    """Replay 2026-12-26T01:19:56Z M3/L2-B post_child_done_grace_race."""
    t0 = 1_798_247_996  # 2026-12-26T01:19:56Z
    child_done_ts = 1_798_247_986  # 2026-12-26T01:19:46Z
    clock_now = [float(t0)]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    _write_card(
        shifts_dir,
        "01_m3_parent.json",
        {
            "cid": "cid-m3-parent",
            "parent_cid": "",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "run_state": "waiting",
            "active": True,
            "standing_by": False,
            "canceled": False,
            "last_activity_epoch": t0 - 712,
        },
        mtime=t0 - 712,
    )
    _write_card(
        shifts_dir,
        "02_l2b_child_done.json",
        {
            "cid": "cid-l2b-child",
            "parent_cid": "cid-m3-parent",
            "level": "L2",
            "role": "feature_coord",
            "status": "done",
            "done": True,
            "active": False,
            "completed_utc": "2026-12-26T01:19:46Z",
        },
        mtime=child_done_ts,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    # t0: 10s after child done -> protected by grace, zero subprocess calls
    r0 = daemon.run_once()
    assert r0["ok"] is True
    assert r0["post_child_done_grace_protected"] == 1
    assert r0["waiting_parents_protected"] == 1
    assert r0["false_reaps"] == 0
    a0 = _action_by_cid(r0, "cid-m3-parent")
    assert a0["action"] == "skip_post_child_done_grace"
    assert a0["status"] == "post_child_done_grace"
    assert a0["effective_silence_sec"] == 10.0
    assert a0["latest_child_done_ts"] == child_done_ts
    assert invoked == []

    # t0 + 130: 140s after child done -> nudge, zero rescues
    clock_now[0] = float(t0 + 130)
    r1 = daemon.run_once()
    assert r1["ok"] is True
    assert r1["post_child_done_grace_protected"] == 0
    a1 = _action_by_cid(r1, "cid-m3-parent")
    assert a1["action"] == "nudge"
    assert a1["effective_silence_sec"] == 140.0
    assert len(invoked) == 1
    assert invoked[0][:7] == [
        "fractalpus",
        "bus",
        "send",
        "--to",
        "cid-m3-parent",
        "--kind",
        "HEARTBEAT_ALERT",
    ]

    # t0 + 240: 250s after child done -> rescue_and_retire
    clock_now[0] = float(t0 + 240)
    r2 = daemon.run_once()
    assert r2["ok"] is True
    a2 = _action_by_cid(r2, "cid-m3-parent")
    assert a2["action"] == "rescue_and_retire"
    assert a2["effective_silence_sec"] == 250.0


@pytest.mark.parametrize("completion", [{}, {"completed_epoch": 1_798_247_996 - 600}])
def test_real_disk_done_json_mtime_grace(tmp_path: Path, completion: dict[str, int]) -> None:
    """Child completing via DONE.json sentinel mtime grants full 120s grace window."""
    t0 = 1_798_247_996.0
    done_mtime = t0 - 10.0
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"
    child_wt = tmp_path / "wt" / "child-done-sentinel"
    child_wt.mkdir(parents=True, exist_ok=True)
    sentinel = child_wt / "DONE.json"
    sentinel.write_text('{"ok": true}\n', encoding="utf-8")
    os.utime(sentinel, (done_mtime, done_mtime))

    _write_transcript(brain_dir, "l1-parent-sentinel", mtime=t0 - 600.0)
    _write_card(
        shifts_dir,
        "l1-parent-sentinel.json",
        {
            "cid": "l1-parent-sentinel",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
        },
        mtime=t0 - 600.0,
    )
    # The sentinel must win even if a stale completion timestamp is already present.
    _write_card(
        shifts_dir,
        "l2-child-sentinel.json",
        {
            "cid": "l2-child-sentinel",
            "parent_cid": "l1-parent-sentinel",
            "level": "L2",
            "role": "builder",
            "status": "active",
            "worktree": str(child_wt),
            **completion,
        },
        mtime=t0 - 500.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    # t0: protected (effective_silence == 10.0)
    r0 = daemon.run_once()
    a0 = _action_by_cid(r0, "l1-parent-sentinel")
    assert a0["action"] == "skip_post_child_done_grace"
    assert a0["effective_silence_sec"] == 10.0
    assert a0["latest_child_done_ts"] == int(done_mtime)
    assert invoked == []

    # t0 + 130: nudged (effective_silence == 140.0)
    clock_now[0] = t0 + 130.0
    r1 = daemon.run_once()
    a1 = _action_by_cid(r1, "l1-parent-sentinel")
    assert a1["action"] == "nudge"
    assert a1["effective_silence_sec"] == 140.0

    # t0 + 240: rescued (effective_silence == 250.0)
    clock_now[0] = t0 + 240.0
    r2 = daemon.run_once()
    a2 = _action_by_cid(r2, "l1-parent-sentinel")
    assert a2["action"] == "rescue_and_retire"
    assert a2["effective_silence_sec"] == 250.0
    assert r2["false_reaps"] == 0


@pytest.mark.parametrize(
    ("target", "retire_rc", "expected"),
    [("parent", 0, 1), ("child", 0, 1), ("child", 1, 0)],
)
def test_false_reap_during_retire(
    tmp_path: Path, target: str, retire_rc: int, expected: int
) -> None:
    """A DONE file arrives while bus retire is in flight, after the grace decision."""
    now = 1_798_247_996.0
    shifts = tmp_path / "shifts"
    _, parent_wt = _init_temp_git_repo_with_worktree(tmp_path / "wt_parent")
    _set_git_index_mtime(parent_wt, now - 700)
    _write_card(
        shifts,
        "parent.json",
        {
            "cid": "parent",
            "status": "running",
            "worktree": str(parent_wt),
            "done_sentinel": str(tmp_path / "parent"),
        },
        mtime=now - 700,
    )
    _write_card(
        shifts,
        "child.json",
        {
            "cid": "child",
            "parent_cid": "parent",
            "status": "done",
            "completed_epoch": now - 600,
            "done_sentinel": str(tmp_path / "child"),
        },
        mtime=now - 600,
    )
    invoked: list[list[str]] = []
    daemon = _make_daemon(tmp_path, shifts, tmp_path / "brain", clock_now=[now], invoked=invoked)

    def complete_during_retire(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        invoked.append(cmd)
        if cmd[2] == "retire":
            sentinel = tmp_path / target
            sentinel.write_text("{}", encoding="utf-8")
            os.utime(sentinel, (now, now))
            return _completed(returncode=retire_rc)
        return _completed()

    daemon.subprocess_runner = complete_during_retire
    assert _action_by_cid(daemon.run_once(), "parent")["action"] == "nudge"
    receipt = daemon.run_once()
    assert invoked[-1][2:5] == ["retire", "--cid", "parent"]
    assert receipt["false_reaps"] == expected
    assert receipt["actions"][-1]["false_reap"] is bool(expected)


def test_transitive_grandchild_grace_active_and_inactive_mid_tier(tmp_path: Path) -> None:
    """L1 -> L2 -> L3 completion propagates grace transitively whether L2 is active or done."""
    t0 = 1_798_247_996.0
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    # Case A: L2 is active (silent 650s) and L3 finished 8s ago.
    _write_transcript(brain_dir, "l1-active-mid", mtime=t0 - 700.0)
    _write_card(
        shifts_dir,
        "l1-active-mid.json",
        {"cid": "l1-active-mid", "level": "L1", "role": "domain_lead", "status": "running"},
        mtime=t0 - 700.0,
    )
    _write_transcript(brain_dir, "l2-active-mid", mtime=t0 - 650.0)
    _write_card(
        shifts_dir,
        "l2-active-mid.json",
        {
            "cid": "l2-active-mid",
            "parent_cid": "l1-active-mid",
            "level": "L2",
            "role": "feature_coord",
            "status": "running",
        },
        mtime=t0 - 650.0,
    )
    _write_card(
        shifts_dir,
        "l3-done-a.json",
        {
            "cid": "l3-done-a",
            "parent_cid": "l2-active-mid",
            "level": "L3",
            "role": "worker",
            "status": "done",
            "done": True,
            "active": False,
            "completed_epoch": int(t0 - 8.0),
        },
        mtime=t0 - 8.0,
    )

    # Case B: L2 is inactive (completed 500s ago) and L3 finished 8s ago.
    _write_transcript(brain_dir, "l1-inactive-mid", mtime=t0 - 700.0)
    _write_card(
        shifts_dir,
        "l1-inactive-mid.json",
        {"cid": "l1-inactive-mid", "level": "L1", "role": "domain_lead", "status": "running"},
        mtime=t0 - 700.0,
    )
    _write_card(
        shifts_dir,
        "l2-inactive-mid.json",
        {
            "cid": "l2-inactive-mid",
            "parent_cid": "l1-inactive-mid",
            "level": "L2",
            "role": "feature_coord",
            "status": "done",
            "done": True,
            "active": False,
            "completed_epoch": int(t0 - 500.0),
        },
        mtime=t0 - 500.0,
    )
    _write_card(
        shifts_dir,
        "l3-done-b.json",
        {
            "cid": "l3-done-b",
            "parent_cid": "l2-inactive-mid",
            "level": "L3",
            "role": "worker",
            "status": "done",
            "done": True,
            "active": False,
            "completed_epoch": int(t0 - 8.0),
        },
        mtime=t0 - 8.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    res = daemon.run_once()
    for cid in ("l1-active-mid", "l2-active-mid", "l1-inactive-mid"):
        act = _action_by_cid(res, cid)
        assert act["action"] == "skip_post_child_done_grace"
        assert act["effective_silence_sec"] == 8.0
        assert act["latest_child_done_ts"] == int(t0 - 8.0)
    assert invoked == []


def test_manifest_linked_completed_child_without_parent_cid(tmp_path: Path) -> None:
    """Manifest-linked completed children protect parent even without parent_cid or card file."""
    t0 = 1_798_247_996.0
    done_ts = int(t0 - 12.0)
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    # Variant 1: child shift card exists with NO parent_cid, linked only via child_manifest file.
    manifest_file = shifts_dir / "manifest_v1.json"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    manifest_file.write_text(
        json.dumps({"children": [{"cid": "manifest-child-card"}]}),
        encoding="utf-8",
    )
    _write_transcript(brain_dir, "parent-manifest-card", mtime=t0 - 500.0)
    _write_card(
        shifts_dir,
        "parent-manifest-card.json",
        {
            "cid": "parent-manifest-card",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "child_manifest": str(manifest_file),
        },
        mtime=t0 - 500.0,
    )
    _write_card(
        shifts_dir,
        "manifest-child-card.json",
        {
            "cid": "manifest-child-card",
            "level": "L2",
            "role": "builder",
            "status": "done",
            "done": True,
            "active": False,
            "completed_epoch": done_ts,
        },
        mtime=done_ts,
    )

    # Variant 2: inline manifest entry only, NO shift card file on disk for the child.
    _write_transcript(brain_dir, "parent-manifest-inline", mtime=t0 - 500.0)
    _write_card(
        shifts_dir,
        "parent-manifest-inline.json",
        {
            "cid": "parent-manifest-inline",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "child_manifest": [
                {
                    "cid": "manifest-inline-only-child",
                    "status": "done",
                    "done": True,
                    "active": False,
                    "completed_epoch": done_ts,
                }
            ],
        },
        mtime=t0 - 500.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    res = daemon.run_once()
    for cid in ("parent-manifest-card", "parent-manifest-inline"):
        act = _action_by_cid(res, cid)
        assert act["action"] == "skip_post_child_done_grace"
        assert act["effective_silence_sec"] == 12.0
        assert act["latest_child_done_ts"] == done_ts
    assert invoked == []


def test_parent_wakeup_clears_grace_and_prior_nudge(tmp_path: Path) -> None:
    """Touching parent transcript drops raw silence below 120s and clears prior nudged_at."""
    t0 = 1_798_247_996.0
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    transcript = _write_transcript(brain_dir, "parent-wakeup", mtime=t0 - 600.0)
    _write_card(
        shifts_dir,
        "parent-wakeup.json",
        {"cid": "parent-wakeup", "level": "L1", "role": "domain_lead", "status": "running"},
        mtime=t0 - 600.0,
    )
    _write_card(
        shifts_dir,
        "child-wakeup-done.json",
        {
            "cid": "child-wakeup-done",
            "parent_cid": "parent-wakeup",
            "level": "L2",
            "role": "builder",
            "status": "done",
            "done": True,
            "active": False,
            "completed_epoch": int(t0 - 150.0),
        },
        mtime=t0 - 150.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    # First sweep: grace already expired (150s >= 120s) -> nudged_at recorded.
    r1 = daemon.run_once()
    assert _action_by_cid(r1, "parent-wakeup")["action"] == "nudge"
    state_after_nudge = json.loads(daemon.state_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
    assert "nudged_at" in state_after_nudge["lanes"]["parent-wakeup"]

    # Parent wakes up and writes to its transcript at t0 + 15.
    clock_now[0] = t0 + 15.0
    transcript.write_text('{"event": "turn"}\n{"event": "woke_up"}\n', encoding="utf-8")
    os.utime(transcript, (t0 + 15.0, t0 + 15.0))

    r2 = daemon.run_once()
    assert r2["actions"] == []
    assert r2["post_child_done_grace_protected"] == 0
    state_after_wakeup = json.loads(daemon.state_path.read_text(encoding="utf-8"))  # type: ignore[union-attr]
    assert "nudged_at" not in state_after_wakeup["lanes"]["parent-wakeup"]


def test_cycle_safety_circular_and_self_loop_cards(tmp_path: Path) -> None:
    """Circular parent_cid (A -> B -> A) and self-loop (C -> C) terminate cleanly."""
    t0 = 1_798_247_996.0
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    _write_transcript(brain_dir, "cycle-a", mtime=t0 - 300.0)
    _write_card(
        shifts_dir,
        "cycle-a.json",
        {
            "cid": "cycle-a",
            "parent_cid": "cycle-b",
            "level": "L2",
            "role": "builder",
            "status": "running",
        },
        mtime=t0 - 300.0,
    )
    _write_transcript(brain_dir, "cycle-b", mtime=t0 - 300.0)
    _write_card(
        shifts_dir,
        "cycle-b.json",
        {
            "cid": "cycle-b",
            "parent_cid": "cycle-a",
            "level": "L2",
            "role": "builder",
            "status": "running",
        },
        mtime=t0 - 300.0,
    )
    _write_transcript(brain_dir, "self-loop-c", mtime=t0 - 300.0)
    _write_card(
        shifts_dir,
        "self-loop-c.json",
        {
            "cid": "self-loop-c",
            "parent_cid": "self-loop-c",
            "level": "L2",
            "role": "builder",
            "status": "running",
        },
        mtime=t0 - 300.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    res = daemon.run_once()
    assert res["ok"] is True
    assert res["scanned_cards"] == 3


def test_long_waiting_parent_exceeding_max_watch_age_is_protected(tmp_path: Path) -> None:
    """Parent silent 4000s (> max_watch_age_sec=3600s) with child done 10s ago is NOT skipped stale."""
    t0 = 1_798_247_996.0
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    _write_transcript(brain_dir, "long-wait-parent", mtime=t0 - 4000.0)
    _write_card(
        shifts_dir,
        "long-wait-parent.json",
        {"cid": "long-wait-parent", "level": "L1", "role": "domain_lead", "status": "running"},
        mtime=t0 - 4000.0,
    )
    _write_card(
        shifts_dir,
        "long-wait-child-done.json",
        {
            "cid": "long-wait-child-done",
            "parent_cid": "long-wait-parent",
            "level": "L2",
            "role": "builder",
            "status": "done",
            "done": True,
            "active": False,
            "completed_epoch": int(t0 - 10.0),
        },
        mtime=t0 - 10.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
        max_watch_age_sec=3600,
    )

    res = daemon.run_once()
    assert res["ok"] is True
    assert res["skipped_stale_history"] == 0
    assert res["post_child_done_grace_protected"] == 1
    act = _action_by_cid(res, "long-wait-parent")
    assert act["action"] == "skip_post_child_done_grace"
    assert act["effective_silence_sec"] == 10.0
    assert act["latest_child_done_ts"] == int(t0 - 10.0)
    assert invoked == []


def test_rfc3339_offsets_fractional_seconds_and_parent_card_fields(tmp_path: Path) -> None:
    """Verify -07:00, +00:00, Z, fractional seconds, and direct parent card grace fields."""
    # t0 == 2026-12-26T01:19:56Z == 1798247996
    t0 = 1_798_247_996.0
    clock_now = [t0]
    shifts_dir = tmp_path / "shifts"
    brain_dir = tmp_path / "brain"

    cases = [
        # (parent_cid, child_completed_utc, expected_eff_silence, expected_ts)
        ("p-tz-neg7", "2026-12-25T18:19:46-07:00", 10.0, 1_798_247_986),
        ("p-tz-plus0", "2026-12-26T01:19:44+00:00", 12.0, 1_798_247_984),
        ("p-tz-z-frac", "2026-12-26T01:19:41.500Z", 14.5, 1_798_247_981.5),
    ]
    for parent_cid, completed_utc, _eff, _ts in cases:
        _write_transcript(brain_dir, parent_cid, mtime=t0 - 500.0)
        _write_card(
            shifts_dir,
            f"{parent_cid}.json",
            {"cid": parent_cid, "level": "L1", "role": "domain_lead", "status": "running"},
            mtime=t0 - 500.0,
        )
        _write_card(
            shifts_dir,
            f"{parent_cid}-child.json",
            {
                "cid": f"{parent_cid}-child",
                "parent_cid": parent_cid,
                "level": "L2",
                "role": "builder",
                "status": "done",
                "done": True,
                "active": False,
                "completed_utc": completed_utc,
            },
            mtime=t0 - 500.0,
        )

    # Direct parent card `child_done_age_sec`
    _write_transcript(brain_dir, "p-direct-age", mtime=t0 - 500.0)
    _write_card(
        shifts_dir,
        "p-direct-age.json",
        {
            "cid": "p-direct-age",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "child_done_age_sec": 18,
        },
        mtime=t0 - 500.0,
    )

    # Direct parent card `latest_child_done_ts`
    _write_transcript(brain_dir, "p-direct-ts", mtime=t0 - 500.0)
    _write_card(
        shifts_dir,
        "p-direct-ts.json",
        {
            "cid": "p-direct-ts",
            "level": "L1",
            "role": "domain_lead",
            "status": "running",
            "latest_child_done_ts": int(t0 - 22.0),
        },
        mtime=t0 - 500.0,
    )

    invoked: list[list[str]] = []
    daemon = _make_daemon(
        tmp_path,
        shifts_dir,
        brain_dir,
        clock_now=clock_now,
        invoked=invoked,
    )

    res = daemon.run_once()
    for parent_cid, _utc, expected_eff, expected_ts in cases:
        act = _action_by_cid(res, parent_cid)
        assert act["action"] == "skip_post_child_done_grace"
        assert act["effective_silence_sec"] == expected_eff
        assert act["latest_child_done_ts"] == expected_ts

    a_age = _action_by_cid(res, "p-direct-age")
    assert a_age["action"] == "skip_post_child_done_grace"
    assert a_age["effective_silence_sec"] == 18.0
    assert a_age["latest_child_done_ts"] == int(t0 - 18.0)

    a_ts = _action_by_cid(res, "p-direct-ts")
    assert a_ts["action"] == "skip_post_child_done_grace"
    assert a_ts["effective_silence_sec"] == 22.0
    assert a_ts["latest_child_done_ts"] == int(t0 - 22.0)
    assert invoked == []
