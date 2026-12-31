"""Behavioral resilience tests for MultiRepoAutopilotHub and StuckSwarmDetector (CP-2 #5891)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo
from fractalpus.autopilot.stuck_swarm_detector import StuckSwarmDetector


def _make_hub(tmp_path: Path, tick_fn: Any, repo_tick_timeout: float | None = None) -> MultiRepoAutopilotHub:
    hub_dir = tmp_path / "hub"
    return MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=tick_fn,
        repo_tick_timeout=repo_tick_timeout,
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
    )


def test_raising_repo_isolated_and_recovers(tmp_path: Path) -> None:
    repo_bad = tmp_path / "repo_bad"
    repo_ok = tmp_path / "repo_ok"
    repo_bad.mkdir()
    repo_ok.mkdir()

    hub_dir = tmp_path / "hub"
    enroll_repo(repo_bad, interval=0.05, hub_dir=hub_dir)
    enroll_repo(repo_ok, interval=0.05, hub_dir=hub_dir)

    should_fail = {"flag": True}
    calls: list[str] = []

    def tick_fn(repo_dir: Path, _entry: dict[str, Any]) -> dict[str, Any]:
        calls.append(repo_dir.name)
        if repo_dir.name == "repo_bad" and should_fail["flag"]:
            raise RuntimeError("simulated repo crash")
        return {"status": "running"}

    hub = _make_hub(tmp_path, tick_fn)
    receipts = hub.run_once()
    by_name = {Path(r["repo_dir"]).name: r for r in receipts}

    assert by_name["repo_bad"]["status"] == "degraded"
    assert by_name["repo_bad"]["error_count"] == 1
    assert by_name["repo_bad"]["fault_streak"] == 1
    assert by_name["repo_bad"]["timed_out"] is False

    assert by_name["repo_ok"]["status"] == "running"
    assert by_name["repo_ok"]["error_count"] == 0
    assert by_name["repo_ok"]["fault_streak"] == 0

    # Recovery: once repo_bad succeeds again, fault_streak resets to 0.
    should_fail["flag"] = False
    hub._next_due.clear()
    receipts_after = hub.run_once()
    by_name_after = {Path(r["repo_dir"]).name: r for r in receipts_after}
    assert by_name_after["repo_bad"]["status"] == "running"
    assert by_name_after["repo_bad"]["fault_streak"] == 0
    assert "repo_ok" in calls


def test_hung_repo_times_out_without_stalling_sibling(tmp_path: Path) -> None:
    repo_hung = tmp_path / "repo_hung"
    repo_fast = tmp_path / "repo_fast"
    repo_hung.mkdir()
    repo_fast.mkdir()

    hub_dir = tmp_path / "hub"
    enroll_repo(repo_hung, interval=0.05, hub_dir=hub_dir)
    enroll_repo(repo_fast, interval=0.05, hub_dir=hub_dir)

    release_hung = threading.Event()
    hung_invocations = 0
    fast_invocations = 0

    def tick_fn(repo_dir: Path, _entry: dict[str, Any]) -> dict[str, Any]:
        nonlocal hung_invocations, fast_invocations
        if repo_dir.name == "repo_hung":
            hung_invocations += 1
            release_hung.wait(timeout=5.0)
            return {"status": "running"}
        fast_invocations += 1
        return {"status": "running"}

    hub = _make_hub(tmp_path, tick_fn, repo_tick_timeout=0.08)
    try:
        t0 = time.monotonic()
        receipts = hub.run_once()
        elapsed = time.monotonic() - t0
        by_name = {Path(r["repo_dir"]).name: r for r in receipts}

        assert elapsed < 1.5
        assert by_name["repo_hung"]["status"] == "degraded"
        assert by_name["repo_hung"]["timed_out"] is True
        assert by_name["repo_hung"]["fault_streak"] == 1
        assert by_name["repo_fast"]["status"] == "running"
        assert fast_invocations == 1

        # Second pass while repo_hung is still blocked skips duplicate thread spawn.
        hub._next_due.clear()
        receipts2 = hub.run_once()
        by_name2 = {Path(r["repo_dir"]).name: r for r in receipts2}
        assert by_name2["repo_hung"]["timed_out"] is True
        assert by_name2["repo_hung"]["fault_streak"] == 2
        assert hung_invocations == 1
        assert fast_invocations == 2
    finally:
        release_hung.set()


def test_streaming_lane_with_monotonic_progress_has_no_false_positive(tmp_path: Path) -> None:
    now = 1_000_000.0
    delivered: list[tuple[str, str, dict[str, Any]]] = []

    def clock() -> float:
        return now

    def sender(target_cid: str, kind: str, payload: dict[str, Any]) -> None:
        delivered.append((target_cid, kind, payload))

    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        clock=clock,
        bus_sender=sender,
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
    )

    cards = {
        "l0-main": {"cid": "l0-main", "level": "L0", "status": "RUNNING"},
        "worker-stream": {
            "cid": "worker-stream",
            "level": "L3",
            "parent_cid": "l0-main",
            "run_state": "IDLE",
            "idle_age_sec": 300.0,
            "step_count": 5,
            "output_bytes": 1024,
        },
    }

    events1 = detector.sweep(cards, check_prs=False)
    assert events1 == []
    assert delivered == []

    # Advance clock past escalate threshold while monotonic progress advances.
    now += 150.0
    cards["worker-stream"]["step_count"] = 6
    cards["worker-stream"]["output_bytes"] = 2048
    events2 = detector.sweep(cards, check_prs=False)
    assert events2 == []
    assert delivered == []


def test_stalled_idle_lane_nudges_and_escalates_and_guards_pinned_l0_l1(tmp_path: Path) -> None:
    now = 2_000_000.0
    delivered: list[tuple[str, str, dict[str, Any]]] = []
    retired_cmds: list[list[str]] = []

    def sender(target_cid: str, kind: str, payload: dict[str, Any]) -> None:
        delivered.append((target_cid, kind, payload))

    def retire_runner(cmd: list[str]) -> None:
        retired_cmds.append(cmd)

    detector = StuckSwarmDetector(
        repo_root=tmp_path,
        clock=lambda: now,
        bus_sender=sender,
        retire_runner=retire_runner,
        nudge_threshold_sec=120.0,
        escalate_threshold_sec=240.0,
        zombie_archive_age_sec=300.0,
    )

    cards = {
        "l0-pinned": {
            "cid": "l0-pinned",
            "level": "L0",
            "pinned": True,
            "done": True,
            "completed_epoch": now - 900.0,
            "status": "completed",
        },
        "l1-lane": {
            "cid": "l1-lane",
            "level": "L1",
            "done": True,
            "completed_epoch": now - 900.0,
            "status": "completed",
        },
        "l3-pinned": {
            "cid": "l3-pinned",
            "level": "L3",
            "pinned": True,
            "done": True,
            "completed_epoch": now - 900.0,
            "status": "completed",
        },
        "l3-stalled": {
            "cid": "l3-stalled",
            "level": "L3",
            "parent_cid": "l0-pinned",
            "run_state": "IDLE",
            "idle_age_sec": 180.0,
            "step_count": 3,
        },
    }

    # First observation records initial progress snapshot; advance without progress to stall.
    detector.sweep(cards, check_prs=False)
    now += 130.0
    events_nudge = detector.sweep(cards, check_prs=False)
    actions_nudge = [e["action"] for e in events_nudge]
    assert "stuck_swarm_nudge" in actions_nudge
    assert retired_cmds == []

    # Escalate when idle age exceeds escalate threshold without progress.
    cards["l3-stalled"]["idle_age_sec"] = 300.0
    events_esc = detector.sweep(cards, check_prs=False)
    actions_esc = [e["action"] for e in events_esc]
    assert "stuck_swarm_escalate" in actions_esc
    assert retired_cmds == []
