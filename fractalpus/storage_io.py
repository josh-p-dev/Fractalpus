"""Windows-safe process file locking, atomic writes, JSONL I/O, and hashing.

Pure standard library implementation designed for multi-process and multi-thread
contention safety on both Windows and POSIX.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import random
import secrets
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import (
    atomic_replace_with_retry,
    is_transient_fs_error,
    normalize_lock_path,
)
from fractalpus.fs_atomic import atomic_write_bytes as _fs_atomic_write_bytes
from fractalpus.fs_atomic import atomic_write_json as _fs_atomic_write_json
from fractalpus.fs_atomic import atomic_write_text as _fs_atomic_write_text

__all__ = [
    "ProcessFileLock",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "drain_jsonl_spools",
    "file_lock",
    "locked_append_jsonl",
    "locked_read_jsonl",
    "locked_rewrite_jsonl",
    "normalize_lock_path",
    "sha256_canonical",
    "sha256_file",
    "spool_files_for",
]

_HASH_CHUNK_SIZE = 65536
_REPLACE_MAX_ATTEMPTS = 10
_REPLACE_BASE_DELAY_S = 0.005
_UNLINK_MAX_ATTEMPTS = 10
_UNLINK_RETRY_DELAY_S = 0.002
_LOCK_POLL_BASE_S = 0.002
_LOCK_POLL_MAX_S = 0.04
_LOCK_POLL_FLOOR_S = 0.0005
_FAST_APPEND_LOCK_BUDGET_S = 0.08
_SPOOL_COUNTER = itertools.count()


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
        cap = min(_LOCK_POLL_MAX_S, _LOCK_POLL_BASE_S * (1.5 ** min(attempt, 8)))
        delay = random.uniform(min(_LOCK_POLL_FLOOR_S, cap), cap)
        remaining = deadline - time.monotonic()
        if remaining > 0.0:
            time.sleep(min(delay, remaining))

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
                    os.write(fd, f"{os.getpid()}:{time.time()}\n".encode())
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

    def __enter__(self) -> ProcessFileLock:  # noqa: PYI034
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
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


def _spool_glob_pattern(target: Path) -> str:
    return f"{target.stem}.spool.*.jsonl"


def spool_files_for(path: Path) -> list[Path]:
    """Return sorted pending atomic spool files associated with ``path``."""
    target = Path(path)
    if not target.parent.is_dir():
        return []
    return sorted(target.parent.glob(_spool_glob_pattern(target)))


def _unlink_with_retry(path: Path) -> None:
    for attempt in range(_UNLINK_MAX_ATTEMPTS):
        try:
            os.unlink(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if not is_transient_fs_error(exc):
                return
            delay = _UNLINK_RETRY_DELAY_S * (2 ** min(attempt, 4))
            time.sleep(delay + random.uniform(0.0, delay * 0.5))


def _write_spool_file(target: Path, line: str) -> Path:
    """Atomically write a complete JSONL record to a per-PID spool file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    ns = time.time_ns()
    seq = next(_SPOOL_COUNTER)
    token = secrets.token_hex(4)
    tmp_path = target.parent / f".{target.stem}.spooltmp.{pid}.{ns}.{seq}.{token}.tmp"
    spool_path = target.parent / f"{target.stem}.spool.{pid}.{ns}.{seq}.{token}.jsonl"
    payload = line if line.endswith("\n") else f"{line}\n"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp_path, spool_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return spool_path


def _drain_jsonl_spools_locked(target: Path) -> int:
    """Merge all valid lines from pending spool files into ``target``.

    Caller MUST already hold ``file_lock(target)``.
    """
    spools = spool_files_for(target)
    if not spools:
        return 0
    lines_to_merge: list[str] = []
    drained: list[Path] = []
    for spool_path in spools:
        try:
            raw_text = spool_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            if is_transient_fs_error(exc):
                continue
            raise
        for raw_line in raw_text.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            lines_to_merge.append(stripped + "\n")
        drained.append(spool_path)

    if lines_to_merge:
        target.parent.mkdir(parents=True, exist_ok=True)
        needs_leading_newline = False
        if target.exists():
            try:
                size = target.stat().st_size
                if size > 0:
                    with open(target, "rb") as check_fh:
                        check_fh.seek(-1, os.SEEK_END)
                        needs_leading_newline = check_fh.read(1) != b"\n"
            except OSError:
                needs_leading_newline = False
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            if needs_leading_newline:
                fh.write("\n")
            fh.writelines(lines_to_merge)
            fh.flush()
            os.fsync(fh.fileno())

    for spool_path in drained:
        _unlink_with_retry(spool_path)

    return len(lines_to_merge)


def drain_jsonl_spools(
    path: Path,
    *,
    timeout_s: float = 10.0,
) -> int:
    """Acquire ``file_lock(path)`` and merge pending atomic spool files into ``path``."""
    target = Path(path)
    if not spool_files_for(target):
        return 0
    with file_lock(target, timeout_s=timeout_s):
        return _drain_jsonl_spools_locked(target)


def locked_append_jsonl(
    path: Path,
    record: dict[str, Any],
    *,
    timeout_s: float = 10.0,
    lock_budget_s: float | None = None,
    spool_on_timeout: bool = True,
) -> None:
    """Append a single JSON record to ``path`` under ``file_lock``.

    When ``spool_on_timeout`` is True (default), lock acquisition uses a fast
    wait budget (``lock_budget_s`` or ``min(timeout_s, 0.08)``) and falls back
    to an atomic per-PID spool file on contention instead of stalling or
    raising ``TimeoutError``. Pending spool files are opportunistically drained
    whenever the lock is subsequently acquired or read via ``locked_read_jsonl``.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n"
    if spool_on_timeout:
        if lock_budget_s is not None:
            wait_s = max(0.0, float(lock_budget_s))
        else:
            wait_s = min(max(0.0, float(timeout_s)), _FAST_APPEND_LOCK_BUDGET_S)
    else:
        wait_s = max(0.0, float(timeout_s))
    try:
        with file_lock(target, timeout_s=wait_s):
            _drain_jsonl_spools_locked(target)
            with open(target, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
    except TimeoutError:
        if not spool_on_timeout:
            raise
        _write_spool_file(target, line)


def locked_read_jsonl(
    path: Path,
    *,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Read all valid JSON object records from ``path`` under ``file_lock``.

    Opportunistically drains any pending atomic spool files for ``path`` before
    reading so no spooled record is missed.
    """
    target = Path(path)
    if not target.exists() and not spool_files_for(target):
        return []
    records: list[dict[str, Any]] = []
    with file_lock(target, timeout_s=timeout_s):
        _drain_jsonl_spools_locked(target)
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
