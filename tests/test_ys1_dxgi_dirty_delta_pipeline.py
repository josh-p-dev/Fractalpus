"""Tests for WGC/DXGI dirty-tile delta pipeline (YS-1, #7655)."""

from __future__ import annotations

import concurrent.futures

from fractalpus.world_fabric.dirty_tile_index import (
    DirtyTileIndex,
    create_dxgi_dirty_delta_pipeline,
)
from fractalpus.world_fabric.dxgi_dirty_delta_pipeline import DxgiDirtyDeltaPipeline


def _make_frame(width: int, height: int, fill: bytes = b"\x10\x20\x30\xff") -> bytes:
    return fill * (width * height)


def _paint_rect(
    frame: bytes,
    width: int,
    channels: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: bytes,
) -> bytes:
    buf = bytearray(frame)
    stride = width * channels
    for row in range(y, y + h):
        offset = row * stride + x * channels
        buf[offset : offset + w * channels] = color * w
    return bytes(buf)


def test_cross_seat_dedup_10_and_100_seats() -> None:
    pipeline = DxgiDirtyDeltaPipeline(tile_size=32, channels=4)
    width, height = 64, 64
    base_frame = _make_frame(width, height, b"\x01\x02\x03\xff")

    # 10 concurrent seats seeing the identical frame share a single unique tile.
    for i in range(10):
        res = pipeline.ingest_frame(f"seat-{i}", base_frame, width, height)
        if i == 0:
            assert res.stored_tiles_count == 1
            assert res.deduped_tiles_count == 3
        else:
            assert res.stored_tiles_count == 0
            assert res.deduped_tiles_count == 4
            assert res.hit_rate == 1.0

    m10 = pipeline.snapshot_metrics()
    assert m10["active_seats"] == 10
    assert m10["frames_ingested"] == 10
    assert m10["unique_tiles"] == 1
    assert m10["total_tile_observations"] == 40
    assert m10["tiles_deduped"] == 39
    assert m10["dedup_ratio"] == 39 / 40
    assert m10["bytes_saved"] > 0

    # Scale up to 100+ seats (105 total).
    for i in range(10, 105):
        res = pipeline.ingest_frame(f"seat-{i}", base_frame, width, height)
        assert res.stored_tiles_count == 0
        assert res.deduped_tiles_count == 4

    m105 = pipeline.snapshot_metrics()
    assert m105["active_seats"] == 105
    assert m105["frames_ingested"] == 105
    assert m105["unique_tiles"] == 1
    assert m105["dedup_ratio"] > m10["dedup_ratio"]
    assert m105["bytes_saved"] > m10["bytes_saved"]


def test_partial_frame_dirty_rects_preserve_clean_tiles() -> None:
    pipeline = DxgiDirtyDeltaPipeline(tile_size=32, channels=4)
    width, height = 64, 64
    base_frame = _make_frame(width, height, b"\x20\x20\x20\xff")

    first = pipeline.ingest_frame("seat-a", base_frame, width, height)
    assert first.total_tiles == 4
    assert len(first.dirty_tiles) == 4
    before_digests = pipeline.get_seat_digests("seat-a")

    # Mutate only the top-left 10x10 region inside tile (0, 0).
    updated = _paint_rect(base_frame, width, 4, 2, 2, 10, 10, b"\xfe\x00\x00\xff")
    second = pipeline.ingest_frame(
        "seat-a",
        updated,
        width,
        height,
        dirty_rects=[(2, 2, 10, 10)],
    )
    assert second.dirty_tiles == ((0, 0),)
    assert second.clean_tiles_count == 3
    after_digests = pipeline.get_seat_digests("seat-a")
    assert after_digests[(0, 0)] != before_digests[(0, 0)]
    for clean_tile in ((1, 0), (0, 1), (1, 1)):
        assert after_digests[clean_tile] == before_digests[clean_tile]


def test_thread_safety_concurrent_ingest() -> None:
    pipeline = DxgiDirtyDeltaPipeline(tile_size=32, channels=4)
    width, height = 64, 64
    base_frame = _make_frame(width, height, b"\x11\x22\x33\xff")

    def _worker(idx: int) -> None:
        pipeline.ingest_frame(f"seat-{idx}", base_frame, width, height)

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(_worker, range(120)))

    metrics = pipeline.snapshot_metrics()
    assert metrics["active_seats"] == 120
    assert metrics["frames_ingested"] == 120
    assert metrics["unique_tiles"] == 1
    assert metrics["total_tile_observations"] == 480
    assert metrics["tiles_deduped"] == 479


def test_dirty_tile_index_factory_wiring() -> None:
    idx = DirtyTileIndex(tile_size=32)
    pipeline = create_dxgi_dirty_delta_pipeline(tile_index=idx, channels=4)
    assert isinstance(pipeline, DxgiDirtyDeltaPipeline)
    assert pipeline.tile_index is idx
    assert pipeline.tile_size == 32

    frame = _make_frame(32, 32, b"\xaa\xbb\xcc\xff")
    res = pipeline.ingest_frame("seat-wired", frame, 32, 32)
    digest = res.observations[0].digest
    assert pipeline.has_tile(digest) is True
    assert pipeline.get_tile_bytes(digest) == frame
