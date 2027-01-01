"""Tests for EK-3 cross-OS native binary self-test and CNSA 2.0 SHA-384 harness."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from fractalpus.native_cutover import (
    BinarySelftestResult,
    compute_file_sha384,
    is_executable_file,
    run_native_binary_selftest,
)


def _create_version_executable(
    directory: Path,
    stem: str,
    version_output: str,
    *,
    exit_code: int = 0,
) -> Path:
    if os.name == "nt":
        script = directory / f"{stem}.cmd"
        lines = ["@echo off"]
        if version_output:
            lines.append(f"echo {version_output}")
        lines.append(f"exit /b {exit_code}")
        script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
        return script

    script = directory / f"{stem}.sh"
    lines = ["#!/bin/sh"]
    if version_output:
        lines.append(f'printf "%s\\n" "{version_output}"')
    lines.append(f"exit {exit_code}")
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def test_selftest_passes_for_sys_executable() -> None:
    expected_digest = compute_file_sha384(sys.executable)
    result = run_native_binary_selftest(sys.executable, expected_sha384=expected_digest)

    assert isinstance(result, BinarySelftestResult)
    assert result.ok is True
    assert result.error is None
    assert result.sha384 == expected_digest
    assert result.returncode == 0
    assert result.version
    assert result.binary_path == str(Path(sys.executable))


def test_selftest_passes_for_temp_executable_with_uppercase_sha384(tmp_path: Path) -> None:
    binary = _create_version_executable(tmp_path, "valid_probe", "fractalpus-native 1.2.3")
    digest = compute_file_sha384(binary)

    assert is_executable_file(binary) is True

    result = run_native_binary_selftest(
        binary,
        expected_sha384=f"  {digest.upper()}  ",
        expected_version="fractalpus-native 1.2.3",
    )

    assert result.ok is True
    assert result.error is None
    assert result.sha384 == digest
    assert result.version == "fractalpus-native 1.2.3"
    assert result.returncode == 0


def test_selftest_detects_single_byte_tamper(tmp_path: Path) -> None:
    binary = _create_version_executable(tmp_path, "tamper_probe", "1.0.0")
    original_digest = compute_file_sha384(binary)

    raw = bytearray(binary.read_bytes())
    raw[-1] = (raw[-1] + 1) % 256
    binary.write_bytes(bytes(raw))
    tampered_digest = compute_file_sha384(binary)
    assert tampered_digest != original_digest

    result = run_native_binary_selftest(binary, expected_sha384=original_digest)

    assert result.ok is False
    assert result.error == "SHA384_MISMATCH"
    assert result.sha384 == tampered_digest
    assert result.version is None
    assert result.returncode is None


def test_selftest_fails_closed_for_missing_directory_and_non_executable(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist_binary"
    missing_result = run_native_binary_selftest(missing)
    assert missing_result.ok is False
    assert missing_result.error == "BINARY_UNEXECUTABLE"
    assert missing_result.sha384 is None
    assert missing_result.returncode is None

    dir_result = run_native_binary_selftest(tmp_path)
    assert dir_result.ok is False
    assert dir_result.error == "BINARY_UNEXECUTABLE"
    assert dir_result.sha384 is None
    assert dir_result.returncode is None

    non_exec = tmp_path / "not_a_binary.txt"
    non_exec.write_text("plain text payload\n", encoding="utf-8")
    if os.name != "nt":
        non_exec.chmod(0o644)

    assert is_executable_file(non_exec) is False
    non_exec_result = run_native_binary_selftest(non_exec)
    assert non_exec_result.ok is False
    assert non_exec_result.error == "BINARY_UNEXECUTABLE"
    assert non_exec_result.sha384 is None
    assert non_exec_result.returncode is None


def test_selftest_fails_closed_on_version_mismatch(tmp_path: Path) -> None:
    binary = _create_version_executable(tmp_path, "version_mismatch", "1.0.0")
    result = run_native_binary_selftest(binary, expected_version="2.0.0")

    assert result.ok is False
    assert result.error == "VERSION_MISMATCH"
    assert result.version == "1.0.0"
    assert result.returncode == 0
    assert result.sha384 == compute_file_sha384(binary)


def test_selftest_fails_closed_on_nonzero_version_probe(tmp_path: Path) -> None:
    binary = _create_version_executable(tmp_path, "failing_probe", "err", exit_code=2)
    result = run_native_binary_selftest(binary)

    assert result.ok is False
    assert result.error == "VERSION_PROBE_FAILED"
    assert result.returncode == 2
    assert result.version is None
    assert result.sha384 == compute_file_sha384(binary)
