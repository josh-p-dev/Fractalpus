"""Pure-stdlib helpers for spawning silent subprocesses on Windows."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from typing import Any

WIN32_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
WIN32_DETACHED_PROCESS: int = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
WIN32_CREATE_NEW_CONSOLE: int = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))

_POWERSHELL_EXES: frozenset[str] = frozenset(
    {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
)


def _is_powershell_executable(exe: str) -> bool:
    """Return True if ``exe`` refers to a PowerShell executable by basename."""
    normalized = str(exe).replace("\\", "/")
    basename = normalized.rsplit("/", 1)[-1].lower()
    return basename in _POWERSHELL_EXES


def _has_flag_prefix(args: Sequence[str], short_prefix: str, full_name: str) -> bool:
    """Return True if any arg matches ``short_prefix``..``full_name`` (case-insensitive)."""
    for arg in args:
        low = str(arg).lower()
        if low.startswith(short_prefix) and full_name.startswith(low):
            return True
    return False


def normalize_powershell_args(
    argv: Sequence[str],
    *,
    non_interactive: bool = True,
    no_profile: bool = True,
) -> list[str]:
    """Ensure PowerShell invocations carry ``-NoProfile`` and ``-NonInteractive``.

    Non-PowerShell commands and empty ``argv`` are returned as a shallow copy.
    Existing ``-NoProfile`` / ``-NonInteractive`` flags (including PowerShell
    prefix forms such as ``-nop``, ``-noprof``, ``-noni``, ``-nonint``) are not
    duplicated. When ``-NoExit`` is present in ``argv[1:]``, ``-NonInteractive``
    is not injected so interactive sessions are preserved.
    """
    result = [str(item) for item in argv]
    if not result or not _is_powershell_executable(result[0]):
        return result

    tail = result[1:]
    has_no_exit = any(arg.lower() == "-noexit" for arg in tail)
    has_no_profile = _has_flag_prefix(tail, "-nop", "-noprofile")
    has_non_interactive = _has_flag_prefix(tail, "-noni", "-noninteractive")

    inject: list[str] = []
    if no_profile and not has_no_profile:
        inject.append("-NoProfile")
    if non_interactive and not has_non_interactive and not has_no_exit:
        inject.append("-NonInteractive")

    if not inject:
        return result
    return [result[0], *inject, *tail]


def build_powershell_command(
    command: str,
    *,
    executable: str | None = None,
    non_interactive: bool = True,
    no_profile: bool = True,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build a normalized PowerShell ``-Command`` argv list."""
    exe = executable if executable is not None else "powershell.exe"
    raw = [exe, *extra_args, "-Command", command]
    return normalize_powershell_args(
        raw,
        non_interactive=non_interactive,
        no_profile=no_profile,
    )


def windows_silent_subprocess_kwargs(
    creationflags: int = 0,
    *,
    platform: str | None = None,
) -> dict[str, Any]:
    """Return subprocess keyword arguments that prevent console window popups on Windows.

    Strips ``DETACHED_PROCESS`` (``0x00000008``) and ``CREATE_NEW_CONSOLE``
    (``0x00000010``) when setting ``CREATE_NO_WINDOW`` because both conflict with
    ``CREATE_NO_WINDOW`` on Win32 (combining them causes ``CREATE_NO_WINDOW`` to be
    ignored or overridden).
    """
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        flags = (
            int(creationflags) & ~(WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE)
        ) | WIN32_CREATE_NO_WINDOW
        kwargs: dict[str, Any] = {"creationflags": flags}
        if hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
            kwargs["startupinfo"] = si
        return kwargs
    return {"creationflags": int(creationflags)} if creationflags else {}


__all__ = [
    "WIN32_CREATE_NEW_CONSOLE",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "build_powershell_command",
    "normalize_powershell_args",
    "windows_silent_subprocess_kwargs",
]
