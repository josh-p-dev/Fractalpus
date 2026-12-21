#!/usr/bin/env python3
"""Content-hashed JSON cache with TTL for scripts/cul_research_scout.py."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_CACHE_TTL_S: float = 3600.0


def compute_cache_key(
    urls: list[str],
    *,
    mode: str = "mock",
    browser_path: str = "",
    timeout_s: float = 15.0,
    max_concurrency: int = 8,
) -> str:
    """Return a deterministic SHA-256 hex digest for normalized scout parameters."""
    canonical = {
        "urls": sorted(str(u).strip() for u in urls),
        "mode": str(mode),
        "browser_path": str(browser_path),
        "timeout_s": float(timeout_s),
        "max_concurrency": int(max_concurrency),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def cache_entry_path(cache_dir: str | Path, key: str) -> Path:
    """Return the filesystem path for a cache entry *key* inside *cache_dir*."""
    return Path(cache_dir) / f"{key}.json"


def read_cache(
    cache_dir: str | Path,
    key: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Read a valid, unexpired cache entry, or return ``None`` on miss/corruption."""
    if float(ttl_s) <= 0.0:
        return None
    path = cache_entry_path(cache_dir, key)
    try:
        raw = path.read_text(encoding="utf-8")
        entry = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(entry, dict):
        return None
    cached_at = entry.get("cached_at")
    payload = entry.get("payload")
    if not isinstance(cached_at, (int, float)) or isinstance(cached_at, bool):
        return None
    if not isinstance(payload, dict):
        return None
    current_time = time.time() if now is None else float(now)
    if (current_time - float(cached_at)) > float(ttl_s):
        return None
    return dict(payload)


def write_cache(
    cache_dir: str | Path,
    key: str,
    payload: dict[str, Any],
    *,
    now: float | None = None,
) -> Path:
    """Atomically write *payload* into the cache directory under *key*."""
    dir_path = Path(cache_dir)
    dir_path.mkdir(parents=True, exist_ok=True)
    target_path = cache_entry_path(dir_path, key)
    current_time = time.time() if now is None else float(now)
    entry = {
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
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return target_path
