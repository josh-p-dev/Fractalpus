#!/usr/bin/env python3
"""Content-hashed JSON cache (schema v2) with TTL and LRU eviction for scripts/cul_research_scout.py."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION: int = 2
DEFAULT_CACHE_TTL_S: float = 3600.0
DEFAULT_MAX_ENTRIES: int = 512
DEFAULT_MAX_DISK_BYTES: int = 128 * 1024 * 1024

_MAX_FUTURE_SKEW_S: float = 5.0
_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,128}")


def _canonicalize_url(url: str) -> str:
    """Return a canonical URL (trimmed, lowercase scheme/host, no fragment)."""
    trimmed = str(url).strip()
    parts = urlsplit(trimmed)
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path,
            parts.query,
            "",
        )
    )


def compute_url_cache_key(url: str, *, mode: str = "mock") -> str:
    """Return a hermetic SHA-256 hex digest for a single canonical URL and mode."""
    canonical = {
        "mode": str(mode),
        "url": _canonicalize_url(url),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_cache_key(
    urls: list[str],
    *,
    mode: str = "mock",
    browser_path: str = "",
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
) -> str:
    """Return a hermetic SHA-256 hex digest for normalized scout URLs and mode.

    Non-semantic host knobs (*browser_path*, *timeout_s*, *max_concurrency*) are
    accepted for backward compatibility and intentionally ignored so keys remain
    identical across hosts.
    """
    del browser_path, timeout_s, max_concurrency
    canonical = {
        "mode": str(mode),
        "urls": sorted(_canonicalize_url(u) for u in urls),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def cache_entry_path(cache_dir: str | Path, key: str) -> Path:
    """Return the filesystem path for a validated cache entry *key* inside *cache_dir*.

    Raises ``ValueError`` if *key* does not match ``^[A-Za-z0-9_-]{8,128}$``.
    """
    if not isinstance(key, str) or _KEY_PATTERN.fullmatch(key) is None:
        raise ValueError(f"Invalid cache key: {key!r}")
    return Path(cache_dir) / f"{key}.json"


def read_cache(
    cache_dir: str | Path,
    key: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
    now: float | None = None,
    allow_legacy: bool = False,
) -> dict[str, Any] | None:
    """Read a valid, unexpired cache entry, or return ``None`` on miss/corruption/invalid key."""
    if float(ttl_s) <= 0.0:
        return None
    try:
        path = cache_entry_path(cache_dir, key)
    except ValueError:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        entry = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(entry, dict):
        return None
    version = entry.get("schema_version")
    if allow_legacy:
        if version is not None and (
            not isinstance(version, int)
            or isinstance(version, bool)
            or version > SCHEMA_VERSION
        ):
            return None
    elif version != SCHEMA_VERSION or isinstance(version, bool):
        return None
    cached_at = entry.get("cached_at")
    payload = entry.get("payload")
    if not isinstance(cached_at, (int, float)) or isinstance(cached_at, bool):
        return None
    cached_at_f = float(cached_at)
    if not math.isfinite(cached_at_f):
        return None
    if not isinstance(payload, dict):
        return None
    current_time = time.time() if now is None else float(now)
    if cached_at_f > current_time + _MAX_FUTURE_SKEW_S:
        return None
    if (current_time - cached_at_f) > float(ttl_s):
        return None
    try:
        os.utime(path, (current_time, current_time))
    except OSError:
        pass
    return dict(payload)


def _evict_cache_entries(
    dir_path: Path,
    *,
    keep_path: Path,
    max_entries: int,
    max_disk_bytes: int,
) -> None:
    """Evict oldest ``*.json`` cache entries to satisfy entry-count and disk caps."""
    keep_resolved = keep_path.resolve()
    total_count = 0
    total_bytes = 0
    candidates: list[tuple[float, str, int, Path]] = []

    try:
        entries = list(dir_path.glob("*.json"))
    except OSError:
        return

    for entry_path in entries:
        try:
            st = entry_path.stat()
            if not entry_path.is_file():
                continue
        except OSError:
            continue
        total_count += 1
        total_bytes += st.st_size
        if entry_path.resolve() == keep_resolved:
            continue
        candidates.append((st.st_mtime, entry_path.name, st.st_size, entry_path))

    if total_count <= max_entries and total_bytes <= max_disk_bytes:
        return

    candidates.sort(key=lambda item: (item[0], item[1]))
    for _mtime, _name, size, victim in candidates:
        if total_count <= max_entries and total_bytes <= max_disk_bytes:
            break
        try:
            victim.unlink(missing_ok=True)
        except OSError:
            continue
        total_count -= 1
        total_bytes -= size


def write_cache(
    cache_dir: str | Path,
    key: str,
    payload: dict[str, Any],
    *,
    now: float | None = None,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_disk_bytes: int = DEFAULT_MAX_DISK_BYTES,
) -> Path:
    """Atomically write *payload* into the cache directory under *key* with fsync and LRU eviction."""
    dir_path = Path(cache_dir)
    target_path = cache_entry_path(dir_path, key)
    dir_path.mkdir(parents=True, exist_ok=True)
    current_time = time.time() if now is None else float(now)
    entry = {
        "schema_version": SCHEMA_VERSION,
        "cache_key": key,
        "cached_at": float(current_time),
        "payload": payload,
    }
    encoded = json.dumps(entry, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=dir_path,
            prefix=f".{key}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    try:
        os.utime(target_path, (current_time, current_time))
    except OSError:
        pass
    _evict_cache_entries(
        dir_path,
        keep_path=target_path,
        max_entries=int(max_entries),
        max_disk_bytes=int(max_disk_bytes),
    )
    return target_path
