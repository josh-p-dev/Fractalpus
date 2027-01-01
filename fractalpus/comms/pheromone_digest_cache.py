"""Atomic, mtime/digest-keyed cache for pheromone and blackboard digest lookups.

Designed for 100+ parallel agents with zero lock convoy:
- Readers inspect an immutable snapshot dictionary reference without acquiring
  any write lock (lock-free O(1) fast path).
- Writers construct a shallow copy of the snapshot mapping and atomically swap
  the reference under a lightweight update lock.
- Disk persistence uses tempfile.mkstemp(dir=path.parent) + fsync + os.replace
  and cleans up temporary files on failure.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "CacheEntry",
    "CacheStats",
    "PheromoneDigestCache",
    "compute_digest_sha256",
    "get_default_cache",
]


@dataclass(frozen=True)
class CacheEntry:
    """Immutable snapshot entry stored in PheromoneDigestCache."""

    key: str
    value: Any
    mtime_ns: int
    size: int
    digest_sha256: str
    loaded_at_epoch: float


@dataclass(frozen=True)
class CacheStats:
    """Immutable telemetry snapshot for PheromoneDigestCache."""

    hits: int
    misses: int
    invalidations: int
    writes: int
    snapshot_generation: int


def compute_digest_sha256(data: Any) -> str:
    """Return lowercase hex SHA-256 digest for bytes, str, or JSON-serializable data."""
    if isinstance(data, bytes):
        raw = data
    elif isinstance(data, bytearray):
        raw = bytes(data)
    elif isinstance(data, str):
        raw = data.encode("utf-8")
    else:
        raw = json.dumps(
            data,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _resolve_key(path: str | Path) -> tuple[Path, str]:
    target = Path(path)
    return target, os.path.abspath(os.fspath(target))


def _clone_value(value: Any) -> Any:
    if isinstance(value, (dict, list, set, bytearray)):
        return copy.deepcopy(value)
    return value


def _clone_entry(entry: CacheEntry) -> CacheEntry:
    cloned_val = _clone_value(entry.value)
    if cloned_val is entry.value:
        return entry
    return CacheEntry(
        key=entry.key,
        value=cloned_val,
        mtime_ns=entry.mtime_ns,
        size=entry.size,
        digest_sha256=entry.digest_sha256,
        loaded_at_epoch=entry.loaded_at_epoch,
    )


class PheromoneDigestCache:
    """Lock-free read, copy-on-write snapshot cache for JSON and digest entries."""

    def __init__(self) -> None:
        self._entries: dict[str, CacheEntry] = {}
        self._digests: dict[str, CacheEntry] = {}
        self._write_lock = threading.Lock()
        self._disk_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._hits = 0
        self._misses = 0
        self._invalidations = 0
        self._writes = 0
        self._snapshot_generation = 0

    def _bump_hit(self) -> None:
        with self._stats_lock:
            self._hits += 1

    def _bump_miss(self) -> None:
        with self._stats_lock:
            self._misses += 1

    def _bump_invalidation(self) -> None:
        with self._stats_lock:
            self._invalidations += 1

    def _bump_write(self) -> None:
        with self._stats_lock:
            self._writes += 1

    def get_json(
        self,
        path: str | Path,
        *,
        expected_digest: str | None = None,
    ) -> Any | None:
        """Return cached JSON value if stat signature (and optional digest) match."""
        target, key = _resolve_key(path)
        snapshot = self._entries
        entry = snapshot.get(key)
        if entry is None:
            self._bump_miss()
            return None
        try:
            st = os.stat(target)
        except OSError:
            self._bump_miss()
            return None
        if st.st_mtime_ns != entry.mtime_ns or st.st_size != entry.size:
            self._bump_miss()
            return None
        if expected_digest is not None and entry.digest_sha256 != expected_digest:
            self._bump_miss()
            return None
        self._bump_hit()
        return _clone_value(entry.value)

    def put_json(
        self,
        path: str | Path,
        value: Any,
        *,
        mtime_ns: int | None = None,
        size: int | None = None,
        digest_sha256: str | None = None,
    ) -> CacheEntry:
        """Insert or replace a JSON entry using copy-on-write snapshot swap."""
        target, key = _resolve_key(path)
        resolved_mtime = mtime_ns
        resolved_size = size
        if resolved_mtime is None or resolved_size is None:
            try:
                st = os.stat(target)
                if resolved_mtime is None:
                    resolved_mtime = st.st_mtime_ns
                if resolved_size is None:
                    resolved_size = st.st_size
            except OSError:
                if resolved_mtime is None:
                    resolved_mtime = 0
                if resolved_size is None:
                    resolved_size = 0

        digest = (
            digest_sha256
            if digest_sha256 is not None
            else compute_digest_sha256(value)
        )
        entry = CacheEntry(
            key=key,
            value=_clone_value(value),
            mtime_ns=int(resolved_mtime),
            size=int(resolved_size),
            digest_sha256=digest,
            loaded_at_epoch=time.time(),
        )
        with self._write_lock:
            new_snapshot = dict(self._entries)
            new_snapshot[key] = entry
            self._entries = new_snapshot
            self._snapshot_generation += 1
        self._bump_write()
        return _clone_entry(entry)

    def load_json_cached(
        self,
        path: str | Path,
        *,
        default: Any = None,
    ) -> Any:
        """Load JSON from disk using mtime/size-keyed O(1) snapshot cache; fail-open."""
        target, key = _resolve_key(path)
        try:
            st = os.stat(target)
        except OSError:
            self._bump_miss()
            return _clone_value(default)

        snapshot = self._entries
        entry = snapshot.get(key)
        if (
            entry is not None
            and entry.mtime_ns == st.st_mtime_ns
            and entry.size == st.st_size
        ):
            self._bump_hit()
            return _clone_value(entry.value)

        self._bump_miss()
        try:
            with self._disk_lock:
                raw_text = target.read_text(encoding="utf-8")
            parsed = json.loads(raw_text)
        except (OSError, ValueError, TypeError):
            return _clone_value(default)

        digest = compute_digest_sha256(raw_text)
        new_entry = CacheEntry(
            key=key,
            value=_clone_value(parsed),
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            digest_sha256=digest,
            loaded_at_epoch=time.time(),
        )
        with self._write_lock:
            new_snapshot = dict(self._entries)
            new_snapshot[key] = new_entry
            self._entries = new_snapshot
            self._snapshot_generation += 1
        return _clone_value(parsed)

    def persist_json(
        self,
        path: str | Path,
        payload: Any,
        *,
        indent: int = 2,
        sort_keys: bool = True,
    ) -> CacheEntry:
        """Atomically persist JSON via tempfile + fsync + os.replace and update cache."""
        target, key = _resolve_key(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw_text = json.dumps(payload, indent=indent, sort_keys=sort_keys)
        raw_bytes = raw_text.encode("utf-8")

        fd, tmp_name = tempfile.mkstemp(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            with self._disk_lock:
                for attempt in range(8):
                    try:
                        os.replace(tmp_path, target)
                        break
                    except PermissionError:
                        if attempt == 7:
                            raise
                        time.sleep(0.002 * (attempt + 1))
        except Exception:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            raise

        try:
            st = os.stat(target)
            mtime_ns = st.st_mtime_ns
            size = st.st_size
        except OSError:
            mtime_ns = 0
            size = len(raw_bytes)

        digest = compute_digest_sha256(raw_text)
        entry = CacheEntry(
            key=key,
            value=_clone_value(payload),
            mtime_ns=mtime_ns,
            size=size,
            digest_sha256=digest,
            loaded_at_epoch=time.time(),
        )
        with self._write_lock:
            new_snapshot = dict(self._entries)
            new_snapshot[key] = entry
            self._entries = new_snapshot
            self._snapshot_generation += 1
        self._bump_write()
        return _clone_entry(entry)

    def get_pheromone_digest(self, key: str) -> CacheEntry | None:
        """Lock-free O(1) lookup for a recorded pheromone or blackboard digest."""
        lookup_key = str(key)
        snapshot = self._digests
        entry = snapshot.get(lookup_key)
        if entry is None:
            self._bump_miss()
            return None
        self._bump_hit()
        return _clone_entry(entry)

    def record_pheromone_digest(
        self,
        key: str,
        data: Any,
        *,
        digest_sha256: str | None = None,
        mtime_ns: int = 0,
        size: int = 0,
    ) -> CacheEntry:
        """Record or update a pheromone/blackboard digest via copy-on-write swap."""
        lookup_key = str(key)
        digest = (
            digest_sha256
            if digest_sha256 is not None
            else compute_digest_sha256(data)
        )
        entry = CacheEntry(
            key=lookup_key,
            value=_clone_value(data),
            mtime_ns=int(mtime_ns),
            size=int(size),
            digest_sha256=digest,
            loaded_at_epoch=time.time(),
        )
        with self._write_lock:
            new_digests = dict(self._digests)
            new_digests[lookup_key] = entry
            self._digests = new_digests
            self._snapshot_generation += 1
        self._bump_write()
        return _clone_entry(entry)

    def invalidate(self, key_or_path: str | Path) -> bool:
        """Invalidate a JSON path or digest key from both snapshot maps."""
        raw_key = str(key_or_path)
        _, resolved_key = _resolve_key(key_or_path)
        removed = False
        with self._write_lock:
            new_entries = self._entries
            if raw_key in new_entries or resolved_key in new_entries:
                new_entries = dict(new_entries)
                new_entries.pop(raw_key, None)
                new_entries.pop(resolved_key, None)
                self._entries = new_entries
                removed = True

            new_digests = self._digests
            if raw_key in new_digests or resolved_key in new_digests:
                new_digests = dict(new_digests)
                new_digests.pop(raw_key, None)
                new_digests.pop(resolved_key, None)
                self._digests = new_digests
                removed = True

            if removed:
                self._snapshot_generation += 1
        if removed:
            self._bump_invalidation()
        return removed

    def clear(self) -> None:
        """Clear all cached JSON and digest snapshots."""
        with self._write_lock:
            self._entries = {}
            self._digests = {}
            self._snapshot_generation += 1
        self._bump_invalidation()

    def stats(self) -> CacheStats:
        """Return an immutable snapshot of cache counters and generation."""
        with self._stats_lock:
            hits = self._hits
            misses = self._misses
            invalidations = self._invalidations
            writes = self._writes
        return CacheStats(
            hits=hits,
            misses=misses,
            invalidations=invalidations,
            writes=writes,
            snapshot_generation=self._snapshot_generation,
        )


_DEFAULT_CACHE_LOCK = threading.Lock()
_DEFAULT_CACHE: PheromoneDigestCache | None = None


def get_default_cache() -> PheromoneDigestCache:
    """Return the process-wide default PheromoneDigestCache singleton."""
    global _DEFAULT_CACHE
    cache = _DEFAULT_CACHE
    if cache is not None:
        return cache
    with _DEFAULT_CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = PheromoneDigestCache()
        return _DEFAULT_CACHE
