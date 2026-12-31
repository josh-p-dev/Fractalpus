"""Windows-safe process file locking, atomic writes, JSONL I/O, and hashing.

Pure standard library implementation designed for multi-process and multi-thread
contention safety on both Windows and POSIX.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import random
import time
from typing import Any

from fractalpus.fs_atomic import (
    atomic_replace_with_retry,
    atomic_write_bytes as _fs_atomic_write_bytes,
    atomic_write_json as _fs_atomic_write_json,
    atomic_write_text as _fs_atomic_write_text,
    is_transient_fs_error,
    normalize_lock_path,
)

__all__ = [
    "ProcessFileLock",
    "file_lock",
    "normalize_lock_path",
    "atomic_write_bytes",
    "atomic_write_text",
    "atomic_write_json",
    "locked_append_jsonl",
    "locked_read_jsonl",
    "locked_rewrite_jsonl",
    "sha256_file",
    "sha256_canonical",
]

_HASH_CHUNK_SIZE = 65536
_REPLACE_MAX_ATTEMPTS = 10
_REPLACE_BASE_DELAY_S = 0.005
_UNLINK_MAX_ATTEMPTS = 10
_UNLINK_RETRY_DELAY_S = 0.002
_LOCK_POLL_BASE_S = 0.005
_LOCK_POLL_MAX_S = 0.08


def _is_pid_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` appears to be running."""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        err = kernel32.GetLastError()
        return err == ERROR_ACCESS_DENIED
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class ProcessFileLock:
    """Cross-process lockfile using atomic ``O_CREAT | O_EXCL`` creation.

    Stores ``{pid}:{timestamp}\\n`` in the lockfile so contending callers can
    recover from dead processes and stale locks past ``stale_s``.
    """

    def __init__(
        self,
        lock_path: Path,
        timeout_s: float = 10.0,
        stale_s: float = 30.0,
    ) -> None:
        self.lock_path = Path(lock_path)
        self.timeout_s = float(timeout_s)
        self.stale_s = float(stale_s)
        self._fd: int | None = None

    def _is_lock_stale(self) -> bool:
        try:
            st = self.lock_path.stat()
            if time.time() - st.st_mtime > self.stale_s:
                return True
        except OSError:
            return False
        try:
            content = self.lock_path.read_text(encoding="utf-8").strip()
            pid_str = content.split(":", 1)[0]
            if pid_str.isdigit() and not _is_pid_alive(int(pid_str)):
                return True
        except (FileNotFoundError, OSError, ValueError):
            return False
        return False

    def _poll_sleep(self, attempt: int, deadline: float) -> None:
        base = min(_LOCK_POLL_MAX_S, _LOCK_POLL_BASE_S * (1.5 ** min(attempt, 8)))
        jitter = random.uniform(0.0, base)
        remaining = deadline - time.monotonic()
        if remaining > 0.0:
            time.sleep(min(base + jitter, remaining))

    def acquire(self) -> None:
        """Acquire the lock, blocking up to ``timeout_s`` seconds."""
        if self._fd is not None:
            raise RuntimeError(f"Lock already held: {self.lock_path}")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_s
        attempt = 0
        while True:
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                try:
                    os.write(fd, f"{os.getpid()}:{time.time()}\n".encode("utf-8"))
                    os.fsync(fd)
                except OSError:
                    pass
                self._fd = fd
                return
            except FileExistsError:
                if self._is_lock_stale():
                    try:
                        os.unlink(self.lock_path)
                        continue
                    except FileNotFoundError:
                        continue
                    except OSError as unlink_exc:
                        if not is_transient_fs_error(unlink_exc):
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out acquiring lock {self.lock_path}"
                            ) from unlink_exc
                        self._poll_sleep(attempt, deadline)
                        attempt += 1
                        continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {self.lock_path}")
                self._poll_sleep(attempt, deadline)
                attempt += 1
            except OSError as exc:
                if not is_transient_fs_error(exc):
                    raise
                # Transient Windows sharing violation (winerror 5/32) during concurrent
                # unlink/create or stale-lock cleanup.
                if self._is_lock_stale():
                    try:
                        os.unlink(self.lock_path)
                        continue
                    except FileNotFoundError:
                        continue
                    except OSError:
                        pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out acquiring lock {self.lock_path}"
                    ) from exc
                self._poll_sleep(attempt, deadline)
                attempt += 1

    def release(self) -> None:
        """Release the lock and remove the lockfile."""
        fd = self._fd
        self._fd = None
        try:
            if fd is not None:
                os.close(fd)
        finally:
            for attempt in range(_UNLINK_MAX_ATTEMPTS):
                try:
                    os.unlink(self.lock_path)
                    break
                except FileNotFoundError:
                    break
                except OSError as exc:
                    if not is_transient_fs_error(exc):
                        break
                    delay = _UNLINK_RETRY_DELAY_S * (2 ** min(attempt, 4))
                    time.sleep(delay + random.uniform(0.0, delay * 0.5))

    def __enter__(self) -> ProcessFileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


@contextmanager
def file_lock(
    path: Path,
    timeout_s: float = 10.0,
    stale_s: float = 30.0,
) -> Iterator[ProcessFileLock]:
    """Context manager acquiring normalized lockfile (never ``*.lock.lock``)."""
    lock_path = normalize_lock_path(path)
    lock = ProcessFileLock(lock_path, timeout_s=timeout_s, stale_s=stale_s)
    with lock:
        yield lock


def _replace_with_retry(src: str | Path, dst: Path | str) -> None:
    """Replace ``dst`` with ``src``, delegating to ``fractalpus.fs_atomic``."""
    atomic_replace_with_retry(
        src,
        dst,
        max_attempts=_REPLACE_MAX_ATTEMPTS,
        base_delay_s=_REPLACE_BASE_DELAY_S,
    )


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write raw bytes to ``path`` via temp file + fsync + replace."""
    _fs_atomic_write_bytes(path, data)


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write text to ``path``."""
    _fs_atomic_write_text(path, text, encoding=encoding)


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
) -> None:
    """Atomically write JSON payload to ``path``."""
    _fs_atomic_write_json(path, payload, indent=indent, sort_keys=sort_keys)


def locked_append_jsonl(
    path: Path,
    record: dict[str, Any],
    *,
    timeout_s: float = 10.0,
) -> None:
    """Append a single JSON record to ``path`` under ``file_lock``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    with file_lock(target, timeout_s=timeout_s):
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())


def locked_read_jsonl(
    path: Path,
    *,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Read all valid JSON object records from ``path`` under ``file_lock``."""
    target = Path(path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    with file_lock(target, timeout_s=timeout_s):
        if not target.exists():
            return []
        with open(target, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
    return records


def locked_rewrite_jsonl(
    path: Path,
    records: Iterable[dict[str, Any]],
    *,
    timeout_s: float = 10.0,
) -> None:
    """Atomically rewrite ``path`` as JSONL records under ``file_lock``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(
        json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n"
        for rec in records
    )
    with file_lock(target, timeout_s=timeout_s):
        atomic_write_text(target, content, encoding="utf-8")


def sha256_file(path: Path) -> str:
    """Return the hex SHA-256 digest of ``path`` using 64KB streaming chunks."""
    digest = hashlib.sha256()
    with open(Path(path), "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sha256_canonical(obj: Any) -> str:
    """Return the hex SHA-256 digest of the canonical JSON form of ``obj``."""
    canonical = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()
