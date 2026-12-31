"""Behavioral hardening tests for worktree_pool and machine_pressure_broker (#6402)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bus import machine_pressure_broker as mpb
from fractalpus.bus import worktree_pool as wp
from fractalpus.infra.volume_pool import VolumeInfo


def _good_pressure(
    *,
    total_ram_mb: float = 16384.0,
    avail_ram_mb: float = 8192.0,
    cpu_busy_ratio: float = 0.25,
) -> dict[str, Any]:
    return {
        "total_ram_mb": total_ram_mb,
        "avail_ram_mb": avail_ram_mb,
        "cpu_busy_ratio": cpu_busy_ratio,
    }


def _make_volume(tmp_path: Path, free_gb: float = 100.0) -> VolumeInfo:
    base = tmp_path / "vol"
    base.mkdir(parents=True, exist_ok=True)
    total_bytes = 200 * 1024**3
    free_bytes = int(free_gb * 1024**3)
    return VolumeInfo(
        root=str(base),
        writable_base=str(base),
        total_bytes=total_bytes,
        used_bytes=max(0, total_bytes - free_bytes),
        free_bytes=free_bytes,
        free_gb=free_gb,
        device_id="test-dev-0",
        filesystem="NTFS",
        is_local_fixed=True,
        is_writable=True,
    )


def test_inspect_machine_pressure_sanitizes_non_finite_values(tmp_path: Path) -> None:
    bad_samples = [
        {"total_ram_mb": float("nan"), "avail_ram_mb": float("inf"), "cpu_busy_ratio": float("nan")},
        {"total_ram_mb": float("inf"), "avail_ram_mb": float("-inf"), "cpu_busy_ratio": float("inf")},
        {"total_ram_mb": "bad", "avail_ram_mb": None, "cpu_busy_ratio": "bad"},
        {"total_ram_mb": 4096.0, "avail_ram_mb": 99999.0, "cpu_busy_ratio": 2.5},
    ]
    for sample in bad_samples:
        report = mpb.inspect_machine_pressure(
            lease_dir=tmp_path,
            pressure_sampler=lambda s=sample: s,
            pid_alive_fn=lambda _pid: True,
        )
        assert math.isfinite(report["total_ram_mb"])
        assert math.isfinite(report["avail_ram_mb"])
        assert math.isfinite(report["effective_avail_ram_mb"])
        assert math.isfinite(report["effective_free_ram_ratio"])
        assert 0.0 <= report["cpu_busy_ratio"] <= 1.0
        assert 0.0 <= report["effective_free_ram_ratio"] <= 1.0
        if report["total_ram_mb"] > 0.0:
            assert report["avail_ram_mb"] <= report["total_ram_mb"]


def test_acquire_machine_lease_fails_closed_on_non_finite_and_bad_sampler(tmp_path: Path) -> None:
    bad_samples = [
        _good_pressure(total_ram_mb=float("nan")),
        _good_pressure(avail_ram_mb=float("inf")),
        _good_pressure(cpu_busy_ratio=float("nan")),
        {"total_ram_mb": "corrupt", "avail_ram_mb": 1024.0, "cpu_busy_ratio": 0.1},
    ]
    for sample in bad_samples:
        res = mpb.acquire_machine_lease(
            "unit-test",
            estimated_ram_mb=256.0,
            timeout_seconds=0.0,
            lease_dir=tmp_path,
            pressure_sampler=lambda s=sample: s,
            pid_alive_fn=lambda _pid: True,
        )
        assert res["ok"] is False
        assert res["acquired"] is False
        assert res["reason"] == "pressure_timeout"


@pytest.mark.parametrize("bad_pid", [0, -1, True, False, "123"])
def test_acquire_machine_lease_rejects_invalid_pid(tmp_path: Path, bad_pid: Any) -> None:
    with pytest.raises(ValueError, match="pid"):
        mpb.acquire_machine_lease(
            "unit-test",
            pid=bad_pid,
            lease_dir=tmp_path,
            pressure_sampler=_good_pressure,
        )


def test_acquire_machine_lease_rejects_non_finite_thresholds(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        mpb.acquire_machine_lease("t", estimated_ram_mb=float("nan"), lease_dir=tmp_path)
    with pytest.raises(ValueError):
        mpb.acquire_machine_lease("t", ttl_seconds=0.0, lease_dir=tmp_path)
    with pytest.raises(ValueError):
        mpb.acquire_machine_lease("t", timeout_seconds=-1.0, lease_dir=tmp_path)
    with pytest.raises(ValueError):
        mpb.acquire_machine_lease("t", min_free_ram_ratio=1.5, lease_dir=tmp_path)
    with pytest.raises(ValueError):
        mpb.acquire_machine_lease("t", max_cpu_busy_ratio=float("inf"), lease_dir=tmp_path)


def test_machine_pressure_lease_lifecycle_and_dead_pid_reclaim(tmp_path: Path) -> None:
    alive_pids = {101, 202}
    with mpb.machine_pressure_lease(
        "build",
        estimated_ram_mb=2048.0,
        timeout_seconds=0.1,
        lease_dir=tmp_path,
        pressure_sampler=_good_pressure,
        pid_alive_fn=lambda pid: pid in alive_pids,
        pid=101,
    ) as lease:
        assert lease["acquired"] is True
        mid = mpb.inspect_machine_pressure(
            lease_dir=tmp_path,
            pressure_sampler=_good_pressure,
            pid_alive_fn=lambda pid: pid in alive_pids,
        )
        assert mid["active_lease_count"] == 1
        assert mid["reserved_ram_mb"] == 2048.0

    # After context exit, lease must be released
    after = mpb.reclaim_dead_leases(
        lease_dir=tmp_path,
        pid_alive_fn=lambda pid: pid in alive_pids,
    )
    assert after["remaining_count"] == 0

    # Acquire a lease for PID 202, then simulate PID 202 dying
    held = mpb.acquire_machine_lease(
        "test",
        estimated_ram_mb=1024.0,
        timeout_seconds=0.1,
        lease_dir=tmp_path,
        pressure_sampler=_good_pressure,
        pid_alive_fn=lambda pid: pid in alive_pids,
        pid=202,
    )
    assert held["acquired"] is True
    alive_pids.discard(202)
    reclaimed = mpb.reclaim_dead_leases(
        lease_dir=tmp_path,
        pid_alive_fn=lambda pid: pid in alive_pids,
    )
    assert reclaimed["reclaimed_count"] == 1
    assert reclaimed["reclaimed_lease_ids"] == [held["lease_id"]]


def test_worktree_pool_rejects_invalid_headroom_gb(tmp_path: Path) -> None:
    vol = _make_volume(tmp_path)
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
        with pytest.raises(ValueError, match="headroom_gb"):
            wp.resolve_worktree_pool_plan(
                tmp_path,
                slot="s1",
                worker_id="w1",
                headroom_gb=bad,
                volumes=[vol],
                record_telemetry=False,
            )
    with pytest.raises(TypeError, match="headroom_gb"):
        wp.resolve_worktree_pool_plan(
            tmp_path,
            slot="s1",
            worker_id="w1",
            headroom_gb=True,  # type: ignore[arg-type]
            volumes=[vol],
            record_telemetry=False,
        )


def test_inspect_pool_hygiene_flags_corrupt_and_duplicate_registries(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    reg_path = ops_dir / wp.REGISTRY_FILENAME
    vol = _make_volume(tmp_path)

    # Corrupt JSON -> ok is False
    reg_path.write_text("{not-json", encoding="utf-8")
    corrupt = wp.inspect_pool_hygiene(tmp_path, ops_dir=ops_dir, volumes=[vol])
    assert corrupt["ok"] is False
    assert corrupt["registry_error"] is not None

    # Duplicate CID and missing worktree -> ok is False
    missing_wt = str(tmp_path / "does-not-exist")
    reg_path.write_text(
        json.dumps(
            {
                "schema_version": wp.SCHEMA_VERSION,
                "entries": [
                    {"conversation_id": "dup-cid", "worktree_path": missing_wt},
                    {"conversation_id": "dup-cid", "worktree_path": missing_wt},
                    {"conversation_id": "", "worktree_path": missing_wt},
                ],
            }
        ),
        encoding="utf-8",
    )
    report = wp.inspect_pool_hygiene(tmp_path, ops_dir=ops_dir, volumes=[vol])
    assert report["ok"] is False
    assert report["malformed_entries"] == 1
    assert report["duplicate_cids"] == ["dup-cid"]
    assert report["duplicate_worktrees"] == [missing_wt]
    assert missing_wt in report["missing_worktrees"]


def test_cleanup_retired_lanes_never_deletes_without_explicit_retired_cid(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    reg_path = ops_dir / wp.REGISTRY_FILENAME
    reg_path.write_text(
        json.dumps(
            {
                "schema_version": wp.SCHEMA_VERSION,
                "entries": [
                    {
                        "slot": "active-slot",
                        "conversation_id": "active-cid",
                        "worktree_path": str(tmp_path / "wt-active"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Passing only slots (no retired_cids) must remove nothing
    res = wp.cleanup_retired_lanes(
        tmp_path,
        slots=["active-slot"],
        ops_dir=ops_dir,
        record_telemetry=False,
    )
    assert res["ok"] is True
    assert res["removed_worktrees"] == []
    assert res["pruned"] is False
