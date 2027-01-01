"""Self-healing Heartbeat Watchdog v2 & Windows-detached autopilot launcher.

Provides:
- True Windows process-group + handle detachment (``DETACHED_PROCESS |
  CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB`` with graceful fallback
  to ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`` inside restricted Job
  Objects), ``stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL, close_fds=True``.
- Atomic stale/corrupt PID file cleanup and atomic PID/state persistence.
- Honest OS-verified live PID + tick latency reporting for ``autopilot status``.
- Self-healing crash auto-restart with bounded exponential backoff.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    psutil = None

from fractalpus.subprocess_utils import (
    windows_pythonw_executable,
    windows_silent_subprocess_kwargs,
)

WIN32_DETACHED_PROCESS: int = int(getattr(subprocess, "DETACHED_PROCESS", 0x00000008))
WIN32_CREATE_NEW_PROCESS_GROUP: int = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))
WIN32_CREATE_BREAKAWAY_FROM_JOB: int = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000))
WIN32_STILL_ACTIVE: int = 259
WIN32_PROCESS_QUERY_LIMITED_INFORMATION: int = 0x1000


def _utc_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_epoch(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write JSON via same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def is_pid_alive_os(pid: int) -> bool:
    """Verify whether ``pid`` is genuinely alive via OS process inspection."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if psutil is not None:
        try:
            if not psutil.pid_exists(pid):
                return False
            proc = psutil.Process(pid)
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except (OSError, ValueError, getattr(psutil, "Error", OSError)):
            return False
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(WIN32_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == WIN32_STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _atomic_unlink(path: Path) -> bool:
    """Remove ``path`` safely, tolerating races where it was already removed."""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def clean_stale_pid_file(
    pid_path: Path,
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Inspect ``pid_path`` and atomically remove it if corrupt, empty, or pointing to a dead PID."""
    alive_fn = pid_alive_fn or is_pid_alive_os
    if not pid_path.exists():
        return {"cleaned": False, "reason": "missing", "pid": None, "stale_pid": None, "data": None}
    try:
        raw_text = pid_path.read_text(encoding="utf-8").strip()
    except OSError:
        _atomic_unlink(pid_path)
        return {"cleaned": True, "reason": "unreadable", "pid": None, "stale_pid": None, "data": None}

    if not raw_text:
        _atomic_unlink(pid_path)
        return {"cleaned": True, "reason": "empty", "pid": None, "stale_pid": None, "data": None}

    data: dict[str, Any] | None = None
    pid: int | None = None
    try:
        parsed = json.loads(raw_text)
        if isinstance(parsed, dict):
            data = parsed
            raw_pid = parsed.get("pid")
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
                pid = raw_pid
        elif isinstance(parsed, int) and not isinstance(parsed, bool) and parsed > 0:
            pid = parsed
            data = {"pid": pid}
    except ValueError:
        if raw_text.isdigit() and int(raw_text) > 0:
            pid = int(raw_text)
            data = {"pid": pid}

    if pid is None:
        _atomic_unlink(pid_path)
        return {"cleaned": True, "reason": "corrupt", "pid": None, "stale_pid": None, "data": None}

    if not alive_fn(pid):
        _atomic_unlink(pid_path)
        return {"cleaned": True, "reason": "dead_pid", "pid": None, "stale_pid": pid, "data": data}

    return {"cleaned": False, "reason": "alive", "pid": pid, "stale_pid": None, "data": data}


def spawn_detached_autopilot(
    cmd: Sequence[str],
    *,
    cwd: Path | str,
    platform: str | None = None,
    popen_fn: Callable[..., Any] | None = None,
    silent_no_window: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """Spawn the autopilot daemon with full Windows handle & Job detachment.

    Never passes parent stdout/stderr pipes to the child process.
    """
    target_platform = platform if platform is not None else sys.platform
    launcher = popen_fn or subprocess.Popen
    base_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }

    if target_platform == "win32":
        primary_flags = (
            WIN32_DETACHED_PROCESS
            | WIN32_CREATE_NEW_PROCESS_GROUP
            | WIN32_CREATE_BREAKAWAY_FROM_JOB
        )
        fallback_flags = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP
        fallback_used = False
        fallback_reason: str | None = None
        if silent_no_window:
            primary_silent = windows_silent_subprocess_kwargs(
                creationflags=primary_flags,
                platform=target_platform,
            )
            fallback_silent = windows_silent_subprocess_kwargs(
                creationflags=fallback_flags,
                platform=target_platform,
            )
            used_flags = int(primary_silent.get("creationflags", primary_flags))
            try:
                proc = launcher(cmd, **base_kwargs, **primary_silent)
            except (PermissionError, OSError) as exc:
                used_flags = int(fallback_silent.get("creationflags", fallback_flags))
                fallback_used = True
                fallback_reason = f"{type(exc).__name__}: {exc}"
                proc = launcher(cmd, **base_kwargs, **fallback_silent)
        else:
            used_flags = primary_flags
            try:
                proc = launcher(cmd, **base_kwargs, creationflags=primary_flags)
            except (PermissionError, OSError) as exc:
                used_flags = fallback_flags
                fallback_used = True
                fallback_reason = f"{type(exc).__name__}: {exc}"
                proc = launcher(cmd, **base_kwargs, creationflags=fallback_flags)
        return proc, {
            "detached": True,
            "creationflags": used_flags,
            "breakaway_requested": True,
            "breakaway_fallback_used": fallback_used,
            "breakaway_fallback_reason": fallback_reason,
        }

    proc = launcher(cmd, **base_kwargs, start_new_session=True)
    return proc, {
        "detached": True,
        "creationflags": 0,
        "breakaway_requested": False,
        "breakaway_fallback_used": False,
        "breakaway_fallback_reason": None,
    }


def redirect_daemon_stdio_to_log(log_path: Path) -> Path:
    """Redirect daemon stdout/stderr solely to ``log_path`` (never parent pipes)."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    fh = log_path.open("a", encoding="utf-8", buffering=1)
    sys.stdout = fh
    sys.stderr = fh
    return log_path


def inspect_honest_autopilot_status(
    repo_dir: Path,
    *,
    supervisor_status: Mapping[str, Any],
    pid_path: Path,
    status_path: Path,
    pid_alive_fn: Callable[[int], bool] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Enrich supervisor status with atomic stale-PID cleanup, OS-verified PID, and tick latency."""
    alive_fn = pid_alive_fn or is_pid_alive_os
    now = now_ts if now_ts is not None else time.time()

    pid_check = clean_stale_pid_file(pid_path, pid_alive_fn=alive_fn)
    live_pid = pid_check.get("pid")
    alive = live_pid is not None

    result = dict(supervisor_status)
    result["pid"] = live_pid
    result["alive"] = alive
    result["stale_pid_cleaned"] = bool(pid_check.get("cleaned"))
    if pid_check.get("stale_pid") is not None:
        result["cleaned_stale_pid"] = pid_check["stale_pid"]
    if not alive and str(result.get("status") or "") == "running":
        result["status"] = "stopped"

    raw_status: dict[str, Any] = {}
    if status_path.is_file():
        try:
            parsed = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                raw_status = parsed
        except (OSError, ValueError, TypeError):
            raw_status = {}

    last_tick_utc = result.get("last_tick_utc") or raw_status.get("last_tick_utc")
    last_tick_epoch = _parse_iso_epoch(last_tick_utc)
    last_tick_age_sec = (
        round(max(0.0, now - last_tick_epoch), 3) if last_tick_epoch is not None else None
    )
    raw_tick_count = result.get("tick_count")
    if raw_tick_count is None:
        raw_tick_count = raw_status.get("tick_count")
    try:
        tick_count_int = int(raw_tick_count) if raw_tick_count is not None else 0
    except (TypeError, ValueError):
        tick_count_int = 0
    subsystems_starved = tick_count_int <= 0

    raw_duration_ms = raw_status.get("duration_ms")
    if isinstance(raw_duration_ms, (int, float)) and not isinstance(raw_duration_ms, bool):
        tick_latency_ms: float | None = round(float(raw_duration_ms), 2)
    else:
        tick_latency_ms = None

    result["subsystems_starved"] = subsystems_starved
    result["tick_latency_ms"] = tick_latency_ms
    result["last_tick_age_sec"] = last_tick_age_sec
    result["log_path"] = str(repo_dir / ".ops" / "autopilot.log")
    return result


class HeartbeatWatchdogV2:
    """Self-healing watchdog for the autopilot daemon with bounded exponential backoff."""

    def __init__(
        self,
        repo_dir: Path | str,
        *,
        base_backoff_sec: float = 1.0,
        max_backoff_sec: float = 60.0,
        max_heartbeat_stale_sec: float = 180.0,
        pid_alive_fn: Callable[[int], bool] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).expanduser().resolve()
        self.ops_dir = self.repo_dir / ".ops"
        self.pid_path = self.ops_dir / "autopilot_daemon.pid"
        self.status_path = self.ops_dir / "autopilot_daemon.json"
        self.state_path = self.ops_dir / "autopilot" / "watchdog_v2_state.json"
        self.log_path = self.ops_dir / "autopilot.log"
        self.base_backoff_sec = max(0.1, float(base_backoff_sec))
        self.max_backoff_sec = max(self.base_backoff_sec, float(max_backoff_sec))
        self.max_heartbeat_stale_sec = max(0.0, float(max_heartbeat_stale_sec))
        self._pid_alive = pid_alive_fn or is_pid_alive_os
        self._clock = clock or time.time

    def _load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {"consecutive_restarts": 0, "last_restart_ts": 0.0}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError, TypeError):
            return {"consecutive_restarts": 0, "last_restart_ts": 0.0}
        return {"consecutive_restarts": 0, "last_restart_ts": 0.0}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        atomic_write_json(self.state_path, state)

    def next_backoff_sec(self, consecutive_restarts: int) -> float:
        exponent = max(0, min(int(consecutive_restarts), 10))
        return round(min(self.max_backoff_sec, self.base_backoff_sec * (2**exponent)), 3)

    def _heartbeat_age_sec(self, now: float) -> float | None:
        if not self.status_path.is_file():
            return None
        try:
            raw = json.loads(self.status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(raw, dict):
            return None
        last_tick_epoch = _parse_iso_epoch(raw.get("last_tick_utc"))
        if last_tick_epoch is None:
            return None
        return round(max(0.0, now - last_tick_epoch), 3)

    def check_and_heal(
        self,
        *,
        spawn_fn: Callable[[], dict[str, Any]] | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Verify daemon health (PID + heartbeat freshness), clean stale PID files, and auto-restart."""
        now = self._clock()
        pid_check = clean_stale_pid_file(self.pid_path, pid_alive_fn=self._pid_alive)
        state = self._load_state()
        heartbeat_age_sec = self._heartbeat_age_sec(now)
        heartbeat_stale = (
            self.max_heartbeat_stale_sec > 0.0
            and heartbeat_age_sec is not None
            and heartbeat_age_sec > self.max_heartbeat_stale_sec
        )

        if pid_check.get("pid") is not None and not heartbeat_stale:
            if state.get("consecutive_restarts", 0) != 0:
                state["consecutive_restarts"] = 0
                state["last_healthy_utc"] = _utc_iso(now)
                self._save_state(state)
            return {
                "ok": True,
                "action": "healthy",
                "pid": pid_check["pid"],
                "alive": True,
                "stale_pid_cleaned": False,
                "last_tick_age_sec": heartbeat_age_sec,
            }

        consecutive = int(state.get("consecutive_restarts", 0) or 0)
        last_restart_ts = float(state.get("last_restart_ts", 0.0) or 0.0)
        backoff_sec = self.next_backoff_sec(consecutive) if consecutive > 0 else 0.0
        elapsed = max(0.0, now - last_restart_ts)

        if not force and backoff_sec > 0.0 and elapsed < backoff_sec:
            return {
                "ok": True,
                "action": "backoff_wait",
                "pid": pid_check.get("pid"),
                "alive": pid_check.get("pid") is not None,
                "stale_pid_cleaned": bool(pid_check.get("cleaned")),
                "stale_heartbeat": heartbeat_stale,
                "last_tick_age_sec": heartbeat_age_sec,
                "backoff_remaining_sec": round(backoff_sec - elapsed, 3),
                "consecutive_restarts": consecutive,
            }

        if spawn_fn is None:
            cmd = [
                windows_pythonw_executable(sys.executable),
                "-B",
                "-m",
                "fractalpus.cli",
                "autopilot",
                "start",
                "--foreground",
                "--detached-log",
                "--repo",
                str(self.repo_dir),
            ]
            proc, telemetry = spawn_detached_autopilot(
                cmd,
                cwd=self.repo_dir,
                silent_no_window=True,
            )
            spawn_result: dict[str, Any] = {
                "ok": True,
                "pid": proc.pid,
                **telemetry,
            }
        else:
            spawn_result = dict(spawn_fn())

        new_state = {
            "consecutive_restarts": consecutive + 1,
            "last_restart_ts": now,
            "last_restart_utc": _utc_iso(now),
            "last_pid": spawn_result.get("pid"),
            "last_backoff_sec": self.next_backoff_sec(consecutive + 1),
        }
        self._save_state(new_state)

        return {
            "ok": bool(spawn_result.get("ok", True)),
            "action": "restarted",
            "reason": "stale_heartbeat" if heartbeat_stale else "dead_or_missing_pid",
            "pid": spawn_result.get("pid"),
            "alive": self._pid_alive(int(spawn_result["pid"]))
            if isinstance(spawn_result.get("pid"), int)
            else False,
            "stale_pid_cleaned": bool(pid_check.get("cleaned")),
            "cleaned_stale_pid": pid_check.get("stale_pid"),
            "stale_heartbeat": heartbeat_stale,
            "last_tick_age_sec": heartbeat_age_sec,
            "consecutive_restarts": consecutive + 1,
            "next_backoff_sec": new_state["last_backoff_sec"],
        }


__all__ = [
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_DETACHED_PROCESS",
    "HeartbeatWatchdogV2",
    "atomic_write_json",
    "clean_stale_pid_file",
    "inspect_honest_autopilot_status",
    "is_pid_alive_os",
    "redirect_daemon_stdio_to_log",
    "spawn_detached_autopilot",
]
