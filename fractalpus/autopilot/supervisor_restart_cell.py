"""Pure-stdlib daemon restart, PID liveness, backoff, and stale-lock cleanup cell.

Extracted from ``fractalpus.autopilot.daemon_supervisor`` via Strangler-Fig so
health probing, exponential restart backoff, exact-PID termination, and stale
PID/lock cleanup live in an isolated, circular-import-free stdlib module.

Hard invariants:
- Pure Python stdlib only (no third-party packages, no ``daemon_supervisor`` import).
- Exact numeric PID kills only (``taskkill /PID <pid>`` on Windows, ``os.kill``
  / ``os.killpg`` on POSIX). Image-name kills (``pkill``, ``taskkill /IM``) are
  never invoked.
- Zero invented concurrency or worker caps; backoff only bounds retry delay to
  prevent busy-spinning during crash loops.
"""

from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import random
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

MAX_VALID_PID: int = 0x7FFFFFFF
_WIN32_ERROR_ACCESS_DENIED: int = 5
_WIN32_ERROR_INVALID_PARAMETER: int = 87
_WIN32_STILL_ACTIVE: int = 259
_WIN32_PROCESS_QUERY_LIMITED_INFORMATION: int = 0x1000
_WIN32_CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
DEFAULT_AUTOPILOT_MARKERS: tuple[str, ...] = ("fractalpus", "autopilot")

_LOG = logging.getLogger(__name__)


def parse_valid_pid(value: Any) -> int | None:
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
    if pid <= 0 or pid > MAX_VALID_PID:
        return None
    return pid


def require_finite_float(name: str, value: Any, *, min_value: float = 0.0) -> float:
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


def _default_silent_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": _WIN32_CREATE_NO_WINDOW}
    return {}


def is_pid_alive_cross_os(pid: Any) -> bool:
    """Cross-OS PID liveness probe using pure stdlib APIs.

    Returns ``False`` for invalid, bool, non-positive, or out-of-range PIDs.
    Treats ``PermissionError`` / Win32 ``ERROR_ACCESS_DENIED`` as alive because
    the OS confirmed the PID exists.
    """
    valid_pid = parse_valid_pid(pid)
    if valid_pid is None:
        return False

    if sys.platform == "win32":
        return _is_pid_alive_win32(valid_pid)
    return _is_pid_alive_posix(valid_pid)


def _is_pid_alive_posix(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_pid_alive_win32(pid: int) -> bool:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return _is_pid_alive_posix(pid)
    kernel32 = windll.kernel32
    handle = kernel32.OpenProcess(_WIN32_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = kernel32.GetLastError()
        if err == _WIN32_ERROR_ACCESS_DENIED:
            return True
        if err == _WIN32_ERROR_INVALID_PARAMETER:
            return False
        return False
    try:
        exit_code = ctypes.c_ulong(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            err = kernel32.GetLastError()
            return err == _WIN32_ERROR_ACCESS_DENIED
        return exit_code.value == _WIN32_STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True)
class RestartBackoffPolicy:
    """Bounded exponential restart backoff policy for daemon crash loops."""

    base_delay_sec: float = 0.5
    max_delay_sec: float = 60.0
    multiplier: float = 2.0
    jitter_fraction: float = 0.2
    healthy_reset_sec: float = 60.0

    def __post_init__(self) -> None:
        base = require_finite_float("base_delay_sec", self.base_delay_sec, min_value=0.05)
        maximum = require_finite_float("max_delay_sec", self.max_delay_sec, min_value=base)
        mult = require_finite_float("multiplier", self.multiplier, min_value=1.0)
        jitter = require_finite_float("jitter_fraction", self.jitter_fraction, min_value=0.0)
        jitter = min(1.0, jitter)
        healthy = require_finite_float("healthy_reset_sec", self.healthy_reset_sec, min_value=0.0)
        object.__setattr__(self, "base_delay_sec", base)
        object.__setattr__(self, "max_delay_sec", maximum)
        object.__setattr__(self, "multiplier", mult)
        object.__setattr__(self, "jitter_fraction", jitter)
        object.__setattr__(self, "healthy_reset_sec", healthy)


def compute_restart_backoff_seconds(
    consecutive_failures: int,
    *,
    policy: RestartBackoffPolicy | None = None,
    last_uptime_sec: float | None = None,
    rng: Callable[[float, float], float] | None = None,
) -> float:
    """Compute bounded exponential restart delay in seconds.

    Resets to ``0.0`` when ``consecutive_failures <= 0`` or when the previous
    process stayed healthy for at least ``policy.healthy_reset_sec``.
    """
    cfg = policy or RestartBackoffPolicy()
    if last_uptime_sec is not None:
        uptime = require_finite_float("last_uptime_sec", last_uptime_sec, min_value=0.0)
        if uptime >= cfg.healthy_reset_sec:
            return 0.0
    failures = int(consecutive_failures)
    if failures <= 0:
        return 0.0
    exponent = min(failures - 1, 64)
    raw = cfg.base_delay_sec * (cfg.multiplier**exponent)
    capped = min(cfg.max_delay_sec, raw)
    if cfg.jitter_fraction <= 0.0:
        return max(cfg.base_delay_sec, capped)
    sample = rng if rng is not None else random.uniform
    low = max(cfg.base_delay_sec, capped * (1.0 - cfg.jitter_fraction))
    high = min(cfg.max_delay_sec, capped * (1.0 + cfg.jitter_fraction))
    if high < low:
        return low
    return float(sample(low, high))


@dataclass
class RestartBackoffState:
    """Mutable tracker for consecutive daemon crashes and exponential backoff."""

    consecutive_failures: int = 0
    last_failure_ts: float | None = None
    last_start_ts: float | None = None

    def record_start(self, now_ts: float) -> None:
        self.last_start_ts = require_finite_float("now_ts", now_ts, min_value=0.0)

    def record_healthy_uptime(
        self,
        uptime_sec: float,
        *,
        policy: RestartBackoffPolicy | None = None,
    ) -> bool:
        """Reset failure count if ``uptime_sec`` meets ``healthy_reset_sec``."""
        cfg = policy or RestartBackoffPolicy()
        uptime = require_finite_float("uptime_sec", uptime_sec, min_value=0.0)
        if uptime >= cfg.healthy_reset_sec:
            self.consecutive_failures = 0
            return True
        return False

    def record_failure(
        self,
        now_ts: float,
        *,
        policy: RestartBackoffPolicy | None = None,
        rng: Callable[[float, float], float] | None = None,
    ) -> float:
        """Record a crash, auto-resetting if prior uptime was healthy, and return delay."""
        ts = require_finite_float("now_ts", now_ts, min_value=0.0)
        if self.last_start_ts is not None and ts >= self.last_start_ts:
            self.record_healthy_uptime(ts - self.last_start_ts, policy=policy)
        self.consecutive_failures += 1
        self.last_failure_ts = ts
        return compute_restart_backoff_seconds(
            self.consecutive_failures,
            policy=policy,
            rng=rng,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def exact_pid_kill(
    pid: Any,
    *,
    sig: int | None = None,
    platform: str | None = None,
    runner: Callable[..., Any] | None = None,
    kill_fn: Callable[[int, int], Any] | None = None,
) -> dict[str, Any]:
    """Terminate a single validated numeric PID without image-name kills."""
    valid_pid = parse_valid_pid(pid)
    if valid_pid is None:
        return {"ok": False, "pid": None, "killed": False, "reason": "invalid_pid"}

    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        run_cmd = runner if runner is not None else subprocess.run
        cmd = ["taskkill", "/F", "/PID", str(valid_pid)]
        try:
            result = run_cmd(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
                **_default_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "ok": False,
                "pid": valid_pid,
                "killed": False,
                "reason": f"taskkill_error:{type(exc).__name__}",
                "command": cmd,
            }
        rc = getattr(result, "returncode", 1)
        killed = rc == 0
        return {
            "ok": killed,
            "pid": valid_pid,
            "killed": killed,
            "reason": "killed" if killed else f"taskkill_rc_{rc}",
            "command": cmd,
        }

    target_sig = sig if sig is not None else signal.SIGTERM
    do_kill = kill_fn if kill_fn is not None else os.kill
    try:
        do_kill(valid_pid, target_sig)
    except ProcessLookupError:
        return {"ok": False, "pid": valid_pid, "killed": False, "reason": "process_not_found"}
    except PermissionError:
        return {"ok": False, "pid": valid_pid, "killed": False, "reason": "permission_denied"}
    except OSError as exc:
        return {
            "ok": False,
            "pid": valid_pid,
            "killed": False,
            "reason": f"os_error:{type(exc).__name__}",
        }
    return {"ok": True, "pid": valid_pid, "killed": True, "reason": "killed"}


def terminate_process_tree(
    proc: Any,
    *,
    subprocess_kwargs_fn: Callable[[], dict[str, Any]] | None = None,
) -> bool:
    """Force-terminate a child subprocess (and its process tree) by exact numeric PID."""
    if proc is None:
        return False
    poll_fn = getattr(proc, "poll", None)
    if callable(poll_fn) and poll_fn() is not None:
        return False
    pid = parse_valid_pid(getattr(proc, "pid", None))
    extra_kwargs = (
        subprocess_kwargs_fn()
        if subprocess_kwargs_fn is not None
        else _default_silent_subprocess_kwargs()
    )
    try:
        if os.name == "nt" and pid is not None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                    **extra_kwargs,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                _LOG.debug("taskkill failed for PID %s: %s", pid, exc)
        elif os.name != "nt" and pid is not None:
            try:
                pgid = os.getpgid(pid)
                if pgid != os.getpgrp():
                    os.killpg(pgid, signal.SIGTERM)
                    time.sleep(0.1)
                    if callable(poll_fn) and poll_fn() is None:
                        os.killpg(pgid, signal.SIGKILL)
            except OSError as exc:
                _LOG.debug("killpg failed for PID %s: %s", pid, exc)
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


def is_autopilot_process(
    pid: Any,
    *,
    identity_fn: Callable[[int], Any] | None = None,
    expected_markers: Sequence[str] = DEFAULT_AUTOPILOT_MARKERS,
) -> bool | None:
    """Verify whether ``pid`` belongs to a Fractalpus autopilot process."""
    valid_pid = parse_valid_pid(pid)
    if valid_pid is None or identity_fn is None:
        return None
    identity = identity_fn(valid_pid)
    if identity is None:
        return None
    cmdline = str(getattr(identity, "cmdline_str", "") or "").lower()
    if not cmdline.strip():
        return None
    return all(marker in cmdline for marker in expected_markers)


def terminate_pid(
    pid: Any,
    *,
    lock_data: Mapping[str, Any] | None = None,
    expected_repo_dir: Path | str | None = None,
    identity_fn: Callable[[int], Any] | None = None,
    verify_ownership_fn: Callable[..., tuple[bool, str]] | None = None,
    psutil_module: Any = None,
) -> bool:
    """Best-effort graceful termination of another process with PID reuse guard."""
    valid_pid = parse_valid_pid(pid)
    if valid_pid is None or valid_pid == os.getpid():
        return False
    if (lock_data is not None or expected_repo_dir is not None) and verify_ownership_fn is not None:
        ok, reason = verify_ownership_fn(
            valid_pid,
            lock_data,
            expected_repo_dir=expected_repo_dir,
            identity_fn=identity_fn,
        )
        if not ok:
            _LOG.warning(
                "Refusing to terminate PID %d: %s (PID ownership guard)",
                valid_pid,
                reason,
            )
            return False
    elif is_autopilot_process(valid_pid, identity_fn=identity_fn) is False:
        _LOG.warning(
            "Refusing to terminate PID %d: process cmdline does not match fractalpus autopilot (PID reuse guard)",
            valid_pid,
        )
        return False
    if psutil_module is not None:
        try:
            proc = psutil_module.Process(valid_pid)
            proc.terminate()
            return True
        except (OSError, ValueError, getattr(psutil_module, "Error", OSError)) as exc:
            _LOG.debug("psutil terminate failed for PID %s: %s", valid_pid, exc)
    if os.name == "nt":
        return False
    try:
        sig = getattr(signal, "SIGTERM", signal.SIGINT)
        os.kill(valid_pid, sig)
        return True
    except OSError:
        return False


def read_pid_lock_file(pid_path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read and parse a PID lock file, returning ``(data, reason)``.

    Accepts JSON objects containing ``pid`` or plain integer text files.
    """
    if not pid_path.is_file():
        return None, "missing"
    try:
        raw = pid_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"read_error:{type(exc).__name__}"
    stripped = raw.strip()
    if not stripped:
        return None, "empty"
    if stripped.isascii() and stripped.isdigit():
        pid = parse_valid_pid(stripped)
        if pid is None:
            return None, "invalid_pid"
        return {"pid": pid}, "ok"
    try:
        parsed = json.loads(stripped)
    except (ValueError, TypeError):
        return None, "corrupt"
    if not isinstance(parsed, dict):
        return None, "corrupt"
    pid = parse_valid_pid(parsed.get("pid"))
    if pid is None:
        return None, "invalid_pid"
    data = dict(parsed)
    data["pid"] = pid
    return data, "ok"


def cleanup_stale_pid_lock(
    pid_path: Path,
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Remove ``pid_path`` if it is empty, corrupt, or points to a dead PID.

    Preserves the lock file when the recorded PID is currently alive.
    """
    alive_fn = pid_alive_fn if pid_alive_fn is not None else is_pid_alive_cross_os
    data, read_reason = read_pid_lock_file(pid_path)
    if read_reason == "missing":
        return {"removed": False, "reason": "missing", "pid": None, "alive": False}
    if data is None:
        try:
            pid_path.unlink(missing_ok=True)
        except OSError as exc:
            return {
                "removed": False,
                "reason": f"unlink_error:{type(exc).__name__}",
                "pid": None,
                "alive": False,
            }
        return {"removed": True, "reason": read_reason, "pid": None, "alive": False}

    pid = int(data["pid"])
    if alive_fn(pid):
        return {"removed": False, "reason": "alive", "pid": pid, "alive": True}

    try:
        pid_path.unlink(missing_ok=True)
    except OSError as exc:
        return {
            "removed": False,
            "reason": f"unlink_error:{type(exc).__name__}",
            "pid": pid,
            "alive": False,
        }
    return {"removed": True, "reason": "dead_pid", "pid": pid, "alive": False}


def probe_daemon_health(
    pid_path: Path,
    status_path: Path | None = None,
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Probe daemon lock and optional status file without mutating disk state."""
    alive_fn = pid_alive_fn if pid_alive_fn is not None else is_pid_alive_cross_os
    lock_data, read_reason = read_pid_lock_file(pid_path)
    pid = int(lock_data["pid"]) if lock_data is not None else None
    alive = bool(pid is not None and alive_fn(pid))
    status_data: dict[str, Any] = {}
    if status_path is not None and status_path.is_file():
        try:
            loaded = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                status_data = loaded
        except (OSError, ValueError, TypeError):
            status_data = {}
    state = "running" if alive else ("missing" if read_reason == "missing" else "stale")
    return {
        "pid": pid,
        "alive": alive,
        "state": state,
        "lock_reason": read_reason,
        "started_utc": status_data.get("started_utc") or (lock_data or {}).get("started_utc"),
        "last_tick_utc": status_data.get("last_tick_utc"),
        "tick_count": int(status_data.get("tick_count") or 0),
        "status": str(status_data.get("status") or ("running" if alive else "stopped")),
    }


def cleanup_orphan_pids(
    pids: Sequence[Any],
    *,
    protected_pids: set[int] | None = None,
    kill_fn: Callable[[int], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attempt exact-PID cleanup on candidate orphan PIDs while skipping invalid/protected IDs."""
    protected = set(protected_pids or ())
    protected.add(os.getpid())
    do_kill = kill_fn if kill_fn is not None else exact_pid_kill
    results: list[dict[str, Any]] = []
    killed_count = 0
    skipped_count = 0
    for candidate in pids:
        valid_pid = parse_valid_pid(candidate)
        if valid_pid is None:
            results.append({"pid": None, "ok": False, "killed": False, "reason": "invalid_pid"})
            skipped_count += 1
            continue
        if valid_pid in protected:
            results.append(
                {"pid": valid_pid, "ok": False, "killed": False, "reason": "protected_pid"}
            )
            skipped_count += 1
            continue
        receipt = do_kill(valid_pid)
        results.append(receipt)
        if receipt.get("killed"):
            killed_count += 1
    return {
        "killed_count": killed_count,
        "skipped_count": skipped_count,
        "results": results,
    }


__all__ = [
    "DEFAULT_AUTOPILOT_MARKERS",
    "MAX_VALID_PID",
    "RestartBackoffPolicy",
    "RestartBackoffState",
    "cleanup_orphan_pids",
    "cleanup_stale_pid_lock",
    "compute_restart_backoff_seconds",
    "exact_pid_kill",
    "is_autopilot_process",
    "is_pid_alive_cross_os",
    "parse_valid_pid",
    "probe_daemon_health",
    "read_pid_lock_file",
    "require_finite_float",
    "terminate_pid",
    "terminate_process_tree",
]
