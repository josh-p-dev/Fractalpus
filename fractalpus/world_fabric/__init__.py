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

__all__ = [
    "VALID_SOURCES",
    "CachedBoxEntry",
    "DirtyTileIndex",
    "FrameDiffResult",
    "GroundingBox",
    "InvalidationResult",
    "canonicalize_hwnd_bounds",
    "canonicalize_hwnd_bounds_stdlib",
    "canonicalize_surface_id",
    "canonicalize_surface_id_json",
    "find_hwnd_bounds_binary",
    "surface_id_s0_health",
]
