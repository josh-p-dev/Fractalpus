"""Behavioral tests for doctor_repair quarantine and PID lock eviction hardening."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.doctor_repair.pid_locks import is_pid_alive, scan_and_repair_pid_locks
from fractalpus.doctor_repair.quarantine import (
    make_quarantine_timestamp,
    quarantine_file,
)


class TestQuarantineFile:
    def test_dry_run_creates_no_dirs_or_manifest(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        target = ops_dir / "state" / "corrupt.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"bad": true', encoding="utf-8")
        ts = "20261231T000000_000000Z"

        dest = quarantine_file(ops_dir, target, timestamp=ts, dry_run=True)

        assert dest == (ops_dir / "quarantine" / ts / "state" / "corrupt.json").resolve()
        assert not (ops_dir / "quarantine").exists()
        assert not dest.exists()

    def test_atomic_copy_writes_manifest_receipt(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        target = ops_dir / "locks" / "broken.json"
        target.parent.mkdir(parents=True)
        payload = b'{"broken": 1}\n'
        target.write_bytes(payload)
        ts = make_quarantine_timestamp()

        dest = quarantine_file(ops_dir, target, timestamp=ts, dry_run=False)

        assert dest.is_file()
        assert dest.read_bytes() == payload
        manifest_path = ops_dir / "quarantine" / ts / "manifest.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["timestamp"] == ts
        assert len(manifest["entries"]) == 1
        entry = manifest["entries"][0]
        assert entry["sha256"] == hashlib.sha256(payload).hexdigest()
        assert entry["size"] == len(payload)
        assert entry["source_rel"] == "locks/broken.json"
        assert entry["dest_rel"] == "locks/broken.json"
        assert entry["timestamp"] == ts

    def test_collision_suffixing_preserves_existing_manifest_entries(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / ".ops"
        target = ops_dir / "locks" / "dup.pid"
        target.parent.mkdir(parents=True)
        ts = "20261231T010203_000001Z"

        first_bytes = b"11111\n"
        target.write_bytes(first_bytes)
        dest1 = quarantine_file(ops_dir, target, timestamp=ts, dry_run=False)

        second_bytes = b"22222\n"
        target.write_bytes(second_bytes)
        dest2 = quarantine_file(ops_dir, target, timestamp=ts, dry_run=False)

        assert dest1.name == "dup.pid"
        assert dest2.name == "dup.1.pid"
        assert dest1.read_bytes() == first_bytes
        assert dest2.read_bytes() == second_bytes

        manifest_path = ops_dir / "quarantine" / ts / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert len(manifest["entries"]) == 2
        assert manifest["entries"][0]["dest_rel"] == "locks/dup.pid"
        assert manifest["entries"][1]["dest_rel"] == "locks/dup.1.pid"
        assert manifest["entries"][0]["sha256"] != manifest["entries"][1]["sha256"]


class TestIsPidAlive:
    def test_current_pid_is_alive(self) -> None:
        assert is_pid_alive(os.getpid()) is True

    @pytest.mark.parametrize("bad_pid", [0, -1, -999, True, False, "123", None])
    def test_invalid_or_non_positive_pids_are_false(self, bad_pid: object) -> None:
        assert is_pid_alive(bad_pid) is False  # type: ignore[arg-type]

    def test_dead_unused_pid_is_false(self) -> None:
        assert is_pid_alive(999999999) is False

    def test_windows_access_denied_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_kernel32 = SimpleNamespace(
            OpenProcess=lambda _access, _inherit, _pid: 0,
            GetLastError=lambda: 5,  # ERROR_ACCESS_DENIED
            CloseHandle=lambda _h: 1,
            GetExitCodeProcess=lambda _h, _out: 0,
        )
        fake_windll = SimpleNamespace(kernel32=fake_kernel32)
        monkeypatch.setattr(os, "name", "nt")
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

        assert is_pid_alive(424242) is True

    def test_windows_invalid_parameter_is_dead(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_kernel32 = SimpleNamespace(
            OpenProcess=lambda _access, _inherit, _pid: 0,
            GetLastError=lambda: 87,  # ERROR_INVALID_PARAMETER
            CloseHandle=lambda _h: 1,
            GetExitCodeProcess=lambda _h, _out: 0,
        )
        fake_windll = SimpleNamespace(kernel32=fake_kernel32)
        monkeypatch.setattr(os, "name", "nt")
        monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)

        assert is_pid_alive(424242) is False

    def test_posix_permission_error_fails_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(os, "name", "posix")

        def _raise_perm(_pid: int, _sig: int) -> None:
            raise PermissionError("Operation not permitted")

        monkeypatch.setattr(os, "kill", _raise_perm)
        assert is_pid_alive(424242) is True


class TestScanAndRepairPidLocks:
    def test_preserves_live_pid_and_reclaims_dead_locks(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        locks_dir = ops_dir / "locks"
        locks_dir.mkdir(parents=True)

        live_lock = locks_dir / "live.pid"
        live_lock.write_text(str(os.getpid()), encoding="utf-8")

        dead_plain = locks_dir / "dead_plain.pid"
        dead_plain.write_text("999999999", encoding="utf-8")

        dead_json = locks_dir / "dead_meta.lock.json"
        dead_json.write_text(json.dumps({"pid": 999999998}), encoding="utf-8")

        torn_json = locks_dir / "torn.lock.json"
        torn_json.write_text('{"pid": 999999997', encoding="utf-8")

        findings, repairs, skips = scan_and_repair_pid_locks(tmp_path, dry_run=False)

        assert live_lock.exists()
        assert not dead_plain.exists()
        assert not dead_json.exists()
        assert not torn_json.exists()
        assert any(s.code == "live_pid_lock_protected" for s in skips)
        assert len(findings) == 3
        assert len(repairs) == 3
        assert all(r.applied for r in repairs)

    def test_dry_run_leaves_dead_lock_files_intact(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        dead_lock = ops_dir / "stale.pid"
        dead_lock.write_text("999999999", encoding="utf-8")

        findings, repairs, skips = scan_and_repair_pid_locks(tmp_path, dry_run=True)

        assert dead_lock.exists()
        assert not skips
        assert len(findings) == 1
        assert len(repairs) == 1
        assert repairs[0].applied is False


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, *sys.argv[1:]]))
