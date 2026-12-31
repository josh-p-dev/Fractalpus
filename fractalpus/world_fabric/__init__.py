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

__all__ = [
    "VALID_SOURCES",
    "CachedBoxEntry",
    "DirtyTileIndex",
    "FrameDiffResult",
    "GroundingBox",
    "InvalidationResult",
    "canonicalize_hwnd_bounds",
    "canonicalize_hwnd_bounds_stdlib",
    "find_hwnd_bounds_binary",
]
