"""Pure-stdlib and host-smoothness helpers for spawning silent subprocesses."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from fractalpus.runtime.host_smoothness_governor import (
    HostSmoothnessGovernor,
    JobObjectGuard,
    ManagedSubprocess,
)

WIN32_BELOW_NORMAL_PRIORITY_CLASS: int = int(
    getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
)
WIN32_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
WIN32_DETACHED_PROCESS: int = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
WIN32_CREATE_NEW_CONSOLE: int = int(getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010))

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_POWERSHELL_EXES: frozenset[str] = frozenset(
    {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
)


def _env_flag_enabled(name: str) -> bool:
    """Return True if environment variable ``name`` is set to a truthy value."""
    return os.environ.get(name, "").strip().lower() in _TRUTHY_ENV_VALUES


def _resolve_below_normal(below_normal: bool | None) -> bool:
    """Resolve effective below-normal priority setting (default-ON)."""
    if below_normal is not None:
        return bool(below_normal)
    return not _env_flag_enabled("FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY")


def _resolve_use_job_object(use_job_object: bool | None) -> bool:
    """Resolve effective Job Object isolation setting (default-ON)."""
    if use_job_object is not None:
        return bool(use_job_object)
    return not _env_flag_enabled("FRACTALPUS_SUBPROCESS_NO_JOB_OBJECT")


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
    below_normal: bool | None = None,
) -> dict[str, Any]:
    """Return subprocess keyword arguments that prevent console window popups on Windows.

    Strips ``DETACHED_PROCESS`` (``0x00000008``) and ``CREATE_NEW_CONSOLE``
    (``0x00000010``) when setting ``CREATE_NO_WINDOW`` because both conflict with
    ``CREATE_NO_WINDOW`` on Win32 (combining them causes ``CREATE_NO_WINDOW`` to be
    ignored or overridden).

    Applies ``BELOW_NORMAL_PRIORITY_CLASS`` (``0x00004000``) by default on Windows
    to keep the host responsive. Pass ``below_normal=False`` or set
    ``FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY=1`` to opt out.
    """
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        flags = (
            int(creationflags) & ~(WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE)
        ) | WIN32_CREATE_NO_WINDOW
        if _resolve_below_normal(below_normal):
            flags |= WIN32_BELOW_NORMAL_PRIORITY_CLASS
        kwargs: dict[str, Any] = {"creationflags": flags}
        if hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
            kwargs["startupinfo"] = si
        return kwargs
    return {"creationflags": int(creationflags)} if creationflags else {}


def spawn_managed_subprocess(
    args: Sequence[str],
    *,
    below_normal: bool | None = None,
    no_window: bool = True,
    use_job_object: bool | None = None,
    background_io: bool = False,
    nice_increment: int = 10,
    use_ionice: bool = True,
    **popen_kwargs: Any,
) -> ManagedSubprocess:
    """Spawn a host-polite subprocess with default-ON priority and Job Object isolation.

    Delegates to :class:`HostSmoothnessGovernor` when running with default-ON
    host-smoothness settings. Supports explicit opt-out via ``below_normal=False`` /
    ``FRACTALPUS_SUBPROCESS_NORMAL_PRIORITY`` and ``use_job_object=False`` /
    ``FRACTALPUS_SUBPROCESS_NO_JOB_OBJECT``.
    """
    effective_below_normal = _resolve_below_normal(below_normal)
    effective_use_job_object = _resolve_use_job_object(use_job_object)

    if sys.platform != "win32":
        return HostSmoothnessGovernor().spawn(
            args,
            no_window=no_window,
            background_io=background_io,
            nice_increment=nice_increment if effective_below_normal else 0,
            use_ionice=use_ionice,
            **popen_kwargs,
        )

    if effective_below_normal and effective_use_job_object:
        return HostSmoothnessGovernor().spawn(
            args,
            no_window=no_window,
            background_io=background_io,
            nice_increment=nice_increment,
            use_ionice=use_ionice,
            **popen_kwargs,
        )

    cmd = list(args)
    if not cmd:
        raise ValueError("args must be a non-empty command sequence")

    creationflags = int(popen_kwargs.pop("creationflags", 0))
    if effective_below_normal:
        creationflags |= WIN32_BELOW_NORMAL_PRIORITY_CLASS
    if no_window:
        creationflags = (
            creationflags & ~(WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE)
        ) | WIN32_CREATE_NO_WINDOW

    job_guard: JobObjectGuard | None = (
        JobObjectGuard() if effective_use_job_object else None
    )
    try:
        proc = subprocess.Popen(
            cmd,
            creationflags=creationflags,
            **popen_kwargs,
        )
        if job_guard is not None:
            proc_handle = getattr(proc, "_handle", None)
            if proc_handle is not None:
                job_guard.assign_process_handle(int(proc_handle))
            else:
                job_guard.assign_pid(proc.pid)
    except Exception:
        if job_guard is not None:
            job_guard.close()
        raise

    return ManagedSubprocess(proc, job_guard=job_guard)


popen_host_polite = spawn_managed_subprocess


__all__ = [
    "WIN32_BELOW_NORMAL_PRIORITY_CLASS",
    "WIN32_CREATE_NEW_CONSOLE",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "ManagedSubprocess",
    "build_powershell_command",
    "normalize_powershell_args",
    "popen_host_polite",
    "spawn_managed_subprocess",
    "windows_silent_subprocess_kwargs",
]
