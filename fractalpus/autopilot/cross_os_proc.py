"""Cross-OS process detachment, atomic PID/lockfile ownership, and bounded crash-restart self-healing.

Pure Python stdlib with optional ``psutil`` enrichment (degrades gracefully when
``psutil`` is absent or process inspection raises access denied).
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import math
import os
import random
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import (
    WIN32_DETACHED_PROCESS,
    analyze_process_tree_hygiene,
    validate_exact_numeric_pid,
    windows_silent_subprocess_kwargs,
)

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    psutil = None

WIN32_CREATE_NEW_PROCESS_GROUP: int = int(
    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
)
WIN32_CREATE_BREAKAWAY_FROM_JOB: int = int(
    getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
)
WIN32_ERROR_ACCESS_DENIED: int = 5
WIN32_STILL_ACTIVE: int = 259
WIN32_PROCESS_QUERY_LIMITED_INFORMATION: int = 0x1000

DEFAULT_AUTOPILOT_MARKERS: tuple[str, ...] = ("fractalpus", "autopilot")
DEFAULT_CREATE_TIME_TOLERANCE_SEC: float = 2.0
STALE_LOCK_STATUSES: frozenset[str] = frozenset(
    {
        "dead_pid",
        "empty_pid_lock",
        "corrupt_pid_lock",
        "pid_reused_create_time_mismatch",
        "pid_reused_cmdline_mismatch",
        "pid_reused_repo_mismatch",
    }
)


def _require_finite_float(
    value: Any,
    name: str,
    *,
    minimum: float | None = None,
) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not bool")  # noqa: TRY004
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if minimum is not None and num < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {num!r}")
    return num


def utc_iso(ts: float | None = None) -> str:
    """Format an epoch timestamp as compact UTC ISO-8601 (``...Z``)."""
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ProcessIdentity:
    """Snapshot of a live OS process identity used for PID-reuse detection."""

    pid: int
    create_time: float | None = None
    cmdline: tuple[str, ...] = ()

    @property
    def cmdline_str(self) -> str:
        return " ".join(self.cmdline)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": self.pid,
            "create_time": self.create_time,
            "cmdline": list(self.cmdline),
        }


@dataclass(frozen=True)
class PIDLockInspection:
    """Structured inspection result for a PID lockfile."""

    status: str
    path: str
    pid: int | None = None
    alive: bool = False
    data: dict[str, Any] | None = None
    live_identity: ProcessIdentity | None = None
    reason: str = "none"

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def is_stale(self) -> bool:
        return self.status in STALE_LOCK_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "path": self.path,
            "pid": self.pid,
            "alive": self.alive,
            "reason": self.reason,
            "is_active": self.is_active,
            "is_stale": self.is_stale,
            "data": dict(self.data) if self.data is not None else None,
            "live_identity": (
                self.live_identity.to_dict() if self.live_identity is not None else None
            ),
        }


@dataclass(frozen=True)
class CrashRestartPolicy:
    """Bounded exponential-backoff policy for crash-restart self-healing."""

    base_backoff_sec: float = 1.0
    max_backoff_sec: float = 60.0
    backoff_multiplier: float = 2.0
    create_time_tolerance_sec: float = DEFAULT_CREATE_TIME_TOLERANCE_SEC

    def __post_init__(self) -> None:
        base = _require_finite_float(self.base_backoff_sec, "base_backoff_sec", minimum=0.0)
        max_b = _require_finite_float(self.max_backoff_sec, "max_backoff_sec", minimum=0.0)
        mult = _require_finite_float(self.backoff_multiplier, "backoff_multiplier", minimum=1.0)
        tol = _require_finite_float(
            self.create_time_tolerance_sec, "create_time_tolerance_sec", minimum=0.0
        )
        object.__setattr__(self, "base_backoff_sec", base)
        object.__setattr__(self, "max_backoff_sec", max(base, max_b))
        object.__setattr__(self, "backoff_multiplier", mult)
        object.__setattr__(self, "create_time_tolerance_sec", tol)

    def backoff_for_attempt(self, consecutive_restarts: int) -> float:
        """Compute bounded backoff: ``min(max, base * multiplier**(attempt - 1))``."""
        if consecutive_restarts <= 0:
            return 0.0
        exponent = max(0, min(int(consecutive_restarts) - 1, 30))
        delay = self.base_backoff_sec * (self.backoff_multiplier**exponent)
        return round(min(self.max_backoff_sec, delay), 6)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_detached_popen_kwargs(
    *,
    cwd: Path | str | None = None,
    stderr_fh: Any = None,
    platform: str | None = None,
    include_breakaway: bool = True,
    silent_no_window: bool = False,
) -> dict[str, Any]:
    """Build cross-OS ``subprocess.Popen`` kwargs for detached background processes.

    Windows uses ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`` (plus
    ``CREATE_BREAKAWAY_FROM_JOB`` when ``include_breakaway=True``). When
    ``silent_no_window=True``, delegates to ``windows_silent_subprocess_kwargs``
    so ``CREATE_NO_WINDOW`` replaces ``DETACHED_PROCESS`` to prevent console
    flashes and satisfy the Windows no-popup policy.

    POSIX (macOS/Linux) uses ``start_new_session=True`` with ``creationflags=0``.
    All platforms redirect stdin/stdout to ``DEVNULL``, stderr to ``stderr_fh``
    (or ``DEVNULL``), and set ``close_fds=True`` to prevent inherited pipe hangs.
    """
    target_platform = platform if platform is not None else sys.platform
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": stderr_fh if stderr_fh is not None else subprocess.DEVNULL,
        "close_fds": True,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)

    if target_platform == "win32":
        raw_flags = WIN32_DETACHED_PROCESS | WIN32_CREATE_NEW_PROCESS_GROUP
        if include_breakaway:
            raw_flags |= WIN32_CREATE_BREAKAWAY_FROM_JOB
        if silent_no_window:
            kwargs.update(
                windows_silent_subprocess_kwargs(
                    creationflags=raw_flags,
                    platform=target_platform,
                )
            )
        else:
            kwargs["creationflags"] = raw_flags
        return kwargs

    kwargs["start_new_session"] = True
    kwargs["creationflags"] = 0
    return kwargs


def win32_job_independent(proc: Any) -> bool | None:
    """Check whether a Windows child process is outside any Job Object.

    Borrows ``Popen._handle`` to avoid reopening a recycled PID. Returns
    ``None`` when handle inspection is unavailable or fails.
    """
    handle = getattr(proc, "_handle", None)
    if not handle:
        return None
    try:
        in_job = ctypes.c_int()
        query = ctypes.WinDLL("kernel32").IsProcessInJob
        query.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
        query.restype = ctypes.c_int
        if query(int(handle), None, ctypes.byref(in_job)):
            return not in_job.value
    except (AttributeError, OSError, ValueError):
        pass
    return None


def _is_breakaway_access_denied(exc: OSError) -> bool:
    """Return True only when an OSError represents Job-breakaway access denial."""
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror == WIN32_ERROR_ACCESS_DENIED
    return exc.errno == errno.EACCES


def spawn_detached_process(
    cmd: Sequence[str],
    *,
    cwd: Path | str,
    stderr_fh: Any = None,
    platform: str | None = None,
    popen_fn: Callable[..., Any] | None = None,
    silent_no_window: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """Spawn a detached cross-OS background process with structured telemetry.

    On Windows, attempts ``CREATE_BREAKAWAY_FROM_JOB`` first and falls back to
    non-breakaway flags only on WinError 5 (``ERROR_ACCESS_DENIED``) or
    ``PermissionError`` with no winerror / ``errno.EACCES``. Unrelated
    ``OSError`` instances are always re-raised.
    """
    target_platform = platform if platform is not None else sys.platform
    launcher = popen_fn or subprocess.Popen

    if target_platform == "win32":
        primary_kwargs = build_detached_popen_kwargs(
            cwd=cwd,
            stderr_fh=stderr_fh,
            platform=target_platform,
            include_breakaway=True,
            silent_no_window=silent_no_window,
        )
        used_kwargs = primary_kwargs
        fallback_reason: str | None = None
        try:
            proc = launcher(list(cmd), **primary_kwargs)
        except OSError as exc:
            if not _is_breakaway_access_denied(exc):
                raise
            fallback_kwargs = build_detached_popen_kwargs(
                cwd=cwd,
                stderr_fh=stderr_fh,
                platform=target_platform,
                include_breakaway=False,
                silent_no_window=silent_no_window,
            )
            used_kwargs = fallback_kwargs
            fallback_reason = f"{type(exc).__name__}: {exc}"
            proc = launcher(list(cmd), **fallback_kwargs)

        flags = int(used_kwargs.get("creationflags", 0))
        independent = win32_job_independent(proc)
        return proc, {
            "platform": target_platform,
            "detached": True,
            "creationflags": flags,
            "start_new_session": False,
            "breakaway_requested": True,
            "breakaway_applied": fallback_reason is None and independent is True,
            "job_independent": independent,
            "breakaway_fallback_used": fallback_reason is not None,
            "breakaway_fallback_reason": fallback_reason,
        }

    posix_kwargs = build_detached_popen_kwargs(
        cwd=cwd,
        stderr_fh=stderr_fh,
        platform=target_platform,
        include_breakaway=False,
        silent_no_window=False,
    )
    proc = launcher(list(cmd), **posix_kwargs)
    return proc, {
        "platform": target_platform,
        "detached": True,
        "creationflags": 0,
        "start_new_session": True,
        "breakaway_requested": False,
        "breakaway_applied": False,
        "job_independent": None,
        "breakaway_fallback_used": False,
        "breakaway_fallback_reason": None,
    }


def _is_transient_lock_error(exc: OSError) -> bool:
    """Return True for transient Windows/POSIX file-lock or sharing violations."""
    if isinstance(exc, PermissionError):
        return True
    if getattr(exc, "winerror", None) in (5, 32):
        return True
    return exc.errno in (errno.EACCES, errno.EBUSY)


def atomic_write_lockfile(
    path: Path | str,
    payload: Mapping[str, Any],
    *,
    max_retries: int = 5,
    base_delay_sec: float = 0.02,
    max_delay_sec: float = 0.25,
    replace_fn: Callable[[Path | str, Path | str], Any] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
) -> Path:
    """Atomically write JSON lock/state payload via same-dir temp file + fsync + os.replace.

    Retries transient ``PermissionError`` / WinError 5 / WinError 32 / ``EACCES`` /
    ``EBUSY`` errors on ``os.replace`` with bounded exponential backoff and jitter,
    falling back to direct truncate-and-write if all retries are exhausted.
    """
    clean_base_delay = _require_finite_float(base_delay_sec, "base_delay_sec", minimum=0.0)
    clean_max_delay = _require_finite_float(max_delay_sec, "max_delay_sec", minimum=0.0)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    replace = replace_fn or os.replace
    sleeper = sleep_fn or time.sleep
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replaced = False
        for attempt in range(max_retries + 1):
            try:
                replace(tmp_path, target)
                replaced = True
                break
            except OSError as exc:
                if not _is_transient_lock_error(exc):
                    raise
                if attempt < max_retries:
                    delay = min(clean_max_delay, clean_base_delay * (2**attempt)) * random.uniform(
                        0.75, 1.25
                    )
                    sleeper(delay)
        if not replaced:
            with target.open("w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def resolve_daemon_state_dir(
    repo_root: Path | str | None = None,
    *,
    app_name: str = "fractalpus",
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve an off-cloud-sync local state directory for daemon lock/PID files."""
    target_platform = platform if platform is not None else sys.platform
    environ = env if env is not None else os.environ

    base_dir: Path | None = None
    if target_platform == "win32":
        local_app_data = environ.get("LOCALAPPDATA")
        if local_app_data:
            base_dir = Path(local_app_data) / app_name
        else:
            try:
                base_dir = Path.home() / "AppData" / "Local" / app_name
            except (OSError, RuntimeError):
                base_dir = Path(tempfile.gettempdir()) / app_name
    else:
        xdg_runtime = environ.get("XDG_RUNTIME_DIR")
        xdg_state = environ.get("XDG_STATE_HOME")
        if xdg_runtime:
            base_dir = Path(xdg_runtime) / app_name
        elif xdg_state:
            base_dir = Path(xdg_state) / app_name
        else:
            try:
                base_dir = Path.home() / ".local" / "state" / app_name
            except (OSError, RuntimeError):
                base_dir = Path(tempfile.gettempdir()) / app_name

    if repo_root is not None:
        raw_root = str(repo_root).strip()
        if raw_root:
            try:
                resolved = str(Path(raw_root).resolve())
            except OSError:
                resolved = raw_root
            norm = _normalize_repo_dir(resolved)
            repo_hash = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]
            return base_dir / "repos" / repo_hash
    return base_dir


def resolve_daemon_lock_path(
    filename: str = "autopilot.pid",
    *,
    repo_root: Path | str | None = None,
    app_name: str = "fractalpus",
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve an off-cloud-sync daemon lockfile path under ``resolve_daemon_state_dir``."""
    return (
        resolve_daemon_state_dir(
            repo_root=repo_root,
            app_name=app_name,
            platform=platform,
            env=env,
        )
        / filename
    )


def is_pid_alive(pid: int) -> bool:
    """Cross-OS live PID check (``psutil`` -> Windows ``OpenProcess`` -> POSIX ``kill(0)``)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if psutil is not None:
        no_such = getattr(psutil, "NoSuchProcess", ())
        psutil_err = getattr(psutil, "Error", OSError)
        try:
            if not psutil.pid_exists(pid):
                return False
            proc = psutil.Process(pid)
            return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
        except no_such:
            return False
        except (psutil_err, OSError, ValueError):
            # Fall through to native OS liveness check on AccessDenied or transient errors.
            return _is_pid_alive_os_fallback(pid)
    return _is_pid_alive_os_fallback(pid)


def _posix_is_zombie(pid: int) -> bool:
    """Return True if POSIX ``pid`` is confirmed zombie/dead via ``/proc`` or ``ps``."""
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            stat_text = proc_stat.read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 1 :].split()
                return bool(fields) and fields[0] in {"Z", "X", "x"}
            return False
        except OSError:
            return False
    if sys.platform.startswith("linux"):
        return False
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            state = (proc.stdout or "").strip()
            return state.startswith(("Z", "X"))
    except (OSError, subprocess.SubprocessError):
        return False
    return False


def _is_pid_alive_os_fallback(pid: int) -> bool:
    if os.name == "nt":
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                WIN32_PROCESS_QUERY_LIMITED_INFORMATION,
                False,
                int(pid),
            )
            if not handle:
                err = kernel32.GetLastError()
                return err == WIN32_ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return int(exit_code.value) == WIN32_STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return not _posix_is_zombie(pid)


def get_process_identity(pid: int) -> ProcessIdentity | None:
    """Capture ``ProcessIdentity(pid, create_time, cmdline)`` gracefully.

    Returns ``None`` if ``pid`` is invalid or confirmed non-existent/zombie.
    When ``psutil`` is missing or access is denied, returns a partial
    ``ProcessIdentity`` with ``create_time=None`` and ``cmdline=()``.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if psutil is None:
        return ProcessIdentity(pid=pid, create_time=None, cmdline=())
    no_such = getattr(psutil, "NoSuchProcess", ())
    zombie = getattr(psutil, "ZombieProcess", ())
    psutil_err = getattr(psutil, "Error", OSError)
    try:
        proc = psutil.Process(pid)
    except (no_such, zombie):
        return None
    except (psutil_err, OSError, ValueError):
        return ProcessIdentity(pid=pid, create_time=None, cmdline=())

    create_time: float | None = None
    try:
        raw_ct = proc.create_time()
        if isinstance(raw_ct, (int, float)) and not isinstance(raw_ct, bool):
            create_time = float(raw_ct)
    except (no_such, zombie):
        return None
    except (psutil_err, OSError, ValueError):
        create_time = None

    cmdline: tuple[str, ...] = ()
    try:
        raw_cmd = proc.cmdline()
        if isinstance(raw_cmd, (list, tuple)):
            cmdline = tuple(str(part) for part in raw_cmd)
    except (no_such, zombie):
        return None
    except (psutil_err, OSError, ValueError):
        cmdline = ()

    return ProcessIdentity(pid=pid, create_time=create_time, cmdline=cmdline)


def build_pid_lock_payload(
    pid: int,
    *,
    repo_dir: Path | str | None = None,
    started_utc: str | None = None,
    identity: ProcessIdentity | None = None,
    platform: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a canonical PID lockfile payload enriched with OS identity metadata."""
    ident = identity if identity is not None else get_process_identity(pid)
    payload: dict[str, Any] = {
        "pid": int(pid),
        "started_utc": started_utc or utc_iso(),
        "create_time": ident.create_time if ident is not None else None,
        "cmdline": list(ident.cmdline) if ident is not None else [],
        "repo_dir": str(repo_dir) if repo_dir is not None else "",
        "platform": platform if platform is not None else sys.platform,
    }
    if extra:
        payload.update(extra)
    return payload


def _normalize_cmdline(raw: Any) -> str:
    if isinstance(raw, (list, tuple)):
        return " ".join(str(part) for part in raw).strip().lower()
    if isinstance(raw, str):
        return raw.strip().lower()
    return ""


def _normalize_repo_dir(raw: Any) -> str:
    if isinstance(raw, Path):
        text = str(raw).strip()
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return ""
    if not text:
        return ""
    return os.path.normcase(os.path.normpath(text))


def _extract_repo_arg_from_cmdline(cmdline: Sequence[str] | str) -> str:
    parts: list[str]
    if isinstance(cmdline, str):
        try:
            parts = shlex.split(cmdline, posix=(os.name != "nt"))
        except ValueError:
            parts = cmdline.split()
        if os.name == "nt":
            parts = [part.strip("\"'") for part in parts]
    elif isinstance(cmdline, Sequence) and not isinstance(cmdline, (bytes, bytearray)):
        parts = [str(part) for part in cmdline]
    else:
        return ""
    for idx, part in enumerate(parts):
        if part == "--repo" and idx + 1 < len(parts):
            return _normalize_repo_dir(parts[idx + 1])
        if part.startswith("--repo="):
            return _normalize_repo_dir(part[len("--repo=") :])
    return ""


@contextlib.contextmanager
def interprocess_file_lock(
    lock_path: Path | str,
    timeout_sec: float = 5.0,
) -> Iterator[None]:
    """Acquire an exclusive OS-backed interprocess lock on ``lock_path``.

    Uses ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX. Never
    unlinks the mutex file on exit so concurrent waiters share the same inode.
    """
    clean_timeout = _require_finite_float(timeout_sec, "timeout_sec", minimum=0.0)
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + clean_timeout

    with path.open("a+b") as fh:
        fd = fh.fileno()
        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(fd).st_size == 0:
                    fh.write(b"\0")
                    fh.flush()
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError as exc:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out acquiring interprocess lock: {path}"
                            ) from exc
                        time.sleep(0.05)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError as exc:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out acquiring interprocess lock: {path}"
                            ) from exc
                        time.sleep(0.05)
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass


def verify_process_ownership(
    pid: int,
    lock_data: Mapping[str, Any] | None = None,
    *,
    expected_markers: Sequence[str] | None = None,
    expected_repo_dir: Path | str | None = None,
    create_time_tolerance_sec: float = DEFAULT_CREATE_TIME_TOLERANCE_SEC,
    identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
) -> tuple[bool, str]:
    """Verify that a live PID still matches lock metadata and repo ownership.

    Returns ``(True, "verified")`` on match, or ``(False, reason)`` when
    identity cannot be verified or contradicts lock/repo expectations.
    """
    clean_tol = _require_finite_float(
        create_time_tolerance_sec, "create_time_tolerance_sec", minimum=0.0
    )
    id_fn = identity_fn or get_process_identity
    live_identity = id_fn(pid)
    if live_identity is None:
        return (False, "ownership_unknown")

    data = lock_data or {}

    lock_create_time = data.get("create_time")
    if isinstance(lock_create_time, (int, float)) and not isinstance(lock_create_time, bool):
        if live_identity.create_time is None:
            return (False, "ownership_unknown")
        if not math.isfinite(float(lock_create_time)) or not math.isfinite(
            float(live_identity.create_time)
        ):
            return (False, "ownership_unknown")
        if abs(float(live_identity.create_time) - float(lock_create_time)) > clean_tol:
            return (False, "pid_reused_create_time_mismatch")

    exp_repo = _normalize_repo_dir(expected_repo_dir) if expected_repo_dir is not None else ""
    lock_repo = _normalize_repo_dir(data.get("repo_dir"))
    live_repo = _extract_repo_arg_from_cmdline(live_identity.cmdline)
    if exp_repo and lock_repo and lock_repo != exp_repo:
        return (False, "pid_reused_repo_mismatch")
    if exp_repo and live_repo and live_repo != exp_repo:
        return (False, "pid_reused_repo_mismatch")
    if lock_repo and live_repo and live_repo != lock_repo:
        return (False, "pid_reused_repo_mismatch")

    lock_cmd = _normalize_cmdline(data.get("cmdline"))
    live_cmd = _normalize_cmdline(live_identity.cmdline)
    if lock_cmd:
        if not live_cmd:
            return (False, "ownership_unknown")
        if live_cmd != lock_cmd:
            return (False, "pid_reused_cmdline_mismatch")
    elif expected_markers:
        if not live_cmd:
            return (False, "ownership_unknown")
        lowered = [str(m).strip().lower() for m in expected_markers if str(m).strip()]
        if lowered and not all(m in live_cmd for m in lowered):
            return (False, "pid_reused_cmdline_mismatch")

    return (True, "verified")


def _atomic_unlink(path: Path) -> bool:
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def inspect_pid_lock(
    pid_path: Path | str,
    *,
    expected_markers: Sequence[str] | None = None,
    expected_repo_dir: Path | str | None = None,
    create_time_tolerance_sec: float = DEFAULT_CREATE_TIME_TOLERANCE_SEC,
    pid_alive_fn: Callable[[int], bool] | None = None,
    identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
) -> PIDLockInspection:
    """Inspect a PID lockfile and distinguish active vs dead/corrupt/reused-PID states.

    Safety invariant: never kills any process and never marks an active daemon
    stale unless liveness or process identity clearly contradicts the lockfile.
    """
    clean_tol = _require_finite_float(
        create_time_tolerance_sec, "create_time_tolerance_sec", minimum=0.0
    )
    path = Path(pid_path)
    alive_fn = pid_alive_fn or is_pid_alive
    id_fn = identity_fn or get_process_identity

    if not path.exists():
        return PIDLockInspection(status="missing", path=str(path), reason="missing")

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return PIDLockInspection(
            status="corrupt_pid_lock",
            path=str(path),
            reason="corrupt_pid_lock",
        )

    if not raw_text.strip():
        return PIDLockInspection(
            status="empty_pid_lock",
            path=str(path),
            reason="empty_pid_lock",
        )

    try:
        parsed = json.loads(raw_text)
    except ValueError:
        return PIDLockInspection(
            status="corrupt_pid_lock",
            path=str(path),
            reason="corrupt_pid_lock",
        )

    if not isinstance(parsed, dict):
        return PIDLockInspection(
            status="corrupt_pid_lock",
            path=str(path),
            reason="corrupt_pid_lock",
        )

    raw_pid = parsed.get("pid")
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
        return PIDLockInspection(
            status="corrupt_pid_lock",
            path=str(path),
            data=parsed,
            reason="corrupt_pid_lock",
        )

    pid = int(raw_pid)
    if not alive_fn(pid):
        return PIDLockInspection(
            status="dead_pid",
            path=str(path),
            pid=pid,
            alive=False,
            data=parsed,
            reason="dead_pid",
        )

    live_identity = id_fn(pid)
    lock_create_time = parsed.get("create_time")
    if (
        isinstance(lock_create_time, (int, float))
        and not isinstance(lock_create_time, bool)
        and live_identity is not None
        and live_identity.create_time is not None
        and (
            not math.isfinite(float(lock_create_time))
            or not math.isfinite(float(live_identity.create_time))
            or abs(float(live_identity.create_time) - float(lock_create_time)) > clean_tol
        )
    ):
        return PIDLockInspection(
            status="pid_reused_create_time_mismatch",
            path=str(path),
            pid=pid,
            alive=True,
            data=parsed,
            live_identity=live_identity,
            reason="pid_reused_create_time_mismatch",
        )

    if live_identity is not None and live_identity.cmdline:
        live_cmd = _normalize_cmdline(live_identity.cmdline)
        lock_cmd = _normalize_cmdline(parsed.get("cmdline"))
        if lock_cmd:
            if live_cmd != lock_cmd:
                return PIDLockInspection(
                    status="pid_reused_cmdline_mismatch",
                    path=str(path),
                    pid=pid,
                    alive=True,
                    data=parsed,
                    live_identity=live_identity,
                    reason="pid_reused_cmdline_mismatch",
                )
        elif expected_markers:
            lowered_markers = [str(m).strip().lower() for m in expected_markers if str(m).strip()]
            if lowered_markers and not all(marker in live_cmd for marker in lowered_markers):
                return PIDLockInspection(
                    status="pid_reused_cmdline_mismatch",
                    path=str(path),
                    pid=pid,
                    alive=True,
                    data=parsed,
                    live_identity=live_identity,
                    reason="pid_reused_cmdline_mismatch",
                )

    exp_repo = _normalize_repo_dir(expected_repo_dir) if expected_repo_dir is not None else ""
    lock_repo = _normalize_repo_dir(parsed.get("repo_dir"))
    live_repo = (
        _extract_repo_arg_from_cmdline(live_identity.cmdline)
        if live_identity is not None and live_identity.cmdline
        else ""
    )
    if (
        (exp_repo and lock_repo and lock_repo != exp_repo)
        or (exp_repo and live_repo and live_repo != exp_repo)
        or (lock_repo and live_repo and live_repo != lock_repo)
    ):
        return PIDLockInspection(
            status="pid_reused_repo_mismatch",
            path=str(path),
            pid=pid,
            alive=True,
            data=parsed,
            live_identity=live_identity,
            reason="pid_reused_repo_mismatch",
        )

    return PIDLockInspection(
        status="active",
        path=str(path),
        pid=pid,
        alive=True,
        data=parsed,
        live_identity=live_identity,
        reason="none",
    )


def reclaim_stale_lockfile(
    pid_path: Path | str,
    *,
    expected_markers: Sequence[str] | None = None,
    expected_repo_dir: Path | str | None = None,
    create_time_tolerance_sec: float = DEFAULT_CREATE_TIME_TOLERANCE_SEC,
    pid_alive_fn: Callable[[int], bool] | None = None,
    identity_fn: Callable[[int], ProcessIdentity | None] | None = None,
) -> dict[str, Any]:
    """Atomically remove a lockfile only when confirmed stale (dead, corrupt, empty, or reused PID).

    Never kills any process and never removes an active lockfile.
    """
    path = Path(pid_path)
    inspection = inspect_pid_lock(
        path,
        expected_markers=expected_markers,
        expected_repo_dir=expected_repo_dir,
        create_time_tolerance_sec=create_time_tolerance_sec,
        pid_alive_fn=pid_alive_fn,
        identity_fn=identity_fn,
    )
    if inspection.is_active:
        return {
            "reclaimed": False,
            "reason": "active",
            "status": inspection.status,
            "stale_pid": None,
            "active_pid": inspection.pid,
            "inspection": inspection.to_dict(),
        }
    if inspection.status == "missing":
        return {
            "reclaimed": False,
            "reason": "missing",
            "status": inspection.status,
            "stale_pid": None,
            "active_pid": None,
            "inspection": inspection.to_dict(),
        }

    reclaimed = _atomic_unlink(path)
    return {
        "reclaimed": reclaimed,
        "reason": inspection.reason,
        "status": inspection.status,
        "stale_pid": inspection.pid,
        "active_pid": None,
        "inspection": inspection.to_dict(),
    }


def _extract_spawned_pid(result: Any) -> int | None:
    if isinstance(result, Mapping):
        raw = result.get("pid")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return int(raw)
        return None
    if isinstance(result, int) and not isinstance(result, bool) and result > 0:
        return int(result)
    raw_attr = getattr(result, "pid", None)
    if isinstance(raw_attr, int) and not isinstance(raw_attr, bool) and raw_attr > 0:
        return int(raw_attr)
    return None


class SupervisorSelfHealer:
    """Bounded exponential-backoff crash-restart self-healing controller."""

    def __init__(
        self,
        *,
        policy: CrashRestartPolicy | None = None,
        base_backoff_sec: float = 1.0,
        max_backoff_sec: float = 60.0,
        backoff_multiplier: float = 2.0,
        create_time_tolerance_sec: float = DEFAULT_CREATE_TIME_TOLERANCE_SEC,
        clock: Callable[[], float] = time.time,
        pid_alive_fn: Callable[[int], bool] = is_pid_alive,
        identity_fn: Callable[[int], ProcessIdentity | None] = get_process_identity,
    ) -> None:
        self.policy = policy or CrashRestartPolicy(
            base_backoff_sec=base_backoff_sec,
            max_backoff_sec=max_backoff_sec,
            backoff_multiplier=backoff_multiplier,
            create_time_tolerance_sec=create_time_tolerance_sec,
        )
        self._clock = clock
        self._pid_alive = pid_alive_fn
        self._identity_fn = identity_fn
        self.consecutive_restarts: int = 0
        self.last_restart_ts: float = 0.0
        self.next_allowed_restart_ts: float = 0.0
        self.last_backoff_sec: float = 0.0

    def check_and_heal(
        self,
        pid_path: Path | str,
        spawn_fn: Callable[[], Any],
        *,
        expected_markers: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Verify lock health, reclaim stale locks atomically, and restart with bounded backoff."""
        path = Path(pid_path)
        now = _require_finite_float(self._clock(), "clock()")
        reclaim = reclaim_stale_lockfile(
            path,
            expected_markers=expected_markers,
            create_time_tolerance_sec=self.policy.create_time_tolerance_sec,
            pid_alive_fn=self._pid_alive,
            identity_fn=self._identity_fn,
        )
        inspection_status = str(reclaim.get("status") or "missing")
        stale_reclaimed = bool(reclaim.get("reclaimed"))
        stale_reason = str(reclaim["reason"]) if stale_reclaimed else None
        stale_pid = reclaim.get("stale_pid")

        if inspection_status == "active":
            self.consecutive_restarts = 0
            self.last_backoff_sec = 0.0
            self.next_allowed_restart_ts = 0.0
            active_pid = reclaim.get("active_pid")
            return {
                "ok": True,
                "action": "healthy",
                "pid": active_pid,
                "alive": True,
                "stale_reclaimed": False,
                "stale_reason": None,
                "stale_pid": None,
                "consecutive_restarts": 0,
                "backoff_sec": 0.0,
                "backoff_remaining_sec": 0.0,
            }

        if self.consecutive_restarts > 0 and now < self.next_allowed_restart_ts:
            remaining = round(max(0.0, self.next_allowed_restart_ts - now), 6)
            return {
                "ok": True,
                "action": "backoff_wait",
                "pid": None,
                "alive": False,
                "stale_reclaimed": stale_reclaimed,
                "stale_reason": stale_reason,
                "stale_pid": stale_pid,
                "consecutive_restarts": self.consecutive_restarts,
                "backoff_sec": self.last_backoff_sec,
                "backoff_remaining_sec": remaining,
            }

        spawn_result = spawn_fn()
        new_pid = _extract_spawned_pid(spawn_result)
        self.consecutive_restarts += 1
        backoff_sec = self.policy.backoff_for_attempt(self.consecutive_restarts)
        self.last_restart_ts = now
        self.last_backoff_sec = backoff_sec
        self.next_allowed_restart_ts = now + backoff_sec

        ok = bool(spawn_result.get("ok", True)) if isinstance(spawn_result, Mapping) else True
        alive = (
            bool(self._pid_alive(new_pid))
            if isinstance(new_pid, int) and new_pid > 0
            else False
        )
        return {
            "ok": ok,
            "action": "restarted",
            "pid": new_pid,
            "alive": alive,
            "stale_reclaimed": stale_reclaimed,
            "stale_reason": stale_reason,
            "stale_pid": stale_pid,
            "consecutive_restarts": self.consecutive_restarts,
            "backoff_sec": backoff_sec,
            "backoff_remaining_sec": backoff_sec,
            "spawn_result": dict(spawn_result) if isinstance(spawn_result, Mapping) else None,
        }


def verify_exact_pid_kill_target(
    raw_pid: Any,
    *,
    self_pid: int | None = None,
    parent_pid: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Verify an exact numeric PID kill target, rejecting wildcards, names, system/self/parent PIDs."""
    eff_self = os.getpid() if self_pid is None else int(self_pid)
    eff_parent = os.getppid() if parent_pid is None else int(parent_pid)
    result = validate_exact_numeric_pid(
        raw_pid,
        self_pid=eff_self,
        parent_pid=eff_parent,
        prefer_native=prefer_native,
    )
    allowed = bool(result.get("valid", False))
    return {
        "ok": True,
        "allowed": allowed,
        "valid": allowed,
        "pid": int(result.get("pid", 0)),
        "reason": str(result.get("reason", "unknown")),
        "engine": str(result.get("engine", "python_fallback")),
    }


def sweep_process_tree_hygiene(
    processes: Sequence[Mapping[str, Any]],
    *,
    self_pid: int | None = None,
    parent_pid: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Run a process-tree hygiene sweep for zombies, orphans, cycles, stale locks, and handle leaks.

    Every kill candidate is additionally checked through :func:`verify_exact_pid_kill_target`
    so protected, system, self, parent, or non-numeric targets are never approved for termination.
    """
    eff_self = os.getpid() if self_pid is None else int(self_pid)
    eff_parent = os.getppid() if parent_pid is None else int(parent_pid)
    analysis = analyze_process_tree_hygiene(
        processes,
        self_pid=eff_self,
        parent_pid=eff_parent,
        prefer_native=prefer_native,
    )
    verified_kill_candidates: list[int] = []
    rejected_kill_candidates: list[dict[str, Any]] = []
    for candidate_pid in analysis.get("kill_candidates", []):
        check = verify_exact_pid_kill_target(
            candidate_pid,
            self_pid=eff_self,
            parent_pid=eff_parent,
            prefer_native=prefer_native,
        )
        if check["allowed"]:
            verified_kill_candidates.append(int(check["pid"]))
        else:
            rejected_kill_candidates.append(
                {
                    "pid": candidate_pid,
                    "reason": check["reason"],
                }
            )
    report = dict(analysis)
    report["verified_kill_candidates"] = verified_kill_candidates
    report["rejected_kill_candidates"] = rejected_kill_candidates
    return report


__all__ = [
    "DEFAULT_AUTOPILOT_MARKERS",
    "DEFAULT_CREATE_TIME_TOLERANCE_SEC",
    "STALE_LOCK_STATUSES",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_PROCESS_GROUP",
    "WIN32_DETACHED_PROCESS",
    "WIN32_ERROR_ACCESS_DENIED",
    "WIN32_PROCESS_QUERY_LIMITED_INFORMATION",
    "WIN32_STILL_ACTIVE",
    "CrashRestartPolicy",
    "PIDLockInspection",
    "ProcessIdentity",
    "SupervisorSelfHealer",
    "atomic_write_lockfile",
    "build_detached_popen_kwargs",
    "build_pid_lock_payload",
    "get_process_identity",
    "inspect_pid_lock",
    "interprocess_file_lock",
    "is_pid_alive",
    "reclaim_stale_lockfile",
    "spawn_detached_process",
    "sweep_process_tree_hygiene",
    "utc_iso",
    "verify_exact_pid_kill_target",
    "verify_process_ownership",
    "win32_job_independent",
]
