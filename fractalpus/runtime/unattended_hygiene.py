"""Unattended workstation hygiene and exact-PID teardown guards (Issue #7240).

Provides pure-stdlib, cross-platform helpers for:
1. BOM-free UTF-8 atomic file writes (temp file in target directory, flush/fsync,
   ``os.replace``, temp cleanup on error).
2. Non-system-drive (non-``C:`` on Windows) temp/runtime directory redirection
   configured explicitly or via ``FRACTALPUS_RUNTIME_TEMP_DIR`` /
   ``FRACTALPUS_TEMP_DIR`` with graceful fallback to ``tempfile.gettempdir()``.
3. Exact-PID-only teardown guards: strict PID validation and structured
   termination receipts without any broad name-based kills.
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

UTF8_BOM = b"\xef\xbb\xbf"
_UTF8_BOM_STR = "\ufeff"

ENV_RUNTIME_TEMP_DIR = "FRACTALPUS_RUNTIME_TEMP_DIR"
ENV_TEMP_DIR = "FRACTALPUS_TEMP_DIR"

_PROCESS_TERMINATE = 0x0001
_STILL_ACTIVE = 259


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TempDirResolution:
    """Result of resolving a runtime/temp directory."""

    path: Path
    redirected: bool
    source: str
    fallback_reason: str | None = None


@dataclass(frozen=True)
class TeardownReceipt:
    """Structured receipt for an exact-PID termination attempt."""

    pid: int
    terminated: bool
    method: str
    already_exited: bool
    error: str | None
    timestamp: float


# ---------------------------------------------------------------------------
# BOM-free UTF-8 atomic file writes
# ---------------------------------------------------------------------------


def strip_utf8_bom_bytes(data: bytes) -> bytes:
    """Strip a leading UTF-8 BOM from bytes if present."""
    if data.startswith(UTF8_BOM):
        return data[len(UTF8_BOM) :]
    return data


def strip_utf8_bom_text(content: str) -> str:
    """Strip a leading Unicode BOM character from text if present."""
    if content.startswith(_UTF8_BOM_STR):
        return content[1:]
    return content


def atomic_write_bytes_nobom(
    path: str | os.PathLike[str],
    data: bytes,
    *,
    strip_bom: bool = True,
    fsync: bool = True,
) -> Path:
    """Atomically write raw bytes without a UTF-8 BOM.

    Writes to a temporary file in the destination directory, optionally calls
    ``os.fsync``, and replaces the target with ``os.replace``. Cleans up the
    temporary file if any step fails.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"data must be bytes-like, got {type(data).__name__}")
    raw = bytes(data)

    if raw.startswith(UTF8_BOM):
        if strip_bom:
            raw = raw[len(UTF8_BOM) :]
        else:
            raise ValueError("Refusing to write UTF-8 BOM when strip_bom=False")

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return target


def atomic_write_text_nobom(
    path: str | os.PathLike[str],
    content: str,
    *,
    strip_bom: bool = True,
    newline: str | None = None,
    fsync: bool = True,
) -> Path:
    """Atomically write UTF-8 text without a BOM, preserving trailing newlines."""
    if not isinstance(content, str):
        raise TypeError(f"content must be str, got {type(content).__name__}")

    text = content
    if text.startswith(_UTF8_BOM_STR):
        if strip_bom:
            text = text[1:]
        else:
            raise ValueError("Refusing to write UTF-8 BOM when strip_bom=False")

    if newline is not None:
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)

    return atomic_write_bytes_nobom(
        path,
        text.encode("utf-8"),
        strip_bom=strip_bom,
        fsync=fsync,
    )


atomic_write_text_utf8_nobom = atomic_write_text_nobom


# ---------------------------------------------------------------------------
# Non-C: temp / runtime directory redirection
# ---------------------------------------------------------------------------


def _is_windows_system_drive(path: Path, platform: str) -> bool:
    if platform != "win32":
        return False
    drive = path.drive or (str(path)[:2] if len(str(path)) >= 2 and str(path)[1] == ":" else "")
    return drive.upper() == "C:"


def _is_dir_writable(candidate: Path) -> bool:
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe_fd, probe_path = tempfile.mkstemp(prefix=".fp_probe_", dir=str(candidate))
        os.close(probe_fd)
        os.unlink(probe_path)
    except OSError:
        return False
    return True


def resolve_runtime_temp_dir(
    preferred: str | os.PathLike[str] | None = None,
    *,
    avoid_system_drive: bool = True,
    create: bool = True,
    env: dict[str, str] | None = None,
    platform: str | None = None,
) -> TempDirResolution:
    """Resolve a runtime/temp directory, avoiding ``C:`` on Windows when configured.

    Precedence:
    1. Explicit ``preferred`` parameter
    2. ``FRACTALPUS_RUNTIME_TEMP_DIR`` env var
    3. ``FRACTALPUS_TEMP_DIR`` env var
    4. Fallback to ``tempfile.gettempdir()``
    """
    active_env = os.environ if env is None else env
    active_platform = sys.platform if platform is None else platform
    default_temp = Path(tempfile.gettempdir())

    candidates: list[tuple[str, str]] = []
    if preferred is not None and str(preferred).strip():
        candidates.append((str(preferred).strip(), "explicit"))
    for key in (ENV_RUNTIME_TEMP_DIR, ENV_TEMP_DIR):
        val = active_env.get(key, "").strip()
        if val:
            candidates.append((val, f"env:{key}"))

    if not candidates:
        return TempDirResolution(
            path=default_temp,
            redirected=False,
            source="default",
            fallback_reason=None,
        )

    last_reason: str | None = None
    for raw_candidate, source in candidates:
        candidate = Path(raw_candidate)
        if avoid_system_drive and _is_windows_system_drive(candidate, active_platform):
            last_reason = f"system_drive_excluded:{source}"
            continue
        if create:
            if not _is_dir_writable(candidate):
                last_reason = f"unwritable:{source}"
                continue
        elif candidate.exists() and not candidate.is_dir():
            last_reason = f"not_a_directory:{source}"
            continue

        return TempDirResolution(
            path=candidate,
            redirected=True,
            source=source,
            fallback_reason=None,
        )

    return TempDirResolution(
        path=default_temp,
        redirected=False,
        source="default",
        fallback_reason=last_reason or "no_valid_candidate",
    )


# ---------------------------------------------------------------------------
# Exact-PID-only teardown guards
# ---------------------------------------------------------------------------


def validate_exact_pid(pid: Any, *, allow_self: bool = False) -> int:
    """Strictly validate that ``pid`` is a positive integer process ID.

    Rejects ``None``, ``bool``, ``float``, non-numeric strings, wildcards
    (``*``), process names, ``<= 0``, and the current process PID unless
    ``allow_self=True``.
    """
    if isinstance(pid, bool):
        raise ValueError(f"Invalid PID: boolean values are not allowed ({pid!r})")  # noqa: TRY004
    if isinstance(pid, int):
        parsed = pid
    elif isinstance(pid, str):
        stripped = pid.strip()
        if not stripped or not stripped.isdigit():
            raise ValueError(f"Invalid PID: expected positive integer digits, got {pid!r}")
        parsed = int(stripped)
    else:
        raise ValueError(f"Invalid PID: expected int, got {type(pid).__name__} ({pid!r})")  # noqa: TRY004

    if parsed <= 0:
        raise ValueError(f"Invalid PID: must be > 0, got {parsed}")
    if not allow_self and parsed == os.getpid():
        raise ValueError(f"Refusing to target current process PID {parsed} (allow_self=False)")
    return parsed


def _terminate_exact_pid_win32(pid: int, *, force: bool) -> TeardownReceipt:
    now = time.time()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(_PROCESS_TERMINATE, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        # ERROR_INVALID_PARAMETER (87) typically indicates the PID does not exist.
        if err == 87:
            return TeardownReceipt(
                pid=pid,
                terminated=False,
                method="win32_open_process",
                already_exited=True,
                error=None,
                timestamp=now,
            )
        return TeardownReceipt(
            pid=pid,
            terminated=False,
            method="win32_open_process",
            already_exited=False,
            error=f"OpenProcess failed with error {err}",
            timestamp=now,
        )
    try:
        exit_code = 1 if force else 0
        ok = bool(kernel32.TerminateProcess(handle, exit_code))
        if not ok:
            err = ctypes.get_last_error()
            return TeardownReceipt(
                pid=pid,
                terminated=False,
                method="win32_terminate_process",
                already_exited=False,
                error=f"TerminateProcess failed with error {err}",
                timestamp=now,
            )
        return TeardownReceipt(
            pid=pid,
            terminated=True,
            method="win32_terminate_process",
            already_exited=False,
            error=None,
            timestamp=now,
        )
    finally:
        kernel32.CloseHandle(handle)


def _terminate_exact_pid_posix(pid: int, *, force: bool) -> TeardownReceipt:
    now = time.time()
    sig = signal.SIGKILL if force else signal.SIGTERM
    method = f"posix_kill_{sig.name.lower()}"
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return TeardownReceipt(
            pid=pid,
            terminated=False,
            method=method,
            already_exited=True,
            error=None,
            timestamp=now,
        )
    except OSError as exc:
        return TeardownReceipt(
            pid=pid,
            terminated=False,
            method=method,
            already_exited=False,
            error=str(exc),
            timestamp=now,
        )
    return TeardownReceipt(
        pid=pid,
        terminated=True,
        method=method,
        already_exited=False,
        error=None,
        timestamp=now,
    )


def terminate_exact_pid(
    pid: Any,
    *,
    force: bool = False,
    allow_self: bool = False,
) -> TeardownReceipt:
    """Terminate a single process by exact validated PID.

    Never invokes name-based killers (``taskkill /IM``, ``pkill``, ``killall``).
    """
    validated_pid = validate_exact_pid(pid, allow_self=allow_self)
    if sys.platform == "win32":
        return _terminate_exact_pid_win32(validated_pid, force=force)
    return _terminate_exact_pid_posix(validated_pid, force=force)


__all__ = [
    "ENV_RUNTIME_TEMP_DIR",
    "ENV_TEMP_DIR",
    "UTF8_BOM",
    "TeardownReceipt",
    "TempDirResolution",
    "atomic_write_bytes_nobom",
    "atomic_write_text_nobom",
    "atomic_write_text_utf8_nobom",
    "resolve_runtime_temp_dir",
    "strip_utf8_bom_bytes",
    "strip_utf8_bom_text",
    "terminate_exact_pid",
    "validate_exact_pid",
]
