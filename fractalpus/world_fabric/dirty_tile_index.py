"""Dirty-tile frame diffing and UIA/SoM/Jev-box spatial cache index.

Pure Python 3.10+ stdlib implementation that partitions raw 8-bit frame
buffers into deterministic BLAKE2b-hashed tiles and maintains a thread-safe
inverted spatial index mapping grid tiles to cached grounding boxes.
"""

from __future__ import annotations

import hashlib
import math
import threading
import zlib
from dataclasses import dataclass, field
from typing import Any

from fractalpus.world_fabric.frame_delta_telemetry import (
    FrameDeltaTelemetryCollector,
    FrameDeltaTelemetrySummary,
)
from fractalpus.world_fabric.native_dirty_hash_bridge import compute_dirty_hash_delta
from fractalpus.world_fabric.native_hwnd_bounds_bridge import canonicalize_hwnd_bounds
from fractalpus.world_fabric.native_tile_cohere_bridge import check_tile_coherence
from fractalpus.world_fabric.native_tile_coherence_bridge import (
    evaluate_tile_coherence,
)

VALID_SOURCES: frozenset[str] = frozenset({"uia", "som", "jev"})


def _validate_confidence(confidence: float) -> float:
    if isinstance(confidence, bool):
        raise TypeError(f"confidence must be a finite float in [0.0, 1.0], got {confidence!r}")
    numeric = float(confidence)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        raise ValueError(
            f"confidence must be a finite float in [0.0, 1.0], got {confidence!r}"
        )
    return numeric


def _validate_positive_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _validate_bbox(bbox: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    if not isinstance(bbox, tuple) or len(bbox) != 4:
        raise ValueError(f"bbox must be a 4-tuple (x, y, w, h), got {bbox!r}")
    x, y, w, h = bbox
    for coord_name, coord_val in (("x", x), ("y", y), ("w", w), ("h", h)):
        if isinstance(coord_val, bool) or not isinstance(coord_val, int):
            raise TypeError(f"bbox.{coord_name} must be an int, got {coord_val!r}")
    if x < 0 or y < 0:
        raise ValueError(
            f"bbox coordinates must be non-negative, got x={x}, y={y}"
        )
    if w <= 0 or h <= 0:
        raise ValueError(f"bbox width and height must be positive, got w={w}, h={h}")
    return (x, y, w, h)


def _validate_source(source: str) -> str:
    if source not in VALID_SOURCES:
        raise ValueError(
            f"source must be one of {sorted(VALID_SOURCES)}, got {source!r}"
        )
    return source


def _rects_intersect(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> bool:
    """Return True iff rectangles strictly overlap (edge-touching is False)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def _tiles_for_rect(
    x: int,
    y: int,
    w: int,
    h: int,
    tile_size: int,
) -> set[tuple[int, int]]:
    col_start = x // tile_size
    col_end = (x + w - 1) // tile_size
    row_start = y // tile_size
    row_end = (y + h - 1) // tile_size
    return {
        (col, row)
        for row in range(row_start, row_end + 1)
        for col in range(col_start, col_end + 1)
    }


def _hash_frame_tiles(
    frame_bytes: bytes,
    width: int,
    height: int,
    channels: int,
    tile_size: int,
) -> dict[tuple[int, int], str]:
    row_stride = width * channels
    cols = (width + tile_size - 1) // tile_size
    rows = (height + tile_size - 1) // tile_size
    digests: dict[tuple[int, int], str] = {}
    view = memoryview(frame_bytes)

    for tile_row in range(rows):
        y0 = tile_row * tile_size
        y1 = min(y0 + tile_size, height)
        for tile_col in range(cols):
            x0 = tile_col * tile_size
            x1 = min(x0 + tile_size, width)
            byte_x0 = x0 * channels
            byte_x1 = x1 * channels
            hasher = hashlib.blake2b(digest_size=16)
            for y in range(y0, y1):
                offset = y * row_stride
                hasher.update(view[offset + byte_x0 : offset + byte_x1])
            digests[(tile_col, tile_row)] = hasher.hexdigest()

    return digests


@dataclass(frozen=True)
class GroundingBox:
    """Cached spatial grounding box produced by UIA, SoM, or Jev."""

    box_id: str
    bbox: tuple[int, int, int, int]
    source: str = "uia"
    label: str = ""
    confidence: float = 1.0
    frame_version: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.box_id, str) or not self.box_id.strip():
            raise ValueError(f"box_id must be a non-empty string, got {self.box_id!r}")
        _validate_bbox(self.bbox)
        _validate_source(self.source)
        _validate_confidence(self.confidence)
        if (
            isinstance(self.frame_version, bool)
            or not isinstance(self.frame_version, int)
            or self.frame_version < 0
        ):
            raise ValueError(
                f"frame_version must be a non-negative int, got {self.frame_version!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this box."""
        return {
            "box_id": self.box_id,
            "bbox": list(self.bbox),
            "source": self.source,
            "label": self.label,
            "confidence": self.confidence,
            "frame_version": self.frame_version,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CachedBoxEntry(GroundingBox):
    """Cached grounding box entry stored in ``DirtyTileIndex``."""


@dataclass(frozen=True)
class FrameDiffResult:
    """Result of ingesting a raw frame buffer into ``DirtyTileIndex``."""

    frame_id: str
    frame_version: int
    width: int
    height: int
    tile_size: int
    total_tiles: int
    dirty_tiles: tuple[tuple[int, int], ...]
    clean_tiles_count: int
    invalidated_box_ids: tuple[str, ...]
    preserved_box_count: int


@dataclass(frozen=True)
class InvalidationResult:
    """Result of explicitly invalidating a rectangular region."""

    region: tuple[int, int, int, int]
    reason: str
    touched_tiles: tuple[tuple[int, int], ...]
    invalidated_box_ids: tuple[str, ...]
    remaining_box_count: int


@dataclass(frozen=True)
class TileDeltaPayload:
    """Compressed raw payload for a single changed frame tile."""

    tile_col: int
    tile_row: int
    digest: str
    compressed_bytes: bytes
    raw_size: int


@dataclass(frozen=True)
class FrameDelta:
    """Delta containing only changed tiles for O(changed-tiles) transport and replay."""

    frame_version: int
    width: int
    height: int
    channels: int
    tile_size: int
    total_tiles: int
    changed_tiles: tuple[TileDeltaPayload, ...]

    @property
    def compressed_size(self) -> int:
        """Total compressed payload bytes across all changed tiles."""
        return sum(tile.compressed_bytes.__len__() for tile in self.changed_tiles)

    @property
    def raw_changed_size(self) -> int:
        """Total uncompressed bytes across all changed tiles."""
        return sum(tile.raw_size for tile in self.changed_tiles)


def _extract_tile_bytes(
    frame_view: memoryview,
    width: int,
    height: int,
    channels: int,
    tile_size: int,
    tile_col: int,
    tile_row: int,
) -> bytes:
    row_stride = width * channels
    y0 = tile_row * tile_size
    y1 = min(y0 + tile_size, height)
    x0 = tile_col * tile_size
    x1 = min(x0 + tile_size, width)
    byte_x0 = x0 * channels
    byte_x1 = x1 * channels
    chunks = bytearray()
    for y in range(y0, y1):
        offset = y * row_stride
        chunks.extend(frame_view[offset + byte_x0 : offset + byte_x1])
    return bytes(chunks)


def _write_tile_bytes(
    target: bytearray,
    width: int,
    height: int,
    channels: int,
    tile_size: int,
    tile_col: int,
    tile_row: int,
    tile_raw: bytes,
) -> None:
    row_stride = width * channels
    y0 = tile_row * tile_size
    y1 = min(y0 + tile_size, height)
    x0 = tile_col * tile_size
    x1 = min(x0 + tile_size, width)
    tile_row_bytes = (x1 - x0) * channels
    byte_x0 = x0 * channels
    src_offset = 0
    for y in range(y0, y1):
        dst_offset = y * row_stride + byte_x0
        target[dst_offset : dst_offset + tile_row_bytes] = tile_raw[
            src_offset : src_offset + tile_row_bytes
        ]
        src_offset += tile_row_bytes


class DirtyTileIndex:
    """Thread-safe spatial tile inverted index for grounding box caching."""

    def __init__(
        self,
        tile_size: int = 64,
        *,
        telemetry: FrameDeltaTelemetryCollector | None = None,
        seat_id: str = "default",
        stream_id: str = "default",
    ) -> None:
        self._tile_size = _validate_positive_int("tile_size", tile_size)
        self._telemetry = (
            telemetry if telemetry is not None else FrameDeltaTelemetryCollector()
        )
        self._seat_id = seat_id
        self._stream_id = stream_id
        self._lock = threading.RLock()

        self._tile_to_boxes: dict[tuple[int, int], set[str]] = {}
        self._box_to_tiles: dict[str, set[tuple[int, int]]] = {}
        self._boxes: dict[str, CachedBoxEntry] = {}

        self._tile_digests: dict[tuple[int, int], str] = {}
        self._frame_dims: tuple[int, int, int] | None = None
        self._last_frame_digest: str | None = None

        self._frame_version = 0
        self._frames_processed = 0
        self._duplicate_frames_skipped = 0
        self._dirty_tiles_total = 0
        self._clean_tiles_preserved = 0
        self._boxes_invalidated = 0
        self._cache_hits = 0
        self._cache_misses = 0

    @property
    def tile_size(self) -> int:
        return self._tile_size

    @property
    def frame_version(self) -> int:
        """Return the current monotonic frame version under lock."""
        with self._lock:
            return self._frame_version

    @property
    def telemetry_collector(self) -> FrameDeltaTelemetryCollector:
        """Return the attached ``FrameDeltaTelemetryCollector`` instance."""
        return self._telemetry

    def telemetry_summary(self) -> FrameDeltaTelemetrySummary:
        """Return the current telemetry summary for this index's ``(seat_id, stream_id)``."""
        return self._telemetry.summary(seat_id=self._seat_id, stream_id=self._stream_id)

    def telemetry_receipt(self) -> dict[str, Any]:
        """Return a JSON-serializable telemetry receipt including summary and bursts."""
        summary = self.telemetry_summary()
        bursts = self._telemetry.burst_receipts(
            seat_id=self._seat_id, stream_id=self._stream_id
        )
        return {
            "seat_id": self._seat_id,
            "stream_id": self._stream_id,
            "summary": summary.to_dict(),
            "burst_receipts": [receipt.to_dict() for receipt in bursts],
        }

    def _remove_box_locked(self, box_id: str) -> None:
        self._boxes.pop(box_id, None)
        tiles = self._box_to_tiles.pop(box_id, None)
        if not tiles:
            return
        for tile in tiles:
            bucket = self._tile_to_boxes.get(tile)
            if bucket is not None:
                bucket.discard(box_id)
                if not bucket:
                    del self._tile_to_boxes[tile]

    def update_frame(
        self,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
        frame_id: str | None = None,
        frame_version: int | None = None,
    ) -> FrameDiffResult:
        """Hash a raw frame buffer by tile and invalidate only dirty-tile boxes."""
        width = _validate_positive_int("width", width)
        height = _validate_positive_int("height", height)
        channels = _validate_positive_int("channels", channels)
        if frame_version is not None and (
            isinstance(frame_version, bool)
            or not isinstance(frame_version, int)
            or frame_version <= 0
        ):
            raise ValueError(
                f"frame_version must be a positive integer, got {frame_version!r}"
            )
        if not isinstance(frame_bytes, (bytes, bytearray)):
            raise TypeError(
                f"frame_bytes must be bytes or bytearray, got {type(frame_bytes).__name__}"
            )
        expected_len = width * height * channels
        if len(frame_bytes) != expected_len:
            raise ValueError(
                f"frame_bytes length mismatch: expected {expected_len} "
                f"({width}*{height}*{channels}), got {len(frame_bytes)}"
            )

        raw = bytes(frame_bytes)
        frame_digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
        new_dims = (width, height, channels)
        started_at = self._telemetry.clock()

        with self._lock:
            if frame_version is not None:
                if frame_version <= self._frame_version:
                    raise ValueError(
                        f"stale frame_version regression: got {frame_version}, "
                        f"current is {self._frame_version}"
                    )
                self._frame_version = frame_version
            else:
                self._frame_version += 1
            self._frames_processed += 1
            version = self._frame_version
            resolved_frame_id = frame_id if frame_id is not None else f"frame-{version}"

            if self._frame_dims == new_dims and self._last_frame_digest == frame_digest:
                self._duplicate_frames_skipped += 1
                total_tiles = len(self._tile_digests)
                self._clean_tiles_preserved += total_tiles
                preserved_count = len(self._boxes)
                result = FrameDiffResult(
                    frame_id=resolved_frame_id,
                    frame_version=version,
                    width=width,
                    height=height,
                    tile_size=self._tile_size,
                    total_tiles=total_tiles,
                    dirty_tiles=(),
                    clean_tiles_count=total_tiles,
                    invalidated_box_ids=(),
                    preserved_box_count=preserved_count,
                )
                latency_ms = max(0.0, (self._telemetry.clock() - started_at) * 1000.0)
                self._telemetry.record_frame_diff(
                    seat_id=self._seat_id,
                    stream_id=self._stream_id,
                    frame_version=version,
                    raw_frame_bytes=len(raw),
                    dirty_tiles=0,
                    total_tiles=total_tiles,
                    invalidated_box_count=0,
                    preserved_box_count=preserved_count,
                    invalidation_latency_ms=latency_ms,
                    reason="duplicate_frame",
                )
                return result

            new_digests = _hash_frame_tiles(raw, width, height, channels, self._tile_size)

            if self._frame_dims != new_dims:
                dirty_list = sorted(new_digests.keys())
            else:
                dirty_list = sorted(
                    tile
                    for tile, digest in new_digests.items()
                    if self._tile_digests.get(tile) != digest
                )

            invalidated: set[str] = set()
            for tile in dirty_list:
                bucket = self._tile_to_boxes.get(tile)
                if bucket:
                    invalidated.update(bucket)

            for box_id in invalidated:
                self._remove_box_locked(box_id)

            self._tile_digests = new_digests
            self._frame_dims = new_dims
            self._last_frame_digest = frame_digest

            total_tiles = len(new_digests)
            dirty_count = len(dirty_list)
            clean_count = total_tiles - dirty_count
            self._dirty_tiles_total += dirty_count
            self._clean_tiles_preserved += clean_count
            self._boxes_invalidated += len(invalidated)
            preserved_count = len(self._boxes)

            result = FrameDiffResult(
                frame_id=resolved_frame_id,
                frame_version=version,
                width=width,
                height=height,
                tile_size=self._tile_size,
                total_tiles=total_tiles,
                dirty_tiles=tuple(dirty_list),
                clean_tiles_count=clean_count,
                invalidated_box_ids=tuple(sorted(invalidated)),
                preserved_box_count=preserved_count,
            )
            latency_ms = max(0.0, (self._telemetry.clock() - started_at) * 1000.0)
            self._telemetry.record_frame_diff(
                seat_id=self._seat_id,
                stream_id=self._stream_id,
                frame_version=version,
                raw_frame_bytes=len(raw),
                dirty_tiles=dirty_count,
                total_tiles=total_tiles,
                invalidated_box_count=len(invalidated),
                preserved_box_count=preserved_count,
                invalidation_latency_ms=latency_ms,
                reason="frame_diff",
            )
            return result

    def register_box(
        self,
        box_id: str,
        bbox: tuple[int, int, int, int],
        *,
        source: str = "uia",
        label: str = "",
        confidence: float = 1.0,
        metadata: dict[str, Any] | None = None,
    ) -> CachedBoxEntry:
        """Insert or replace a grounding box in the spatial tile index."""
        if not isinstance(box_id, str) or not box_id.strip():
            raise ValueError(f"box_id must be a non-empty string, got {box_id!r}")
        validated_bbox = _validate_bbox(bbox)
        validated_source = _validate_source(source)
        validated_confidence = _validate_confidence(confidence)
        x, y, w, h = validated_bbox
        tiles = _tiles_for_rect(x, y, w, h, self._tile_size)

        with self._lock:
            if box_id in self._boxes:
                self._remove_box_locked(box_id)

            entry = CachedBoxEntry(
                box_id=box_id,
                bbox=validated_bbox,
                source=validated_source,
                label=label,
                confidence=validated_confidence,
                frame_version=self._frame_version,
                metadata=dict(metadata) if metadata is not None else {},
            )
            self._boxes[box_id] = entry
            self._box_to_tiles[box_id] = tiles
            for tile in tiles:
                self._tile_to_boxes.setdefault(tile, set()).add(box_id)
            return entry

    put_box = register_box

    def query_box(
        self,
        box_id: str | None = None,
        *,
        region: tuple[int, int, int, int] | None = None,
        point: tuple[int, int] | None = None,
        source: str | None = None,
    ) -> list[CachedBoxEntry] | CachedBoxEntry | None:
        """Query cached boxes by id, point, region, or optional source filter."""
        if source is not None:
            _validate_source(source)

        with self._lock:
            if box_id is not None:
                entry = self._boxes.get(box_id)
                if entry is not None and source is not None and entry.source != source:
                    entry = None
                if entry is not None:
                    self._cache_hits += 1
                else:
                    self._cache_misses += 1
                return entry

            if point is not None:
                if not isinstance(point, tuple) or len(point) != 2:
                    raise ValueError(f"point must be a 2-tuple (x, y), got {point!r}")
                px, py = point
                if (
                    isinstance(px, bool)
                    or not isinstance(px, int)
                    or isinstance(py, bool)
                    or not isinstance(py, int)
                ):
                    raise ValueError(f"point coordinates must be ints, got {point!r}")
                if px < 0 or py < 0:
                    raise ValueError(
                        f"point coordinates must be non-negative, got {point!r}"
                    )
                tile = (px // self._tile_size, py // self._tile_size)
                candidates = self._tile_to_boxes.get(tile, set())
                results: list[CachedBoxEntry] = []
                for cid in candidates:
                    entry = self._boxes[cid]
                    if source is not None and entry.source != source:
                        continue
                    bx, by, bw, bh = entry.bbox
                    if bx <= px < bx + bw and by <= py < by + bh:
                        results.append(entry)
                results.sort(key=lambda item: item.box_id)
                if results:
                    self._cache_hits += 1
                else:
                    self._cache_misses += 1
                return results

            if region is not None:
                validated_region = _validate_bbox(region)
                rx, ry, rw, rh = validated_region
                tiles = _tiles_for_rect(rx, ry, rw, rh, self._tile_size)
                candidate_ids: set[str] = set()
                for tile in tiles:
                    bucket = self._tile_to_boxes.get(tile)
                    if bucket:
                        candidate_ids.update(bucket)
                results = []
                for cid in candidate_ids:
                    entry = self._boxes[cid]
                    if source is not None and entry.source != source:
                        continue
                    if _rects_intersect(validated_region, entry.bbox):
                        results.append(entry)
                results.sort(key=lambda item: item.box_id)
                if results:
                    self._cache_hits += 1
                else:
                    self._cache_misses += 1
                return results

            results = [
                entry
                for entry in self._boxes.values()
                if source is None or entry.source == source
            ]
            results.sort(key=lambda item: item.box_id)
            if results:
                self._cache_hits += 1
            else:
                self._cache_misses += 1
            return results

    def invalidate_region(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        *,
        reason: str = "region_mutation",
    ) -> InvalidationResult:
        """Invalidate only boxes that strictly intersect the given rectangle."""
        region = _validate_bbox((x, y, width, height))
        tiles = _tiles_for_rect(x, y, width, height, self._tile_size)
        started_at = self._telemetry.clock()

        with self._lock:
            candidate_ids: set[str] = set()
            for tile in tiles:
                bucket = self._tile_to_boxes.get(tile)
                if bucket:
                    candidate_ids.update(bucket)

            invalidated: list[str] = []
            for cid in candidate_ids:
                entry = self._boxes[cid]
                if _rects_intersect(region, entry.bbox):
                    invalidated.append(cid)

            invalidated.sort()
            for cid in invalidated:
                self._remove_box_locked(cid)
            self._boxes_invalidated += len(invalidated)
            remaining = len(self._boxes)
            total_tiles = len(self._tile_digests)
            latency_ms = max(0.0, (self._telemetry.clock() - started_at) * 1000.0)
            self._telemetry.record_invalidation(
                seat_id=self._seat_id,
                stream_id=self._stream_id,
                frame_version=self._frame_version,
                dirty_tiles=len(tiles),
                total_tiles=total_tiles,
                invalidated_box_count=len(invalidated),
                preserved_box_count=remaining,
                invalidation_latency_ms=latency_ms,
                reason=reason,
            )

            return InvalidationResult(
                region=region,
                reason=reason,
                touched_tiles=tuple(sorted(tiles)),
                invalidated_box_ids=tuple(invalidated),
                remaining_box_count=remaining,
            )

    def export_delta(
        self,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
        dirty_tiles: tuple[tuple[int, int], ...] | None = None,
        compression_level: int = 6,
    ) -> FrameDelta:
        """Compress only changed tiles into a ``FrameDelta`` without touching clean tiles."""
        width = _validate_positive_int("width", width)
        height = _validate_positive_int("height", height)
        channels = _validate_positive_int("channels", channels)
        if not isinstance(frame_bytes, (bytes, bytearray)):
            raise TypeError(
                f"frame_bytes must be bytes or bytearray, got {type(frame_bytes).__name__}"
            )
        expected_len = width * height * channels
        if len(frame_bytes) != expected_len:
            raise ValueError(
                f"frame_bytes length mismatch: expected {expected_len} "
                f"({width}*{height}*{channels}), got {len(frame_bytes)}"
            )

        cols = (width + self._tile_size - 1) // self._tile_size
        rows = (height + self._tile_size - 1) // self._tile_size
        total_tiles = cols * rows
        view = memoryview(frame_bytes)
        started_at = self._telemetry.clock()

        with self._lock:
            version = self._frame_version
            new_dims = (width, height, channels)
            if dirty_tiles is not None:
                target_tiles = list(dirty_tiles)
                digests: dict[tuple[int, int], str] = {}
                for col, row in target_tiles:
                    if (
                        isinstance(col, bool)
                        or not isinstance(col, int)
                        or isinstance(row, bool)
                        or not isinstance(row, int)
                        or col < 0
                        or row < 0
                        or col >= cols
                        or row >= rows
                    ):
                        raise ValueError(
                            f"dirty tile ({col!r}, {row!r}) out of bounds for grid ({cols}, {rows})"
                        )
                    raw_tile = _extract_tile_bytes(
                        view, width, height, channels, self._tile_size, col, row
                    )
                    digests[(col, row)] = hashlib.blake2b(
                        raw_tile, digest_size=16
                    ).hexdigest()
            else:
                if self._frame_dims == new_dims and self._last_frame_digest is not None:
                    frame_digest = hashlib.blake2b(view, digest_size=16).hexdigest()
                    if frame_digest == self._last_frame_digest:
                        delta = FrameDelta(
                            frame_version=self._frame_version,
                            width=width,
                            height=height,
                            channels=channels,
                            tile_size=self._tile_size,
                            total_tiles=total_tiles,
                            changed_tiles=(),
                        )
                        latency_ms = max(
                            0.0, (self._telemetry.clock() - started_at) * 1000.0
                        )
                        self._telemetry.record_delta_encode(
                            seat_id=self._seat_id,
                            stream_id=self._stream_id,
                            frame_version=self._frame_version,
                            raw_frame_bytes=expected_len,
                            raw_changed_tile_bytes=0,
                            compressed_delta_bytes=0,
                            dirty_tiles=0,
                            total_tiles=total_tiles,
                            invalidation_latency_ms=latency_ms,
                            reason="delta_encode_empty",
                        )
                        return delta
                digests = _hash_frame_tiles(
                    bytes(frame_bytes), width, height, channels, self._tile_size
                )
                if self._frame_dims != new_dims:
                    target_tiles = sorted(digests.keys())
                else:
                    target_tiles = sorted(
                        tile
                        for tile, digest in digests.items()
                        if self._tile_digests.get(tile) != digest
                    )

        payloads: list[TileDeltaPayload] = []
        for col, row in target_tiles:
            raw_tile = _extract_tile_bytes(
                view, width, height, channels, self._tile_size, col, row
            )
            payloads.append(
                TileDeltaPayload(
                    tile_col=col,
                    tile_row=row,
                    digest=digests[(col, row)],
                    compressed_bytes=zlib.compress(raw_tile, level=compression_level),
                    raw_size=len(raw_tile),
                )
            )

        delta = FrameDelta(
            frame_version=version,
            width=width,
            height=height,
            channels=channels,
            tile_size=self._tile_size,
            total_tiles=total_tiles,
            changed_tiles=tuple(payloads),
        )
        latency_ms = max(0.0, (self._telemetry.clock() - started_at) * 1000.0)
        self._telemetry.record_delta_encode(
            seat_id=self._seat_id,
            stream_id=self._stream_id,
            frame_version=version,
            raw_frame_bytes=expected_len,
            raw_changed_tile_bytes=delta.raw_changed_size,
            compressed_delta_bytes=delta.compressed_size,
            dirty_tiles=len(delta.changed_tiles),
            total_tiles=total_tiles,
            invalidation_latency_ms=latency_ms,
            reason="delta_encode",
        )
        return delta

    compute_delta = export_delta

    def apply_delta(
        self,
        base_buffer: bytes | bytearray,
        delta: FrameDelta,
    ) -> bytes:
        """Apply only the changed tiles from ``delta`` onto ``base_buffer``."""
        _validate_positive_int("delta.width", delta.width)
        _validate_positive_int("delta.height", delta.height)
        _validate_positive_int("delta.channels", delta.channels)
        _validate_positive_int("delta.tile_size", delta.tile_size)
        if (
            isinstance(delta.frame_version, bool)
            or not isinstance(delta.frame_version, int)
            or delta.frame_version < 0
        ):
            raise ValueError(
                f"delta.frame_version must be a non-negative int, got {delta.frame_version!r}"
            )
        expected_len = delta.width * delta.height * delta.channels
        if len(base_buffer) != expected_len:
            raise ValueError(
                f"base_buffer length mismatch: expected {expected_len}, got {len(base_buffer)}"
            )
        cols = (delta.width + delta.tile_size - 1) // delta.tile_size
        rows = (delta.height + delta.tile_size - 1) // delta.tile_size
        output = bytearray(base_buffer)
        for tile in delta.changed_tiles:
            if (
                isinstance(tile.tile_col, bool)
                or not isinstance(tile.tile_col, int)
                or isinstance(tile.tile_row, bool)
                or not isinstance(tile.tile_row, int)
                or tile.tile_col < 0
                or tile.tile_row < 0
                or tile.tile_col >= cols
                or tile.tile_row >= rows
            ):
                raise ValueError(
                    f"Tile ({tile.tile_col!r}, {tile.tile_row!r}) out of bounds for grid ({cols}, {rows})"
                )
            raw_tile = zlib.decompress(tile.compressed_bytes)
            if len(raw_tile) != tile.raw_size:
                raise ValueError(
                    f"Tile ({tile.tile_col}, {tile.tile_row}) size mismatch: "
                    f"expected {tile.raw_size}, got {len(raw_tile)}"
                )
            digest = hashlib.blake2b(raw_tile, digest_size=16).hexdigest()
            if digest != tile.digest:
                raise ValueError(
                    f"Tile ({tile.tile_col}, {tile.tile_row}) digest mismatch"
                )
            _write_tile_bytes(
                output,
                delta.width,
                delta.height,
                delta.channels,
                delta.tile_size,
                tile.tile_col,
                tile.tile_row,
                raw_tile,
            )
        return bytes(output)

    reconstruct_frame = apply_delta

    def check_tile_coherence(
        self,
        *,
        previous_epoch: int | None = None,
        prefer_blood: bool = True,
    ) -> dict[str, Any]:
        """Verify monotonic frame-version epoch and tile digest coherence via tile_cohere_s0."""
        with self._lock:
            current_epoch = self._frame_version
            resolved_prev = current_epoch if previous_epoch is None else previous_epoch
            tiles = [
                {
                    "tile_key": f"{col},{row}",
                    "tile_epoch": current_epoch,
                    "digest": digest,
                }
                for (col, row), digest in sorted(self._tile_digests.items())
            ]
        return check_tile_coherence(
            current_epoch,
            resolved_prev,
            tiles,
            prefer_blood=prefer_blood,
        )

    def validate_tile_coherence(
        self,
        tile_id: str,
        *,
        cache_gen: int,
        frame_gen: int,
        cache_epoch: int,
        frame_epoch: int,
        cache_hash: str,
        frame_hash: str,
        ttl_ms: int = 0,
        age_ms: int = 0,
        force_invalidate: bool = False,
    ) -> dict[str, Any]:
        """Validate cache coherence for a dirty tile via `tile_coherence_s0`."""
        return evaluate_tile_coherence(
            {
                "tile_id": tile_id,
                "cache_gen": cache_gen,
                "frame_gen": frame_gen,
                "cache_epoch": cache_epoch,
                "frame_epoch": frame_epoch,
                "cache_hash": cache_hash,
                "frame_hash": frame_hash,
                "ttl_ms": ttl_ms,
                "age_ms": age_ms,
                "force_invalidate": force_invalidate,
            }
        )

    def snapshot_stats(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of index telemetry counters."""
        with self._lock:
            return {
                "frames_processed": self._frames_processed,
                "duplicate_frames_skipped": self._duplicate_frames_skipped,
                "dirty_tiles_total": self._dirty_tiles_total,
                "clean_tiles_preserved": self._clean_tiles_preserved,
                "boxes_cached": len(self._boxes),
                "boxes_invalidated": self._boxes_invalidated,
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "frame_version": self._frame_version,
                "tile_size": self._tile_size,
            }

    def diff_tile_digests(
        self,
        previous: list[dict[str, Any]],
        current: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Compute a dirty-tile delta digest via the native S0 bridge (with Python fallback)."""
        return compute_dirty_hash_delta(previous, current)

def canonicalize_window_rect(rect: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize a raw HWND rectangle via ``hwnd_bounds_s0`` (read-only)."""
    return canonicalize_hwnd_bounds(rect)


@dataclass(frozen=True)
class SemanticTileLookupResult:
    """Result of resolving a tile perception request across concurrent seats."""

    seat_id: str
    tile_key: str
    frame_version: int
    decision: str
    cache_hit: bool
    cross_agent_reuse: bool
    hosted_jev_invoked: bool
    entry_id: str | None
    latency_ms: float
    cost_usd: float
    jev_receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this lookup result to a JSON-safe dictionary."""
        return {
            "seat_id": self.seat_id,
            "tile_key": self.tile_key,
            "frame_version": self.frame_version,
            "decision": self.decision,
            "cache_hit": self.cache_hit,
            "cross_agent_reuse": self.cross_agent_reuse,
            "hosted_jev_invoked": self.hosted_jev_invoked,
            "entry_id": self.entry_id,
            "latency_ms": self.latency_ms,
            "cost_usd": self.cost_usd,
            "jev_receipt": dict(self.jev_receipt) if self.jev_receipt is not None else None,
        }


class SemanticTileDedupPipeline:
    """Cross-seat semantic tile dedup pipeline with hosted ``jev-1.16.0`` receipt hooks.

    Composes ``DirtyTileIndex``, ``FreshnessBoundedGroundingCache``, and
    ``ReadShareLedger`` under a single ``threading.RLock`` with zero invented
    concurrency caps. All perception dedup is strictly read-only (Canon Law 1).
    """

    def __init__(
        self,
        *,
        tile_index: DirtyTileIndex | None = None,
        tile_size: int = 64,
        cold_latency_ms: float = 120.0,
        cold_cost_usd: float = 0.002,
        hit_latency_ms: float = 0.5,
        hit_cost_usd: float = 0.0,
    ) -> None:
        from fractalpus.world_fabric.freshness_decay import (
            FreshnessBoundedGroundingCache,
            FreshnessPolicy,
        )
        from fractalpus.world_fabric.read_share_metrics import ReadShareLedger

        self._lock = threading.RLock()
        self.tile_index = tile_index if tile_index is not None else DirtyTileIndex(tile_size=tile_size)
        self.freshness_policy = FreshnessPolicy()
        self.freshness_cache = FreshnessBoundedGroundingCache(policy=self.freshness_policy)
        self.ledger = ReadShareLedger()
        self._cold_latency_ms = float(cold_latency_ms)
        self._cold_cost_usd = float(cold_cost_usd)
        self._hit_latency_ms = float(hit_latency_ms)
        self._hit_cost_usd = float(hit_cost_usd)
        self._tile_entries: dict[str, int] = {}
        self._hosted_jev_calls = 0
        self._deduped_calls = 0
        self._jev_receipts: list[dict[str, Any]] = []

    def ingest_frame(
        self,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
        frame_id: str | None = None,
        frame_version: int | None = None,
    ) -> FrameDiffResult:
        """Update the dirty-tile index and invalidate freshness cache for dirty tiles."""
        with self._lock:
            diff = self.tile_index.update_frame(
                frame_bytes,
                width,
                height,
                channels=channels,
                frame_id=frame_id,
                frame_version=frame_version,
            )
            for col, row in diff.dirty_tiles:
                tile_key = f"{col},{row}"
                self.freshness_cache.invalidate(tile_key)
                self._tile_entries.pop(tile_key, None)
            return diff

    def resolve_tile(
        self,
        seat_id: str,
        tile_col: int,
        tile_row: int,
        *,
        label: str = "ui_tile",
        pixel_delta_magnitude: float = 0.0,
        focus_transitions: int = 0,
        input_mutations: int = 0,
        now_ts: float = 0.0,
        jev_fetcher: Any | None = None,
    ) -> SemanticTileLookupResult:
        """Resolve a semantic tile lookup for ``seat_id``, reusing fresh entries across seats."""
        from fractalpus.world_fabric.freshness_decay import (
            DECISION_HIT_FRESH,
            CachedGroundingEntry,
            FreshnessSignals,
            build_hosted_jev_receipt,
        )

        tile_key = f"{tile_col},{tile_row}"
        signals = FreshnessSignals(
            pixel_delta_magnitude=pixel_delta_magnitude,
            focus_transitions=focus_transitions,
            input_mutations=input_mutations,
        )

        with self._lock:
            current_version = self.tile_index.frame_version
            cached_version = self._tile_entries.get(tile_key)
            if cached_version is not None and cached_version <= current_version:
                decision = self.freshness_cache.get_or_evaluate(
                    tile_key, signals=signals, now_ts=now_ts
                )
                if decision is not None and decision.decision == DECISION_HIT_FRESH:
                    self._deduped_calls += 1
                    receipt = self.ledger.record_lookup(
                        seat_id,
                        tile_key,
                        hit=True,
                        latency_ms=self._hit_latency_ms,
                        cost_usd=self._hit_cost_usd,
                        cold_baseline_latency_ms=self._cold_latency_ms,
                        cold_baseline_cost_usd=self._cold_cost_usd,
                        entry_version=current_version,
                        current_version=current_version,
                        bytes_served=64,
                        cold_baseline_bytes=4096,
                    )
                    return SemanticTileLookupResult(
                        seat_id=seat_id,
                        tile_key=tile_key,
                        frame_version=current_version,
                        decision=decision.decision,
                        cache_hit=True,
                        cross_agent_reuse=receipt.cross_agent_reuse,
                        hosted_jev_invoked=False,
                        entry_id=tile_key,
                        latency_ms=self._hit_latency_ms,
                        cost_usd=self._hit_cost_usd,
                        jev_receipt=None,
                    )

            # Cache miss or stale: invoke hosted jev-1.16.0 receipt hook.
            if callable(jev_fetcher):
                fetch_meta = jev_fetcher(tile_key, current_version)
                call_latency_ms = float(fetch_meta.get("latency_ms", self._cold_latency_ms))
                call_cost_usd = float(fetch_meta.get("cost_usd", self._cold_cost_usd))
                request_id = str(fetch_meta.get("request_id", ""))
                base_conf = float(fetch_meta.get("confidence", 0.96))
            else:
                call_latency_ms = self._cold_latency_ms
                call_cost_usd = self._cold_cost_usd
                request_id = f"jev-{current_version}-{tile_key}"
                base_conf = 0.96

            jev_receipt = build_hosted_jev_receipt(
                tile_key,
                current_version,
                latency_ms=call_latency_ms,
                cost_usd=call_cost_usd,
                request_id=request_id,
            )
            jev_dict = jev_receipt.to_dict()
            self._hosted_jev_calls += 1
            self._jev_receipts.append(jev_dict)

            entry = CachedGroundingEntry(
                entry_id=tile_key,
                label=label,
                base_confidence=base_conf,
                source="jev",
                cached_at=now_ts,
                metadata={"jev_receipt_sha256": jev_receipt.receipt_sha256},
            )
            self.freshness_cache.put(entry, FreshnessSignals())
            self._tile_entries[tile_key] = current_version

            self.ledger.record_lookup(
                seat_id,
                tile_key,
                hit=False,
                write_back=True,
                latency_ms=call_latency_ms,
                cost_usd=call_cost_usd,
                cold_baseline_latency_ms=self._cold_latency_ms,
                cold_baseline_cost_usd=self._cold_cost_usd,
                entry_version=current_version,
                current_version=current_version,
                bytes_served=4096,
                cold_baseline_bytes=4096,
            )
            return SemanticTileLookupResult(
                seat_id=seat_id,
                tile_key=tile_key,
                frame_version=current_version,
                decision="miss_hosted_jev",
                cache_hit=False,
                cross_agent_reuse=False,
                hosted_jev_invoked=True,
                entry_id=tile_key,
                latency_ms=call_latency_ms,
                cost_usd=call_cost_usd,
                jev_receipt=jev_dict,
            )

    def snapshot_summary(self, *, verification_level: str = "unit_verified") -> dict[str, Any]:
        """Return combined scaling summary, witness receipt, and hosted-Jev counters."""
        with self._lock:
            scaling = self.ledger.summarize_scaling(verification_level=verification_level)
            return {
                "scaling": scaling.to_dict(),
                "witness_receipt": scaling.to_witness_receipt(),
                "hosted_jev_calls": self._hosted_jev_calls,
                "deduped_calls": self._deduped_calls,
                "freshness_cache_stats": self.freshness_cache.snapshot_stats(),
                "dirty_tile_stats": self.tile_index.snapshot_stats(),
            }


def create_shared_grounding_cache(
    *,
    tile_size: int = 64,
    cold_baseline_latency_ms: float = 250.0,
    cold_baseline_cost_usd: float = 0.002,
) -> Any:
    """Create a cross-agent ``SharedGroundingCache`` backed by ``DirtyTileIndex``."""
    from fractalpus.world_fabric.shared_grounding_cache import SharedGroundingCache

    return SharedGroundingCache(
        tile_size=tile_size,
        cold_baseline_latency_ms=cold_baseline_latency_ms,
        cold_baseline_cost_usd=cold_baseline_cost_usd,
    )


def create_dxgi_dirty_delta_pipeline(
    *,
    tile_index: DirtyTileIndex | None = None,
    tile_size: int = 64,
    channels: int = 4,
) -> Any:
    """Create a WGC/DXGI dirty-tile delta pipeline backed by ``DirtyTileIndex``."""
    from fractalpus.world_fabric.dxgi_dirty_delta_pipeline import DxgiDirtyDeltaPipeline

    return DxgiDirtyDeltaPipeline(
        tile_index=tile_index,
        tile_size=tile_size,
        channels=channels,
    )
