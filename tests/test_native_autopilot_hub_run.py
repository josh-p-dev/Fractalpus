"""Smoke and contract tests for pure-Blood `autopilot hub-run` daemon (#7087)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SYS_FFI_DIR = REPO_ROOT / "fractalpus-native" / "sys_ffi"
AUTOPILOT_MAIN = REPO_ROOT / "fractalpus-native" / "autopilot" / "main.blood"
AUTOPILOT_TESTS = REPO_ROOT / "fractalpus-native" / "autopilot" / "daemon_tests.blood"


def _find_native_binary() -> Path | None:
    candidates = [
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "fractalpus-nativew.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "fractalpus-native.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / "fractalpus-native",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def test_sys_ffi_exposes_background_priority_helper() -> None:
    lib_text = (SYS_FFI_DIR / "lib.blood").read_text(encoding="utf-8")
    win32_text = (SYS_FFI_DIR / "c" / "sys_win32.c").read_text(encoding="utf-8")
    posix_text = (SYS_FFI_DIR / "c" / "sys_posix.c").read_text(encoding="utf-8")
    ffi_tests_text = (SYS_FFI_DIR / "ffi_tests.blood").read_text(encoding="utf-8")

    assert "fp_sys_set_background_priority" in lib_text
    assert "pub fn set_background_priority()" in lib_text
    assert "BELOW_NORMAL_PRIORITY_CLASS" in win32_text
    assert "SetPriorityClass(GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)" in win32_text
    assert "fp_sys_set_background_priority" in posix_text
    assert "live_set_background_priority" in ffi_tests_text


def test_autopilot_hub_run_subcommand_contract() -> None:
    main_text = AUTOPILOT_MAIN.read_text(encoding="utf-8")
    tests_text = AUTOPILOT_TESTS.read_text(encoding="utf-8")

    assert 'if cmd == "hub-run"' in main_text
    assert "--once" in main_text
    assert "--idle-backoff" in main_text
    assert "--interval" in main_text
    assert "next_hub_backoff_ms" in main_text
    assert "5000u64" in main_text
    assert "30000u64" in main_text
    assert "60000u64" in main_text
    assert "RawSys.set_background_priority" in main_text
    assert "hub_run adaptive idle backoff schedule" in tests_text


def test_native_binary_hub_run_once_if_built() -> None:
    binary = _find_native_binary()
    if binary is None:
        pytest.skip("prebuilt fractalpus-native binary not present in worktree")

    proc = subprocess.run(
        [str(binary), "autopilot", "hub-run", "--once", "--idle-backoff"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 and "unknown_subcommand" in (proc.stderr + proc.stdout):
        pytest.skip("prebuilt binary predates hub-run subcommand")

    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["ok"] is True
    assert payload["command"] == "hub-run"
    assert payload["backend"] == "blood_native"
    assert payload["once"] is True
    assert payload["ticks_completed"] == 1
    assert payload["next_backoff_ms"] == 5000
