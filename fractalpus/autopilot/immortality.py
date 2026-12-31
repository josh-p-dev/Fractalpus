"""Autopilot daemon immortality, job-object escape, lease reclamation, and watchdog."""

from __future__ import annotations

import ctypes
import errno
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import (
    build_powershell_command,
    windows_silent_subprocess_kwargs,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_STALE_THRESHOLD_SEC: float = 180.0
DEFAULT_GH_TIMEOUT_BASE_SEC: float = 10.0
DEFAULT_GH_TIMEOUT_LOAD_FLOOR_SEC: float = 30.0
DEFAULT_BACKOFF_BASE_SEC: float = 5.0
DEFAULT_BACKOFF_MAX_SEC: float = 300.0
DEFAULT_MAX_RESTARTS_PER_WINDOW: int = 5
DEFAULT_WINDOW_SEC: float = 900.0
DEFAULT_CPU_LOAD_THRESHOLD: float = 80.0
DEFAULT_RAM_HEADROOM_GB: float = 10.0

WIN32_ERROR_ACCESS_DENIED: int = 5
WIN32_DETACHED_PROCESS: int = 0x00000008
WIN32_CREATE_NEW_PROCESS_GROUP: int = 0x00000200
WIN32_CREATE_BREAKAWAY_FROM_JOB: int = 0x01000000
WIN32_CREATE_NO_WINDOW: int = 0x08000000

_WIN32_PROCESS_QUERY_LIMITED_INFORMATION: int = 0x1000
_WIN32_PROCESS_TERMINATE: int = 0x0001
_WIN32_STILL_ACTIVE: int = 259

DAEMON_STATE_REL_PATH: str = ".ops/autopilot_daemon.json"
POSTMORTEM_REL_PATH: str = ".ops/autopilot/crash_postmortem.jsonl"
WATCHDOG_STATE_REL_PATH: str = ".ops/autopilot/watchdog_state.json"
ENDURANCE_RECEIPT_REL_PATH: str = ".ops/autopilot/endurance_health_receipt.json"


# ---------------------------------------------------------------------------
# Internal utilities
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_positive_int_pid(value: Any) -> int | None:
    """Return exact positive integer PID, rejecting bool, non-int, and <= 0."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0:
        return None
    return value


def _extract_winerror(exc: BaseException) -> int | None:
    raw = getattr(exc, "winerror", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None


def _is_breakaway_access_denied(exc: BaseException) -> bool:
    if isinstance(exc, PermissionError):
        return True
    if _extract_winerror(exc) == WIN32_ERROR_ACCESS_DENIED:
        return True
    return getattr(exc, "errno", None) == errno.EACCES


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.exists():
        return None, "missing"
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(data, dict):
        return None, "not_a_json_object"
    return data, None


def _to_non_negative_int(value: Any, default: int = 0) -> int:
    """Return non-negative exact integer, rejecting bools, floats, negatives, and invalid values."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if value >= 0 else default


def _parse_iso_to_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str) and value.strip():
        try:
            num = float(value.strip())
        except ValueError:
            return None
        return num if math.isfinite(num) else None
    return None


def _collect_pids_from_value(value: Any, target: list[int], seen: set[int]) -> None:
    pid = _parse_positive_int_pid(value)
    if pid is not None:
        if pid not in seen:
            seen.add(pid)
            target.append(pid)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            item_pid = _parse_positive_int_pid(item)
            if item_pid is not None and item_pid not in seen:
                seen.add(item_pid)
                target.append(item_pid)


def _collect_pids_from_mapping(mapping: Mapping[str, Any], target: list[int], seen: set[int]) -> None:
    for key in ("pid", "child_pid", "worker_pid"):
        if key in mapping:
            _collect_pids_from_value(mapping[key], target, seen)
    if "pids" in mapping:
        _collect_pids_from_value(mapping["pids"], target, seen)


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class SpawnReceipt:
    """Receipt describing how an autopilot daemon process was spawned."""

    ok: bool
    pid: int | None
    escape_method: str
    breakaway_requested: bool
    breakaway_applied: bool
    job_independent: bool
    command: list[str] = field(default_factory=list)
    error: str | None = None
    attempts: list[dict[str, Any]] = field(default_factory=list)
    created_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pid": self.pid,
            "escape_method": self.escape_method,
            "breakaway_requested": self.breakaway_requested,
            "breakaway_applied": self.breakaway_applied,
            "job_independent": self.job_independent,
            "command": list(self.command),
            "error": self.error,
            "attempts": [dict(item) for item in self.attempts],
            "created_utc": self.created_utc,
        }


@dataclass
class LeaseEvictionReceipt:
    """Receipt recording reclamation of an expired subsystem lease."""

    subsystem: str
    lease_elapsed_s: float
    lease_ttl_s: float
    terminated_pids: list[int] = field(default_factory=list)
    failed_pids: dict[str, str] = field(default_factory=dict)
    evicted_utc: str = field(default_factory=_utc_now_iso)
    reason: str = "lease_expired"
    dry_run: bool = False
    would_terminate_pids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "subsystem": self.subsystem,
            "lease_elapsed_s": self.lease_elapsed_s,
            "lease_ttl_s": self.lease_ttl_s,
            "terminated_pids": list(self.terminated_pids),
            "failed_pids": dict(self.failed_pids),
            "evicted_utc": self.evicted_utc,
            "reason": self.reason,
            "dry_run": self.dry_run,
            "would_terminate_pids": list(self.would_terminate_pids),
        }


@dataclass
class LoadAwareTimeoutConfig:
    """Configuration for load-aware GitHub CLI command timeouts."""

    base_timeout_sec: float = DEFAULT_GH_TIMEOUT_BASE_SEC
    load_floor_sec: float = DEFAULT_GH_TIMEOUT_LOAD_FLOOR_SEC
    cpu_load_threshold: float = DEFAULT_CPU_LOAD_THRESHOLD
    ram_headroom_gb: float = DEFAULT_RAM_HEADROOM_GB

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_timeout_sec": self.base_timeout_sec,
            "load_floor_sec": self.load_floor_sec,
            "cpu_load_threshold": self.cpu_load_threshold,
            "ram_headroom_gb": self.ram_headroom_gb,
        }


@dataclass
class DaemonHealthReport:
    """Snapshot of autopilot daemon liveness and heartbeat freshness."""

    healthy: bool
    status: str
    reason: str
    pid: int | None = None
    pid_alive: bool = False
    heartbeat_age_sec: float | None = None
    stale_threshold_sec: float = DEFAULT_STALE_THRESHOLD_SEC
    state_path: str = ""
    last_heartbeat_utc: str | None = None
    checked_utc: str = field(default_factory=_utc_now_iso)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "healthy": self.healthy,
            "status": self.status,
            "reason": self.reason,
            "pid": self.pid,
            "pid_alive": self.pid_alive,
            "heartbeat_age_sec": self.heartbeat_age_sec,
            "stale_threshold_sec": self.stale_threshold_sec,
            "state_path": self.state_path,
            "last_heartbeat_utc": self.last_heartbeat_utc,
            "checked_utc": self.checked_utc,
            "details": dict(self.details),
        }


@dataclass
class WatchdogState:
    """Persistent watchdog backoff and crash-loop circuit breaker state."""

    consecutive_failures: int = 0
    restart_timestamps: list[float] = field(default_factory=list)
    next_allowed_restart_epoch: float = 0.0
    last_check_epoch: float = 0.0
    last_action: str = "init"
    last_reason: str = ""
    total_restarts: int = 0
    total_evictions: int = 0
    circuit_open: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "consecutive_failures": self.consecutive_failures,
            "restart_timestamps": list(self.restart_timestamps),
            "next_allowed_restart_epoch": self.next_allowed_restart_epoch,
            "last_check_epoch": self.last_check_epoch,
            "last_action": self.last_action,
            "last_reason": self.last_reason,
            "total_restarts": self.total_restarts,
            "total_evictions": self.total_evictions,
            "circuit_open": self.circuit_open,
        }


@dataclass
class StateQuarantineReceipt:
    """Receipt recording quarantine and repair of a corrupt daemon/watchdog state file."""

    path: str
    corrupted: bool
    reason: str
    quarantined_path: str | None = None
    reconstructed: bool = False
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "corrupted": self.corrupted,
            "reason": self.reason,
            "quarantined_path": self.quarantined_path,
            "reconstructed": self.reconstructed,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass
class EnduranceHealthReceipt:
    """Snapshot of overnight endurance health, release cadence, and self-healing metrics."""

    daemon_healthy: bool
    daemon_status: str
    zero_babysitting_status: str
    commits_since_last_tag: int | None = None
    last_tag: str | None = None
    elapsed_since_last_release_sec: float | None = None
    recovery_count: int = 0
    quarantined_state_count: int = 0
    ram_free_gb: float | None = None
    cpu_percent: float | None = None
    receipt_path: str = ""
    timestamp_utc: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "daemon_healthy": self.daemon_healthy,
            "daemon_status": self.daemon_status,
            "zero_babysitting_status": self.zero_babysitting_status,
            "commits_since_last_tag": self.commits_since_last_tag,
            "last_tag": self.last_tag,
            "elapsed_since_last_release_sec": self.elapsed_since_last_release_sec,
            "recovery_count": self.recovery_count,
            "quarantined_state_count": self.quarantined_state_count,
            "ram_free_gb": self.ram_free_gb,
            "cpu_percent": self.cpu_percent,
            "receipt_path": self.receipt_path,
            "timestamp_utc": self.timestamp_utc,
        }


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Atomically write JSON payload to path using temp file + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, default=str) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return target


def append_jsonl(path: str | Path, record: Mapping[str, Any]) -> Path:
    """Append a single JSON record as a line to a JSONL file with flush + fsync."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(record), default=str) + "\n"
    with target.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return target


# ---------------------------------------------------------------------------
# OS process inspection & termination helpers
# ---------------------------------------------------------------------------


def check_process_in_job(
    pid: int | None = None,
    handle: Any = None,
    *,
    platform: str | None = None,
) -> bool | None:
    """Check whether a Windows process belongs to a Job Object via kernel32.IsProcessInJob.

    Returns ``True`` if inside a job, ``False`` if independent, or ``None`` if unknown
    or not running on Windows.
    """
    target_platform = platform if platform is not None else sys.platform
    if target_platform != "win32":
        return None
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None
    kernel32 = getattr(windll, "kernel32", None)
    if kernel32 is None:
        return None

    opened_handle = False
    proc_handle: Any = None
    try:
        if handle is not None:
            proc_handle = handle
        elif pid is not None:
            pid_int = _parse_positive_int_pid(pid)
            if pid_int is None:
                return None
            proc_handle = kernel32.OpenProcess(
                _WIN32_PROCESS_QUERY_LIMITED_INFORMATION,
                False,
                pid_int,
            )
            if not proc_handle:
                return None
            opened_handle = True
        else:
            proc_handle = kernel32.GetCurrentProcess()

        in_job = ctypes.c_int(0)
        ok = kernel32.IsProcessInJob(proc_handle, None, ctypes.byref(in_job))
        if not ok:
            return None
        return bool(in_job.value)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    finally:
        if opened_handle and proc_handle:
            try:
                kernel32.CloseHandle(proc_handle)
            except (OSError, ValueError, TypeError, AttributeError):
                opened_handle = False


def is_pid_alive(pid: Any, *, platform: str | None = None) -> bool:
    """Return True if the exact positive integer PID currently exists and is active."""
    pid_int = _parse_positive_int_pid(pid)
    if pid_int is None:
        return False
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        windll = getattr(ctypes, "windll", None)
        kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
        if kernel32 is not None:
            handle = kernel32.OpenProcess(
                _WIN32_PROCESS_QUERY_LIMITED_INFORMATION,
                False,
                pid_int,
            )
            if not handle:
                try:
                    last_err = int(kernel32.GetLastError())
                except (OSError, ValueError, TypeError):
                    last_err = 0
                return last_err == WIN32_ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                if not ok:
                    return False
                return int(exit_code.value) == _WIN32_STILL_ACTIVE
            finally:
                try:
                    kernel32.CloseHandle(handle)
                except (OSError, ValueError, TypeError):
                    handle = 0
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    waitpid = getattr(os, "waitpid", None)
    wnohang = getattr(os, "WNOHANG", None)
    if waitpid is not None and wnohang is not None:
        try:
            reaped_pid, _ = waitpid(pid_int, wnohang)
            if reaped_pid == pid_int:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
    proc_stat = Path(f"/proc/{pid_int}/stat")
    try:
        if proc_stat.is_file():
            stat_text = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 1 :].split()
                if fields and fields[0] == "Z":
                    return False
    except OSError:
        pass
    return True


def terminate_process_tree(
    pid: Any,
    *,
    platform: str | None = None,
    runner_fn: Callable[..., Any] | None = None,
    timeout: float = 5.0,
) -> tuple[bool, str | None]:
    """Terminate an exact numeric PID and its process tree.

    Rejects booleans, non-integers, and PIDs ``<= 0``.
    """
    pid_int = _parse_positive_int_pid(pid)
    if pid_int is None:
        return False, f"invalid_pid:{pid!r}"
    if pid_int == os.getpid():
        return False, "refused_self_pid"

    parsed_timeout = _to_finite_float(timeout)
    timeout_val = max(0.0, parsed_timeout) if parsed_timeout is not None else 5.0

    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        cmd = ["taskkill", "/F", "/T", "/PID", str(pid_int)]
        detail: str | None = None
        try:
            if runner_fn is not None:
                result = runner_fn(cmd, timeout=timeout_val)
            else:
                result = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout_val,
                    check=False,
                    **windows_silent_subprocess_kwargs(platform="win32"),
                )
        except (OSError, subprocess.SubprocessError) as exc:
            detail = str(exc)
        else:
            rc = getattr(result, "returncode", None)
            if rc == 0:
                return True, None
            stderr = str(getattr(result, "stderr", "") or "").strip()
            stdout = str(getattr(result, "stdout", "") or "").strip()
            detail = stderr or stdout or f"taskkill_rc_{rc}"

        if runner_fn is None:
            if not is_pid_alive(pid_int, platform=target_platform):
                return True, None
            windll = getattr(ctypes, "windll", None)
            kernel32 = getattr(windll, "kernel32", None) if windll is not None else None
            if kernel32 is not None:
                handle = kernel32.OpenProcess(_WIN32_PROCESS_TERMINATE, False, pid_int)
                if handle:
                    try:
                        if kernel32.TerminateProcess(handle, 1):
                            return True, None
                    finally:
                        try:
                            kernel32.CloseHandle(handle)
                        except (OSError, ValueError, TypeError):
                            handle = 0
                if not is_pid_alive(pid_int, platform=target_platform):
                    return True, None

        return False, detail

    try:
        pgid = os.getpgid(pid_int)
    except ProcessLookupError:
        return True, None
    except OSError as exc:
        return False, str(exc)

    try:
        own_pgid = os.getpgrp()
    except OSError:
        own_pgid = -1

    use_pgid = pgid != own_pgid

    try:
        if use_pgid:
            os.killpg(pgid, signal.SIGTERM)
        else:
            os.kill(pid_int, signal.SIGTERM)
    except ProcessLookupError:
        return True, None
    except OSError as exc:
        return False, str(exc)

    deadline = time.monotonic() + timeout_val
    while time.monotonic() < deadline:
        if not is_pid_alive(pid_int, platform=target_platform):
            return True, None
        time.sleep(0.05)

    try:
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if use_pgid:
            os.killpg(pgid, sigkill)
        else:
            os.kill(pid_int, sigkill)
    except ProcessLookupError:
        return True, None
    except OSError as exc:
        return False, str(exc)
    return True, None


# ---------------------------------------------------------------------------
# Windows out-of-job spawn brokers & immortal spawner
# ---------------------------------------------------------------------------


def _spawn_via_cim_broker(cmd: list[str], cwd: str | None) -> int | None:
    cmd_line = subprocess.list2cmdline(cmd)
    args_expr = f"CommandLine = {_ps_single_quote(cmd_line)}"
    if cwd:
        args_expr += f"; CurrentDirectory = {_ps_single_quote(cwd)}"
    ps_script = (
        "$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
        f"-Arguments @{{ {args_expr} }}; "
        "if ($null -eq $r -or $r.ReturnValue -ne 0) { exit 1 }; "
        "Write-Output $r.ProcessId"
    )
    proc = subprocess.run(
        build_powershell_command(ps_script),
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
        **windows_silent_subprocess_kwargs(platform="win32"),
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or f"cim_rc_{proc.returncode}")
    for line in proc.stdout.splitlines():
        text = line.strip()
        if text.isdigit():
            return _parse_positive_int_pid(int(text))
    return None


def _spawn_via_schtasks_broker(cmd: list[str], cwd: str | None) -> int | None:
    task_name = f"FractalpusAutopilot_{uuid.uuid4().hex[:12]}"
    task_cmd = subprocess.list2cmdline(cmd)
    if cwd:
        task_cmd = f'cmd.exe /c "cd /d {cwd} && {task_cmd}"'
    created = False
    try:
        create_res = subprocess.run(
            ["schtasks", "/Create", "/TN", task_name, "/SC", "ONCE", "/ST", "00:00", "/TR", task_cmd, "/F"],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **windows_silent_subprocess_kwargs(platform="win32"),
        )
        if create_res.returncode != 0:
            raise RuntimeError(
                create_res.stderr.strip() or create_res.stdout.strip() or f"schtasks_create_rc_{create_res.returncode}"
            )
        created = True
        run_res = subprocess.run(
            ["schtasks", "/Run", "/TN", task_name],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
            **windows_silent_subprocess_kwargs(platform="win32"),
        )
        if run_res.returncode != 0:
            raise RuntimeError(
                run_res.stderr.strip() or run_res.stdout.strip() or f"schtasks_run_rc_{run_res.returncode}"
            )
        for line in run_res.stdout.splitlines():
            for token in line.replace(":", " ").split():
                if token.isdigit():
                    return _parse_positive_int_pid(int(token))
        return None
    finally:
        if created:
            subprocess.run(
                ["schtasks", "/Delete", "/TN", task_name, "/F"],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
                **windows_silent_subprocess_kwargs(platform="win32"),
            )


def _try_terminate(terminate_fn: Callable[[int], Any], pid: Any) -> None:
    pid_int = _parse_positive_int_pid(pid)
    if pid_int is None:
        return
    try:
        terminate_fn(pid_int)
    except OSError:
        return


def spawn_immortal_process(
    cmd: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    popen_fn: Callable[..., Any] | None = None,
    job_check_fn: Callable[[int | None, Any], bool | None] | None = None,
    cim_broker_fn: Callable[[list[str], str | None], int | None] | None = None,
    schtasks_broker_fn: Callable[[list[str], str | None], int | None] | None = None,
    terminate_fn: Callable[[int], Any] | None = None,
    platform: str | None = None,
) -> SpawnReceipt:
    """Spawn a detached process with tiered Windows Job-Object escape and honest reporting."""
    cmd_list = [str(part) for part in cmd]
    if not cmd_list:
        return SpawnReceipt(
            ok=False,
            pid=None,
            escape_method="none",
            breakaway_requested=False,
            breakaway_applied=False,
            job_independent=False,
            command=[],
            error="empty_command",
        )

    target_platform = platform if platform is not None else sys.platform
    cwd_str = str(cwd) if cwd is not None else None
    env_dict = dict(env) if env is not None else None
    spawner = popen_fn if popen_fn is not None else subprocess.Popen
    checker = (
        job_check_fn
        if job_check_fn is not None
        else (lambda pid, handle: check_process_in_job(pid=pid, handle=handle, platform=target_platform))
    )
    terminator = (
        terminate_fn
        if terminate_fn is not None
        else (lambda pid: terminate_process_tree(pid, platform=target_platform))
    )
    attempts: list[dict[str, Any]] = []

    if target_platform != "win32":
        try:
            proc = spawner(
                cmd_list,
                cwd=cwd_str,
                env=env_dict,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            pid = _parse_positive_int_pid(getattr(proc, "pid", None))
            attempts.append({"tier": "posix_setsid", "ok": True, "pid": pid})
            return SpawnReceipt(
                ok=True,
                pid=pid,
                escape_method="posix_setsid",
                breakaway_requested=False,
                breakaway_applied=True,
                job_independent=True,
                command=cmd_list,
                attempts=attempts,
            )
        except OSError as exc:
            attempts.append({"tier": "posix_setsid", "ok": False, "error": str(exc)})
            return SpawnReceipt(
                ok=False,
                pid=None,
                escape_method="posix_setsid",
                breakaway_requested=False,
                breakaway_applied=False,
                job_independent=False,
                command=cmd_list,
                error=str(exc),
                attempts=attempts,
            )

    # Windows Tier 1: CREATE_BREAKAWAY_FROM_JOB
    tier1_flags = (
        WIN32_DETACHED_PROCESS
        | WIN32_CREATE_NEW_PROCESS_GROUP
        | WIN32_CREATE_BREAKAWAY_FROM_JOB
        | WIN32_CREATE_NO_WINDOW
    )
    try_tier2 = False
    last_error: str | None = None

    try:
        proc = spawner(
            cmd_list,
            cwd=cwd_str,
            env=env_dict,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=tier1_flags,
            close_fds=True,
        )
        pid = _parse_positive_int_pid(getattr(proc, "pid", None))
        handle = getattr(proc, "_handle", None)
        in_job = checker(pid, handle)
        if in_job is False:
            attempts.append({"tier": "win32_breakaway", "ok": True, "pid": pid, "in_job": False})
            return SpawnReceipt(
                ok=True,
                pid=pid,
                escape_method="win32_breakaway",
                breakaway_requested=True,
                breakaway_applied=True,
                job_independent=True,
                command=cmd_list,
                attempts=attempts,
            )
        if in_job is True:
            attempts.append(
                {"tier": "win32_breakaway", "ok": False, "pid": pid, "in_job": True, "reason": "still_in_job"}
            )
            _try_terminate(terminator, pid)
            try_tier2 = True
            last_error = "child_still_in_job"
        else:
            attempts.append(
                {"tier": "win32_breakaway", "ok": True, "pid": pid, "in_job": None, "reason": "job_status_unknown"}
            )
            return SpawnReceipt(
                ok=True,
                pid=pid,
                escape_method="win32_detached_in_job",
                breakaway_requested=True,
                breakaway_applied=False,
                job_independent=False,
                command=cmd_list,
                error="job_status_unknown",
                attempts=attempts,
            )
    except OSError as exc:
        last_error = str(exc)
        attempts.append(
            {
                "tier": "win32_breakaway",
                "ok": False,
                "error": str(exc),
                "winerror": _extract_winerror(exc),
            }
        )
        if _is_breakaway_access_denied(exc):
            try_tier2 = True

    # Windows Tier 2: Out-of-job brokers (CIM/WMI then current-user schtasks)
    if try_tier2:
        cim_fn = cim_broker_fn if cim_broker_fn is not None else _spawn_via_cim_broker
        try:
            broker_pid = _parse_positive_int_pid(cim_fn(cmd_list, cwd_str))
            if broker_pid is not None:
                in_job = checker(broker_pid, None)
                if in_job is True:
                    attempts.append(
                        {
                            "tier": "win32_cim_broker",
                            "ok": False,
                            "pid": broker_pid,
                            "in_job": True,
                            "reason": "still_in_job",
                        }
                    )
                    _try_terminate(terminator, broker_pid)
                    last_error = "cim_broker_still_in_job"
                else:
                    attempts.append({"tier": "win32_cim_broker", "ok": True, "pid": broker_pid, "in_job": in_job})
                    return SpawnReceipt(
                        ok=True,
                        pid=broker_pid,
                        escape_method="win32_cim_broker",
                        breakaway_requested=True,
                        breakaway_applied=True,
                        job_independent=True,
                        command=cmd_list,
                        attempts=attempts,
                    )
            else:
                attempts.append({"tier": "win32_cim_broker", "ok": False, "error": "no_pid_returned"})
                last_error = "cim_broker_no_pid"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            last_error = str(exc)
            attempts.append({"tier": "win32_cim_broker", "ok": False, "error": str(exc)})

        schtasks_fn = schtasks_broker_fn if schtasks_broker_fn is not None else _spawn_via_schtasks_broker
        try:
            broker_pid = _parse_positive_int_pid(schtasks_fn(cmd_list, cwd_str))
            if broker_pid is not None:
                in_job = checker(broker_pid, None)
                if in_job is True:
                    attempts.append(
                        {
                            "tier": "win32_schtasks_broker",
                            "ok": False,
                            "pid": broker_pid,
                            "in_job": True,
                            "reason": "still_in_job",
                        }
                    )
                    _try_terminate(terminator, broker_pid)
                    last_error = "schtasks_broker_still_in_job"
                else:
                    attempts.append(
                        {"tier": "win32_schtasks_broker", "ok": True, "pid": broker_pid, "in_job": in_job}
                    )
                    return SpawnReceipt(
                        ok=True,
                        pid=broker_pid,
                        escape_method="win32_schtasks_broker",
                        breakaway_requested=True,
                        breakaway_applied=True,
                        job_independent=True,
                        command=cmd_list,
                        attempts=attempts,
                    )
            else:
                attempts.append({"tier": "win32_schtasks_broker", "ok": False, "error": "no_pid_returned"})
                last_error = "schtasks_broker_no_pid"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            last_error = str(exc)
            attempts.append({"tier": "win32_schtasks_broker", "ok": False, "error": str(exc)})

    # Windows Tier 3: Honest detached fallback (still in job)
    fallback_flags = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP | WIN32_CREATE_NO_WINDOW
    try:
        proc = spawner(
            cmd_list,
            cwd=cwd_str,
            env=env_dict,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=fallback_flags,
            close_fds=True,
        )
        pid = _parse_positive_int_pid(getattr(proc, "pid", None))
        attempts.append({"tier": "win32_detached_in_job", "ok": True, "pid": pid, "in_job": True})
        return SpawnReceipt(
            ok=True,
            pid=pid,
            escape_method="win32_detached_in_job",
            breakaway_requested=True,
            breakaway_applied=False,
            job_independent=False,
            command=cmd_list,
            error=last_error,
            attempts=attempts,
        )
    except OSError as exc:
        attempts.append({"tier": "win32_detached_in_job", "ok": False, "error": str(exc)})
        return SpawnReceipt(
            ok=False,
            pid=None,
            escape_method="win32_detached_in_job",
            breakaway_requested=True,
            breakaway_applied=False,
            job_independent=False,
            command=cmd_list,
            error=str(exc),
            attempts=attempts,
        )


# ---------------------------------------------------------------------------
# Lease reclamation
# ---------------------------------------------------------------------------


def reclaim_expired_leases(
    repo_root: str | Path,
    *,
    daemon_state_path: str | Path | None = None,
    lease_registry: Mapping[str, Mapping[str, Any]] | None = None,
    process_map: Mapping[str, Any] | None = None,
    terminate_fn: Callable[[int], Any] | None = None,
    now_utc: str | None = None,
    persist: bool = True,
    verify_process_identity_fn: Callable[[int, Mapping[str, Any]], Any] | None = None,
    expected_lease_generation: int | str | None = None,
    process_identity_map: Mapping[int | str, Mapping[str, Any]] | None = None,
) -> list[LeaseEvictionReceipt]:
    """Detect expired subsystem leases and hard-terminate their tracked PIDs.

    When ``persist=False`` (dry-run), zero OS termination calls are executed;
    PIDs that would be terminated are recorded in ``would_terminate_pids``.
    When ``persist=True``, lease generation and optional process identity
    (birth-time / cmdline) are verified before terminating any PID.
    """
    state_path = (
        Path(daemon_state_path)
        if daemon_state_path is not None
        else Path(repo_root) / DAEMON_STATE_REL_PATH
    )
    loaded, _ = _read_json_dict(state_path)
    state: dict[str, Any] = dict(loaded) if loaded is not None else {}
    subsystems_raw = state.get("subsystems")
    subsystems: dict[str, Any] = dict(subsystems_raw) if isinstance(subsystems_raw, dict) else {}

    names: list[str] = list(subsystems.keys())
    if lease_registry:
        for name in lease_registry:
            if name not in subsystems:
                names.append(name)

    terminator = terminate_fn if terminate_fn is not None else terminate_process_tree
    evicted_ts = now_utc or _utc_now_iso()
    receipts: list[LeaseEvictionReceipt] = []
    mutated = False

    for name in names:
        raw_entry = subsystems.get(name)
        entry: dict[str, Any] = dict(raw_entry) if isinstance(raw_entry, dict) else {}
        if lease_registry and name in lease_registry and isinstance(lease_registry[name], Mapping):
            merged = dict(entry)
            merged.update(dict(lease_registry[name]))
            entry = merged

        summary = entry.get("summary") if isinstance(entry.get("summary"), Mapping) else {}
        elapsed_val = _to_finite_float(entry.get("lease_elapsed_s"))
        if elapsed_val is None:
            elapsed_val = _to_finite_float(summary.get("lease_elapsed_s"))
        ttl_val = _to_finite_float(entry.get("lease_ttl_s"))
        if ttl_val is None:
            ttl_val = _to_finite_float(summary.get("lease_ttl_s"))
        if elapsed_val is None or ttl_val is None or ttl_val <= 0.0 or elapsed_val <= ttl_val:
            continue

        map_pids: list[int] = []
        map_seen: set[int] = set()
        if process_map and name in process_map:
            _collect_pids_from_value(process_map[name], map_pids, map_seen)

        already_evicted = bool(entry.get("evicted", False) or summary.get("evicted", False))
        if already_evicted and not map_pids:
            continue

        pids: list[int] = []
        seen: set[int] = set()
        for pid in map_pids:
            if pid not in seen:
                seen.add(pid)
                pids.append(pid)
        _collect_pids_from_mapping(entry, pids, seen)
        if summary:
            _collect_pids_from_mapping(summary, pids, seen)

        terminated_pids: list[int] = []
        would_terminate_pids: list[int] = []
        failed_pids: dict[str, str] = {}

        entry_gen = entry.get("lease_generation")
        if entry_gen is None and summary:
            entry_gen = summary.get("lease_generation")
        gen_mismatch = (
            expected_lease_generation is not None
            and entry_gen is not None
            and str(entry_gen) != str(expected_lease_generation)
        )

        if not persist:
            # Zero-mutation dry-run: never invoke terminator for any PID.
            would_terminate_pids = list(pids)
        else:
            for pid in pids:
                if gen_mismatch:
                    failed_pids[str(pid)] = "lease_generation_mismatch"
                    continue

                id_meta: dict[str, Any] = {}
                if process_identity_map:
                    raw_meta = process_identity_map.get(pid)
                    if raw_meta is None:
                        raw_meta = process_identity_map.get(str(pid))
                    if isinstance(raw_meta, Mapping):
                        id_meta.update(raw_meta)
                if "lease_generation" not in id_meta and entry_gen is not None:
                    id_meta["lease_generation"] = entry_gen
                for key in ("birth_time", "create_time", "cmdline"):
                    if key not in id_meta:
                        val = entry.get(key)
                        if val is None and summary:
                            val = summary.get(key)
                        if val is not None:
                            id_meta[key] = val

                if verify_process_identity_fn is not None:
                    try:
                        v_res = verify_process_identity_fn(pid, id_meta)
                    except OSError as exc:
                        failed_pids[str(pid)] = f"identity_check_error:{exc}"
                        continue
                    if isinstance(v_res, tuple) and len(v_res) == 2:
                        v_ok, v_err = bool(v_res[0]), v_res[1]
                    else:
                        v_ok, v_err = bool(v_res), None
                    if not v_ok:
                        failed_pids[str(pid)] = str(v_err or "identity_mismatch")
                        continue

                try:
                    result = terminator(pid)
                except OSError as exc:
                    failed_pids[str(pid)] = str(exc)
                    continue
                if isinstance(result, tuple) and len(result) == 2:
                    ok, err = bool(result[0]), result[1]
                else:
                    ok, err = bool(result), None
                if ok:
                    terminated_pids.append(pid)
                else:
                    failed_pids[str(pid)] = str(err or "terminate_failed")

        receipt = LeaseEvictionReceipt(
            subsystem=name,
            lease_elapsed_s=elapsed_val,
            lease_ttl_s=ttl_val,
            terminated_pids=terminated_pids,
            failed_pids=failed_pids,
            evicted_utc=evicted_ts,
            dry_run=not persist,
            would_terminate_pids=would_terminate_pids,
        )
        receipts.append(receipt)

        updated_entry = dict(raw_entry) if isinstance(raw_entry, dict) else dict(entry)
        updated_entry["evicted"] = True
        updated_entry["evicted_utc"] = evicted_ts
        updated_entry["terminated_pids"] = list(terminated_pids)
        prev_count = updated_entry.get("evicted_count", 0)
        count_int = int(prev_count) if isinstance(prev_count, int) and not isinstance(prev_count, bool) else 0
        updated_entry["evicted_count"] = count_int + 1
        if isinstance(updated_entry.get("summary"), dict):
            updated_summary = dict(updated_entry["summary"])
            updated_summary["evicted"] = True
            updated_summary["evicted_utc"] = evicted_ts
            updated_summary["terminated_pids"] = list(terminated_pids)
            updated_entry["summary"] = updated_summary
        subsystems[name] = updated_entry
        mutated = True

    if persist and mutated:
        state["subsystems"] = subsystems
        atomic_write_json(state_path, state)

    return receipts


# ---------------------------------------------------------------------------
# Load-aware GitHub CLI timeout resolution
# ---------------------------------------------------------------------------


def resolve_gh_timeout_seconds(
    backpressure: Mapping[str, Any] | None = None,
    *,
    config: LoadAwareTimeoutConfig | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve GitHub CLI timeout seconds with env override and load-aware floor."""
    cfg = config if config is not None else LoadAwareTimeoutConfig()
    env_map = env if env is not None else os.environ

    raw_override = env_map.get("FRACTALPUS_GH_TIMEOUT_SEC")
    override = _to_finite_float(raw_override)
    if override is not None and override > 0.0:
        return override

    raw_base = _to_finite_float(cfg.base_timeout_sec)
    base_sec = raw_base if raw_base is not None and raw_base > 0.0 else DEFAULT_GH_TIMEOUT_BASE_SEC
    raw_floor = _to_finite_float(cfg.load_floor_sec)
    floor_sec = raw_floor if raw_floor is not None and raw_floor > 0.0 else DEFAULT_GH_TIMEOUT_LOAD_FLOOR_SEC

    if isinstance(backpressure, Mapping):
        cpu_percent = _to_finite_float(backpressure.get("cpu_percent"))
        free_ram_gb = _to_finite_float(backpressure.get("free_ram_gb"))
        cpu_high = cpu_percent is not None and cpu_percent >= cfg.cpu_load_threshold
        ram_low = free_ram_gb is not None and free_ram_gb < cfg.ram_headroom_gb
        if cpu_high or ram_low:
            return max(base_sec, floor_sec)

    return base_sec


# ---------------------------------------------------------------------------
# Health inspection, postmortem logging, and watchdog state
# ---------------------------------------------------------------------------


def classify_daemon_failure(health: DaemonHealthReport) -> str:
    """Map a DaemonHealthReport into a normalized failure classification string."""
    if health.healthy:
        return "none"
    mapping = {
        "missing_state": "daemon_never_started",
        "corrupt_state": "state_file_corrupt",
        "missing_pid": "missing_pid",
        "dead_pid": "process_dead",
        "stale_heartbeat": "heartbeat_stale",
        "stopped": "clean_stop",
    }
    return mapping.get(health.status, health.status or "unknown_failure")


def inspect_autopilot_health(
    repo_root: str | Path,
    *,
    stale_threshold_sec: float = DEFAULT_STALE_THRESHOLD_SEC,
    pid_alive_fn: Callable[[int], bool] | None = None,
    now_epoch: float | None = None,
) -> DaemonHealthReport:
    """Inspect autopilot daemon state file, PID liveness, and heartbeat freshness."""
    state_path = Path(repo_root) / DAEMON_STATE_REL_PATH
    now_parsed = _to_finite_float(now_epoch)
    now = now_parsed if now_parsed is not None else time.time()
    threshold_parsed = _to_finite_float(stale_threshold_sec)
    stale_threshold_sec = threshold_parsed if threshold_parsed is not None and threshold_parsed >= 0.0 else DEFAULT_STALE_THRESHOLD_SEC
    alive_checker = pid_alive_fn if pid_alive_fn is not None else is_pid_alive

    data, err = _read_json_dict(state_path)
    if data is None:
        if err == "missing":
            return DaemonHealthReport(
                healthy=False,
                status="missing_state",
                reason="daemon_state_file_missing",
                stale_threshold_sec=stale_threshold_sec,
                state_path=str(state_path),
            )
        return DaemonHealthReport(
            healthy=False,
            status="corrupt_state",
            reason=f"daemon_state_unreadable:{err}",
            stale_threshold_sec=stale_threshold_sec,
            state_path=str(state_path),
        )

    status_val = str(data.get("status", "") or "").strip().lower()
    pid = _parse_positive_int_pid(data.get("pid"))
    last_hb_utc = None
    for key in ("last_heartbeat_utc", "heartbeat_utc", "last_tick_utc", "updated_utc", "timestamp"):
        val = data.get(key)
        if isinstance(val, str) and val.strip():
            last_hb_utc = val.strip()
            break

    hb_epoch: float | None = None
    for key in ("last_heartbeat_epoch", "heartbeat_epoch", "last_tick_epoch", "updated_epoch"):
        hb_epoch = _to_finite_float(data.get(key))
        if hb_epoch is not None:
            break
    if hb_epoch is None and last_hb_utc is not None:
        hb_epoch = _parse_iso_to_epoch(last_hb_utc)

    hb_age: float | None = (now - hb_epoch) if hb_epoch is not None else None

    extra_details: dict[str, Any] = {}
    if status_val:
        extra_details["state_status"] = status_val
    backpressure = data.get("backpressure")
    if isinstance(backpressure, Mapping):
        extra_details["backpressure"] = dict(backpressure)
    last_errors = data.get("last_errors")
    if last_errors is not None:
        extra_details["last_errors"] = last_errors

    if status_val == "stopped":
        return DaemonHealthReport(
            healthy=False,
            status="stopped",
            reason="daemon_reported_stopped",
            pid=pid,
            pid_alive=False,
            heartbeat_age_sec=hb_age,
            stale_threshold_sec=stale_threshold_sec,
            state_path=str(state_path),
            last_heartbeat_utc=last_hb_utc,
            details=extra_details,
        )

    if pid is None:
        return DaemonHealthReport(
            healthy=False,
            status="missing_pid",
            reason="daemon_pid_missing_or_invalid",
            pid=None,
            pid_alive=False,
            heartbeat_age_sec=hb_age,
            stale_threshold_sec=stale_threshold_sec,
            state_path=str(state_path),
            last_heartbeat_utc=last_hb_utc,
            details=extra_details,
        )

    pid_alive = bool(alive_checker(pid))
    if not pid_alive:
        return DaemonHealthReport(
            healthy=False,
            status="dead_pid",
            reason=f"daemon_pid_{pid}_not_alive",
            pid=pid,
            pid_alive=False,
            heartbeat_age_sec=hb_age,
            stale_threshold_sec=stale_threshold_sec,
            state_path=str(state_path),
            last_heartbeat_utc=last_hb_utc,
            details=extra_details,
        )

    if hb_age is not None and hb_age > stale_threshold_sec:
        return DaemonHealthReport(
            healthy=False,
            status="stale_heartbeat",
            reason=f"heartbeat_age_{hb_age:.1f}s_exceeds_{stale_threshold_sec:.1f}s",
            pid=pid,
            pid_alive=True,
            heartbeat_age_sec=hb_age,
            stale_threshold_sec=stale_threshold_sec,
            state_path=str(state_path),
            last_heartbeat_utc=last_hb_utc,
            details=extra_details,
        )

    return DaemonHealthReport(
        healthy=True,
        status="healthy",
        reason="pid_alive_and_heartbeat_fresh",
        pid=pid,
        pid_alive=True,
        heartbeat_age_sec=hb_age,
        stale_threshold_sec=stale_threshold_sec,
        state_path=str(state_path),
        last_heartbeat_utc=last_hb_utc,
        details=extra_details,
    )


def record_crash_postmortem(
    repo_root: str | Path,
    health: DaemonHealthReport,
    *,
    respawn_receipt: SpawnReceipt | None = None,
    evicted_leases: Sequence[LeaseEvictionReceipt] | None = None,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Append a structured crash postmortem entry to the JSONL postmortem log."""
    record: dict[str, Any] = {
        "timestamp_utc": now_utc or _utc_now_iso(),
        "failure_class": classify_daemon_failure(health),
        "pid": health.pid,
        "backpressure": health.details.get("backpressure"),
        "health": health.to_dict(),
        "respawn_receipt": respawn_receipt.to_dict() if respawn_receipt is not None else None,
        "evicted_leases": [item.to_dict() for item in evicted_leases] if evicted_leases else [],
    }
    append_jsonl(Path(repo_root) / POSTMORTEM_REL_PATH, record)
    return record


def load_watchdog_state(repo_root: str | Path) -> WatchdogState:
    """Load persisted WatchdogState or return a clean default instance."""
    data, _ = _read_json_dict(Path(repo_root) / WATCHDOG_STATE_REL_PATH)
    if data is None:
        return WatchdogState()
    raw_ts = data.get("restart_timestamps")
    timestamps: list[float] = []
    if isinstance(raw_ts, list):
        for item in raw_ts:
            val = _to_finite_float(item)
            if val is not None:
                timestamps.append(val)
    return WatchdogState(
        consecutive_failures=_to_non_negative_int(data.get("consecutive_failures")),
        restart_timestamps=timestamps,
        next_allowed_restart_epoch=float(_to_finite_float(data.get("next_allowed_restart_epoch")) or 0.0),
        last_check_epoch=float(_to_finite_float(data.get("last_check_epoch")) or 0.0),
        last_action=str(data.get("last_action", "init") or "init"),
        last_reason=str(data.get("last_reason", "") or ""),
        total_restarts=_to_non_negative_int(data.get("total_restarts")),
        total_evictions=_to_non_negative_int(data.get("total_evictions")),
        circuit_open=bool(data.get("circuit_open", False)),
    )


def save_watchdog_state(repo_root: str | Path, state: WatchdogState) -> Path:
    """Atomically persist WatchdogState to disk."""
    return atomic_write_json(Path(repo_root) / WATCHDOG_STATE_REL_PATH, state.to_dict())


# ---------------------------------------------------------------------------
# Corrupt state quarantine & endurance health receipt
# ---------------------------------------------------------------------------


def quarantine_and_repair_state_file(
    path: str | Path,
    default_payload: Mapping[str, Any],
    *,
    now_epoch: float | None = None,
) -> StateQuarantineReceipt:
    """Detect NUL/corrupt JSON state files, quarantine via atomic rename, and reconstruct."""
    target = Path(path)
    if not target.exists():
        return StateQuarantineReceipt(path=str(target), corrupted=False, reason="missing")

    try:
        raw = target.read_bytes()
    except OSError as exc:
        return StateQuarantineReceipt(path=str(target), corrupted=False, reason=f"read_error:{exc}")

    corrupt_reason: str | None = None
    if b"\x00" in raw:
        corrupt_reason = "nul_bytes"
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            corrupt_reason = f"invalid_utf8:{exc}"
        else:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                corrupt_reason = f"json_decode_error:{exc.msg}"
            else:
                if not isinstance(parsed, dict):
                    corrupt_reason = "not_a_json_object"

    if corrupt_reason is None:
        return StateQuarantineReceipt(path=str(target), corrupted=False, reason="valid")

    ts = float(now_epoch) if now_epoch is not None else time.time()
    bak_path = target.with_name(f"{target.name}.corrupt.{int(ts)}.bak")
    os.replace(target, bak_path)
    atomic_write_json(target, dict(default_payload))
    return StateQuarantineReceipt(
        path=str(target),
        corrupted=True,
        reason=corrupt_reason,
        quarantined_path=str(bak_path),
        reconstructed=True,
    )


def rescue_corrupt_daemon_states(
    repo_root: str | Path,
    *,
    now_epoch: float | None = None,
) -> list[StateQuarantineReceipt]:
    """Quarantine and reconstruct corrupt daemon or watchdog state files."""
    root = Path(repo_root)
    targets: list[tuple[Path, dict[str, Any]]] = [
        (
            root / DAEMON_STATE_REL_PATH,
            {
                "status": "recovered_from_corrupt",
                "pid": None,
                "subsystems": {},
                "recovered_utc": _utc_now_iso(),
            },
        ),
        (
            root / WATCHDOG_STATE_REL_PATH,
            WatchdogState().to_dict(),
        ),
    ]
    quarantined: list[StateQuarantineReceipt] = []
    for state_path, default_payload in targets:
        receipt = quarantine_and_repair_state_file(state_path, default_payload, now_epoch=now_epoch)
        if receipt.corrupted:
            quarantined.append(receipt)
    return quarantined


def _run_git_stdout(
    args: Sequence[str],
    cwd: Path,
    git_runner: Callable[..., Any] | None = None,
) -> str | None:
    cmd = list(args)
    try:
        if git_runner is not None:
            proc = git_runner(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=5.0, check=False)
        else:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    stdout = getattr(proc, "stdout", "")
    text = str(stdout).strip() if stdout is not None else ""
    return text or None


def emit_endurance_health_receipt(
    repo_root: str | Path,
    *,
    health: DaemonHealthReport | None = None,
    watchdog_state: WatchdogState | None = None,
    quarantined_states: Sequence[StateQuarantineReceipt] | None = None,
    git_runner: Callable[..., Any] | None = None,
    backpressure: Mapping[str, Any] | None = None,
    now_epoch: float | None = None,
    persist: bool = True,
) -> EnduranceHealthReceipt:
    """Compute and optionally persist an EnduranceHealthReceipt for overnight monitoring."""
    root = Path(repo_root)
    now_parsed = _to_finite_float(now_epoch)
    now = now_parsed if now_parsed is not None else time.time()
    report = health if health is not None else inspect_autopilot_health(root, now_epoch=now)
    state = watchdog_state if watchdog_state is not None else load_watchdog_state(root)

    last_tag = _run_git_stdout(["git", "describe", "--tags", "--abbrev=0"], root, git_runner=git_runner)
    commits_since_last_tag: int | None = None
    elapsed_since_last_release_sec: float | None = None

    if last_tag is not None:
        raw_count = _run_git_stdout(
            ["git", "rev-list", "--count", f"{last_tag}..HEAD"],
            root,
            git_runner=git_runner,
        )
        if raw_count is not None:
            try:
                commits_since_last_tag = int(raw_count)
            except ValueError:
                commits_since_last_tag = None

        raw_tag_epoch = _run_git_stdout(
            ["git", "log", "-1", "--format=%ct", last_tag],
            root,
            git_runner=git_runner,
        )
        tag_epoch = _to_finite_float(raw_tag_epoch)
        if tag_epoch is not None:
            elapsed_since_last_release_sec = max(0.0, now - tag_epoch)

    if state.circuit_open:
        zero_babysitting_status = "degraded"
    elif report.healthy:
        zero_babysitting_status = "nominal"
    else:
        zero_babysitting_status = "recovering"

    bp_source: Mapping[str, Any] | None = None
    if isinstance(backpressure, Mapping):
        bp_source = backpressure
    elif isinstance(report.details.get("backpressure"), Mapping):
        bp_source = report.details["backpressure"]

    ram_free_gb: float | None = None
    cpu_percent: float | None = None
    if bp_source is not None:
        ram_free_gb = _to_finite_float(bp_source.get("ram_free_gb"))
        if ram_free_gb is None:
            ram_free_gb = _to_finite_float(bp_source.get("free_ram_gb"))
        cpu_percent = _to_finite_float(bp_source.get("cpu_percent"))

    receipt_path = root / ENDURANCE_RECEIPT_REL_PATH
    receipt = EnduranceHealthReceipt(
        daemon_healthy=report.healthy,
        daemon_status=report.status,
        zero_babysitting_status=zero_babysitting_status,
        commits_since_last_tag=commits_since_last_tag,
        last_tag=last_tag,
        elapsed_since_last_release_sec=elapsed_since_last_release_sec,
        recovery_count=state.total_restarts,
        quarantined_state_count=len(quarantined_states) if quarantined_states else 0,
        ram_free_gb=ram_free_gb,
        cpu_percent=cpu_percent,
        receipt_path=str(receipt_path),
    )
    if persist:
        atomic_write_json(receipt_path, receipt.to_dict())
    return receipt


# ---------------------------------------------------------------------------
# Watchdog self-healing loop & facade
# ---------------------------------------------------------------------------


def ensure_autopilot_alive(
    repo_root: str | Path,
    *,
    stale_threshold_sec: float = DEFAULT_STALE_THRESHOLD_SEC,
    evict_expired_leases: bool = True,
    force_respawn: bool = False,
    dry_run: bool = False,
    backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
    backoff_max_sec: float = DEFAULT_BACKOFF_MAX_SEC,
    max_restarts_per_window: int = DEFAULT_MAX_RESTARTS_PER_WINDOW,
    window_sec: float = DEFAULT_WINDOW_SEC,
    respawn_cmd: Sequence[str] | None = None,
    spawn_fn: Callable[..., SpawnReceipt] | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    terminate_fn: Callable[[int], Any] | None = None,
    process_map: Mapping[str, Any] | None = None,
    lease_registry: Mapping[str, Mapping[str, Any]] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Reclaim expired leases and ensure the autopilot daemon is alive with backoff/circuit-breaker."""
    root = Path(repo_root)
    now_parsed = _to_finite_float(now_epoch)
    now = now_parsed if now_parsed is not None else time.time()
    window_parsed = _to_finite_float(window_sec)
    safe_window = max(0.0, window_parsed) if window_parsed is not None else DEFAULT_WINDOW_SEC
    quarantined_states: list[StateQuarantineReceipt] = []
    if not dry_run:
        quarantined_states = rescue_corrupt_daemon_states(root, now_epoch=now)
    state = load_watchdog_state(root)
    state.last_check_epoch = now

    evicted: list[LeaseEvictionReceipt] = []
    if evict_expired_leases:
        evicted = reclaim_expired_leases(
            root,
            lease_registry=lease_registry,
            process_map=process_map,
            terminate_fn=terminate_fn,
            persist=not dry_run,
        )
        if not dry_run:
            state.total_evictions += len(evicted)

    health = inspect_autopilot_health(
        root,
        stale_threshold_sec=stale_threshold_sec,
        pid_alive_fn=pid_alive_fn,
        now_epoch=now,
    )

    if health.healthy and not force_respawn:
        state.consecutive_failures = 0
        state.next_allowed_restart_epoch = 0.0
        state.circuit_open = False
        state.last_action = "healthy"
        state.last_reason = health.reason
        result: dict[str, Any] = {
            "ok": True,
            "action": "healthy",
            "health": health.to_dict(),
            "evicted_leases": [item.to_dict() for item in evicted],
            "quarantined_states": [q.to_dict() for q in quarantined_states],
            "watchdog_state": state.to_dict(),
        }
        if not dry_run:
            save_watchdog_state(root, state)
            endurance_receipt = emit_endurance_health_receipt(
                root,
                health=health,
                watchdog_state=state,
                quarantined_states=quarantined_states,
                now_epoch=now,
                persist=True,
            )
            result["endurance_receipt"] = endurance_receipt.to_dict()
        return result

    # Prune restart timestamps outside rolling window
    state.restart_timestamps = [ts for ts in state.restart_timestamps if (now - ts) <= safe_window]

    if len(state.restart_timestamps) >= max_restarts_per_window:
        state.circuit_open = True
        state.last_action = "crash_loop_circuit_open"
        state.last_reason = f"restarts_in_window_{len(state.restart_timestamps)}_reached_{max_restarts_per_window}"
        postmortem = None
        result = {
            "ok": False,
            "action": "crash_loop_circuit_open",
            "health": health.to_dict(),
            "evicted_leases": [item.to_dict() for item in evicted],
            "quarantined_states": [q.to_dict() for q in quarantined_states],
            "postmortem": postmortem,
            "watchdog_state": state.to_dict(),
        }
        if not dry_run:
            save_watchdog_state(root, state)
            postmortem = record_crash_postmortem(root, health, evicted_leases=evicted)
            result["postmortem"] = postmortem
            endurance_receipt = emit_endurance_health_receipt(
                root,
                health=health,
                watchdog_state=state,
                quarantined_states=quarantined_states,
                now_epoch=now,
                persist=True,
            )
            result["endurance_receipt"] = endurance_receipt.to_dict()
        return result

    if not force_respawn and now < state.next_allowed_restart_epoch:
        retry_after = max(0.0, state.next_allowed_restart_epoch - now)
        state.last_action = "backoff_wait"
        state.last_reason = f"retry_after_{retry_after:.1f}s"
        postmortem = None
        result = {
            "ok": False,
            "action": "backoff_wait",
            "retry_after_sec": retry_after,
            "health": health.to_dict(),
            "evicted_leases": [item.to_dict() for item in evicted],
            "quarantined_states": [q.to_dict() for q in quarantined_states],
            "postmortem": postmortem,
            "watchdog_state": state.to_dict(),
        }
        if not dry_run:
            save_watchdog_state(root, state)
            postmortem = record_crash_postmortem(root, health, evicted_leases=evicted)
            result["postmortem"] = postmortem
            endurance_receipt = emit_endurance_health_receipt(
                root,
                health=health,
                watchdog_state=state,
                quarantined_states=quarantined_states,
                now_epoch=now,
                persist=True,
            )
            result["endurance_receipt"] = endurance_receipt.to_dict()
        return result

    if dry_run:
        return {
            "ok": True,
            "action": "dry_run_respawn",
            "health": health.to_dict(),
            "evicted_leases": [item.to_dict() for item in evicted],
            "quarantined_states": [],
            "watchdog_state": state.to_dict(),
        }

    safe_base = _to_finite_float(backoff_base_sec)
    safe_max = _to_finite_float(backoff_max_sec)
    base_val = max(0.0, safe_base) if safe_base is not None else DEFAULT_BACKOFF_BASE_SEC
    max_val = max(0.0, safe_max) if safe_max is not None else DEFAULT_BACKOFF_MAX_SEC
    try:
        scaled = base_val * (2 ** state.consecutive_failures)
    except OverflowError:
        scaled = max_val
    backoff_sec = max_val if not math.isfinite(scaled) else min(max_val, scaled)
    cmd = (
        [str(part) for part in respawn_cmd]
        if respawn_cmd is not None
        else [sys.executable, "-m", "fractalpus.cli", "autopilot", "run", "--repo-root", str(root)]
    )
    spawner = spawn_fn if spawn_fn is not None else spawn_immortal_process
    receipt = spawner(cmd, cwd=str(root))

    state.consecutive_failures += 1
    state.restart_timestamps.append(now)
    state.next_allowed_restart_epoch = now + backoff_sec
    state.circuit_open = False
    if receipt.ok:
        state.total_restarts += 1
        state.last_action = "respawned"
    else:
        state.last_action = "respawn_failed"
    state.last_reason = health.reason
    save_watchdog_state(root, state)
    postmortem = record_crash_postmortem(
        root,
        health,
        respawn_receipt=receipt,
        evicted_leases=evicted,
    )
    endurance_receipt = emit_endurance_health_receipt(
        root,
        health=health,
        watchdog_state=state,
        quarantined_states=quarantined_states,
        now_epoch=now,
        persist=True,
    )
    return {
        "ok": receipt.ok,
        "action": state.last_action,
        "backoff_sec": backoff_sec,
        "health": health.to_dict(),
        "respawn_receipt": receipt.to_dict(),
        "evicted_leases": [item.to_dict() for item in evicted],
        "quarantined_states": [q.to_dict() for q in quarantined_states],
        "endurance_receipt": endurance_receipt.to_dict(),
        "postmortem": postmortem,
        "watchdog_state": state.to_dict(),
    }


class AutopilotWatchdog:
    """High-level facade for checking, reclaiming leases, and reviving the autopilot daemon."""

    def __init__(
        self,
        repo_root: str | Path,
        *,
        stale_threshold_sec: float = DEFAULT_STALE_THRESHOLD_SEC,
        backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
        backoff_max_sec: float = DEFAULT_BACKOFF_MAX_SEC,
        max_restarts_per_window: int = DEFAULT_MAX_RESTARTS_PER_WINDOW,
        window_sec: float = DEFAULT_WINDOW_SEC,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.stale_threshold_sec = stale_threshold_sec
        self.backoff_base_sec = backoff_base_sec
        self.backoff_max_sec = backoff_max_sec
        self.max_restarts_per_window = max_restarts_per_window
        self.window_sec = window_sec

    def check(
        self,
        *,
        pid_alive_fn: Callable[[int], bool] | None = None,
        now_epoch: float | None = None,
    ) -> DaemonHealthReport:
        return inspect_autopilot_health(
            self.repo_root,
            stale_threshold_sec=self.stale_threshold_sec,
            pid_alive_fn=pid_alive_fn,
            now_epoch=now_epoch,
        )

    def reclaim_leases(
        self,
        *,
        daemon_state_path: str | Path | None = None,
        lease_registry: Mapping[str, Mapping[str, Any]] | None = None,
        process_map: Mapping[str, Any] | None = None,
        terminate_fn: Callable[[int], Any] | None = None,
        now_utc: str | None = None,
        persist: bool = True,
        verify_process_identity_fn: Callable[[int, Mapping[str, Any]], Any] | None = None,
        expected_lease_generation: int | str | None = None,
        process_identity_map: Mapping[int | str, Mapping[str, Any]] | None = None,
    ) -> list[LeaseEvictionReceipt]:
        return reclaim_expired_leases(
            self.repo_root,
            daemon_state_path=daemon_state_path,
            lease_registry=lease_registry,
            process_map=process_map,
            terminate_fn=terminate_fn,
            now_utc=now_utc,
            persist=persist,
            verify_process_identity_fn=verify_process_identity_fn,
            expected_lease_generation=expected_lease_generation,
            process_identity_map=process_identity_map,
        )

    def ensure_alive(self, **kwargs: Any) -> dict[str, Any]:
        params: dict[str, Any] = {
            "stale_threshold_sec": self.stale_threshold_sec,
            "backoff_base_sec": self.backoff_base_sec,
            "backoff_max_sec": self.backoff_max_sec,
            "max_restarts_per_window": self.max_restarts_per_window,
            "window_sec": self.window_sec,
        }
        params.update(kwargs)
        return ensure_autopilot_alive(self.repo_root, **params)

    def status(self, limit: int = 20) -> dict[str, Any]:
        health = self.check()
        watchdog_state = load_watchdog_state(self.repo_root)
        postmortem_path = self.repo_root / POSTMORTEM_REL_PATH
        recent_postmortems: list[dict[str, Any]] = []
        if postmortem_path.exists() and limit > 0:
            try:
                lines = postmortem_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in lines:
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    recent_postmortems.append(item)
            recent_postmortems = recent_postmortems[-limit:]
        return {
            "health": health.to_dict(),
            "watchdog_state": watchdog_state.to_dict(),
            "recent_postmortems": recent_postmortems,
        }


__all__ = [
    "DAEMON_STATE_REL_PATH",
    "DEFAULT_BACKOFF_BASE_SEC",
    "DEFAULT_BACKOFF_MAX_SEC",
    "DEFAULT_CPU_LOAD_THRESHOLD",
    "DEFAULT_GH_TIMEOUT_BASE_SEC",
    "DEFAULT_GH_TIMEOUT_LOAD_FLOOR_SEC",
    "DEFAULT_MAX_RESTARTS_PER_WINDOW",
    "DEFAULT_RAM_HEADROOM_GB",
    "DEFAULT_STALE_THRESHOLD_SEC",
    "DEFAULT_WINDOW_SEC",
    "ENDURANCE_RECEIPT_REL_PATH",
    "POSTMORTEM_REL_PATH",
    "WATCHDOG_STATE_REL_PATH",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "WIN32_ERROR_ACCESS_DENIED",
    "AutopilotWatchdog",
    "DaemonHealthReport",
    "EnduranceHealthReceipt",
    "LeaseEvictionReceipt",
    "LoadAwareTimeoutConfig",
    "SpawnReceipt",
    "StateQuarantineReceipt",
    "WatchdogState",
    "append_jsonl",
    "atomic_write_json",
    "check_process_in_job",
    "classify_daemon_failure",
    "emit_endurance_health_receipt",
    "ensure_autopilot_alive",
    "inspect_autopilot_health",
    "is_pid_alive",
    "load_watchdog_state",
    "quarantine_and_repair_state_file",
    "reclaim_expired_leases",
    "record_crash_postmortem",
    "rescue_corrupt_daemon_states",
    "resolve_gh_timeout_seconds",
    "save_watchdog_state",
    "spawn_immortal_process",
    "terminate_process_tree",
]
