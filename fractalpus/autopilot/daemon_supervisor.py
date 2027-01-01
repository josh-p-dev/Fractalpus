"""Unified Autopilot Daemon Supervisor for Fractalpus.

Coordinates the 6 autonomic subsystems under a single crash-safe PID lock,
dynamic RAM/CPU/429 backpressure governor (zero invented static caps), and
atomic heartbeat status file (``.ops/autopilot_daemon.json``).
"""

from __future__ import annotations

import atexit
import dataclasses
import errno
import json
import logging
import math
import os
import random
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import fractalpus.subprocess_utils as _subprocess_utils
from fractalpus.autopilot.ci_triage_v2 import CITriageSniperV2
from fractalpus.autopilot.cross_os_proc import (
    DEFAULT_AUTOPILOT_MARKERS,
    WIN32_CREATE_BREAKAWAY_FROM_JOB,
    WIN32_CREATE_NEW_PROCESS_GROUP,
    WIN32_DETACHED_PROCESS,
    CrashRestartPolicy,
    ProcessIdentity,
    SupervisorSelfHealer,
    build_pid_lock_payload,
    get_process_identity,
    inspect_pid_lock,
    interprocess_file_lock,
    is_pid_alive,
    reclaim_stale_lockfile,
    spawn_detached_process,
    utc_iso,
    verify_process_ownership,
    win32_job_independent,
)
from fractalpus.autopilot.heartbeat_supervisor import (
    DynamicResourceGovernor,
    HeartbeatSupervisorDaemon,
    resolve_default_shifts_dir,
)
from fractalpus.autopilot.merge_train_v2 import MergeTrainDaemonV2
from fractalpus.autopilot.os_backpressure_wave_governor import evaluate_wave_admission
from fractalpus.autopilot.subsystems import discover_autopilot_subsystems
from fractalpus.autopilot.subsystems.constitution_evolve import (
    run_constitution_evolve_tick,
)
from fractalpus.autopilot.subsystems.doctrine_capture import run_doctrine_capture_tick
from fractalpus.autopilot.subsystems.rsi_living import run_rsi_living_tick
from fractalpus.autopilot.supervisor_reconciler import (
    DesiredDaemonSpec,
    SupervisorReconciler,
    safe_exact_pid_kill,
    validate_exact_numeric_pid,
)
from fractalpus.autopilot.tick_organ_wiring import run_autopilot_tick_wiring
from fractalpus.autopilot.ticks import run_autopilot_ticks
from fractalpus.autopilot.ticks.speculative_tick import run_speculative_tick
from fractalpus.hook_isolation_canary import run_hook_isolation_canary
from fractalpus.mcp_server.live_state import (
    ack_serving_process_generation,
    read_mcp_server_live,
    read_upgrade_epoch,
    resolve_head_commit_sha,
)
from fractalpus.plugin_recovery import (
    backup_path,
    is_link,
    plugin_lock,
    plugin_state_dir,
    quarantine_and_restore,
)
from fractalpus.subprocess_utils import (
    WIN32_CREATE_NEW_CONSOLE,
    WIN32_CREATE_NO_WINDOW,
    windows_pythonw_executable,
    windows_silent_subprocess_kwargs,
)
from fractalpus.upgrade_cells.fleet_upgrade_convergence import (
    verify_fleet_convergence,
)

try:
    from fractalpus.local_self_upgrade import DEFAULT_UPGRADE_BUDGET_SECONDS
except ImportError:  # pragma: no cover - defensive fallback
    DEFAULT_UPGRADE_BUDGET_SECONDS = 180.0

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    psutil = None

try:
    from fractalpus.autopilot.heartbeat_cells.fast_ticks import (
        fast_heartbeat_check,
        fast_smartscript_crystallizer_prefilter,
    )
except ImportError:  # pragma: no cover - optional fast-tick module
    fast_heartbeat_check = None  # type: ignore[assignment]
    fast_smartscript_crystallizer_prefilter = None  # type: ignore[assignment]

SUBSYSTEM_NAMES: tuple[str, ...] = (
    "merge_train",
    "heartbeat",
    "ci_triage",
    "orphan_reaper",
    "stigmergic_reaper",
    "cerebellum",
    "local_self_upgrade",
    "smartscript_canary",
    "reopen_radar",
    "blind_witness",
    "faculty_formation",
    "immortality",
    "disk_worktree_watchdog",
    "restart_reviver",
    "tick_organ_wiring",
)

AUTOPILOT_PRESETS: dict[str, tuple[str, ...] | None] = {
    "watchdog": ("heartbeat", "cerebellum"),
    "safe": ("heartbeat", "cerebellum", "merge_train"),
    "full": None,
}


def resolve_preset_subsystems(
    preset: str | None,
    subsystems: Sequence[str] | None = None,
) -> list[str] | None:
    """Resolve ``--preset <watchdog|safe|full>`` and optional ``--subsystems`` into a subsystem list."""
    if preset is not None and str(preset).strip():
        key = str(preset).strip().lower()
        if key not in AUTOPILOT_PRESETS:
            valid = ", ".join(sorted(AUTOPILOT_PRESETS))
            raise ValueError(f"Unknown autopilot preset: {preset!r}. Valid presets: {valid}.")
        if subsystems is not None:
            raise ValueError("Cannot specify both --preset and --subsystems.")
        preset_val = AUTOPILOT_PRESETS[key]
        return list(preset_val) if preset_val is not None else None
    if subsystems is None:
        return None
    return [str(item).strip() for item in subsystems if str(item).strip()]

DEFAULT_SUBSYSTEM_CADENCES: dict[str, float] = {
    "merge_train": 5.0,
    "heartbeat": 15.0,
    "ci_triage": 30.0,
    "orphan_reaper": 60.0,
    "stigmergic_reaper": 60.0,
    "cerebellum": 120.0,
    "local_self_upgrade": 60.0,
    "smartscript_canary": 900.0,
    "reopen_radar": 300.0,
    "blind_witness": 600.0,
    "faculty_formation": 900.0,
    "immortality": 120.0,
    "disk_worktree_watchdog": 300.0,
    "restart_reviver": 180.0,
    "tick_organ_wiring": 120.0,
}

DEFAULT_SUBSYSTEM_TIMEOUT_SECONDS: float = 30.0
DEFAULT_UPGRADE_ROLLBACK_MARGIN_SECONDS: float = 60.0
DEFAULT_SUBSYSTEM_TIMEOUTS: dict[str, float] = {
    "local_self_upgrade": float(DEFAULT_UPGRADE_BUDGET_SECONDS)
    + DEFAULT_UPGRADE_ROLLBACK_MARGIN_SECONDS,
}
DEFAULT_SUBSYSTEM_LEASE_MULTIPLIER: float = 2.0
DEFAULT_LOCAL_UPGRADE_DEBOUNCE_SECONDS: float = 90.0

_HOOK_HEAL_IN_PROGRESS_LOCK = threading.Lock()
_HOOK_HEAL_IN_PROGRESS: set[str] = set()

SUBPROCESS_ISOLATED_SUBSYSTEMS: frozenset[str] = frozenset(
    {"local_self_upgrade", "release_train", "doctrine_capture"}
)
ASYNC_BACKGROUND_SUBSYSTEMS: frozenset[str] = frozenset(
    {
        "heartbeat",
        "ci_triage",
        "smartscript_canary",
        "restart_reviver",
        "local_self_upgrade",
        "orphan_reaper",
        "doctrine_capture",
        "proprioception",
        "rsi_living",
        "disk_worktree_watchdog",
        "tick_organ_wiring",
        "smartscript_crystallizer",
    }
)


_ISOLATED_SUBSYSTEM_WORKER_CODE: str = (
    "import importlib, json, sys; from pathlib import Path; "
    "from fractalpus.autopilot.daemon_supervisor import install_daemon_silent_subprocess_guard; "
    "install_daemon_silent_subprocess_guard()\n"
    "try:\n"
    "    mod = importlib.import_module(sys.argv[1]);\n"
    "    fn = getattr(mod, sys.argv[2]);\n"
    "    res = fn(Path(sys.argv[3]), json.loads(sys.argv[4]));\n"
    "    print(json.dumps(res if isinstance(res, dict) else {'status': 'ok', 'result': res}))\n"
    "except ModuleNotFoundError as exc:\n"
    "    missing = getattr(exc, 'name', None) or ''\n"
    "    if missing.startswith('fractalpus.benchmarks') or 'fractalpus.benchmarks' in str(exc):\n"
    "        print(json.dumps({'ok': True, 'status': 'skipped_optional_dependency', 'missing_module': missing or 'fractalpus.benchmarks', 'error': str(exc)}))\n"
    "    else:\n"
    "        raise\n"
)

_ORIGINAL_SUBPROCESS_POPEN: Any = None


def _apply_silent_popen_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Force CREATE_NO_WINDOW + SW_HIDE on Win32 Popen calls unless opted out."""
    allow_console_window = bool(kwargs.pop("allow_console_window", False))
    if allow_console_window or os.environ.get(
        "FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", ""
    ).strip().lower() in {"1", "true", "yes", "on"}:
        return kwargs
    kwargs["creationflags"] = (
        int(kwargs.get("creationflags", 0) or 0)
        & ~(WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_CONSOLE)
    ) | WIN32_CREATE_NO_WINDOW
    si = kwargs.get("startupinfo")
    if si is None and hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
    if si is not None:
        si.dwFlags = int(getattr(si, "dwFlags", 0) or 0) | int(
            getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
        )
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


WIN32_BELOW_NORMAL_PRIORITY_CLASS: int = 0x00004000
WIN32_PROCESS_MODE_BACKGROUND_BEGIN: int = 0x00100000


def apply_windows_background_priority(
    *,
    platform: str | None = None,
    kernel32: Any | None = None,
) -> dict[str, Any]:
    """Lower current process priority on Windows using stdlib ``ctypes``.

    Attempts ``PROCESS_MODE_BACKGROUND_BEGIN`` first, falling back cleanly to
    ``BELOW_NORMAL_PRIORITY_CLASS`` if unsupported or denied. Safe no-op on
    non-Windows platforms or if ``ctypes`` calls fail.
    """
    if kernel32 is None and (platform or sys.platform) != "win32":
        return {
            "applied": False,
            "reason": "non_windows",
            "priority_class": None,
            "background_mode": False,
        }

    try:
        import ctypes

        k32 = kernel32 if kernel32 is not None else ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = k32.GetCurrentProcess()
        if not handle:
            return {
                "applied": False,
                "reason": "no_process_handle",
                "priority_class": None,
                "background_mode": False,
            }

        if k32.SetPriorityClass(handle, WIN32_PROCESS_MODE_BACKGROUND_BEGIN):
            return {
                "applied": True,
                "reason": "process_mode_background_begin",
                "priority_class": WIN32_PROCESS_MODE_BACKGROUND_BEGIN,
                "background_mode": True,
            }

        if k32.SetPriorityClass(handle, WIN32_BELOW_NORMAL_PRIORITY_CLASS):
            return {
                "applied": True,
                "reason": "below_normal_fallback",
                "priority_class": WIN32_BELOW_NORMAL_PRIORITY_CLASS,
                "background_mode": False,
            }

        return {
            "applied": False,
            "reason": "set_priority_class_failed",
            "priority_class": None,
            "background_mode": False,
        }
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return {
            "applied": False,
            "reason": f"error:{type(exc).__name__}",
            "priority_class": None,
            "background_mode": False,
        }


def install_daemon_silent_subprocess_guard(*, platform: str | None = None) -> bool:
    """Install a process-wide Win32 ``subprocess.Popen`` guard inside the daemon."""
    global _ORIGINAL_SUBPROCESS_POPEN
    if (platform or sys.platform) != "win32":
        return False
    if os.environ.get(
        "FRACTALPUS_DISABLE_DAEMON_SILENT_SUBPROCESS", ""
    ).strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if getattr(subprocess.Popen, "_fractalpus_silent_guard", False):
        return True

    current_popen = subprocess.Popen
    _ORIGINAL_SUBPROCESS_POPEN = current_popen

    if isinstance(current_popen, type):

        class _SilentDaemonPopen(current_popen):  # type: ignore[valid-type, misc]
            _fractalpus_silent_guard = True

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                _apply_silent_popen_kwargs(kwargs)
                super().__init__(*args, **kwargs)

        subprocess.Popen = _SilentDaemonPopen  # type: ignore[misc]
    else:

        def _silent_popen_wrapper(*args: Any, **kwargs: Any) -> Any:
            _apply_silent_popen_kwargs(kwargs)
            return current_popen(*args, **kwargs)

        _silent_popen_wrapper._fractalpus_silent_guard = True  # type: ignore[attr-defined]
        subprocess.Popen = _silent_popen_wrapper  # type: ignore[misc]

    return True


def uninstall_daemon_silent_subprocess_guard() -> bool:
    """Restore the original ``subprocess.Popen`` if the silent guard is installed."""
    global _ORIGINAL_SUBPROCESS_POPEN
    if _ORIGINAL_SUBPROCESS_POPEN is not None and getattr(
        subprocess.Popen, "_fractalpus_silent_guard", False
    ):
        subprocess.Popen = _ORIGINAL_SUBPROCESS_POPEN
        _ORIGINAL_SUBPROCESS_POPEN = None
        return True
    return False


def _resolve_windowless_executable(executable: str | Path) -> str:
    """Resolve console executable to its windowless Windows sibling when available."""
    shared_helper = getattr(_subprocess_utils, "resolve_windowless_executable", None)
    if callable(shared_helper):
        return str(shared_helper(executable))
    exe_str = str(executable)
    if os.name != "nt" or not exe_str:
        return exe_str
    path = Path(exe_str)
    lower_name = path.name.lower()
    mapping = {
        "python.exe": "pythonw.exe",
        "fractalpus-native.exe": "fractalpus-nativew.exe",
    }
    sibling_name = mapping.get(lower_name)
    if sibling_name is None:
        return exe_str
    sibling = path.with_name(sibling_name)
    if sibling.is_file():
        return str(sibling)
    return exe_str


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _dir_sig(path: Path) -> tuple[int, int, int]:
    """Return a lightweight (file_count, max_mtime_ns, total_size) signature via os.scandir."""
    count = 0
    max_mtime = 0
    total_size = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                count += 1
                if st.st_mtime_ns > max_mtime:
                    max_mtime = int(st.st_mtime_ns)
                total_size += int(st.st_size)
    except OSError:
        return (0, 0, 0)
    return (count, max_mtime, total_size)


def _compute_repo_activity_fingerprint(
    repo_dir: Path | str,
    shifts_dir: Path | str | None = None,
) -> tuple[Any, ...]:
    """Pure in-process repo activity fingerprint using os.stat/os.scandir (0 subprocesses)."""
    repo = Path(repo_dir)
    resolved_shifts = Path(shifts_dir) if shifts_dir is not None else (repo / ".ops" / "shifts")
    ops_dir = repo / ".ops"
    git_dir = repo / ".git"
    if git_dir.is_file():
        try:
            first_line = git_dir.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first_line.lower().startswith("gitdir:"):
                raw_gitdir = first_line.split(":", 1)[1].strip()
                cand = Path(raw_gitdir)
                git_dir = cand if cand.is_absolute() else (repo / cand).resolve()
        except (OSError, IndexError):
            pass
    return (
        _dir_sig(resolved_shifts),
        _dir_sig(ops_dir / "bus_inbox"),
        _stat_sig(ops_dir / "autopilot_daemon.pid"),
        _stat_sig(git_dir / "HEAD"),
        _stat_sig(git_dir / "index"),
    )


def _count_active_shift_cards(shifts_dir: Path | str | None) -> int:
    """Pure in-process count of active shift card files in shifts_dir (0 subprocesses)."""
    if shifts_dir is None:
        return 0
    sdir = Path(shifts_dir)
    if not sdir.is_dir():
        return 0
    inactive_statuses = {"completed", "complete", "done", "closed", "stopped", "retired", "archived"}
    active = 0
    try:
        with os.scandir(sdir) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                lower = entry.name.lower()
                if not lower.endswith((".json", ".md")):
                    continue
                if lower.endswith(".json"):
                    try:
                        data = json.loads(Path(entry.path).read_text(encoding="utf-8", errors="replace"))
                        if isinstance(data, dict):
                            st = str(data.get("status") or "").strip().lower()
                            if st in inactive_statuses:
                                continue
                    except (OSError, ValueError, TypeError):
                        pass
                active += 1
    except OSError:
        return 0
    return active
DEFAULT_ASYNC_GRACE_SECONDS: float = 0.05
_CURRENT_IN_FLIGHT_STATE = threading.local()


def current_cancel_event() -> threading.Event | None:
    """Return the cooperative cancel_event for the currently executing in-flight worker, if any."""
    state = getattr(_CURRENT_IN_FLIGHT_STATE, "state", None)
    if isinstance(state, dict):
        evt = state.get("cancel_event")
        if isinstance(evt, threading.Event):
            return evt
    return None


_MAX_VALID_PID: int = 0x7FFFFFFF


def _parse_valid_pid(value: Any) -> int | None:
    """Return a strictly positive 32-bit OS PID or ``None`` if invalid/corrupt."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        pid = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not text.isascii() or not text.isdigit():
            return None
        pid = int(text)
    else:
        return None
    if pid <= 0 or pid > _MAX_VALID_PID:
        return None
    return pid


def _require_finite_float(name: str, value: Any, *, min_value: float = 0.0) -> float:
    """Validate that ``value`` is a finite real number and clamp to ``min_value``."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, got {value!r}")  # noqa: TRY004
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return max(min_value, parsed)


def _terminate_process_tree(proc: Any) -> bool:
    """Force-terminate a child subprocess (and its process tree on Windows) and reap it."""
    if proc is None:
        return False
    poll_fn = getattr(proc, "poll", None)
    if callable(poll_fn) and poll_fn() is not None:
        return False
    pid = _parse_valid_pid(getattr(proc, "pid", None))
    try:
        if os.name == "nt" and pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                logging.getLogger(__name__).debug("taskkill failed for PID %s: %s", pid, exc)
        elif os.name != "nt" and pid is not None:
            try:
                pgid = os.getpgid(pid)
                if pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGTERM)
                    time.sleep(0.1)
                    if callable(poll_fn) and poll_fn() is None:
                        os.killpg(pgid, signal.SIGKILL)
            except OSError as exc:
                logging.getLogger(__name__).debug("killpg failed for PID %s: %s", pid, exc)
        if callable(poll_fn) and poll_fn() is None:
            kill_fn = getattr(proc, "kill", None)
            if callable(kill_fn):
                kill_fn()
        wait_fn = getattr(proc, "wait", None)
        if callable(wait_fn):
            wait_fn(timeout=3.0)
        return True
    except (OSError, subprocess.SubprocessError, ValueError):
        return False

def _win32_job_independent(proc: subprocess.Popen[Any]) -> bool | None:
    """Check for membership in *any* job, including an enclosing job. None means unknown."""
    return win32_job_independent(proc)


def _spawn_background_daemon(
    cmd: Sequence[str],
    *,
    cwd: Path | str,
    stderr_fh: Any,
    platform: str | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Spawn the background daemon process with Win32 Job breakaway + graceful fallback."""
    resolved_cmd = list(cmd)
    if resolved_cmd:
        resolved_cmd[0] = _resolve_windowless_executable(resolved_cmd[0])
    return spawn_detached_process(
        resolved_cmd,
        cwd=cwd,
        stderr_fh=stderr_fh,
        platform=platform,
        silent_no_window=True,
    )


def _now_ts() -> float:
    return time.time()


def _utc_iso(ts: float | None = None) -> str:
    return utc_iso(ts if ts is not None else _now_ts())


def _is_transient_windows_replace_error(exc: OSError) -> bool:
    """Return True if ``exc`` is a transient Windows file-replace lock error."""
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    if winerror in (5, 32, 33):
        return True
    return exc.errno in (errno.EACCES, errno.EBUSY)


def _atomic_write_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    max_retries: int = 6,
    base_delay_sec: float = 0.02,
    max_delay_sec: float = 0.5,
    replace_fn: Callable[[str | Path, str | Path], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> Path:
    """Atomically write JSON via same-dir temp file + fsync + bounded retry os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    do_replace = replace_fn or os.replace
    do_sleep = sleep_fn or time.sleep
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        attempts = max(0, int(max_retries))
        for attempt in range(attempts + 1):
            try:
                do_replace(tmp_path, path)
                replaced = True
                return path
            except OSError as exc:
                if not _is_transient_windows_replace_error(exc) or attempt >= attempts:
                    raise
                delay = min(max_delay_sec, base_delay_sec * (2**attempt))
                jittered_delay = delay * random.uniform(0.5, 1.0)
                do_sleep(jittered_delay)
        return path
    finally:
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _resolve_default_shifts_dir(repo_dir: Path | str) -> Path:
    """Resolve default shifts_dir via the single config-driven helper in heartbeat_supervisor."""
    return resolve_default_shifts_dir(repo_dir)


def _is_autopilot_process(pid: int) -> bool | None:
    """Verify whether ``pid`` belongs to a Fractalpus autopilot process (PID reuse guard).

    Returns ``True`` if cmdline matches, ``False`` if cmdline is readable and clearly
    belongs to an unrelated process, or ``None`` if process inspection is unavailable.
    """
    valid_pid = _parse_valid_pid(pid)
    if valid_pid is None:
        return None
    identity = get_process_identity(valid_pid)
    if identity is None:
        return None
    cmdline = identity.cmdline_str.lower()
    if not cmdline.strip():
        return None
    return all(marker in cmdline for marker in DEFAULT_AUTOPILOT_MARKERS)


def _terminate_pid(
    pid: int,
    *,
    lock_data: Mapping[str, Any] | None = None,
    expected_repo_dir: Path | str | None = None,
    identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
) -> bool:
    """Best-effort graceful termination of another process with PID reuse guard."""
    valid_pid = _parse_valid_pid(pid)
    if valid_pid is None or valid_pid == os.getpid():
        return False
    pid = valid_pid
    if lock_data is not None or expected_repo_dir is not None:
        ok, reason = verify_process_ownership(
            pid,
            lock_data,
            expected_repo_dir=expected_repo_dir,
            identity_fn=identity_fn or get_process_identity,
        )
        if not ok:
            logging.getLogger(__name__).warning(
                "Refusing to terminate PID %d: %s (PID ownership guard)",
                pid,
                reason,
            )
            return False
    elif _is_autopilot_process(pid) is False:
        logging.getLogger(__name__).warning(
            "Refusing to terminate PID %d: process cmdline does not match fractalpus autopilot (PID reuse guard)",
            pid,
        )
        return False
    if psutil is not None:
        try:
            proc = psutil.Process(pid)
            proc.terminate()
            return True
        except (OSError, ValueError, getattr(psutil, "Error", OSError)) as exc:
            logging.getLogger(__name__).debug("psutil terminate failed for PID %s: %s", pid, exc)
    if os.name == "nt":
        return False
    try:
        sig = getattr(signal, "SIGTERM", signal.SIGINT)
        os.kill(pid, sig)
        return True
    except OSError:
        return False


@dataclass
class PIDLockInfo:
    """Metadata describing the daemon PID lock state."""

    pid: int
    started_utc: str
    path: str
    alive: bool
    stale_recovered: bool = False
    already_running: bool = False
    recovery_reason: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class SubsystemReceipt:
    """Structured execution receipt for a single coordinated subsystem."""

    name: str
    ok: bool
    status: str
    ran_utc: str
    duration_ms: float
    cadence_sec: float
    summary: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class DaemonTickResult:
    """Structured receipt for a single AutopilotDaemonSupervisor tick."""

    pid: int
    status: str
    started_utc: str
    last_tick_utc: str
    tick_count: int
    dry_run: bool
    duration_ms: float
    backpressure: dict[str, Any]
    subsystems: dict[str, dict[str, Any]]
    last_errors: list[str] = field(default_factory=list)
    active_subsystems: list[str] = field(default_factory=list)
    shifts_dir: str = ""
    tick_cells: dict[str, Any] = field(default_factory=dict)
    phase_timings_ms: dict[str, float] = field(
        default_factory=lambda: {
            "hud_ms": 0.0,
            "smartscript_ms": 0.0,
            "ci_ms": 0.0,
            "release_ms": 0.0,
        }
    )

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class AutopilotDaemonSupervisor:
    """Unified background daemon supervisor coordinating all 6 autopilot subsystems."""

    def __init__(
        self,
        repo_dir: Path | str | None = None,
        *,
        interval_seconds: float = 5.0,
        pid_path: Path | str | None = None,
        status_path: Path | str | None = None,
        stop_path: Path | str | None = None,
        shifts_dir: Path | str | None = None,
        subsystems: Sequence[str] | None = None,
        governor: DynamicResourceGovernor | None = None,
        cadences: Mapping[str, float] | None = None,
        subsystem_timeout_seconds: float = DEFAULT_SUBSYSTEM_TIMEOUT_SECONDS,
        subsystem_timeouts: Mapping[str, float] | None = None,
        subsystem_lease_ttl_seconds: float | None = None,
        subsystem_lease_ttls: Mapping[str, float] | None = None,
        local_upgrade_debounce_seconds: float = DEFAULT_LOCAL_UPGRADE_DEBOUNCE_SECONDS,
        clock: Callable[[], float] = _now_ts,
        sleep_fn: Callable[[float], None] = time.sleep,
        pid_alive_checker: Callable[[int], bool] = is_pid_alive,
        identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
        force_merge_train: bool = False,
        crash_restart_policy: CrashRestartPolicy | None = None,
        defer_upgrade_if_active: bool = True,
        re_exec_spawn_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).expanduser().resolve() if repo_dir else Path.cwd().resolve()
        self.interval_seconds = _require_finite_float(
            "interval_seconds", interval_seconds, min_value=0.05
        )
        self.force_merge_train = bool(force_merge_train)
        self.defer_upgrade_if_active: bool = bool(defer_upgrade_if_active)
        self._re_exec_spawn_fn: Callable[..., Any] | None = re_exec_spawn_fn
        self._upgrade_sha_lock = threading.Lock()
        self._last_activated_artifact_sha: str | None = None
        self._last_serving_generation_ack: dict[str, Any] | None = None
        self.pid_path = Path(pid_path) if pid_path else (self.repo_dir / ".ops" / "autopilot_daemon.pid")
        self.status_path = (
            Path(status_path) if status_path else (self.repo_dir / ".ops" / "autopilot_daemon.json")
        )
        self.stop_path = (
            Path(stop_path) if stop_path else (self.repo_dir / ".ops" / "autopilot_daemon.stop")
        )
        self._discovered_subsystems: dict[str, dict[str, Any]] = discover_autopilot_subsystems()
        all_valid_names: tuple[str, ...] = tuple(
            dict.fromkeys((*SUBSYSTEM_NAMES, *self._discovered_subsystems.keys()))
        )
        self._all_subsystem_names: tuple[str, ...] = all_valid_names
        if subsystems is None:
            self.active_subsystems: tuple[str, ...] = all_valid_names
        else:
            seen: list[str] = []
            unknown: list[str] = []
            for item in subsystems:
                name = str(item).strip()
                if not name:
                    continue
                if name not in all_valid_names:
                    if name not in unknown:
                        unknown.append(name)
                    continue
                if name not in seen:
                    seen.append(name)
            if unknown:
                raise ValueError(
                    f"Unknown autopilot subsystem(s): {', '.join(unknown)}. "
                    f"Valid subsystems: {', '.join(all_valid_names)}."
                )
            if not seen:
                raise ValueError(
                    f"At least one autopilot subsystem is required. "
                    f"Valid subsystems: {', '.join(all_valid_names)}."
                )
            self.active_subsystems = tuple(seen)
        self.shifts_dir = (
            Path(shifts_dir).expanduser()
            if shifts_dir is not None
            else _resolve_default_shifts_dir(self.repo_dir)
        )
        self._clock = clock
        self._sleep = sleep_fn
        self._pid_alive = pid_alive_checker
        self._identity_fn = identity_fn
        if governor is not None:
            self.governor = governor
        else:
            worktree_cache: dict[str, Any] = {"ts": None, "count": 0}

            def _fast_worktree_probe() -> int:
                now_ts = float(self._clock())
                cached_ts = worktree_cache["ts"]
                if cached_ts is not None and (now_ts - float(cached_ts)) < 15.0:
                    return int(worktree_cache["count"])
                count = 0
                git_entry = self.repo_dir / ".git"
                if git_entry.exists():
                    count = 1
                    git_dir: Path | None = None
                    if git_entry.is_dir():
                        git_dir = git_entry
                    elif git_entry.is_file():
                        try:
                            first_line = (
                                git_entry.read_text(encoding="utf-8", errors="replace")
                                .splitlines()[0]
                                .strip()
                            )
                            if first_line.lower().startswith("gitdir:"):
                                raw_gitdir = first_line.split(":", 1)[1].strip()
                                cand = Path(raw_gitdir)
                                if not cand.is_absolute():
                                    cand = (self.repo_dir / cand).resolve()
                                if cand.is_dir():
                                    git_dir = cand
                        except (OSError, IndexError):
                            git_dir = None
                    if git_dir is not None:
                        common_dir = git_dir
                        commondir_file = git_dir / "commondir"
                        if commondir_file.is_file():
                            try:
                                rel = commondir_file.read_text(
                                    encoding="utf-8", errors="replace"
                                ).strip()
                                if rel:
                                    cand_common = (git_dir / rel).resolve()
                                    if cand_common.is_dir():
                                        common_dir = cand_common
                            except OSError:
                                pass
                        wt_meta_dir = common_dir / "worktrees"
                        if wt_meta_dir.is_dir():
                            try:
                                extra = sum(
                                    1
                                    for entry in os.scandir(wt_meta_dir)
                                    if entry.is_dir(follow_symlinks=False)
                                )
                                count = 1 + extra
                            except OSError:
                                pass
                    if count == 1:
                        worktrees_dir = self.repo_dir / ".worktrees"
                        if worktrees_dir.is_dir():
                            try:
                                extra = sum(
                                    1
                                    for entry in os.scandir(worktrees_dir)
                                    if entry.is_dir(follow_symlinks=False)
                                )
                                count = 1 + extra
                            except OSError:
                                pass
                worktree_cache["ts"] = now_ts
                worktree_cache["count"] = count
                return count

            self.governor = DynamicResourceGovernor(
                repo_root=self.repo_dir,
                worktree_probe=_fast_worktree_probe,
                clock=self._clock,
            )
        self.cadences: dict[str, float] = dict(DEFAULT_SUBSYSTEM_CADENCES)
        for _name, _spec in self._discovered_subsystems.items():
            self.cadences.setdefault(
                _name,
                _require_finite_float(
                    f"cadences[{_name!r}]", _spec["cadence_sec"], min_value=0.0
                ),
            )
        if cadences:
            for k, v in cadences.items():
                if k in self.cadences:
                    self.cadences[k] = _require_finite_float(
                        f"cadences[{k!r}]", v, min_value=0.0
                    )
        self.subsystem_timeout_seconds: float = _require_finite_float(
            "subsystem_timeout_seconds", subsystem_timeout_seconds, min_value=0.05
        )
        self.subsystem_timeouts: dict[str, float] = {
            **DEFAULT_SUBSYSTEM_TIMEOUTS,
            **{
                _name: _require_finite_float(
                    f"subsystem_timeouts[{_name!r}]", _spec["timeout_sec"], min_value=0.05
                )
                for _name, _spec in self._discovered_subsystems.items()
                if _name not in DEFAULT_SUBSYSTEM_TIMEOUTS
            },
            **{
                k: _require_finite_float(
                    f"subsystem_timeouts[{k!r}]", v, min_value=0.05
                )
                for k, v in (subsystem_timeouts or {}).items()
            },
        }
        self.subsystem_lease_ttl_seconds: float | None = (
            _require_finite_float(
                "subsystem_lease_ttl_seconds", subsystem_lease_ttl_seconds, min_value=0.05
            )
            if subsystem_lease_ttl_seconds is not None
            else None
        )
        self.subsystem_lease_ttls: dict[str, float] = {
            k: _require_finite_float(
                f"subsystem_lease_ttls[{k!r}]", v, min_value=0.05
            )
            for k, v in (subsystem_lease_ttls or {}).items()
        }
        self.local_upgrade_debounce_seconds: float = _require_finite_float(
            "local_upgrade_debounce_seconds",
            local_upgrade_debounce_seconds,
            min_value=0.0,
        )

        self._started_utc: str = _utc_iso(self._clock())
        self._tick_count: int = 0
        self._last_run_ts: dict[str, float] = {}
        self._last_receipts: dict[str, dict[str, Any]] = {}
        self._tick_cells_last_run_ts: dict[str, float] = {}
        self._last_tick_cells: dict[str, Any] = {}
        self._in_flight: dict[str, dict[str, Any]] = {}
        self._async_pending: dict[str, dict[str, Any]] = {}
        self._in_flight_lock = threading.Lock()
        self._evicted_lease_count: dict[str, int] = {}
        self.async_subsystems: frozenset[str] = ASYNC_BACKGROUND_SUBSYSTEMS
        self._async_grace_seconds: float = DEFAULT_ASYNC_GRACE_SECONDS
        self._last_eviction: dict[str, dict[str, Any]] = {}
        self._last_merge_seen_ts: float | None = None
        self._stop_requested: bool = False
        self._hook_watchdog: threading.Thread | None = None
        self._last_hook_watchdog_event: dict[str, Any] | None = None
        self._next_hook_check = 0.0
        self._live_cfg_cache_sig: tuple[int, int] | None = None
        self._live_cfg_cache_data: dict[str, Any] = {}
        self._idle_streak: int = 0
        self._last_idle_fingerprint: tuple[Any, ...] | None = None
        self.idle_backoff_ceiling_sec: float = 300.0
        self._last_idle_backoff_sec: float = self.interval_seconds
        self._self_healer = SupervisorSelfHealer(
            policy=crash_restart_policy,
            clock=self._clock,
            pid_alive_fn=self._pid_alive,
        )
        self._reconciler = SupervisorReconciler(
            pid_alive_fn=self._pid_alive,
            identity_fn=self._get_identity_fn(),
            clock=self._clock,
        )
        atexit.register(self._terminate_all_in_flight_processes)

    def check_and_heal_plugin_hooks(
        self,
        installed_plugin_dir: Path | str | None = None,
        *,
        lock_timeout_s: float = 0.0,
    ) -> dict[str, Any]:
        """Restore a verified copy only on an explicit denial of a benign tool call.

        Runs the slow read-only isolation canary OUTSIDE ``plugin_lock`` first to
        prevent hub self-deadlocks, and only acquires ``plugin_lock`` (with a
        bounded timeout and per-process non-reentrant guard) when an explicit
        benign-tool denial requires backup verification and restoration.
        """
        event: dict[str, Any] = {"ts_utc": _utc_iso(self._clock()), "pid": os.getpid()}
        try:
            live = (
                Path(installed_plugin_dir).expanduser()
                if installed_plugin_dir is not None
                else Path.home() / ".gemini" / "config" / "plugins" / "fractalpus"
            )
            if not live.is_dir() or is_link(live):
                result_skipped = {"status": "skipped"}
                self._last_hook_watchdog_event = dict(result_skipped)
                return result_skipped
            event["plugin"] = str(live)

            # Fast non-blocking check: if an upgrade currently holds the OS
            # activation.lock file, yield immediately without running the slow
            # canary or acquiring plugin_lock.
            state_dir = plugin_state_dir(live.parent)
            lock_name = (
                "activation.lock"
                if live.name.lower() == "fractalpus"
                else f"{live.name}.activation.lock"
            )
            lock_path = state_dir / lock_name
            if lock_path.is_file():
                try:
                    with lock_path.open("r+b") as probe_fh:
                        probe_fd = probe_fh.fileno()
                        if os.name == "nt":
                            import msvcrt

                            probe_fh.seek(0)
                            msvcrt.locking(probe_fd, msvcrt.LK_NBLCK, 1)
                            probe_fh.seek(0)
                            msvcrt.locking(probe_fd, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            fcntl.flock(probe_fd, fcntl.LOCK_UN)
                except OSError:
                    meta_path = state_dir / f"{lock_name}.meta"
                    holder = "unknown"
                    try:
                        if meta_path.is_file():
                            holder = meta_path.read_text(encoding="utf-8", errors="replace").strip() or "unknown"
                    except OSError:
                        pass
                    detail = f"plugin activation lock unavailable for {live} (held by {holder}), retry later"
                    event.update(
                        status="yielded_to_upgrade_lock",
                        reason="plugin_activation_lock_held",
                        lock_holder_detail=detail,
                    )
                    self._last_hook_watchdog_event = dict(event)
                    return event

            # 1. Read-only isolation canary runs OUTSIDE plugin_lock.
            result = run_hook_isolation_canary(live, isolated=True)
            if result["ok"]:
                result_healthy = {"status": "healthy"}
                self._last_hook_watchdog_event = dict(result_healthy)
                return result_healthy
            failed = [p for p in result["probes"] if not p["ok"]]
            event["failed_probes"] = [p["name"] for p in failed]
            event["blocked_benign"] = [
                p["name"]
                for p in failed
                if p["name"] in ("benign_command", "benign_edit") and p["blocked"] is True
            ]
            backup = backup_path(live)
            if not event["blocked_benign"]:
                event["status"] = "not_bricked"
            elif not backup.is_dir() or is_link(backup):
                event["status"] = "no_backup"
            else:
                # 2. Acquire per-process non-reentrant guard + bounded plugin_lock
                #    ONLY when mutation (quarantine_and_restore) is actually required.
                guard_key = str(live.resolve())
                acquired_guard = False
                with _HOOK_HEAL_IN_PROGRESS_LOCK:
                    if guard_key not in _HOOK_HEAL_IN_PROGRESS:
                        _HOOK_HEAL_IN_PROGRESS.add(guard_key)
                        acquired_guard = True
                if not acquired_guard:
                    event.update(
                        status="yielded_to_upgrade_lock",
                        reason="same_process_reentrant_guard",
                    )
                    self._last_hook_watchdog_event = dict(event)
                    return event
                try:
                    bounded_timeout = min(max(0.0, float(lock_timeout_s)), 5.0)
                    with plugin_lock(
                        live,
                        timeout_s=bounded_timeout,
                        holder_caller="daemon_supervisor:check_and_heal_plugin_hooks",
                    ):
                        if not live.is_dir() or is_link(live):
                            result_skipped = {"status": "skipped"}
                            self._last_hook_watchdog_event = dict(result_skipped)
                            return result_skipped
                        # Re-verify under lock before mutating.
                        recheck = run_hook_isolation_canary(live, isolated=True)
                        if recheck["ok"]:
                            result_healthy = {"status": "healthy"}
                            self._last_hook_watchdog_event = dict(result_healthy)
                            return result_healthy
                        if not backup.is_dir() or is_link(backup):
                            event["status"] = "no_backup"
                        else:
                            event["backup"] = str(backup)
                            checked = run_hook_isolation_canary(backup, isolated=True)
                            event["backup_verified"] = checked["ok"] is True
                            if event["backup_verified"]:
                                event["quarantine"] = str(quarantine_and_restore(live, backup))
                                event["status"] = "rolled_back"
                            else:
                                event["status"] = "backup_failed"
                finally:
                    with _HOOK_HEAL_IN_PROGRESS_LOCK:
                        _HOOK_HEAL_IN_PROGRESS.discard(guard_key)
        except OSError as exc:
            if "plugin activation lock unavailable" in str(exc).lower():
                event.update(
                    status="yielded_to_upgrade_lock",
                    reason="plugin_activation_lock_held",
                    lock_holder_detail=str(exc),
                )
                self._last_hook_watchdog_event = dict(event)
                return event
            event.update(status="error", error=f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 - fail-open watchdog boundary
            event.update(status="error", error=f"{type(exc).__name__}: {exc}")

        self._last_hook_watchdog_event = dict(event)
        # Keep canary payloads and hook output out of durable incident records.
        path = self.repo_dir / ".ops" / "hook_watchdog_events.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, sort_keys=True) + "\n")
        except OSError as exc:
            event["receipt_error"] = str(exc)
            logging.getLogger(__name__).warning("Hook watchdog receipt failed: %s", event)
        return event

    def _schedule_hook_watchdog(self, now_ts: float) -> None:
        """Keep isolated subprocesses off the tick path and never queue overlapping probes."""
        if now_ts < self._next_hook_check or (self._hook_watchdog and self._hook_watchdog.is_alive()):
            return
        self._next_hook_check = now_ts + 60.0
        # Let a bounded check finish on shutdown, including any pending directory swap.
        self._hook_watchdog = threading.Thread(
            target=self.check_and_heal_plugin_hooks, name="hook-watchdog", daemon=False
        )
        try:
            self._hook_watchdog.start()
        except RuntimeError:
            logging.getLogger(__name__).exception("Could not start hook watchdog")

    def _get_identity_fn(self) -> Callable[[int], ProcessIdentity | None]:
        return self._identity_fn or get_process_identity

    # ------------------------------------------------------------------
    # PID Lock management
    # ------------------------------------------------------------------
    def _read_pid_lock(self) -> dict[str, Any] | None:
        data = _read_json(self.pid_path, None)
        if isinstance(data, dict) and _parse_valid_pid(data.get("pid")) is not None:
            return data
        return None

    def acquire_pid_lock(self) -> PIDLockInfo:
        """Acquire crash-safe PID lock; idempotent if live, recovers stale/corrupt/reused PID locks."""
        now_iso = _utc_iso(self._clock())
        identity_fn = self._get_identity_fn()
        with interprocess_file_lock(self.pid_path.with_name(f"{self.pid_path.name}.mutex")):
            reclaim = reclaim_stale_lockfile(
                self.pid_path,
                pid_alive_fn=self._pid_alive,
                identity_fn=identity_fn,
                expected_repo_dir=self.repo_dir,
            )
            if reclaim["status"] == "active":
                inspection_data = (reclaim.get("inspection") or {}).get("data") or {}
                active_pid = int(reclaim["active_pid"])
                return PIDLockInfo(
                    pid=active_pid,
                    started_utc=str(inspection_data.get("started_utc") or now_iso),
                    path=str(self.pid_path),
                    alive=True,
                    stale_recovered=False,
                    already_running=True,
                    recovery_reason="none",
                )

            stale_recovered = bool(reclaim["reclaimed"])
            recovery_reason = str(reclaim["reason"]) if stale_recovered else "none"
            my_pid = os.getpid()
            self._started_utc = now_iso
            _atomic_write_json(
                self.pid_path,
                build_pid_lock_payload(
                    my_pid,
                    repo_dir=self.repo_dir,
                    started_utc=self._started_utc,
                    identity=identity_fn(my_pid),
                ),
            )
        return PIDLockInfo(
            pid=my_pid,
            started_utc=self._started_utc,
            path=str(self.pid_path),
            alive=True,
            stale_recovered=stale_recovered,
            already_running=False,
            recovery_reason=recovery_reason,
        )

    def release_pid_lock(self) -> None:
        """Remove PID lock file if owned by this process, stale, corrupt, or PID-reused."""
        with interprocess_file_lock(self.pid_path.with_name(f"{self.pid_path.name}.mutex")):
            inspection = inspect_pid_lock(
                self.pid_path,
                pid_alive_fn=self._pid_alive,
                identity_fn=self._get_identity_fn(),
                expected_repo_dir=self.repo_dir,
            )
            if inspection.is_stale or (inspection.is_active and inspection.pid == os.getpid()):
                try:
                    self.pid_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def self_heal_daemon(
        self,
        *,
        spawn_fn: Callable[[], Any] | None = None,
        expected_markers: Sequence[str] | None = None,
        policy: CrashRestartPolicy | None = None,
    ) -> dict[str, Any]:
        """Run bounded exponential-backoff crash-restart self-healing for the daemon lock."""
        if policy is not None and policy != self._self_healer.policy:
            self._self_healer.policy = policy
        launcher = spawn_fn if spawn_fn is not None else (lambda: self.start(background=True))
        return self._self_healer.check_and_heal(
            self.pid_path,
            launcher,
            expected_markers=expected_markers,
        )

    def reconcile_desired_state(
        self,
        *,
        spawn_fn: Callable[[], Any] | None = None,
        expected_markers: Sequence[str] | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """Delegate desired-vs-actual PID reconciliation and stale-lock healing to ``SupervisorReconciler``."""
        launcher = spawn_fn if spawn_fn is not None else (lambda: self.start(background=True))
        spec = DesiredDaemonSpec(
            name="autopilot",
            pid_path=self.pid_path,
            expected_repo_dir=self.repo_dir,
            expected_markers=expected_markers,
        )
        action = self._reconciler.reconcile_one(spec, spawn_fn=launcher, now_ts=now_ts)
        return action.to_dict()

    # ------------------------------------------------------------------
    # Dynamic RAM / CPU / 429 Backpressure (ZERO static caps)
    # ------------------------------------------------------------------
    def evaluate_backpressure(self) -> dict[str, Any]:
        """Compute dynamic backoff from live RAM/CPU/429 telemetry with zero static caps."""
        gov = self.governor.evaluate()
        can_spawn = bool(gov.get("can_spawn", True))
        retry_after_sec = float(gov.get("retry_after_sec", 0.0) or 0.0)
        if not math.isfinite(retry_after_sec) or retry_after_sec < 0.0:
            retry_after_sec = 0.0
        free_ram_gb = float(gov.get("free_ram_gb", 0.0) or 0.0)
        if not math.isfinite(free_ram_gb):
            free_ram_gb = 0.0
        min_ram_gb = float(gov.get("min_ram_headroom_gb", self.governor.min_ram_headroom_gb))
        if not math.isfinite(min_ram_gb):
            min_ram_gb = float(self.governor.min_ram_headroom_gb)
        cpu_percent = float(gov.get("cpu_percent", 0.0) or 0.0)
        if not math.isfinite(cpu_percent):
            cpu_percent = 0.0
        reason = str(gov.get("reason") or "headroom_available")

        throttled = False
        backoff_sec = 0.0
        if retry_after_sec > 0.0:
            throttled = True
            backoff_sec = round(retry_after_sec, 3)
            reason = "rate_limit_backoff_active"
        elif not can_spawn:
            throttled = True
            if free_ram_gb < min_ram_gb:
                deficit_ratio = (min_ram_gb - free_ram_gb) / max(0.5, min_ram_gb)
                backoff_sec = round(max(1.0, self.interval_seconds * (1.0 + deficit_ratio * 2.0)), 3)
                reason = "ram_below_headroom"
            elif cpu_percent >= self.governor.cpu_pause_threshold:
                backoff_sec = round(max(1.0, self.interval_seconds * 2.0), 3)
                reason = "cpu_saturated"
            else:
                backoff_sec = round(max(1.0, self.interval_seconds), 3)

        wave_admission = evaluate_wave_admission(
            free_ram_gb=free_ram_gb,
            min_ram_headroom_gb=min_ram_gb,
            cpu_percent=cpu_percent,
            cpu_pause_threshold=float(self.governor.cpu_pause_threshold),
            retry_after_sec=retry_after_sec,
            active_slots=int(gov.get("active_worktrees", 0) or 0),
            base_backoff_sec=max(1.0, float(self.interval_seconds)),
        )
        return {
            "throttled": throttled,
            "backoff_sec": backoff_sec,
            "reason": reason,
            "can_spawn": can_spawn,
            "recommended_delta": gov.get("recommended_delta", 0),
            "free_ram_gb": free_ram_gb,
            "min_ram_headroom_gb": min_ram_gb,
            "cpu_percent": cpu_percent,
            "active_worktrees": gov.get("active_worktrees", 0),
            "retry_after_sec": retry_after_sec,
            "wave_admission": wave_admission,
        }

    # ------------------------------------------------------------------
    # Subsystem execution (fail-open, bounded, fast dry-run)
    # ------------------------------------------------------------------
    def _run_merge_train(self, *, dry_run: bool) -> dict[str, Any]:
        cancel_evt = current_cancel_event()
        if cancel_evt is not None and cancel_evt.is_set():
            return {"status": "cancelled", "ok": True, "reason": "cancel_event_set"}
        if dry_run:
            return {
                "dry_run": True,
                "scanned_count": 0,
                "merged_prs": [],
                "planned_prs": [],
                "reason": "dry_run_fast_path",
            }
        daemon = MergeTrainDaemonV2(
            repo_dir=self.repo_dir,
            dry_run=False,
            interval_seconds=self.cadences["merge_train"],
            force_merge_train=self.force_merge_train,
            shifts_dir=self.shifts_dir,
        )
        cycle = daemon.run_once()
        return cycle.to_dict()

    def _run_heartbeat(self, *, dry_run: bool) -> dict[str, Any]:
        cancel_evt = current_cancel_event()
        if cancel_evt is not None and cancel_evt.is_set():
            return {"status": "cancelled", "ok": True, "reason": "cancel_event_set"}
        use_jev = False if self._tick_count <= 1 else (not dry_run)
        cached = getattr(self, "_heartbeat_daemon", None)
        if cached is None or type(cached) is not HeartbeatSupervisorDaemon:
            cached = HeartbeatSupervisorDaemon(
                repo_root=self.repo_dir,
                shifts_dir=self.shifts_dir,
                dry_run=dry_run,
                use_jev=use_jev,
                governor=self.governor,
                clock=self._clock,
            )
            self._heartbeat_daemon = cached
        else:
            cached.repo_root = self.repo_dir
            cached.shifts_dir = self.shifts_dir
            cached.dry_run = dry_run
            cached.use_jev = use_jev
            cached.governor = self.governor
            cached.clock = self._clock
        t0 = time.perf_counter()
        result = cached.run_once()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if isinstance(result, dict) and callable(fast_heartbeat_check):
            try:
                active_lanes = int(
                    result.get("active_lanes")
                    or result.get("active_shifts")
                    or result.get("scanned_shifts")
                    or 0
                )
                raw_stalled = result.get("stalled_lanes")
                if raw_stalled is None:
                    raw_stalled = result.get("stalled_count")
                if raw_stalled is None and isinstance(result.get("stalled"), (list, tuple)):
                    raw_stalled = len(result["stalled"])
                stalled_lanes = int(raw_stalled or 0)
                result["fast_tick"] = fast_heartbeat_check(
                    elapsed_ms=elapsed_ms,
                    active_lanes=active_lanes,
                    stalled_lanes=stalled_lanes,
                )
            except Exception as exc:  # noqa: BLE001 - fail-open fast-tick telemetry
                logging.getLogger(__name__).debug("fast_heartbeat_check skipped: %s", exc)
        return result

    def _run_ci_triage(self, *, dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return {
                "dry_run": True,
                "open_prs": 0,
                "dispatched": [],
                "reason": "dry_run_fast_path",
            }
        try:
            sniper = CITriageSniperV2(
                repo_root=self.repo_dir,
                dry_run=False,
                use_jev=True,
                governor=self.governor,
                clock=self._clock,
            )
        except TypeError:
            sniper = CITriageSniperV2(
                repo_root=self.repo_dir,
                dry_run=False,
                use_jev=True,
                clock=self._clock,
            )
        return sniper.run_once()

    def _run_orphan_reaper(self, *, dry_run: bool) -> dict[str, Any]:
        from fractalpus.bus.reap_orphans import sweep_orphans

        try:
            result = sweep_orphans(
                repo_root=str(self.repo_dir),
                shifts_dir=str(self.shifts_dir),
                dry_run=dry_run,
                include_workspace_sweep=not dry_run,
            )
        except TypeError:
            result = sweep_orphans(
                repo_root=str(self.repo_dir),
                shifts_dir=str(self.shifts_dir),
                dry_run=dry_run,
            )
        if isinstance(result, dict):
            result.setdefault("unexpected_reap_notifications", [])
            result.setdefault("released_leases", [])

        # Autonomic periodic sweep of empty untitled timeout-zombie conversations (>= 5 min throttle).
        now_ts = float(self._clock())
        last_ts = getattr(self, "_last_untitled_orphan_sweep_ts", None)
        if last_ts is None or (now_ts - float(last_ts)) >= 300.0:
            self._last_untitled_orphan_sweep_ts = now_ts
            try:
                from fractalpus.bus.tidy import reap_empty_untitled_orphans

                untitled_receipt = reap_empty_untitled_orphans(
                    repo_root=str(self.repo_dir),
                    dry_run=dry_run,
                    min_age_seconds=120.0,
                    now_ts=now_ts,
                )
                if isinstance(result, dict):
                    result["untitled_orphan_sweep"] = untitled_receipt
            except Exception as exc:  # noqa: BLE001 - fail-open periodic sweep boundary
                if isinstance(result, dict):
                    result["untitled_orphan_sweep"] = {
                        "ok": False,
                        "skipped": True,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
            try:
                from fractalpus.bus.tidy import reap_retired_bus_orphans

                retired_receipt = reap_retired_bus_orphans(
                    repo_root=str(self.repo_dir),
                    shifts_dir=str(self.shifts_dir),
                    dry_run=dry_run,
                )
                if isinstance(result, dict):
                    result["retired_orphan_sweep"] = retired_receipt
            except Exception as exc:  # noqa: BLE001 - fail-open periodic sweep boundary
                if isinstance(result, dict):
                    result["retired_orphan_sweep"] = {
                        "ok": False,
                        "skipped": True,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
        return result

    def _run_stigmergic_reaper(self, *, dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return {
                "dry_run": True,
                "removed": 0,
                "status": "skipped_dry_run",
            }
        from fractalpus.stigmergic_board import StigmergicBoard

        try:
            board = StigmergicBoard(repo_path=self.repo_dir)
        except TypeError:
            board = StigmergicBoard(board_dir=self.repo_dir / ".ops" / "stigmergy")
        removed = board.sweep_expired(now=self._clock())
        return {
            "dry_run": False,
            "removed": removed,
            "board_dir": str(getattr(board, "board_dir", "")),
        }

    def _run_cerebellum(self, *, dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return {
                "dry_run": True,
                "status": "skipped_dry_run",
            }
        return {
            "dry_run": False,
            "status": "skipped_legacy_cerebellum_daemon_retired",
        }

    def _latest_merge_event_ts(self) -> float | None:
        latest = self._last_merge_seen_ts
        log_path = self.repo_dir / ".ops" / "autopilot" / "merge_train_v2.jsonl"
        if log_path.is_file():
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                for line in reversed(lines[-20:]):
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("merged_prs"):
                        raw_ts = str(row.get("timestamp") or "").strip()
                        if raw_ts:
                            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                            ts_val = dt.timestamp()
                            if latest is None or ts_val > latest:
                                latest = ts_val
                        break
            except (OSError, ValueError, TypeError) as exc:
                logging.getLogger(__name__).debug("merge log parse skipped: %s", exc)
        return latest

    def _ensure_job_guard(self) -> Any:
        """Lazily create a Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE."""
        guard = getattr(self, "_job_guard", None)
        if guard is not None and not getattr(guard, "closed", False):
            return guard
        try:
            from fractalpus.runtime.host_smoothness_governor import JobObjectGuard

            guard = JobObjectGuard()
            self._job_guard = guard
            return guard
        except Exception as exc:  # noqa: BLE001 - graceful fallback on unsupported platforms
            logging.getLogger(__name__).debug("JobObjectGuard unavailable: %s", exc)
            return None

    def _close_job_guard(self) -> None:
        """Close the supervisor Job Object so all assigned child/grandchild processes exit."""
        guard = getattr(self, "_job_guard", None)
        self._job_guard = None
        if guard is not None:
            try:
                guard.close()
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).debug("JobObjectGuard close error: %s", exc)

    def _run_killable_subprocess(
        self,
        cmd: Sequence[str],
        *,
        cwd: Path | None = None,
    ) -> dict[str, Any]:
        """Run a lock-acquiring subsystem command in a killable child subprocess."""
        posix_kwargs: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {}
        win_kwargs = windows_silent_subprocess_kwargs()
        if os.name == "nt":
            try:
                from fractalpus.runtime.host_smoothness_governor import (
                    BELOW_NORMAL_PRIORITY_CLASS,
                )

                win_kwargs["creationflags"] = (
                    int(win_kwargs.get("creationflags", 0)) | BELOW_NORMAL_PRIORITY_CLASS
                )
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).debug("BELOW_NORMAL_PRIORITY_CLASS unavailable: %s", exc)
        resolved_cmd = list(cmd)
        if resolved_cmd:
            resolved_cmd[0] = _resolve_windowless_executable(resolved_cmd[0])
        proc = subprocess.Popen(
            resolved_cmd,
            cwd=str(cwd or self.repo_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **win_kwargs,
            **posix_kwargs,
        )
        if os.name == "nt":
            job_guard = self._ensure_job_guard()
            if job_guard is not None:
                try:
                    proc_handle = getattr(proc, "_handle", None)
                    if proc_handle is not None:
                        job_guard.assign_process_handle(int(proc_handle))
                    else:
                        job_guard.assign_pid(proc.pid)
                except Exception as exc:  # noqa: BLE001 - best-effort if process already exited
                    logging.getLogger(__name__).debug("JobObject assignment skipped for PID %s: %s", proc.pid, exc)
        state = getattr(_CURRENT_IN_FLIGHT_STATE, "state", None)
        if isinstance(state, dict):
            with self._in_flight_lock:
                state["process"] = proc
                already_evicted = bool(state.get("evicted"))
            if already_evicted:
                _terminate_process_tree(proc)
                return {
                    "ok": False,
                    "status": "evicted",
                    "error": "lease_evicted_before_subprocess_wait",
                    "pid": proc.pid,
                }
        try:
            stdout, stderr = proc.communicate()
        finally:
            if proc.poll() is None:
                _terminate_process_tree(proc)
        if isinstance(state, dict) and state.get("evicted"):
            return {
                "ok": False,
                "status": "evicted",
                "error": "lease_evicted_subprocess_terminated",
                "pid": proc.pid,
                "returncode": proc.returncode,
            }
        raw = (stdout or "").strip()
        if raw:
            for line in reversed(raw.splitlines()):
                line_s = line.strip()
                if line_s.startswith("{") and line_s.endswith("}"):
                    try:
                        parsed = json.loads(line_s)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        pass
        if proc.returncode != 0:
            return {
                "ok": False,
                "status": "error",
                "returncode": proc.returncode,
                "error": (stderr or raw or f"subprocess_exit_{proc.returncode}")[:500],
            }
        return {"status": "ok", "returncode": 0}

    def _resolve_current_package_version(self) -> str:
        """Resolve current Fractalpus package version from pyproject.toml or package metadata."""
        pyproject = self.repo_dir / "pyproject.toml"
        if pyproject.is_file():
            try:
                raw_text = pyproject.read_text(encoding="utf-8")
                try:
                    import tomllib

                    parsed = tomllib.loads(raw_text)
                    proj = parsed.get("project")
                    if isinstance(proj, Mapping):
                        ver = str(proj.get("version") or "").strip()
                        if ver:
                            return ver
                except (ImportError, ValueError, TypeError):
                    pass
                import re as _re

                m = _re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', raw_text)
                if m:
                    return m.group(1).strip()
            except OSError:
                pass
        try:
            import fractalpus

            return str(getattr(fractalpus, "__version__", "") or "").strip()
        except ImportError:
            return ""

    def ack_serving_generation(
        self,
        *,
        loaded_generation: int | str | None = None,
        loaded_generation_sha256: str = "",
        commit_sha: str = "",
        native_binary_sha256: str = "",
        wheel_sha256: str = "",
        version: str = "",
        serving_pid: int | None = None,
        resolve_git_sha: bool = True,
    ) -> dict[str, Any]:
        """Stamp this serving daemon's PID and loaded generation into live_state."""
        import hashlib as _hashlib

        epoch_data = read_upgrade_epoch(self.repo_dir) or {}
        live_data = read_mcp_server_live(self.repo_dir) or {}
        gen = (
            loaded_generation
            if loaded_generation is not None
            else (
                epoch_data.get("upgrade_epoch")
                or live_data.get("pending_generation")
                or live_data.get("upgrade_epoch")
                or 1
            )
        )
        resolved_commit = (
            str(commit_sha or "").strip()
            or str(epoch_data.get("commit_sha") or "").strip()
            or (
                resolve_head_commit_sha(self.repo_dir)
                if resolve_git_sha and (self.repo_dir / ".git").exists()
                else ""
            )
        )
        resolved_version = (
            str(version or "").strip()
            or self._resolve_current_package_version()
            or str(epoch_data.get("version") or "").strip()
        )
        digest = (
            str(loaded_generation_sha256 or "").strip().lower()
            or str(epoch_data.get("upgrade_epoch_sha256") or "").strip().lower()
            or str(live_data.get("pending_upgrade_epoch_sha256") or "").strip().lower()
            or str(live_data.get("upgrade_epoch_sha256") or "").strip().lower()
        )
        if not digest:
            fallback_src = f"{gen}|{resolved_commit}|{resolved_version}".encode()
            digest = _hashlib.sha256(fallback_src).hexdigest().lower()

        prior_digest = str(epoch_data.get("prior_generation_digest") or "").strip().lower()
        if not prior_digest:
            existing_active = (
                str(live_data.get("loaded_generation_digest") or "").strip().lower()
                or str(live_data.get("upgrade_epoch_sha256") or "").strip().lower()
            )
            if existing_active and existing_active != digest:
                prior_digest = existing_active
            else:
                prior_digest = str(live_data.get("prior_generation_digest") or "").strip().lower()

        receipt = ack_serving_process_generation(
            self.repo_dir,
            loaded_generation=gen,
            loaded_generation_sha256=digest,
            prior_generation_digest=prior_digest,
            commit_sha=resolved_commit,
            native_binary_sha256=str(
                native_binary_sha256 or epoch_data.get("native_binary_sha256") or ""
            ),
            wheel_sha256=str(wheel_sha256 or epoch_data.get("wheel_sha256") or ""),
            version=resolved_version,
            serving_pid=serving_pid if serving_pid is not None else os.getpid(),
        )
        self._last_serving_generation_ack = dict(receipt)
        if resolved_commit:
            with self._upgrade_sha_lock:
                self._last_activated_artifact_sha = resolved_commit
        return receipt

    def trigger_self_re_exec(
        self,
        *,
        upgrade_result: Mapping[str, Any] | None = None,
        dry_run: bool = False,
        spawn_fn: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Spawn a clean detached replacement daemon and request graceful shutdown."""
        cmd = [
            windows_pythonw_executable(sys.executable),
            "-m",
            "fractalpus",
            "autopilot",
            "start",
            "--foreground",
            "--repo",
            str(self.repo_dir),
            "--interval",
            str(self.interval_seconds),
            "--shifts-dir",
            str(self.shifts_dir),
        ]
        if self.active_subsystems != self._all_subsystem_names:
            cmd.extend(["--subsystems", ",".join(self.active_subsystems)])
        if self.force_merge_train:
            cmd.append("--force-merge-train")
        if dry_run:
            return {
                "ok": True,
                "re_exec_triggered": False,
                "dry_run": True,
                "status": "dry_run_re_exec_skipped",
                "old_pid": os.getpid(),
                "cmd": cmd,
            }
        spawner = spawn_fn or self._re_exec_spawn_fn or subprocess.Popen
        spawn_kwargs: dict[str, Any] = {
            "cwd": str(self.repo_dir),
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            **windows_silent_subprocess_kwargs(),
        }
        if os.name != "nt":
            spawn_kwargs["start_new_session"] = True
        proc = spawner(cmd, **spawn_kwargs)
        self._stop_requested = True
        return {
            "ok": True,
            "re_exec_triggered": True,
            "status": "re_exec_spawned",
            "old_pid": os.getpid(),
            "new_pid": getattr(proc, "pid", None),
            "cmd": cmd,
            "upgrade_epoch": (upgrade_result or {}).get("new_epoch")
            or (upgrade_result or {}).get("upgrade_epoch"),
        }

    _self_re_exec = trigger_self_re_exec

    def _run_local_self_upgrade(
        self,
        *,
        dry_run: bool,
        defer_if_active: bool = False,
    ) -> dict[str, Any]:
        if dry_run:
            return {"dry_run": True, "status": "dry_run_fast_path"}
        now_ts = self._clock()
        last_merge = self._latest_merge_event_ts()
        if (
            self.local_upgrade_debounce_seconds > 0.0
            and last_merge is not None
            and (now_ts - last_merge) < self.local_upgrade_debounce_seconds
        ):
            remaining = round(self.local_upgrade_debounce_seconds - (now_ts - last_merge), 2)
            return {
                "status": "debounced",
                "reason": "merge_burst_debounce",
                "debounce_remaining_s": remaining,
            }
        if not (self.repo_dir / ".git").exists():
            return {
                "status": "skipped",
                "reason": "not_a_git_repository",
            }
        if defer_if_active or bool(getattr(self, "defer_upgrade_if_active", True)):
            try:
                from fractalpus.local_self_upgrade import (
                    check_active_shifts_for_upgrade,
                )

                shift_state = check_active_shifts_for_upgrade(
                    self.repo_dir,
                    shifts_dirs=(self.shifts_dir,) if self.shifts_dir is not None else None,
                )
                active_count = int(shift_state.get("active_shifts") or 0)
                if active_count > 0:
                    return {
                        "ok": True,
                        "deferred": True,
                        "status": "deferred_active_shifts",
                        "reason": "active_shifts_running",
                        "active_shifts": active_count,
                        "active_shift_ids": list(shift_state.get("active_shift_ids") or ()),
                    }
            except Exception as exc:  # noqa: BLE001 - fail-closed shift probe
                return {
                    "ok": True,
                    "deferred": True,
                    "status": "deferred_active_shift_probe_error",
                    "reason": "active_shift_probe_error_fail_closed",
                    "error": str(exc),
                }

        current_sha = ""
        with self._upgrade_sha_lock:
            current_sha = resolve_head_commit_sha(self.repo_dir)
            epoch_data = read_upgrade_epoch(self.repo_dir) or {}
            live_data = read_mcp_server_live(self.repo_dir) or {}
            last_sha = (
                str(self._last_activated_artifact_sha or "").strip()
                or str(epoch_data.get("commit_sha") or "").strip()
                or str(live_data.get("commit_sha") or "").strip()
            )
            pending_reload = bool(live_data.get("reload_required")) or (
                str(live_data.get("generation_state") or "").strip().lower() == "pending"
            )
            if current_sha and last_sha and current_sha == last_sha and not pending_reload:
                return {
                    "ok": True,
                    "status": "skipped_unchanged_artifact",
                    "reason": "artifact_sha_unchanged",
                    "artifact_sha": current_sha,
                }
            if pending_reload and current_sha and last_sha and current_sha == last_sha:
                try:
                    self.ack_serving_generation(commit_sha=current_sha, resolve_git_sha=False)
                except Exception as exc:  # noqa: BLE001 - fail-open convergence ack
                    logging.getLogger(__name__).debug(
                        "serving generation convergence ack skipped: %s", exc
                    )

        state = getattr(_CURRENT_IN_FLIGHT_STATE, "state", None)
        if isinstance(state, dict):
            code = (
                "import importlib, json, sys; from pathlib import Path; "
                "mod = importlib.import_module('fractalpus.local_self_upgrade'); "
                "fn = getattr(mod, 'run_local_self_upgrade', None) or getattr(mod, 'upgrade_local_main', None) or getattr(mod, 'run_upgrade', None); "
                "repo = Path(sys.argv[1]); "
                "res = fn(repo_root=repo, dry_run=False) if callable(fn) else {'status': 'unavailable', 'reason': 'local_self_upgrade_entrypoint_missing'}; "
                "print(json.dumps(res if isinstance(res, dict) else {'status': 'ok', 'result': res}))"
            )
            out = self._run_killable_subprocess(
                [_resolve_windowless_executable(sys.executable), "-c", code, str(self.repo_dir)],
                cwd=self.repo_dir,
            )
        else:
            try:
                import importlib

                mod = importlib.import_module("fractalpus.local_self_upgrade")
            except ImportError:
                return {
                    "status": "unavailable",
                    "reason": "fractalpus.local_self_upgrade_not_installed",
                }
            fn = (
                getattr(mod, "run_local_self_upgrade", None)
                or getattr(mod, "upgrade_local_main", None)
                or getattr(mod, "run_upgrade", None)
            )
            if not callable(fn):
                return {
                    "status": "unavailable",
                    "reason": "local_self_upgrade_entrypoint_missing",
                }
            try:
                res = fn(repo_root=self.repo_dir, dry_run=False)
            except TypeError:
                res = fn(self.repo_dir)
            out = res if isinstance(res, dict) else {"status": "ok", "result": res}

        out_status = str(out.get("status") or "").strip().lower()
        upgrade_ok = out.get("ok") is not False and out_status not in {
            "error",
            "failed",
            "skipped",
            "skipped_unchanged_artifact",
            "debounced",
            "unavailable",
            "deferred_active_shifts",
            "deferred_active_shift_probe_error",
        }
        if upgrade_ok:
            activated_sha = str(out.get("commit_sha") or current_sha or "").strip()
            if activated_sha:
                with self._upgrade_sha_lock:
                    self._last_activated_artifact_sha = activated_sha
            needs_re_exec = bool(
                out.get("reload_required")
                or out.get("generation_changed")
                or out.get("new_epoch") is not None
                or out.get("artifact_digest_changed")
            )
            if needs_re_exec:
                out["self_re_exec"] = self.trigger_self_re_exec(
                    upgrade_result=out,
                    dry_run=dry_run,
                )
            else:
                try:
                    self.ack_serving_generation(
                        commit_sha=activated_sha,
                        resolve_git_sha=True,
                    )
                except Exception as exc:  # noqa: BLE001 - fail-open post-upgrade ack
                    logging.getLogger(__name__).debug(
                        "serving generation post-upgrade ack skipped: %s", exc
                    )
        return out

    def _run_smartscript_canary(self, *, dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return {"dry_run": True, "status": "dry_run_fast_path"}
        store_dir = self.repo_dir / ".ops" / "smartscripts"
        if not store_dir.is_dir():
            return {
                "status": "skipped",
                "reason": "smartscripts_store_absent",
                "repo_root": str(self.repo_dir),
                "store_dir": str(store_dir),
                "heal": True,
                "scanned": 0,
                "healed": [],
                "recovered": [],
                "still_degraded": [],
                "reports": [],
                "capability_index_refreshed": False,
                "healthy_skills_count": 0,
            }
        try:
            import importlib

            mod = importlib.import_module("fractalpus.smartscripts.canary")
        except ImportError:
            return {
                "status": "unavailable",
                "reason": "fractalpus.smartscripts.canary_not_installed",
            }
        entry_name: str | None = None
        fn = None
        for candidate in (
            "run_canary_cycle",
            "run_smartscript_canary",
            "heal_degraded_smartscripts",
        ):
            attr = getattr(mod, candidate, None)
            if callable(attr):
                entry_name = candidate
                fn = attr
                break
        if fn is None:
            return {
                "status": "unavailable",
                "reason": "smartscript_canary_entrypoint_missing",
            }
        if entry_name == "run_smartscript_canary":
            res = fn(repo_root=self.repo_dir, heal=True)
        else:
            try:
                res = fn(repo_root=self.repo_dir, dry_run=False)
            except TypeError:
                res = fn(self.repo_dir)
        return res if isinstance(res, dict) else {"status": "ok", "result": res}

    def _run_reopen_radar(self, *, dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return {
                "dry_run": True,
                "status": "dry_run_fast_path",
                "organ": "reopen_radar",
                "reopened_count": 0,
            }
        from fractalpus.reopen_radar import evaluate as evaluate_reopen_radar
        from fractalpus.reopen_radar.autonomic_feedback import AutonomicFeedbackReport

        result = evaluate_reopen_radar(self.repo_dir, dry_run=False)
        if isinstance(result, dict):
            result.setdefault("autonomic_feedback_schema", AutonomicFeedbackReport.__name__)
        return result

    def _run_blind_witness(self, *, dry_run: bool) -> dict[str, Any]:
        from fractalpus.eval.blind_witness_grader import (
            _should_use_live_clients,
            audit_contested_failure,
        )
        from fractalpus.eval.grader_quarantine import resolve_quarantine_ledger_path

        ledger_path = resolve_quarantine_ledger_path(repo_root=self.repo_dir)
        contested_path = self.repo_dir / ".ops" / "eval" / "contested_failures.jsonl"
        live_enabled = _should_use_live_clients("auto")
        if dry_run:
            return {
                "dry_run": True,
                "status": "dry_run_fast_path",
                "organ": "blind_witness",
                "live_clients_enabled": live_enabled,
                "quarantine_ledger": str(ledger_path),
                "quarantine_ledger_exists": ledger_path.is_file(),
                "contested_queue_exists": contested_path.is_file(),
            }

        quarantine_entries = 0
        ledger_error: str | None = None
        if ledger_path.is_file():
            try:
                for raw in ledger_path.read_text(encoding="utf-8").splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    json.loads(line)
                    quarantine_entries += 1
            except (OSError, json.JSONDecodeError) as exc:
                ledger_error = f"{type(exc).__name__}: {exc}"

        checked = 0
        quarantined_count = 0
        verdicts: list[dict[str, Any]] = []
        if contested_path.is_file():
            for raw in contested_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                spec = item.get("original_spec") or item.get("spec")
                evidence = item.get("raw_observed_evidence") or item.get("evidence")
                if spec is None or not isinstance(evidence, dict):
                    continue
                result = audit_contested_failure(
                    original_spec=spec,
                    raw_observed_evidence=evidence,
                    failing_builder_cid=str(item.get("failing_builder_cid") or "unknown_builder"),
                    test_targets=item.get("test_targets") or (),
                    repo_root=self.repo_dir,
                    ledger_path=ledger_path,
                    allow_live_clients="auto",
                    emit_quarantine=True,
                )
                checked += 1
                if result.quarantined:
                    quarantined_count += 1
                verdicts.append(
                    {
                        "classification": result.classification,
                        "decision": result.decision,
                        "quarantined": result.quarantined,
                        "triage_path": result.triage_path,
                    }
                )

        return {
            "dry_run": False,
            "status": "degraded" if ledger_error else "ok",
            "organ": "blind_witness",
            "live_clients_enabled": live_enabled,
            "quarantine_ledger": str(ledger_path),
            "quarantine_entries": quarantine_entries,
            "ledger_error": ledger_error,
            "contested_checked": checked,
            "quarantined_count": quarantined_count,
            "verdicts": verdicts,
        }

    def _run_faculty_formation(self, *, dry_run: bool) -> dict[str, Any]:
        from fractalpus.eval.faculty_registry import FacultyRegistry

        registry_path = self.repo_dir / ".ops" / "eval" / "faculty_registry.jsonl"
        episodes_path = self.repo_dir / ".ops" / "eval" / "faculty_episodes.jsonl"
        if dry_run:
            return {
                "dry_run": True,
                "status": "dry_run_fast_path",
                "organ": "faculty_formation",
                "registry_path": str(registry_path),
                "registry_exists": registry_path.is_file(),
                "episodes_queue_exists": episodes_path.is_file(),
            }

        registry = FacultyRegistry(path=registry_path)
        chain = registry.verify_chain()
        active_families = sorted(registry.list_active().keys()) if chain.get("ok") else []

        pending_by_family: dict[str, list[dict[str, Any]]] = {}
        clean_by_family: dict[str, list[dict[str, Any]]] = {}
        if episodes_path.is_file():
            for raw in episodes_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict) or not item.get("family"):
                    continue
                fam = str(item["family"]).strip()
                if item.get("is_clean"):
                    clean_by_family.setdefault(fam, []).append(item)
                else:
                    pending_by_family.setdefault(fam, []).append(item)

        formed: list[dict[str, Any]] = []
        if pending_by_family and chain.get("ok"):
            from fractalpus.eval.faculty_formation import form_autonomous_faculty

            for fam, fail_eps in sorted(pending_by_family.items()):
                try:
                    res = form_autonomous_faculty(
                        fam,
                        fail_eps,
                        clean_episodes=clean_by_family.get(fam, ()),
                        registry=registry,
                        allow_live_network=True,
                    )
                    formed.append(
                        {
                            "family": fam,
                            "status": res.faculty.status,
                            "faculty_id": res.faculty.faculty_id,
                            "registry_entry_id": res.registry_entry_id,
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - isolate per-family formation errors
                    formed.append(
                        {
                            "family": fam,
                            "status": "error",
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )

        friction_proposal_status = "none"
        friction_episodes_path = self.repo_dir / ".ops" / "eval" / "faculty_friction_episodes.jsonl"
        friction_registry_path = self.repo_dir / ".ops" / "eval" / "faculty_friction_registry.json"
        if friction_episodes_path.is_file():
            try:
                from fractalpus.faculty_formation import (
                    FrictionEpisode,
                    evaluate_and_persist_faculty,
                )

                friction_episodes: list[FrictionEpisode] = []
                for raw in friction_episodes_path.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(item, dict) and item.get("episode_id") and item.get("signature"):
                        friction_episodes.append(FrictionEpisode.from_dict(item))
                if friction_episodes:
                    gate_decision = evaluate_and_persist_faculty(
                        friction_episodes,
                        None,
                        friction_registry_path,
                    )
                    friction_proposal_status = gate_decision.status
            except Exception as exc:  # noqa: BLE001 - isolate friction faculty errors
                friction_proposal_status = f"error:{type(exc).__name__}"

        return {
            "dry_run": False,
            "status": "ok" if chain.get("ok") else "degraded",
            "organ": "faculty_formation",
            "registry_path": str(registry_path),
            "chain_ok": bool(chain.get("ok")),
            "entries": int(chain.get("entries") or 0),
            "chain_reason": str(chain.get("reason") or ""),
            "active_families": active_families,
            "formed_count": len(formed),
            "formed": formed,
            "friction_proposal_status": friction_proposal_status,
        }

    def _run_immortality(self, *, dry_run: bool) -> dict[str, Any]:
        try:
            from fractalpus.autopilot.immortality import AutopilotWatchdog
        except ImportError as exc:
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "immortality",
                "invoked": 0,
                "status": "unavailable",
                "reason": f"import_error:{exc}",
                "dry_run": dry_run,
            }
        try:
            from fractalpus.autopilot.heartbeat_cells.watchdog_v2 import (
                HeartbeatWatchdogV2,
            )

            watchdog = AutopilotWatchdog(self.repo_dir)
            health = watchdog.check()
            evicted = watchdog.reclaim_leases(persist=not dry_run)
            hb_watchdog = HeartbeatWatchdogV2(
                self.repo_dir,
                pid_alive_fn=self._pid_alive,
                clock=self._clock,
            )
            hb_age = hb_watchdog._heartbeat_age_sec(self._clock())
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "immortality",
                "invoked": 1,
                "dry_run": dry_run,
                "status": "ok",
                "healthy": health.healthy,
                "health_status": health.status,
                "health": health.to_dict(),
                "heartbeat_watchdog_v2": {
                    "last_tick_age_sec": hb_age,
                    "max_heartbeat_stale_sec": hb_watchdog.max_heartbeat_stale_sec,
                },
                "evicted_leases_count": len(evicted),
                "evicted_leases": [item.to_dict() for item in evicted],
            }
        except Exception as exc:  # noqa: BLE001 - fail-open subsystem boundary
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "immortality",
                "invoked": 1,
                "dry_run": dry_run,
                "status": "degraded",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _run_disk_worktree_watchdog(self, *, dry_run: bool) -> dict[str, Any]:
        try:
            from fractalpus.autopilot.disk_worktree_watchdog import (
                DiskWorktreeWatchdog,
                collect_active_shift_worktree_info,
            )
        except ImportError as exc:
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "disk_worktree_watchdog",
                "invoked": 0,
                "status": "unavailable",
                "reason": f"import_error:{exc}",
                "dry_run": dry_run,
            }
        try:
            active_shift_paths, _active_branches = collect_active_shift_worktree_info(
                self.repo_dir,
                shifts_dir=self.shifts_dir,
            )
            protected_paths = (self.repo_dir, *sorted(active_shift_paths))
            watchdog = DiskWorktreeWatchdog(
                self.repo_dir,
                active_worktree_paths=protected_paths,
                shifts_dir=self.shifts_dir,
            )
            sweep_receipt = watchdog.sweep(dry_run=dry_run)
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "disk_worktree_watchdog",
                "invoked": 1,
                "dry_run": dry_run,
                "status": "ok" if not sweep_receipt.errors else "degraded",
                "disk_status": sweep_receipt.disk.status,
                "free_gb": sweep_receipt.disk.free_gb,
                "reclaimed_count": sweep_receipt.reclaimed_count,
                "receipt": sweep_receipt.to_dict(),
            }
        except Exception as exc:  # noqa: BLE001 - fail-open subsystem boundary
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "disk_worktree_watchdog",
                "invoked": 1,
                "dry_run": dry_run,
                "status": "degraded",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _run_restart_reviver(self, *, dry_run: bool) -> dict[str, Any]:
        try:
            from fractalpus.autopilot.restart_reviver import RestartReviver
        except ImportError as exc:
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "restart_reviver",
                "invoked": 0,
                "status": "unavailable",
                "reason": f"import_error:{exc}",
                "dry_run": dry_run,
            }
        try:
            reviver = RestartReviver(self.repo_dir / ".ops")
            revival_receipt = reviver.revive(
                shifts_dir=self.shifts_dir,
                dry_run=dry_run,
            )
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "restart_reviver",
                "invoked": 1,
                "dry_run": dry_run,
                "status": "ok" if not revival_receipt.errors else "degraded",
                "scanned_shifts": revival_receipt.scanned_shifts,
                "revived_count": len(revival_receipt.revived_slots),
                "retired_count": len(revival_receipt.retired_slots),
                "pending_inbox": revival_receipt.inbox_delivery.pending_remaining,
                "receipt": revival_receipt.to_dict(),
            }
        except Exception as exc:  # noqa: BLE001 - fail-open subsystem boundary
            return {
                "schema_version": "DecisionEffectV1",
                "organ": "restart_reviver",
                "invoked": 1,
                "dry_run": dry_run,
                "status": "degraded",
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _wrap_discovered_subsystem(
        self,
        name: str,
        run_fn: Callable[[Path, Mapping[str, Any]], Any],
    ) -> Callable[..., dict[str, Any]]:
        def _handler(*, dry_run: bool) -> dict[str, Any]:
            context: dict[str, Any] = {
                "dry_run": dry_run,
                "repo_dir": str(self.repo_dir),
                "shifts_dir": str(self.shifts_dir),
                "subsystem": name,
            }
            state = getattr(_CURRENT_IN_FLIGHT_STATE, "state", None)
            if name == "release_train" and not context.get("force"):
                try:
                    from fractalpus.autopilot.subsystems.release_train import (
                        load_release_train_config,
                    )

                    rt_cfg = load_release_train_config(self.repo_dir)
                    if not rt_cfg.get("_config_error") and not rt_cfg.get("enabled"):
                        res = run_fn(self.repo_dir, context)
                        return res if isinstance(res, dict) else {"status": "ok", "result": res}
                except ModuleNotFoundError as exc:
                    missing = getattr(exc, "name", None) or ""
                    if (
                        missing.startswith("fractalpus.benchmarks")
                        or "fractalpus.benchmarks" in str(exc)
                    ):
                        return {
                            "ok": True,
                            "status": "skipped_optional_dependency",
                            "missing_module": missing or "fractalpus.benchmarks",
                            "error": str(exc),
                        }
                    raise
            if (
                name in SUBPROCESS_ISOLATED_SUBSYSTEMS
                and not dry_run
                and isinstance(state, dict)
            ):
                return self._run_killable_subprocess(
                    [
                        _resolve_windowless_executable(sys.executable),
                        "-c",
                        _ISOLATED_SUBSYSTEM_WORKER_CODE,
                        run_fn.__module__,
                        run_fn.__name__,
                        str(self.repo_dir),
                        json.dumps(context),
                    ],
                    cwd=self.repo_dir,
                )
            try:
                res = run_fn(self.repo_dir, context)
            except ModuleNotFoundError as exc:
                missing = getattr(exc, "name", None) or ""
                if name == "release_train" and (
                    missing.startswith("fractalpus.benchmarks")
                    or "fractalpus.benchmarks" in str(exc)
                ):
                    return {
                        "ok": True,
                        "status": "skipped_optional_dependency",
                        "missing_module": missing or "fractalpus.benchmarks",
                        "error": str(exc),
                    }
                raise
            out = res if isinstance(res, dict) else {"status": "ok", "result": res}
            if name == "smartscript_crystallizer" and callable(fast_smartscript_crystallizer_prefilter):
                try:
                    raw_candidates = out.get("candidates")
                    candidates = (
                        [c for c in raw_candidates if isinstance(c, dict)]
                        if isinstance(raw_candidates, list)
                        else []
                    )
                    out["fast_tick"] = fast_smartscript_crystallizer_prefilter(
                        candidates=candidates
                    )
                except Exception as exc:  # noqa: BLE001 - fail-open fast-tick telemetry
                    logging.getLogger(__name__).debug(
                        "fast_smartscript_crystallizer_prefilter skipped: %s", exc
                    )
            return out

        return _handler

    def _run_tick_organ_wiring(self, *, dry_run: bool) -> dict[str, Any]:
        if dry_run:
            return {"dry_run": True, "status": "dry_run_fast_path"}
        live_enabled = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
        wiring_kwargs: dict[str, Any] = {}
        if live_enabled:
            def _live_s2_executor(workload: str, prompt: str, **_kw: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "workload": workload,
                    "mode": "live",
                    "prompt_chars": len(prompt),
                }

            wiring_kwargs["live"] = True
            wiring_kwargs["executor"] = _live_s2_executor
        try:
            receipt = run_autopilot_tick_wiring(self.repo_dir, **wiring_kwargs)
        except Exception as exc:  # noqa: BLE001 — fail-open: never crash daemon
            return {"status": "degraded", "error": f"{type(exc).__name__}: {exc}"}

        fleet_convergence: dict[str, Any] = {}
        try:
            fleet_convergence = verify_fleet_convergence(
                repos=[self.repo_dir],
                skip_cli_probe=True,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open: never crash daemon
            fleet_convergence = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        s2_phase = (
            receipt.get("s2_floor_arbitrage")
            if isinstance(receipt.get("s2_floor_arbitrage"), Mapping)
            else {}
        )
        dispatches = s2_phase.get("dispatches")
        if isinstance(dispatches, list) and dispatches:
            provenance = (
                "live_execution"
                if receipt.get("execution_mode") == "live"
                else "dry_run"
            )
            ledger_path = self.repo_dir / ".ops" / "capability_ledger.jsonl"
            try:
                ledger_path.parent.mkdir(parents=True, exist_ok=True)
                event = {
                    "organ": "s2_deepseek_floor",
                    "provenance": provenance,
                    "ts_utc": _utc_iso(),
                    "dispatch_count": len(dispatches),
                    "execution_mode": receipt.get("execution_mode"),
                }
                with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
            except OSError:
                pass

        heal_phase = (
            receipt.get("smartscript_auto_heal")
            if isinstance(receipt.get("smartscript_auto_heal"), Mapping)
            else {}
        )
        detected_raw = heal_phase.get("detected_skills")
        detected_skills = {str(s) for s in detected_raw} if isinstance(detected_raw, list) else set()
        outcomes_raw = heal_phase.get("outcomes")
        healed_skills: set[str] = set()
        if isinstance(outcomes_raw, list):
            for o in outcomes_raw:
                if isinstance(o, Mapping) and o.get("healed") and o.get("skill"):
                    healed_skills.add(str(o["skill"]))

        smartscripts_dir = self.repo_dir / ".ops" / "smartscripts"
        refreshed_health: list[str] = []
        if smartscripts_dir.is_dir():
            for child in sorted(smartscripts_dir.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                health_path = child / "health.json"
                needs_write = False
                if not health_path.is_file():
                    needs_write = True
                else:
                    try:
                        existing = json.loads(health_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        needs_write = True
                    else:
                        if not isinstance(existing, Mapping):
                            needs_write = True
                        else:
                            st = str(existing.get("status") or "").strip().lower()
                            hl = str(existing.get("health") or "").strip().lower()
                            if st in ("", "unknown") and hl in ("", "unknown"):
                                needs_write = True
                if needs_write:
                    skill_status = (
                        "degraded"
                        if child.name in detected_skills and child.name not in healed_skills
                        else "healthy"
                    )
                    try:
                        _atomic_write_json(
                            health_path,
                            {
                                "skill": child.name,
                                "status": skill_status,
                                "health": skill_status,
                                "updated_utc": _utc_iso(),
                                "source": "tick_organ_wiring",
                            },
                        )
                        refreshed_health.append(child.name)
                    except OSError:
                        pass

        return {
            "status": "ok" if receipt.get("ok") else "degraded",
            "execution_mode": receipt.get("execution_mode"),
            "verification_tier": receipt.get("verification_tier"),
            "s2_dispatch_count": len(dispatches) if isinstance(dispatches, list) else 0,
            "smartscript_health_refreshed": refreshed_health,
            "fleet_convergence_ok": bool(fleet_convergence.get("ok")),
            "fleet_drifted_count": int(fleet_convergence.get("drifted_count", 0) or 0),
            "receipt_path": receipt.get("receipt_path"),
        }

    def _subsystem_handlers(self) -> dict[str, Callable[..., dict[str, Any]]]:
        handlers: dict[str, Callable[..., dict[str, Any]]] = {
            "merge_train": self._run_merge_train,
            "heartbeat": self._run_heartbeat,
            "ci_triage": self._run_ci_triage,
            "orphan_reaper": self._run_orphan_reaper,
            "stigmergic_reaper": self._run_stigmergic_reaper,
            "cerebellum": self._run_cerebellum,
            "local_self_upgrade": self._run_local_self_upgrade,
            "smartscript_canary": self._run_smartscript_canary,
            "reopen_radar": self._run_reopen_radar,
            "blind_witness": self._run_blind_witness,
            "faculty_formation": self._run_faculty_formation,
            "immortality": self._run_immortality,
            "disk_worktree_watchdog": self._run_disk_worktree_watchdog,
            "restart_reviver": self._run_restart_reviver,
            "tick_organ_wiring": self._run_tick_organ_wiring,
            "constitution_evolve": self._wrap_discovered_subsystem(
                "constitution_evolve", run_constitution_evolve_tick
            ),
            "doctrine_capture": self._wrap_discovered_subsystem(
                "doctrine_capture", run_doctrine_capture_tick
            ),
            "rsi_living": self._wrap_discovered_subsystem(
                "rsi_living", run_rsi_living_tick
            ),
        }
        for name, spec in self._discovered_subsystems.items():
            if name not in handlers:
                handlers[name] = self._wrap_discovered_subsystem(name, spec["run"])
        return handlers

    def _timeout_for_subsystem(self, name: str) -> float:
        return self.subsystem_timeouts.get(name, self.subsystem_timeout_seconds)

    def _lease_ttl_for_subsystem(self, name: str) -> float:
        if name in self.subsystem_lease_ttls:
            return self.subsystem_lease_ttls[name]
        if self.subsystem_lease_ttl_seconds is not None:
            return self.subsystem_lease_ttl_seconds
        timeout_s = self._timeout_for_subsystem(name)
        return max(timeout_s * DEFAULT_SUBSYSTEM_LEASE_MULTIPLIER, timeout_s + 0.05)

    def _evict_if_expired_locked(
        self,
        name: str,
        existing: dict[str, Any],
        *,
        now_mono: float,
        now_ts: float,
    ) -> bool:
        """Evict a stalled in-flight worker entry once its monotonic lease TTL expires.

        Caller MUST hold ``self._in_flight_lock``.
        """
        lease_expires_mono = float(existing.get("lease_expires_mono", float("inf")))
        if now_mono < lease_expires_mono:
            return False
        t0_mono = float(existing.get("t0_mono", now_mono))
        elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
        lease_ttl_s = round(float(existing.get("lease_ttl_s", 0.0)), 3)
        proc = existing.get("process")
        terminated_pid: int | None = None
        if proc is not None:
            _terminate_process_tree(proc)
            poll_fn = getattr(proc, "poll", None)
            if callable(poll_fn) and poll_fn() is None:
                # Retain lease ownership until child death is confirmed.
                return False
            pid_val = getattr(proc, "pid", None)
            if isinstance(pid_val, int):
                terminated_pid = pid_val
        else:
            thread = existing.get("thread")
            if isinstance(thread, threading.Thread) and thread.is_alive():
                # Signal cooperative cancellation, then proceed to evict the expired lease
                # so the subsystem cannot stay stuck forever in previous_execution_still_running.
                cancel_evt = existing.get("cancel_event")
                if isinstance(cancel_evt, threading.Event):
                    cancel_evt.set()
        existing["evicted"] = True
        cancel_evt = existing.get("cancel_event")
        if isinstance(cancel_evt, threading.Event):
            cancel_evt.set()
        if self._in_flight.get(name) is existing:
            self._in_flight.pop(name, None)
        if self._async_pending.get(name) is existing:
            self._async_pending.pop(name, None)
        evict_count = self._evicted_lease_count.get(name, 0) + 1
        self._evicted_lease_count[name] = evict_count
        eviction_rec: dict[str, Any] = {
            "evicted_utc": _utc_iso(now_ts),
            "lease_ttl_s": lease_ttl_s,
            "elapsed_s": elapsed_s,
            "evicted_count": evict_count,
        }
        if terminated_pid is not None:
            eviction_rec["terminated_pid"] = terminated_pid
        self._last_eviction[name] = eviction_rec
        logging.getLogger(__name__).warning(
            "Evicted expired in-flight lease for subsystem=%s elapsed=%.3fs ttl=%.3fs count=%d",
            name,
            elapsed_s,
            lease_ttl_s,
            evict_count,
        )
        return True

    def _terminate_all_in_flight_processes(self) -> None:
        """Mark all in-flight leases evicted and terminate any live child subprocesses on shutdown."""
        with self._in_flight_lock:
            items = list(self._in_flight.values())
            for existing in items:
                existing["evicted"] = True
                cancel_evt = existing.get("cancel_event")
                if isinstance(cancel_evt, threading.Event):
                    cancel_evt.set()
        for existing in items:
            proc = existing.get("process")
            if proc is not None:
                _terminate_process_tree(proc)
        self._close_job_guard()

    def evict_expired_in_flight(self, name: str | None = None) -> list[str]:
        """Evict expired monotonic in-flight leases and return evicted subsystem names."""
        now_mono = time.monotonic()
        now_ts = self._clock()
        evicted: list[str] = []
        cooperative_joins: list[tuple[str, dict[str, Any], threading.Thread]] = []
        with self._in_flight_lock:
            keys = [name] if name is not None else list(self._in_flight.keys())
            for key in keys:
                if key is None:
                    continue
                existing = self._in_flight.get(key)
                if existing is None:
                    continue
                thread = existing.get("thread")
                proc = existing.get("process")
                thread_alive = isinstance(thread, threading.Thread) and thread.is_alive()
                proc_alive = proc is not None and callable(getattr(proc, "poll", None)) and proc.poll() is None
                if not thread_alive and not proc_alive:
                    self._in_flight.pop(key, None)
                    continue
                if self._evict_if_expired_locked(key, existing, now_mono=now_mono, now_ts=now_ts):
                    evicted.append(key)
                elif (
                    proc is None
                    and isinstance(thread, threading.Thread)
                    and thread.is_alive()
                    and now_mono >= float(existing.get("lease_expires_mono", float("inf")))
                ):
                    cooperative_joins.append((key, existing, thread))

        for key, existing, thread in cooperative_joins:
            thread.join(timeout=0.05)
            if not thread.is_alive():
                with self._in_flight_lock:
                    if self._in_flight.get(key) is existing and self._evict_if_expired_locked(
                        key, existing, now_mono=time.monotonic(), now_ts=self._clock()
                    ):
                        evicted.append(key)
        return evicted

    def lease_health(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of active in-flight leases and eviction counters."""
        now_mono = time.monotonic()
        with self._in_flight_lock:
            active_leases: dict[str, dict[str, Any]] = {}
            for name, state in self._in_flight.items():
                t0_mono = float(state.get("t0_mono", now_mono))
                lease_ttl_s = float(state.get("lease_ttl_s", self._lease_ttl_for_subsystem(name)))
                lease_elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
                lease_remaining_s = round(max(0.0, lease_ttl_s - lease_elapsed_s), 3)
                expired = now_mono >= float(state.get("lease_expires_mono", float("inf")))
                active_leases[name] = {
                    "lease_ttl_s": round(lease_ttl_s, 3),
                    "lease_elapsed_s": lease_elapsed_s,
                    "lease_remaining_s": lease_remaining_s,
                    "expired": expired,
                    "has_process": state.get("process") is not None,
                    "evicted": bool(state.get("evicted", False)),
                }
            evicted_counts = dict(self._evicted_lease_count)
            last_evictions = {k: dict(v) for k, v in self._last_eviction.items()}
        return {
            "active_leases": active_leases,
            "evicted_counts": evicted_counts,
            "last_evictions": last_evictions,
            "total_evicted": sum(evicted_counts.values()),
        }

    def _check_stalled_in_flight(self, name: str, now_ts: float) -> SubsystemReceipt | None:
        cadence = self.cadences[name]
        now_mono = time.monotonic()
        cooperative_thread: threading.Thread | None = None
        cooperative_existing: dict[str, Any] | None = None
        with self._in_flight_lock:
            existing = self._in_flight.get(name)
            if existing is None:
                return None
            thread: threading.Thread = existing["thread"]
            if thread.is_alive():
                if self._evict_if_expired_locked(name, existing, now_mono=now_mono, now_ts=now_ts):
                    return None
                if (
                    existing.get("process") is None
                    and now_mono >= float(existing.get("lease_expires_mono", float("inf")))
                ):
                    cooperative_thread = thread
                    cooperative_existing = existing
            else:
                self._in_flight.pop(name, None)
                return None

        if cooperative_thread is not None and cooperative_existing is not None:
            cooperative_thread.join(timeout=0.05)
            with self._in_flight_lock:
                cur = self._in_flight.get(name)
                if cur is None:
                    return None
                if not cooperative_thread.is_alive():
                    if cur is cooperative_existing:
                        self._evict_if_expired_locked(
                            name, cooperative_existing, now_mono=time.monotonic(), now_ts=now_ts
                        )
                    return None

        with self._in_flight_lock:
            existing = self._in_flight.get(name)
            if existing is None:
                return None
            thread = existing["thread"]
            if not thread.is_alive():
                self._in_flight.pop(name, None)
                return None
            t0_mono = float(existing.get("t0_mono", now_mono))
            lease_ttl_s = float(existing.get("lease_ttl_s", self._lease_ttl_for_subsystem(name)))
            check_mono = time.monotonic()
            lease_elapsed_s = round(max(0.0, check_mono - t0_mono), 3)
            lease_remaining_s = round(max(0.0, lease_ttl_s - lease_elapsed_s), 3)
            lease_expired = (
                check_mono >= float(existing.get("lease_expires_mono", float("inf")))
                or lease_elapsed_s >= lease_ttl_s
            )
            return SubsystemReceipt(
                name=name,
                ok=not lease_expired,
                status="in_flight_timeout" if lease_expired else "running_async",
                ran_utc=_utc_iso(now_ts),
                duration_ms=0.0,
                cadence_sec=cadence,
                summary={
                    "reason": "previous_execution_still_running",
                    "lease_ttl_s": round(lease_ttl_s, 3),
                    "lease_elapsed_s": lease_elapsed_s,
                    "lease_remaining_s": lease_remaining_s,
                    "evicted": False,
                    "evicted_count": self._evicted_lease_count.get(name, 0),
                },
                error="previous_execution_still_running" if lease_expired else None,
            )

    def _start_isolated_subsystem(
        self,
        name: str,
        handler: Callable[..., dict[str, Any]],
        *,
        dry_run: bool,
        now_ts: float,
    ) -> dict[str, Any] | SubsystemReceipt:
        cadence = self.cadences[name]
        now_mono = time.monotonic()
        lease_ttl_s = self._lease_ttl_for_subsystem(name)
        with self._in_flight_lock:
            existing = self._in_flight.get(name)
            if existing is not None:
                thread: threading.Thread = existing["thread"]
                if thread.is_alive():
                    if not self._evict_if_expired_locked(name, existing, now_mono=now_mono, now_ts=now_ts):
                        t0_mono = float(existing.get("t0_mono", now_mono))
                        existing_ttl = float(existing.get("lease_ttl_s", lease_ttl_s))
                        lease_elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
                        lease_remaining_s = round(max(0.0, existing_ttl - lease_elapsed_s), 3)
                        lease_expired = (
                            now_mono >= float(existing.get("lease_expires_mono", float("inf")))
                            or lease_elapsed_s >= existing_ttl
                        )
                        return SubsystemReceipt(
                            name=name,
                            ok=not lease_expired,
                            status="in_flight_timeout" if lease_expired else "running_async",
                            ran_utc=_utc_iso(now_ts),
                            duration_ms=0.0,
                            cadence_sec=cadence,
                            summary={
                                "reason": "previous_execution_still_running",
                                "lease_ttl_s": round(existing_ttl, 3),
                                "lease_elapsed_s": lease_elapsed_s,
                                "lease_remaining_s": lease_remaining_s,
                                "evicted": False,
                                "evicted_count": self._evicted_lease_count.get(name, 0),
                            },
                            error="previous_execution_still_running" if lease_expired else None,
                        )
                else:
                    self._in_flight.pop(name, None)

            done_evt = threading.Event()
            cancel_evt = threading.Event()
            state: dict[str, Any] = {
                "name": name,
                "cadence": cadence,
                "now_ts": now_ts,
                "t0": time.perf_counter(),
                "t0_mono": now_mono,
                "lease_ttl_s": lease_ttl_s,
                "lease_expires_mono": now_mono + lease_ttl_s,
                "cancel_event": cancel_evt,
                "evicted": False,
                "finished_at": None,
                "done": done_evt,
                "summary": None,
                "error": None,
            }

            def _worker() -> None:
                _CURRENT_IN_FLIGHT_STATE.state = state
                try:
                    state["summary"] = handler(dry_run=dry_run)
                except Exception as exc:  # noqa: BLE001 - isolate subsystem worker failure
                    state["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    _CURRENT_IN_FLIGHT_STATE.state = None
                    finished_at = time.perf_counter()
                    state["finished_at"] = finished_at
                    state["elapsed_ms"] = round((finished_at - state["t0"]) * 1000.0, 2)
                    done_evt.set()
                    with self._in_flight_lock:
                        if self._in_flight.get(name) is state:
                            self._in_flight.pop(name, None)

            worker_thread = threading.Thread(
                target=_worker,
                name=f"autopilot-{name}",
                daemon=True,
            )
            state["thread"] = worker_thread
            self._in_flight[name] = state
            worker_thread.start()
            return state

    def _finalize_isolated_subsystem(
        self,
        state: dict[str, Any],
        *,
        dry_run: bool,
        timeout_s: float,
    ) -> SubsystemReceipt:
        name = str(state["name"])
        cadence = float(state["cadence"])
        now_ts = float(state["now_ts"])
        t0 = float(state["t0"])
        done_evt: threading.Event = state["done"]
        remaining = max(0.0, timeout_s - (time.perf_counter() - t0))
        finished = done_evt.wait(timeout=remaining)
        self._last_run_ts[name] = now_ts
        finished_at = state.get("finished_at")
        elapsed_s = (
            (float(finished_at) - t0)
            if isinstance(finished_at, (int, float))
            else (time.perf_counter() - t0)
        )
        if not finished or elapsed_s > timeout_s:
            elapsed_ms = round(elapsed_s * 1000.0, 2)
            receipt = SubsystemReceipt(
                name=name,
                ok=False,
                status="timeout",
                ran_utc=_utc_iso(now_ts),
                duration_ms=elapsed_ms,
                cadence_sec=cadence,
                summary={
                    "timeout_seconds": timeout_s,
                    "lease_ttl_s": round(float(state.get("lease_ttl_s", self._lease_ttl_for_subsystem(name))), 3),
                    "evicted_count": self._evicted_lease_count.get(name, 0),
                    "isolated_worker": True,
                },
                error=f"subsystem_timeout:{timeout_s}s",
            )
            if not state.get("evicted"):
                self._last_receipts[name] = receipt.to_dict()
            return receipt

        elapsed_ms = float(state.get("elapsed_ms", 0.0))
        err = state.get("error")
        if err is not None:
            receipt = SubsystemReceipt(
                name=name,
                ok=False,
                status="error",
                ran_utc=_utc_iso(now_ts),
                duration_ms=elapsed_ms,
                cadence_sec=cadence,
                summary={},
                error=str(err),
            )
            if not state.get("evicted"):
                self._last_receipts[name] = receipt.to_dict()
            return receipt

        summary = state.get("summary")
        summary_dict = dict(summary) if isinstance(summary, dict) else {"result": summary}
        evicted_count = self._evicted_lease_count.get(name, 0)
        if evicted_count > 0:
            summary_dict.setdefault("recovered_after_lease_evictions", evicted_count)
        summary_status = str(summary_dict.get("status") or "").strip().lower()
        if summary_dict.get("ok") is False or summary_status in {"degraded", "error", "failed"}:
            err_msg = str(
                summary_dict.get("error")
                or summary_dict.get("skip_reason")
                or (f"subsystem_reported_{summary_status}" if summary_status else "subsystem_reported_failure")
            )
            receipt = SubsystemReceipt(
                name=name,
                ok=False,
                status=summary_status or "error",
                ran_utc=_utc_iso(now_ts),
                duration_ms=elapsed_ms,
                cadence_sec=cadence,
                summary=summary_dict,
                error=err_msg,
            )
            if not state.get("evicted"):
                self._last_receipts[name] = receipt.to_dict()
            return receipt
        if name == "merge_train" and summary_dict.get("merged_prs"):
            self._last_merge_seen_ts = now_ts
        receipt = SubsystemReceipt(
            name=name,
            ok=True,
            status="dry_run" if dry_run else "ok",
            ran_utc=_utc_iso(now_ts),
            duration_ms=elapsed_ms,
            cadence_sec=cadence,
            summary=summary_dict,
            error=None,
        )
        if not state.get("evicted"):
            self._last_receipts[name] = receipt.to_dict()
        return receipt

    def _dispatch_subsystem(
        self,
        name: str,
        *,
        dry_run: bool,
        now_ts: float,
        force: bool,
    ) -> SubsystemReceipt:
        stalled = self._check_stalled_in_flight(name, now_ts)
        if stalled is not None:
            self._last_receipts[name] = stalled.to_dict()
            return stalled
        cadence = self.cadences[name]
        last_ts = self._last_run_ts.get(name)
        if not force and last_ts is not None and (now_ts - last_ts) < cadence:
            prev = self._last_receipts.get(name)
            return SubsystemReceipt(
                name=name,
                ok=True,
                status="skipped",
                ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else _utc_iso(now_ts),
                duration_ms=0.0,
                cadence_sec=cadence,
                summary={"reason": "cadence_not_elapsed"},
                error=None,
            )

        handler = self._subsystem_handlers()[name]
        started = self._start_isolated_subsystem(name, handler, dry_run=dry_run, now_ts=now_ts)
        if isinstance(started, SubsystemReceipt):
            self._last_receipts[name] = started.to_dict()
            return started
        return self._finalize_isolated_subsystem(
            started, dry_run=dry_run, timeout_s=self._timeout_for_subsystem(name)
        )

    def _dispatch_async_subsystem(
        self,
        name: str,
        handler: Callable[..., dict[str, Any]],
        *,
        dry_run: bool,
        now_ts: float,
        now_iso: str,
        force: bool,
    ) -> SubsystemReceipt:
        """Run a slow subsystem out-of-band so it never blocks the main tick loop."""
        cadence = self.cadences[name]
        timeout_s = self._timeout_for_subsystem(name)
        now_mono = time.monotonic()

        # 1. Check if a previously started async execution has already finished or is still running.
        pending = self._async_pending.get(name)
        if pending is not None:
            done_evt: threading.Event = pending["done"]
            if done_evt.is_set():
                self._async_pending.pop(name, None)
                return self._finalize_isolated_subsystem(
                    pending,
                    dry_run=dry_run,
                    timeout_s=timeout_s,
                )
            with self._in_flight_lock:
                evicted = self._evict_if_expired_locked(
                    name, pending, now_mono=now_mono, now_ts=now_ts
                )
            if evicted:
                self._async_pending.pop(name, None)
            else:
                t0_mono = float(pending.get("t0_mono", now_mono))
                lease_ttl_s = float(pending.get("lease_ttl_s", self._lease_ttl_for_subsystem(name)))
                lease_elapsed_s = round(max(0.0, now_mono - t0_mono), 3)
                lease_remaining_s = round(max(0.0, lease_ttl_s - lease_elapsed_s), 3)
                lease_expired = (
                    now_mono >= float(pending.get("lease_expires_mono", float("inf")))
                    or lease_elapsed_s >= lease_ttl_s
                )
                receipt = SubsystemReceipt(
                    name=name,
                    ok=not lease_expired,
                    status="in_flight_timeout" if lease_expired else "running_async",
                    ran_utc=now_iso,
                    duration_ms=0.0,
                    cadence_sec=cadence,
                    summary={
                        "async_background": True,
                        "lease_ttl_s": round(lease_ttl_s, 3),
                        "lease_elapsed_s": lease_elapsed_s,
                        "lease_remaining_s": lease_remaining_s,
                        "evicted": False,
                        "evicted_count": self._evicted_lease_count.get(name, 0),
                    },
                    error="previous_execution_still_running" if lease_expired else None,
                )
                self._last_receipts[name] = receipt.to_dict()
                return receipt

        # 2. Respect cadence when not forced.
        last_ts = self._last_run_ts.get(name)
        if not force and last_ts is not None and (now_ts - last_ts) < cadence:
            prev = self._last_receipts.get(name)
            return SubsystemReceipt(
                name=name,
                ok=True,
                status="skipped",
                ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else now_iso,
                duration_ms=0.0,
                cadence_sec=cadence,
                summary={"reason": "cadence_not_elapsed"},
                error=None,
            )

        # 3. Start isolated worker and wait only a brief grace window so fast no-ops finish inline.
        started = self._start_isolated_subsystem(name, handler, dry_run=dry_run, now_ts=now_ts)
        if isinstance(started, SubsystemReceipt):
            self._last_receipts[name] = started.to_dict()
            return started

        started_done: threading.Event = started["done"]
        if self._async_grace_seconds > 0.0:
            started_done.wait(timeout=self._async_grace_seconds)
        if started_done.is_set():
            return self._finalize_isolated_subsystem(
                started,
                dry_run=dry_run,
                timeout_s=timeout_s,
            )

        self._last_run_ts[name] = now_ts
        self._async_pending[name] = started
        receipt = SubsystemReceipt(
            name=name,
            ok=True,
            status="running_async",
            ran_utc=now_iso,
            duration_ms=round((time.perf_counter() - float(started["t0"])) * 1000.0, 2),
            cadence_sec=cadence,
            summary={
                "async_background": True,
                "started_async": True,
                "lease_ttl_s": round(float(started.get("lease_ttl_s", self._lease_ttl_for_subsystem(name))), 3),
                "evicted_count": self._evicted_lease_count.get(name, 0),
            },
            error=None,
        )
        self._last_receipts[name] = receipt.to_dict()
        return receipt

    # ------------------------------------------------------------------
    # Lifecycle methods: tick, run_forever, start, stop, status
    # ------------------------------------------------------------------
    def _write_status(self, payload: dict[str, Any]) -> None:
        _atomic_write_json(self.status_path, payload)

    def _load_live_autopilot_config(self) -> dict[str, Any]:
        """Hot-reload ``.ops/fractalpus.json`` per tick using (mtime_ns, size) cache; fail-open to ``{}``."""
        cfg_path = self.repo_dir / ".ops" / "fractalpus.json"
        try:
            st = cfg_path.stat()
        except OSError:
            self._live_cfg_cache_sig = None
            self._live_cfg_cache_data = {}
            return {}
        sig = (st.st_mtime_ns, st.st_size)
        if self._live_cfg_cache_sig == sig:
            return self._live_cfg_cache_data
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            data = raw if isinstance(raw, dict) else {}
        except (OSError, ValueError, TypeError):
            data = {}
        self._live_cfg_cache_sig = sig
        self._live_cfg_cache_data = data
        return data

    def _is_subsystem_disabled_by_config(
        self,
        name: str,
        live_cfg: Mapping[str, Any],
    ) -> tuple[bool, str]:
        """Return ``(disabled, reason)`` from live ``.ops/fractalpus.json`` flags."""
        if not isinstance(live_cfg, Mapping) or not live_cfg:
            return False, ""
        autopilot_cfg = live_cfg.get("autopilot")
        auto_upgrade_cfg = live_cfg.get("auto_upgrade")
        if name == "ci_triage" and isinstance(autopilot_cfg, Mapping):
            if autopilot_cfg.get("ci_triage_v2") is False:
                return True, "autopilot.ci_triage_v2=false"
            if autopilot_cfg.get("ci_triage") is False:
                return True, "autopilot.ci_triage=false"
        if name == "downstream_auto_upgrade":
            if isinstance(auto_upgrade_cfg, Mapping) and auto_upgrade_cfg.get("enabled") is False:
                return True, "auto_upgrade.enabled=false"
            if isinstance(autopilot_cfg, Mapping) and autopilot_cfg.get("downstream_auto_upgrade") is False:
                return True, "autopilot.downstream_auto_upgrade=false"
        if isinstance(autopilot_cfg, Mapping):
            if autopilot_cfg.get(name) is False:
                return True, f"autopilot.{name}=false"
            subsystems_map = autopilot_cfg.get("subsystems")
            if isinstance(subsystems_map, Mapping) and subsystems_map.get(name) is False:
                return True, f"autopilot.subsystems.{name}=false"
        return False, ""

    def tick(self, *, dry_run: bool = False, force_all: bool = True) -> dict[str, Any]:
        """Run one coordinated non-blocking pass across active subsystems and persist heartbeat."""
        t0 = time.perf_counter()
        now_ts = self._clock()
        now_iso = _utc_iso(now_ts)
        self._tick_count += 1
        self.evict_expired_in_flight()
        if not dry_run:
            self._schedule_hook_watchdog(now_ts)

        live_cfg = self._load_live_autopilot_config()
        backpressure = self.evaluate_backpressure()
        current_fp = _compute_repo_activity_fingerprint(self.repo_dir, self.shifts_dir)
        active_shift_cards = _count_active_shift_cards(self.shifts_dir)
        idle_short_circuit = False
        if (
            not dry_run
            and not force_all
            and self._tick_count > 1
            and active_shift_cards == 0
            and self._last_idle_fingerprint is not None
            and current_fp == self._last_idle_fingerprint
        ):
            idle_short_circuit = True
            self._last_idle_backoff_sec = min(
                self.idle_backoff_ceiling_sec,
                self.interval_seconds * (2 ** min(self._idle_streak, 10)),
            )
            self._idle_streak += 1
        else:
            self._idle_streak = 0
            self._last_idle_backoff_sec = self.interval_seconds
            self._last_idle_fingerprint = current_fp
        backpressure["idle_streak"] = self._idle_streak
        backpressure["idle_backoff_sec"] = round(float(self._last_idle_backoff_sec), 3)
        subsystems_out: dict[str, dict[str, Any]] = {}
        errors: list[str] = []

        handlers = self._subsystem_handlers()
        pending_states: list[tuple[str, dict[str, Any]]] = []
        immediate_receipts: dict[str, SubsystemReceipt] = {}

        if idle_short_circuit:
            for name in self.active_subsystems:
                prev = self._last_receipts.get(name)
                immediate_receipts[name] = SubsystemReceipt(
                    name=name,
                    ok=True,
                    status="skipped",
                    ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else now_iso,
                    duration_ms=0.0,
                    cadence_sec=self.cadences[name],
                    summary={
                        "reason": "idle_repo_unchanged",
                        "idle_streak": self._idle_streak,
                        "idle_backoff_sec": round(float(self._last_idle_backoff_sec), 3),
                    },
                    error=None,
                )
        else:
            for name in self.active_subsystems:
                disabled, disable_reason = self._is_subsystem_disabled_by_config(name, live_cfg)
                if disabled:
                    disabled_receipt = SubsystemReceipt(
                        name=name,
                        ok=True,
                        status="disabled_by_config",
                        ran_utc=now_iso,
                        duration_ms=0.0,
                        cadence_sec=self.cadences[name],
                        summary={"reason": disable_reason, "hot_reloaded": True},
                        error=None,
                    )
                    self._last_receipts[name] = disabled_receipt.to_dict()
                    immediate_receipts[name] = disabled_receipt
                    continue
                if name in self.async_subsystems and not dry_run:
                    async_receipt = self._dispatch_async_subsystem(
                        name,
                        handlers[name],
                        dry_run=dry_run,
                        now_ts=now_ts,
                        now_iso=now_iso,
                        force=force_all,
                    )
                    immediate_receipts[name] = async_receipt
                    continue
                stalled = self._check_stalled_in_flight(name, now_ts)
                if stalled is not None:
                    self._last_receipts[name] = stalled.to_dict()
                    immediate_receipts[name] = stalled
                    continue
                cadence = self.cadences[name]
                last_ts = self._last_run_ts.get(name)
                if not force_all and last_ts is not None and (now_ts - last_ts) < cadence:
                    prev = self._last_receipts.get(name)
                    immediate_receipts[name] = SubsystemReceipt(
                        name=name,
                        ok=True,
                        status="skipped",
                        ran_utc=str(prev.get("ran_utc")) if isinstance(prev, dict) else now_iso,
                        duration_ms=0.0,
                        cadence_sec=cadence,
                        summary={"reason": "cadence_not_elapsed"},
                        error=None,
                    )
                    continue
                started = self._start_isolated_subsystem(
                    name, handlers[name], dry_run=dry_run, now_ts=now_ts
                )
                if isinstance(started, SubsystemReceipt):
                    self._last_receipts[name] = started.to_dict()
                    immediate_receipts[name] = started
                else:
                    pending_states.append((name, started))

        # Collect isolated worker results ordered by ascending deadline so tight budgets fail promptly.
        for name, state in sorted(
            pending_states, key=lambda item: self._timeout_for_subsystem(item[0])
        ):
            receipt = self._finalize_isolated_subsystem(
                state,
                dry_run=dry_run,
                timeout_s=self._timeout_for_subsystem(name),
            )
            immediate_receipts[name] = receipt

        for name in self.active_subsystems:
            receipt = immediate_receipts[name]
            subsystems_out[name] = receipt.to_dict()
            if not receipt.ok and receipt.error:
                errors.append(f"{name}: {receipt.error}")

        tick_cells_receipt = run_autopilot_ticks(
            self.repo_dir,
            context={"dry_run": dry_run, "tick_count": self._tick_count, "now_ts": now_ts},
            cell_budget_sec=1.5,
            pack_budget_sec=4.5,
            last_run_ts=self._tick_cells_last_run_ts,
            now_ts=now_ts,
            force=force_all,
        )
        tick_cells_map = tick_cells_receipt.get("cells")
        if not isinstance(tick_cells_map, dict):
            tick_cells_map = {}
            tick_cells_receipt["cells"] = tick_cells_map
        if "speculative" not in tick_cells_map:
            spec_summary = run_speculative_tick(
                self.repo_dir,
                {"dry_run": dry_run, "tick_count": self._tick_count, "now_ts": now_ts},
            )
            tick_cells_map["speculative"] = {
                "cell": "speculative",
                "status": "ok",
                "elapsed_ms": 0.0,
                "summary": spec_summary,
                "error": None,
            }
        self._tick_cells_last_run_ts = dict(tick_cells_receipt.get("last_run_ts") or {})
        self._last_tick_cells = dict(tick_cells_receipt)

        status_str = "degraded" if errors else "running"
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        def _phase_ms(*names: str) -> float:
            total = 0.0
            for sub_name in names:
                rec = subsystems_out.get(sub_name)
                if isinstance(rec, Mapping):
                    raw_ms = rec.get("duration_ms")
                    if raw_ms is not None:
                        try:
                            total += float(raw_ms)
                        except (TypeError, ValueError):
                            pass
            return round(total, 2)

        phase_timings_ms: dict[str, float] = {
            "hud_ms": _phase_ms("heartbeat", "proprioception"),
            "smartscript_ms": _phase_ms("smartscript_canary", "smartscript_crystallizer"),
            "ci_ms": _phase_ms("ci_triage"),
            "release_ms": _phase_ms("release_train", "merge_train"),
        }

        result = DaemonTickResult(
            pid=os.getpid(),
            status=status_str,
            started_utc=self._started_utc,
            last_tick_utc=now_iso,
            tick_count=self._tick_count,
            dry_run=dry_run,
            duration_ms=duration_ms,
            backpressure=backpressure,
            subsystems=subsystems_out,
            last_errors=errors,
            active_subsystems=list(self.active_subsystems),
            shifts_dir=str(self.shifts_dir),
            tick_cells=tick_cells_receipt,
            phase_timings_ms=phase_timings_ms,
        )
        payload = result.to_dict()
        self._write_status(payload)
        return payload

    def _should_stop(self) -> bool:
        return self._stop_requested or self.stop_path.is_file()

    def run_forever(
        self,
        *,
        dry_run: bool = False,
        max_ticks: int | None = None,
    ) -> list[dict[str, Any]]:
        """Run the supervisor loop until SIGINT/SIGTERM, stop sentinel, or max_ticks."""
        install_daemon_silent_subprocess_guard()
        try:
            self.ack_serving_generation(resolve_git_sha=False)
        except Exception as exc:  # noqa: BLE001 - fail-open boot ack
            logging.getLogger(__name__).debug("serving generation boot ack skipped: %s", exc)
        self._stop_requested = False
        prev_handlers: dict[int, Any] = {}

        def _handle_signal(signum: int, _frame: Any) -> None:
            _ = signum
            self._stop_requested = True

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _handle_signal)
                except (ValueError, OSError):
                    pass

        ticks: list[dict[str, Any]] = []
        try:
            while not self._should_stop():
                is_first = len(ticks) == 0
                tick_res = self.tick(dry_run=dry_run, force_all=is_first)
                ticks.append(tick_res)
                if max_ticks is not None and len(ticks) >= max_ticks:
                    break
                if self._should_stop():
                    break
                bp = tick_res.get("backpressure") or {}
                sleep_sec = self.interval_seconds
                idle_backoff = float(bp.get("idle_backoff_sec", 0.0) or 0.0)
                if math.isfinite(idle_backoff) and idle_backoff > 0.0:
                    sleep_sec = max(sleep_sec, idle_backoff)
                backoff_sec = float(bp.get("backoff_sec", 0.0) or 0.0)
                if bp.get("throttled") and math.isfinite(backoff_sec) and backoff_sec > 0.0:
                    sleep_sec = max(sleep_sec, backoff_sec)
                self._sleep(sleep_sec)
        finally:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
            if self._should_stop():
                last_status = _read_json(self.status_path, {})
                if not isinstance(last_status, dict):
                    last_status = {}
                last_status["status"] = "stopped"
                last_status["pid"] = os.getpid()
                last_status.setdefault("started_utc", self._started_utc)
                last_status.setdefault("last_tick_utc", _utc_iso(self._clock()))
                last_status.setdefault("tick_count", self._tick_count)
                last_status.setdefault("backpressure", self.evaluate_backpressure())
                last_status.setdefault("subsystems", dict(self._last_receipts))
                last_status.setdefault("last_errors", [])
                last_status.setdefault("active_subsystems", list(self.active_subsystems))
                last_status.setdefault("shifts_dir", str(self.shifts_dir))
                self._write_status(last_status)
                try:
                    self.stop_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self._terminate_all_in_flight_processes()
            self.release_pid_lock()
        return ticks

    def start(
        self,
        *,
        background: bool = False,
        dry_run: bool = False,
        max_ticks: int | None = None,
    ) -> dict[str, Any]:
        """Start the autopilot daemon (idempotent if a live PID already holds the lock)."""
        if background:
            inspection = inspect_pid_lock(
                self.pid_path,
                pid_alive_fn=self._pid_alive,
                identity_fn=self._get_identity_fn(),
                expected_repo_dir=self.repo_dir,
            )
            if inspection.is_active and inspection.pid is not None:
                existing = inspection.data or {}
                return {
                    "ok": True,
                    "already_running": True,
                    "pid": int(inspection.pid),
                    "started_utc": str(existing.get("started_utc") or ""),
                    "status": "running",
                    "pid_path": str(self.pid_path),
                    "status_path": str(self.status_path),
                    "active_subsystems": list(self.active_subsystems),
                    "shifts_dir": str(self.shifts_dir),
                }

            try:
                self.stop_path.unlink(missing_ok=True)
            except OSError:
                pass

            cmd = [
                windows_pythonw_executable(sys.executable),
                "-m",
                "fractalpus",
                "autopilot",
                "start",
                "--foreground",
                "--repo",
                str(self.repo_dir),
                "--interval",
                str(self.interval_seconds),
                "--shifts-dir",
                str(self.shifts_dir),
            ]
            if self.active_subsystems != self._all_subsystem_names:
                cmd.extend(["--subsystems", ",".join(self.active_subsystems)])
            if self.force_merge_train:
                cmd.append("--force-merge-train")
            if dry_run:
                cmd.append("--dry-run")
            if max_ticks is not None:
                cmd.extend(["--max-ticks", str(max_ticks)])

            log_path = self.repo_dir / ".ops" / "autopilot_daemon.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            stderr_fh = log_path.open("a", encoding="utf-8")
            try:
                proc, spawn_telemetry = _spawn_background_daemon(
                    cmd,
                    cwd=self.repo_dir,
                    stderr_fh=stderr_fh,
                )
            finally:
                stderr_fh.close()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                lock_data = self._read_pid_lock()
                if lock_data is not None and int(lock_data["pid"]) == proc.pid:
                    break
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
            return {
                "ok": True,
                "already_running": False,
                "background": True,
                "pid": proc.pid,
                "status": "running",
                "pid_path": str(self.pid_path),
                "status_path": str(self.status_path),
                "log_path": str(log_path),
                "active_subsystems": list(self.active_subsystems),
                "shifts_dir": str(self.shifts_dir),
                **spawn_telemetry,
            }

        lock = self.acquire_pid_lock()
        if lock.already_running:
            return {
                "ok": True,
                "already_running": True,
                "pid": lock.pid,
                "started_utc": lock.started_utc,
                "status": "running",
                "pid_path": str(self.pid_path),
                "status_path": str(self.status_path),
                "active_subsystems": list(self.active_subsystems),
                "shifts_dir": str(self.shifts_dir),
            }

        try:
            self.stop_path.unlink(missing_ok=True)
        except OSError:
            pass

        ticks = self.run_forever(dry_run=dry_run, max_ticks=max_ticks)
        return {
            "ok": True,
            "already_running": False,
            "stale_recovered": lock.stale_recovered,
            "pid": lock.pid,
            "started_utc": lock.started_utc,
            "status": "stopped" if self._stop_requested else "running",
            "ticks_completed": len(ticks),
            "last_tick": ticks[-1] if ticks else None,
            "pid_path": str(self.pid_path),
            "status_path": str(self.status_path),
            "active_subsystems": list(self.active_subsystems),
            "shifts_dir": str(self.shifts_dir),
        }

    def stop(self, timeout: float = 5.0) -> dict[str, Any]:
        """Gracefully stop a running daemon, clear PID lock, and update status to stopped."""
        now_iso = _utc_iso(self._clock())
        identity_fn = self._get_identity_fn()
        inspection = inspect_pid_lock(
            self.pid_path,
            pid_alive_fn=self._pid_alive,
            identity_fn=identity_fn,
            expected_repo_dir=self.repo_dir,
        )
        stopped_pid: int | None = None
        was_running = False
        wrote_stop = False
        stale_pid_cleaned = False
        refused_reason: str | None = None

        if inspection.is_active and inspection.pid is not None:
            pid = int(inspection.pid)
            ok, reason = verify_process_ownership(
                pid,
                inspection.data or {},
                expected_repo_dir=self.repo_dir,
                identity_fn=identity_fn,
            )
            if ok:
                _atomic_write_json(
                    self.stop_path, {"requested_utc": now_iso, "requested_by": os.getpid()}
                )
                wrote_stop = True
                stopped_pid = pid
                was_running = True
                if pid != os.getpid():
                    _terminate_pid(
                        pid,
                        lock_data=inspection.data,
                        expected_repo_dir=self.repo_dir,
                        identity_fn=identity_fn,
                    )
                    deadline = time.monotonic() + max(0.0, float(timeout))
                    while time.monotonic() < deadline and self._pid_alive(pid):
                        time.sleep(0.05)
                with interprocess_file_lock(self.pid_path.with_name(f"{self.pid_path.name}.mutex")):
                    try:
                        self.pid_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            else:
                refused_reason = reason
                logging.getLogger(__name__).warning(
                    "Refusing to stop PID %d: %s (PID ownership guard)",
                    pid,
                    reason,
                )
        elif inspection.is_stale:
            with interprocess_file_lock(self.pid_path.with_name(f"{self.pid_path.name}.mutex")):
                try:
                    self.pid_path.unlink(missing_ok=True)
                    stale_pid_cleaned = True
                except OSError:
                    pass

        if refused_reason is None:
            prev_status = _read_json(self.status_path, {})
            if not isinstance(prev_status, dict):
                prev_status = {}
            updated_status = {
                "pid": stopped_pid or os.getpid(),
                "status": "stopped",
                "started_utc": prev_status.get("started_utc") or self._started_utc,
                "last_tick_utc": prev_status.get("last_tick_utc") or now_iso,
                "tick_count": int(prev_status.get("tick_count") or self._tick_count),
                "backpressure": prev_status.get("backpressure") or self.evaluate_backpressure(),
                "subsystems": prev_status.get("subsystems")
                or {name: {} for name in self.active_subsystems},
                "last_errors": list(prev_status.get("last_errors") or []),
                "active_subsystems": list(
                    prev_status.get("active_subsystems") or self.active_subsystems
                ),
                "shifts_dir": str(prev_status.get("shifts_dir") or self.shifts_dir),
            }
            self._write_status(updated_status)

        if wrote_stop and (not was_running or (stopped_pid is not None and not self._pid_alive(stopped_pid))):
            try:
                self.stop_path.unlink(missing_ok=True)
            except OSError:
                pass

        result: dict[str, Any] = {
            "ok": True,
            "status": "stopped",
            "stopped_pid": stopped_pid,
            "was_running": was_running,
            "pid_path": str(self.pid_path),
            "status_path": str(self.status_path),
        }
        if stale_pid_cleaned:
            result["stale_pid_cleaned"] = True
        if refused_reason is not None:
            result["refused_reason"] = refused_reason
        return result

    def status(self) -> dict[str, Any]:
        """Inspect live PID lock and atomic heartbeat status file."""
        inspection = inspect_pid_lock(
            self.pid_path,
            pid_alive_fn=self._pid_alive,
            identity_fn=self._get_identity_fn(),
            expected_repo_dir=self.repo_dir,
        )
        lock_data = inspection.data
        status_data = _read_json(self.status_path, {})
        if not isinstance(status_data, dict):
            status_data = {}

        lock_pid = int(inspection.pid) if inspection.is_active and inspection.pid is not None else None
        alive = bool(inspection.is_active and inspection.pid is not None)

        effective_status = str(status_data.get("status") or ("running" if alive else "stopped"))
        if (lock_pid is not None or inspection.is_stale) and not alive and effective_status == "running":
            effective_status = "stopped"

        persisted_subsystems = status_data.get("active_subsystems")
        persisted_shifts_dir = status_data.get("shifts_dir")
        is_live = alive or effective_status == "running"
        if is_live and isinstance(persisted_subsystems, list) and persisted_subsystems:
            active_subsystems = [str(item) for item in persisted_subsystems]
        else:
            active_subsystems = list(self.active_subsystems)
        if is_live and isinstance(persisted_shifts_dir, str) and persisted_shifts_dir.strip():
            shifts_dir = persisted_shifts_dir
        else:
            shifts_dir = str(self.shifts_dir)

        return {
            "pid": lock_pid or status_data.get("pid"),
            "alive": alive,
            "status": effective_status,
            "started_utc": status_data.get("started_utc") or (lock_data or {}).get("started_utc"),
            "last_tick_utc": status_data.get("last_tick_utc"),
            "tick_count": int(status_data.get("tick_count") or 0),
            "backpressure": status_data.get("backpressure") or self.evaluate_backpressure(),
            "subsystems": status_data.get("subsystems") or {name: {} for name in self.active_subsystems},
            "last_errors": list(status_data.get("last_errors") or []),
            "pid_path": str(self.pid_path),
            "status_path": str(self.status_path),
            "active_subsystems": active_subsystems,
            "shifts_dir": shifts_dir,
            "tick_cells": status_data.get("tick_cells") or dict(self._last_tick_cells),
            "lease_health": self.lease_health(),
            "last_hook_watchdog_event": (
                dict(self._last_hook_watchdog_event)
                if self._last_hook_watchdog_event is not None
                else None
            ),
        }

    def run_chaos_suite(
        self,
        *,
        dry_run: bool = False,
        scenarios: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Run or preview the Axis D live bus chaos fault-injection suite."""
        from fractalpus.chaos.live_bus_fault_suite import SCENARIO_IDS, BusChaosSuite

        selected = list(SCENARIO_IDS) if scenarios is None else [str(s).strip() for s in scenarios if str(s).strip()]
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "scenarios": selected,
                "total_scenarios": len(selected),
            }
        with tempfile.TemporaryDirectory(prefix="fractalpus_chaos_") as tmp_sandbox:
            report = BusChaosSuite().run_all(tmp_sandbox, scenarios=selected)
        payload = report.to_dict()
        payload["ok"] = bool(report.passed)
        payload["dry_run"] = False
        return payload


__all__ = [
    "AUTOPILOT_PRESETS",
    "DEFAULT_SUBSYSTEM_CADENCES",
    "DEFAULT_SUBSYSTEM_LEASE_MULTIPLIER",
    "DEFAULT_SUBSYSTEM_TIMEOUTS",
    "SUBSYSTEM_NAMES",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_DETACHED_PROCESS",
    "AutopilotDaemonSupervisor",
    "DaemonTickResult",
    "DesiredDaemonSpec",
    "PIDLockInfo",
    "SubsystemReceipt",
    "SupervisorReconciler",
    "discover_autopilot_subsystems",
    "install_daemon_silent_subprocess_guard",
    "is_pid_alive",
    "resolve_preset_subsystems",
    "safe_exact_pid_kill",
    "uninstall_daemon_silent_subprocess_guard",
    "validate_exact_numeric_pid",
]
