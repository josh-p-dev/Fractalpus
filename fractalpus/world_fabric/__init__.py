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

__all__ = [
    "VALID_SOURCES",
    "CachedBoxEntry",
    "DirtyTileIndex",
    "FrameDiffResult",
    "GroundingBox",
    "InvalidationResult",
]
