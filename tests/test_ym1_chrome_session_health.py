"""Unit tests for YM-1 live Chrome session health & lock-contention probe."""

from __future__ import annotations

import json
import os
from pathlib import Path

from fractalpus.desktop_pool.chrome_profile_pool import (
    CHROME_LOCK_FILES,
    TIER_B_PAUSE_FILENAME,
    ChromeProfilePool,
)
from fractalpus.desktop_pool.chrome_session_health import (
    HEALTH_STATUS_ACTIVE_CONTENTION,
    HEALTH_STATUS_CORRUPT_PAUSE_FLAG,
    HEALTH_STATUS_FORBIDDEN_PROFILE,
    HEALTH_STATUS_HEALTHY,
    HEALTH_STATUS_MISSING_DIR,
    HEALTH_STATUS_STALE_LOCK,
    HEALTH_STATUS_TIER_B_PAUSED,
    probe_profile_health,
    remediate_stale_locks,
    sweep_pool_health,
)


def _touch_with_mtime(path: Path, mtime: float, content: str = "lock") -> None:
    path.write_text(content, encoding="utf-8")
    os.utime(path, (mtime, mtime))


def test_probe_healthy_empty_profile(tmp_path: Path) -> None:
    profile = tmp_path / "seat-a"
    profile.mkdir()

    report = probe_profile_health(profile, clock=lambda: 1000.0)
    data = report.to_dict()

    assert report.status == HEALTH_STATUS_HEALTHY
    assert report.healthy is True
    assert report.lock_count == 0
    assert data["status"] == HEALTH_STATUS_HEALTHY
    assert data["checked_at"] == 1000.0


def test_probe_missing_and_forbidden_profiles(tmp_path: Path) -> None:
    missing = probe_profile_health(tmp_path / "does-not-exist", clock=lambda: 1000.0)
    assert missing.status == HEALTH_STATUS_MISSING_DIR
    assert missing.healthy is False

    forbidden = probe_profile_health("Google/Chrome/User Data/Default", clock=lambda: 1000.0)
    assert forbidden.status == HEALTH_STATUS_FORBIDDEN_PROFILE
    assert forbidden.healthy is False


def test_probe_stale_lock_dead_owner_pid(tmp_path: Path) -> None:
    profile = tmp_path / "seat-dead"
    profile.mkdir()
    _touch_with_mtime(profile / "SingletonLock", 995.0)

    report = probe_profile_health(
        profile,
        owner_pid=4242,
        pid_alive_fn=lambda pid: False,
        clock=lambda: 1000.0,
        stale_lock_age_seconds=300.0,
    )
    assert report.status == HEALTH_STATUS_STALE_LOCK
    assert report.owner_pid == 4242
    assert report.owner_pid_alive is False
    assert report.lock_count == 1
    assert "owner_pid_dead_with_locks" in report.reasons


def test_probe_active_contention_alive_owner_pid(tmp_path: Path) -> None:
    profile = tmp_path / "seat-alive"
    profile.mkdir()
    _touch_with_mtime(profile / "SingletonLock", 100.0)

    report = probe_profile_health(
        profile,
        owner_pid=9001,
        pid_alive_fn=lambda pid: pid == 9001,
        clock=lambda: 1000.0,
        stale_lock_age_seconds=300.0,
    )
    assert report.status == HEALTH_STATUS_ACTIVE_CONTENTION
    assert report.owner_pid_alive is True
    assert report.healthy is False
    assert "owner_pid_alive_with_locks" in report.reasons


def test_probe_unknown_owner_age_threshold(tmp_path: Path) -> None:
    profile = tmp_path / "seat-age"
    profile.mkdir()
    _touch_with_mtime(profile / "lockfile", 700.0)

    fresh = probe_profile_health(
        profile,
        clock=lambda: 800.0,
        stale_lock_age_seconds=300.0,
    )
    assert fresh.status == HEALTH_STATUS_ACTIVE_CONTENTION
    assert "fresh_lock_unknown_owner" in fresh.reasons

    aged = probe_profile_health(
        profile,
        clock=lambda: 1005.0,
        stale_lock_age_seconds=300.0,
    )
    assert aged.status == HEALTH_STATUS_STALE_LOCK
    assert "lock_age_exceeded_threshold" in aged.reasons


def test_probe_tier_b_paused_and_corrupt_pause_flag(tmp_path: Path) -> None:
    paused = tmp_path / "seat-paused"
    paused.mkdir()
    (paused / TIER_B_PAUSE_FILENAME).write_text(
        json.dumps(
            {
                "status": "paused_tier_b",
                "category": "mfa",
                "reason": "awaiting_2fa",
                "paused_at": 900.0,
            }
        ),
        encoding="utf-8",
    )
    r_paused = probe_profile_health(paused, clock=lambda: 1000.0)
    assert r_paused.status == HEALTH_STATUS_TIER_B_PAUSED
    assert r_paused.pause_category == "mfa"
    assert r_paused.pause_reason == "awaiting_2fa"

    corrupt = tmp_path / "seat-corrupt"
    corrupt.mkdir()
    (corrupt / TIER_B_PAUSE_FILENAME).write_text("{bad json", encoding="utf-8")
    r_corrupt = probe_profile_health(corrupt, clock=lambda: 1000.0)
    assert r_corrupt.status == HEALTH_STATUS_CORRUPT_PAUSE_FLAG
    assert r_corrupt.healthy is False

    wrong_schema = tmp_path / "seat-schema"
    wrong_schema.mkdir()
    (wrong_schema / TIER_B_PAUSE_FILENAME).write_text(
        json.dumps({"status": "unknown"}), encoding="utf-8"
    )
    r_schema = probe_profile_health(wrong_schema, clock=lambda: 1000.0)
    assert r_schema.status == HEALTH_STATUS_CORRUPT_PAUSE_FLAG


def test_remediate_stale_locks_removes_stale_and_preserves_active(tmp_path: Path) -> None:
    stale_dir = tmp_path / "stale-dir"
    stale_dir.mkdir()
    for name in CHROME_LOCK_FILES[:2]:
        _touch_with_mtime(stale_dir / name, 100.0)

    res_stale = remediate_stale_locks(
        stale_dir,
        owner_pid=777,
        pid_alive_fn=lambda pid: False,
        clock=lambda: 1000.0,
    )
    assert res_stale.remediated is True
    assert res_stale.status_before == HEALTH_STATUS_STALE_LOCK
    assert res_stale.status_after == HEALTH_STATUS_HEALTHY
    assert set(res_stale.removed_locks) == set(CHROME_LOCK_FILES[:2])
    assert not (stale_dir / CHROME_LOCK_FILES[0]).exists()

    active_dir = tmp_path / "active-dir"
    active_dir.mkdir()
    _touch_with_mtime(active_dir / "SingletonLock", 100.0)
    res_active = remediate_stale_locks(
        active_dir,
        owner_pid=888,
        pid_alive_fn=lambda pid: True,
        clock=lambda: 1000.0,
    )
    assert res_active.remediated is False
    assert res_active.status_before == HEALTH_STATUS_ACTIVE_CONTENTION
    assert res_active.status_after == HEALTH_STATUS_ACTIVE_CONTENTION
    assert (active_dir / "SingletonLock").exists()


def test_sweep_pool_health_mixed_targets(tmp_path: Path) -> None:
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    _touch_with_mtime(stale_dir / "SingletonCookie", 100.0)

    summary = sweep_pool_health(
        [ok_dir, {"profile_dir": str(stale_dir), "owner_pid": 123}],
        pid_alive_fn=lambda pid: False,
        clock=lambda: 1000.0,
    )
    assert summary["total_profiles"] == 2
    assert summary["healthy_count"] == 1
    assert summary["unhealthy_count"] == 1
    assert summary["status_counts"][HEALTH_STATUS_HEALTHY] == 1
    assert summary["status_counts"][HEALTH_STATUS_STALE_LOCK] == 1


def test_chrome_profile_pool_health_integration(tmp_path: Path) -> None:
    now = [1000.0]
    pool = ChromeProfilePool(
        profile_root=tmp_path / "pool",
        clock=lambda: now[0],
        pid_alive_fn=lambda pid: pid == 100,
    )
    acq = pool.acquire_profile("agent-health", owner_pid=200)
    assert acq.admitted is True
    assert acq.lease is not None
    lease_id = acq.lease.lease_id
    profile_dir = Path(acq.lease.profile_dir)

    healthy_report = pool.check_profile_health(lease_id)
    assert healthy_report["status"] == HEALTH_STATUS_HEALTHY

    _touch_with_mtime(profile_dir / "SingletonLock", 990.0)
    stale_report = pool.check_profile_health(lease_id)
    assert stale_report["status"] == HEALTH_STATUS_STALE_LOCK

    sweep = pool.sweep_profile_health()
    assert sweep["total_profiles"] == 1
    assert sweep["status_counts"][HEALTH_STATUS_STALE_LOCK] == 1

    remediation = pool.remediate_stale_profile_locks(lease_id)
    assert remediation["remediated"] is True
    assert remediation["status_after"] == HEALTH_STATUS_HEALTHY

    pool.release_profile(lease_id)
