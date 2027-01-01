"""Behavioral tests for orphaned browser session reclamation."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from fractalpus.desktop_pool.browser_orphan_reclaimer import (
    evaluate_memory_pressure,
    reclaim_orphaned_sessions,
)
from fractalpus.desktop_pool.chrome_session_health import sweep_pool_health


def _touch_lock(profile_dir: Path, name: str = "SingletonLock", *, mtime: float | None = None) -> Path:
    path = profile_dir / name
    path.write_text("lock", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_dead_pid_orphan_reclaimed_low_and_high_pressure(tmp_path: Path) -> None:
    low_dir = tmp_path / "profile_low"
    low_dir.mkdir()
    low_lock = _touch_lock(low_dir, "SingletonLock", mtime=1000.0)

    high_dir = tmp_path / "profile_high"
    high_dir.mkdir()
    high_lock = _touch_lock(high_dir, "lockfile", mtime=1000.0)

    reclaimed_calls: list[tuple[int, str]] = []

    low_report = reclaim_orphaned_sessions(
        [{"profile_dir": low_dir, "owner_pid": 4100}],
        pid_alive_fn=lambda pid: False,
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 600},
        reclaim_fn=lambda pid, pdir: reclaimed_calls.append((pid, pdir)),
        clock=lambda: 1010.0,
    )
    assert low_report.reclaimed_count == 1
    assert not low_lock.exists()
    assert low_report.actions[0].action == "reclaimed"
    assert low_report.actions[0].reason == "owner_pid_dead"
    assert low_report.actions[0].reclaim_fn_invoked is True

    high_report = reclaim_orphaned_sessions(
        [{"profile_dir": high_dir, "owner_pid": 4200}],
        pid_alive_fn=lambda pid: False,
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 50},
        reclaim_fn=lambda pid, pdir: reclaimed_calls.append((pid, pdir)),
        clock=lambda: 1010.0,
    )
    assert high_report.reclaimed_count == 1
    assert not high_lock.exists()
    assert high_report.actions[0].action == "reclaimed"
    assert high_report.actions[0].reclaim_fn_invoked is True
    assert [pid for pid, _ in reclaimed_calls] == [4100, 4200]


def test_unknown_owner_aged_lock_high_vs_low_pressure(tmp_path: Path) -> None:
    profile = tmp_path / "profile_aged"
    profile.mkdir()
    lock = _touch_lock(profile, "SingletonLock", mtime=100.0)

    low_report = reclaim_orphaned_sessions(
        [profile],
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 500},
        clock=lambda: 500.0,
        stale_lock_age_seconds=300.0,
    )
    assert low_report.deferred_count == 1
    assert low_report.actions[0].action == "deferred"
    assert low_report.actions[0].reason == "low_memory_pressure"
    assert lock.exists()

    high_report = reclaim_orphaned_sessions(
        [profile],
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 100},
        clock=lambda: 500.0,
        stale_lock_age_seconds=300.0,
    )
    assert high_report.reclaimed_count == 1
    assert high_report.actions[0].action == "reclaimed"
    assert high_report.actions[0].reason == "high_memory_pressure_aged_lock"
    assert not lock.exists()


def test_live_owner_pid_left_untouched(tmp_path: Path) -> None:
    profile = tmp_path / "profile_live"
    profile.mkdir()
    lock = _touch_lock(profile, "SingletonLock", mtime=100.0)
    called = False

    def _reclaim(pid: int, pdir: str) -> None:
        nonlocal called
        called = True

    report = reclaim_orphaned_sessions(
        [{"profile_dir": profile, "owner_pid": 9999}],
        pid_alive_fn=lambda pid: pid == 9999,
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 10},
        reclaim_fn=_reclaim,
        clock=lambda: 1000.0,
    )
    assert report.skipped_count == 1
    assert report.actions[0].action == "skipped"
    assert report.actions[0].reason == "owner_pid_alive"
    assert lock.exists()
    assert called is False


def test_forbidden_default_chrome_profile_refused() -> None:
    default_profile = "Chrome/User Data/Default"
    report = reclaim_orphaned_sessions(
        [default_profile],
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 50},
        clock=lambda: 1000.0,
    )
    assert report.refused_count == 1
    assert report.actions[0].action == "refused"
    assert report.actions[0].reason == "forbidden_chrome_profile"


def test_symlink_escape_never_deleted(tmp_path: Path) -> None:
    profile = tmp_path / "profile_sym"
    profile.mkdir()
    outside = tmp_path / "outside_target.txt"
    outside.write_text("keep", encoding="utf-8")
    link = profile / "SingletonLock"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")

    report = reclaim_orphaned_sessions(
        [{"profile_dir": profile, "owner_pid": 5555}],
        pid_alive_fn=lambda pid: False,
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 10},
        clock=lambda: 1000.0,
    )
    assert "SingletonLock" in report.actions[0].skipped_locks
    assert outside.exists()
    assert link.is_symlink()


def test_atomic_receipt_persistence_round_trip(tmp_path: Path) -> None:
    profile = tmp_path / "profile_receipt"
    profile.mkdir()
    _touch_lock(profile, "SingletonCookie", mtime=100.0)
    receipt = tmp_path / "receipts" / "orphan_reclaim.json"

    report = reclaim_orphaned_sessions(
        [{"profile_dir": profile, "owner_pid": 1234}],
        pid_alive_fn=lambda pid: False,
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 100},
        clock=lambda: 200.0,
        receipt_path=receipt,
    )
    assert receipt.is_file()
    data = json.loads(receipt.read_text(encoding="utf-8"))
    assert data == report.to_dict()
    assert data["reclaimed_count"] == 1
    assert data["receipt_path"] == str(receipt)


@pytest.mark.parametrize(
    "raw",
    [
        "not_a_mapping",
        {"total_bytes": 1000},
        {"total_bytes": -10, "available_bytes": 0},
        {"total_bytes": 100, "available_bytes": -1},
        {"total_bytes": 0, "available_bytes": 0},
        {"total_bytes": 100, "available_bytes": 200},
        {"total_bytes": float("nan"), "available_bytes": 10},
        {"total_bytes": 100, "available_bytes": float("inf")},
        {"total_bytes": True, "available_bytes": 10},
    ],
)
def test_evaluate_memory_pressure_fail_closed(raw: object) -> None:
    with pytest.raises((ValueError, TypeError)):
        evaluate_memory_pressure(raw)


def test_reclaim_fail_closed_validation(tmp_path: Path) -> None:
    profile = tmp_path / "p"
    profile.mkdir()

    with pytest.raises(ValueError):
        reclaim_orphaned_sessions([profile], clock=lambda: float("nan"))

    with pytest.raises(ValueError):
        reclaim_orphaned_sessions([profile], stale_lock_age_seconds=-5.0)

    with pytest.raises(ValueError):
        reclaim_orphaned_sessions([profile], pressure_ratio_threshold=0.0)

    with pytest.raises(ValueError):
        reclaim_orphaned_sessions([profile], pressure_ratio_threshold=1.5)


def test_sweep_pool_health_integration_and_backwards_compat(tmp_path: Path) -> None:
    profile = tmp_path / "profile_sweep"
    profile.mkdir()
    lock = _touch_lock(profile, "SingletonLock", mtime=100.0)
    receipt = tmp_path / "sweep_receipt.json"

    default_res = sweep_pool_health(
        [{"profile_dir": profile, "owner_pid": 7777}],
        pid_alive_fn=lambda pid: False,
        clock=lambda: 500.0,
    )
    assert "orphan_reclamation" not in default_res
    assert lock.exists()

    reclaim_res = sweep_pool_health(
        [{"profile_dir": profile, "owner_pid": 7777}],
        pid_alive_fn=lambda pid: False,
        clock=lambda: 500.0,
        reclaim_orphans=True,
        memory_pressure_fn=lambda: {"total_bytes": 1000, "available_bytes": 100},
        receipt_path=receipt,
    )
    assert "orphan_reclamation" in reclaim_res
    assert reclaim_res["orphan_reclamation"]["reclaimed_count"] == 1
    assert not lock.exists()
    assert receipt.is_file()
