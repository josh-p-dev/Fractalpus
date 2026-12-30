"""Hot-loop ledger coalescing, incremental reading, and ephemeral runtime placement.

Pure Python 3.10+ standard library implementation with zero hardcoded machine
paths and zero invented concurrency/slot caps.
"""

from __future__ import annotations

import atexit
import errno
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeVar

SCHEMA_VERSION = "1.0"
OPS_RUNTIME_DIR_ENV = "FRACTALPUS_OPS_RUNTIME_DIR"
DEFAULT_EPHEMERAL_FALLBACK_SUBDIR = "local_db"
DEFAULT_PREFIX_HASH_BYTES = 1024
DEFAULT_FLUSH_INTERVAL_S = 0.25
DEFAULT_MAX_BATCH_SIZE = 128
DEFAULT_DEDUP_WINDOW_S = 5.0
DEFAULT_EXCLUDE_PATTERNS: tuple[str, ...] = (
    ".ops/local_db/",
    ".ops/blood_db/",
    ".ops/*.sqlite*",
    ".ops/*.db-wal",
    ".ops/*.db-shm",
)
_VALID_PROVENANCES: frozenset[str] = frozenset(
    {"live_execution", "dry_run", "synthetic_test"}
)

_T = TypeVar("_T")
_SANITIZE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9._-]+")

__all__ = [
    "DEFAULT_DEDUP_WINDOW_S",
    "DEFAULT_EPHEMERAL_FALLBACK_SUBDIR",
    "DEFAULT_EXCLUDE_PATTERNS",
    "DEFAULT_FLUSH_INTERVAL_S",
    "DEFAULT_MAX_BATCH_SIZE",
    "DEFAULT_PREFIX_HASH_BYTES",
    "OPS_RUNTIME_DIR_ENV",
    "SCHEMA_VERSION",
    "BucketABypassError",
    "CoalescerStats",
    "ContentHashMemoizer",
    "EphemeralDbResolution",
    "GitExcludeAudit",
    "IdempotentReservationGuard",
    "IncrementalLedgerReader",
    "LedgerCursorState",
    "LedgerWriteCoalescer",
    "ReaderTelemetry",
    "atomic_write_json",
    "build_decision_envelope",
    "coalesce_transient_events",
    "emit_hemorrhage_decision_effect",
    "ensure_git_info_exclude",
    "resolve_ephemeral_db_dir",
    "resolve_git_common_dir",
]


class BucketABypassError(OSError):
    """Raised fail-closed when a Bucket-A synchronous durable append fails."""


@dataclass(frozen=True)
class LedgerCursorState:
    """Persisted incremental cursor metadata for an append-only JSONL ledger."""

    size: int
    mtime_ns: int
    offset: int
    prefix_hash: str
    prefix_len: int
    records_parsed: int = 0
    dev: int = 0
    ino: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all fields."""
        return {
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "offset": self.offset,
            "prefix_hash": self.prefix_hash,
            "prefix_len": self.prefix_len,
            "records_parsed": self.records_parsed,
            "dev": self.dev,
            "ino": self.ino,
        }


@dataclass(frozen=True)
class ReaderTelemetry:
    """Snapshot of incremental ledger reader efficiency counters."""

    bytes_read: int
    bytes_skipped: int
    full_reads: int
    incremental_reads: int
    cache_hits: int
    resets: int
    records_parsed: int
    last_offset: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all fields."""
        return {
            "bytes_read": self.bytes_read,
            "bytes_skipped": self.bytes_skipped,
            "full_reads": self.full_reads,
            "incremental_reads": self.incremental_reads,
            "cache_hits": self.cache_hits,
            "resets": self.resets,
            "records_parsed": self.records_parsed,
            "last_offset": self.last_offset,
        }


@dataclass(frozen=True)
class CoalescerStats:
    """Snapshot of write coalescer buffering, dedup, flush, and bypass counters."""

    buffered_events: int
    accepted_events: int
    coalesced_writes: int
    deduplicated_events: int
    physical_flushes: int
    bytes_written: int
    sync_bypasses: int
    expired_releases_suppressed: int
    sync_errors: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all fields."""
        return {
            "buffered_events": self.buffered_events,
            "accepted_events": self.accepted_events,
            "coalesced_writes": self.coalesced_writes,
            "deduplicated_events": self.deduplicated_events,
            "physical_flushes": self.physical_flushes,
            "bytes_written": self.bytes_written,
            "sync_bypasses": self.sync_bypasses,
            "expired_releases_suppressed": self.expired_releases_suppressed,
            "sync_errors": self.sync_errors,
        }


@dataclass(frozen=True)
class EphemeralDbResolution:
    """Resolved runtime location for an ephemeral local database."""

    db_name: str
    resolved_path: str
    base_dir: str
    source: str
    outside_repo: bool
    fallback_used: bool
    volume_reason: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all fields."""
        return {
            "db_name": self.db_name,
            "resolved_path": self.resolved_path,
            "base_dir": self.base_dir,
            "source": self.source,
            "outside_repo": self.outside_repo,
            "fallback_used": self.fallback_used,
            "volume_reason": self.volume_reason,
        }


@dataclass(frozen=True)
class GitExcludeAudit:
    """Audit result for idempotent `.git/info/exclude` protection."""

    repo_root: str
    git_common_dir: str
    exclude_file: str
    is_worktree: bool
    required_patterns: tuple[str, ...]
    existing_patterns: tuple[str, ...]
    missing_patterns: tuple[str, ...]
    added_patterns: tuple[str, ...]
    applied: bool
    protected: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of all fields."""
        return {
            "repo_root": self.repo_root,
            "git_common_dir": self.git_common_dir,
            "exclude_file": self.exclude_file,
            "is_worktree": self.is_worktree,
            "required_patterns": list(self.required_patterns),
            "existing_patterns": list(self.existing_patterns),
            "missing_patterns": list(self.missing_patterns),
            "added_patterns": list(self.added_patterns),
            "applied": self.applied,
            "protected": self.protected,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_prefix(path: Path, length: int) -> tuple[str, int]:
    if length <= 0:
        return "", 0
    with path.open("rb") as fh:
        data = fh.read(length)
    return hashlib.sha256(data).hexdigest(), len(data)


def _serialize_jsonl_record(record: Mapping[str, Any]) -> bytes:
    encoded = json.dumps(dict(record), separators=(",", ":"), ensure_ascii=False)
    return (encoded + "\n").encode("utf-8")


@contextmanager
def _cross_process_lock(lock_path: Path, timeout_s: float = 5.0) -> Iterator[None]:
    """Acquire an exclusive advisory lock on a sibling ``.lock`` file."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    sleep_s = 0.005

    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring Windows file lock: {lock_path}"
                        ) from exc
                    time.sleep(sleep_s)
                    sleep_s = min(sleep_s * 1.5, 0.02)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring POSIX file lock: {lock_path}"
                        )
                    time.sleep(sleep_s)
                    sleep_s = min(sleep_s * 1.5, 0.02)
        yield
    finally:
        if acquired:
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


class ContentHashMemoizer:
    """Thread-safe stat + prefix-hash memoizer for read-heavy config/state files."""

    def __init__(self, prefix_hash_bytes: int = DEFAULT_PREFIX_HASH_BYTES) -> None:
        self._prefix_hash_bytes = max(1, int(prefix_hash_bytes))
        self._lock = threading.RLock()
        self._entries: dict[Path, tuple[int, int, str, Any]] = {}
        self._cache_hits = 0
        self._cache_misses = 0
        self._bytes_hashed = 0

    def get_or_load(self, path: str | Path, loader: Callable[[Path], _T]) -> tuple[_T, bool]:
        """Return ``(value, cache_hit)``, reusing cached value if ``(size, mtime_ns)`` match."""
        resolved = Path(path).resolve()
        st = resolved.stat()
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)

        with self._lock:
            cached = self._entries.get(resolved)
            if cached is not None:
                c_size, c_mtime_ns, _c_hash, c_value = cached
                if size == c_size and mtime_ns == c_mtime_ns:
                    self._cache_hits += 1
                    return c_value, True

            prefix_len = min(size, self._prefix_hash_bytes)
            prefix_hash, read_len = _sha256_prefix(resolved, prefix_len)
            self._bytes_hashed += read_len
            value = loader(resolved)
            self._entries[resolved] = (size, mtime_ns, prefix_hash, value)
            self._cache_misses += 1
            return value, False

    def invalidate(self, path: str | Path | None = None) -> None:
        """Invalidate one cached entry or clear the entire memoizer cache."""
        with self._lock:
            if path is None:
                self._entries.clear()
            else:
                self._entries.pop(Path(path).resolve(), None)

    def stats(self) -> dict[str, int]:
        """Return hit/miss, hashed-byte, and entry-count metrics."""
        with self._lock:
            return {
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "bytes_hashed": self._bytes_hashed,
                "entries": len(self._entries),
            }


class IncrementalLedgerReader:
    """Thread-safe incremental reader for append-only JSONL ledger files."""

    def __init__(
        self,
        path: str | Path,
        *,
        prefix_hash_bytes: int = DEFAULT_PREFIX_HASH_BYTES,
        encoding: str = "utf-8",
        skip_invalid_json: bool = True,
    ) -> None:
        self.path = Path(path)
        self._prefix_hash_bytes = max(1, int(prefix_hash_bytes))
        self._encoding = encoding
        self._skip_invalid_json = bool(skip_invalid_json)
        self._lock = threading.RLock()

        self._cursor: LedgerCursorState | None = None
        self._records: list[dict[str, Any]] = []
        self._delta_index = 0

        self._bytes_read = 0
        self._bytes_skipped = 0
        self._full_reads = 0
        self._incremental_reads = 0
        self._cache_hits = 0
        self._resets = 0
        self._records_parsed = 0

    def _clear_state_locked(self) -> None:
        self._cursor = None
        self._records = []
        self._delta_index = 0

    def _parse_complete_bytes(self, complete_bytes: bytes) -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for raw_line in complete_bytes.splitlines():
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                text = stripped.decode(self._encoding)
                obj = json.loads(text)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if not self._skip_invalid_json:
                    raise ValueError(
                        f"Invalid JSONL record in {self.path}: {exc}"
                    ) from exc
                continue
            if isinstance(obj, dict):
                parsed.append(obj)
        return parsed

    def _refresh_locked(self) -> None:
        if not self.path.exists():
            if self._cursor is not None or self._records:
                self._resets += 1
            self._clear_state_locked()
            return

        st = self.path.stat()
        st_size = int(st.st_size)
        st_mtime_ns = int(st.st_mtime_ns)
        st_dev = int(getattr(st, "st_dev", 0))
        st_ino = int(getattr(st, "st_ino", 0))
        cursor = self._cursor

        if (
            cursor is not None
            and st_size == cursor.size
            and st_mtime_ns == cursor.mtime_ns
            and st_dev == cursor.dev
            and st_ino == cursor.ino
        ):
            self._cache_hits += 1
            if cursor.size > 0:
                self._bytes_skipped += cursor.size
            return

        need_reset = False
        checked_prefix_bytes: bytes | None = None
        target_prefix_len = min(st_size, self._prefix_hash_bytes)
        if cursor is not None:
            if (
                st_size < cursor.offset
                or st_dev != cursor.dev
                or st_ino != cursor.ino
                or (st_size == cursor.size and st_mtime_ns != cursor.mtime_ns)
            ):
                need_reset = True
            elif cursor.prefix_len > 0:
                check_len = min(cursor.prefix_len, st_size)
                read_prefix_len = max(check_len, target_prefix_len)
                with self.path.open("rb") as fh:
                    checked_prefix_bytes = fh.read(read_prefix_len)
                self._bytes_read += len(checked_prefix_bytes)
                current_hash = hashlib.sha256(checked_prefix_bytes[:check_len]).hexdigest()
                if current_hash != cursor.prefix_hash:
                    need_reset = True

        if cursor is None:
            read_start = 0
            self._full_reads += 1
        elif need_reset:
            self._resets += 1
            self._clear_state_locked()
            cursor = None
            read_start = 0
            self._full_reads += 1
        else:
            read_start = cursor.offset
            if st_size > read_start:
                self._incremental_reads += 1
                if read_start > 0:
                    self._bytes_skipped += read_start

        raw = b""
        if st_size > read_start:
            with self.path.open("rb") as fh:
                fh.seek(read_start)
                raw = fh.read(st_size - read_start)
            self._bytes_read += len(raw)

        new_offset = read_start
        if raw:
            last_nl = raw.rfind(b"\n")
            if last_nl >= 0:
                complete = raw[: last_nl + 1]
                new_offset = read_start + last_nl + 1
                new_records = self._parse_complete_bytes(complete)
                if new_records:
                    self._records.extend(new_records)
                    self._records_parsed += len(new_records)

        if cursor is not None and cursor.prefix_len >= target_prefix_len and not need_reset:
            prefix_hash = cursor.prefix_hash
            prefix_len = cursor.prefix_len
        elif (
            checked_prefix_bytes is not None
            and not need_reset
            and len(checked_prefix_bytes) >= target_prefix_len
        ):
            prefix_bytes = checked_prefix_bytes[:target_prefix_len]
            prefix_hash = hashlib.sha256(prefix_bytes).hexdigest()
            prefix_len = len(prefix_bytes)
        elif read_start == 0 and len(raw) >= target_prefix_len:
            prefix_bytes = raw[:target_prefix_len]
            prefix_hash = hashlib.sha256(prefix_bytes).hexdigest()
            prefix_len = len(prefix_bytes)
        elif target_prefix_len > 0:
            prefix_hash, prefix_len = _sha256_prefix(self.path, target_prefix_len)
            self._bytes_read += prefix_len
        else:
            prefix_hash = ""
            prefix_len = 0

        self._cursor = LedgerCursorState(
            size=st_size,
            mtime_ns=st_mtime_ns,
            offset=new_offset,
            prefix_hash=prefix_hash,
            prefix_len=prefix_len,
            records_parsed=self._records_parsed,
            dev=st_dev,
            ino=st_ino,
        )

    def read_records(self) -> list[dict[str, Any]]:
        """Read all complete JSON object records, reusing unchanged prefixes."""
        with self._lock:
            self._refresh_locked()
            return list(self._records)

    def read_delta(self) -> list[dict[str, Any]]:
        """Return only records appended since the previous ``read_delta`` call."""
        with self._lock:
            self._refresh_locked()
            if self._delta_index >= len(self._records):
                return []
            delta = self._records[self._delta_index :]
            self._delta_index = len(self._records)
            return delta

    def telemetry(self) -> ReaderTelemetry:
        """Return a snapshot of reader efficiency counters."""
        with self._lock:
            last_offset = self._cursor.offset if self._cursor is not None else 0
            return ReaderTelemetry(
                bytes_read=self._bytes_read,
                bytes_skipped=self._bytes_skipped,
                full_reads=self._full_reads,
                incremental_reads=self._incremental_reads,
                cache_hits=self._cache_hits,
                resets=self._resets,
                records_parsed=self._records_parsed,
                last_offset=last_offset,
            )

    def reset(self) -> None:
        """Clear cached cursor, parsed records, and delta marker."""
        with self._lock:
            self._clear_state_locked()

    def count(self) -> int:
        """Return the number of currently cached parsed records."""
        with self._lock:
            return len(self._records)


class LedgerWriteCoalescer:
    """Thread-safe write-behind coalescer with fail-closed Bucket-A sync bypass."""

    def __init__(
        self,
        path: str | Path,
        *,
        flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
        max_batch_size: int = DEFAULT_MAX_BATCH_SIZE,
        dedup_window_s: float = 0.0,
        dedup_key_fn: Callable[[Mapping[str, Any]], str | None] | None = None,
        lock_timeout_s: float = 5.0,
        fsync: bool = True,
        auto_atexit: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self._lock_path = Path(f"{self.path}.lock")
        self._flush_interval_s = max(0.0, float(flush_interval_s))
        self._max_batch_size = max(1, int(max_batch_size))
        self._dedup_window_s = max(0.0, float(dedup_window_s))
        self._dedup_key_fn = dedup_key_fn
        self._lock_timeout_s = max(0.1, float(lock_timeout_s))
        self._fsync = bool(fsync)
        self._clock = clock

        self._lock = threading.RLock()
        self._buffer: list[bytes] = []
        self._dedup_entries: dict[str, dict[str, Any]] = {}
        self._last_flush_monotonic = self._clock()

        self._accepted_events = 0
        self._coalesced_writes = 0
        self._deduplicated_events = 0
        self._physical_flushes = 0
        self._bytes_written = 0
        self._sync_bypasses = 0
        self._expired_releases_suppressed = 0
        self._sync_errors = 0

        self._closed = False
        self._atexit_registered = False
        if auto_atexit:
            atexit.register(self._atexit_flush)
            self._atexit_registered = True

    def _atexit_flush(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001, S110
            pass

    def _buffer_count_locked(self) -> int:
        return len(self._buffer) + len(self._dedup_entries)

    def _dedup_entry_to_bytes(self, entry: dict[str, Any]) -> bytes:
        record = dict(entry["record"])
        record["coalesced_count"] = int(entry["coalesced_count"])
        record["dedup_key"] = entry["dedup_key"]
        record["first_seen_utc"] = entry["first_seen_utc"]
        record["last_seen_utc"] = entry["last_seen_utc"]
        return _serialize_jsonl_record(record)

    def _write_blob(self, blob: bytes, *, force_fsync: bool) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with (
            _cross_process_lock(self._lock_path, timeout_s=self._lock_timeout_s),
            self.path.open("ab") as fh,
        ):
            fh.write(blob)
            fh.flush()
            if force_fsync:
                os.fsync(fh.fileno())

    def append(
        self,
        record: Mapping[str, Any],
        *,
        bucket: str = "bucket_b",
        sync: bool = False,
        critical: bool = False,
        dedup_key: str | None = None,
    ) -> dict[str, Any]:
        """Append a ledger record, bypassing the buffer fail-closed for Bucket A."""
        is_bucket_a = bool(
            sync or critical or str(bucket).strip().lower() == "bucket_a"
        )
        if is_bucket_a:
            payload = _serialize_jsonl_record(record)
            with self._lock:
                if self._closed:
                    raise RuntimeError(f"LedgerWriteCoalescer is closed for {self.path}")
                try:
                    self._write_blob(payload, force_fsync=True)
                except OSError as exc:
                    self._sync_errors += 1
                    raise BucketABypassError(
                        f"Bucket-A durable write failed for {self.path}: {exc}"
                    ) from exc
                self._sync_bypasses += 1
                self._accepted_events += 1
                self._physical_flushes += 1
                self._bytes_written += len(payload)
                return {
                    "status": "synced",
                    "bypassed_buffer": True,
                    "bytes_written": len(payload),
                }

        with self._lock:
            if self._closed:
                raise RuntimeError(f"LedgerWriteCoalescer is closed for {self.path}")
            self._accepted_events += 1
            now_mono = self._clock()
            now_utc = _utc_now_iso()

            key = (
                dedup_key
                if dedup_key is not None
                else (self._dedup_key_fn(record) if self._dedup_key_fn is not None else None)
            )

            if self._dedup_window_s > 0.0 and key is not None:
                existing = self._dedup_entries.get(key)
                if existing is not None:
                    if (now_mono - existing["first_monotonic"]) < self._dedup_window_s:
                        existing["coalesced_count"] += 1
                        existing["last_seen_utc"] = now_utc
                        self._deduplicated_events += 1
                        return {
                            "status": "deduplicated",
                            "bypassed_buffer": False,
                        }
                    # Previous window expired; move summary entry into physical buffer.
                    self._buffer.append(self._dedup_entry_to_bytes(existing))
                self._dedup_entries[key] = {
                    "record": dict(record),
                    "coalesced_count": 1,
                    "dedup_key": key,
                    "first_seen_utc": now_utc,
                    "last_seen_utc": now_utc,
                    "first_monotonic": now_mono,
                }
            else:
                self._buffer.append(_serialize_jsonl_record(record))

            buf_count = self._buffer_count_locked()
            interval_elapsed = (
                buf_count > 0
                and (now_mono - self._last_flush_monotonic) >= self._flush_interval_s
            )
            if buf_count >= self._max_batch_size:
                if self._dedup_window_s > 0.0:
                    flushed = self.flush(force=False)
                    if self._buffer_count_locked() >= self._max_batch_size:
                        flushed += self.flush(force=True)
                    if flushed > 0:
                        return {
                            "status": "flushed",
                            "bypassed_buffer": False,
                        }
                else:
                    self.flush(force=True)
                    return {
                        "status": "flushed",
                        "bypassed_buffer": False,
                    }
            elif self._dedup_window_s <= 0.0 and interval_elapsed:
                self.flush(force=True)
                return {
                    "status": "flushed",
                    "bypassed_buffer": False,
                }
            elif interval_elapsed:
                flushed = self.flush(force=False)
                if flushed > 0:
                    return {
                        "status": "flushed",
                        "bypassed_buffer": False,
                    }

            return {
                "status": "buffered",
                "bypassed_buffer": False,
            }

    def flush(self, *, force: bool = True) -> int:
        """Drain buffered lines (and dedup entries when forced or expired) in one write."""
        with self._lock:
            now_mono = self._clock()
            lines_to_write: list[bytes] = list(self._buffer)
            expired_keys: list[str] = []

            if force:
                for entry in self._dedup_entries.values():
                    lines_to_write.append(self._dedup_entry_to_bytes(entry))
            elif self._dedup_entries:
                expired_keys = [
                    k
                    for k, entry in self._dedup_entries.items()
                    if (now_mono - entry["first_monotonic"]) >= self._dedup_window_s
                ]
                for k in expired_keys:
                    lines_to_write.append(self._dedup_entry_to_bytes(self._dedup_entries[k]))

            if not lines_to_write:
                return 0

            blob = b"".join(lines_to_write)
            self._write_blob(blob, force_fsync=self._fsync)

            self._buffer.clear()
            if force:
                self._dedup_entries.clear()
            else:
                for k in expired_keys:
                    self._dedup_entries.pop(k, None)

            written_count = len(lines_to_write)
            self._physical_flushes += 1
            self._coalesced_writes += written_count
            self._bytes_written += len(blob)
            self._last_flush_monotonic = now_mono
            return written_count

    def close(self) -> int:
        """Flush all remaining buffered and deduplicated entries and unregister atexit."""
        with self._lock:
            flushed = self.flush(force=True)
            if self._atexit_registered:
                try:
                    atexit.unregister(self._atexit_flush)
                except Exception:  # noqa: BLE001, S110
                    pass
                self._atexit_registered = False
            self._closed = True
            return flushed

    def stats(self) -> CoalescerStats:
        """Return a snapshot of coalescer counters."""
        with self._lock:
            return CoalescerStats(
                buffered_events=self._buffer_count_locked(),
                accepted_events=self._accepted_events,
                coalesced_writes=self._coalesced_writes,
                deduplicated_events=self._deduplicated_events,
                physical_flushes=self._physical_flushes,
                bytes_written=self._bytes_written,
                sync_bypasses=self._sync_bypasses,
                expired_releases_suppressed=self._expired_releases_suppressed,
                sync_errors=self._sync_errors,
            )

    def __enter__(self) -> LedgerWriteCoalescer:  # noqa: PYI034
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class IdempotentReservationGuard:
    """Thread-safe guard suppressing duplicate expired reservation-not-found storms."""

    def __init__(
        self,
        *,
        suppress_window_s: float = 60.0,
        max_tracked: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._suppress_window_s = max(0.0, float(suppress_window_s))
        self._max_tracked = max(1, int(max_tracked))
        self._clock = clock
        self._lock = threading.RLock()
        self._missing: dict[str, tuple[float, int]] = {}
        self._total_calls = 0
        self._released_count = 0
        self._not_found_count = 0
        self._suppressed_count = 0

    def _evict_if_needed_locked(self, now_mono: float) -> None:
        if len(self._missing) < self._max_tracked:
            return
        expired = [
            rid
            for rid, (ts, _count) in self._missing.items()
            if (now_mono - ts) >= self._suppress_window_s
        ]
        for rid in expired:
            self._missing.pop(rid, None)
        while len(self._missing) >= self._max_tracked:
            oldest_key = min(self._missing, key=lambda k: self._missing[k][0])
            self._missing.pop(oldest_key, None)

    def safe_release(
        self,
        release_fn: Callable[[str], Any],
        reservation_id: str,
        *,
        not_found_types: tuple[type[BaseException], ...] = (),
    ) -> tuple[bool, Any, str]:
        """Call ``release_fn(reservation_id)``, suppressing duplicate not-found errors."""
        with self._lock:
            self._total_calls += 1

        try:
            result = release_fn(reservation_id)
        except Exception as exc:
            is_not_found = (
                (bool(not_found_types) and isinstance(exc, not_found_types))
                or "reservationnotfound" in type(exc).__name__.lower()
            )
            if not is_not_found:
                raise

            now_mono = self._clock()
            with self._lock:
                self._not_found_count += 1
                existing = self._missing.get(reservation_id)
                if (
                    existing is not None
                    and (now_mono - existing[0]) < self._suppress_window_s
                ):
                    self._missing[reservation_id] = (existing[0], existing[1] + 1)
                    self._suppressed_count += 1
                    return False, None, "suppressed_duplicate"

                self._evict_if_needed_locked(now_mono)
                self._missing[reservation_id] = (now_mono, 1)
                return False, None, "not_found_recorded"

        with self._lock:
            self._released_count += 1
            self._missing.pop(reservation_id, None)
        return True, result, "released"

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of guard counters."""
        with self._lock:
            return {
                "total_calls": self._total_calls,
                "released_count": self._released_count,
                "not_found_count": self._not_found_count,
                "suppressed_count": self._suppressed_count,
                "unique_missing_count": len(self._missing),
                "suppress_window_s": self._suppress_window_s,
            }


def atomic_write_json(path: str | Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write UTF-8 JSON to ``path`` via sibling temp file and ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(payload), indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _sanitize_db_name(db_name: str) -> str:
    base = str(db_name or "").replace("\\", "/").strip("/")
    base = base.replace("..", "")
    base = base.split("/")[-1] if "/" in base else base
    cleaned = _SANITIZE_SEGMENT_RE.sub("_", base).strip("._-")
    return cleaned or "blood_db"


def _repo_slug(repo_root: Path) -> str:
    raw = repo_root.name or "repo"
    cleaned = _SANITIZE_SEGMENT_RE.sub("-", raw).strip("._-").lower()
    digest = hashlib.sha256(str(repo_root).encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"{cleaned or 'repo'}-{digest}"


def _is_outside_repo(candidate: Path, repo_root: Path) -> bool:
    try:
        candidate.resolve().relative_to(repo_root.resolve())
        return False
    except ValueError:
        return True


def resolve_ephemeral_db_dir(
    repo_root: str | Path,
    db_name: str = "blood_db",
    *,
    env: Mapping[str, str] | None = None,
) -> EphemeralDbResolution:
    """Resolve an ephemeral DB directory via env override, volume spillover, or fallback."""
    effective_env = env if env is not None else os.environ
    root_path = Path(repo_root).resolve()
    safe_db = _sanitize_db_name(db_name)

    override_raw = str(effective_env.get(OPS_RUNTIME_DIR_ENV, "")).strip()
    if override_raw:
        base_dir = Path(override_raw)
        resolved = base_dir / safe_db
        outside = _is_outside_repo(resolved, root_path)
        return EphemeralDbResolution(
            db_name=safe_db,
            resolved_path=str(resolved),
            base_dir=str(base_dir),
            source="env_override",
            outside_repo=outside,
            fallback_used=False,
            volume_reason="env_override",
        )

    volume_reason = "volume_pool_unavailable"
    try:
        from fractalpus.infra.volume_pool import select_best_volume

        selection = select_best_volume(root_path, env=effective_env)
        volume_reason = str(selection.get("reason", "unknown"))
        spilled_over = bool(selection.get("spilled_over", False))
        writable_base_raw = str(selection.get("selected_writable_base", "")).strip()
        if spilled_over and writable_base_raw:
            base_dir = Path(writable_base_raw) / "fractalpus-runtime" / _repo_slug(root_path)
            resolved = base_dir / safe_db
            if _is_outside_repo(resolved, root_path):
                return EphemeralDbResolution(
                    db_name=safe_db,
                    resolved_path=str(resolved),
                    base_dir=str(base_dir),
                    source="volume_spillover",
                    outside_repo=True,
                    fallback_used=False,
                    volume_reason=volume_reason,
                )
    except Exception:  # noqa: BLE001, S110
        pass

    fallback_base = root_path / ".ops" / DEFAULT_EPHEMERAL_FALLBACK_SUBDIR
    fallback_path = fallback_base / safe_db
    return EphemeralDbResolution(
        db_name=safe_db,
        resolved_path=str(fallback_path),
        base_dir=str(fallback_base),
        source="repo_local_fallback",
        outside_repo=False,
        fallback_used=True,
        volume_reason=volume_reason,
    )


def resolve_git_common_dir(repo_root: str | Path) -> tuple[Path, bool]:
    """Resolve the git common dir for both standard repositories and linked worktrees."""
    root_path = Path(repo_root).resolve()
    dot_git = root_path / ".git"
    if not dot_git.exists():
        raise FileNotFoundError(f"No .git directory or file found at {dot_git}")

    if dot_git.is_dir():
        return dot_git.resolve(), False

    content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
    if not content.lower().startswith("gitdir:"):
        raise ValueError(f"Invalid .git pointer file at {dot_git}: {content!r}")
    target_raw = content.split(":", 1)[1].strip()
    target = Path(target_raw)
    if not target.is_absolute():
        target = (root_path / target).resolve()
    else:
        target = target.resolve()

    commondir_file = target / "commondir"
    if commondir_file.is_file():
        common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
        common_path = Path(common_raw)
        if not common_path.is_absolute():
            common_path = (target / common_path).resolve()
        else:
            common_path = common_path.resolve()
        return common_path, True

    return target, True


def ensure_git_info_exclude(
    repo_root: str | Path,
    patterns: Sequence[str] = DEFAULT_EXCLUDE_PATTERNS,
    *,
    apply: bool = True,
) -> GitExcludeAudit:
    """Idempotently ensure local runtime patterns are present in ``info/exclude``."""
    root_path = Path(repo_root).resolve()
    common_dir, is_worktree = resolve_git_common_dir(root_path)
    exclude_file = common_dir / "info" / "exclude"

    required = tuple(str(p).strip() for p in patterns if str(p).strip())
    existing_text = ""
    if exclude_file.is_file():
        existing_text = exclude_file.read_text(encoding="utf-8", errors="replace")

    existing_lines = tuple(
        line.strip()
        for line in existing_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )
    existing_set = set(existing_lines)
    parent_prefixes = tuple(
        f"{p.rstrip('/')}/"
        for p in existing_lines
        if not p.startswith("!") and p.rstrip("/")
    )

    def _is_pattern_covered(pattern: str) -> bool:
        if pattern in existing_set:
            return True
        norm = pattern.lstrip("/")
        for prefix in parent_prefixes:
            norm_prefix = prefix.lstrip("/")
            if norm.startswith(norm_prefix):
                return True
        return False

    missing = tuple(p for p in required if not _is_pattern_covered(p))
    added: tuple[str, ...] = ()
    applied = False

    if missing and apply:
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if existing_text and not existing_text.endswith("\n"):
            prefix = "\n"
        addition = prefix + "\n".join(missing) + "\n"
        with exclude_file.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(addition)
        added = missing
        applied = True

    protected = (not missing) or applied
    return GitExcludeAudit(
        repo_root=str(root_path),
        git_common_dir=str(common_dir),
        exclude_file=str(exclude_file),
        is_worktree=is_worktree,
        required_patterns=required,
        existing_patterns=existing_lines,
        missing_patterns=missing,
        added_patterns=added,
        applied=applied,
        protected=protected,
    )


def build_decision_envelope(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    producer_id: str = "fractalpus.infra.hotloop_coalescer",
    consumer_id: str = "fractalpus.commands.hemorrhage_governor_cmd",
    activation_mechanism: str = "fractalpus hemorrhage-audit",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build ``DecisionContractV1`` and ``DecisionEffectV1`` telemetry envelopes."""
    _ = action
    if provenance not in _VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(_VALID_PROVENANCES)}"
        )
    is_effective = bool(effective) and provenance == "live_execution"
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": producer_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": producer_id,
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": is_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    return contract, effect


def emit_hemorrhage_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    producer_id: str = "fractalpus.infra.hotloop_coalescer",
    consumer_id: str = "fractalpus.commands.hemorrhage_governor_cmd",
    activation_mechanism: str = "fractalpus hemorrhage-audit",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    detail: dict[str, Any] | None = None,
    ops_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Emit default-ON DecisionContractV1 + DecisionEffectV1 telemetry (fail-open)."""
    contract, effect = build_decision_envelope(
        action=action,
        before=before,
        after=after,
        receipt_id=receipt_id,
        producer_id=producer_id,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        effective=effective,
        crashed=crashed,
        provenance=provenance,
    )
    is_effective = bool(effective) and provenance == "live_execution"
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None

    try:
        return record_organ_activation(
            producer_id,
            phase=f"infra:{action}",
            invoked=True,
            effective=is_effective,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=ops_dir,
        )
    except Exception:  # noqa: BLE001
        return None


def coalesce_transient_events(
    events: Sequence[Mapping[str, Any]],
    *,
    key_fn: Callable[[Mapping[str, Any]], str],
    window_s: float = DEFAULT_DEDUP_WINDOW_S,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Coalesce repeated transient event mappings sharing a key within ``window_s``."""
    effective_window = max(0.0, float(window_s))
    results: list[dict[str, Any]] = []
    active: dict[str, tuple[dict[str, Any], float]] = {}

    for event in events:
        key = key_fn(event)
        raw_ts = event.get("ts_monotonic")
        ts_mono = float(raw_ts) if raw_ts is not None else float(clock())
        now_utc = _utc_now_iso()

        if effective_window > 0.0 and key in active:
            existing_record, first_mono = active[key]
            if (ts_mono - first_mono) < effective_window:
                existing_record["coalesced_count"] += 1
                existing_record["last_seen_utc"] = now_utc
                continue

        out = dict(event)
        out["coalesced_count"] = 1
        out["dedup_key"] = key
        out["first_seen_utc"] = now_utc
        out["last_seen_utc"] = now_utc
        results.append(out)
        if effective_window > 0.0:
            active[key] = (out, ts_mono)

    return results
