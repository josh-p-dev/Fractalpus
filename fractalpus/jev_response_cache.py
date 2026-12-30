"""TTL response cache for hosted Jev API calls.

Provides deterministic SHA-256 cache keying, thread-safe in-memory caching with
optional JSON disk persistence, savings/hit-rate tracking, and module-level
default cache helpers. Pure Python 3.10+ stdlib with zero third-party deps.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any


def compute_cache_key(
    payload: Mapping[str, Any] | str,
    *,
    endpoint: str = "",
    model: str = "",
) -> str:
    """Compute a deterministic SHA-256 hex digest for a Jev request.

    Uses canonical sorted JSON so mapping key order differences produce the
    same digest, while any difference in payload, prompt, endpoint, or model
    produces a different digest.
    """
    canonical = json.dumps(
        {
            "endpoint": endpoint,
            "model": model,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _extract_cached_tokens(response: Any) -> int:
    """Best-effort extraction of token count from a cached response payload."""
    if not isinstance(response, Mapping):
        return 0
    for field in ("cached_tokens", "total_tokens", "tokens"):
        val = response.get(field)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    usage = response.get("usage")
    if isinstance(usage, Mapping):
        for field in ("total_tokens", "cached_tokens", "prompt_tokens"):
            val = usage.get(field)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return 0


class JevResponseCache:
    """Thread-safe TTL cache for hosted Jev API responses."""

    def __init__(
        self,
        ttl_seconds: float = 300.0,
        *,
        cache_path: Path | str | None = None,
        default_call_cost_usd: float = 0.0005,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.default_call_cost_usd = float(default_call_cost_usd)
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._lock = threading.RLock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._hits = 0
        self._misses = 0
        self._total_savings_usd = 0.0
        if self.cache_path is not None:
            self._load_from_disk()

    @property
    def hit_rate(self) -> float:
        """Return cache hit ratio in [0.0, 1.0]."""
        with self._lock:
            total = self._hits + self._misses
            return (self._hits / total) if total > 0 else 0.0

    def _load_from_disk(self) -> None:
        if self.cache_path is None or not self.cache_path.exists():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, Mapping):
            entries = raw.get("entries", raw)
            if isinstance(entries, Mapping):
                for key, value in entries.items():
                    if isinstance(key, str) and isinstance(value, Mapping):
                        self._entries[key] = dict(value)

    def _save_to_disk(self) -> None:
        if self.cache_path is None:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            data = {"entries": self._entries}
            self.cache_path.write_text(
                json.dumps(data, sort_keys=True, ensure_ascii=False, default=str),
                encoding="utf-8",
            )
        except OSError:
            pass

    def get(self, key: str) -> dict[str, Any] | None:
        """Return cached entry if present and unexpired, else ``None``."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self._misses += 1
                return None
            now = self._clock()
            expires_at = float(entry.get("expires_at", 0.0))
            if now >= expires_at:
                del self._entries[key]
                self._misses += 1
                self._save_to_disk()
                return None
            self._hits += 1
            savings = float(entry.get("estimated_cost_usd", self.default_call_cost_usd))
            self._total_savings_usd += savings
            return dict(entry)

    def put(
        self,
        key: str,
        response: Any,
        *,
        ttl_seconds: float | None = None,
        estimated_cost_usd: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store a response in the cache with TTL and cost metadata."""
        ttl = self.ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        cost = (
            self.default_call_cost_usd
            if estimated_cost_usd is None
            else float(estimated_cost_usd)
        )
        with self._lock:
            now = self._clock()
            entry: dict[str, Any] = {
                "key": key,
                "response": response,
                "created_at": now,
                "expires_at": now + ttl,
                "estimated_cost_usd": cost,
                "metadata": dict(metadata) if metadata is not None else {},
            }
            self._entries[key] = entry
            self._save_to_disk()
            return dict(entry)

    def get_or_fetch(
        self,
        payload: Mapping[str, Any] | str,
        fetcher: Callable[[], Any],
        *,
        endpoint: str = "",
        model: str = "",
        ttl_seconds: float | None = None,
        estimated_cost_usd: float | None = None,
    ) -> dict[str, Any]:
        """Return a cached Jev response or invoke ``fetcher`` and cache it."""
        cache_key = compute_cache_key(payload, endpoint=endpoint, model=model)
        cached = self.get(cache_key)
        if cached is not None:
            response = cached.get("response")
            return {
                "response": response,
                "cache_hit": True,
                "cache_key": cache_key,
                "cache_savings_usd": float(
                    cached.get("estimated_cost_usd", self.default_call_cost_usd)
                ),
                "cached_tokens": _extract_cached_tokens(response),
                "hit_rate": self.hit_rate,
                "metadata": cached.get("metadata", {}),
            }
        response = fetcher()
        entry = self.put(
            cache_key,
            response,
            ttl_seconds=ttl_seconds,
            estimated_cost_usd=estimated_cost_usd,
        )
        return {
            "response": response,
            "cache_hit": False,
            "cache_key": cache_key,
            "cache_savings_usd": 0.0,
            "cached_tokens": 0,
            "hit_rate": self.hit_rate,
            "metadata": entry.get("metadata", {}),
        }

    def stats(self) -> dict[str, Any]:
        """Return cache utilization and savings statistics."""
        with self._lock:
            total = self._hits + self._misses
            hit_rate = (self._hits / total) if total > 0 else 0.0
            return {
                "hits": self._hits,
                "misses": self._misses,
                "total_requests": total,
                "hit_rate": hit_rate,
                "cache_savings_usd": self._total_savings_usd,
                "entries": len(self._entries),
            }

    def clear(self) -> None:
        """Remove all cached entries and persist the cleared state."""
        with self._lock:
            self._entries.clear()
            self._save_to_disk()


_DEFAULT_CACHE: JevResponseCache | None = None
_DEFAULT_CACHE_LOCK = threading.Lock()


def get_default_cache() -> JevResponseCache:
    """Return the process-wide default :class:`JevResponseCache` instance."""
    global _DEFAULT_CACHE
    if _DEFAULT_CACHE is None:
        with _DEFAULT_CACHE_LOCK:
            if _DEFAULT_CACHE is None:
                _DEFAULT_CACHE = JevResponseCache()
    return _DEFAULT_CACHE


def cached_jev_call(
    payload: Mapping[str, Any] | str,
    fetcher: Callable[[], Any],
    *,
    endpoint: str = "",
    model: str = "",
    ttl_seconds: float | None = None,
    estimated_cost_usd: float | None = None,
    cache: JevResponseCache | None = None,
) -> dict[str, Any]:
    """Convenience wrapper around ``JevResponseCache.get_or_fetch``."""
    target_cache = cache if cache is not None else get_default_cache()
    return target_cache.get_or_fetch(
        payload,
        fetcher,
        endpoint=endpoint,
        model=model,
        ttl_seconds=ttl_seconds,
        estimated_cost_usd=estimated_cost_usd,
    )
