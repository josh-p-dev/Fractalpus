"""Pure-stdlib helpers for spawning silent subprocesses on Windows."""

from __future__ import annotations

import subprocess
import sys
from typing import Any

WIN32_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
WIN32_DETACHED_PROCESS: int = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
WIN32_CREATE_NEW_CONSOLE: int = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))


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
    "windows_silent_subprocess_kwargs",
]
