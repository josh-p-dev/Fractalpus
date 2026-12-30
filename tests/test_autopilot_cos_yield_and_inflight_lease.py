"""Behavioral tests for fast @cos yield (<100ms) and honest in-flight lease TTL reporting."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.daemon_supervisor import (
    ASYNC_BACKGROUND_SUBSYSTEMS,
    AutopilotDaemonSupervisor,
)
from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor
from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2


def _make_governor(repo_dir: Path) -> DynamicResourceGovernor:
    return DynamicResourceGovernor(
        repo_root=repo_dir,
        ram_probe=lambda: 32.0,
        cpu_probe=lambda: 10.0,
        worktree_probe=lambda: 1,
        clock=lambda: 2000.0,
    )


def test_merge_train_yielded_to_cos_fast_under_100ms_with_zero_gh_calls(
    tmp_path: Path,
) -> None:
    """Yielding to an active @cos completes in <100ms with zero gh/network calls even with 500+ flat shift cards."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True)

    # Populate 500 unrelated flat shift cards to simulate a real mature shifts directory.
    for idx in range(500):
        (shifts_dir / f"old_shift_{idx:04d}.json").write_text(
            json.dumps(
                {
                    "conversation_id": f"cid-old-{idx:04d}",
                    "role": "builder",
                    "slot": f"w{idx}",
                    "status": "retired",
                }
            ),
            encoding="utf-8",
        )

    # Register an active @cos in .ops/bus_directory.json.
    (ops_dir / "bus_directory.json").write_text(
        json.dumps(
            {
                "entries": {
                    "@cos": {
                        "role_key": "@cos",
                        "role": "chief_of_staff",
                        "conversation_id": "cid-live-cos-001",
                        "slot": "l1_cos",
                        "status": "active",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    gh_calls: list[Any] = []

    def _forbidden_runner(*args: Any, **kwargs: Any) -> Any:
        gh_calls.append((args, kwargs))
        raise AssertionError("gh/network command must not be called when yielding to @cos")

    daemon = MergeTrainDaemonV2(
        repo_dir=tmp_path,
        dry_run=False,
        shifts_dir=shifts_dir,
        runner=_forbidden_runner,
    )
    daemon._poll_open_prs = _forbidden_runner  # type: ignore[method-assign]

    t0 = time.perf_counter()
    cycle = daemon.run_once()
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert cycle.status == "yielded_to_cos"
    assert cycle.yielded_to_cos is not None
    assert cycle.yielded_to_cos["conversation_id"] == "cid-live-cos-001"
    assert cycle.yielded_to_cos["source"] == "bus_directory"
    assert gh_calls == []
    assert elapsed_ms < 100.0, f"yielded_to_cos took {elapsed_ms:.2f}ms (expected < 100ms)"


def test_rsi_living_is_in_async_background_subsystems() -> None:
    assert "rsi_living" in ASYNC_BACKGROUND_SUBSYSTEMS


def test_in_flight_within_valid_lease_reports_running_async_and_daemon_running(
    tmp_path: Path,
) -> None:
    """An in-flight subsystem with lease_remaining_s > 0 reports ok=True, running_async and keeps daemon running."""
    release_evt = threading.Event()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat",),
        cadences={"heartbeat": 60.0},
        subsystem_timeouts={"heartbeat": 0.08},
        subsystem_lease_ttls={"heartbeat": 10.0},
        governor=_make_governor(tmp_path),
        clock=lambda: 2000.0,
    )
    sup._run_heartbeat = lambda *, dry_run: (release_evt.wait(timeout=5.0), {"ok": True})[1]  # type: ignore[method-assign]

    try:
        # Tick 1: heartbeat exceeds 80ms timeout, stays in flight with 10s lease TTL.
        tick1 = sup.tick(dry_run=False, force_all=True)
        assert tick1["subsystems"]["heartbeat"]["status"] == "timeout"

        # Tick 2: lease_remaining_s > 0 -> must report ok=True, status="running_async", daemon status="running".
        tick2 = sup.tick(dry_run=False, force_all=False)
        hb2 = tick2["subsystems"]["heartbeat"]
        assert hb2["ok"] is True
        assert hb2["status"] == "running_async"
        assert hb2["error"] is None
        assert hb2["summary"]["lease_remaining_s"] > 0
        assert tick2["status"] == "running"
    finally:
        release_evt.set()


def test_expired_lease_reports_in_flight_timeout_and_evicts_honestly(
    tmp_path: Path,
) -> None:
    """An actually expired lease (lease_elapsed_s >= lease_ttl_s) reports in_flight_timeout / triggers eviction."""
    release_evt = threading.Event()
    sup = AutopilotDaemonSupervisor(
        repo_dir=tmp_path,
        subsystems=("heartbeat",),
        cadences={"heartbeat": 60.0},
        subsystem_timeouts={"heartbeat": 0.05},
        subsystem_lease_ttls={"heartbeat": 0.12},
        governor=_make_governor(tmp_path),
        clock=lambda: 2000.0,
    )

    class _UnkillableProc:
        pid = 999999

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> None:
            return None

    try:
        # Case A: Expired lease with an unkillable child process -> _evict_if_expired_locked retains lease
        # and _check_stalled_in_flight MUST report ok=False, status="in_flight_timeout".
        t_block = threading.Thread(target=release_evt.wait, args=(5.0,), daemon=True)
        t_block.start()
        now_mono = time.monotonic()
        with sup._in_flight_lock:
            sup._in_flight["heartbeat"] = {
                "name": "heartbeat",
                "thread": t_block,
                "process": _UnkillableProc(),
                "t0_mono": now_mono - 1.0,
                "lease_ttl_s": 0.12,
                "lease_expires_mono": now_mono - 0.5,
                "cancel_event": threading.Event(),
                "evicted": False,
            }

        tick_expired = sup.tick(dry_run=False, force_all=False)
        hb_exp = tick_expired["subsystems"]["heartbeat"]
        assert hb_exp["ok"] is False
        assert hb_exp["status"] == "in_flight_timeout"
        assert hb_exp["error"] == "previous_execution_still_running"
        assert tick_expired["status"] == "degraded"

        # Case B: Expired lease with a normal cooperative thread -> evict_expired_in_flight evicts it honestly.
        with sup._in_flight_lock:
            sup._in_flight["heartbeat"]["process"] = None
        evicted = sup.evict_expired_in_flight("heartbeat")
        assert "heartbeat" in evicted
        assert sup.lease_health()["evicted_counts"].get("heartbeat", 0) >= 1
    finally:
        release_evt.set()
