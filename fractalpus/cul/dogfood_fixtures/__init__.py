"""Ghost Hands dogfood fixture registry and MSIX/reparse-stub safety guards."""

from __future__ import annotations

import ctypes
import os
import sys
from typing import Any

BANNED_MSIX_STUBS: frozenset[str] = frozenset({"mspaint.exe", "notepad.exe", "calc.exe"})
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF


def _default_charmap_exe() -> str:
    if sys.platform == "win32":
        system_root = os.environ.get("SystemRoot", r"C:\Windows")
        candidate = os.path.join(system_root, "System32", "charmap.exe")
        if os.path.exists(candidate):
            return candidate
    return "charmap.exe"


def is_msix_or_reparse_stub(exe_path: str) -> tuple[bool, str]:
    """Return (is_blocked, reason) if exe_path is a banned MSIX stub or reparse point."""
    if not exe_path:
        return True, "Empty executable path"

    normalized = str(exe_path).strip()
    posix_normalized = normalized.replace("\\", "/")
    basename = posix_normalized.rsplit("/", 1)[-1].lower()
    if basename in BANNED_MSIX_STUBS:
        return True, f"Banned MSIX stub executable: {basename}"

    lower_path = posix_normalized.lower()
    if "/windowsapps/" in lower_path:
        return True, f"Executable resides in WindowsApps MSIX directory: {normalized}"

    if sys.platform == "win32" and os.path.exists(normalized):
        try:
            attrs = ctypes.windll.kernel32.GetFileAttributesW(normalized)
            if attrs != _INVALID_FILE_ATTRIBUTES and (attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
                return True, f"Executable is a reparse point / app execution alias: {normalized}"
        except (OSError, AttributeError, ValueError):
            pass

    return False, ""


def assert_safe_non_msix(exe_path: str) -> None:
    """Raise ValueError if exe_path is a banned MSIX stub or reparse point."""
    blocked, reason = is_msix_or_reparse_stub(exe_path)
    if blocked:
        raise ValueError(reason)


FIXTURE_SPECS: dict[str, dict[str, Any]] = {
    "charmap": {
        "executable": _default_charmap_exe(),
        "module": None,
        "args": [],
        "description": "Classic Win32 Character Map utility (non-MSIX System32 binary).",
        "uia_profile": "win32_classic",
    },
    "tk_form_grid": {
        "executable": sys.executable,
        "module": "fractalpus.cul.dogfood_fixtures.tk_form_grid",
        "args": ["-m", "fractalpus.cul.dogfood_fixtures.tk_form_grid"],
        "description": "Classic tkinter multi-field form with context menu and event recording.",
        "uia_profile": "tk_form",
    },
    "zero_uia_canvas": {
        "executable": sys.executable,
        "module": "fractalpus.cul.dogfood_fixtures.zero_uia_canvas",
        "args": ["-m", "fractalpus.cul.dogfood_fixtures.zero_uia_canvas"],
        "description": "Zero-UIA single tkinter.Canvas with colored targets and ground-truth oracle.",
        "uia_profile": "zero_uia",
    },
    "win32_modal_bleed": {
        "executable": sys.executable,
        "module": "fractalpus.cul.dogfood_fixtures.win32_modal_bleed",
        "args": ["-m", "fractalpus.cul.dogfood_fixtures.win32_modal_bleed"],
        "description": "Dual concurrent tkinter windows and optional Win32 modal dialog bleed canary.",
        "uia_profile": "dual_modal",
    },
}


def launch_fixture_command(name: str, extra_args: list[str] | None = None) -> list[str]:
    """Validate and return the argv list to launch the named dogfood fixture."""
    if name not in FIXTURE_SPECS:
        raise KeyError(f"Unknown dogfood fixture: {name!r}")
    spec = FIXTURE_SPECS[name]
    exe = str(spec["executable"])
    assert_safe_non_msix(exe)
    base_args = [str(a) for a in spec.get("args", [])]
    return [exe, *base_args, *(str(a) for a in (extra_args or []))]


__all__ = [
    "BANNED_MSIX_STUBS",
    "FIXTURE_SPECS",
    "assert_safe_non_msix",
    "is_msix_or_reparse_stub",
    "launch_fixture_command",
]
