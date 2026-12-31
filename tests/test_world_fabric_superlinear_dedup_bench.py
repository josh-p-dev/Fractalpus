"""Behavioral and scaling invariants for DirtyTileIndex dedup and FreshnessBoundedGroundingCache."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.dirty_tile_index import DirtyTileIndex
from fractalpus.world_fabric.freshness_decay import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    CachedGroundingEntry,
    FreshnessBoundedGroundingCache,
    FreshnessPolicy,
    FreshnessSignals,
)


def _make_frame(width: int, height: int, *, channels: int = 4, fill: int = 0) -> bytearray:
    return bytearray([fill]) * (width * height * channels)


def _paint_tile(
    frame: bytearray,
    width: int,
    tile_size: int,
    tile_col: int,
    tile_row: int,
    *,
    channels: int = 4,
    value: int = 255,
) -> None:
    row_stride = width * channels
    x0 = tile_col * tile_size * channels
    x1 = x0 + tile_size * channels
    y0 = tile_row * tile_size
    y1 = y0 + tile_size
    for y in range(y0, y1):
        offset = y * row_stride
        frame[offset + x0 : offset + x1] = bytes([value]) * (x1 - x0)


def test_duplicate_frame_short_circuit_preserves_boxes_and_skips_delta() -> None:
    idx = DirtyTileIndex(tile_size=64)
    frame = _make_frame(256, 256, fill=10)

    first = idx.update_frame(frame, 256, 256, frame_id="f1")
    assert len(first.dirty_tiles) == first.total_tiles
    assert first.total_tiles == 16

    for i in range(4):
        idx.register_box(f"box-{i}", (i * 64 + 4, 4, 32, 32), source="uia", label=f"el-{i}")

    for step in range(2, 6):
        res = idx.update_frame(frame, 256, 256, frame_id=f"f{step}")
        assert res.dirty_tiles == ()
        assert res.invalidated_box_ids == ()
        assert res.clean_tiles_count == res.total_tiles
        assert res.preserved_box_count == 4

    delta = idx.export_delta(frame, 256, 256)
    assert delta.changed_tiles == ()
    assert delta.compressed_size == 0

    stats = idx.snapshot_stats()
    assert stats["frames_processed"] == 5
    assert stats["duplicate_frames_skipped"] == 4
    assert stats["boxes_cached"] == 4
    assert stats["boxes_invalidated"] == 0


def test_partial_tile_mutation_preserves_non_overlapping_boxes() -> None:
    idx = DirtyTileIndex(tile_size=64)
    frame = _make_frame(128, 128, fill=0)
    idx.update_frame(frame, 128, 128)

    idx.register_box("top-left", (8, 8, 24, 24), source="uia", label="tl")
    idx.register_box("top-right", (72, 8, 24, 24), source="som", label="tr")
    idx.register_box("bottom-left", (8, 72, 24, 24), source="jev", label="bl")

    _paint_tile(frame, 128, 64, 0, 0, value=200)
    diff = idx.update_frame(frame, 128, 128)

    assert diff.dirty_tiles == ((0, 0),)
    assert diff.clean_tiles_count == 3
    assert diff.invalidated_box_ids == ("top-left",)
    assert diff.preserved_box_count == 2

    assert idx.query_box("top-left") is None
    assert idx.query_box("top-right") is not None
    assert idx.query_box("bottom-left") is not None

    # Re-ingesting the mutated frame hits the duplicate short-circuit again.
    dup = idx.update_frame(frame, 128, 128)
    assert dup.dirty_tiles == ()
    assert idx.snapshot_stats()["duplicate_frames_skipped"] == 1


@pytest.mark.parametrize("num_readers", [1, 4, 8, 16])
def test_freshness_bounded_cache_concurrent_reader_reuse(num_readers: int) -> None:
    policy = FreshnessPolicy(half_life_seconds=30.0)
    cache = FreshnessBoundedGroundingCache(policy=policy)

    entry = CachedGroundingEntry(
        entry_id="submit-btn",
        label="Submit",
        base_confidence=0.98,
        source="jev",
        cached_at=100.0,
    )
    signals = FreshnessSignals(
        pixel_delta_magnitude=0.0,
        focus_transitions=0,
        input_mutations=0,
        elapsed_seconds=1.0,
    )
    cache.put(entry, signals)

    reads_per_reader = 20

    def _reader(_worker_id: int) -> list[str]:
        return [
            cache.get_or_evaluate("submit-btn", now_ts=101.0).decision  # type: ignore[union-attr]
            for _ in range(reads_per_reader)
        ]

    with ThreadPoolExecutor(max_workers=num_readers) as pool:
        results = list(pool.map(_reader, range(num_readers)))

    total_reads = num_readers * reads_per_reader
    for worker_decisions in results:
        assert len(worker_decisions) == reads_per_reader
        assert all(d == DECISION_HIT_FRESH for d in worker_decisions)

    stats = cache.snapshot_stats()
    assert stats["recomputations"] == 1
    assert stats["hits"] == total_reads - 1
    assert stats["misses"] == 0
    assert stats["hit_rate"] == pytest.approx(1.0)
    assert stats["hits"] / total_reads == pytest.approx((total_reads - 1) / total_reads)


def test_freshness_bounded_cache_invalidation_and_eviction() -> None:
    cache = FreshnessBoundedGroundingCache()
    entry = CachedGroundingEntry(
        entry_id="search-input",
        label="Search",
        base_confidence=0.95,
        source="uia",
        cached_at=10.0,
    )
    cache.put(entry, FreshnessSignals(elapsed_seconds=0.5))

    fresh = cache.get_or_evaluate("search-input")
    assert fresh is not None
    assert fresh.decision == DECISION_HIT_FRESH

    # Large pixel delta forces recomputation and eviction.
    evicted = cache.get_or_evaluate(
        "search-input",
        signals=FreshnessSignals(pixel_delta_magnitude=0.9, elapsed_seconds=0.5),
    )
    assert evicted is not None
    assert evicted.decision == DECISION_EVICT_STALE
    assert cache.snapshot_stats()["evictions"] == 1
    assert cache.snapshot_stats()["recomputations"] == 2

    assert cache.invalidate("search-input") is True
    assert cache.invalidate("search-input") is False
    assert cache.get_or_evaluate("search-input") is None
    assert cache.snapshot_stats()["invalidations"] == 1
    assert cache.snapshot_stats()["misses"] == 1
