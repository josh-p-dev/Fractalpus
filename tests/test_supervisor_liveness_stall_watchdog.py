"""Behavioral tests for supervisor liveness and high-fanout stall watchdog precision (#5971)."""
from __future__ import annotations

import json
import math
import os
import pathlib

from fractalpus.supervisor.common import EVENT_STALL_IDLE, EVENT_STALL_SUBTREE
from fractalpus.supervisor.liveness import (
    check_child_liveness,
    detect_active_background_tasks,
    has_active_descendants,
)
from fractalpus.supervisor.stall import (
    ZeroPollStallDetector,
    evaluate_stall_idle,
    evaluate_stall_subtree,
)


def test_evaluate_stall_idle_rejects_non_finite_and_clock_skew() -> None:
    assert (
        evaluate_stall_idle(
            "s-idle-nan",
            "cid-nan",
            conv_state="IDLE",
            last_progress_ts=100.0,
            now_ts=math.nan,
            stall_seconds=10.0,
            liveness={"busy": False},
        )
        is None
    )
    assert (
        evaluate_stall_idle(
            "s-idle-inf",
            "cid-inf",
            conv_state="IDLE",
            last_progress_ts=math.inf,
            now_ts=200.0,
            stall_seconds=10.0,
            liveness={"busy": False},
        )
        is None
    )
    # Backward clock skew: now_ts < last_progress_ts must not trigger a false stall.
    assert (
        evaluate_stall_idle(
            "s-idle-skew",
            "cid-skew",
            conv_state="IDLE",
            last_progress_ts=500.0,
            now_ts=450.0,
            stall_seconds=10.0,
            liveness={"busy": False},
        )
        is None
    )


def test_evaluate_stall_idle_suppresses_busy_waiting_coordinator_and_flags_real_stall() -> None:
    assert (
        evaluate_stall_idle(
            "s-coord",
            "cid-coord",
            conv_state="IDLE",
            last_progress_ts=100.0,
            now_ts=900.0,
            stall_seconds=60.0,
            liveness={"busy": True, "waiting_parent": True, "children_busy": True},
        )
        is None
    )
    evt = evaluate_stall_idle(
        "s-stalled",
        "cid-stalled",
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=250.0,
        stall_seconds=60.0,
        liveness={"busy": False},
    )
    assert evt is not None
    assert evt["event"] == EVENT_STALL_IDLE
    assert evt["data"]["idle_seconds"] == 150.0


def test_evaluate_stall_subtree_rejects_non_finite_and_clock_skew() -> None:
    live = {"children_busy": True, "swarm_busy": False, "active_descendants": ["d-1"]}
    assert (
        evaluate_stall_subtree(
            "s-sub-nan",
            "cid-sub-nan",
            conv_state="IDLE",
            last_subtree_progress_ts=100.0,
            now_ts=math.nan,
            stall_seconds=30.0,
            liveness=live,
        )
        is None
    )
    assert (
        evaluate_stall_subtree(
            "s-sub-skew",
            "cid-sub-skew",
            conv_state="IDLE",
            last_subtree_progress_ts=300.0,
            now_ts=200.0,
            stall_seconds=30.0,
            liveness=live,
        )
        is None
    )
    # Background task busy suppresses subtree stall alarm.
    assert (
        evaluate_stall_subtree(
            "s-sub-bg",
            "cid-sub-bg",
            conv_state="IDLE",
            last_subtree_progress_ts=100.0,
            now_ts=900.0,
            stall_seconds=30.0,
            liveness={**live, "background_task_busy": True},
        )
        is None
    )
    evt = evaluate_stall_subtree(
        "s-sub-stalled",
        "cid-sub-stalled",
        conv_state="IDLE",
        last_subtree_progress_ts=100.0,
        now_ts=200.0,
        stall_seconds=30.0,
        liveness={**live, "active_descendants": ["d-slow", "d-fast"]},
        subtree_snapshot={
            "member_latest_mtime": {"d-slow": 105.0, "d-fast": 190.0},
            "member_slots": {"d-slow": "slot-slow", "d-fast": "slot-fast"},
        },
    )
    assert evt is not None
    assert evt["event"] == EVENT_STALL_SUBTREE
    assert evt["data"]["offending_cid"] == "d-slow"
    assert evt["data"]["offending_slot"] == "slot-slow"


def test_zero_poll_stall_detector_monotonic_progress_and_observer() -> None:
    seen: list[dict] = []
    det = ZeroPollStallDetector(
        "s-det",
        "cid-det",
        stall_seconds=30.0,
        last_progress_ts=100.0,
        on_stall=seen.append,
    )
    det.notify_progress(now_ts=150.0, detail="step-1")
    # Skewed backward or non-finite timestamps must not regress progress.
    det.notify_progress(now_ts=120.0, detail="skewed")
    det.notify_progress(now_ts=math.nan, detail="bad")
    assert det.last_progress_ts == 150.0

    # At t=175 only 25s elapsed -> no stall.
    assert det.check_stall(now_ts=175.0, liveness={"busy": False}) is None
    assert seen == []

    # At t=185 -> 35s elapsed -> stall emitted once to observer.
    evt = det.check_stall(now_ts=185.0, liveness={"busy": False})
    assert evt is not None
    assert len(seen) == 1
    assert seen[0]["event"] == EVENT_STALL_IDLE


def test_detect_active_background_tasks_clamps_future_mtime_and_tracks_completion(
    tmp_path: pathlib.Path,
) -> None:
    cid = "cid-bg-clock"
    brain_root = tmp_path / "brain_root"
    tasks_dir = brain_root / "brain" / cid / ".system_generated" / "tasks"
    logs_dir = brain_root / "brain" / cid / ".system_generated" / "logs"
    tasks_dir.mkdir(parents=True)
    logs_dir.mkdir(parents=True)

    task_log = tasks_dir / "task-99.log"
    task_log.write_text("working\n", encoding="utf-8")
    # Simulate clock skew: file mtime 120s ahead of now_s.
    now_s = 1_700_000_000.0
    os.utime(task_log, (now_s + 120.0, now_s + 120.0))

    busy, info = detect_active_background_tasks(
        cid,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now_s,
    )
    assert busy is True
    assert info["latest_mtime_age_s"] == 0.0
    assert "task-99.log" in info["active_task_files"]

    # Mark task finished in transcript -> no longer reported busy.
    tx = logs_dir / "transcript.jsonl"
    tx.write_text(
        json.dumps({"content": "Started background task with task id: task-99"}) + "\n"
        + json.dumps({"content": "Task id task-99 finished successfully"}) + "\n",
        encoding="utf-8",
    )
    busy_after, _ = detect_active_background_tasks(
        cid,
        brain_roots=[brain_root],
        active_window_s=60.0,
        now_s=now_s,
    )
    assert busy_after is False


def test_has_active_descendants_high_fanout_and_cycle_safe() -> None:
    l2_kids = [f"l2-{i}" for i in range(12)]
    graph: dict[str, list[str]] = {"l1-root": l2_kids}
    for i, l2 in enumerate(l2_kids):
        graph[l2] = [f"l3-{i}-a", f"l3-{i}-b"]
    # Add a cycle back to root to verify cycle safety.
    graph["l3-0-a"] = ["l1-root", "l2-0"]

    desc = has_active_descendants(
        "l1-root",
        None,
        active_children_fn=lambda cid, _sd: graph.get(cid, []),
    )
    # 12 L2 + 24 L3 = 36 active descendants discovered with zero invented caps.
    assert len(desc) == 36
    assert "l1-root" not in desc

    liveness = check_child_liveness(
        "l1-root",
        None,
        has_recent_activity_fn=lambda _cid, **_kw: False,
        active_children_fn=lambda cid, _sd: graph.get(cid, []),
    )
    assert liveness["busy"] is True
    assert liveness["children_busy"] is True
    assert liveness["reason"] == "children_active"
    assert len(liveness["active_descendants"]) == 36
