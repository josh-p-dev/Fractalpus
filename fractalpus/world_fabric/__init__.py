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
from fractalpus.world_fabric.native_uia_cache_bridge import (
    DEFAULT_TTL_MS,
    evaluate_uia_cache,
    evaluate_uia_cache_stdlib,
    find_uia_cache_binary,
)

__all__ = [
    "DEFAULT_TTL_MS",
    "VALID_SOURCES",
    "CachedBoxEntry",
    "DirtyTileIndex",
    "FrameDiffResult",
    "GroundingBox",
    "InvalidationResult",
    "evaluate_uia_cache",
    "evaluate_uia_cache_stdlib",
    "find_uia_cache_binary",
]
