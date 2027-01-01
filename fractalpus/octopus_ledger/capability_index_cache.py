"""O(1) mtime-keyed capability index cache and Strangler-Fig cache helpers.

Pure Python stdlib. Provides:
- ``FileFingerprint``: ``(mtime_ns, size, sha384_prefix)`` with fast stat-only checks.
- ``compute_file_fingerprint`` / ``stat_matches_fingerprint`` / ``manifest_matches``.
- ``collect_capability_manifest``: shallow ``os.scandir`` manifest builder (zero content reads).
- ``MtimeJsonCache``: bounded LRU cache for JSON files with BOM detection.
- ``HeadTextCache``: bounded LRU cache for bounded head-text reads.
- ``LedgerSummaryCache``: bounded LRU cache for tail-bounded capability ledger summaries.
- ``CapabilityIndexSnapshot`` & ``CapabilityIndexCache``: O(1) in-memory cache with
  atomic persistent disk cache (same-directory temp file + ``fsync`` + ``os.replace``).
- ``load_or_build_capability_index``: convenience wrapper for hot-path capability indexing.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CACHE_SCHEMA_VERSION = "1.0"
_HASH_CHUNK_BYTES = 65_536


def read_text_with_bom_detection(path: Path, *, max_bytes: int | None = None) -> str:
    """Read a text file with BOM detection (UTF-16 LE/BE, UTF-8 BOM, UTF-8 replace)."""
    if max_bytes is not None:
        with path.open("rb") as fh:
            raw = fh.read(max_bytes)
    else:
        raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    return raw.decode("utf-8", errors="replace")


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically persist JSON via same-directory temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _compute_sha384_prefix(path: Path, prefix_len: int) -> str:
    """Compute a streaming SHA-384 hex digest prefix for ``path``."""
    hasher = hashlib.sha384()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()[: max(0, prefix_len)]


@dataclass(frozen=True, slots=True)
class FileFingerprint:
    """Compact file fingerprint keyed by ``(mtime_ns, size, sha384_prefix)``."""

    mtime_ns: int
    size: int
    sha384_prefix: str = ""

    def matches_stat(self, st: os.stat_result) -> bool:
        """Fast stat-only comparison (does not read file contents)."""
        return self.mtime_ns == st.st_mtime_ns and self.size == st.st_size

    def to_dict(self) -> dict[str, Any]:
        return {
            "mtime_ns": self.mtime_ns,
            "size": self.size,
            "sha384_prefix": self.sha384_prefix,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FileFingerprint | None:
        try:
            mtime_ns = int(raw["mtime_ns"])
            size = int(raw["size"])
            sha384_prefix = str(raw.get("sha384_prefix") or "")
        except (KeyError, TypeError, ValueError):
            return None
        return cls(mtime_ns=mtime_ns, size=size, sha384_prefix=sha384_prefix)


def compute_file_fingerprint(
    path: Path,
    *,
    sha384_prefix_len: int = 16,
    read_bytes_for_hash: bool = True,
) -> FileFingerprint | None:
    """Compute a ``FileFingerprint`` for a regular file, or ``None`` if absent/non-regular."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    digest = ""
    if read_bytes_for_hash and sha384_prefix_len > 0:
        try:
            digest = _compute_sha384_prefix(path, sha384_prefix_len)
        except OSError:
            return None
    return FileFingerprint(
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
        sha384_prefix=digest,
    )


def stat_matches_fingerprint(
    path: Path,
    expected: FileFingerprint,
    *,
    verify_hash: bool = False,
    sha384_prefix_len: int = 16,
) -> bool:
    """Return True if ``path`` still matches ``expected`` (stat-only unless ``verify_hash=True``)."""
    try:
        st = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if not expected.matches_stat(st):
        return False
    if verify_hash and expected.sha384_prefix:
        prefix_len = len(expected.sha384_prefix) if sha384_prefix_len <= 0 else sha384_prefix_len
        try:
            actual = _compute_sha384_prefix(path, prefix_len)
        except OSError:
            return False
        return actual == expected.sha384_prefix
    return True


def _normalize_manifest_key(path: Path) -> str:
    return path.as_posix()


def snapshot_manifest(
    paths: Iterable[Path],
    *,
    read_bytes_for_hash: bool = False,
    sha384_prefix_len: int = 16,
) -> dict[str, FileFingerprint]:
    """Build a deterministic manifest dict mapping normalized paths to ``FileFingerprint``."""
    manifest: dict[str, FileFingerprint] = {}
    for p in paths:
        fp = compute_file_fingerprint(
            p,
            sha384_prefix_len=sha384_prefix_len,
            read_bytes_for_hash=read_bytes_for_hash,
        )
        if fp is not None:
            manifest[_normalize_manifest_key(p)] = fp
    return manifest


def _record_dir_entry_stat(
    manifest: dict[str, FileFingerprint],
    entry: os.DirEntry[str],
    *,
    read_bytes_for_hash: bool,
    sha384_prefix_len: int,
) -> None:
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode):
        return
    path_key = Path(entry.path).as_posix()
    digest = ""
    if read_bytes_for_hash and sha384_prefix_len > 0:
        try:
            digest = _compute_sha384_prefix(Path(entry.path), sha384_prefix_len)
        except OSError:
            return
    manifest[path_key] = FileFingerprint(
        mtime_ns=st.st_mtime_ns,
        size=st.st_size,
        sha384_prefix=digest,
    )


def collect_capability_manifest(
    *,
    files: Iterable[Path] = (),
    dirs: Iterable[Path] = (),
    nested_skill_dirs: Iterable[Path] = (),
    nested_smartscript_dirs: Iterable[Path] = (),
    read_bytes_for_hash: bool = False,
    sha384_prefix_len: int = 16,
) -> dict[str, FileFingerprint]:
    """Build a fast stat-only manifest covering capability files and directories.

    Uses ``os.scandir`` (no file content reads when ``read_bytes_for_hash=False``)
    so warm-hit checks detect additions, deletions, and modifications in O(entries)
    metadata lookups.
    """
    manifest: dict[str, FileFingerprint] = {}

    for fpath in files:
        fp = compute_file_fingerprint(
            fpath,
            sha384_prefix_len=sha384_prefix_len,
            read_bytes_for_hash=read_bytes_for_hash,
        )
        if fp is not None:
            manifest[_normalize_manifest_key(fpath)] = fp

    for dpath in dirs:
        try:
            with os.scandir(dpath) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    _record_dir_entry_stat(
                        manifest,
                        entry,
                        read_bytes_for_hash=read_bytes_for_hash,
                        sha384_prefix_len=sha384_prefix_len,
                    )
        except OSError:
            continue

    for sdir in nested_skill_dirs:
        try:
            with os.scandir(sdir) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    skill_md = Path(entry.path) / "SKILL.md"
                    fp = compute_file_fingerprint(
                        skill_md,
                        sha384_prefix_len=sha384_prefix_len,
                        read_bytes_for_hash=read_bytes_for_hash,
                    )
                    if fp is not None:
                        manifest[_normalize_manifest_key(skill_md)] = fp
        except OSError:
            continue

    for ss_dir in nested_smartscript_dirs:
        try:
            with os.scandir(ss_dir) as it:
                for entry in it:
                    if entry.name.startswith(".") or entry.name == "capability_index.json":
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.name.endswith(".json"):
                            _record_dir_entry_stat(
                                manifest,
                                entry,
                                read_bytes_for_hash=read_bytes_for_hash,
                                sha384_prefix_len=sha384_prefix_len,
                            )
                        elif entry.is_dir(follow_symlinks=False):
                            with os.scandir(entry.path) as sub_it:
                                for sub in sub_it:
                                    if sub.name.endswith(".json"):
                                        _record_dir_entry_stat(
                                            manifest,
                                            sub,
                                            read_bytes_for_hash=read_bytes_for_hash,
                                            sha384_prefix_len=sha384_prefix_len,
                                        )
                    except OSError:
                        continue
        except OSError:
            continue

    return manifest


def manifests_match(
    expected: Mapping[str, FileFingerprint],
    actual: Mapping[str, FileFingerprint],
    *,
    verify_hash: bool = False,
) -> bool:
    """Return True if two manifests cover the exact same paths and fingerprints."""
    if expected.keys() != actual.keys():
        return False
    for key, exp_fp in expected.items():
        act_fp = actual.get(key)
        if act_fp is None:
            return False
        if exp_fp.mtime_ns != act_fp.mtime_ns or exp_fp.size != act_fp.size:
            return False
        if (
            verify_hash
            and exp_fp.sha384_prefix
            and act_fp.sha384_prefix
            and exp_fp.sha384_prefix != act_fp.sha384_prefix
        ):
            return False
    return True


def manifest_matches_disk(
    manifest: Mapping[str, FileFingerprint],
    *,
    verify_hash: bool = False,
    sha384_prefix_len: int = 16,
) -> bool:
    """Return True if every file in ``manifest`` still matches on disk."""
    for path_str, expected_fp in manifest.items():
        if not stat_matches_fingerprint(
            Path(path_str),
            expected_fp,
            verify_hash=verify_hash,
            sha384_prefix_len=sha384_prefix_len,
        ):
            return False
    return True


class MtimeJsonCache:
    """Bounded LRU cache for JSON object files keyed by ``(mtime_ns, size)``."""

    def __init__(self, max_entries: int = 128) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[int, int, dict[str, Any]]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, path: Path) -> dict[str, Any]:
        """Read a JSON dict from ``path``, returning a shallow copy from cache on warm hit."""
        try:
            st = path.stat()
        except OSError:
            return {}
        if not stat.S_ISREG(st.st_mode):
            return {}
        cache_key = str(path)
        with self._lock:
            cached = self._store.get(cache_key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                self._store.move_to_end(cache_key)
                self.hits += 1
                return dict(cached[2])
            self.misses += 1
        try:
            data = json.loads(read_text_with_bom_detection(path))
            result = data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}
        with self._lock:
            self._store[cache_key] = (st.st_mtime_ns, st.st_size, result)
            self._store.move_to_end(cache_key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)
        return dict(result)

    def invalidate(self, path: Path | str) -> None:
        with self._lock:
            self._store.pop(str(path), None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._store


class HeadTextCache:
    """Bounded LRU cache for head-slice text reads keyed by ``(mtime_ns, size, max_bytes)``."""

    def __init__(self, max_entries: int = 256) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[int, int, int, str]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, path: Path, max_bytes: int = 512) -> str:
        """Read up to ``max_bytes`` of UTF-8 text from ``path``, cached by stat."""
        try:
            st = path.stat()
        except OSError:
            return ""
        if not stat.S_ISREG(st.st_mode):
            return ""
        key = str(path)
        with self._lock:
            cached = self._store.get(key)
            if (
                cached is not None
                and cached[0] == st.st_mtime_ns
                and cached[1] == st.st_size
                and cached[2] == max_bytes
            ):
                self._store.move_to_end(key)
                self.hits += 1
                return cached[3]
            self.misses += 1
        try:
            with path.open("rb") as fh:
                text = fh.read(max_bytes).decode("utf-8", errors="ignore")
        except OSError:
            return ""
        with self._lock:
            self._store[key] = (st.st_mtime_ns, st.st_size, max_bytes, text)
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)
        return text

    def invalidate(self, path: Path | str) -> None:
        with self._lock:
            self._store.pop(str(path), None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._store


class LedgerSummaryCache:
    """Bounded LRU cache for tail-bounded capability ledger summaries."""

    def __init__(self, max_entries: int = 32) -> None:
        self._max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._store: OrderedDict[str, tuple[int, int, dict[str, int]]] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(
        self,
        ledger_path: Path,
        *,
        parse_fn: Callable[[Path, int], dict[str, int]],
        states: Sequence[str],
        tail_bytes: int = 262_144,
    ) -> dict[str, int]:
        """Return cached ledger state counts or invoke ``parse_fn`` on cold miss/change."""
        empty: dict[str, int] = {state: 0 for state in states}
        try:
            st = ledger_path.stat()
        except OSError:
            return empty
        if not stat.S_ISREG(st.st_mode):
            return empty
        cache_key = str(ledger_path)
        with self._lock:
            cached = self._store.get(cache_key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                self._store.move_to_end(cache_key)
                self.hits += 1
                return dict(cached[2])
            self.misses += 1
        try:
            summary = parse_fn(ledger_path, tail_bytes)
        except OSError:
            return empty
        with self._lock:
            self._store[cache_key] = (st.st_mtime_ns, st.st_size, dict(summary))
            self._store.move_to_end(cache_key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)
        return dict(summary)

    def invalidate(self, ledger_path: Path | str) -> None:
        with self._lock:
            self._store.pop(str(ledger_path), None)

    def pop(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._store.pop(key, default)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._store


@dataclass(frozen=True, slots=True)
class CapabilityIndexSnapshot:
    """Persisted snapshot of a capability index paired with its file manifest."""

    cache_key: str
    schema_version: str
    created_utc: str
    manifest: dict[str, FileFingerprint]
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "schema_version": self.schema_version,
            "created_utc": self.created_utc,
            "manifest": {k: v.to_dict() for k, v in self.manifest.items()},
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CapabilityIndexSnapshot | None:
        if not isinstance(raw, Mapping):
            return None
        if raw.get("schema_version") != CACHE_SCHEMA_VERSION:
            return None
        cache_key = raw.get("cache_key")
        payload = raw.get("payload")
        raw_manifest = raw.get("manifest")
        if not isinstance(cache_key, str) or not isinstance(payload, dict):
            return None
        if not isinstance(raw_manifest, Mapping):
            return None
        manifest: dict[str, FileFingerprint] = {}
        for k, v in raw_manifest.items():
            if not isinstance(k, str) or not isinstance(v, Mapping):
                return None
            fp = FileFingerprint.from_dict(v)
            if fp is None:
                return None
            manifest[k] = fp
        return cls(
            cache_key=cache_key,
            schema_version=CACHE_SCHEMA_VERSION,
            created_utc=str(raw.get("created_utc") or ""),
            manifest=manifest,
            payload=payload,
        )


class CapabilityIndexCache:
    """O(1) mtime-keyed in-memory + atomic persistent disk cache for capability indexes."""

    def __init__(
        self,
        disk_cache_path: Path | None = None,
        *,
        max_entries: int = 64,
        sha384_prefix_len: int = 16,
    ) -> None:
        self._disk_cache_path = Path(disk_cache_path) if disk_cache_path is not None else None
        self._max_entries = max(1, int(max_entries))
        self._sha384_prefix_len = max(0, int(sha384_prefix_len))
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, CapabilityIndexSnapshot] = OrderedDict()
        self._disk_loaded = False
        self.hits = 0
        self.misses = 0

    @property
    def disk_cache_path(self) -> Path | None:
        return self._disk_cache_path

    def _ensure_disk_loaded_locked(self) -> None:
        if self._disk_loaded or self._disk_cache_path is None:
            return
        self._disk_loaded = True
        self._load_from_disk_locked()

    def _load_from_disk_locked(self) -> bool:
        path = self._disk_cache_path
        if path is None or not path.is_file():
            return False
        try:
            raw = json.loads(read_text_with_bom_detection(path))
        except (OSError, json.JSONDecodeError, ValueError):
            return False
        if not isinstance(raw, Mapping) or raw.get("schema_version") != CACHE_SCHEMA_VERSION:
            return False
        raw_entries = raw.get("entries")
        if not isinstance(raw_entries, Mapping):
            return False
        loaded_any = False
        for key, raw_snap in raw_entries.items():
            if not isinstance(key, str):
                continue
            snap = CapabilityIndexSnapshot.from_dict(raw_snap)
            if snap is None:
                continue
            self._entries[key] = snap
            loaded_any = True
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return loaded_any

    def load_from_disk(self) -> bool:
        """Explicitly load snapshots from ``disk_cache_path``, degrading cleanly on corruption."""
        with self._lock:
            self._disk_loaded = True
            return self._load_from_disk_locked()

    def save_to_disk(self) -> bool:
        """Atomically persist all in-memory snapshots to ``disk_cache_path``."""
        with self._lock:
            path = self._disk_cache_path
            if path is None:
                return False
            envelope = {
                "schema_version": CACHE_SCHEMA_VERSION,
                "saved_utc": datetime.now(timezone.utc).isoformat(),
                "entries": {k: v.to_dict() for k, v in self._entries.items()},
            }
        try:
            _atomic_write_json(path, envelope)
            return True
        except OSError:
            return False

    def get(
        self,
        cache_key: str,
        *,
        manifest_fn: Callable[[], dict[str, FileFingerprint]] | None = None,
        verify_hash: bool = False,
    ) -> dict[str, Any] | None:
        """Return a deep copy of the cached payload on a valid warm hit, else ``None``."""
        with self._lock:
            self._ensure_disk_loaded_locked()
            snap = self._entries.get(cache_key)
            if snap is None:
                self.misses += 1
                return None
        if manifest_fn is not None:
            live_manifest = manifest_fn()
            valid = manifests_match(snap.manifest, live_manifest, verify_hash=verify_hash)
        else:
            valid = manifest_matches_disk(
                snap.manifest,
                verify_hash=verify_hash,
                sha384_prefix_len=self._sha384_prefix_len,
            )
        if not valid:
            with self._lock:
                self._entries.pop(cache_key, None)
                self.misses += 1
            return None
        with self._lock:
            if cache_key in self._entries:
                self._entries.move_to_end(cache_key)
            self.hits += 1
        return copy.deepcopy(snap.payload)

    def put(
        self,
        cache_key: str,
        payload: dict[str, Any],
        manifest: dict[str, FileFingerprint],
        *,
        persist: bool = True,
    ) -> CapabilityIndexSnapshot:
        """Store ``payload`` with its ``manifest`` in memory and optionally persist to disk."""
        snap = CapabilityIndexSnapshot(
            cache_key=cache_key,
            schema_version=CACHE_SCHEMA_VERSION,
            created_utc=datetime.now(timezone.utc).isoformat(),
            manifest=dict(manifest),
            payload=copy.deepcopy(payload),
        )
        with self._lock:
            self._ensure_disk_loaded_locked()
            self._entries[cache_key] = snap
            self._entries.move_to_end(cache_key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
        if persist and self._disk_cache_path is not None:
            self.save_to_disk()
        return snap

    def get_or_build(
        self,
        cache_key: str,
        *,
        manifest_fn: Callable[[], dict[str, FileFingerprint]],
        build_fn: Callable[[], dict[str, Any]],
        verify_hash: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Return cached index payload on warm hit, else rebuild and cache atomically."""
        live_manifest = manifest_fn()
        with self._lock:
            self._ensure_disk_loaded_locked()
            snap = self._entries.get(cache_key)
            if snap is not None and manifests_match(
                snap.manifest, live_manifest, verify_hash=verify_hash
            ):
                self._entries.move_to_end(cache_key)
                self.hits += 1
                return copy.deepcopy(snap.payload)
            self.misses += 1

        payload = build_fn()
        # Capture manifest post-build so files written during build stay consistent.
        final_manifest = manifest_fn()
        self.put(cache_key, payload, final_manifest, persist=persist)
        return copy.deepcopy(payload)

    def invalidate(self, cache_key: str | None = None) -> None:
        """Invalidate one entry or clear the entire in-memory cache."""
        with self._lock:
            if cache_key is None:
                self._entries.clear()
            else:
                self._entries.pop(cache_key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = 0
            self.misses = 0

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "hits": self.hits,
                "misses": self.misses,
            }


_DEFAULT_INDEX_CACHE = CapabilityIndexCache()


def load_or_build_capability_index(
    cache_key: str,
    *,
    manifest_fn: Callable[[], dict[str, FileFingerprint]],
    build_fn: Callable[[], dict[str, Any]],
    cache: CapabilityIndexCache | None = None,
    verify_hash: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    """Load a valid cached capability index snapshot or build and cache a fresh one."""
    target = cache if cache is not None else _DEFAULT_INDEX_CACHE
    return target.get_or_build(
        cache_key,
        manifest_fn=manifest_fn,
        build_fn=build_fn,
        verify_hash=verify_hash,
        persist=persist,
    )
