"""Cross-process atomic append lock and hash-chaining for Jev receipt ledgers.

Pure Python 3.10+ standard library module with zero third-party dependencies.
Provides:
  - Cross-process + cross-thread advisory locking on ``<ledger>.lock`` using
    ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX with bounded
    retry/backoff.
  - Canonical JSON serialization and SHA-256 receipt hashing matching
    ``scripts/jev_receipts.py``.
  - ``append_chained_jev_receipt`` to atomically read the tail hash, set
    ``prev_receipt_sha256``, compute ``receipt_sha256``, append the JSON line,
    flush, and ``os.fsync`` inside a single lock critical section.
  - ``ensure_locked_receipt_writer`` to ensure a ``jev_receipts`` module's
    ``append_receipt`` executes under this lock with retry/backoff without
    ever holding the lock during network calls.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import random
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

GENESIS_PREV_SHA256 = "0" * 64
DEFAULT_LOCK_TIMEOUT_S = 10.0
_INITIAL_BACKOFF_S = 0.002
_MAX_BACKOFF_S = 0.05
_TAIL_READ_CHUNK_BYTES = 65536

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def canonical_json(obj: Any) -> str:
    """Serialize *obj* to canonical deterministic JSON matching ``jev_receipts``."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_sha256(obj: Any) -> str:
    """Return the lowercase hex SHA-256 digest of ``canonical_json(obj)``."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def compute_receipt_hash(record: Mapping[str, Any]) -> str:
    """Compute canonical ``receipt_sha256`` over all fields except ``receipt_sha256``."""
    payload = {k: v for k, v in record.items() if k != "receipt_sha256"}
    return canonical_sha256(payload)


def _sleep_backoff(attempt: int, deadline: float) -> None:
    base = min(_MAX_BACKOFF_S, _INITIAL_BACKOFF_S * (1.5 ** min(attempt, 12)))
    jitter = random.uniform(0.0, base * 0.5)
    remaining = max(0.0, deadline - time.monotonic())
    delay = min(remaining, base + jitter)
    if delay > 0.0:
        time.sleep(delay)


@contextmanager
def jev_receipt_file_lock(
    lock_path: Path | str,
    *,
    timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> Iterator[None]:
    """Acquire an exclusive cross-thread + cross-process lock on *lock_path*.

    Uses ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX with
    exponential backoff + jitter up to *timeout_s* seconds.
    """
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    thread_lock = _get_thread_lock(target)

    acquired_thread = thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
    if not acquired_thread:
        raise TimeoutError(f"Timed out acquiring in-process receipt lock: {target}")

    fd: int | None = None
    try:
        # Open/create the companion lock file with retry for transient Windows sharing errors.
        open_attempt = 0
        while True:
            try:
                fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o600)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out opening receipt lock file: {target}")
                _sleep_backoff(open_attempt, deadline)
                open_attempt += 1

        if os.name == "nt":
            import msvcrt

            attempt = 0
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring receipt ledger lock: {target}"
                        )
                    _sleep_backoff(attempt, deadline)
                    attempt += 1
            try:
                yield
            finally:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl

            attempt = 0
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring receipt ledger lock: {target}"
                        )
                    _sleep_backoff(attempt, deadline)
                    attempt += 1
            try:
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        thread_lock.release()


def read_tail_receipt_sha256(path: Path | str) -> str:
    """Return the last valid ``receipt_sha256`` in *path*, or genesis hash."""
    ledger_path = Path(path)
    try:
        if not ledger_path.exists():
            return GENESIS_PREV_SHA256
        size = ledger_path.stat().st_size
        if size <= 0:
            return GENESIS_PREV_SHA256
    except OSError:
        return GENESIS_PREV_SHA256

    try:
        with ledger_path.open("rb") as fh:
            pos = size
            carry = b""
            while pos > 0:
                read_len = min(_TAIL_READ_CHUNK_BYTES, pos)
                pos -= read_len
                fh.seek(pos)
                chunk = fh.read(read_len)
                buf = chunk + carry
                lines = buf.splitlines()
                if pos > 0 and lines:
                    carry = lines[0]
                    scan_lines = lines[1:]
                else:
                    carry = b""
                    scan_lines = lines
                for raw_line in reversed(scan_lines):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        return GENESIS_PREV_SHA256
                    if not isinstance(obj, Mapping):
                        return GENESIS_PREV_SHA256
                    sha = obj.get("receipt_sha256")
                    return (
                        sha.strip()
                        if isinstance(sha, str) and sha.strip()
                        else GENESIS_PREV_SHA256
                    )
            if carry.strip():
                try:
                    obj = json.loads(carry.strip().decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    return GENESIS_PREV_SHA256
                if isinstance(obj, Mapping):
                    sha = obj.get("receipt_sha256")
                    if isinstance(sha, str) and sha.strip():
                        return sha.strip()
    except OSError:
        return GENESIS_PREV_SHA256

    return GENESIS_PREV_SHA256


def append_chained_jev_receipt(
    path: Path | str,
    record: Mapping[str, Any],
    *,
    timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    compute_hash: Callable[[Mapping[str, Any]], str] | None = None,
    fsync: bool = True,
) -> dict[str, Any]:
    """Atomically append a hash-chained JSONL receipt under a cross-process lock.

    Steps executed inside the exclusive lock critical section on ``<path>.lock``:
      1. Ensure parent directory exists.
      2. Read tail ``receipt_sha256`` (or ``GENESIS_PREV_SHA256`` if missing/empty).
      3. Set ``prev_receipt_sha256`` and compute ``receipt_sha256``.
      4. Append the canonical JSON line, flush, and optionally ``os.fsync``.
      5. Release the lock in ``finally``.
    """
    ledger_path = Path(path)
    lock_path = ledger_path.with_name(f"{ledger_path.name}.lock")
    hash_fn = compute_hash or compute_receipt_hash

    with jev_receipt_file_lock(lock_path, timeout_s=timeout_s):
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        prev_sha = read_tail_receipt_sha256(ledger_path)
        chained = dict(record)
        chained["prev_receipt_sha256"] = prev_sha
        chained["receipt_sha256"] = hash_fn(chained)
        line_bytes = (canonical_json(chained) + "\n").encode("utf-8")

        with open(ledger_path, "ab") as fh:
            fh.write(line_bytes)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())

    return chained


def _resolve_target_ledger_path(
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    default_path: Path | str | None,
) -> Path | None:
    raw_path = kwargs.get("path")
    if raw_path is None and len(args) >= 2:
        raw_path = args[1]
    if raw_path is None:
        raw_path = default_path
    if raw_path is None:
        return None
    return Path(raw_path)


def ensure_locked_receipt_writer(
    receipts_mod: Any,
    *,
    timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
) -> bool:
    """Wrap ``receipts_mod.append_receipt`` to serialize writes via ``jev_receipt_file_lock``.

    Idempotent: marks the wrapper so repeated calls do not stack wrappers.
    Does not mutate files on disk and never holds the lock across network calls.
    """
    if receipts_mod is None:
        return False
    current_append = getattr(receipts_mod, "append_receipt", None)
    if not callable(current_append):
        return False
    if getattr(current_append, "_jev_receipt_lock_wrapped", False):
        return True

    default_path = getattr(receipts_mod, "DEFAULT_RECEIPT_LEDGER_PATH", None)
    try:
        sig = inspect.signature(current_append)
        accepts_lock_timeout = "lock_timeout_s" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_lock_timeout = False

    def _locked_append_receipt(*args: Any, **kwargs: Any) -> Any:
        target = _resolve_target_ledger_path(args, kwargs, default_path)
        eff_timeout = max(
            float(kwargs.get("lock_timeout_s", timeout_s) or timeout_s),
            timeout_s,
        )
        if accepts_lock_timeout:
            kwargs["lock_timeout_s"] = eff_timeout
        if target is None:
            return current_append(*args, **kwargs)
        lock_path = target.with_name(f"{target.name}.lock")
        thread_lock = _get_thread_lock(lock_path)
        deadline = time.monotonic() + max(0.0, eff_timeout)
        if not thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError(f"Timed out acquiring in-process receipt lock: {lock_path}")
        try:
            attempt = 0
            while True:
                try:
                    return current_append(*args, **kwargs)
                except TimeoutError:
                    if time.monotonic() >= deadline:
                        raise
                    _sleep_backoff(attempt, deadline)
                    attempt += 1
        finally:
            thread_lock.release()

    _locked_append_receipt._jev_receipt_lock_wrapped = True  # type: ignore[attr-defined]
    _locked_append_receipt._wrapped_append_receipt = current_append  # type: ignore[attr-defined]
    receipts_mod.append_receipt = _locked_append_receipt
    return True


__all__ = [
    "DEFAULT_LOCK_TIMEOUT_S",
    "GENESIS_PREV_SHA256",
    "append_chained_jev_receipt",
    "canonical_json",
    "canonical_sha256",
    "compute_receipt_hash",
    "ensure_locked_receipt_writer",
    "jev_receipt_file_lock",
    "read_tail_receipt_sha256",
]
