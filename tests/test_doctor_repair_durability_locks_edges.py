"""Fail-closed edge tests for doctor_repair atomic_durability and pid_locks."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from fractalpus.doctor_repair.atomic_durability import (
    atomic_write_durable,
    checkpoint_sqlite_wal,
    get_shadow_path,
    is_nul_corrupted,
)
from fractalpus.doctor_repair.pid_locks import (
    _inspect_lockfile,
    is_pid_alive,
    scan_and_repair_pid_locks,
)


class TestAtomicDurabilityEdges:
    @pytest.mark.parametrize("bad_path", ["", "   ", "\t\n", "bad\x00name.json", None])
    def test_get_shadow_path_rejects_invalid_paths(self, bad_path: object) -> None:
        with pytest.raises((ValueError, TypeError)):
            get_shadow_path(bad_path)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_path", ["", "   ", "bad\x00name.json", None])
    def test_atomic_write_durable_rejects_invalid_paths(self, bad_path: object) -> None:
        with pytest.raises((ValueError, TypeError)):
            atomic_write_durable(bad_path, {"ok": True})  # type: ignore[arg-type]

    def test_atomic_write_durable_rejects_directory_target(self, tmp_path: Path) -> None:
        target_dir = tmp_path / "a_dir"
        target_dir.mkdir()
        with pytest.raises(IsADirectoryError):
            atomic_write_durable(target_dir, {"ok": True})

    def test_atomic_write_durable_cleans_temp_on_replace_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        target = tmp_path / "state.json"
        original = '{"version": 1}\n'
        target.write_text(original, encoding="utf-8")

        def _fail_replace(_src: str, _dst: str) -> None:
            raise OSError("simulated replace failure")

        monkeypatch.setattr(os, "replace", _fail_replace)

        with pytest.raises(OSError, match="simulated replace failure"):
            atomic_write_durable(target, {"version": 2}, backup_prev=False)

        assert target.read_text(encoding="utf-8") == original
        leftover_tmps = list(tmp_path.glob("*.tmp"))
        assert leftover_tmps == []

    @pytest.mark.parametrize("bad_path", ["", "   ", "bad\x00name.json", None])
    def test_is_nul_corrupted_handles_invalid_paths_safely(self, bad_path: object) -> None:
        assert is_nul_corrupted(bad_path) == (False, "ok")  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_mode", ["", "   ", "INVALID", None, 123])
    def test_checkpoint_sqlite_wal_rejects_invalid_modes(self, bad_mode: object) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            with pytest.raises(ValueError):
                checkpoint_sqlite_wal(conn, mode=bad_mode)  # type: ignore[arg-type]
        finally:
            conn.close()


class TestPidLockEdges:
    @pytest.mark.parametrize(
        "bad_pid", [0, -1, -42, True, False, "0", "-5", "abc", None, 1.5]
    )
    def test_is_pid_alive_rejects_invalid_values(self, bad_pid: object) -> None:
        assert is_pid_alive(bad_pid) is False  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        ("filename", "raw_bytes", "expected_torn"),
        [
            ("zero.pid", b"0\n", False),
            ("neg.pid", b"-123\n", False),
            ("kv_neg.pid", b"pid=-456\n", False),
            ("kv_zero.pid", b"pid=0\n", False),
            ("alpha.pid", b"not-a-pid\n", False),
            ("empty.pid", b"", False),
            ("whitespace.pid", b"   \n\t ", False),
            ("nul_bin.pid", b"123\x00456", False),
            ("nul_json.lock.json", b'{"pid": 123}\x00', True),
            ("torn.lock.json", b'{"pid": "unterminated', True),
            ("json_zero.lock.json", json.dumps({"pid": 0}).encode("utf-8"), False),
            ("json_str_zero.lock.json", json.dumps({"pid": "0"}).encode("utf-8"), False),
            ("json_bool.lock.json", json.dumps({"pid": True}).encode("utf-8"), False),
            ("json_neg.lock.json", json.dumps({"pid": -9}).encode("utf-8"), False),
        ],
    )
    def test_inspect_lockfile_rejects_malformed_and_invalid_pids(
        self,
        tmp_path: Path,
        filename: str,
        raw_bytes: bytes,
        expected_torn: bool,
    ) -> None:
        lock_file = tmp_path / filename
        lock_file.write_bytes(raw_bytes)
        pid, _meta, was_torn = _inspect_lockfile(lock_file)
        assert pid is None
        assert was_torn is expected_torn

    def test_scan_and_repair_reclaims_corrupt_and_invalid_pid_locks_preserves_live(
        self, tmp_path: Path
    ) -> None:
        locks = tmp_path / ".ops" / "locks"
        locks.mkdir(parents=True)

        live_lock = locks / "live.pid"
        live_lock.write_text(str(os.getpid()), encoding="utf-8")

        malformed = {
            "neg.pid": b"pid=-99\n",
            "zero.pid": b"0\n",
            "nul.lock.json": b'{"pid": \x00}',
            "bool.lock.json": json.dumps({"pid": False}).encode("utf-8"),
        }
        for name, data in malformed.items():
            (locks / name).write_bytes(data)

        findings, repairs, skips = scan_and_repair_pid_locks(tmp_path, dry_run=False)

        assert live_lock.exists()
        for name in malformed:
            assert not (locks / name).exists()
        assert len(findings) == len(malformed)
        assert len(repairs) == len(malformed)
        assert all(r.applied for r in repairs)
        assert any(s.code == "live_pid_lock_protected" for s in skips)
