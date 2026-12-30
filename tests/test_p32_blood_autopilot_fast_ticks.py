"""Tests for P32 Blood autopilot fast ticks wiring and S0 parity fallbacks."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.autopilot import heartbeat_supervisor
from fractalpus.autopilot.heartbeat_cells import fast_ticks
from fractalpus.autopilot.tick_latency_guard import CLASS_OK, TickLatencyGuard


def test_heartbeat_supervisor_exports_fast_ticks() -> None:
    assert callable(heartbeat_supervisor.fast_heartbeat_check)
    assert callable(heartbeat_supervisor.fast_disk_worktree_check)
    assert callable(heartbeat_supervisor.fast_smartscript_crystallizer_prefilter)
    assert callable(heartbeat_supervisor.resolve_fast_ticks_binary)


def test_fast_heartbeat_check_python_fallback_and_classification() -> None:
    ok_res = heartbeat_supervisor.fast_heartbeat_check(
        elapsed_ms=12.5,
        budget_ms=500.0,
        stale_threshold_ms=60000.0,
        consecutive_failures=0,
        failure_threshold=3,
        active_lanes=4,
        stalled_lanes=0,
        prefer_native=False,
    )
    assert ok_res["ok"] is True
    assert ok_res["backend"] == "python_fallback"
    assert ok_res["used_native"] is False
    assert ok_res["tick"] == "heartbeat"
    assert ok_res["classification"] == "ok"
    assert ok_res["healthy"] is True
    assert ok_res["should_trip_circuit"] is False
    assert ok_res["active_lanes"] == 4
    assert ok_res["stalled_lanes"] == 0

    slow_res = heartbeat_supervisor.fast_heartbeat_check(
        elapsed_ms=750.0,
        budget_ms=500.0,
        consecutive_failures=3,
        failure_threshold=3,
        prefer_native=False,
    )
    assert slow_res["classification"] == "slow_live"
    assert slow_res["healthy"] is False
    assert slow_res["should_trip_circuit"] is True

    stale_res = heartbeat_supervisor.fast_heartbeat_check(
        elapsed_ms=70000.0,
        stale_threshold_ms=60000.0,
        prefer_native=False,
    )
    assert stale_res["classification"] == "stale_post_restart"
    assert stale_res["healthy"] is False


def test_active_scar_disk_worktree_preserves_active_dirty_and_locked() -> None:
    worktrees = [
        {
            "path": "D:/wt_active_merged_old",
            "active": True,
            "dirty": False,
            "locked": False,
            "age_hours": 999,
            "pr_merged": True,
        },
        {
            "path": "D:/wt_dirty_merged_old",
            "active": False,
            "dirty": True,
            "locked": False,
            "age_hours": 999,
            "pr_merged": True,
        },
        {
            "path": "D:/wt_locked_merged_old",
            "active": False,
            "dirty": False,
            "locked": True,
            "age_hours": 999,
            "pr_merged": True,
        },
        {
            "path": "D:/wt_unmerged_old",
            "active": False,
            "dirty": False,
            "locked": False,
            "age_hours": 999,
            "pr_merged": False,
        },
        {
            "path": "D:/wt_prunable",
            "active": False,
            "dirty": False,
            "locked": False,
            "age_hours": 48,
            "pr_merged": True,
        },
    ]

    py_res = heartbeat_supervisor.fast_disk_worktree_check(
        free_gb=25.0,
        min_free_gb=10.0,
        worktrees=worktrees,
        prefer_native=False,
    )
    assert py_res["ok"] is True
    assert py_res["backend"] == "python_fallback"
    assert py_res["used_native"] is False
    assert py_res["tick"] == "disk_worktree_watchdog"
    assert py_res["disk_ok"] is True
    assert "D:/wt_active_merged_old" in py_res["preserve_paths"]
    assert "D:/wt_active_merged_old" not in py_res["prune_candidates"]
    assert "D:/wt_dirty_merged_old" in py_res["preserve_paths"]
    assert "D:/wt_locked_merged_old" in py_res["preserve_paths"]
    assert "D:/wt_unmerged_old" in py_res["preserve_paths"]
    assert py_res["prune_candidates"] == ["D:/wt_prunable"]
    assert py_res["active_preserved_count"] == 1

    if fast_ticks.resolve_fast_ticks_binary() is not None:
        native_res = heartbeat_supervisor.fast_disk_worktree_check(
            free_gb=25.0,
            min_free_gb=10.0,
            worktrees=worktrees,
            prefer_native=True,
        )
        assert native_res["ok"] is True
        assert native_res["backend"] == "blood_native"
        assert native_res["used_native"] is True
        assert "D:/wt_active_merged_old" in native_res["preserve_paths"]
        assert "D:/wt_active_merged_old" not in native_res["prune_candidates"]
        assert native_res["prune_candidates"] == py_res["prune_candidates"]
        assert native_res["active_preserved_count"] == py_res["active_preserved_count"]


def test_smartscript_crystallizer_prefilter_python_and_native_parity() -> None:
    candidates = [
        {
            "name": "status_check",
            "repeat_count": 5,
            "deterministic": True,
            "avg_ms": 12.0,
            "has_side_effects": False,
        },
        {
            "name": "once_only",
            "repeat_count": 1,
            "deterministic": True,
            "avg_ms": 5.0,
            "has_side_effects": False,
        },
        {
            "name": "nondet_job",
            "repeat_count": 4,
            "deterministic": False,
            "avg_ms": 8.0,
            "has_side_effects": False,
        },
        {
            "name": "side_effect_job",
            "repeat_count": 4,
            "deterministic": True,
            "avg_ms": 8.0,
            "has_side_effects": True,
        },
    ]

    py_res = heartbeat_supervisor.fast_smartscript_crystallizer_prefilter(
        candidates=candidates,
        min_repeats=2,
        prefer_native=False,
    )
    assert py_res["ok"] is True
    assert py_res["tick"] == "smartscript_crystallizer"
    assert py_res["eligible"] == ["status_check"]
    assert py_res["skipped"] == ["once_only", "nondet_job", "side_effect_job"]
    assert py_res["eligible_count"] == 1
    assert py_res["used_native"] is False

    if fast_ticks.resolve_fast_ticks_binary() is not None:
        native_res = heartbeat_supervisor.fast_smartscript_crystallizer_prefilter(
            candidates=candidates,
            min_repeats=2,
            prefer_native=True,
        )
        assert native_res["backend"] == "blood_native"
        assert native_res["used_native"] is True
        assert native_res["eligible"] == py_res["eligible"]
        assert native_res["skipped"] == py_res["skipped"]
        assert native_res["eligible_count"] == py_res["eligible_count"]


def test_graceful_fallback_when_binary_missing(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_autopilot_fast_ticks"
    res = heartbeat_supervisor.fast_heartbeat_check(
        elapsed_ms=5.0,
        prefer_native=True,
        binary_path=missing,
    )
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False


def test_tick_latency_guard_run_fast_prefilter_subsecond() -> None:
    guard = TickLatencyGuard(default_budget_ms=500.0)

    hb = guard.run_fast_prefilter(
        "heartbeat",
        {"elapsed_ms": 8.0, "active_lanes": 2, "stalled_lanes": 0},
        prefer_native=False,
    )
    assert hb.ok is True
    assert hb.classification == CLASS_OK
    assert hb.elapsed_ms < 500.0
    assert hb.value["tick"] == "heartbeat"

    dw = guard.run_fast_prefilter(
        "disk_worktree_watchdog",
        {
            "free_gb": 50.0,
            "worktrees": [
                {
                    "path": "D:/wt_live",
                    "active": True,
                    "dirty": False,
                    "locked": False,
                    "age_hours": 500,
                    "pr_merged": True,
                }
            ],
        },
        prefer_native=False,
    )
    assert dw.ok is True
    assert dw.elapsed_ms < 500.0
    assert "D:/wt_live" in dw.value["preserve_paths"]

    sc = guard.run_fast_prefilter(
        "smartscript_crystallizer",
        {
            "min_repeats": 2,
            "candidates": [
                {
                    "name": "fast_op",
                    "repeat_count": 3,
                    "deterministic": True,
                    "avg_ms": 4.0,
                    "has_side_effects": False,
                }
            ],
        },
        prefer_native=False,
    )
    assert sc.ok is True
    assert sc.elapsed_ms < 500.0
    assert sc.value["eligible"] == ["fast_op"]

    with pytest.raises(ValueError, match="Unsupported fast prefilter subsystem"):
        guard.run_fast_prefilter("unknown_subsystem", {})
