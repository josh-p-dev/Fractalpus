"""Tests for WJ-3 unattended workstation hygiene and exact-PID teardown guards."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.runtime import host_smoothness_governor as hsg
from fractalpus.runtime.unattended_hygiene import (
    ENV_RUNTIME_TEMP_DIR,
    ENV_TEMP_DIR,
    UTF8_BOM,
    TeardownReceipt,
    TempDirResolution,
    atomic_write_bytes_nobom,
    atomic_write_text_nobom,
    atomic_write_text_utf8_nobom,
    resolve_runtime_temp_dir,
    strip_utf8_bom_bytes,
    strip_utf8_bom_text,
    terminate_exact_pid,
    validate_exact_pid,
)


class TestBomFreeAtomicWrites:
    def test_strip_bom_helpers_preserve_content_and_newlines(self) -> None:
        assert strip_utf8_bom_bytes(UTF8_BOM + b"hello\n") == b"hello\n"
        assert strip_utf8_bom_bytes(b"hello\n") == b"hello\n"
        assert strip_utf8_bom_text("\ufeffhello\n\n") == "hello\n\n"
        assert strip_utf8_bom_text("plain\r\n") == "plain\r\n"

    def test_atomic_write_bytes_strips_bom_by_default(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "data.bin"
        out = atomic_write_bytes_nobom(target, UTF8_BOM + b"payload\n")
        assert out == target
        assert target.read_bytes() == b"payload\n"

    def test_atomic_write_bytes_rejects_bom_when_strip_disabled(self, tmp_path: Path) -> None:
        target = tmp_path / "data.bin"
        with pytest.raises(ValueError, match="BOM"):
            atomic_write_bytes_nobom(target, UTF8_BOM + b"payload", strip_bom=False)
        assert not target.exists()

    def test_atomic_write_text_strips_bom_and_preserves_trailing_newline(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "note.txt"
        out = atomic_write_text_nobom(target, "\ufeffline1\nline2\n")
        assert out == target
        assert target.read_bytes() == b"line1\nline2\n"
        assert atomic_write_text_utf8_nobom is atomic_write_text_nobom

    def test_atomic_write_text_rejects_bom_when_strip_disabled(self, tmp_path: Path) -> None:
        target = tmp_path / "note.txt"
        with pytest.raises(ValueError, match="BOM"):
            atomic_write_text_nobom(target, "\ufeffline1", strip_bom=False)
        assert not target.exists()


class TestRuntimeTempDirResolution:
    def test_explicit_non_system_dir_is_selected(self, tmp_path: Path) -> None:
        target = tmp_path / "rt"
        res = resolve_runtime_temp_dir(target, platform="linux")
        assert isinstance(res, TempDirResolution)
        assert res.redirected is True
        assert res.source == "explicit"
        assert res.path == target
        assert target.is_dir()

    def test_env_precedence_prefers_runtime_temp_dir(self, tmp_path: Path) -> None:
        rt_dir = tmp_path / "env_rt"
        fallback_dir = tmp_path / "env_tmp"
        env = {
            ENV_RUNTIME_TEMP_DIR: str(rt_dir),
            ENV_TEMP_DIR: str(fallback_dir),
        }
        res = resolve_runtime_temp_dir(env=env, platform="linux")
        assert res.redirected is True
        assert res.source == f"env:{ENV_RUNTIME_TEMP_DIR}"
        assert res.path == rt_dir

    def test_windows_system_drive_is_excluded_and_falls_back(self) -> None:
        res = resolve_runtime_temp_dir(
            preferred=r"C:\Temp\fractalpus_probe",
            avoid_system_drive=True,
            create=False,
            env={},
            platform="win32",
        )
        assert res.redirected is False
        assert res.source == "default"
        assert res.fallback_reason == "system_drive_excluded:explicit"

    def test_unwritable_file_as_dir_falls_back_gracefully(self, tmp_path: Path) -> None:
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("file", encoding="utf-8")
        res = resolve_runtime_temp_dir(
            preferred=blocker,
            create=False,
            env={},
            platform="linux",
        )
        assert res.redirected is False
        assert res.source == "default"
        assert res.fallback_reason == "not_a_directory:explicit"


class TestExactPidTeardownGuards:
    @pytest.mark.parametrize(
        "bad_pid",
        [None, True, False, 0, -1, -999, 1.5, "*", "python.exe", ""],
    )
    def test_validate_exact_pid_rejects_invalid_values(self, bad_pid: object) -> None:
        with pytest.raises(ValueError, match="Invalid PID"):
            validate_exact_pid(bad_pid)

    def test_validate_exact_pid_rejects_self_by_default(self) -> None:
        with pytest.raises(ValueError, match="current process PID"):
            validate_exact_pid(os.getpid())
        assert validate_exact_pid(os.getpid(), allow_self=True) == os.getpid()

    def test_validate_exact_pid_accepts_numeric_string(self) -> None:
        assert validate_exact_pid("999999") == 999999

    def test_terminate_exact_pid_kills_real_child_and_returns_receipt(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
        )
        try:
            receipt = terminate_exact_pid(proc.pid, force=True)
            assert isinstance(receipt, TeardownReceipt)
            assert receipt.pid == proc.pid
            assert receipt.terminated is True
            assert receipt.already_exited is False
            assert receipt.error is None
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


class TestHostSmoothnessGovernorIntegration:
    def test_job_object_guard_assign_pid_validates_exact_pid(self) -> None:
        guard = hsg.JobObjectGuard()
        try:
            with pytest.raises(ValueError, match="Invalid PID"):
                guard.assign_pid(0)
            with pytest.raises(ValueError, match="Invalid PID"):
                guard.assign_pid(-42)
            with pytest.raises(ValueError, match="Invalid PID"):
                guard.assign_pid("python.exe")  # type: ignore[arg-type]
        finally:
            guard.close()

    def test_existing_public_api_preserved(self) -> None:
        assert "CREATE_NO_WINDOW" in hsg.__all__
        assert "BELOW_NORMAL_PRIORITY_CLASS" in hsg.__all__
        assert "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE" in hsg.__all__
        assert hsg.CREATE_NO_WINDOW == 0x08000000
