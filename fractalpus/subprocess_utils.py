"""Pure-stdlib and host-smoothness helpers for spawning silent subprocesses."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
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
WIN32_CREATE_NEW_PROCESS_GROUP: int = int(
    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
)
WIN32_CREATE_BREAKAWAY_FROM_JOB: int = int(
    getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
)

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


def windows_detached_subprocess_kwargs(
    creationflags: int = 0,
    *,
    platform: str | None = None,
    below_normal: bool | None = None,
    breakaway_from_job: bool = True,
) -> dict[str, Any]:
    """Return subprocess keyword arguments for spawning detached windowless processes.

    On Windows, strips ``DETACHED_PROCESS`` and ``CREATE_NEW_CONSOLE`` and sets
    ``CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`` (plus
    ``CREATE_BREAKAWAY_FROM_JOB`` when ``breakaway_from_job`` is True and
    ``BELOW_NORMAL_PRIORITY_CLASS`` when ``_resolve_below_normal(below_normal)``
    is True), along with a hidden ``STARTUPINFO`` when available.
    """
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        flags = (
            int(creationflags) & ~(WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE)
        ) | (WIN32_CREATE_NO_WINDOW | WIN32_CREATE_NEW_PROCESS_GROUP)
        if breakaway_from_job:
            flags |= WIN32_CREATE_BREAKAWAY_FROM_JOB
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


def spawn_detached_subprocess(
    args: Sequence[str],
    *,
    platform: str | None = None,
    below_normal: bool | None = None,
    breakaway_from_job: bool = True,
    **popen_kwargs: Any,
) -> subprocess.Popen[Any]:
    """Spawn a detached windowless subprocess, retrying once without job breakaway on Windows."""
    cmd = list(args)
    if not cmd:
        raise ValueError("args must be a non-empty command sequence")

    target_platform = platform if platform is not None else sys.platform
    base_flags = int(popen_kwargs.pop("creationflags", 0))
    caller_startupinfo = popen_kwargs.pop("startupinfo", None)

    detached_kwargs = windows_detached_subprocess_kwargs(
        base_flags,
        platform=target_platform,
        below_normal=below_normal,
        breakaway_from_job=breakaway_from_job,
    )
    if caller_startupinfo is not None:
        detached_kwargs["startupinfo"] = caller_startupinfo
    if target_platform != "win32":
        popen_kwargs.setdefault("start_new_session", True)

    try:
        if target_platform == "win32":
            detached_flags = int(detached_kwargs.pop("creationflags", 0)) | WIN32_CREATE_NO_WINDOW
            return subprocess.Popen(
                cmd,
                creationflags=detached_flags,
                **detached_kwargs,
                **popen_kwargs,
            )
        return subprocess.Popen(cmd, **detached_kwargs, **popen_kwargs)  # windows-no-window: allow (non-win32-branch)
    except (PermissionError, OSError):
        if target_platform == "win32" and breakaway_from_job:
            fallback_kwargs = windows_detached_subprocess_kwargs(
                base_flags,
                platform=target_platform,
                below_normal=below_normal,
                breakaway_from_job=False,
            )
            if caller_startupinfo is not None:
                fallback_kwargs["startupinfo"] = caller_startupinfo
            fallback_flags = int(fallback_kwargs.pop("creationflags", 0)) | WIN32_CREATE_NO_WINDOW
            return subprocess.Popen(
                cmd,
                creationflags=fallback_flags,
                **fallback_kwargs,
                **popen_kwargs,
            )
        raise


def windows_pythonw_executable(
    python_exe: str | Path | None = None,
    *,
    platform: str | None = None,
) -> str:
    """Return sibling ``pythonw.exe`` on Windows when ``python_exe`` is ``python[.exe]``."""
    exe = sys.executable if python_exe is None else python_exe
    target_platform = platform if platform is not None else sys.platform
    if target_platform != "win32":
        return str(exe)
    exe_path = Path(exe)
    if exe_path.name.lower() in {"python.exe", "python"}:
        candidate = exe_path.with_name("pythonw.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


def resolve_windowless_executable(
    executable: str | Path,
    *,
    platform: str | None = None,
) -> str:
    """Prefer GUI-subsystem windowless sibling executables on Windows when present."""
    target_platform = platform if platform is not None else sys.platform
    if target_platform != "win32":
        return str(executable)
    exe_path = Path(executable)
    name_low = exe_path.name.lower()
    if name_low in {"python.exe", "python"}:
        return windows_pythonw_executable(executable, platform=target_platform)
    if name_low in {"fractalpus-native.exe", "fractalpus-native"}:
        candidate = exe_path.with_name("fractalpus-nativew.exe")
        if candidate.is_file():
            return str(candidate)
    return str(executable)


def resolve_windowless_fractalpus_cli_cmd(
    cmd: Sequence[str],
    *,
    python_exe: str | Path | None = None,
    platform: str | None = None,
) -> list[str]:
    """Rewrite a ``fractalpus[.exe]`` CLI invocation to a windowless ``pythonw -B -m fractalpus.cli`` call."""
    result = [str(item) for item in cmd]
    if not result:
        return []
    basename = result[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    if basename in {"fractalpus", "fractalpus.exe"}:
        return [
            windows_pythonw_executable(python_exe, platform=platform),
            "-B",
            "-m",
            "fractalpus.cli",
            *result[1:],
        ]
    result[0] = resolve_windowless_executable(result[0], platform=platform)
    return result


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
        managed = HostSmoothnessGovernor().spawn(
            args,
            no_window=no_window,
            background_io=background_io,
            nice_increment=nice_increment if effective_below_normal else 0,
            use_ionice=use_ionice,
            **popen_kwargs,
        )
        track_managed_subprocess_pid(managed)
        return managed

    if effective_below_normal and effective_use_job_object:
        managed = HostSmoothnessGovernor().spawn(
            args,
            no_window=no_window,
            background_io=background_io,
            nice_increment=nice_increment,
            use_ionice=use_ionice,
            **popen_kwargs,
        )
        track_managed_subprocess_pid(managed)
        return managed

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

    managed = ManagedSubprocess(proc, job_guard=job_guard)
    track_managed_subprocess_pid(managed)
    return managed


popen_host_polite = spawn_managed_subprocess

_HANDLE_LEAK_THRESHOLD: int = 1024
_MANAGED_SUBPROCESS_REGISTRY: dict[int, dict[str, Any]] = {}


def _find_proc_hygiene_s0_command(repo_root: Path | str | None = None) -> list[str] | None:
    """Locate the native Blood S0 ``proc_hygiene_s0`` binary or ``fractalpus-native`` subcommand."""
    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[1]
    )
    exe_names = ("proc_hygiene_s0.exe", "proc_hygiene_s0") if sys.platform == "win32" else ("proc_hygiene_s0",)
    direct_dirs = (
        root / "fractalpus-native" / "proc_hygiene_s0" / "target" / "release",
        root / "fractalpus-native" / "proc_hygiene_s0" / "target" / "debug",
        root / "fractalpus-native" / "proc_hygiene_s0" / "target",
        root / "fractalpus-native" / "target" / "release",
        root / "fractalpus-native" / "target" / "debug",
    )
    for directory in direct_dirs:
        for name in exe_names:
            candidate = directory / name
            if candidate.is_file():
                return [str(candidate)]
    which_direct = shutil.which("proc_hygiene_s0")
    if which_direct:
        return [which_direct]

    cli_names = (
        ("fractalpus-nativew.exe", "fractalpus-native.exe", "fractalpus-native")
        if sys.platform == "win32"
        else ("fractalpus-native",)
    )
    cli_dirs = (
        root / "fractalpus-native" / "target" / "release",
        root / "fractalpus-native" / "target" / "debug",
        root / "fractalpus-native" / "cli" / "target" / "release",
        root / "fractalpus-native" / "cli" / "target" / "debug",
    )
    for directory in cli_dirs:
        for name in cli_names:
            candidate = directory / name
            if candidate.is_file():
                return [str(candidate), "proc-hygiene-s0"]
    which_cli = (
        (shutil.which("fractalpus-nativew") or shutil.which("fractalpus-native"))
        if sys.platform == "win32"
        else shutil.which("fractalpus-native")
    )
    if which_cli:
        return [which_cli, "proc-hygiene-s0"]
    return None


def _is_system_pid(pid: int) -> bool:
    if sys.platform == "win32":
        return pid <= 4
    return pid == 1


def _validate_exact_numeric_pid_python(
    raw_pid: Any,
    *,
    self_pid: int | None = None,
    parent_pid: int | None = None,
) -> dict[str, Any]:
    """Pure-Python fallback for exact numeric PID validation."""
    pid_val: int | None = None
    if isinstance(raw_pid, bool):
        pid_val = None
    elif isinstance(raw_pid, int):
        pid_val = raw_pid
    elif isinstance(raw_pid, str):
        stripped = raw_pid.strip()
        if stripped and (stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit())):
            pid_val = int(stripped)

    if pid_val is None:
        return {
            "ok": True,
            "valid": False,
            "pid": 0,
            "reason": "non_numeric",
            "engine": "python_fallback",
        }
    if pid_val <= 0:
        return {
            "ok": True,
            "valid": False,
            "pid": 0,
            "reason": "non_positive",
            "engine": "python_fallback",
        }
    if _is_system_pid(pid_val):
        return {
            "ok": True,
            "valid": False,
            "pid": pid_val,
            "reason": "system_pid",
            "engine": "python_fallback",
        }
    if self_pid is not None and pid_val == int(self_pid):
        return {
            "ok": True,
            "valid": False,
            "pid": pid_val,
            "reason": "self_pid",
            "engine": "python_fallback",
        }
    if parent_pid is not None and pid_val == int(parent_pid):
        return {
            "ok": True,
            "valid": False,
            "pid": pid_val,
            "reason": "parent_pid",
            "engine": "python_fallback",
        }
    return {
        "ok": True,
        "valid": True,
        "pid": pid_val,
        "reason": "ok",
        "engine": "python_fallback",
    }


def validate_exact_numeric_pid(
    raw_pid: Any,
    *,
    self_pid: int | None = None,
    parent_pid: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Validate that ``raw_pid`` is an exact numeric non-system, non-self, non-parent PID.

    Dispatches to the Blood S0 ``proc_hygiene_s0`` native binary when available and
    ``prefer_native=True``, falling back gracefully to pure Python with identical schema.
    """
    if prefer_native and not isinstance(raw_pid, bool):
        cmd_prefix = _find_proc_hygiene_s0_command()
        if cmd_prefix is not None:
            cmd = [*cmd_prefix, "validate-pid", "--pid", str(raw_pid)]
            if self_pid is not None:
                cmd.extend(["--self-pid", str(int(self_pid))])
            if parent_pid is not None:
                cmd.extend(["--parent-pid", str(int(parent_pid))])
            try:
                proc = subprocess.run(
                    cmd,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict) and data.get("ok") is True and "valid" in data:
                        return {
                            "ok": True,
                            "valid": bool(data["valid"]),
                            "pid": int(data.get("pid", 0)),
                            "reason": str(data.get("reason", "ok")),
                            "engine": "blood_s0",
                        }
            except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                pass
    return _validate_exact_numeric_pid_python(
        raw_pid,
        self_pid=self_pid,
        parent_pid=parent_pid,
    )


def _analyze_process_tree_hygiene_python(
    processes: Sequence[Mapping[str, Any]],
    *,
    self_pid: int | None = None,
    parent_pid: int | None = None,
) -> dict[str, Any]:
    """Pure-Python fallback for process-tree hygiene analysis."""
    eff_self = int(self_pid) if self_pid is not None and int(self_pid) > 0 else 0
    eff_parent = int(parent_pid) if parent_pid is not None and int(parent_pid) > 0 else 0

    valid_pids: list[int] = []
    invalid_pids: list[int] = []
    zombies: set[int] = set()
    orphans: set[int] = set()
    cycles: set[int] = set()
    stale_locks: set[int] = set()
    handle_leaks: set[int] = set()
    protected_pids: set[int] = set()
    if eff_self > 0:
        protected_pids.add(eff_self)
    if eff_parent > 0:
        protected_pids.add(eff_parent)

    pid_to_ppid: dict[int, int] = {}
    valid_set: set[int] = set()

    for entry in processes:
        raw_pid = entry.get("pid")
        if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
            invalid_pids.append(int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else 0)
            continue
        pid = int(raw_pid)
        valid_pids.append(pid)
        valid_set.add(pid)

        if _is_system_pid(pid) or pid == eff_self or pid == eff_parent:
            protected_pids.add(pid)

        raw_ppid = entry.get("ppid", 0)
        ppid = int(raw_ppid) if isinstance(raw_ppid, int) and not isinstance(raw_ppid, bool) else 0
        pid_to_ppid[pid] = ppid

        state = str(entry.get("state", "")).strip().lower()
        is_zombie = state in {"z", "zombie", "defunct", "dead"}
        if is_zombie:
            zombies.add(pid)

        if bool(entry.get("lock_stale", False)):
            stale_locks.add(pid)

        raw_handles = entry.get("open_handles", 0)
        open_handles = (
            int(raw_handles) if isinstance(raw_handles, int) and not isinstance(raw_handles, bool) else 0
        )
        expected_alive = bool(entry.get("expected_alive", True))
        if (open_handles > 0 and (not expected_alive or is_zombie or state in {"exited", "terminated"})) or (
            open_handles >= _HANDLE_LEAK_THRESHOLD
        ):
            handle_leaks.add(pid)

    for pid, ppid in pid_to_ppid.items():
        if ppid > 0 and ppid not in valid_set and ppid not in protected_pids and not _is_system_pid(ppid):
            orphans.add(pid)

    for start_pid in pid_to_ppid:
        visited: dict[int, int] = {}
        curr = start_pid
        step = 0
        while curr in pid_to_ppid:
            if curr in visited:
                cycle_start = visited[curr]
                for node, idx in visited.items():
                    if idx >= cycle_start:
                        cycles.add(node)
                break
            visited[curr] = step
            step += 1
            nxt = pid_to_ppid[curr]
            if nxt <= 0:
                break
            curr = nxt

    all_anomalies = zombies | orphans | cycles | stale_locks | handle_leaks
    kill_candidates = sorted(all_anomalies - protected_pids)
    hygiene_clean = not (
        invalid_pids
        or zombies
        or orphans
        or cycles
        or stale_locks
        or handle_leaks
        or kill_candidates
    )
    return {
        "ok": True,
        "total_processes": len(processes),
        "valid_pids": sorted(valid_set),
        "invalid_pids": invalid_pids,
        "zombies": sorted(zombies),
        "orphans": sorted(orphans),
        "cycles": sorted(cycles),
        "stale_locks": sorted(stale_locks),
        "handle_leaks": sorted(handle_leaks),
        "kill_candidates": kill_candidates,
        "protected_pids": sorted(protected_pids),
        "hygiene_clean": hygiene_clean,
        "engine": "python_fallback",
    }


def analyze_process_tree_hygiene(
    processes: Sequence[Mapping[str, Any]],
    *,
    self_pid: int | None = None,
    parent_pid: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Analyze a process tree snapshot for zombies, orphans, cycles, stale locks, and handle leaks.

    Dispatches to the Blood S0 ``proc_hygiene_s0`` native binary when available and
    ``prefer_native=True``, falling back gracefully to pure Python with identical schema.
    """
    if prefer_native:
        cmd_prefix = _find_proc_hygiene_s0_command()
        if cmd_prefix is not None:
            normalized_procs = []
            for entry in processes:
                raw_pid = entry.get("pid", 0)
                raw_ppid = entry.get("ppid", 0)
                raw_handles = entry.get("open_handles", 0)
                normalized_procs.append(
                    {
                        "pid": int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else 0,
                        "ppid": int(raw_ppid) if isinstance(raw_ppid, int) and not isinstance(raw_ppid, bool) else 0,
                        "state": str(entry.get("state", "running")),
                        "open_handles": (
                            int(raw_handles)
                            if isinstance(raw_handles, int) and not isinstance(raw_handles, bool)
                            else 0
                        ),
                        "lock_stale": bool(entry.get("lock_stale", False)),
                        "expected_alive": bool(entry.get("expected_alive", True)),
                    }
                )
            stdin_payload = json.dumps(
                {
                    "self_pid": int(self_pid) if self_pid is not None and int(self_pid) > 0 else 0,
                    "parent_pid": int(parent_pid) if parent_pid is not None and int(parent_pid) > 0 else 0,
                    "processes": normalized_procs,
                }
            )
            try:
                proc = subprocess.run(
                    [*cmd_prefix, "analyze-tree"],
                    input=stdin_payload,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict) and data.get("ok") is True and "hygiene_clean" in data:
                        result = dict(data)
                        result["engine"] = "blood_s0"
                        return result
            except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                pass
    return _analyze_process_tree_hygiene_python(
        processes,
        self_pid=self_pid,
        parent_pid=parent_pid,
    )


def track_managed_subprocess_pid(managed: ManagedSubprocess) -> dict[str, Any]:
    """Verify and record a live :class:`ManagedSubprocess` PID for close-hygiene auditing."""
    raw_pid = getattr(managed, "pid", None)
    validation = validate_exact_numeric_pid(
        raw_pid,
        self_pid=os.getpid(),
        parent_pid=os.getppid(),
    )
    record: dict[str, Any] = {
        "pid": int(validation["pid"]),
        "valid": bool(validation["valid"]),
        "reason": str(validation["reason"]),
        "engine": str(validation["engine"]),
        "managed": managed,
    }
    if record["valid"] and record["pid"] > 0:
        _MANAGED_SUBPROCESS_REGISTRY[record["pid"]] = record
    return {k: v for k, v in record.items() if k != "managed"}


def audit_managed_subprocess_handles(
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Audit all tracked :class:`ManagedSubprocess` instances for handle/close hygiene."""
    self_pid = os.getpid()
    parent_pid = os.getppid()
    snapshot: list[dict[str, Any]] = []
    for pid, entry in list(_MANAGED_SUBPROCESS_REGISTRY.items()):
        managed = entry.get("managed")
        if managed is None:
            continue
        returncode = managed.poll()
        closed = bool(getattr(managed, "_closed", False))
        open_handles = 0
        proc = getattr(managed, "process", None)
        if proc is not None:
            for stream_name in ("stdin", "stdout", "stderr"):
                stream = getattr(proc, stream_name, None)
                if stream is not None and not getattr(stream, "closed", True):
                    open_handles += 1
        job_guard = getattr(managed, "_job_guard", None)
        if job_guard is not None and getattr(job_guard, "_handle", None):
            open_handles += 1
        state = "running" if returncode is None else ("exited" if closed else "zombie")
        snapshot.append(
            {
                "pid": pid,
                "ppid": self_pid,
                "state": state,
                "open_handles": open_handles,
                "lock_stale": False,
                "expected_alive": returncode is None,
            }
        )
    return analyze_process_tree_hygiene(
        snapshot,
        self_pid=self_pid,
        parent_pid=parent_pid,
        prefer_native=prefer_native,
    )


__all__ = [
    "WIN32_BELOW_NORMAL_PRIORITY_CLASS",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_CONSOLE",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "ManagedSubprocess",
    "analyze_process_tree_hygiene",
    "audit_managed_subprocess_handles",
    "build_powershell_command",
    "normalize_powershell_args",
    "popen_host_polite",
    "resolve_windowless_executable",
    "resolve_windowless_fractalpus_cli_cmd",
    "spawn_detached_subprocess",
    "spawn_managed_subprocess",
    "track_managed_subprocess_pid",
    "validate_exact_numeric_pid",
    "windows_detached_subprocess_kwargs",
    "windows_pythonw_executable",
    "windows_silent_subprocess_kwargs",
]
