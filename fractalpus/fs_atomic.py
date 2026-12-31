"""Windows-safe atomic filesystem writes, retried replace, and lock path normalization.

Pure Python 3.10+ standard library implementation with zero external dependencies.
"""

from __future__ import annotations

import errno
import json
import os
import random
import secrets
import threading
import time
from pathlib import Path
from typing import Any

__all__ = [
    "atomic_replace_with_retry",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "is_transient_fs_error",
    "normalize_lock_path",
]

_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32})
_TRANSIENT_POSIX_ERRNOS: frozenset[int] = frozenset({errno.EACCES, errno.EBUSY})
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
) -> None:
    """Replace ``dst`` with ``src`` via ``os.replace``, retrying transient FS errors.

    Uses exponential backoff with random jitter on Windows ``PermissionError`` /
    ``OSError`` with ``winerror in (5, 32)`` and POSIX ``errno in (EACCES, EBUSY)``.
    """
    src_str = os.fspath(src)
    dst_str = os.fspath(dst)
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src_str, dst_str)
            return
        except OSError as exc:
            if not is_transient_fs_error(exc) or attempt >= attempts - 1:
                raise
            exp_delay = float(base_delay_s) * (2 ** min(attempt, 6))
            jitter = random.uniform(0.0, exp_delay * 0.5)
            time.sleep(exp_delay + jitter)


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
