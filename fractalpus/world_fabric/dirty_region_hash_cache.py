"""Pure-stdlib read-only dirty-region hash cache for multi-seat world perception.

Caches perception payloads keyed deterministically by tile geometry, surface ID,
and content digests so parallel seats reuse unchanged tiles without recomputation.
Eviction is governed strictly by memory byte budget (``max_bytes``), TTL expiry
(``ttl_s``), and monotonic frame-epoch freshness — never by static entry counts.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.tile_diff_roi_auditor import TileDiffRoiAuditor

_REQUIRED_FIELDS = ("tile_id", "x", "y", "width", "height", "digest", "surface_id", "frame_epoch")


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string or None")
    return value


def _require_int(value: Any, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer (not bool)")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


@dataclass(frozen=True)
class TileRegionRecord:
    """Validated descriptor for a single perceived tile region."""

    tile_id: str
    x: int
    y: int
    width: int
    height: int
    digest: str
    surface_id: str
    frame_epoch: int
    perceptual_hash: str | None = None
    byte_hash: str | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.tile_id, "tile_id")
        _require_int(self.x, "x", minimum=0)
        _require_int(self.y, "y", minimum=0)
        _require_int(self.width, "width", minimum=1)
        _require_int(self.height, "height", minimum=1)
        _require_non_empty_str(self.digest, "digest")
        _require_non_empty_str(self.surface_id, "surface_id")
        _require_int(self.frame_epoch, "frame_epoch", minimum=0)
        _require_optional_str(self.perceptual_hash, "perceptual_hash")
        _require_optional_str(self.byte_hash, "byte_hash")

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> TileRegionRecord:
        """Build and validate a ``TileRegionRecord`` from a mapping."""
        if not isinstance(mapping, Mapping):
            raise TypeError(f"Expected mapping for TileRegionRecord, got {type(mapping).__name__}")
        missing = [name for name in _REQUIRED_FIELDS if name not in mapping]
        if missing:
            raise ValueError(f"Missing required tile fields: {', '.join(missing)}")
        return cls(
            tile_id=mapping["tile_id"],
            x=mapping["x"],
            y=mapping["y"],
            width=mapping["width"],
            height=mapping["height"],
            digest=mapping["digest"],
            surface_id=mapping["surface_id"],
            frame_epoch=mapping["frame_epoch"],
            perceptual_hash=mapping.get("perceptual_hash"),
            byte_hash=mapping.get("byte_hash"),
        )

    def to_bridge_tile(self) -> dict[str, Any]:
        """Convert to a dict compatible with ``compute_dirty_hash_delta``."""
        tile: dict[str, Any] = {
            "tile_id": self.tile_id,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "digest": self.digest,
            "surface_id": self.surface_id,
            "frame_epoch": self.frame_epoch,
        }
        if self.perceptual_hash is not None:
            tile["perceptual_hash"] = self.perceptual_hash
        if self.byte_hash is not None:
            tile["byte_hash"] = self.byte_hash
        return tile


def _coerce_record(record: TileRegionRecord | Mapping[str, Any]) -> TileRegionRecord:
    if isinstance(record, TileRegionRecord):
        return record
    return TileRegionRecord.from_mapping(record)


def compute_tile_key(record: TileRegionRecord | Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 cache key independent of seat or epoch."""
    rec = _coerce_record(record)
    canonical_payload = {
        "surface_id": rec.surface_id,
        "tile_id": rec.tile_id,
        "x": rec.x,
        "y": rec.y,
        "width": rec.width,
        "height": rec.height,
        "digest": rec.digest,
        "perceptual_hash": rec.perceptual_hash,
        "byte_hash": rec.byte_hash,
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class _CacheEntry:
    cache_key: str
    record: TileRegionRecord
    payload: Any
    entry_bytes: int
    owner_seat_id: str
    inserted_at: float
    last_accessed_at: float
    hit_count: int = 0
    cross_seat_hits: int = 0
    seats_served: set[str] = field(default_factory=set)


class DirtyRegionHashCache:
    """Thread-safe, read-only LRU perception cache bounded by bytes and TTL."""

    def __init__(
        self,
        *,
        max_bytes: int | None = None,
        ttl_s: float | None = None,
        clock: Callable[[], float] | None = None,
        roi_auditor: TileDiffRoiAuditor | None = None,
    ) -> None:
        if max_bytes is not None and (
            isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0
        ):
            raise ValueError("max_bytes must be a positive integer or None")
        if ttl_s is not None and (
            isinstance(ttl_s, bool)
            or not isinstance(ttl_s, (int, float))
            or not math.isfinite(ttl_s)
            or ttl_s <= 0
        ):
            raise ValueError("ttl_s must be a finite float > 0 or None")

        self._max_bytes: int | None = max_bytes
        self._ttl_s: float | None = float(ttl_s) if ttl_s is not None else None
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._roi_auditor: TileDiffRoiAuditor = (
            roi_auditor
            if roi_auditor is not None
            else TileDiffRoiAuditor(evidence_source="dirty_region_hash_cache")
        )
        self._lock = threading.RLock()

        self._entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._surface_tile_key: dict[tuple[str, str], str] = {}
        self._surface_tile_epoch: dict[tuple[str, str], int] = {}

        self._bytes_used = 0
        self._hits = 0
        self._misses = 0
        self._cross_seat_reuse_count = 0
        self._invalidations = 0
        self._evictions = 0
        self._stale_epoch_rejections = 0
        self._malformed_rejections = 0

    @staticmethod
    def _estimate_entry_bytes(record: TileRegionRecord, payload: Any) -> int:
        meta = record.to_bridge_tile()
        try:
            encoded = json.dumps(
                {"record": meta, "payload": payload},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            return len(encoded)
        except (TypeError, ValueError):
            meta_bytes = len(json.dumps(meta, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            return meta_bytes + sys.getsizeof(payload)

    def _remove_entry_locked(self, cache_key: str) -> _CacheEntry | None:
        entry = self._entries.pop(cache_key, None)
        if entry is None:
            return None
        self._bytes_used = max(0, self._bytes_used - entry.entry_bytes)
        st_key = (entry.record.surface_id, entry.record.tile_id)
        if self._surface_tile_key.get(st_key) == cache_key:
            del self._surface_tile_key[st_key]
        return entry

    def _is_expired(self, entry: _CacheEntry, now: float) -> bool:
        return self._ttl_s is not None and (now - entry.inserted_at) >= self._ttl_s

    def _purge_expired_locked(self, now: float) -> list[str]:
        if self._ttl_s is None:
            return []
        expired_keys = [
            key for key, entry in self._entries.items() if self._is_expired(entry, now)
        ]
        for key in expired_keys:
            self._remove_entry_locked(key)
        self._evictions += len(expired_keys)
        return expired_keys

    def put(
        self,
        record: TileRegionRecord | Mapping[str, Any],
        payload: Any,
        *,
        seat_id: str = "default",
    ) -> dict[str, Any]:
        """Store a validated tile perception payload in the cache."""
        with self._lock:
            try:
                rec = _coerce_record(record)
            except (TypeError, ValueError) as exc:
                self._malformed_rejections += 1
                return {
                    "ok": False,
                    "read_only": True,
                    "error": "MALFORMED_TILE_RECORD",
                    "detail": str(exc),
                }

            if not isinstance(seat_id, str) or not seat_id.strip():
                return {"ok": False, "read_only": True, "error": "INVALID_SEAT_ID"}

            st_key = (rec.surface_id, rec.tile_id)
            recorded_epoch = self._surface_tile_epoch.get(st_key)
            if recorded_epoch is not None and rec.frame_epoch < recorded_epoch:
                self._stale_epoch_rejections += 1
                self._roi_auditor.record_stale_epoch_rejection(seat_id)
                return {
                    "ok": False,
                    "read_only": True,
                    "error": "STALE_EPOCH",
                    "current_epoch": recorded_epoch,
                    "incoming_epoch": rec.frame_epoch,
                }

            now = self._clock()
            self._purge_expired_locked(now)

            cache_key = compute_tile_key(rec)
            entry_bytes = self._estimate_entry_bytes(rec, payload)
            if self._max_bytes is not None and entry_bytes > self._max_bytes:
                return {
                    "ok": False,
                    "read_only": True,
                    "error": "ENTRY_EXCEEDS_BYTE_BUDGET",
                    "entry_bytes": entry_bytes,
                    "max_bytes": self._max_bytes,
                }

            invalidated: list[str] = []
            evicted: list[str] = []

            prev_key_for_tile = self._surface_tile_key.get(st_key)
            if (
                prev_key_for_tile is not None
                and prev_key_for_tile != cache_key
                and self._remove_entry_locked(prev_key_for_tile) is not None
            ):
                self._invalidations += 1
                self._roi_auditor.record_invalidation(1)
                invalidated.append(prev_key_for_tile)

            existing = self._remove_entry_locked(cache_key)
            owner_seat_id = (
                existing.owner_seat_id
                if existing is not None and existing.payload == payload
                else seat_id
            )

            while (
                self._max_bytes is not None
                and self._entries
                and (self._bytes_used + entry_bytes) > self._max_bytes
            ):
                oldest_key = next(iter(self._entries))
                self._remove_entry_locked(oldest_key)
                self._evictions += 1
                evicted.append(oldest_key)

            entry = _CacheEntry(
                cache_key=cache_key,
                record=rec,
                payload=payload,
                entry_bytes=entry_bytes,
                owner_seat_id=owner_seat_id,
                inserted_at=now,
                last_accessed_at=now,
                seats_served={seat_id},
            )
            self._entries[cache_key] = entry
            self._bytes_used += entry_bytes
            self._surface_tile_key[st_key] = cache_key
            self._surface_tile_epoch[st_key] = max(recorded_epoch or 0, rec.frame_epoch)

            return {
                "ok": True,
                "read_only": True,
                "cache_key": cache_key,
                "bytes_used": self._bytes_used,
                "evicted_keys": evicted,
                "invalidated_keys": invalidated,
            }

    def get(
        self,
        record: TileRegionRecord | Mapping[str, Any],
        *,
        seat_id: str = "default",
        min_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Retrieve a cached tile perception payload for ``seat_id``."""
        t0 = time.perf_counter()
        with self._lock:
            try:
                rec = _coerce_record(record)
            except (TypeError, ValueError) as exc:
                self._malformed_rejections += 1
                return {
                    "ok": False,
                    "hit": False,
                    "read_only": True,
                    "error": "MALFORMED_TILE_RECORD",
                    "detail": str(exc),
                }

            if not isinstance(seat_id, str) or not seat_id.strip():
                return {
                    "ok": False,
                    "hit": False,
                    "read_only": True,
                    "error": "INVALID_SEAT_ID",
                }

            if min_epoch is not None and (
                isinstance(min_epoch, bool) or not isinstance(min_epoch, int) or min_epoch < 0
            ):
                return {
                    "ok": False,
                    "hit": False,
                    "read_only": True,
                    "error": "INVALID_MIN_EPOCH",
                }

            st_key = (rec.surface_id, rec.tile_id)
            recorded_epoch = self._surface_tile_epoch.get(st_key)
            if recorded_epoch is not None and rec.frame_epoch < recorded_epoch:
                self._stale_epoch_rejections += 1
                self._roi_auditor.record_stale_epoch_rejection(seat_id)
                return {
                    "ok": False,
                    "hit": False,
                    "read_only": True,
                    "error": "STALE_EPOCH",
                    "current_epoch": recorded_epoch,
                    "incoming_epoch": rec.frame_epoch,
                }

            cache_key = compute_tile_key(rec)
            entry = self._entries.get(cache_key)
            if entry is None:
                self._misses += 1
                self._roi_auditor.record_lookup(
                    seat_id,
                    hit=False,
                    cross_seat_hit=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return {
                    "ok": True,
                    "hit": False,
                    "read_only": True,
                    "payload": None,
                    "cache_key": cache_key,
                    "cross_seat_reuse": False,
                    "reason": "miss",
                }

            now = self._clock()
            if self._is_expired(entry, now):
                self._remove_entry_locked(cache_key)
                self._evictions += 1
                self._misses += 1
                self._roi_auditor.record_lookup(
                    seat_id,
                    hit=False,
                    cross_seat_hit=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return {
                    "ok": True,
                    "hit": False,
                    "read_only": True,
                    "payload": None,
                    "cache_key": cache_key,
                    "cross_seat_reuse": False,
                    "reason": "expired",
                }

            if min_epoch is not None and entry.record.frame_epoch < min_epoch:
                self._misses += 1
                self._roi_auditor.record_lookup(
                    seat_id,
                    hit=False,
                    cross_seat_hit=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )
                return {
                    "ok": True,
                    "hit": False,
                    "read_only": True,
                    "payload": None,
                    "cache_key": cache_key,
                    "cross_seat_reuse": False,
                    "reason": "stale_epoch",
                }

            self._entries.move_to_end(cache_key)
            entry.last_accessed_at = now
            entry.hit_count += 1
            self._hits += 1

            cross_seat_reuse = seat_id != entry.owner_seat_id
            if cross_seat_reuse:
                self._cross_seat_reuse_count += 1
                entry.cross_seat_hits += 1
            entry.seats_served.add(seat_id)
            self._roi_auditor.record_lookup(
                seat_id,
                hit=True,
                cross_seat_hit=cross_seat_reuse,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                avoided_jev_call=True,
            )

            return {
                "ok": True,
                "hit": True,
                "read_only": True,
                "payload": entry.payload,
                "cache_key": cache_key,
                "owner_seat_id": entry.owner_seat_id,
                "seat_id": seat_id,
                "cross_seat_reuse": cross_seat_reuse,
                "frame_epoch": entry.record.frame_epoch,
            }

    def invalidate_tiles(
        self,
        tile_ids: Iterable[str],
        *,
        surface_id: str | None = None,
        reason: str = "dirty",
    ) -> dict[str, Any]:
        """Invalidate cached entries matching ``tile_ids`` (optionally scoped to ``surface_id``)."""
        target_ids = set(tile_ids)
        with self._lock:
            to_remove = [
                key
                for key, entry in self._entries.items()
                if entry.record.tile_id in target_ids
                and (surface_id is None or entry.record.surface_id == surface_id)
            ]
            for key in to_remove:
                self._remove_entry_locked(key)
            self._invalidations += len(to_remove)
            if to_remove:
                self._roi_auditor.record_invalidation(len(to_remove))
            return {
                "ok": True,
                "read_only": True,
                "reason": reason,
                "invalidated_count": len(to_remove),
                "invalidated_keys": to_remove,
            }

    def invalidate_expired(self) -> int:
        """Purge all TTL-expired entries and return the number evicted."""
        with self._lock:
            return len(self._purge_expired_locked(self._clock()))

    def has_tile(self, tile_id: str, *, surface_id: str | None = None) -> bool:
        """Return whether a non-expired entry exists for ``tile_id``."""
        with self._lock:
            now = self._clock()
            self._purge_expired_locked(now)
            return any(
                entry.record.tile_id == tile_id
                and (surface_id is None or entry.record.surface_id == surface_id)
                for entry in self._entries.values()
            )

    def stats(self) -> dict[str, Any]:
        """Return a read-only telemetry snapshot of cache state and counters."""
        with self._lock:
            total_lookups = self._hits + self._misses
            hit_ratio = 0.0 if total_lookups == 0 else self._hits / total_lookups
            return {
                "read_only": True,
                "entry_count": len(self._entries),
                "bytes_used": self._bytes_used,
                "max_bytes": self._max_bytes,
                "ttl_s": self._ttl_s,
                "hits": self._hits,
                "misses": self._misses,
                "hit_ratio": hit_ratio,
                "cross_seat_reuse_count": self._cross_seat_reuse_count,
                "invalidations": self._invalidations,
                "evictions": self._evictions,
                "stale_epoch_rejections": self._stale_epoch_rejections,
                "malformed_rejections": self._malformed_rejections,
            }

    receipt = stats

    def audit_roi(
        self,
        *,
        baseline_latency_ms: float | None = None,
        verification_level: str = "unit_verified",
        evidence_source: str | None = None,
    ) -> dict[str, Any]:
        """Return an honest ROI audit summary for cache lookups and reuse."""
        return self._roi_auditor.audit(
            baseline_latency_ms=baseline_latency_ms,
            verification_level=verification_level,
            evidence_source=evidence_source,
        )

    def write_roi_receipt(
        self,
        path: Path | str,
        *,
        baseline_latency_ms: float | None = None,
        verification_level: str = "unit_verified",
        evidence_source: str | None = None,
    ) -> dict[str, Any]:
        """Atomically persist the cache ROI audit receipt as JSON."""
        return self._roi_auditor.write_receipt(
            path,
            baseline_latency_ms=baseline_latency_ms,
            verification_level=verification_level,
            evidence_source=evidence_source,
        )

    def clear(self) -> None:
        """Clear all cached entries, index mappings, and byte accounting."""
        with self._lock:
            self._entries.clear()
            self._surface_tile_key.clear()
            self._surface_tile_epoch.clear()
            self._bytes_used = 0
