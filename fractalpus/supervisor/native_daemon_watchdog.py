"""Native daemon watchdog, breakaway launcher, tamper-evident audit, and disk reaper.

Provides three pure-stdlib subsystems:
- Subsystem A: Zero-console-popup cross-OS breakaway daemon launcher and singleton PID-lockfile.
- Subsystem B: 60-second hook watchdog with tamper-evident SHA-256 hash-chained audit receipts.
- Subsystem C: Disk-pressure monitor and safe ephemeral-artifact reaper.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, Protocol, Sequence

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

try:
    from fractalpus.subprocess_utils import (
        windows_silent_subprocess_kwargs as _windows_silent_subprocess_kwargs,
    )
except Exception:  # pragma: no cover - safe fallback when imported standalone
    _windows_silent_subprocess_kwargs = None

WIN32_CREATE_NO_WINDOW: int = 0x08000000
WIN32_CREATE_BREAKAWAY_FROM_JOB: int = 0x01000000
WIN32_DETACHED_PROCESS: int = 0x00000008
WIN32_CREATE_NEW_CONSOLE: int = 0x00000010
DEFAULT_WATCHDOG_INTERVAL_S: float = 60.0
DEFAULT_PROBE_TIMEOUT_S: float = 30.0
GENESIS_HASH: str = "GENESIS"

_WIN32_PROCESS_TERMINATE = 0x0001
_WIN32_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WIN32_STILL_ACTIVE = 259
_WIN32_ERROR_ACCESS_DENIED = 5
_BYTES_PER_GB = 1024.0**3
_SENSITIVE_AUDIT_KEYS = frozenset(
    {
        "stdout",
        "stderr",
        "api_key",
        "apikey",
        "token",
        "secret",
        "password",
        "passwd",
        "authorization",
        "credential",
        "credentials",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _silent_subprocess_kwargs(
    *,
    platform: str | None = None,
    creationflags: int = 0,
) -> dict[str, Any]:
    target_platform = platform if platform is not None else sys.platform
    if _windows_silent_subprocess_kwargs is not None:
        return dict(
            _windows_silent_subprocess_kwargs(
                creationflags=creationflags,
                platform=target_platform,
            )
        )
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


def _atomic_write_bytes(
    target_path: Path,
    data: bytes,
    *,
    mode: int | None = None,
) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(tmp_path, stat.S_IMODE(mode))
            except OSError:
                pass
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_copy_file(src_path: Path, dst_path: Path) -> None:
    src_stat = src_path.stat()
    _atomic_write_bytes(dst_path, src_path.read_bytes(), mode=src_stat.st_mode)


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


def _get_thread_lock(path_key: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(path_key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[path_key] = lock
        return lock


@contextmanager
def _interprocess_file_lock(lock_file: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Acquire both an in-process per-path RLock and an OS file lock on `lock_file`."""
    lck_path = Path(lock_file)
    lck_path.parent.mkdir(parents=True, exist_ok=True)
    path_key = _norm_path_for_compare(str(lck_path.resolve()))
    deadline = time.monotonic() + max(0.0, float(timeout_s))

    thread_lock = _get_thread_lock(path_key)
    remaining = max(0.0, deadline - time.monotonic())
    if not thread_lock.acquire(timeout=remaining):
        raise TimeoutError(f"Timed out waiting for thread lock on {lck_path}")

    handle: Any | None = None
    os_locked = False
    try:
        handle = lck_path.open("a+b")
        fd = handle.fileno()
        if sys.platform == "win32":
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    os_locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for OS file lock on {lck_path}")
                    time.sleep(0.01)
        else:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os_locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out waiting for OS file lock on {lck_path}")
                    time.sleep(0.01)
        yield
    finally:
        if handle is not None:
            if os_locked:
                try:
                    fd = handle.fileno()
                    if sys.platform == "win32":
                        handle.seek(0)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass
        thread_lock.release()


def _norm_path_for_compare(path_str: str) -> str:
    if not path_str:
        return ""
    return os.path.normcase(os.path.normpath(path_str))


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Subsystem A: Zero-Console-Popup Breakaway Daemon Launcher & Singleton Lock
# ---------------------------------------------------------------------------


def build_breakaway_subprocess_kwargs(
    *,
    breakaway: bool = True,
    platform: str | None = None,
    creationflags: int = 0,
) -> dict[str, Any]:
    """Build cross-OS subprocess kwargs for detached, zero-console-popup daemons."""
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        kwargs = _silent_subprocess_kwargs(
            platform="win32",
            creationflags=creationflags,
        )
        flags = (
            int(kwargs.get("creationflags", 0))
            & ~(WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS)
        ) | WIN32_CREATE_NO_WINDOW
        if breakaway:
            flags |= WIN32_CREATE_BREAKAWAY_FROM_JOB
        else:
            flags &= ~WIN32_CREATE_BREAKAWAY_FROM_JOB
        kwargs["creationflags"] = flags
        if "startupinfo" not in kwargs and hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
            kwargs["startupinfo"] = si
        return kwargs
    return {"start_new_session": True}


@dataclass(frozen=True)
class ProcessIdentity:
    """Snapshot of an OS process identity used to prevent PID-reuse collisions."""

    pid: int
    alive: bool
    start_time_ns: int | None = None
    cmdline: tuple[str, ...] = ()
    executable: str = ""


class ProcessInspector(Protocol):
    """Protocol for inspecting and terminating processes by exact numeric PID."""

    def inspect(self, pid: int) -> ProcessIdentity: ...

    def terminate(self, pid: int) -> bool: ...


class _Win32FileTime(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", ctypes.c_uint32),
        ("dwHighDateTime", ctypes.c_uint32),
    ]


class DefaultProcessInspector:
    """Real OS process inspector/terminator that only targets exact numeric PIDs > 0."""

    def inspect(self, pid: int) -> ProcessIdentity:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return ProcessIdentity(pid=-1, alive=False)
        if sys.platform == "win32":
            return self._inspect_win32(pid)
        return self._inspect_posix(pid)

    def terminate(self, pid: int) -> bool:
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        if sys.platform == "win32":
            return self._terminate_win32(pid)
        return self._terminate_posix(pid)

    def _inspect_win32(self, pid: int) -> ProcessIdentity:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(
            _WIN32_PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            int(pid),
        )
        if not handle:
            err = int(kernel32.GetLastError())
            if err == _WIN32_ERROR_ACCESS_DENIED:
                return ProcessIdentity(pid=pid, alive=True)
            return ProcessIdentity(pid=pid, alive=False)

        try:
            exit_code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return ProcessIdentity(pid=pid, alive=False)
            if int(exit_code.value) != _WIN32_STILL_ACTIVE:
                return ProcessIdentity(pid=pid, alive=False)

            start_time_ns: int | None = None
            creation = _Win32FileTime()
            exit_ft = _Win32FileTime()
            kernel_ft = _Win32FileTime()
            user_ft = _Win32FileTime()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_ft),
                ctypes.byref(kernel_ft),
                ctypes.byref(user_ft),
            ):
                ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
                start_time_ns = ticks * 100

            executable = ""
            buf_len = ctypes.c_uint32(32768)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                executable = buf.value

            return ProcessIdentity(
                pid=pid,
                alive=True,
                start_time_ns=start_time_ns,
                cmdline=(),
                executable=executable,
            )
        finally:
            kernel32.CloseHandle(handle)

    def _terminate_win32(self, pid: int) -> bool:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(_WIN32_PROCESS_TERMINATE, False, int(pid))
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)

    def _inspect_posix(self, pid: int) -> ProcessIdentity:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return ProcessIdentity(pid=pid, alive=False)
        except PermissionError:
            pass
        except OSError:
            return ProcessIdentity(pid=pid, alive=False)

        cmdline: tuple[str, ...] = ()
        executable = ""
        start_time_ns: int | None = None
        proc_dir = Path(f"/proc/{pid}")
        if proc_dir.exists():
            try:
                raw_cmd = (proc_dir / "cmdline").read_bytes()
                parts = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
                cmdline = tuple(parts)
            except OSError:
                pass
            try:
                executable = os.readlink(proc_dir / "exe")
            except OSError:
                pass
            try:
                start_time_ns = int(proc_dir.stat().st_ctime_ns)
            except OSError:
                pass

        return ProcessIdentity(
            pid=pid,
            alive=True,
            start_time_ns=start_time_ns,
            cmdline=cmdline,
            executable=executable,
        )

    def _terminate_posix(self, pid: int) -> bool:
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except OSError:
            return False


@dataclass
class PidLockRecord:
    """Serialized singleton daemon PID lockfile payload."""

    pid: int
    start_time_ns: int | None
    cmdline: list[str]
    executable: str
    created_at_utc: str
    daemon_name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pid": int(self.pid),
            "start_time_ns": self.start_time_ns,
            "cmdline": list(self.cmdline),
            "executable": str(self.executable),
            "created_at_utc": str(self.created_at_utc),
            "daemon_name": str(self.daemon_name),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PidLockRecord:
        raw_pid = data["pid"]
        if isinstance(raw_pid, bool) or not isinstance(raw_pid, int):
            raise ValueError("pid must be an integer")
        raw_start = data.get("start_time_ns")
        start_time_ns = int(raw_start) if raw_start is not None else None
        raw_cmd = data.get("cmdline") or []
        cmdline = [str(item) for item in raw_cmd]
        return cls(
            pid=int(raw_pid),
            start_time_ns=start_time_ns,
            cmdline=cmdline,
            executable=str(data.get("executable", "")),
            created_at_utc=str(data.get("created_at_utc", "")),
            daemon_name=str(data.get("daemon_name", "")),
        )


@dataclass
class LaunchReceipt:
    """Structured result of attempting to attach to or launch a singleton daemon."""

    status: str
    pid: int
    daemon_name: str
    lock_path: str
    breakaway_fallback: bool = False
    previous_pid: int | None = None
    identity_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "pid": int(self.pid),
            "daemon_name": self.daemon_name,
            "lock_path": self.lock_path,
            "breakaway_fallback": bool(self.breakaway_fallback),
            "previous_pid": self.previous_pid,
            "identity_verified": bool(self.identity_verified),
        }


class SingletonPidLock:
    """PID-lockfile manager with identity verification and breakaway daemon launch."""

    def __init__(
        self,
        lock_path: Path,
        daemon_name: str,
        inspector: ProcessInspector | None = None,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.daemon_name = str(daemon_name)
        self.inspector: ProcessInspector = (
            inspector if inspector is not None else DefaultProcessInspector()
        )

    def read_lock(self) -> PidLockRecord | None:
        if not self.lock_path.exists():
            return None
        try:
            raw = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return None
            return PidLockRecord.from_dict(raw)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def write_lock(self, record: PidLockRecord) -> None:
        payload = json.dumps(record.to_dict(), sort_keys=True, indent=2) + "\n"
        _atomic_write_bytes(self.lock_path, payload.encode("utf-8"))

    def _sidecar_lock_path(self) -> Path:
        return self.lock_path.with_suffix(self.lock_path.suffix + ".lck")

    def verify_owner(self, record: PidLockRecord) -> tuple[bool, str]:
        identity = self.inspector.inspect(record.pid)
        if not identity.alive:
            return False, "dead"

        matched_fields = 0

        if record.start_time_ns is not None and identity.start_time_ns is not None:
            if int(record.start_time_ns) != int(identity.start_time_ns):
                return False, "pid_mismatch"
            matched_fields += 1

        if record.cmdline and identity.cmdline:
            if tuple(record.cmdline) != tuple(identity.cmdline):
                return False, "pid_mismatch"
            matched_fields += 1

        if record.executable and identity.executable:
            if _norm_path_for_compare(record.executable) != _norm_path_for_compare(
                identity.executable
            ):
                return False, "pid_mismatch"
            matched_fields += 1

        if matched_fields == 0:
            return False, "unverifiable_identity"

        return True, "active_match"

    def launch_or_attach(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        log_path: Path | None = None,
        popen_factory: Callable[..., Any] | None = None,
    ) -> LaunchReceipt:
        with _interprocess_file_lock(self._sidecar_lock_path()):
            existing = self.read_lock()
            launch_status = "launched"
            previous_pid: int | None = None

            if existing is not None:
                matched, reason = self.verify_owner(existing)
                if matched:
                    return LaunchReceipt(
                        status="already_running",
                        pid=existing.pid,
                        daemon_name=self.daemon_name,
                        lock_path=str(self.lock_path),
                        breakaway_fallback=False,
                        previous_pid=existing.pid,
                        identity_verified=True,
                    )
                previous_pid = existing.pid
                launch_status = (
                    "pid_mismatch_replaced" if reason == "pid_mismatch" else "stale_lock_replaced"
                )

            popen = popen_factory if popen_factory is not None else subprocess.Popen
            log_handle: Any | None = None
            stdout_target: Any = subprocess.DEVNULL
            stderr_target: Any = subprocess.DEVNULL
            if log_path is not None:
                log_file = Path(log_path)
                log_file.parent.mkdir(parents=True, exist_ok=True)
                log_handle = log_file.open("ab")
                stdout_target = log_handle
                stderr_target = log_handle

            breakaway_fallback = False
            try:
                spawn_kwargs = build_breakaway_subprocess_kwargs(breakaway=True)
                try:
                    proc = popen(
                        list(argv),
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_target,
                        stderr=stderr_target,
                        cwd=str(cwd) if cwd is not None else None,
                        env=env,
                        **spawn_kwargs,
                    )
                except (PermissionError, OSError):
                    if sys.platform != "win32" and not (
                        int(spawn_kwargs.get("creationflags", 0)) & WIN32_CREATE_BREAKAWAY_FROM_JOB
                    ):
                        raise
                    fallback_kwargs = build_breakaway_subprocess_kwargs(breakaway=False)
                    proc = popen(
                        list(argv),
                        stdin=subprocess.DEVNULL,
                        stdout=stdout_target,
                        stderr=stderr_target,
                        cwd=str(cwd) if cwd is not None else None,
                        env=env,
                        **fallback_kwargs,
                    )
                    breakaway_fallback = True
            finally:
                if log_handle is not None:
                    log_handle.close()

            new_pid = int(proc.pid)
            try:
                identity = self.inspector.inspect(new_pid)
                record = PidLockRecord(
                    pid=new_pid,
                    start_time_ns=identity.start_time_ns,
                    cmdline=list(identity.cmdline) if identity.cmdline else [str(a) for a in argv],
                    executable=identity.executable or (str(argv[0]) if argv else ""),
                    created_at_utc=_utc_now_iso(),
                    daemon_name=self.daemon_name,
                )
                self.write_lock(record)
            except Exception:
                try:
                    terminate_fn = getattr(proc, "terminate", None)
                    if callable(terminate_fn):
                        terminate_fn()
                    else:
                        self.inspector.terminate(new_pid)
                except Exception:
                    try:
                        self.inspector.terminate(new_pid)
                    except Exception:
                        pass
                raise

            return LaunchReceipt(
                status=launch_status,
                pid=new_pid,
                daemon_name=self.daemon_name,
                lock_path=str(self.lock_path),
                breakaway_fallback=breakaway_fallback,
                previous_pid=previous_pid,
                identity_verified=bool(identity.alive),
            )

    def stop_verified(self) -> dict[str, Any]:
        with _interprocess_file_lock(self._sidecar_lock_path()):
            record = self.read_lock()
            if record is None:
                return {"stopped": False, "reason": "no_lock", "pid": None}

            matched, reason = self.verify_owner(record)
            if reason == "dead":
                self.lock_path.unlink(missing_ok=True)
                return {"stopped": False, "reason": "dead", "pid": record.pid}

            if not matched or reason != "active_match":
                return {"stopped": False, "reason": reason, "pid": record.pid}

            terminated = bool(self.inspector.terminate(record.pid))
            if terminated:
                self.lock_path.unlink(missing_ok=True)
            return {
                "stopped": terminated,
                "reason": "stopped" if terminated else "terminate_failed",
                "pid": record.pid,
            }


# ---------------------------------------------------------------------------
# Subsystem B: 60s Hook Watchdog & Tamper-Evident Audit Receipts
# ---------------------------------------------------------------------------


def _sanitize_audit_payload(payload: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in payload.items():
        key_str = str(key)
        if key_str.lower() in _SENSITIVE_AUDIT_KEYS:
            continue
        if isinstance(value, dict):
            clean[key_str] = _sanitize_audit_payload(value)
        else:
            clean[key_str] = value
    return clean


def compute_receipt_hash(
    seq: int,
    timestamp_utc: str,
    event_type: str,
    prev_hash: str,
    payload: dict[str, Any],
) -> str:
    """Compute SHA-256 hex digest over the canonical JSON representation of a receipt."""
    canonical_obj = {
        "seq": int(seq),
        "timestamp_utc": str(timestamp_utc),
        "event_type": str(event_type),
        "prev_hash": str(prev_hash),
        "payload": payload,
    }
    canonical = json.dumps(
        canonical_obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def append_audit_receipt(
    log_path: Path,
    event_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Append a hash-chained JSONL audit receipt without logging secrets or raw stdio."""
    path = Path(log_path)
    lock_file = path.with_suffix(path.suffix + ".lck")

    with _interprocess_file_lock(lock_file):
        next_seq = 0
        prev_hash = GENESIS_HASH

        if path.exists():
            lines = [
                line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
            ]
            if lines:
                last = json.loads(lines[-1])
                next_seq = int(last["seq"]) + 1
                prev_hash = str(last["hash"])

        clean_payload = _sanitize_audit_payload(dict(payload))
        timestamp_utc = _utc_now_iso()
        receipt_hash = compute_receipt_hash(
            next_seq,
            timestamp_utc,
            str(event_type),
            prev_hash,
            clean_payload,
        )
        record: dict[str, Any] = {
            "seq": next_seq,
            "timestamp_utc": timestamp_utc,
            "event_type": str(event_type),
            "prev_hash": prev_hash,
            "payload": clean_payload,
            "hash": receipt_hash,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
        return record


def verify_audit_chain(log_path: Path) -> dict[str, Any]:
    """Verify hash-chain integrity, sequence continuity, and JSON validity."""
    path = Path(log_path)
    if not path.exists():
        return {"valid": True, "count": 0, "error": None, "broken_seq": None}

    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {"valid": False, "count": 0, "error": str(exc), "broken_seq": 0}

    expected_seq = 0
    expected_prev_hash = GENESIS_HASH

    for raw_line in raw_lines:
        if not raw_line.strip():
            continue
        try:
            entry = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            return {
                "valid": False,
                "count": expected_seq,
                "error": f"invalid_json: {exc}",
                "broken_seq": expected_seq,
            }

        if not isinstance(entry, dict):
            return {
                "valid": False,
                "count": expected_seq,
                "error": "entry_not_object",
                "broken_seq": expected_seq,
            }

        seq = entry.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq != expected_seq:
            return {
                "valid": False,
                "count": expected_seq,
                "error": f"sequence_mismatch: expected {expected_seq}, got {seq}",
                "broken_seq": expected_seq,
            }

        prev_hash = entry.get("prev_hash")
        if prev_hash != expected_prev_hash:
            return {
                "valid": False,
                "count": expected_seq,
                "error": "prev_hash_mismatch",
                "broken_seq": expected_seq,
            }

        timestamp_utc = entry.get("timestamp_utc")
        event_type = entry.get("event_type")
        payload = entry.get("payload")
        recorded_hash = entry.get("hash")
        if (
            not isinstance(timestamp_utc, str)
            or not isinstance(event_type, str)
            or not isinstance(payload, dict)
            or not isinstance(recorded_hash, str)
        ):
            return {
                "valid": False,
                "count": expected_seq,
                "error": "missing_or_invalid_fields",
                "broken_seq": expected_seq,
            }

        computed = compute_receipt_hash(seq, timestamp_utc, event_type, prev_hash, payload)
        if computed != recorded_hash:
            return {
                "valid": False,
                "count": expected_seq,
                "error": "hash_mismatch",
                "broken_seq": expected_seq,
            }

        expected_prev_hash = recorded_hash
        expected_seq += 1

    return {"valid": True, "count": expected_seq, "error": None, "broken_seq": None}


@dataclass
class WatchdogProbeResult:
    """Outcome of a single HookWatchdog probe cycle."""

    ok: bool
    exit_code: int
    timed_out: bool = False
    error: str | None = None
    restored: bool = False
    restore_status: str = "not_needed"
    receipt_hash: str = ""
    infrastructure_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "exit_code": int(self.exit_code),
            "timed_out": bool(self.timed_out),
            "error": self.error,
            "restored": bool(self.restored),
            "restore_status": self.restore_status,
            "receipt_hash": self.receipt_hash,
            "infrastructure_error": bool(self.infrastructure_error),
        }


class HookWatchdog:
    """Periodic hook isolation canary with atomic known-good snapshot and restore."""

    def __init__(
        self,
        hooks_dir: Path,
        backup_dir: Path,
        audit_log: Path,
        *,
        plugin_root: Path | None = None,
        interval_s: float = DEFAULT_WATCHDOG_INTERVAL_S,
        probe_timeout_s: float = DEFAULT_PROBE_TIMEOUT_S,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self.hooks_dir = Path(hooks_dir)
        self.backup_dir = Path(backup_dir)
        self.audit_log = Path(audit_log)
        self.plugin_root = (
            Path(plugin_root)
            if plugin_root is not None
            else (self.hooks_dir.parent if self.hooks_dir.name == "hooks" else self.hooks_dir)
        )
        self.interval_s = float(interval_s)
        self.probe_timeout_s = float(probe_timeout_s)
        self.runner = runner

    def _canary_script_path(self) -> Path:
        return Path(__file__).resolve().parents[1] / "hook_isolation_canary.py"

    def build_probe_command(self) -> list[str]:
        canary_script_path = self._canary_script_path()
        return [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(canary_script_path),
            "--plugin-root",
            str(self.plugin_root),
            "--strict",
            "--json",
        ]

    def snapshot_known_good(self) -> dict[str, Any]:
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        files_copied = 0
        current_names: set[str] = set()
        if self.hooks_dir.is_dir():
            for entry in sorted(self.hooks_dir.iterdir()):
                if entry.is_file() and not entry.is_symlink():
                    _atomic_copy_file(entry, self.backup_dir / entry.name)
                    current_names.add(entry.name)
                    files_copied += 1

        # Prune obsolete files and empty obsolete subdirectories in backup_dir.
        for dirpath, dirnames, filenames in os.walk(self.backup_dir, topdown=False):
            current_dir = Path(dirpath)
            is_root = current_dir == self.backup_dir
            for fname in filenames:
                if not is_root or fname not in current_names:
                    try:
                        (current_dir / fname).unlink(missing_ok=True)
                    except OSError:
                        pass
            for dname in dirnames:
                sub_dir = current_dir / dname
                if sub_dir.is_symlink():
                    try:
                        sub_dir.unlink(missing_ok=True)
                    except OSError:
                        pass
                else:
                    try:
                        sub_dir.rmdir()
                    except OSError:
                        pass

        return {
            "snapshotted": files_copied > 0,
            "files_copied": files_copied,
            "backup_dir": str(self.backup_dir),
        }

    def restore_from_known_good(self) -> dict[str, Any]:
        if not self.backup_dir.is_dir():
            return {
                "restored": False,
                "status": "restore_failed",
                "reason": "missing_or_empty_backup",
                "files_restored": 0,
            }
        backup_files = [
            entry
            for entry in sorted(self.backup_dir.iterdir())
            if entry.is_file() and not entry.is_symlink()
        ]
        if not backup_files:
            return {
                "restored": False,
                "status": "restore_failed",
                "reason": "missing_or_empty_backup",
                "files_restored": 0,
            }

        self.hooks_dir.mkdir(parents=True, exist_ok=True)
        files_restored = 0
        for entry in backup_files:
            _atomic_copy_file(entry, self.hooks_dir / entry.name)
            files_restored += 1

        return {
            "restored": True,
            "status": "restored",
            "reason": "ok",
            "files_restored": files_restored,
        }

    def run_once(self, *, auto_restore: bool = True) -> WatchdogProbeResult:
        cmd = self.build_probe_command()
        canary_script = self._canary_script_path()
        run_fn = self.runner if self.runner is not None else subprocess.run
        silent_kwargs = _silent_subprocess_kwargs()

        exit_code = -1
        timed_out = False
        infrastructure_error = False
        error: str | None = None

        if self.runner is None and not canary_script.is_file():
            infrastructure_error = True
            error = "missing_canary_script"
        else:
            try:
                completed = run_fn(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=self.probe_timeout_s,
                    **silent_kwargs,
                )
                exit_code = int(getattr(completed, "returncode", -1))
                raw_stdout = getattr(completed, "stdout", None)
                stdout_str = raw_stdout if isinstance(raw_stdout, str) else ""

                if stdout_str.strip():
                    try:
                        parsed = json.loads(stdout_str)
                    except json.JSONDecodeError:
                        infrastructure_error = True
                        error = "probe_non_json_output"
                    else:
                        if not isinstance(parsed, dict):
                            infrastructure_error = True
                            error = "probe_non_json_output"
                        elif exit_code != 0:
                            error = f"probe_exit_{exit_code}"
                        elif parsed.get("ok") is False:
                            error = "probe_unhealthy"
                elif self.runner is None:
                    infrastructure_error = True
                    error = "probe_non_json_output"
                elif exit_code != 0:
                    error = f"probe_exit_{exit_code}"
            except subprocess.TimeoutExpired:
                timed_out = True
                infrastructure_error = True
                exit_code = -1
                error = "probe_timeout"
            except OSError as exc:
                infrastructure_error = True
                exit_code = -1
                error = str(exc)

        ok = (exit_code == 0) and not timed_out and not infrastructure_error and error is None
        if ok:
            snap = self.snapshot_known_good()
            receipt = append_audit_receipt(
                self.audit_log,
                "probe_ok",
                {
                    "exit_code": 0,
                    "hooks_dir": str(self.hooks_dir),
                    "files_snapshotted": int(snap["files_copied"]),
                },
            )
            return WatchdogProbeResult(
                ok=True,
                exit_code=0,
                timed_out=False,
                error=None,
                restored=False,
                restore_status="not_needed",
                receipt_hash=str(receipt["hash"]),
                infrastructure_error=False,
            )

        restored = False
        restore_status = "skipped"
        if auto_restore:
            restore_info = self.restore_from_known_good()
            restored = bool(restore_info["restored"])
            restore_status = str(restore_info["status"])

        receipt = append_audit_receipt(
            self.audit_log,
            "probe_failed",
            {
                "exit_code": exit_code,
                "timed_out": timed_out,
                "infrastructure_error": infrastructure_error,
                "error": error,
                "restored": restored,
                "restore_status": restore_status,
            },
        )
        return WatchdogProbeResult(
            ok=False,
            exit_code=exit_code,
            timed_out=timed_out,
            error=error,
            restored=restored,
            restore_status=restore_status,
            receipt_hash=str(receipt["hash"]),
            infrastructure_error=infrastructure_error,
        )


# ---------------------------------------------------------------------------
# Subsystem C: Disk-Pressure Reaper
# ---------------------------------------------------------------------------


@dataclass
class DriveStatus:
    """Disk usage summary and pressure classification for a single drive/mount."""

    drive: str
    total_gb: float
    free_gb: float
    used_gb: float
    used_pct: float
    pressure_level: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "drive": self.drive,
            "total_gb": self.total_gb,
            "free_gb": self.free_gb,
            "used_gb": self.used_gb,
            "used_pct": self.used_pct,
            "pressure_level": self.pressure_level,
        }


@dataclass
class ReaperReport:
    """Structured report of a DiskPressureReaper pass."""

    reaped_count: int
    bytes_freed: int
    reaped_paths: list[str]
    skipped_protected: list[str]
    errors: list[str]
    dry_run: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "reaped_count": int(self.reaped_count),
            "bytes_freed": int(self.bytes_freed),
            "reaped_paths": list(self.reaped_paths),
            "skipped_protected": list(self.skipped_protected),
            "errors": list(self.errors),
            "dry_run": bool(self.dry_run),
        }


def discover_active_git_worktrees(repo_root: Path | None = None) -> list[Path]:
    """Return resolved Paths of all active git worktrees via `git worktree list --porcelain`."""
    try:
        completed = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo_root) if repo_root is not None else None,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=15.0,
            **_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []

    if completed.returncode != 0:
        return []

    worktrees: list[Path] = []
    seen: set[str] = set()
    for line in completed.stdout.splitlines():
        if line.startswith("worktree "):
            raw_path = line[len("worktree ") :].strip()
            if not raw_path:
                continue
            resolved = Path(raw_path).resolve()
            key = _norm_path_for_compare(str(resolved))
            if key not in seen:
                seen.add(key)
                worktrees.append(resolved)
    return worktrees


class DiskPressureReaper:
    """Monitors drive pressure and safely reaps stale artifacts in ephemeral roots."""

    def __init__(
        self,
        *,
        drives: Sequence[Path] | None = None,
        ephemeral_roots: Sequence[Path] = (),
        protected_paths: Sequence[Path] = (),
        repo_root: Path | None = None,
        warning_free_gb: float = 10.0,
        critical_free_gb: float = 3.0,
        warning_used_pct: float = 85.0,
        critical_used_pct: float = 95.0,
        disk_usage_fn: Callable[[Path], Any] | None = None,
    ) -> None:
        self.drives = [Path(d) for d in drives] if drives is not None else None
        self.ephemeral_roots = [Path(r) for r in ephemeral_roots]
        self.protected_paths = [Path(p) for p in protected_paths]
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self.warning_free_gb = float(warning_free_gb)
        self.critical_free_gb = float(critical_free_gb)
        self.warning_used_pct = float(warning_used_pct)
        self.critical_used_pct = float(critical_used_pct)
        self.disk_usage_fn: Callable[[Path], Any] = (
            disk_usage_fn if disk_usage_fn is not None else shutil.disk_usage
        )

    def _canonical_drive_key(self, drive_path: Path) -> tuple[str, str]:
        resolved = drive_path.resolve()
        if sys.platform == "win32":
            anchor = resolved.anchor or str(resolved)
            return _norm_path_for_compare(anchor), anchor
        try:
            dev_id = str(os.stat(resolved).st_dev)
            return dev_id, str(resolved.anchor or resolved)
        except OSError:
            anchor = resolved.anchor or str(resolved)
            return anchor, anchor

    def report_drives(self) -> list[DriveStatus]:
        candidates = self.drives if self.drives is not None else [Path.cwd()]
        seen_keys: set[str] = set()
        statuses: list[DriveStatus] = []

        for drive_path in candidates:
            key, label = self._canonical_drive_key(drive_path)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            usage = self.disk_usage_fn(drive_path)
            total = float(usage.total)
            used = float(usage.used)
            free = float(usage.free)
            total_gb = round(total / _BYTES_PER_GB, 3)
            free_gb = round(free / _BYTES_PER_GB, 3)
            used_gb = round(used / _BYTES_PER_GB, 3)
            used_pct = round((used / total) * 100.0, 2) if total > 0 else 0.0

            if free_gb <= self.critical_free_gb or used_pct >= self.critical_used_pct:
                pressure_level = "critical"
            elif free_gb <= self.warning_free_gb or used_pct >= self.warning_used_pct:
                pressure_level = "warning"
            else:
                pressure_level = "ok"

            statuses.append(
                DriveStatus(
                    drive=label,
                    total_gb=total_gb,
                    free_gb=free_gb,
                    used_gb=used_gb,
                    used_pct=used_pct,
                    pressure_level=pressure_level,
                )
            )
        return statuses

    def _is_path_protected(
        self,
        candidate: Path,
        resolved_root: Path,
        protected_resolved: list[Path],
    ) -> bool:
        if candidate.name == ".git" or ".git" in candidate.parts:
            return True

        if candidate.is_symlink():
            try:
                target = candidate.resolve()
            except OSError:
                return True
            if not _is_relative_to(target, resolved_root):
                return True

        try:
            resolved_candidate = candidate.resolve()
        except OSError:
            return True

        if resolved_candidate == resolved_root or not _is_relative_to(
            resolved_candidate, resolved_root
        ):
            return True

        for protected in protected_resolved:
            if (
                resolved_candidate == protected
                or _is_relative_to(resolved_candidate, protected)
                or _is_relative_to(protected, resolved_candidate)
            ):
                return True

        return False

    def _measure_and_validate_tree(
        self,
        entry: Path,
        resolved_root: Path,
        protected_resolved: list[Path],
    ) -> tuple[bool, int]:
        if self._is_path_protected(entry, resolved_root, protected_resolved):
            return False, 0

        if entry.is_symlink() or entry.is_file():
            try:
                return True, int(entry.lstat().st_size)
            except OSError:
                return True, 0

        total_bytes = 0
        for dirpath, dirnames, filenames in os.walk(entry, followlinks=False):
            current_dir = Path(dirpath)
            if self._is_path_protected(current_dir, resolved_root, protected_resolved):
                return False, 0
            for dname in dirnames:
                sub_dir = current_dir / dname
                if self._is_path_protected(sub_dir, resolved_root, protected_resolved):
                    return False, 0
            for fname in filenames:
                sub_file = current_dir / fname
                if self._is_path_protected(sub_file, resolved_root, protected_resolved):
                    return False, 0
                try:
                    total_bytes += int(sub_file.lstat().st_size)
                except OSError:
                    pass
        return True, total_bytes

    def reap(
        self,
        *,
        ttl_seconds: float = 3600.0,
        dry_run: bool = False,
        now: float | None = None,
    ) -> ReaperReport:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, (int, float))
            or not math.isfinite(ttl_seconds)
            or ttl_seconds < 0
        ):
            raise ValueError(
                f"ttl_seconds must be a finite non-negative number, got {ttl_seconds!r}"
            )
        current_time = time.time() if now is None else float(now)
        protected_resolved: list[Path] = [p.resolve() for p in self.protected_paths]
        if self.repo_root is not None:
            protected_resolved.extend(discover_active_git_worktrees(self.repo_root))

        reaped_paths: list[str] = []
        skipped_protected: list[str] = []
        errors: list[str] = []
        bytes_freed = 0

        for root in self.ephemeral_roots:
            if not root.exists() or not root.is_dir():
                continue
            resolved_root = root.resolve()

            try:
                entries = sorted(root.iterdir())
            except OSError as exc:
                errors.append(f"{root}: {exc}")
                continue

            for entry in entries:
                safe, entry_bytes = self._measure_and_validate_tree(
                    entry,
                    resolved_root,
                    protected_resolved,
                )
                if not safe:
                    skipped_protected.append(str(entry))
                    continue

                try:
                    stat_info = entry.lstat()
                except OSError as exc:
                    errors.append(f"{entry}: {exc}")
                    continue

                age = current_time - float(stat_info.st_mtime)
                if age <= ttl_seconds:
                    continue

                if dry_run:
                    reaped_paths.append(str(entry))
                    bytes_freed += entry_bytes
                    continue

                try:
                    if entry.is_symlink() or entry.is_file():
                        entry.unlink()
                    elif entry.is_dir():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink(missing_ok=True)
                    reaped_paths.append(str(entry))
                    bytes_freed += entry_bytes
                except OSError as exc:
                    errors.append(f"{entry}: {exc}")

        return ReaperReport(
            reaped_count=len(reaped_paths),
            bytes_freed=bytes_freed,
            reaped_paths=reaped_paths,
            skipped_protected=skipped_protected,
            errors=errors,
            dry_run=bool(dry_run),
        )


# ---------------------------------------------------------------------------
# Subsystem D: Zero-Poll Event-Driven Crash-Rescue Watchdog
# ---------------------------------------------------------------------------


def _is_valid_numeric_pid(pid: Any) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _collect_preserved_worktrees(
    repo_root: Path | None,
    protected_worktrees: Sequence[Path | str],
) -> tuple[str, ...]:
    seen: set[str] = set()
    collected: list[str] = []
    candidates: list[Path] = []
    if repo_root is not None:
        candidates.extend(discover_active_git_worktrees(Path(repo_root)))
    for wt in protected_worktrees:
        candidates.append(Path(wt).resolve())
    for wt_path in candidates:
        resolved_str = str(wt_path.resolve())
        key = _norm_path_for_compare(resolved_str)
        if key and key not in seen:
            seen.add(key)
            collected.append(resolved_str)
    return tuple(sorted(collected))


@dataclass(frozen=True)
class CrashRescueReceipt:
    """Immutable receipt for a crash-rescue watchdog action."""

    daemon_name: str
    target_pid: int | None
    action: str
    reason: str
    new_pid: int | None
    worktrees_preserved: tuple[str, ...]
    receipt_hash: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "daemon_name": self.daemon_name,
            "target_pid": self.target_pid,
            "action": self.action,
            "reason": self.reason,
            "new_pid": self.new_pid,
            "worktrees_preserved": list(self.worktrees_preserved),
            "receipt_hash": self.receipt_hash,
            "timestamp_utc": self.timestamp_utc,
        }


def rescue_wedged_or_dead_daemon(
    daemon_name: str,
    audit_log: Path,
    *,
    target_pid: int | None = None,
    pid_lock: SingletonPidLock | None = None,
    inspector: ProcessInspector | None = None,
    repo_root: Path | None = None,
    protected_worktrees: Sequence[Path | str] = (),
    wedged: bool = False,
    reason: str = "",
    restart_argv: Sequence[str] | None = None,
    restart_cwd: Path | None = None,
    restart_env: dict[str, str] | None = None,
    restart_log_path: Path | None = None,
    popen_factory: Callable[..., Any] | None = None,
) -> CrashRescueReceipt:
    """Inspect, safely terminate (exact PID only), and optionally restart a wedged/dead daemon."""
    worktrees_preserved = _collect_preserved_worktrees(repo_root, protected_worktrees)
    audit_path = Path(audit_log)
    name_str = str(daemon_name)

    def _emit(
        action: str,
        effective_pid: int | None,
        effective_reason: str,
        new_pid: int | None = None,
    ) -> CrashRescueReceipt:
        record = append_audit_receipt(
            audit_path,
            "crash_rescue",
            {
                "daemon_name": name_str,
                "target_pid": effective_pid,
                "action": action,
                "reason": effective_reason,
                "new_pid": new_pid,
                "worktrees_preserved": list(worktrees_preserved),
            },
        )
        return CrashRescueReceipt(
            daemon_name=name_str,
            target_pid=effective_pid,
            action=action,
            reason=effective_reason,
            new_pid=new_pid,
            worktrees_preserved=worktrees_preserved,
            receipt_hash=str(record["hash"]),
            timestamp_utc=str(record["timestamp_utc"]),
        )

    if target_pid is not None and not _is_valid_numeric_pid(target_pid):
        return _emit("skipped_invalid_pid", None, reason or "invalid_target_pid")

    active_inspector: ProcessInspector = (
        inspector
        if inspector is not None
        else (pid_lock.inspector if pid_lock is not None else DefaultProcessInspector())
    )
    lock_record = pid_lock.read_lock() if pid_lock is not None else None

    if lock_record is not None:
        if target_pid is not None and target_pid != lock_record.pid:
            return _emit(
                "skipped_pid_mismatch",
                target_pid,
                reason or "target_pid_differs_from_lock",
            )

        assert pid_lock is not None
        matched, verify_reason = pid_lock.verify_owner(lock_record)
        if verify_reason in ("pid_mismatch", "unverifiable_identity"):
            return _emit(
                "skipped_pid_mismatch",
                lock_record.pid,
                reason or verify_reason,
            )

        if matched:
            if not wedged:
                return _emit("already_healthy", lock_record.pid, reason or "active_match")
            active_inspector.terminate(lock_record.pid)
            pid_lock.lock_path.unlink(missing_ok=True)
            if restart_argv:
                launch_receipt = pid_lock.launch_or_attach(
                    list(restart_argv),
                    cwd=restart_cwd,
                    env=restart_env,
                    log_path=restart_log_path,
                    popen_factory=popen_factory,
                )
                return _emit(
                    "restarted",
                    lock_record.pid,
                    reason or "wedged_restarted",
                    new_pid=launch_receipt.pid,
                )
            return _emit("rescued", lock_record.pid, reason or "wedged_terminated")

        # Process is dead
        pid_lock.lock_path.unlink(missing_ok=True)
        if restart_argv:
            launch_receipt = pid_lock.launch_or_attach(
                list(restart_argv),
                cwd=restart_cwd,
                env=restart_env,
                log_path=restart_log_path,
                popen_factory=popen_factory,
            )
            return _emit(
                "restarted",
                lock_record.pid,
                reason or "dead_restarted",
                new_pid=launch_receipt.pid,
            )
        return _emit("rescued", lock_record.pid, reason or "dead_stale_lock_cleaned")

    # No lock record present
    if target_pid is None:
        if restart_argv and pid_lock is not None:
            launch_receipt = pid_lock.launch_or_attach(
                list(restart_argv),
                cwd=restart_cwd,
                env=restart_env,
                log_path=restart_log_path,
                popen_factory=popen_factory,
            )
            return _emit(
                "restarted",
                None,
                reason or "missing_lock_restarted",
                new_pid=launch_receipt.pid,
            )
        return _emit("rescued", None, reason or "no_active_pid")

    identity = active_inspector.inspect(target_pid)
    if identity.alive:
        if not wedged:
            return _emit("already_healthy", target_pid, reason or "process_alive")
        active_inspector.terminate(target_pid)
        if pid_lock is not None:
            pid_lock.lock_path.unlink(missing_ok=True)
        if restart_argv and pid_lock is not None:
            launch_receipt = pid_lock.launch_or_attach(
                list(restart_argv),
                cwd=restart_cwd,
                env=restart_env,
                log_path=restart_log_path,
                popen_factory=popen_factory,
            )
            return _emit(
                "restarted",
                target_pid,
                reason or "wedged_restarted",
                new_pid=launch_receipt.pid,
            )
        return _emit("rescued", target_pid, reason or "wedged_terminated")

    if pid_lock is not None:
        pid_lock.lock_path.unlink(missing_ok=True)
    if restart_argv and pid_lock is not None:
        launch_receipt = pid_lock.launch_or_attach(
            list(restart_argv),
            cwd=restart_cwd,
            env=restart_env,
            log_path=restart_log_path,
            popen_factory=popen_factory,
        )
        return _emit(
            "restarted",
            target_pid,
            reason or "dead_restarted",
            new_pid=launch_receipt.pid,
        )
    return _emit("rescued", target_pid, reason or "dead_process_cleaned")


class ZeroPollCrashRescueWatchdog:
    """Event-driven zero-poll crash-rescue watchdog using threading.Event and observers."""

    def __init__(
        self,
        daemon_name: str,
        audit_log: Path,
        *,
        pid_lock: SingletonPidLock | None = None,
        inspector: ProcessInspector | None = None,
        repo_root: Path | None = None,
        protected_worktrees: Sequence[Path | str] = (),
        on_rescue: Callable[[CrashRescueReceipt], None] | None = None,
    ) -> None:
        self.daemon_name = str(daemon_name)
        self.audit_log = Path(audit_log)
        self.pid_lock = pid_lock
        self.inspector = inspector
        self.repo_root = Path(repo_root) if repo_root is not None else None
        self.protected_worktrees = tuple(protected_worktrees)

        self._lock = threading.Lock()
        self._event = threading.Event()
        self._pending_events: list[dict[str, Any]] = []
        self._receipts: list[CrashRescueReceipt] = []
        self._observers: list[Callable[[CrashRescueReceipt], None]] = []
        if on_rescue is not None:
            self._observers.append(on_rescue)

    @property
    def receipts(self) -> tuple[CrashRescueReceipt, ...]:
        with self._lock:
            return tuple(self._receipts)

    def register_observer(self, callback: Callable[[CrashRescueReceipt], None]) -> None:
        with self._lock:
            self._observers.append(callback)

    def notify_event(
        self,
        event_kind: str,
        *,
        target_pid: int | None = None,
        wedged: bool = False,
        reason: str = "",
        restart_argv: Sequence[str] | None = None,
        restart_cwd: Path | None = None,
        restart_env: dict[str, str] | None = None,
        restart_log_path: Path | None = None,
        popen_factory: Callable[..., Any] | None = None,
    ) -> None:
        effective_reason = reason or str(event_kind)
        with self._lock:
            self._pending_events.append(
                {
                    "event_kind": str(event_kind),
                    "target_pid": target_pid,
                    "wedged": bool(wedged),
                    "reason": effective_reason,
                    "restart_argv": list(restart_argv) if restart_argv is not None else None,
                    "restart_cwd": restart_cwd,
                    "restart_env": restart_env,
                    "restart_log_path": restart_log_path,
                    "popen_factory": popen_factory,
                }
            )
            self._event.set()

    def wait_for_event(self, timeout_s: float | None = None) -> bool:
        return self._event.wait(timeout=timeout_s)

    def rescue_now(
        self,
        *,
        target_pid: int | None = None,
        wedged: bool = False,
        reason: str = "",
        restart_argv: Sequence[str] | None = None,
        restart_cwd: Path | None = None,
        restart_env: dict[str, str] | None = None,
        restart_log_path: Path | None = None,
        popen_factory: Callable[..., Any] | None = None,
    ) -> CrashRescueReceipt:
        receipt = rescue_wedged_or_dead_daemon(
            self.daemon_name,
            self.audit_log,
            target_pid=target_pid,
            pid_lock=self.pid_lock,
            inspector=self.inspector,
            repo_root=self.repo_root,
            protected_worktrees=self.protected_worktrees,
            wedged=wedged,
            reason=reason,
            restart_argv=restart_argv,
            restart_cwd=restart_cwd,
            restart_env=restart_env,
            restart_log_path=restart_log_path,
            popen_factory=popen_factory,
        )
        with self._lock:
            self._receipts.append(receipt)
            observers = list(self._observers)
        for observer in observers:
            observer(receipt)
        return receipt

    def drain_and_rescue(self) -> list[CrashRescueReceipt]:
        with self._lock:
            events = list(self._pending_events)
            self._pending_events.clear()
            self._event.clear()

        results: list[CrashRescueReceipt] = []
        for evt in events:
            results.append(
                self.rescue_now(
                    target_pid=evt["target_pid"],
                    wedged=evt["wedged"],
                    reason=evt["reason"],
                    restart_argv=evt["restart_argv"],
                    restart_cwd=evt["restart_cwd"],
                    restart_env=evt["restart_env"],
                    restart_log_path=evt["restart_log_path"],
                    popen_factory=evt["popen_factory"],
                )
            )
        return results


__all__ = [
    "DEFAULT_PROBE_TIMEOUT_S",
    "DEFAULT_WATCHDOG_INTERVAL_S",
    "GENESIS_HASH",
    "WIN32_CREATE_BREAKAWAY_FROM_JOB",
    "WIN32_CREATE_NEW_CONSOLE",
    "WIN32_CREATE_NO_WINDOW",
    "WIN32_DETACHED_PROCESS",
    "CrashRescueReceipt",
    "DefaultProcessInspector",
    "DiskPressureReaper",
    "DriveStatus",
    "HookWatchdog",
    "LaunchReceipt",
    "PidLockRecord",
    "ProcessIdentity",
    "ProcessInspector",
    "ReaperReport",
    "SingletonPidLock",
    "WatchdogProbeResult",
    "ZeroPollCrashRescueWatchdog",
    "append_audit_receipt",
    "build_breakaway_subprocess_kwargs",
    "compute_receipt_hash",
    "discover_active_git_worktrees",
    "rescue_wedged_or_dead_daemon",
    "verify_audit_chain",
]
