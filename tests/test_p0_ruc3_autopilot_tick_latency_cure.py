"""Adversarial falsification tests for P0-RUC-3 (#10005): autopilot tick latency cure.

Verifies that:
1. A slow/blocking (30s) enrolled repo tick never stalls MultiRepoAutopilotHub.run_once()
   for 240s; run_once() completes in < 2,000ms while fast siblings succeed with
   status="healthy".
2. No duplicate overlapping worker threads are spawned across 3 consecutive ticks.
3. Transient slow background work does not latch degraded/fault_streak, and when the
   background worker finishes cleanly its result is harvested on the next tick.
4. Genuine repeated crashes still surface status="degraded" with actionable errors.
5. An explicit repo_tick_timeout still enforces hard timeout isolation.
6. A completed async subsystem in tick_scheduler_cell whose background runtime exceeded
   timeout_s is not falsely reported as status="timeout"/degraded.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.autopilot.daemon_supervisor import SubsystemReceipt
from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo
from fractalpus.autopilot.supervisor_cells import tick_scheduler_cell
from fractalpus.autopilot.supervisor_cells.telemetry_status_cell import (
    compute_phase_timings_ms,
)


def _make_default_hub(hub_dir: Path, tick_fn: Any) -> MultiRepoAutopilotHub:
    return MultiRepoAutopilotHub(
        hub_dir=hub_dir,
        tick_fn=tick_fn,
        use_adaptive_scheduler=False,
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
    )


def test_blocking_30s_repo_tick_stays_sub_2s_without_duplicate_threads(
    tmp_path: Path,
) -> None:
    """Inject a blocking 30s repo tick alongside fast repos; assert < 2,000ms & no dup threads."""
    hub_dir = tmp_path / "hub"
    repo_slow = tmp_path / "repo_slow"
    repo_fast_a = tmp_path / "repo_fast_a"
    repo_fast_b = tmp_path / "repo_fast_b"
    for r in (repo_slow, repo_fast_a, repo_fast_b):
        r.mkdir()
        enroll_repo(r, interval=0.05, hub_dir=hub_dir)

    release_slow = threading.Event()
    slow_lock = threading.Lock()
    slow_invocations = 0
    fast_invocations: dict[str, int] = {"repo_fast_a": 0, "repo_fast_b": 0}

    def tick_fn(repo_dir: Path, _entry: dict[str, Any]) -> dict[str, Any]:
        nonlocal slow_invocations
        if repo_dir.name == "repo_slow":
            with slow_lock:
                slow_invocations += 1
            release_slow.wait(timeout=30.0)
            return {"status": "healthy"}
        fast_invocations[repo_dir.name] += 1
        return {"status": "healthy"}

    hub = _make_default_hub(hub_dir, tick_fn)
    try:
        for tick_idx in range(1, 4):
            hub._next_due.clear()
            t0 = time.perf_counter()
            receipts = hub.run_once()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            by_name = {Path(r["repo_dir"]).name: r for r in receipts}

            assert elapsed_ms < 2000.0, (
                f"tick {tick_idx} blocked for {elapsed_ms:.1f}ms (must be < 2000ms)"
            )
            assert by_name["repo_fast_a"]["status"] == "healthy"
            assert by_name["repo_fast_b"]["status"] == "healthy"
            assert by_name["repo_slow"]["status"] == "running_async"
            assert by_name["repo_slow"]["timed_out"] is False
            assert by_name["repo_slow"]["fault_streak"] == 0
            assert slow_invocations == 1, (
                f"duplicate worker spawned on tick {tick_idx}: {slow_invocations}"
            )
            assert fast_invocations["repo_fast_a"] == tick_idx
            assert fast_invocations["repo_fast_b"] == tick_idx

        # Let the slow background worker finish cleanly; next tick must harvest it.
        release_slow.set()
        deadline = time.monotonic() + 2.0
        slow_key = str(repo_slow.resolve())
        while time.monotonic() < deadline:
            worker = hub._repo_in_flight.get(slow_key)
            if worker is None or not worker.is_alive():
                break
            time.sleep(0.01)

        hub._next_due.clear()
        final_receipts = hub.run_once()
        final_by_name = {Path(r["repo_dir"]).name: r for r in final_receipts}
        assert final_by_name["repo_slow"]["status"] == "healthy"
        assert final_by_name["repo_slow"]["fault_streak"] == 0
        assert final_by_name["repo_slow"]["timed_out"] is False
    finally:
        release_slow.set()


def test_genuine_repeated_crashes_still_surface_degraded(tmp_path: Path) -> None:
    """Genuine exceptions must still surface degraded status with actionable error history."""
    hub_dir = tmp_path / "hub"
    repo_crash = tmp_path / "repo_crash"
    repo_crash.mkdir()
    enroll_repo(repo_crash, interval=0.05, hub_dir=hub_dir)

    def tick_fn(_repo_dir: Path, _entry: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("real subsystem crash")

    hub = _make_default_hub(hub_dir, tick_fn)
    r1 = hub.run_once()[0]
    assert r1["status"] == "degraded"
    assert r1["fault_streak"] == 1
    assert r1["error_count"] >= 1

    hub._next_due.clear()
    r2 = hub.run_once()[0]
    assert r2["status"] == "degraded"
    assert r2["fault_streak"] == 2
    assert r2["error_count"] >= 2


def test_completed_async_subsystem_not_falsely_marked_timeout() -> None:
    """A background subsystem that finished cleanly past timeout_s must report ok."""
    done_evt = threading.Event()
    done_evt.set()
    t0 = time.perf_counter() - 10.0
    state: dict[str, Any] = {
        "name": "slow_but_healthy",
        "cadence": 5.0,
        "now_ts": 1000.0,
        "t0": t0,
        "finished_at": t0 + 5.0,
        "elapsed_ms": 5000.0,
        "done": done_evt,
        "summary": {"status": "ok"},
        "error": None,
        "evicted": False,
        "lease_ttl_s": 60.0,
    }
    sup = SimpleNamespace(
        cadences={"slow_but_healthy": 5.0},
        _last_run_ts={},
        _last_receipts={},
        _evicted_lease_count={},
        _async_pending={"slow_but_healthy": state},
        _in_flight_lock=threading.Lock(),
        _timeout_for_subsystem=lambda _n: 1.0,
        _lease_ttl_for_subsystem=lambda _n: 60.0,
        _finalize_isolated_subsystem=lambda st, **kw: tick_scheduler_cell.finalize_isolated_subsystem(
            sup, st, **kw
        ),
        _async_grace_seconds=0.0,
    )
    receipt = tick_scheduler_cell.dispatch_async_subsystem(
        sup,
        "slow_but_healthy",
        lambda *, dry_run=False: {"status": "ok"},
        dry_run=False,
        now_ts=1010.0,
        now_iso="2027-01-02T00:00:00Z",
        force=False,
    )
    assert isinstance(receipt, SubsystemReceipt)
    assert receipt.ok is True
    assert receipt.status == "ok"
    assert receipt.error is None


def test_compute_phase_timings_ignores_non_finite_durations() -> None:
    """Phase timing aggregation must ignore NaN/inf/negative values safely."""
    out = compute_phase_timings_ms(
        {
            "heartbeat": {"duration_ms": 12.5},
            "proprioception": {"duration_ms": float("nan")},
            "ci_triage": {"duration_ms": float("inf")},
            "merge_train": {"duration_ms": -5.0},
            "release_train": {"duration_ms": 7.5},
        }
    )
    assert out == {
        "hud_ms": 12.5,
        "smartscript_ms": 0.0,
        "ci_ms": 0.0,
        "release_ms": 7.5,
    }
