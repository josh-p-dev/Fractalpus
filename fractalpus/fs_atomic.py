"""Windows-safe atomic filesystem writes, retried replace, and lock path normalization.

Pure Python 3.10+ standard library implementation with zero external dependencies.
"""

from __future__ import annotations

import errno
import json
import os
import random
import secrets
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

__all__ = [
    "acquire_file_lock",
    "atomic_file_lock",
    "atomic_replace_with_retry",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "is_transient_fs_error",
    "normalize_lock_path",
]

_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})
_TRANSIENT_POSIX_ERRNOS: frozenset[int] = frozenset(
    {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EBUSY}
)
_TMP_CREATE_MAX_ATTEMPTS = 8


def is_transient_fs_error(exc: BaseException) -> bool:
    """Return True for transient Windows/POSIX sharing or lock-contention errors."""
    if isinstance(exc, PermissionError):
        return True
    if isinstance(exc, OSError):
        winerror = getattr(exc, "winerror", None)
        if winerror in _TRANSIENT_WINERRORS:
            return True
        if exc.errno in _TRANSIENT_POSIX_ERRNOS:
            return True
    return False


def normalize_lock_path(path: Path | str) -> Path:
    """Return the lockfile path for ``path`` without ever producing ``*.lock.lock``."""
    target = Path(path)
    if target.name.lower().endswith(".lock"):
        return target
    return target.with_name(f"{target.name}.lock")


def atomic_replace_with_retry(
    src: Path | str,
    dst: Path | str,
    *,
    max_attempts: int = 10,
    base_delay_s: float = 0.005,
    max_delay_s: float = 0.25,
    timeout_s: float | None = None,
) -> None:
    """Replace ``dst`` with ``src`` via ``os.replace``, retrying transient FS errors.

    Uses exponential backoff with random jitter on Windows ``PermissionError`` /
    ``OSError`` with ``winerror in (5, 32, 33)`` and POSIX
    ``errno in (EACCES, EAGAIN, EWOULDBLOCK, EBUSY)``.
    """
    src_str = os.fspath(src)
    dst_str = os.fspath(dst)
    attempts = max(1, int(max_attempts))
    start = time.monotonic()
    deadline = (start + max(0.0, float(timeout_s))) if timeout_s is not None else None
    attempt = 0
    while True:
        try:
            os.replace(src_str, dst_str)
            return
        except OSError as exc:
            if not is_transient_fs_error(exc):
                raise
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise
            elif attempt >= attempts - 1:
                raise
            exp_delay = min(float(max_delay_s), float(base_delay_s) * (2 ** min(attempt, 8)))
            jitter = random.uniform(0.0, exp_delay * 0.5)
            delay = exp_delay + jitter
            if deadline is not None:
                delay = min(delay, max(0.0, deadline - time.monotonic()))
            time.sleep(delay)
            attempt += 1


def _holder_meta_path(lock_path: Path) -> Path:
    return lock_path.with_name(f"{lock_path.name}.holder")


def _write_holder_meta(holder_path: Path) -> None:
    payload = {
        "pid": os.getpid(),
        "acquired_at_utc": datetime.now(timezone.utc).isoformat(),
        "hostname": socket.gethostname(),
    }
    try:
        holder_path.write_text(
            json.dumps(payload, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _read_holder_meta(holder_path: Path) -> dict[str, Any] | None:
    try:
        if not holder_path.is_file():
            return None
        data = json.loads(holder_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _cleanup_holder_meta(holder_path: Path) -> None:
    try:
        meta = _read_holder_meta(holder_path)
        if meta is not None and meta.get("pid") != os.getpid():
            return
        holder_path.unlink(missing_ok=True)
    except OSError:
        pass


def _try_lock_fd(fd: int) -> None:
    if msvcrt is not None:
        if os.fstat(fd).st_size == 0:
            try:
                os.write(fd, b"0")
            except OSError:
                pass
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    elif fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    try:
        if msvcrt is not None:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextmanager
def atomic_file_lock(
    path: Path | str,
    *,
    timeout_s: float = 10.0,
    base_delay_s: float = 0.005,
    max_delay_s: float = 0.25,
) -> Iterator[Path]:
    """Acquire an exclusive non-blocking OS file lock with bounded jittered backoff.

    Writes lightweight holder metadata (``pid``, ``acquired_at_utc``, ``hostname``)
    to a ``<lock>.holder`` sidecar so it never interferes with Windows byte-0
    ``msvcrt.locking``. Raises ``TimeoutError`` with ``holder_pid``, lock path,
    ``waited_s``, and ``last_error`` when ``timeout_s`` is exhausted.
    """
    lock_path = normalize_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    holder_path = _holder_meta_path(lock_path)
    start = time.monotonic()
    deadline = start + max(0.0, float(timeout_s))
    last_err: BaseException | None = None
    locked = False
    with open(lock_path, "a+b") as fh:
        try:
            fd = fh.fileno()
            attempt = 0
            while True:
                try:
                    _try_lock_fd(fd)
                    locked = True
                    break
                except OSError as exc:
                    last_err = exc
                    if not is_transient_fs_error(exc):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        waited_s = time.monotonic() - start
                        meta = _read_holder_meta(holder_path)
                        holder_pid = meta.get("pid") if isinstance(meta, dict) else "unknown"
                        raise TimeoutError(
                            f"Failed to acquire lock {lock_path} "
                            f"(holder_pid={holder_pid}, waited_s={waited_s:.3f}, "
                            f"last_error={last_err!r})"
                        ) from exc
                    exp_delay = min(
                        float(max_delay_s),
                        float(base_delay_s) * (2 ** min(attempt, 8)),
                    )
                    jitter = random.uniform(0.0, exp_delay * 0.5)
                    delay = min(exp_delay + jitter, max(0.0, remaining))
                    time.sleep(delay)
                    attempt += 1
            _write_holder_meta(holder_path)
            yield lock_path
        finally:
            if locked:
                _cleanup_holder_meta(holder_path)
                _unlock_fd(fh.fileno())


acquire_file_lock = atomic_file_lock


def _create_unique_tmp_file(target: Path) -> tuple[int, Path]:
    """Create an exclusive temp file in ``target.parent`` keyed by pid, tid, and nonce."""
    pid = os.getpid()
    tid = threading.get_ident()
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    last_exc: BaseException | None = None
    for _ in range(_TMP_CREATE_MAX_ATTEMPTS):
        nonce = secrets.token_hex(6)
        tmp_path = target.parent / f".{target.name}.{pid}.{tid}.{nonce}.tmp"
        try:
            fd = os.open(str(tmp_path), flags, 0o600)
            return fd, tmp_path
        except FileExistsError as exc:
            last_exc = exc
            continue
    raise FileExistsError(
        f"Failed to allocate unique temporary file for {target}"
    ) from last_exc


def atomic_write_bytes(path: Path | str, data: bytes) -> None:
    """Atomically write raw bytes to ``path`` via unique temp file, fsync, close, and replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = _create_unique_tmp_file(target)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        atomic_replace_with_retry(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_text(
    path: Path | str,
    text: str,
    encoding: str = "utf-8",
) -> None:
    """Atomically write text to ``path``."""
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(
    path: Path | str,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
) -> None:
    """Atomically write a JSON payload to ``path`` with trailing newline."""
    text = (
        json.dumps(payload, indent=indent, sort_keys=sort_keys, ensure_ascii=False)
        + "\n"
    )
    atomic_write_text(path, text, encoding="utf-8")
