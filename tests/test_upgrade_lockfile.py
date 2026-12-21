"""Regression tests for cross-process upgrade lockfile and pip debris hygiene (#739)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import upgrade_lock


def test_lock_acquire_and_release_round_trip(tmp_path: Path) -> None:
    lock_path = tmp_path / "fractalpus-upgrade.lock"
    assert not lock_path.exists()

    with upgrade_lock.acquire_upgrade_lock(lock_path, timeout_seconds=1.0) as acquired:
        assert acquired == lock_path
        assert lock_path.exists()
        meta = json.loads(lock_path.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert isinstance(meta["started_at"], (int, float))
        assert isinstance(meta["hostname"], str)

    assert not lock_path.exists()


def test_contended_lock_times_out_with_clear_error(tmp_path: Path) -> None:
    lock_path = tmp_path / "fractalpus-upgrade.lock"
    lock_path.write_text(
        json.dumps({"pid": os.getpid(), "started_at": time.time(), "hostname": "test-host"}),
        encoding="utf-8",
    )

    with pytest.raises(upgrade_lock.UpgradeLockError) as exc_info:
        with upgrade_lock.acquire_upgrade_lock(
            lock_path,
            timeout_seconds=0.1,
            stale_ttl_seconds=600.0,
            poll_interval_seconds=0.02,
        ):
            pass

    msg = str(exc_info.value)
    assert "Another fractalpus upgrade is in progress" in msg
    assert str(lock_path) in msg
    assert str(os.getpid()) in msg
    # Existing live holder's lockfile must not be removed.
    assert lock_path.exists()


def test_stale_lock_recovery_dead_pid(tmp_path: Path) -> None:
    lock_path = tmp_path / "fractalpus-upgrade.lock"
    dead_pid = 99999999
    lock_path.write_text(
        json.dumps({"pid": dead_pid, "started_at": time.time(), "hostname": "test-host"}),
        encoding="utf-8",
    )

    with mock.patch.object(upgrade_lock, "_is_pid_alive", return_value=False):
        with upgrade_lock.acquire_upgrade_lock(
            lock_path,
            timeout_seconds=1.0,
            stale_ttl_seconds=600.0,
            poll_interval_seconds=0.02,
        ):
            meta = json.loads(lock_path.read_text(encoding="utf-8"))
            assert meta["pid"] == os.getpid()

    assert not lock_path.exists()


def test_stale_lock_recovery_expired_ttl(tmp_path: Path) -> None:
    lock_path = tmp_path / "fractalpus-upgrade.lock"
    lock_path.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "started_at": time.time() - 1200.0,
                "hostname": "test-host",
            }
        ),
        encoding="utf-8",
    )

    with upgrade_lock.acquire_upgrade_lock(
        lock_path,
        timeout_seconds=1.0,
        stale_ttl_seconds=60.0,
        poll_interval_seconds=0.02,
    ):
        meta = json.loads(lock_path.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()

    assert not lock_path.exists()


def test_cleanup_pip_debris_removes_only_matching_dirs(tmp_path: Path) -> None:
    debris_1 = tmp_path / "~ractalpus-2.2.0.dist-info"
    debris_2 = tmp_path / "~~ractalpus-2.1.0.dist-info"
    keep_real = tmp_path / "fractalpus-2.3.0.dist-info"
    keep_other = tmp_path / "~otherpkg-1.0.0.dist-info"
    keep_file = tmp_path / "~ractalpus-2.2.0.dist-info.txt"

    for d in (debris_1, debris_2, keep_real, keep_other):
        d.mkdir()
        (d / "METADATA").write_text("Name: test\n", encoding="utf-8")
    keep_file.write_text("not a dir\n", encoding="utf-8")

    removed = upgrade_lock.cleanup_pip_debris([tmp_path])

    assert set(removed) == {str(debris_1), str(debris_2)}
    assert not debris_1.exists()
    assert not debris_2.exists()
    assert keep_real.exists()
    assert keep_other.exists()
    assert keep_file.exists()


def test_cleanup_pip_debris_skips_locked_dir_gracefully(tmp_path: Path) -> None:
    debris = tmp_path / "~ractalpus-2.2.0.dist-info"
    debris.mkdir()

    with mock.patch.object(upgrade_lock.shutil, "rmtree", side_effect=PermissionError("locked")):
        removed = upgrade_lock.cleanup_pip_debris([tmp_path])

    assert removed == []
    assert debris.exists()
