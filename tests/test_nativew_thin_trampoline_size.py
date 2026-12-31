"""Tests for the thin (<100 KB) Win32 GUI trampoline (`fractalpus-nativew.exe`)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from fractalpus.native_cutover.manifest import (
    THIN_GUI_TRAMPOLINE_MAX_BYTES,
    check_gui_trampoline_size,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TRAMPOLINE_DIR = REPO_ROOT / "fractalpus-native" / "launcher_gui"
TRAMPOLINE_SRC = TRAMPOLINE_DIR / "nativew_trampoline.c"
BUILD_SCRIPT = TRAMPOLINE_DIR / "build_trampoline.py"


def _load_build_module():
    spec = importlib.util.spec_from_file_location("build_trampoline", BUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_trampoline_source_contract() -> None:
    text = TRAMPOLINE_SRC.read_text(encoding="utf-8")
    required_tokens = (
        "wWinMain",
        "GetModuleFileNameW",
        "CREATE_NO_WINDOW",
        "CreateProcessW",
        "WaitForSingleObject",
        "GetExitCodeProcess",
        "GetStdHandle",
        "inherit_handles",
        "STARTF_USESTDHANDLES",
        "fractalpus-native.exe",
    )
    for token in required_tokens:
        assert token in text, f"Missing required token in nativew_trampoline.c: {token}"

    # No hardcoded user paths or drive letters.
    forbidden = ("C:\\", "D:\\", "/Users/", "/home/")
    for marker in forbidden:
        assert marker not in text, f"Forbidden hardcoded path marker found: {marker}"


def test_check_gui_trampoline_size_thin_pe_ok(tmp_path: Path) -> None:
    thin = tmp_path / "fractalpus-nativew.exe"
    thin.write_bytes(b"MZ" + b"\x00" * 1024)
    res = check_gui_trampoline_size(thin)
    assert res["ok"] is True
    assert res["exists"] is True
    assert res["pe_magic"] is True
    assert res["size_bytes"] == 1026
    assert res["max_bytes"] == THIN_GUI_TRAMPOLINE_MAX_BYTES
    assert res["reason"] == "ok"


def test_check_gui_trampoline_size_oversized_flagged(tmp_path: Path) -> None:
    fat = tmp_path / "fractalpus-nativew.exe"
    fat.write_bytes(b"MZ" + b"\x00" * (THIN_GUI_TRAMPOLINE_MAX_BYTES + 1))
    res = check_gui_trampoline_size(fat)
    assert res["ok"] is False
    assert res["exists"] is True
    assert res["pe_magic"] is True
    assert res["reason"] == "oversized"


def test_check_gui_trampoline_size_non_pe_flagged(tmp_path: Path) -> None:
    bad = tmp_path / "fractalpus-nativew.exe"
    bad.write_bytes(b"ELF" + b"\x00" * 64)
    res = check_gui_trampoline_size(bad)
    assert res["ok"] is False
    assert res["exists"] is True
    assert res["pe_magic"] is False
    assert res["reason"] == "not_pe"


def test_check_gui_trampoline_size_missing_flagged(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.exe"
    res = check_gui_trampoline_size(missing)
    assert res["ok"] is False
    assert res["exists"] is False
    assert res["pe_magic"] is False
    assert res["reason"] == "missing"


def test_build_trampoline_live_compile_if_available(tmp_path: Path) -> None:
    mod = _load_build_module()
    detected = mod.detect_compiler()
    if detected is None:
        pytest.skip("No Win32 C compiler installed in this environment")
    compiler_name, _ = detected
    if sys.platform != "win32" and "mingw" not in compiler_name.lower():
        pytest.skip(f"Skipping Win32 compile on {sys.platform} with non-mingw compiler {compiler_name}")
    out = tmp_path / "fractalpus-nativew.exe"
    res = mod.build_trampoline(source=TRAMPOLINE_SRC, output=out)
    assert res["status"] == "ok", res
    assert res["pe_magic"] is True
    assert res["size_bytes"] <= THIN_GUI_TRAMPOLINE_MAX_BYTES
