"""Shared incremental (mtime_ns, size) index cache and stderr progress reporter
for local prompt harvesters (``claude_code``, ``codex_cli``, etc.).

Pure stdlib implementation:
- Atomic writes via temp file in the same directory + ``os.replace``.
- Fail-open on corrupt or unreadable cache JSON (rebuilds cleanly).
- Prunes stale entries for files that no longer exist on disk.
- Progress reporting writes strictly to ``sys.stderr`` (never ``sys.stdout``).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.intent_archaeology.harvesters import (
    HarvestedPromptV1,
    canonicalize_repo_path,
)

CACHE_SCHEMA_VERSION = "HarvesterIndexCacheV1"


@dataclass(frozen=True)
class CachedFileEntry:
    """Cached parse result for a single transcript JSONL file."""

    mtime_ns: int
    size: int
    matched: bool
    matching_sessions: int
    skipped_sessions: int
    prompts: tuple[HarvestedPromptV1, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mtime_ns": self.mtime_ns,
            "size": self.size,
            "matched": self.matched,
            "matching_sessions": self.matching_sessions,
            "skipped_sessions": self.skipped_sessions,
            "prompts": [p.to_dict() for p in self.prompts],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CachedFileEntry | None:
        try:
            mtime_ns = int(data["mtime_ns"])
            size = int(data["size"])
            matched = bool(data.get("matched", False))
            matching_sessions = int(data.get("matching_sessions", 1 if matched else 0))
            skipped_sessions = int(data.get("skipped_sessions", 0 if matched else 1))
            raw_prompts = data.get("prompts")
            if not isinstance(raw_prompts, list):
                return None
            prompts = tuple(
                HarvestedPromptV1.from_dict(item)
                for item in raw_prompts
                if isinstance(item, Mapping)
            )
            return cls(
                mtime_ns=mtime_ns,
                size=size,
                matched=matched,
                matching_sessions=matching_sessions,
                skipped_sessions=skipped_sessions,
                prompts=prompts,
            )
        except (KeyError, TypeError, ValueError):
            return None


def canonical_file_key(path: Path) -> str:
    """Return a deterministic canonical string key for a transcript file path."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    return resolved.as_posix()


def resolve_cache_path(
    resolved_repo_root: Path,
    harness: str,
    *,
    use_cache: bool = True,
    cache_path: Path | None = None,
    custom_roots: Sequence[Path] | None = None,
) -> Path | None:
    """Resolve the index cache file path, respecting test isolation.

    - Returns ``None`` when ``use_cache`` is False.
    - Uses ``cache_path`` verbatim when explicitly provided.
    - Otherwise uses ``<resolved_repo_root>/.ops/intent_archaeology/harvester_cache_<harness>.json``
      when ``(resolved_repo_root / ".ops").is_dir()`` or ``custom_roots is None``
      (real-repo scan). Bare tmp test repos with custom ``roots`` and no ``.ops``
      directory do not get unexpected side-effect files.
    """
    if not use_cache:
        return None
    if cache_path is not None:
        return Path(cache_path)
    if custom_roots is None:
        safe_harness = hashlib.sha256(harness.encode("utf-8")).hexdigest()[:8] if not harness.replace("_", "").isalnum() else harness
        return (
            resolved_repo_root
            / ".ops"
            / "intent_archaeology"
            / f"harvester_cache_{safe_harness}.json"
        )
    return None


def load_index_cache(
    cache_path: Path | None,
    *,
    harness: str,
    resolved_repo_root: Path,
) -> dict[str, CachedFileEntry]:
    """Load cached file entries from disk. Fail-open (returns empty dict) on any error."""
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if raw.get("schema_version") != CACHE_SCHEMA_VERSION:
        return {}
    if str(raw.get("harness") or "") != harness:
        return {}
    expected_root = canonicalize_repo_path(resolved_repo_root)
    if canonicalize_repo_path(str(raw.get("repo_root") or "")) != expected_root:
        return {}
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, dict):
        return {}

    entries: dict[str, CachedFileEntry] = {}
    for key, val in raw_entries.items():
        if not isinstance(key, str) or not isinstance(val, Mapping):
            continue
        parsed = CachedFileEntry.from_dict(val)
        if parsed is not None:
            entries[key] = parsed
    return entries


def save_index_cache(
    cache_path: Path | None,
    entries: Mapping[str, CachedFileEntry],
    *,
    harness: str,
    resolved_repo_root: Path,
    live_keys: set[str] | None = None,
) -> bool:
    """Atomically write the index cache to disk, pruning entries for deleted files.

    Returns True if written, False if skipped or failed (fail-open).
    """
    if cache_path is None:
        return False

    pruned: dict[str, dict[str, Any]] = {}
    for key, entry in entries.items():
        if live_keys is not None and key in live_keys or Path(key).is_file():
            pruned[key] = entry.to_dict()

    payload = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "harness": harness,
        "repo_root": canonicalize_repo_path(resolved_repo_root),
        "updated_at_epoch": time.time(),
        "entries": pruned,
    }

    tmp_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".harvester_cache_{harness}.",
            suffix=".tmp",
            dir=str(cache_path.parent),
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"), ensure_ascii=False)
            fh.write("\n")
        os.replace(str(tmp_path), str(cache_path))
        tmp_path = None
        return True
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False


class HarvesterProgressReporter:
    """Concise stderr-only progress reporter for harvester scans.

    Emits progress every 25 files or >= 2.0s elapsed, plus a final summary
    when total_files > 0 and (elapsed >= 0.5s or total_files >= 50).
    NEVER writes to ``sys.stdout``.
    """

    def __init__(self, harness: str, total_files: int) -> None:
        self._harness = harness
        self._total = total_files
        self._t0 = time.monotonic()
        self._last_emit = self._t0
        self._scanned = 0
        self._hits = 0
        self._misses = 0
        self._matched = 0
        self._emitted_any = False

    def record(self, *, is_hit: bool, matched: bool) -> None:
        self._scanned += 1
        if is_hit:
            self._hits += 1
        else:
            self._misses += 1
        if matched:
            self._matched += 1

        now = time.monotonic()
        if (self._scanned % 25 == 0) or (now - self._last_emit >= 2.0):
            self._emit(now)

    def finish(self) -> None:
        if self._total <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._t0
        if self._emitted_any or elapsed >= 0.5 or self._total >= 50:
            self._emit(now, final=True)

    def _emit(self, now: float, *, final: bool = False) -> None:
        self._last_emit = now
        self._emitted_any = True
        elapsed = now - self._t0
        suffix = f" in {elapsed:.2f}s" if final else ""
        try:
            sys.stderr.write(
                f"[intent_harvester:{self._harness}] scanned {self._scanned}/{self._total} files "
                f"(hits={self._hits}, misses={self._misses}, matched={self._matched}){suffix}\n"
            )
            sys.stderr.flush()
        except OSError:
            pass
