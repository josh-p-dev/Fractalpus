"""Tests for DirtyTileIndex and the world_fabric_dirty_tile Gen-3 organ."""

from __future__ import annotations

import base64
import threading
import uuid
from pathlib import Path

import pytest

from fractalpus.mcp_server.gen3_organs import (
    discover_gen3_organs,
    world_fabric_dirty_tile_organ,
)
from fractalpus.world_fabric import (
    VALID_SOURCES,
    CachedBoxEntry,
    DirtyTileIndex,
    FrameDiffResult,
    GroundingBox,
    InvalidationResult,
)


def _make_frame(width: int, height: int, channels: int = 4, fill: int = 0) -> bytearray:
    return bytearray([fill]) * (width * height * channels)


def _paint_rect(
    buf: bytearray,
    width: int,
    channels: int,
    x: int,
    y: int,
    w: int,
    h: int,
    value: int,
) -> None:
    stride = width * channels
    for row in range(y, y + h):
        start = row * stride + x * channels
        end = start + w * channels
        buf[start:end] = bytes([value]) * (w * channels)


def test_quadrant_mutation_preserves_clean_tile_cache_rgba() -> None:
    idx = DirtyTileIndex(tile_size=32)
    frame = _make_frame(64, 64, channels=4, fill=10)

    diff1 = idx.update_frame(bytes(frame), 64, 64, channels=4, frame_id="f1")
    assert isinstance(diff1, FrameDiffResult)
    assert diff1.total_tiles == 4
    assert diff1.dirty_tiles == ((0, 0), (0, 1), (1, 0), (1, 1))
    assert diff1.clean_tiles_count == 0

    b_tl = idx.register_box("tl_btn", (4, 4, 20, 20), source="uia", label="primary_button")
    b_tr = idx.put_box("tr_panel", (36, 4, 20, 20), source="som", label="toolbar_panel")
    b_bl = idx.register_box("bl_view", (4, 36, 20, 20), source="jev", label="canvas_viewport")
    assert isinstance(b_tl, CachedBoxEntry)
    assert isinstance(b_tl, GroundingBox)
    assert b_tr.frame_version == 1
    assert b_bl.source in VALID_SOURCES

    # Mutate only the bottom-right tile (1, 1)
    _paint_rect(frame, 64, 4, 40, 40, 8, 8, 250)
    b_br = idx.register_box("br_chip", (36, 36, 20, 20), source="uia", label="status_chip")
    assert b_br.box_id == "br_chip"

    diff2 = idx.update_frame(bytes(frame), 64, 64, channels=4, frame_id="f2")
    assert diff2.dirty_tiles == ((1, 1),)
    assert diff2.clean_tiles_count == 3
    assert diff2.invalidated_box_ids == ("br_chip",)
    assert diff2.preserved_box_count == 3

    assert idx.query_box("br_chip") is None
    assert idx.query_box("tl_btn") is not None
    assert idx.query_box("tr_panel") is not None
    assert idx.query_box("bl_view") is not None

    stats = idx.snapshot_stats()
    assert stats["frames_processed"] == 2
    assert stats["dirty_tiles_total"] == 5
    assert stats["clean_tiles_preserved"] == 3
    assert stats["boxes_cached"] == 3
    assert stats["boxes_invalidated"] == 1
    assert stats["cache_hits"] == 3
    assert stats["cache_misses"] == 1


def test_rgb_frame_and_multi_tile_spanning_box() -> None:
    idx = DirtyTileIndex(tile_size=16)
    frame = _make_frame(32, 32, channels=3, fill=5)
    idx.update_frame(bytes(frame), 32, 32, channels=3)

    # Spans across tile (0,0) and (1,0)
    idx.register_box("span_bar", (10, 2, 12, 8), source="som", label="header_bar")
    idx.register_box("safe_box", (18, 20, 10, 10), source="jev", label="footer_badge")

    _paint_rect(frame, 32, 3, 2, 2, 2, 2, 99)
    diff = idx.update_frame(bytes(frame), 32, 32, channels=3)
    assert diff.dirty_tiles == ((0, 0),)
    assert diff.invalidated_box_ids == ("span_bar",)
    assert idx.query_box("span_bar") is None
    assert idx.query_box("safe_box") is not None


def test_invalidate_region_boundary_and_box_replacement() -> None:
    idx = DirtyTileIndex(tile_size=32)
    idx.register_box("left", (0, 0, 20, 20), source="uia", label="left_item")
    idx.register_box("edge", (20, 0, 20, 20), source="uia", label="edge_item")

    # Edge-touching box at x=20 must NOT be invalidated by [0, 20)
    res = idx.invalidate_region(0, 0, 20, 20, reason="focus_change")
    assert isinstance(res, InvalidationResult)
    assert res.invalidated_box_ids == ("left",)
    assert res.remaining_box_count == 1
    assert idx.query_box("edge") is not None

    # Replacing an existing box updates its tile bucket cleanly
    idx.register_box("edge", (40, 40, 16, 16), source="jev", label="moved_item")
    assert idx.query_box(point=(25, 5)) == []
    moved = idx.query_box(point=(45, 45), source="jev")
    assert isinstance(moved, list)
    assert [b.box_id for b in moved] == ["edge"]


def test_spatial_queries_and_source_filtering() -> None:
    idx = DirtyTileIndex(tile_size=32)
    idx.register_box("a_uia", (5, 5, 20, 20), source="uia", label="btn_a")
    idx.register_box("b_som", (10, 10, 20, 20), source="som", label="btn_b")
    idx.register_box("c_jev", (40, 40, 10, 10), source="jev", label="btn_c")

    assert [b.box_id for b in idx.query_box(point=(15, 15))] == ["a_uia", "b_som"]
    assert [b.box_id for b in idx.query_box(point=(15, 15), source="som")] == ["b_som"]
    assert [b.box_id for b in idx.query_box(region=(0, 0, 30, 30))] == ["a_uia", "b_som"]
    assert [b.box_id for b in idx.query_box(region=(0, 0, 30, 30), source="uia")] == ["a_uia"]
    assert idx.query_box("a_uia", source="jev") is None
    assert [b.box_id for b in idx.query_box(source="jev")] == ["c_jev"]


def test_input_validation_errors() -> None:
    with pytest.raises(ValueError, match="tile_size"):
        DirtyTileIndex(tile_size=0)

    idx = DirtyTileIndex(tile_size=32)
    with pytest.raises(ValueError, match="length mismatch"):
        idx.update_frame(b"\x00" * 10, 4, 4, channels=4)
    with pytest.raises(ValueError, match="source"):
        idx.register_box("bad", (0, 0, 10, 10), source="unknown")
    with pytest.raises(ValueError, match="width and height"):
        idx.register_box("bad", (0, 0, 0, 10), source="uia")
    with pytest.raises(ValueError, match="box_id"):
        idx.register_box("   ", (0, 0, 10, 10), source="uia")


def test_concurrent_updates_and_queries() -> None:
    idx = DirtyTileIndex(tile_size=16)
    base = bytes(_make_frame(32, 32, channels=4, fill=1))
    idx.update_frame(base, 32, 32, channels=4)
    errors: list[Exception] = []

    def writer(tid: int) -> None:
        try:
            for i in range(25):
                idx.register_box(f"t{tid}_{i}", (i % 16, tid % 16, 8, 8), source="uia")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(25):
                idx.query_box(region=(0, 0, 32, 32))
                idx.snapshot_stats()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(t,)) for t in range(4)
    ] + [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert idx.snapshot_stats()["boxes_cached"] == 100


def test_organ_discovery_and_live_entrypoint() -> None:
    errors: list[str] = []
    organs = discover_gen3_organs(record_errors=errors)
    assert errors == []
    assert any(o["name"] == "world_fabric_dirty_tile" for o in organs)

    repo_root = Path.cwd()
    key = f"test-{uuid.uuid4().hex}"

    st = world_fabric_dirty_tile_organ.handle(
        {"action": "status", "index_key": key, "tile_size": 32},
        repo_root,
    )
    assert st["ok"] is True
    assert st["organ"] == "world_fabric_dirty_tile"
    assert st["stats"]["frames_processed"] == 0

    frame = _make_frame(64, 64, channels=4, fill=0)
    up = world_fabric_dirty_tile_organ.handle(
        {
            "action": "update_frame",
            "index_key": key,
            "tile_size": 32,
            "width": 64,
            "height": 64,
            "channels": 4,
            "frame_bytes": base64.b64encode(bytes(frame)).decode("ascii"),
            "register_boxes": [
                {"box_id": "btn_1", "bbox": [4, 4, 16, 16], "source": "uia", "label": "ok_button"}
            ],
        },
        repo_root,
    )
    assert up["ok"] is True
    assert up["total_tiles"] == 4
    assert len(up["registered_boxes"]) == 1

    q = world_fabric_dirty_tile_organ.handle(
        {"action": "query_box", "index_key": key, "box_id": "btn_1"},
        repo_root,
    )
    assert q["ok"] is True
    assert q["box"]["box_id"] == "btn_1"

    reg = world_fabric_dirty_tile_organ.handle(
        {
            "action": "register_box",
            "index_key": key,
            "box_id": "btn_2",
            "bbox": [36, 36, 16, 16],
            "source": "jev",
            "label": "cancel_button",
        },
        repo_root,
    )
    assert reg["ok"] is True
    assert reg["box"]["source"] == "jev"

    inv = world_fabric_dirty_tile_organ.handle(
        {"action": "invalidate_region", "index_key": key, "region": [0, 0, 20, 20]},
        repo_root,
    )
    assert inv["ok"] is True
    assert inv["invalidated_box_ids"] == ["btn_1"]
    assert inv["remaining_box_count"] == 1

    bad = world_fabric_dirty_tile_organ.handle(
        {"action": "nonexistent_action", "index_key": key},
        repo_root,
    )
    assert bad["ok"] is False
