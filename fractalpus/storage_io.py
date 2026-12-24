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
import tempfile
import time
from typing import Any

__all__ = [
    "ProcessFileLock",
    "file_lock",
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
_LOCK_POLL_INTERVAL_S = 0.01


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
            content = self.lock_path.read_text(encoding="utf-8").strip()
            pid_str = content.split(":", 1)[0]
            if pid_str.isdigit() and not _is_pid_alive(int(pid_str)):
                return True
        except (FileNotFoundError, OSError, ValueError):
            return False
        return False

    def acquire(self) -> None:
        """Acquire the lock, blocking up to ``timeout_s`` seconds."""
        if self._fd is not None:
            raise RuntimeError(f"Lock already held: {self.lock_path}")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout_s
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
                    except (FileNotFoundError, OSError):
                        pass
                    continue
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {self.lock_path}")
                time.sleep(_LOCK_POLL_INTERVAL_S)
            except PermissionError:
                # Transient Windows sharing violation during concurrent unlink/create.
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out acquiring lock {self.lock_path}")
                time.sleep(_LOCK_POLL_INTERVAL_S)

    def release(self) -> None:
        """Release the lock and remove the lockfile."""
        fd = self._fd
        self._fd = None
        try:
            if fd is not None:
                os.close(fd)
        finally:
            for _ in range(_UNLINK_MAX_ATTEMPTS):
                try:
                    os.unlink(self.lock_path)
                    break
                except FileNotFoundError:
                    break
                except PermissionError:
                    time.sleep(_UNLINK_RETRY_DELAY_S)
                except OSError:
                    break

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
    """Context manager acquiring ``<path>.lock``."""
    target = Path(path)
    lock_path = target.with_name(f"{target.name}.lock")
    lock = ProcessFileLock(lock_path, timeout_s=timeout_s, stale_s=stale_s)
    with lock:
        yield lock


def _replace_with_retry(src: str, dst: Path) -> None:
    """Replace ``dst`` with ``src``, retrying transient Windows PermissionError."""
    for attempt in range(_REPLACE_MAX_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_MAX_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BASE_DELAY_S * (2 ** min(attempt, 5)))


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write raw bytes to ``path`` via temp file + fsync + replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Atomically write text to ``path``."""
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
) -> None:
    """Atomically write JSON payload to ``path``."""
    text = json.dumps(payload, indent=indent, sort_keys=sort_keys, ensure_ascii=False) + "\n"
    atomic_write_text(path, text, encoding="utf-8")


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
