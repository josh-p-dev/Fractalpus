"""World Fabric — spatial caching and incremental perception primitives."""

from __future__ import annotations

from fractalpus.world_fabric.dirty_tile_index import (
    VALID_SOURCES,
    CachedBoxEntry,
    DirtyTileIndex,
    FrameDiffResult,
    GroundingBox,
    InvalidationResult,
)
from fractalpus.world_fabric.native_hwnd_bounds_bridge import (
    canonicalize_hwnd_bounds,
    canonicalize_hwnd_bounds_stdlib,
    find_hwnd_bounds_binary,
)
from fractalpus.world_fabric.native_surface_id_bridge import (
    canonicalize as canonicalize_surface_id,
)
from fractalpus.world_fabric.native_surface_id_bridge import (
    canonicalize_json as canonicalize_surface_id_json,
)
from fractalpus.world_fabric.native_surface_id_bridge import (
    health as surface_id_s0_health,
)
from fractalpus.world_fabric.native_uia_cache_bridge import (
    DEFAULT_TTL_MS,
    evaluate_uia_cache,
    evaluate_uia_cache_stdlib,
    find_uia_cache_binary,
)
from fractalpus.world_fabric.shared_grounding_cache import (
    GroundingLookupResult,
    SharedGroundingCache,
    SharedGroundingSnapshot,
)

__all__ = [
    "DEFAULT_TTL_MS",
    "VALID_SOURCES",
    "CachedBoxEntry",
    "DirtyTileIndex",
    "FrameDiffResult",
    "GroundingBox",
    "GroundingLookupResult",
    "InvalidationResult",
    "SharedGroundingCache",
    "SharedGroundingSnapshot",
    "canonicalize_hwnd_bounds",
    "canonicalize_hwnd_bounds_stdlib",
    "canonicalize_surface_id",
    "canonicalize_surface_id_json",
    "evaluate_uia_cache",
    "evaluate_uia_cache_stdlib",
    "find_hwnd_bounds_binary",
    "find_uia_cache_binary",
    "surface_id_s0_health",
]
