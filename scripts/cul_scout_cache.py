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
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SCHEMA_VERSION: int = 2
DEFAULT_CACHE_TTL_S: float = 3600.0
DEFAULT_MAX_ENTRIES: int = 512
DEFAULT_MAX_DISK_BYTES: int = 128 * 1024 * 1024
TRACKING_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "si",
    }
)

_MAX_FUTURE_SKEW_S: float = 5.0
_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,128}")
_DEDUP_INDEX_DIR = ".dedup_index"
_DEDUP_INDEX_FILE = "content_index.json"
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060\u00ad]")
_WHITESPACE_RE = re.compile(r"\s+")
_SEMANTIC_FIELDS = (
    "title",
    "headings",
    "text_blocks",
    "code_blocks",
    "text",
    "content",
    "html",
    "snippet",
    "body",
)


def canonicalize_url(url: str, *, strip_tracking_params: bool = True) -> str:
    """Return a canonical URL with normalized scheme/host/port/path/query and no fragment."""
    trimmed = str(url).strip()
    if not trimmed:
        return ""
    parts = urlsplit(trimmed)
    scheme = parts.scheme.lower()

    netloc = parts.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
    else:
        userinfo, hostport = "", netloc

    if hostport.startswith("["):
        bracket_end = hostport.find("]")
        if bracket_end != -1:
            host = hostport[: bracket_end + 1].lower()
            rest = hostport[bracket_end + 1 :]
            port = rest[1:] if rest.startswith(":") else ""
        else:
            host = hostport.lower()
            port = ""
    elif ":" in hostport:
        host_part, port_part = hostport.rsplit(":", 1)
        if port_part == "" or port_part.isdigit():
            host = host_part.lower()
            port = port_part
        else:
            host = hostport.lower()
            port = ""
    else:
        host = hostport.lower()
        port = ""

    if not port or (scheme == "http" and port == "80") or (scheme == "https" and port == "443"):
        normalized_hostport = host
    else:
        normalized_hostport = f"{host}:{port}"

    normalized_netloc = f"{userinfo}@{normalized_hostport}" if userinfo else normalized_hostport

    path = parts.path
    if path and path != "/":
        path = path.rstrip("/") or "/"

    query = ""
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        if strip_tracking_params:
            pairs = [(k, v) for k, v in pairs if k.lower() not in TRACKING_QUERY_PARAMS]
        pairs.sort()
        query = urlencode(pairs, doseq=True)

    return urlunsplit((scheme, normalized_netloc, path, query, ""))


def _canonicalize_url(url: str) -> str:
    """Return a canonical URL (delegates to :func:`canonicalize_url`)."""
    return canonicalize_url(url)


def _extract_strings(value: Any, out: list[str]) -> None:
    """Recursively collect non-empty string values in deterministic order."""
    if value is None:
        return
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, Mapping):
        for key in sorted(value.keys(), key=str):
            _extract_strings(value[key], out)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        for item in value:
            _extract_strings(item, out)


def compute_content_hash(payload: Mapping[str, Any] | str) -> str:
    """Return a SHA-256 hex digest over normalized semantic text, or ``""`` if empty."""
    if isinstance(payload, str):
        raw_text = payload
    elif isinstance(payload, Mapping):
        chunks: list[str] = []
        for field in _SEMANTIC_FIELDS:
            if field in payload:
                _extract_strings(payload[field], chunks)
        raw_text = " ".join(chunks)
    else:
        return ""
    cleaned = _ZERO_WIDTH_RE.sub("", raw_text)
    normalized = _WHITESPACE_RE.sub(" ", cleaned).strip().lower()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _dedup_index_path(cache_dir: str | Path) -> Path:
    return Path(cache_dir) / _DEDUP_INDEX_DIR / _DEDUP_INDEX_FILE


def _load_dedup_index(index_path: Path) -> dict[str, dict[str, Any]]:
    try:
        raw = index_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): v
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _save_dedup_index(index_path: Path, index: dict[str, dict[str, Any]]) -> None:
    index_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(index, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=index_path.parent,
            prefix=".content_index.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, index_path)
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _update_dedup_index(
    dir_path: Path,
    *,
    content_hash: str,
    cache_key: str,
    canonical_url: str,
    cached_at: float,
    ttl_s: float,
) -> None:
    index_path = _dedup_index_path(dir_path)
    index = _load_dedup_index(index_path)
    index[content_hash] = {
        "cache_key": cache_key,
        "canonical_url": canonical_url,
        "cached_at": float(cached_at),
        "ttl_s": float(ttl_s),
    }
    _save_dedup_index(index_path, index)


def _prune_dedup_index(dir_path: Path, evicted_keys: set[str]) -> None:
    if not evicted_keys:
        return
    index_path = _dedup_index_path(dir_path)
    if not index_path.exists():
        return
    index = _load_dedup_index(index_path)
    pruned = {
        ch: meta
        for ch, meta in index.items()
        if meta.get("cache_key") not in evicted_keys
    }
    if len(pruned) != len(index):
        _save_dedup_index(index_path, pruned)


def _miss_metadata(
    key: str,
    *,
    reason: str,
    ttl_s: float,
    stale: bool = False,
    cached_at: float | None = None,
    age_s: float | None = None,
    expires_at: float | None = None,
    content_hash: str = "",
    canonical_url: str = "",
) -> dict[str, Any]:
    return {
        "hit": False,
        "stale": stale,
        "reason": reason,
        "cache_key": str(key),
        "cached_at": cached_at,
        "age_s": age_s,
        "ttl_s": ttl_s,
        "remaining_ttl_s": 0.0,
        "expires_at": expires_at,
        "content_hash": content_hash,
        "canonical_url": canonical_url,
        "payload": None,
    }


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


def read_cache_with_metadata(
    cache_dir: str | Path,
    key: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
    now: float | None = None,
    allow_legacy: bool = False,
) -> dict[str, Any]:
    """Read a cache entry and return a structured staleness-aware metadata dictionary."""
    try:
        ttl_f = float(ttl_s)
    except (TypeError, ValueError):
        ttl_f = 0.0
    if not math.isfinite(ttl_f) or ttl_f <= 0.0:
        return _miss_metadata(key, reason="invalid_ttl", ttl_s=ttl_f)
    try:
        path = cache_entry_path(cache_dir, key)
    except ValueError:
        return _miss_metadata(key, reason="invalid_key", ttl_s=ttl_f)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _miss_metadata(key, reason="missing", ttl_s=ttl_f)
    except OSError:
        return _miss_metadata(key, reason="corrupt", ttl_s=ttl_f)
    try:
        entry = json.loads(raw)
    except (ValueError, TypeError):
        return _miss_metadata(key, reason="corrupt", ttl_s=ttl_f)
    if not isinstance(entry, dict):
        return _miss_metadata(key, reason="corrupt", ttl_s=ttl_f)
    version = entry.get("schema_version")
    if allow_legacy:
        if version is not None and (
            not isinstance(version, int)
            or isinstance(version, bool)
            or version > SCHEMA_VERSION
        ):
            return _miss_metadata(key, reason="schema_mismatch", ttl_s=ttl_f)
    elif version != SCHEMA_VERSION or isinstance(version, bool):
        return _miss_metadata(key, reason="schema_mismatch", ttl_s=ttl_f)
    content_hash = str(entry.get("content_hash") or "")
    canonical_url = str(entry.get("canonical_url") or "")
    cached_at = entry.get("cached_at")
    payload = entry.get("payload")
    if not isinstance(cached_at, (int, float)) or isinstance(cached_at, bool):
        return _miss_metadata(
            key,
            reason="corrupt",
            ttl_s=ttl_f,
            content_hash=content_hash,
            canonical_url=canonical_url,
        )
    cached_at_f = float(cached_at)
    if not math.isfinite(cached_at_f):
        return _miss_metadata(
            key,
            reason="corrupt",
            ttl_s=ttl_f,
            content_hash=content_hash,
            canonical_url=canonical_url,
        )
    if not isinstance(payload, dict):
        return _miss_metadata(
            key,
            reason="corrupt",
            ttl_s=ttl_f,
            cached_at=cached_at_f,
            content_hash=content_hash,
            canonical_url=canonical_url,
        )
    current_time = time.time() if now is None else float(now)
    age_s = current_time - cached_at_f
    expires_at = cached_at_f + ttl_f
    if cached_at_f > current_time + _MAX_FUTURE_SKEW_S:
        return _miss_metadata(
            key,
            reason="future_skew",
            ttl_s=ttl_f,
            cached_at=cached_at_f,
            age_s=age_s,
            expires_at=expires_at,
            content_hash=content_hash,
            canonical_url=canonical_url,
        )
    if age_s > ttl_f:
        return _miss_metadata(
            key,
            reason="expired",
            ttl_s=ttl_f,
            stale=True,
            cached_at=cached_at_f,
            age_s=age_s,
            expires_at=expires_at,
            content_hash=content_hash,
            canonical_url=canonical_url,
        )
    try:
        os.utime(path, (current_time, current_time))
    except OSError:
        pass
    return {
        "hit": True,
        "stale": False,
        "reason": "hit",
        "cache_key": str(key),
        "cached_at": cached_at_f,
        "age_s": age_s,
        "ttl_s": ttl_f,
        "remaining_ttl_s": max(0.0, ttl_f - age_s),
        "expires_at": expires_at,
        "content_hash": content_hash,
        "canonical_url": canonical_url,
        "payload": dict(payload),
    }


def read_cache(
    cache_dir: str | Path,
    key: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
    now: float | None = None,
    allow_legacy: bool = False,
) -> dict[str, Any] | None:
    """Read a valid, unexpired cache entry, or return ``None`` on miss/corruption/invalid key."""
    meta = read_cache_with_metadata(
        cache_dir,
        key,
        ttl_s=ttl_s,
        now=now,
        allow_legacy=allow_legacy,
    )
    return meta["payload"] if meta["hit"] else None


def _evict_cache_entries(
    dir_path: Path,
    *,
    keep_path: Path,
    max_entries: int,
    max_disk_bytes: int,
) -> set[str]:
    """Evict oldest ``*.json`` cache entries to satisfy entry-count and disk caps."""
    keep_resolved = keep_path.resolve()
    total_count = 0
    total_bytes = 0
    candidates: list[tuple[float, str, int, Path]] = []
    evicted_keys: set[str] = set()

    try:
        entries = list(dir_path.glob("*.json"))
    except OSError:
        return evicted_keys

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
        return evicted_keys

    candidates.sort(key=lambda item: (item[0], item[1]))
    for _mtime, _name, size, victim in candidates:
        if total_count <= max_entries and total_bytes <= max_disk_bytes:
            break
        try:
            victim.unlink(missing_ok=True)
        except OSError:
            continue
        evicted_keys.add(victim.stem)
        total_count -= 1
        total_bytes -= size
    return evicted_keys


def write_cache(
    cache_dir: str | Path,
    key: str,
    payload: dict[str, Any],
    *,
    now: float | None = None,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_disk_bytes: int = DEFAULT_MAX_DISK_BYTES,
    ttl_s: float | None = None,
    canonical_url: str | None = None,
    content_hash: str | None = None,
) -> Path:
    """Atomically write *payload* into the cache directory under *key* with fsync and LRU eviction."""
    dir_path = Path(cache_dir)
    target_path = cache_entry_path(dir_path, key)
    dir_path.mkdir(parents=True, exist_ok=True)
    current_time = time.time() if now is None else float(now)
    effective_ttl_s = DEFAULT_CACHE_TTL_S if ttl_s is None else float(ttl_s)
    effective_content_hash = (
        str(content_hash) if content_hash is not None else compute_content_hash(payload)
    )
    if canonical_url is not None:
        effective_canonical_url = canonicalize_url(canonical_url)
    elif isinstance(payload, Mapping) and payload.get("url"):
        effective_canonical_url = canonicalize_url(str(payload["url"]))
    else:
        effective_canonical_url = ""
    entry = {
        "schema_version": SCHEMA_VERSION,
        "cache_key": key,
        "cached_at": float(current_time),
        "ttl_s": effective_ttl_s,
        "canonical_url": effective_canonical_url,
        "content_hash": effective_content_hash,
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
    if effective_content_hash:
        _update_dedup_index(
            dir_path,
            content_hash=effective_content_hash,
            cache_key=key,
            canonical_url=effective_canonical_url,
            cached_at=current_time,
            ttl_s=effective_ttl_s,
        )
    evicted_keys = _evict_cache_entries(
        dir_path,
        keep_path=target_path,
        max_entries=int(max_entries),
        max_disk_bytes=int(max_disk_bytes),
    )
    if evicted_keys:
        _prune_dedup_index(dir_path, evicted_keys)
    return target_path


def lookup_by_content_hash(
    cache_dir: str | Path,
    content_hash: str,
    *,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Look up an unexpired cache entry by *content_hash* via dedup index or fallback scan."""
    if not content_hash or not isinstance(content_hash, str):
        return None
    dir_path = Path(cache_dir)
    indexed_key: str | None = None
    index_path = _dedup_index_path(dir_path)
    if index_path.exists():
        index = _load_dedup_index(index_path)
        idx_entry = index.get(content_hash)
        if isinstance(idx_entry, dict):
            candidate = idx_entry.get("cache_key")
            if isinstance(candidate, str) and candidate:
                indexed_key = candidate
                meta = read_cache_with_metadata(
                    dir_path,
                    indexed_key,
                    ttl_s=ttl_s,
                    now=now,
                )
                if meta["hit"]:
                    return meta

    try:
        entry_paths = sorted(dir_path.glob("*.json"), key=lambda p: p.name)
    except OSError:
        return None
    for entry_path in entry_paths:
        if not entry_path.is_file():
            continue
        if indexed_key is not None and entry_path.stem == indexed_key:
            continue
        try:
            raw = entry_path.read_text(encoding="utf-8")
            entry = json.loads(raw)
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("content_hash") == content_hash:
            candidate_key = entry.get("cache_key") or entry_path.stem
            if isinstance(candidate_key, str) and candidate_key:
                meta = read_cache_with_metadata(
                    dir_path,
                    candidate_key,
                    ttl_s=ttl_s,
                    now=now,
                )
                if meta["hit"]:
                    return meta
    return None


def deduplicate_capsules(
    capsules: Sequence[Mapping[str, Any]],
    *,
    cache_dir: str | Path | None = None,
    ttl_s: float = DEFAULT_CACHE_TTL_S,
    now: float | None = None,
) -> dict[str, Any]:
    """Deduplicate *capsules* by canonical URL and content hash, annotating cross-run cache hits."""
    unique_capsules: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    seen_urls: dict[str, str] = {}
    seen_hashes: dict[str, str] = {}
    url_dups = 0
    content_hash_dups = 0
    cross_run_content_hits = 0

    for capsule in capsules:
        raw_url = str(capsule.get("url") or capsule.get("final_url") or "")
        c_url = canonicalize_url(raw_url) if raw_url else ""
        c_hash = str(capsule.get("content_hash") or capsule.get("content_sha256") or "") or (
            compute_content_hash(capsule)
        )

        if c_url and c_url in seen_urls:
            url_dups += 1
            duplicates.append(
                {
                    "url": raw_url,
                    "canonical_url": c_url,
                    "content_hash": c_hash,
                    "reason": "canonical_url",
                    "duplicate_of": seen_urls[c_url],
                }
            )
            continue

        if c_hash and c_hash in seen_hashes:
            content_hash_dups += 1
            duplicates.append(
                {
                    "url": raw_url,
                    "canonical_url": c_url,
                    "content_hash": c_hash,
                    "reason": "content_hash",
                    "duplicate_of": seen_hashes[c_hash],
                }
            )
            continue

        if c_url:
            seen_urls[c_url] = raw_url
        if c_hash:
            seen_hashes[c_hash] = raw_url

        item = dict(capsule)
        item["canonical_url"] = c_url
        item["content_hash"] = c_hash
        if cache_dir is not None and c_hash:
            hit = lookup_by_content_hash(cache_dir, c_hash, ttl_s=ttl_s, now=now)
            if hit is not None:
                item["dedup_cache_hit"] = True
                item["semantic_cache_match"] = {
                    "cache_key": hit["cache_key"],
                    "canonical_url": hit["canonical_url"],
                    "age_s": hit["age_s"],
                    "remaining_ttl_s": hit["remaining_ttl_s"],
                }
                cross_run_content_hits += 1
        unique_capsules.append(item)

    return {
        "unique_capsules": unique_capsules,
        "duplicates": duplicates,
        "dedup_stats": {
            "input_count": len(capsules),
            "unique_count": len(unique_capsules),
            "duplicates_removed": len(duplicates),
            "url_dups": url_dups,
            "content_hash_dups": content_hash_dups,
            "cross_run_content_hits": cross_run_content_hits,
        },
    }
