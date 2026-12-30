"""Cross-platform OS file-lock and hash-chaining for Jev JSONL ledgers.

Pure Python 3.10+ standard library module with zero third-party dependencies.
Provides:
  - ``locked_jev_chain_file``: combines an in-process per-path ``RLock`` with
    an OS-level exclusive lock on ``<ledger_path>.lock`` (``msvcrt.locking`` on
    Windows, ``fcntl.flock`` on POSIX) with exponential backoff + jitter.
  - ``read_last_receipt_sha256``: returns the last valid non-empty JSONL
    record's ``receipt_sha256`` (or ``GENESIS_PREV_SHA256``).
  - ``append_jev_chain_record``: atomically chains and appends a JSONL record
    under the exclusive file lock with optional ``os.fsync``.
  - ``JevChainLock``: convenience context manager and appender wrapper.
"""

from __future__ import annotations

import errno
import json
import os
import random
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from typing import Self

from .jev_receipt_lock import (
    GENESIS_PREV_SHA256,
    canonical_json,
    compute_receipt_hash,
)

DEFAULT_LOCK_TIMEOUT_S = 15.0
_INITIAL_BACKOFF_S = 0.002
_MAX_BACKOFF_S = 0.05

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}

_RETRYABLE_ERRNOS = frozenset(
    err
    for err in (
        errno.EACCES,
        errno.EAGAIN,
        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
        getattr(errno, "EDEADLK", None),
    )
    if err is not None
)
_RETRYABLE_WINERRORS = frozenset((5, 32, 33))


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def _sleep_backoff(attempt: int, deadline: float) -> None:
    base = min(_MAX_BACKOFF_S, _INITIAL_BACKOFF_S * (1.5 ** min(attempt, 12)))
    jitter = random.uniform(0.0, base * 0.5)
    remaining = max(0.0, deadline - time.monotonic())
    delay = min(remaining, base + jitter)
    if delay > 0.0:
        time.sleep(delay)


def _is_retryable_lock_error(exc: OSError) -> bool:
    if isinstance(exc, (PermissionError, BlockingIOError)):
        return True
    if exc.errno in _RETRYABLE_ERRNOS:
        return True
    winerror = getattr(exc, "winerror", None)
    return winerror in _RETRYABLE_WINERRORS


def _lock_path_for(ledger_path: Path | str) -> Path:
    path = Path(ledger_path)
    return Path(f"{path}.lock")


@contextmanager
def locked_jev_chain_file(
    ledger_path: Path | str,
    *,
    timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Iterator[None]:
    """Acquire an exclusive cross-thread + cross-process lock for *ledger_path*.

    Locks ``<ledger_path>.lock`` using ``msvcrt.locking(LK_NBLCK, 1)`` on
    Windows and ``fcntl.flock(LOCK_EX | LOCK_NB)`` on POSIX with exponential
    backoff + jitter up to *timeout_s* seconds.
    """
    lock_path = _lock_path_for(ledger_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    thread_lock = _get_thread_lock(lock_path)

    acquired_thread = thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
    if not acquired_thread:
        raise TimeoutError(f"Timed out acquiring in-process Jev chain lock: {lock_path}")

    fd: int | None = None
    locked_os = False
    try:
        open_attempt = 0
        while True:
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                break
            except OSError as exc:
                if not _is_retryable_lock_error(exc) or time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out opening Jev chain lock file: {lock_path}") from exc
                _sleep_backoff(open_attempt, deadline)
                open_attempt += 1

        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            attempt = 0
            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked_os = True
                    break
                except OSError as exc:
                    if not _is_retryable_lock_error(exc):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring Windows Jev chain lock: {lock_path}"
                        ) from exc
                    _sleep_backoff(attempt, deadline)
                    attempt += 1
        else:
            import fcntl

            attempt = 0
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked_os = True
                    break
                except OSError as exc:
                    if not _is_retryable_lock_error(exc):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring POSIX Jev chain lock: {lock_path}"
                        ) from exc
                    _sleep_backoff(attempt, deadline)
                    attempt += 1

        yield
    finally:
        if fd is not None:
            if locked_os:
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
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def read_last_receipt_sha256(ledger_path: Path | str) -> str:
    """Return the last valid JSONL record's ``receipt_sha256``, or genesis."""
    path = Path(ledger_path)
    if not path.exists():
        return GENESIS_PREV_SHA256
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return GENESIS_PREV_SHA256
    for line in reversed(raw_lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, Mapping):
            digest = obj.get("receipt_sha256")
            if isinstance(digest, str) and digest:
                return digest
    return GENESIS_PREV_SHA256


def append_jev_chain_record(
    ledger_path: Path | str,
    record: Mapping[str, Any],
    *,
    timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    fsync: bool = True,
) -> dict[str, Any]:
    """Atomically chain *record* and append it to *ledger_path* as canonical JSONL."""
    target = Path(ledger_path)
    with locked_jev_chain_file(target, timeout_s=timeout_s):
        target.parent.mkdir(parents=True, exist_ok=True)
        prev_sha = read_last_receipt_sha256(target)
        chained: dict[str, Any] = dict(record)
        chained["prev_receipt_sha256"] = prev_sha
        chained["receipt_sha256"] = compute_receipt_hash(chained)
        line = (canonical_json(chained) + "\n").encode("utf-8")
        with target.open("ab") as fh:
            fh.write(line)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        return chained


class JevChainLock:
    """Convenience wrapper around ``locked_jev_chain_file`` and ``append_jev_chain_record``."""

    def __init__(
        self,
        ledger_path: Path | str,
        *,
        timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
        fsync: bool = True,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.timeout_s = float(timeout_s)
        self.fsync = bool(fsync)
        self._cm: Any = None

    def __enter__(self) -> Self:
        self._cm = locked_jev_chain_file(self.ledger_path, timeout_s=self.timeout_s)
        self._cm.__enter__()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        cm = self._cm
        self._cm = None
        if cm is not None:
            return cm.__exit__(exc_type, exc, tb)
        return None

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return append_jev_chain_record(
            self.ledger_path,
            record,
            timeout_s=self.timeout_s,
            fsync=self.fsync,
        )


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_S",
    "GENESIS_PREV_SHA256",
    "JevChainLock",
    "append_jev_chain_record",
    "canonical_json",
    "compute_receipt_hash",
    "locked_jev_chain_file",
    "read_last_receipt_sha256",
]
