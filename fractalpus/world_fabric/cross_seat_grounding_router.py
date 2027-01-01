"""Cross-seat grounding cache router unifying surface identity and dirty-region hashes.

Composes ``SurfaceIdentityTracker`` and ``DirtyRegionHashCache`` behind a
thread-safe routing layer so concurrent seats observing the same logical
surface reuse verified hosted ``jev-1.16.0`` visual groundings, while surface
identity changes (recycled handles, rebinds, DPI changes, moves beyond jitter)
and dirty-region digest changes trigger deterministic invalidation and refresh.

Invariants:
- **Pure stdlib + world_fabric primitives:** Zero third-party dependencies.
- **Honest hosted-Jev provenance:** Every route decision and telemetry snapshot
  reports ``execution_mode="hosted_api"``, ``is_local=False``, and
  ``model_slug="jev-1.16.0"``.
- **Zero invented caps:** No static seat, tab, worker, or surface-count caps.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from fractalpus.world_fabric.dirty_region_hash_cache import (
    DirtyRegionHashCache,
    TileRegionRecord,
    compute_tile_key,
)
from fractalpus.world_fabric.freshness_decay import MODEL_SLUG_JEV_1_16_0
from fractalpus.world_fabric.surface_identity_tracker import SurfaceIdentityTracker

__all__ = [
    "CrossSeatGroundingRouter",
    "CrossSeatRouteDecision",
    "CrossSeatRouterTelemetry",
]

ACTION_REUSE = "reuse"
ACTION_REFRESH = "refresh"
ACTION_INVALIDATE_AND_REFRESH = "invalidate_and_refresh"

_INVALIDATING_CONTINUITY_STATES = frozenset(
    {"recycled", "rebound", "dpi_changed", "moved"}
)


def _validate_non_empty_str(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _validate_non_negative_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _coerce_tile_record(
    tile_record: TileRegionRecord | Mapping[str, Any],
) -> TileRegionRecord:
    if isinstance(tile_record, TileRegionRecord):
        return tile_record
    return TileRegionRecord.from_mapping(tile_record)


@dataclass(frozen=True)
class CrossSeatRouteDecision:
    """Routing decision produced by ``CrossSeatGroundingRouter.route``."""

    action: str
    reason: str
    logical_surface_id: str
    previous_logical_surface_id: str | None
    surface_id: str
    continuity_state: str
    cross_seat_match: bool
    seat_id: str
    query_key: str
    tile_cache_key: str | None
    invalidated_reason: str | None
    execution_mode: str = "hosted_api"
    is_local: bool = False
    model_slug: str = MODEL_SLUG_JEV_1_16_0

    def to_dict(self) -> dict[str, Any]:
        """Serialize this decision to a JSON-safe dictionary."""
        return {
            "action": self.action,
            "reason": self.reason,
            "logical_surface_id": self.logical_surface_id,
            "previous_logical_surface_id": self.previous_logical_surface_id,
            "surface_id": self.surface_id,
            "continuity_state": self.continuity_state,
            "cross_seat_match": self.cross_seat_match,
            "seat_id": self.seat_id,
            "query_key": self.query_key,
            "tile_cache_key": self.tile_cache_key,
            "invalidated_reason": self.invalidated_reason,
            "execution_mode": self.execution_mode,
            "is_local": self.is_local,
            "model_slug": self.model_slug,
        }


@dataclass(frozen=True)
class CrossSeatRouterTelemetry:
    """Thread-safe telemetry snapshot for ``CrossSeatGroundingRouter``."""

    routes: int
    reuses: int
    cross_seat_reuses: int
    refreshes: int
    surface_invalidations: int
    dirty_region_invalidations: int
    active_logical_surfaces: int
    execution_mode: str = "hosted_api"
    is_local: bool = False
    model_slug: str = MODEL_SLUG_JEV_1_16_0

    def to_dict(self) -> dict[str, Any]:
        """Serialize telemetry to a JSON-safe dictionary."""
        return {
            "routes": self.routes,
            "reuses": self.reuses,
            "cross_seat_reuses": self.cross_seat_reuses,
            "refreshes": self.refreshes,
            "surface_invalidations": self.surface_invalidations,
            "dirty_region_invalidations": self.dirty_region_invalidations,
            "active_logical_surfaces": self.active_logical_surfaces,
            "execution_mode": self.execution_mode,
            "is_local": self.is_local,
            "model_slug": self.model_slug,
        }


class CrossSeatGroundingRouter:
    """Routes grounding cache lookups across concurrent seats using identity and tile digests."""

    def __init__(
        self,
        surface_tracker: SurfaceIdentityTracker | None = None,
        dirty_cache: DirtyRegionHashCache | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._surface_tracker = (
            surface_tracker if surface_tracker is not None else SurfaceIdentityTracker()
        )
        self._dirty_cache = (
            dirty_cache if dirty_cache is not None else DirtyRegionHashCache(clock=clock)
        )
        self._clock = clock
        self._lock = threading.RLock()

        # Maps raw surface_id -> latest logical_surface_id
        self._surface_to_logical: dict[str, str] = {}
        # Maps logical_surface_id -> set of raw surface_ids
        self._logical_to_raw: dict[str, set[str]] = {}
        # Active logical surface IDs currently tracked with state
        self._active_logical_surfaces: set[str] = set()
        # Maps (logical_surface_id, query_key) -> (populator_seat_id, frame_version)
        self._resolved_entries: dict[tuple[str, str], tuple[str, int]] = {}
        # Maps (logical_surface_id, tile_id) -> last seen digest
        self._last_tile_digest: dict[tuple[str, str], str] = {}

        # Telemetry counters
        self._routes = 0
        self._reuses = 0
        self._cross_seat_reuses = 0
        self._refreshes = 0
        self._surface_invalidations = 0
        self._dirty_region_invalidations = 0

    @property
    def surface_tracker(self) -> SurfaceIdentityTracker:
        """Return the backing ``SurfaceIdentityTracker``."""
        return self._surface_tracker

    @property
    def dirty_cache(self) -> DirtyRegionHashCache:
        """Return the backing ``DirtyRegionHashCache``."""
        return self._dirty_cache

    def _evict_logical_surface_locked(self, logical_surface_id: str) -> int:
        keys_to_drop = [
            key for key in self._resolved_entries if key[0] == logical_surface_id
        ]
        for key in keys_to_drop:
            self._resolved_entries.pop(key, None)
        tile_keys_to_drop = [
            key for key in self._last_tile_digest if key[0] == logical_surface_id
        ]
        for key in tile_keys_to_drop:
            self._last_tile_digest.pop(key, None)
        self._active_logical_surfaces.discard(logical_surface_id)
        return len(keys_to_drop)

    def _register_surface_mapping_locked(
        self, surface_id: str, logical_surface_id: str
    ) -> None:
        self._surface_to_logical[surface_id] = logical_surface_id
        self._logical_to_raw.setdefault(logical_surface_id, set()).add(surface_id)
        self._active_logical_surfaces.add(logical_surface_id)

    def route(
        self,
        *,
        seat_id: str,
        surface_id: str,
        query_key: str,
        frame_version: int = 0,
        observation: dict[str, Any] | None = None,
        tile_record: TileRegionRecord | Mapping[str, Any] | None = None,
    ) -> CrossSeatRouteDecision:
        """Determine whether to reuse, refresh, or invalidate-and-refresh a grounding entry."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        sid = _validate_non_empty_str("surface_id", surface_id)
        qkey = _validate_non_empty_str("query_key", query_key)
        fver = _validate_non_negative_int("frame_version", frame_version)

        with self._lock:
            self._routes += 1
            previous_logical_surface_id: str | None = None
            continuity_state = "unobserved"
            cross_seat_match = False
            surface_changed = False
            dirty_region_changed = False
            invalidated_reasons: list[str] = []
            tile_cache_key: str | None = None
            tile_hit = False
            tile_cross_seat = False

            if observation is not None:
                obs_copy = dict(observation)
                if "seat_id" not in obs_copy:
                    obs_copy["seat_id"] = seat
                if "surface_id" not in obs_copy:
                    obs_copy["surface_id"] = sid
                receipt = self._surface_tracker.observe(obs_copy)
                if receipt.get("ok"):
                    logical_surface_id = str(receipt["logical_surface_id"])
                    prev_raw = receipt.get("previous_logical_surface_id")
                    previous_logical_surface_id = (
                        str(prev_raw) if prev_raw is not None else None
                    )
                    continuity_state = str(receipt.get("continuity_state") or "new")
                    cross_seat_match = bool(receipt.get("cross_seat_match"))

                    if (
                        continuity_state == "recycled"
                        or previous_logical_surface_id is not None
                        or continuity_state in _INVALIDATING_CONTINUITY_STATES
                    ):
                        surface_changed = True
                        self._surface_invalidations += 1
                        invalidated_reasons.append(
                            continuity_state
                            if continuity_state in _INVALIDATING_CONTINUITY_STATES
                            else "surface_identity_changed"
                        )
                        if previous_logical_surface_id is not None:
                            self._evict_logical_surface_locked(previous_logical_surface_id)
                        self._evict_logical_surface_locked(logical_surface_id)

                    self._register_surface_mapping_locked(sid, logical_surface_id)
                else:
                    logical_surface_id = self._surface_to_logical.get(sid, sid)
                    continuity_state = "error"
                    self._register_surface_mapping_locked(sid, logical_surface_id)
            else:
                logical_surface_id = self._surface_to_logical.get(sid, sid)
                self._register_surface_mapping_locked(sid, logical_surface_id)

            if tile_record is not None:
                rec = _coerce_tile_record(tile_record)
                tile_cache_key = compute_tile_key(rec)
                digest_key = (logical_surface_id, rec.tile_id)
                last_digest = self._last_tile_digest.get(digest_key)
                if last_digest is not None and last_digest != rec.digest:
                    self._dirty_cache.invalidate_tiles(
                        [rec.tile_id],
                        surface_id=rec.surface_id,
                        reason="dirty_region_changed",
                    )
                    dirty_region_changed = True
                    self._dirty_region_invalidations += 1
                    invalidated_reasons.append("dirty_region_changed")
                self._last_tile_digest[digest_key] = rec.digest

                tile_lookup = self._dirty_cache.get(rec, seat_id=seat)
                tile_hit = bool(tile_lookup.get("ok") and tile_lookup.get("hit"))
                tile_cross_seat = bool(tile_lookup.get("cross_seat_reuse"))

            if surface_changed or dirty_region_changed:
                self._refreshes += 1
                inv_reason = ",".join(invalidated_reasons)
                return CrossSeatRouteDecision(
                    action=ACTION_INVALIDATE_AND_REFRESH,
                    reason=inv_reason,
                    logical_surface_id=logical_surface_id,
                    previous_logical_surface_id=previous_logical_surface_id,
                    surface_id=sid,
                    continuity_state=continuity_state,
                    cross_seat_match=cross_seat_match,
                    seat_id=seat,
                    query_key=qkey,
                    tile_cache_key=tile_cache_key,
                    invalidated_reason=inv_reason,
                )

            resolved = self._resolved_entries.get((logical_surface_id, qkey))
            version_matches = resolved is not None and resolved[1] == fver
            if version_matches and (tile_record is None or tile_hit):
                assert resolved is not None
                populator_seat_id = resolved[0]
                is_cross_seat = (
                    cross_seat_match
                    or populator_seat_id != seat
                    or tile_cross_seat
                )
                self._reuses += 1
                if is_cross_seat:
                    self._cross_seat_reuses += 1
                return CrossSeatRouteDecision(
                    action=ACTION_REUSE,
                    reason="cross_seat_reuse" if is_cross_seat else "same_seat_reuse",
                    logical_surface_id=logical_surface_id,
                    previous_logical_surface_id=previous_logical_surface_id,
                    surface_id=sid,
                    continuity_state=continuity_state,
                    cross_seat_match=is_cross_seat,
                    seat_id=seat,
                    query_key=qkey,
                    tile_cache_key=tile_cache_key,
                    invalidated_reason=None,
                )

            self._refreshes += 1
            if resolved is None:
                miss_reason = "cache_miss"
            elif resolved[1] != fver:
                miss_reason = "frame_version_changed"
            else:
                miss_reason = "tile_cache_miss"

            return CrossSeatRouteDecision(
                action=ACTION_REFRESH,
                reason=miss_reason,
                logical_surface_id=logical_surface_id,
                previous_logical_surface_id=previous_logical_surface_id,
                surface_id=sid,
                continuity_state=continuity_state,
                cross_seat_match=cross_seat_match,
                seat_id=seat,
                query_key=qkey,
                tile_cache_key=tile_cache_key,
                invalidated_reason=None,
            )

    def record_resolved(
        self,
        *,
        seat_id: str,
        surface_id: str,
        query_key: str,
        logical_surface_id: str | None = None,
        tile_record: TileRegionRecord | Mapping[str, Any] | None = None,
        payload: Any = None,
        frame_version: int = 0,
    ) -> None:
        """Record a freshly resolved grounding entry and optional tile payload."""
        seat = _validate_non_empty_str("seat_id", seat_id)
        sid = _validate_non_empty_str("surface_id", surface_id)
        qkey = _validate_non_empty_str("query_key", query_key)
        fver = _validate_non_negative_int("frame_version", frame_version)

        with self._lock:
            lsid = (
                _validate_non_empty_str("logical_surface_id", logical_surface_id)
                if logical_surface_id is not None
                else self._surface_to_logical.get(sid, sid)
            )
            self._register_surface_mapping_locked(sid, lsid)
            self._resolved_entries[(lsid, qkey)] = (seat, fver)

            if tile_record is not None:
                rec = _coerce_tile_record(tile_record)
                self._last_tile_digest[(lsid, rec.tile_id)] = rec.digest
                self._dirty_cache.put(rec, payload, seat_id=seat)

    def invalidate_surface(
        self, surface_id: str, *, reason: str = "surface_reset"
    ) -> int:
        """Invalidate routing and tile state associated with ``surface_id``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        with self._lock:
            targets: set[str] = {sid}
            mapped = self._surface_to_logical.pop(sid, None)
            if mapped is not None:
                targets.add(mapped)
                raw_set = self._logical_to_raw.get(mapped)
                if raw_set is not None:
                    raw_set.discard(sid)
                    if not raw_set:
                        self._logical_to_raw.pop(mapped, None)

            removed = 0
            for target in targets:
                removed += self._evict_logical_surface_locked(target)

            # Clear any matching tile entries in dirty_cache.
            tile_ids_to_drop = [
                tid
                for (lsid, tid) in list(self._last_tile_digest.keys())
                if lsid in targets
            ]
            if tile_ids_to_drop:
                self._dirty_cache.invalidate_tiles(
                    tile_ids_to_drop, surface_id=sid, reason=reason
                )

            if removed > 0 or mapped is not None:
                self._surface_invalidations += 1
            return removed

    def invalidate_region(
        self,
        surface_id: str,
        tile_ids: Iterable[str],
        *,
        reason: str = "dirty",
    ) -> int:
        """Invalidate cached tile digests and dirty-cache entries for ``tile_ids``."""
        sid = _validate_non_empty_str("surface_id", surface_id)
        target_tiles = [t for t in tile_ids if isinstance(t, str) and t.strip()]
        if not target_tiles:
            return 0
        with self._lock:
            lsid = self._surface_to_logical.get(sid, sid)
            removed = 0
            for tid in target_tiles:
                if self._last_tile_digest.pop((lsid, tid), None) is not None:
                    removed += 1
                if self._last_tile_digest.pop((sid, tid), None) is not None:
                    removed += 1
                if self._resolved_entries.pop((lsid, tid), None) is not None:
                    removed += 1
                if lsid != sid and self._resolved_entries.pop((sid, tid), None) is not None:
                    removed += 1
            res = self._dirty_cache.invalidate_tiles(
                target_tiles, surface_id=sid, reason=reason
            )
            inv_count = int(res.get("invalidated_count", 0))
            total = max(removed, inv_count)
            if total > 0:
                self._dirty_region_invalidations += 1
            return total

    def snapshot_telemetry(self) -> CrossSeatRouterTelemetry:
        """Return a thread-safe telemetry snapshot."""
        with self._lock:
            return CrossSeatRouterTelemetry(
                routes=self._routes,
                reuses=self._reuses,
                cross_seat_reuses=self._cross_seat_reuses,
                refreshes=self._refreshes,
                surface_invalidations=self._surface_invalidations,
                dirty_region_invalidations=self._dirty_region_invalidations,
                active_logical_surfaces=len(self._active_logical_surfaces),
            )
