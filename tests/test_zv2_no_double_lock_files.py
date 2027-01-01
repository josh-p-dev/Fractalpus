"""Regression tests for ZV-2 #7893: eliminate double .lock.lock files and safe stale eviction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus import doctor as doctor_mod
from fractalpus.doctor_cells import locks as doctor_locks
from fractalpus.rsi._io import file_lock
from fractalpus.upgrade_cells.dirty_install_healer import reconcile_ops_lockfile


def test_file_lock_idempotent_single_and_case_insensitive(tmp_path: Path) -> None:
    normal = tmp_path / "state.json"
    with file_lock(normal) as lp:
        assert lp == tmp_path / "state.json.lock"
        assert lp.exists()
    assert not (tmp_path / "state.json.lock.lock").exists()

    already_lock = tmp_path / "state.json.lock"
    with file_lock(already_lock) as lp:
        assert lp == already_lock
        assert not lp.name.lower().endswith(".lock.lock")
    assert not (tmp_path / "state.json.lock.lock").exists()

    upper_lock = tmp_path / "foo.LOCK"
    with file_lock(str(upper_lock)) as lp:
        assert lp == upper_lock
        assert not (tmp_path / "foo.LOCK.lock").exists()


def test_reconcile_ops_lockfile_no_double_lock(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    lock_json = ops_dir / "fractalpus.lock.json"
    lock_json.write_text(json.dumps({"schema_version": "1.0"}), encoding="utf-8")

    result = reconcile_ops_lockfile(tmp_path, dry_run=False, installed_version="0.0.0")
    assert result["ok"] is True
    assert (ops_dir / "fractalpus.lock.json.lock").exists()
    assert not (ops_dir / "fractalpus.lock.json.lock.lock").exists()


def test_doctor_evicts_stale_double_lock_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    normal_lock = ops_dir / "normal.lock"
    normal_lock.write_text("1234:0\n", encoding="utf-8")

    dead_json = ops_dir / "a.lock.lock"
    dead_json.write_text(json.dumps({"pid": 999999}), encoding="utf-8")
    dead_colon = ops_dir / "b.lock.lock"
    dead_colon.write_text("1234:0\n", encoding="utf-8")
    binary_corrupt = ops_dir / "c.lock.lock"
    binary_corrupt.write_bytes(b"\x00\x01\x02")

    monkeypatch.setattr(doctor_mod, "_site_packages_dirs", lambda _p=None: [])
    monkeypatch.setattr(doctor_mod, "_is_pid_alive", lambda _pid: False)
    monkeypatch.setattr(doctor_locks, "_site_packages_dirs", lambda _p=None: [])
    monkeypatch.setattr(doctor_locks, "_is_pid_alive", lambda _pid: False)

    scan = doctor_locks._check_lock_pip_debris(tmp_path, {"apply_fix": False})
    assert scan["status"] == "warn"
    assert len(scan["evidence"]["double_lock_debris"]) == 3

    fix = doctor_locks._check_lock_pip_debris(tmp_path, {"apply_fix": True})
    assert fix["status"] == "fixed"
    assert not dead_json.exists()
    assert not dead_colon.exists()
    assert not binary_corrupt.exists()
    assert normal_lock.exists()


def test_doctor_skips_live_pid_double_lock_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    live_pid = os.getpid()
    live_lock = ops_dir / "live.lock.lock"
    live_lock.write_text(json.dumps({"pid": live_pid}), encoding="utf-8")
    stale_lock = ops_dir / "stale.lock.lock"
    stale_lock.write_text("99999999:0\n", encoding="utf-8")

    monkeypatch.setattr(doctor_mod, "_site_packages_dirs", lambda _p=None: [])
    monkeypatch.setattr(doctor_mod, "_is_pid_alive", lambda pid: pid == live_pid)
    monkeypatch.setattr(doctor_locks, "_site_packages_dirs", lambda _p=None: [])
    monkeypatch.setattr(doctor_locks, "_is_pid_alive", lambda pid: pid == live_pid)

    fix = doctor_locks._check_lock_pip_debris(tmp_path, {"apply_fix": True})
    assert fix["status"] == "warn"
    assert live_lock.exists()
    assert not stale_lock.exists()
    assert str(live_lock) in fix["evidence"]["double_lock_active_skipped"]
    assert str(stale_lock) in fix["evidence"]["double_lock_removed"]
