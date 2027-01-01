"""WGC/DXGI dirty-tile delta pipeline with content-addressed cross-seat dedup.

Pure Python 3.10+ stdlib read-only perception pipeline (Canon Law 1) that
ingests raw frame buffers and optional WGC/DXGI dirty-rectangle lists for any
number of concurrent seats (zero invented concurrency caps), deduplicates
identical tile digests across frames and across seats in a shared
content-addressed store, and exposes thread-safe telemetry.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.world_fabric.dirty_tile_index import (
    DirtyTileIndex,
    _extract_tile_bytes,
    _tiles_for_rect,
    _validate_positive_int,
)
from fractalpus.world_fabric.speculative_tile_prefetcher import (
    SpeculativeTilePrefetcher,
)
from fractalpus.world_fabric.tile_diff_stream_broker import (
    TileDiffStreamBroker,
)


@dataclass(frozen=True)
class TileObservation:
    """Observation record for a single tile processed in a frame ingest."""

    tile_col: int
    tile_row: int
    digest: str
    raw_size: int
    deduplicated: bool


@dataclass(frozen=True)
class SeatFrameIngestResult:
    """Result of ingesting a frame (or dirty-rect delta) for a single seat."""

    seat_id: str
    frame_id: str
    frame_version: int
    width: int
    height: int
    tile_size: int
    total_tiles: int
    dirty_tiles: tuple[tuple[int, int], ...]
    clean_tiles_count: int
    deduped_tiles_count: int
    stored_tiles_count: int
    bytes_saved: int
    hit_rate: float
    observations: tuple[TileObservation, ...]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this frame ingest."""
        return {
            "seat_id": self.seat_id,
            "frame_id": self.frame_id,
            "frame_version": self.frame_version,
            "width": self.width,
            "height": self.height,
            "tile_size": self.tile_size,
            "total_tiles": self.total_tiles,
            "dirty_tiles": [list(t) for t in self.dirty_tiles],
            "clean_tiles_count": self.clean_tiles_count,
            "deduped_tiles_count": self.deduped_tiles_count,
            "stored_tiles_count": self.stored_tiles_count,
            "bytes_saved": self.bytes_saved,
            "hit_rate": self.hit_rate,
        }


class DxgiDirtyDeltaPipeline:
    """Thread-safe content-addressed dirty-tile delta pipeline for 10->100+ seats.

    Strictly read-only perception/capture delta indexing (Canon Law 1).
    No concurrency caps are imposed; concurrency scales with available RAM/CPU.
    """

    def __init__(
        self,
        *,
        tile_index: DirtyTileIndex | None = None,
        tile_size: int = 64,
        channels: int = 4,
        tile_prefetcher: SpeculativeTilePrefetcher | None = None,
        stream_broker: TileDiffStreamBroker | None = None,
    ) -> None:
        self._tile_size = (
            tile_index.tile_size
            if tile_index is not None
            else _validate_positive_int("tile_size", tile_size)
        )
        self._default_channels = _validate_positive_int("channels", channels)
        self.tile_index = (
            tile_index
            if tile_index is not None
            else DirtyTileIndex(tile_size=self._tile_size)
        )
        self.tile_prefetcher = (
            tile_prefetcher
            if tile_prefetcher is not None
            else SpeculativeTilePrefetcher()
        )
        self.stream_broker = (
            stream_broker
            if stream_broker is not None
            else TileDiffStreamBroker()
        )
        self._lock = threading.RLock()

        # Content-addressed tile store: BLAKE2b hex digest -> raw tile bytes.
        self._tile_store: dict[str, bytes] = {}

        # Per-seat state.
        self._seat_dims: dict[str, tuple[int, int, int]] = {}
        self._seat_tile_digests: dict[str, dict[tuple[int, int], str]] = {}
        self._seat_frame_versions: dict[str, int] = {}

        # Telemetry counters.
        self._frames_ingested = 0
        self._total_tile_observations = 0
        self._tiles_deduped = 0
        self._bytes_saved = 0
        self._dirty_tiles_total = 0
        self._clean_tiles_preserved = 0

    @property
    def tile_size(self) -> int:
        return self._tile_size

    def ingest_frame(
        self,
        seat_id: str,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int | None = None,
        frame_id: str | None = None,
        dirty_rects: Sequence[tuple[int, int, int, int]] | None = None,
    ) -> SeatFrameIngestResult:
        """Ingest a frame buffer for ``seat_id`` with optional WGC/DXGI dirty rects."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
        width = _validate_positive_int("width", width)
        height = _validate_positive_int("height", height)
        resolved_channels = (
            self._default_channels
            if channels is None
            else _validate_positive_int("channels", channels)
        )
        if not isinstance(frame_bytes, (bytes, bytearray)):
            raise TypeError(
                f"frame_bytes must be bytes or bytearray, got {type(frame_bytes).__name__}"
            )
        expected_len = width * height * resolved_channels
        if len(frame_bytes) != expected_len:
            raise ValueError(
                f"frame_bytes length mismatch: expected {expected_len} "
                f"({width}*{height}*{resolved_channels}), got {len(frame_bytes)}"
            )

        cols = (width + self._tile_size - 1) // self._tile_size
        rows = (height + self._tile_size - 1) // self._tile_size
        total_tiles = cols * rows
        new_dims = (width, height, resolved_channels)
        view = memoryview(frame_bytes)

        with self._lock:
            prev_dims = self._seat_dims.get(seat_id)
            prev_digests = self._seat_tile_digests.get(seat_id)
            has_matching_prev = prev_dims == new_dims and prev_digests is not None

            if dirty_rects is not None and has_matching_prev:
                candidate_tiles: set[tuple[int, int]] = set()
                for rect in dirty_rects:
                    rx, ry, rw, rh = rect
                    if rw <= 0 or rh <= 0:
                        continue
                    clamped_x = max(0, min(rx, width - 1))
                    clamped_y = max(0, min(ry, height - 1))
                    clamped_w = max(1, min(rx + rw, width) - clamped_x)
                    clamped_h = max(1, min(ry + rh, height) - clamped_y)
                    candidate_tiles.update(
                        _tiles_for_rect(
                            clamped_x,
                            clamped_y,
                            clamped_w,
                            clamped_h,
                            self._tile_size,
                        )
                    )
                ordered_candidates = sorted(
                    (c, r)
                    for c, r in candidate_tiles
                    if 0 <= c < cols and 0 <= r < rows
                )
            else:
                ordered_candidates = [
                    (c, r) for r in range(rows) for c in range(cols)
                ]

            new_digests: dict[tuple[int, int], str] = (
                dict(prev_digests) if has_matching_prev and prev_digests is not None else {}
            )
            dirty_list: list[tuple[int, int]] = []
            observations: list[TileObservation] = []
            deduped_here = 0
            stored_here = 0
            bytes_saved_here = 0

            for col, row in ordered_candidates:
                raw_tile = _extract_tile_bytes(
                    view, width, height, resolved_channels, self._tile_size, col, row
                )
                digest = hashlib.blake2b(raw_tile, digest_size=16).hexdigest()
                prev_tile_digest = (
                    prev_digests.get((col, row))
                    if has_matching_prev and prev_digests is not None
                    else None
                )
                if prev_tile_digest != digest:
                    dirty_list.append((col, row))
                new_digests[(col, row)] = digest

                already_stored = digest in self._tile_store
                if already_stored:
                    deduped_here += 1
                    bytes_saved_here += len(raw_tile)
                else:
                    self._tile_store[digest] = raw_tile
                    stored_here += 1

                observations.append(
                    TileObservation(
                        tile_col=col,
                        tile_row=row,
                        digest=digest,
                        raw_size=len(raw_tile),
                        deduplicated=already_stored,
                    )
                )

            next_version = self._seat_frame_versions.get(seat_id, 0) + 1
            self._seat_frame_versions[seat_id] = next_version
            self._seat_dims[seat_id] = new_dims
            self._seat_tile_digests[seat_id] = new_digests

            dirty_count = len(dirty_list)
            clean_count = total_tiles - dirty_count
            obs_count = len(observations)

            self._frames_ingested += 1
            self._total_tile_observations += obs_count
            self._tiles_deduped += deduped_here
            self._bytes_saved += bytes_saved_here
            self._dirty_tiles_total += dirty_count
            self._clean_tiles_preserved += clean_count

            resolved_frame_id = (
                frame_id if frame_id is not None else f"{seat_id}-frame-{next_version}"
            )
            hit_rate = (deduped_here / obs_count) if obs_count > 0 else 0.0

            result = SeatFrameIngestResult(
                seat_id=seat_id,
                frame_id=resolved_frame_id,
                frame_version=next_version,
                width=width,
                height=height,
                tile_size=self._tile_size,
                total_tiles=total_tiles,
                dirty_tiles=tuple(dirty_list),
                clean_tiles_count=clean_count,
                deduped_tiles_count=deduped_here,
                stored_tiles_count=stored_here,
                bytes_saved=bytes_saved_here,
                hit_rate=hit_rate,
                observations=tuple(observations),
            )

        try:
            self.tile_prefetcher.record_and_schedule(
                seat_id,
                dirty_list,
                grid_cols=cols,
                grid_rows=rows,
                frame_version=next_version,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open around optional prefetcher
            logging.getLogger(__name__).debug(
                "speculative tile prefetcher skipped for seat=%s: %s",
                seat_id,
                exc,
            )

        try:
            self.stream_broker.publish_frame_delta(
                seat_id,
                frame_id=resolved_frame_id,
                frame_version=next_version,
                width=width,
                height=height,
                tile_size=self._tile_size,
                dirty_tiles=dirty_list,
                observations=observations,
            )
        except Exception as exc:  # noqa: BLE001 - fail-open around optional stream broker
            logging.getLogger(__name__).debug(
                "tile diff stream broker skipped for seat=%s: %s",
                seat_id,
                exc,
            )

        return result

    def get_tile_bytes(self, digest: str) -> bytes | None:
        """Return stored raw tile bytes for ``digest``, or ``None`` if absent."""
        with self._lock:
            return self._tile_store.get(digest)

    def has_tile(self, digest: str) -> bool:
        """Return ``True`` iff ``digest`` is present in the content-addressed store."""
        with self._lock:
            return digest in self._tile_store

    def get_seat_digests(self, seat_id: str) -> dict[tuple[int, int], str]:
        """Return a shallow copy of the current tile digest map for ``seat_id``."""
        with self._lock:
            existing = self._seat_tile_digests.get(seat_id)
            return dict(existing) if existing is not None else {}

    def snapshot_metrics(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of pipeline deduplication telemetry."""
        with self._lock:
            total_obs = self._total_tile_observations
            deduped = self._tiles_deduped
            ratio = (deduped / total_obs) if total_obs > 0 else 0.0
            return {
                "dedup_ratio": ratio,
                "hit_rate": ratio,
                "bytes_saved": self._bytes_saved,
                "tiles_deduped": deduped,
                "unique_tiles": len(self._tile_store),
                "total_tile_observations": total_obs,
                "active_seats": len(self._seat_tile_digests),
                "frames_ingested": self._frames_ingested,
                "tile_size": self._tile_size,
                "dirty_tiles_total": self._dirty_tiles_total,
                "clean_tiles_preserved": self._clean_tiles_preserved,
                "prefetcher": self.tile_prefetcher.snapshot_metrics(),
                "stream_broker": self.stream_broker.snapshot_metrics(),
            }
