"""Behavioral edge-case tests for CoS shard pool & cross-OS process runner hardening."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.autopilot.cos_shard_pool import CosShardPool, _default_merge_runner
from fractalpus.autopilot.cross_os_proc import (
    CrashRestartPolicy,
    ProcessIdentity,
    SupervisorSelfHealer,
    atomic_write_lockfile,
    build_detached_popen_kwargs,
    inspect_pid_lock,
    interprocess_file_lock,
    verify_process_ownership,
)


class _FakeGovernor:
    cpu_pause_threshold = 90.0

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def evaluate(self) -> dict:
        return dict(self._payload)


def test_cos_shard_pool_rejects_non_finite_and_bool_params(tmp_path: Path) -> None:
    for bad in (math.nan, math.inf, -math.inf, True, False):
        with pytest.raises(ValueError):
            CosShardPool(repo_root=tmp_path, default_ttl_sec=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CosShardPool(repo_root=tmp_path, prs_per_shard_target=bad)  # type: ignore[arg-type]

    pool = CosShardPool(repo_root=tmp_path)
    with pytest.raises(ValueError):
        pool.plan_scaling(open_prs=2, prs_per_shard_target=math.nan)
    with pytest.raises(ValueError):
        pool.route_pr_ready([1], ttl_sec=math.inf)
    with pytest.raises(ValueError):
        pool.run_shard_precheck_and_ops(1, "@cos-1", ttl_sec=math.nan)
    with pytest.raises(ValueError):
        _default_merge_runner(["echo", "ok"], cwd=tmp_path, timeout=math.nan)
    with pytest.raises(ValueError):
        _default_merge_runner(["echo", "ok"], cwd=tmp_path, timeout=0.0)


def test_plan_scaling_fails_closed_on_non_finite_governor_telemetry(tmp_path: Path) -> None:
    gov = _FakeGovernor(
        {
            "retry_after_sec": math.nan,
            "free_ram_gb": 16.0,
            "min_ram_headroom_gb": 2.0,
            "cpu_percent": 10.0,
            "can_spawn": True,
            "recommended_delta": 4,
            "reason": "headroom_ok",
        }
    )
    pool = CosShardPool(repo_root=tmp_path, governor=gov)  # type: ignore[arg-type]
    plan = pool.plan_scaling(open_prs=6, current_shards=0)
    assert plan.backpressure_active is True
    assert plan.spawn_delta == 0
    assert plan.reason == "non_finite_governor_telemetry"


def test_route_pr_ready_records_invalid_pr_numbers_and_rejects_bool(tmp_path: Path) -> None:
    pool = CosShardPool(repo_root=tmp_path)
    with pytest.raises(ValueError):
        pool.route_pr_ready([True], dry_run=True)  # type: ignore[list-item]

    result = pool.route_pr_ready([0, -5], shard_candidates=["@cos-1"], dry_run=True)
    assert result["routed_count"] == 0
    statuses = [d["status"] for d in result["decisions"]]
    assert statuses == ["invalid_pr_number", "invalid_pr_number"]
    assert all(d["reason"] == "pr_number_must_be_positive" for d in result["decisions"])


def test_crash_restart_policy_rejects_non_finite_and_bool() -> None:
    for bad in (math.nan, math.inf, -math.inf, True, False):
        with pytest.raises(ValueError):
            CrashRestartPolicy(base_backoff_sec=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CrashRestartPolicy(max_backoff_sec=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CrashRestartPolicy(backoff_multiplier=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CrashRestartPolicy(create_time_tolerance_sec=bad)  # type: ignore[arg-type]


def test_cross_os_proc_rejects_non_finite_delays_and_timeouts(tmp_path: Path) -> None:
    lock_file = tmp_path / "state.json"
    with pytest.raises(ValueError):
        atomic_write_lockfile(lock_file, {"ok": True}, base_delay_sec=math.nan)
    with pytest.raises(ValueError):
        atomic_write_lockfile(lock_file, {"ok": True}, max_delay_sec=math.inf)
    with (
        pytest.raises(ValueError),
        interprocess_file_lock(tmp_path / "proc.lock", timeout_sec=math.nan),
    ):
        pass
    with pytest.raises(ValueError):
        verify_process_ownership(1234, create_time_tolerance_sec=math.inf)


def test_non_finite_create_time_fails_closed(tmp_path: Path) -> None:
    ok, reason = verify_process_ownership(
        1234,
        {"create_time": math.nan},
        identity_fn=lambda pid: ProcessIdentity(pid=pid, create_time=100.0, cmdline=("python",)),
    )
    assert ok is False
    assert reason == "ownership_unknown"

    lock_path = tmp_path / "daemon.pid"
    lock_path.write_text(json.dumps({"pid": 1234, "create_time": math.inf}), encoding="utf-8")
    insp = inspect_pid_lock(
        lock_path,
        pid_alive_fn=lambda _pid: True,
        identity_fn=lambda pid: ProcessIdentity(pid=pid, create_time=100.0, cmdline=("python",)),
    )
    assert insp.status == "pid_reused_create_time_mismatch"
    assert insp.is_stale is True


def test_supervisor_self_healer_rejects_non_finite_clock(tmp_path: Path) -> None:
    healer = SupervisorSelfHealer(clock=lambda: math.nan)
    with pytest.raises(ValueError):
        healer.check_and_heal(tmp_path / "missing.pid", lambda: {"pid": 9999, "ok": True})


def test_build_detached_popen_kwargs_silent_no_window_win32() -> None:
    kwargs = build_detached_popen_kwargs(platform="win32", silent_no_window=True)
    # CREATE_NO_WINDOW (0x08000000) must be set when silent_no_window=True
    assert (kwargs["creationflags"] & 0x08000000) != 0
