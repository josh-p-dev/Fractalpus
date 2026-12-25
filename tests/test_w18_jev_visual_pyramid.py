"""Offline pytest suite for fractalpus.cul.jev_vision_pyramid and CulModalityRouter integration.

Zero network calls and zero API spend: all Jev calls use injectable ask_pack_fn fakes.
"""

from __future__ import annotations

import base64
import json
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul import (
    CulModalityRouter,
    ElementStore,
    JevVisualPyramid,
    VisionSearchBudget,
    VisualMatch,
    make_jev_vision_handler,
)
from fractalpus.cul.errors import BudgetExhaustedError, KillSwitchError
from fractalpus.cul.jev_vision_pyramid import (
    compute_iou,
    crop_png_bytes,
    encode_png_rgb,
    generate_overlapping_tiles,
    load_png_rgb,
    nms_matches,
    project_bbox_to_full_frame,
)
from fractalpus.cul.modality_router import CulTier

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_png_with_filter(
    width: int,
    height: int,
    rows_bytes: list[bytes],
    *,
    color_type: int,
    filter_type: int,
) -> bytes:
    """Encode an 8-bit RGB (color_type=2) or RGBA (color_type=6) PNG using an explicit filter."""
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    assert len(rows_bytes) == height
    assert all(len(r) == stride for r in rows_bytes)

    raw = bytearray()
    prev = bytes(stride)
    for row in rows_bytes:
        raw.append(filter_type)
        if filter_type == 0:  # None
            raw.extend(row)
        elif filter_type == 1:  # Sub
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                raw.append((row[i] - a) & 0xFF)
        elif filter_type == 2:  # Up
            for i in range(stride):
                raw.append((row[i] - prev[i]) & 0xFF)
        elif filter_type == 3:  # Average
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                raw.append((row[i] - ((a + b) >> 1)) & 0xFF)
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                raw.append((row[i] - _paeth(a, b, c)) & 0xFF)
        else:
            raise ValueError(f"Unsupported filter_type: {filter_type}")
        prev = row

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(raw))
    return (
        PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _make_sample_rgb_rows(width: int, height: int) -> list[bytes]:
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            r = (x * 7 + y * 3) & 0xFF
            g = (x * 5 + y * 11) & 0xFF
            b = (x * 13 + y * 17) & 0xFF
            row.extend((r, g, b))
        rows.append(bytes(row))
    return rows


def _make_sample_rgba_rows(width: int, height: int) -> list[bytes]:
    rows: list[bytes] = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            r = (x * 9 + y * 2) & 0xFF
            g = (x * 4 + y * 13) & 0xFF
            b = (x * 11 + y * 5) & 0xFF
            a = 200 if (x + y) % 2 == 0 else 255
            row.extend((r, g, b, a))
        rows.append(bytes(row))
    return rows


def _write_test_png(path: Path, width: int = 200, height: int = 160) -> Path:
    rows = _make_sample_rgb_rows(width, height)
    data = _encode_png_with_filter(width, height, rows, color_type=2, filter_type=0)
    path.write_bytes(data)
    return path


def _flatten_rgb_from_rgba(rows_rgba: list[bytes]) -> bytes:
    out = bytearray()
    for row in rows_rgba:
        for i in range(0, len(row), 4):
            out.extend(row[i : i + 3])
    return bytes(out)


def _extract_rgb_bytes(loaded: Any) -> tuple[int, int, bytes]:
    """Normalize load_png_rgb return value to (width, height, flat_rgb_bytes)."""
    assert isinstance(loaded, tuple) and len(loaded) == 3
    w, h, pixels = loaded
    if isinstance(pixels, (bytes, bytearray)):
        return int(w), int(h), bytes(pixels)
    # Handle row-wise representation if returned as list[bytes]
    return int(w), int(h), b"".join(bytes(r) for r in pixels)


# ---------------------------------------------------------------------------
# 1. Pure-stdlib PNG reader/cropper/writer round-trip + Pillow equivalence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("filter_type", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("color_type", [2, 6])
def test_png_stdlib_roundtrip_all_filters_and_color_types(
    tmp_path: Path, color_type: int, filter_type: int
) -> None:
    width, height = 17, 13
    if color_type == 2:
        rows = _make_sample_rgb_rows(width, height)
        expected_rgb = b"".join(rows)
    else:
        rows = _make_sample_rgba_rows(width, height)
        expected_rgb = _flatten_rgb_from_rgba(rows)

    png_bytes = _encode_png_with_filter(
        width, height, rows, color_type=color_type, filter_type=filter_type
    )
    png_path = tmp_path / f"ct{color_type}_f{filter_type}.png"
    png_path.write_bytes(png_bytes)

    w, h, rgb_bytes = _extract_rgb_bytes(load_png_rgb(png_path, force_stdlib=True))
    assert (w, h) == (width, height)
    assert rgb_bytes == expected_rgb

    # Round-trip encode -> decode using pure-stdlib path
    reencoded = encode_png_rgb(width, height, rgb_bytes)
    assert reencoded.startswith(PNG_SIGNATURE)
    w2, h2, rgb2 = _extract_rgb_bytes(load_png_rgb(reencoded, force_stdlib=True))
    assert (w2, h2) == (width, height)
    assert rgb2 == expected_rgb

    # Crop round-trip
    cropped = crop_png_bytes(png_bytes, (3, 2, 7, 5), force_stdlib=True)
    assert cropped.startswith(PNG_SIGNATURE)
    cw, ch, crgb = _extract_rgb_bytes(load_png_rgb(cropped, force_stdlib=True))
    assert (cw, ch) == (7, 5)
    expected_crop = bytearray()
    for cy in range(2, 7):
        start = (cy * width + 3) * 3
        expected_crop.extend(expected_rgb[start : start + 7 * 3])
    assert crgb == bytes(expected_crop)


def test_png_pillow_fast_path_equivalence(tmp_path: Path) -> None:
    pytest.importorskip("PIL")
    width, height = 24, 18
    rows = _make_sample_rgb_rows(width, height)
    png_bytes = _encode_png_with_filter(width, height, rows, color_type=2, filter_type=4)
    png_path = tmp_path / "equiv.png"
    png_path.write_bytes(png_bytes)

    w_std, h_std, rgb_std = _extract_rgb_bytes(load_png_rgb(png_path, force_stdlib=True))
    w_pil, h_pil, rgb_pil = _extract_rgb_bytes(load_png_rgb(png_path, force_stdlib=False))
    assert (w_std, h_std) == (w_pil, h_pil) == (width, height)
    assert rgb_std == rgb_pil


# ---------------------------------------------------------------------------
# 2. generate_overlapping_tiles geometry & overlap invariants
# ---------------------------------------------------------------------------


def test_generate_overlapping_tiles_invariants() -> None:
    width, height = 1000, 800
    grid = (3, 2)
    tiles = generate_overlapping_tiles(width, height, grid=grid, overlap_ratio=0.20)
    assert len(tiles) == grid[0] * grid[1]

    for _tid, tx, ty, tw, th in tiles:
        assert 0 <= tx < width
        assert 0 <= ty < height
        assert tw > 0 and th > 0
        assert tx + tw <= width
        assert ty + th <= height

    # Verify full coverage by checking a dense sample grid of pixels
    for py in range(0, height, 25):
        for px in range(0, width, 25):
            assert any(
                tx <= px < tx + tw and ty <= py < ty + th for _tid, tx, ty, tw, th in tiles
            ), f"Pixel ({px}, {py}) not covered by any tile"

    # Adjacent tiles in the same row must overlap (grid is (rows, cols) = (3, 2))
    row0 = sorted([t for t in tiles if t[2] == 0], key=lambda t: t[1])
    assert len(row0) == grid[1]
    for left, right in zip(row0, row0[1:]):
        assert left[1] + left[3] > right[1]


# ---------------------------------------------------------------------------
# 3. Stage-0 dirty-tile filtering
# ---------------------------------------------------------------------------


def test_dirty_tile_filtering_skips_unchanged_and_zero_requests(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "dirty.png", width=200, height=200)
    calls: list[dict[str, Any]] = []

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        calls.append({"state": state, "questions": questions, **kwargs})
        return {"answers": {}, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(
        coarse_grid=(2, 2),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack,
    )

    # Dirty rect completely outside image -> 0 intersecting tiles -> 0 requests, $0.00
    res_none = pyramid.find_target(img, "Submit", dirty_rects=[(500, 500, 20, 20)])
    assert res_none.abstained is True
    assert res_none.requests_made == 0
    assert res_none.estimated_cost_usd == 0.0
    assert res_none.tiles_total == 4
    assert res_none.tiles_pruned == 4
    assert res_none.prune_ratio == pytest.approx(1.0)
    assert len(calls) == 0

    # Dirty rect hits only top-left tile (0..100, 0..100) -> 3 tiles skipped
    res_one = pyramid.find_target(img, "Submit", dirty_rects=[(10, 10, 20, 20)])
    assert res_one.tiles_total == 4
    assert res_one.tiles_pruned >= 3
    assert res_one.requests_made == 1
    assert len(calls) == 1
    assert len(calls[0]["assets"]) == 1


# ---------------------------------------------------------------------------
# 4. Stage-1 parallel noul screening, base64 PNG assets, and top-K pruning
# ---------------------------------------------------------------------------


def test_stage1_assets_and_topk_cold_tile_pruning(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "stage1.png", width=200, height=200)
    calls: list[dict[str, Any]] = []

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        calls.append({"state": state, "questions": questions, **kwargs})
        assert kwargs.get("enable_images") is True
        assets = kwargs.get("assets") or {}
        asset_items = assets.values() if isinstance(assets, dict) else assets
        for asset in asset_items:
            assert asset["type"] == "image"
            assert asset["format"] == "png"
            b64 = asset["data_base64"]
            assert not b64.startswith("data:")
            assert not any(ch.isspace() for ch in b64)
            decoded = base64.b64decode(b64, validate=True)
            assert decoded.startswith(PNG_SIGNATURE)

        if len(calls) == 1:
            # Stage 1: 4 tiles; make 1 cold (<0.35), 3 hot (>=0.35)
            q_keys = list(questions.keys()) if isinstance(questions, dict) else [
                q.get("id", q.get("key", f"q{idx}")) if isinstance(q, dict) else f"q{idx}"
                for idx, q in enumerate(questions or [])
            ]
            answers: dict[str, Any] = {}
            scores = [0.10, 0.90, 0.80, 0.70]
            for idx, qid in enumerate(q_keys):
                answers[qid] = {"noul": scores[idx % len(scores)]}
            return {"answers": answers, "model": "jev-1.16.0"}

        # Stage 2: return box + high companion noul keyed by actual question ids
        answers = {}
        q_iter = questions.items() if isinstance(questions, dict) else [(q.get("id", ""), q) for q in (questions or []) if isinstance(q, dict)]
        for qk, qv in q_iter:
            qtype = qv.get("type") if isinstance(qv, dict) else qk
            if qtype == "box" or "box" in qk:
                answers[qk] = {"top": 0.1, "bottom": 0.5, "left": 0.2, "right": 0.6, "confidence": 0.92}
            else:
                answers[qk] = {"noul": 0.88}
        return {"answers": answers, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(
        coarse_grid=(2, 2),
        overlap_ratio=0.0,
        coarse_threshold=0.35,
        top_k=2,
        min_tile_side=0,
        ask_pack_fn=fake_ask_pack,
    )
    res = pyramid.find_target(img, "Save button")
    assert res.abstained is False
    # 1 Stage-1 call + at most top_k (2) Stage-2 calls
    assert len(calls) == res.requests_made
    assert res.requests_made >= 1
    assert res.tiles_total == 4
    assert res.tiles_pruned == 2  # 1 cold + 1 dropped by top_k=2
    assert res.prune_ratio == pytest.approx(0.50)
    assert res.answered_model == "jev-1.16.0"


# ---------------------------------------------------------------------------
# 5. Stage-2 high-res zoom + exact full-frame pixel projection math
# ---------------------------------------------------------------------------


def test_project_bbox_to_full_frame_from_non_origin_tile() -> None:
    # Image 1000x800, tile starts at (400, 300) with size (200, 200)
    # Local normalized box: left=0.25, top=0.10, right=0.75, bottom=0.60
    # Expected pixel box: x=400+50=450, y=300+20=320, w=100, h=100
    bbox_px, bbox_norm = project_bbox_to_full_frame(
        (0.10, 0.60, 0.25, 0.75),
        (400, 300, 200, 200),
        (1000, 800),
    )
    assert bbox_px == (450, 320, 100, 100)
    top, bottom, left, right = bbox_norm
    assert top == pytest.approx(320 / 800)
    assert bottom == pytest.approx(420 / 800)
    assert left == pytest.approx(450 / 1000)
    assert right == pytest.approx(550 / 1000)


# ---------------------------------------------------------------------------
# 6. Deterministic IoU NMS
# ---------------------------------------------------------------------------


def test_compute_iou_and_nms_matches() -> None:
    assert compute_iou((0, 0, 100, 100), (0, 0, 100, 100)) == pytest.approx(1.0)
    assert compute_iou((0, 0, 10, 10), (100, 100, 10, 10)) == pytest.approx(0.0)
    assert compute_iou((0, 0, 100, 100), (50, 0, 100, 100)) == pytest.approx(5000 / 15000)

    m_high = VisualMatch("btn", (10, 10, 100, 40), (0.01, 0.05, 0.01, 0.11), 0.95, 0.90, "t0")
    m_dup = VisualMatch("btn", (12, 10, 100, 40), (0.01, 0.05, 0.012, 0.112), 0.80, 0.85, "t1")
    m_disjoint = VisualMatch("btn", (500, 400, 80, 30), (0.4, 0.43, 0.5, 0.58), 0.70, 0.75, "t2")

    kept = nms_matches([m_dup, m_disjoint, m_high], iou_threshold=0.50)
    assert [m.tile_id for m in kept] == ["t0", "t2"]


# ---------------------------------------------------------------------------
# 7. Companion noul and box confidence abstention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "box_conf,confirm_noul,expected_abstained",
    [
        (0.90, 0.20, True),   # low companion noul
        (0.20, 0.90, True),   # low box confidence
        (0.90, 0.90, False),  # both pass
    ],
)
def test_companion_noul_and_confidence_abstention(
    tmp_path: Path, box_conf: float, confirm_noul: float, expected_abstained: bool
) -> None:
    img = _write_test_png(tmp_path / "abstain.png", width=100, height=100)
    step = {"n": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        step["n"] += 1
        if step["n"] == 1:
            qid = (
                next(iter(questions.keys()))
                if isinstance(questions, dict) and questions
                else (questions[0]["id"] if isinstance(questions, list) and questions else "t0")
            )
            return {"answers": {qid: {"noul": 0.95}}, "model": "jev-1.16.0"}
        answers = {}
        q_iter = questions.items() if isinstance(questions, dict) else [(q.get("id", ""), q) for q in (questions or []) if isinstance(q, dict)]
        for qk, qv in q_iter:
            qtype = qv.get("type") if isinstance(qv, dict) else qk
            if qtype == "box" or "box" in qk:
                answers[qk] = {"top": 0.2, "bottom": 0.6, "left": 0.2, "right": 0.6, "confidence": box_conf}
            else:
                answers[qk] = {"noul": confirm_noul}
        return {"answers": answers, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        confirm_threshold=0.50,
        min_box_confidence=0.40,
        min_tile_side=0,
        ask_pack_fn=fake_ask_pack,
    )
    res = pyramid.find_target(img, "Delete")
    assert res.abstained is expected_abstained
    if expected_abstained:
        assert len(res.matches) == 0
    else:
        assert len(res.matches) == 1


# ---------------------------------------------------------------------------
# 8. VisionSearchBudget enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raise_on_budget", [False, True])
def test_budget_enforcement_max_requests(tmp_path: Path, raise_on_budget: bool) -> None:
    img = _write_test_png(tmp_path / "budget_req.png", width=100, height=100)
    budget = VisionSearchBudget(max_requests=0)
    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=lambda **kw: {"answers": {}, "model": "jev-1.16.0"},
    )
    if raise_on_budget:
        with pytest.raises(BudgetExhaustedError):
            pyramid.find_target(img, "X", budget=budget, raise_on_budget=True)
    else:
        res = pyramid.find_target(img, "X", budget=budget, raise_on_budget=False)
        assert res.abstained is True
        assert res.abstain_reason and "budget" in res.abstain_reason.lower()


def test_budget_enforcement_max_tiles_cost_and_seconds(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "budget_other.png", width=200, height=200)

    pyramid_tiles = JevVisualPyramid(
        coarse_grid=(2, 2),
        overlap_ratio=0.0,
        ask_pack_fn=lambda **kw: {"answers": {}, "model": "jev-1.16.0"},
    )
    with pytest.raises(BudgetExhaustedError):
        pyramid_tiles.find_target(
            img, "X", budget=VisionSearchBudget(max_tiles=1), raise_on_budget=True
        )

    pyramid_cost = JevVisualPyramid(
        coarse_grid=(1, 1),
        cost_per_request_usd=0.05,
        ask_pack_fn=lambda **kw: {"answers": {}, "model": "jev-1.16.0"},
    )
    with pytest.raises(BudgetExhaustedError):
        pyramid_cost.find_target(
            img, "X", budget=VisionSearchBudget(max_cost_usd=0.01), raise_on_budget=True
        )

    def slow_ask(state: Any = None, questions: Any = None, **kw: Any) -> dict[str, Any]:
        time.sleep(0.05)
        qid = (
            next(iter(questions.keys()))
            if isinstance(questions, dict) and questions
            else (questions[0]["id"] if isinstance(questions, list) and questions else "t0")
        )
        return {"answers": {qid: {"noul": 0.95}}, "model": "jev-1.16.0"}

    pyramid_time = JevVisualPyramid(coarse_grid=(1, 1), ask_pack_fn=slow_ask)
    with pytest.raises(BudgetExhaustedError):
        pyramid_time.find_target(
            img, "X", budget=VisionSearchBudget(max_seconds=0.01), raise_on_budget=True
        )


# ---------------------------------------------------------------------------
# 9. inspect_visual_defects rubric flow
# ---------------------------------------------------------------------------


def test_inspect_visual_defects_returns_severity_and_label(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "defect.png", width=120, height=120)
    step = {"n": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        step["n"] += 1
        if step["n"] == 1:
            qid = (
                next(iter(questions.keys()))
                if isinstance(questions, dict) and questions
                else (questions[0]["id"] if isinstance(questions, list) and questions else "t0")
            )
            return {"answers": {qid: {"noul": 0.9}}, "model": "jev-1.16.0"}
        answers = {}
        q_iter = questions.items() if isinstance(questions, dict) else [(q.get("id", ""), q) for q in (questions or []) if isinstance(q, dict)]
        for qk, qv in q_iter:
            qtype = qv.get("type") if isinstance(qv, dict) else qk
            if qtype == "box" or "box" in qk:
                answers[qk] = {
                    "top": 0.1,
                    "bottom": 0.4,
                    "left": 0.1,
                    "right": 0.5,
                    "confidence": 0.88,
                    "severity": "high",
                    "label": "clipped_text",
                }
            elif "severity" in qk:
                answers[qk] = "high"
            elif "label" in qk:
                answers[qk] = "clipped_text"
            else:
                answers[qk] = {"noul": 0.85}
        return {"answers": answers, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(coarse_grid=(1, 1), ask_pack_fn=fake_ask_pack)
    res = pyramid.inspect_visual_defects(img, "clipped text or overlapping buttons")
    assert res.abstained is False
    assert len(res.matches) >= 1
    assert res.matches[0].severity is not None
    assert res.matches[0].label is not None


# ---------------------------------------------------------------------------
# 10. Stage-3 Tier-3 -> Tier-0 compounding write-back
# ---------------------------------------------------------------------------


def test_tier3_to_tier0_writeback_and_cached_repeat_route(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "writeback.png", width=200, height=100)
    db_path = tmp_path / "elements.db"
    store = ElementStore(db_path)
    step = {"n": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        step["n"] += 1
        if step["n"] == 1:
            qid = (
                next(iter(questions.keys()))
                if isinstance(questions, dict) and questions
                else (questions[0]["id"] if isinstance(questions, list) and questions else "t0")
            )
            return {"answers": {qid: {"noul": 0.95}}, "model": "jev-1.16.0"}
        answers = {}
        q_iter = questions.items() if isinstance(questions, dict) else [(q.get("id", ""), q) for q in (questions or []) if isinstance(q, dict)]
        for qk, qv in q_iter:
            qtype = qv.get("type") if isinstance(qv, dict) else qk
            if qtype == "box" or "box" in qk:
                answers[qk] = {"top": 0.05, "bottom": 0.15, "left": 0.05, "right": 0.15, "confidence": 0.93}
            else:
                answers[qk] = {"noul": 0.91}
        return {"answers": answers, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack,
        min_tile_side=512,
    )
    res = pyramid.find_target(
        img,
        "Sign in button",
        element_store=store,
        app_origin="https://example.test",
        route_pattern="/login",
        viewport_hash="vp123",
    )
    assert res.abstained is False
    assert res.cache_written is True
    expected_bbox = res.matches[0].bbox_px

    from fractalpus.cul.native_bridge import NativeBridge
    from fractalpus.cul.pool_scheduler import PoolScheduler

    # Repeat lookup through CulModalityRouter must hit Tier 0 CACHED_LOCATOR at $0.00
    router = CulModalityRouter(
        element_store=store,
        native_bridge=NativeBridge(allowed_origins={"https://example.test", "https://shop.test"}),
        pool_scheduler=PoolScheduler(tmp_path / "pool.db", paid_budget_usd=1.0),
        vision_pyramid=pyramid,
    )
    route_res = router.route(
        "Sign in button",
        app_origin="https://example.test",
        route_pattern="/login",
        viewport_hash="vp123",
        params={"image_path": str(img)},
    )
    assert route_res.selected_tier == CulTier.CACHED_LOCATOR
    assert route_res.stats.tier3_calls == 0
    assert route_res.stats.estimated_cost_usd == 0.0
    assert tuple(route_res.value["bbox"]) == expected_bbox


# ---------------------------------------------------------------------------
# 11. Kill-switch fail-closed propagation
# ---------------------------------------------------------------------------


def test_kill_switch_propagates_through_handler_and_router(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "kill.png", width=100, height=100)
    store = ElementStore(tmp_path / "kill.db")

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        kill_switch_fn=lambda: True,
        ask_pack_fn=lambda **kw: {"answers": {}, "model": "jev-1.16.0"},
    )
    handler = make_jev_vision_handler(pyramid, element_store=store)
    with pytest.raises(KillSwitchError):
        handler("Button", "https://example.test", "/", "vp1", {"image_path": str(img)})

    from fractalpus.cul.native_bridge import NativeBridge
    from fractalpus.cul.pool_scheduler import PoolScheduler

    router = CulModalityRouter(
        element_store=store,
        native_bridge=NativeBridge(allowed_origins={"https://example.test", "https://shop.test"}),
        pool_scheduler=PoolScheduler(tmp_path / "pool.db", paid_budget_usd=1.0),
        vision_pyramid=pyramid,
    )
    with pytest.raises(KillSwitchError) as exc_info:
        router.route(
            "Button",
            app_origin="https://example.test",
            route_pattern="/",
            viewport_hash="vp1",
            params={"image_path": str(img)},
        )
    stats = exc_info.value.details.get("route_stats")
    assert stats is not None
    assert stats["terminal_error"] == "KillSwitchError"


# ---------------------------------------------------------------------------
# 12. CulModalityRouter backward compatibility + actual estimated_cost_usd
# ---------------------------------------------------------------------------


def test_modality_router_reports_actual_pyramid_cost(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "cost.png", width=100, height=100)
    store = ElementStore(tmp_path / "cost.db")
    step = {"n": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        step["n"] += 1
        if step["n"] == 1:
            qid = (
                next(iter(questions.keys()))
                if isinstance(questions, dict) and questions
                else (questions[0]["id"] if isinstance(questions, list) and questions else "t0")
            )
            return {"answers": {qid: {"noul": 0.9}}, "model": "jev-1.16.0"}
        answers = {}
        q_iter = questions.items() if isinstance(questions, dict) else [(q.get("id", ""), q) for q in (questions or []) if isinstance(q, dict)]
        for qk, qv in q_iter:
            qtype = qv.get("type") if isinstance(qv, dict) else qk
            if qtype == "box" or "box" in qk:
                answers[qk] = {"top": 0.1, "bottom": 0.5, "left": 0.1, "right": 0.5, "confidence": 0.9}
            else:
                answers[qk] = {"noul": 0.9}
        return {"answers": answers, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        cost_per_request_usd=0.0123,
        ask_pack_fn=fake_ask_pack,
    )
    from fractalpus.cul.native_bridge import NativeBridge
    from fractalpus.cul.pool_scheduler import PoolScheduler

    router = CulModalityRouter(
        element_store=store,
        native_bridge=NativeBridge(allowed_origins={"https://example.test", "https://shop.test"}),
        pool_scheduler=PoolScheduler(tmp_path / "pool.db", paid_budget_usd=1.0),
        vision_pyramid=pyramid,
    )
    res = router.route(
        "Checkout",
        app_origin="https://shop.test",
        route_pattern="/cart",
        viewport_hash="vp-cart",
        params={"image_path": str(img)},
    )
    assert res.selected_tier == CulTier.VISION_FALLBACK
    assert res.stats.tier3_calls == 1
    assert res.stats.estimated_cost_usd == pytest.approx(2 * 0.0123)


# ---------------------------------------------------------------------------
# 13. CLI smoke tests (help + dry-run find/inspect)
# ---------------------------------------------------------------------------


def test_cli_help_and_dry_run(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "cli.png", width=100, height=100)

    proc_help = subprocess.run(
        [sys.executable, "-m", "fractalpus.cul.jev_vision_pyramid", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_help.returncode == 0
    assert "find" in proc_help.stdout
    assert "inspect" in proc_help.stdout

    proc_find = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cul.jev_vision_pyramid",
            "find",
            "--image",
            str(img),
            "--query",
            "Submit",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_find.returncode == 0, proc_find.stderr
    payload_find = json.loads(proc_find.stdout)
    assert isinstance(payload_find, dict)

    proc_inspect = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus.cul.jev_vision_pyramid",
            "inspect",
            "--image",
            str(img),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_inspect.returncode == 0, proc_inspect.stderr
    payload_inspect = json.loads(proc_inspect.stdout)
    assert isinstance(payload_inspect, dict)


# ---------------------------------------------------------------------------
# 14. Live wire-shape alignment tests (pad_png_min_size, sibling conf, JevDecision)
# ---------------------------------------------------------------------------


def test_pad_png_min_size_stdlib_and_pillow(tmp_path: Path) -> None:
    from fractalpus.cul.jev_vision_pyramid import pad_png_min_size

    img_path = _write_test_png(tmp_path / "small.png", width=20, height=15)
    raw = img_path.read_bytes()
    orig_w, orig_h, orig_rgb = _extract_rgb_bytes(load_png_rgb(raw, force_stdlib=True))

    padded_std, pw_std, ph_std = pad_png_min_size(raw, min_side=512, force_stdlib=True)
    assert (pw_std, ph_std) == (512, 512)
    w_s, h_s, rgb_s = _extract_rgb_bytes(load_png_rgb(padded_std, force_stdlib=True))
    assert (w_s, h_s) == (512, 512)
    # Original pixels preserved in top-left corner
    for y in range(orig_h):
        src_start = y * orig_w * 3
        dst_start = y * pw_std * 3
        assert rgb_s[dst_start : dst_start + orig_w * 3] == orig_rgb[src_start : src_start + orig_w * 3]

    # Pillow fast-path equivalence (if installed)
    pytest.importorskip("PIL")
    padded_pil, pw_pil, ph_pil = pad_png_min_size(raw, min_side=512, force_stdlib=False)
    assert (pw_pil, ph_pil) == (512, 512)
    w_p, h_p, rgb_p = _extract_rgb_bytes(load_png_rgb(padded_pil, force_stdlib=True))
    assert (w_p, h_p) == (512, 512)
    assert rgb_p == rgb_s


def test_sibling_confidence_and_jev_decision_unpacking(tmp_path: Path) -> None:
    from types import SimpleNamespace

    img = _write_test_png(tmp_path / "wire.png", width=100, height=100)
    step = {"n": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> Any:
        step["n"] += 1
        if step["n"] == 1:
            qid = questions[0]["id"] if isinstance(questions, list) and questions else "t0"
            return SimpleNamespace(
                status="ok",
                answered_model="jev-1.16.0",
                answer={"model": "jev-1.16.0", "answers": {qid: {"noul": 0.95}}},
                fallback_reason=None,
            )
        answers: dict[str, Any] = {}
        for q in (questions or []):
            qk = q.get("id", "")
            qtype = q.get("type", "")
            if qtype == "box" or "box" in qk:
                # Live wire shape: confidence is a sibling of inner "box"
                answers[qk] = {
                    "type": "box",
                    "box": {"top": 0.05, "bottom": 0.15, "left": 0.05, "right": 0.15},
                    "confidence": 0.97,
                }
            else:
                answers[qk] = {"noul": 0.93}
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            answer={"model": "jev-1.16.0", "answers": answers},
            fallback_reason=None,
        )

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack,
        min_tile_side=512,
    )
    res = pyramid.find_target(img, "Submit")
    assert res.abstained is False
    assert len(res.matches) == 1
    assert res.matches[0].confidence == pytest.approx(0.97)
    assert res.answered_model == "jev-1.16.0"


# ---------------------------------------------------------------------------
# 15. Astra P1 regression tests (P1 #1 - #5)
# ---------------------------------------------------------------------------


def test_p1_1_padding_only_box_rejected_and_not_written_to_element_store(tmp_path: Path) -> None:
    from types import SimpleNamespace

    img = _write_test_png(tmp_path / "tiny_pad.png", width=20, height=20)
    store = ElementStore(db_path=tmp_path / "elem_p1_1.db")
    step = {"n": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> Any:
        step["n"] += 1
        if step["n"] == 1:
            qid = questions[0]["id"] if isinstance(questions, list) and questions else "t0"
            return SimpleNamespace(
                status="ok",
                answered_model="jev-1.16.0",
                answer={"model": "jev-1.16.0", "answers": {qid: {"noul": 0.95}}},
                fallback_reason=None,
            )
        answers: dict[str, Any] = {}
        for q in (questions or []):
            qk = q.get("id", "")
            qtype = q.get("type", "")
            if qtype == "box" or "box" in qk:
                # Box lies entirely in the 512x512 padding region (outside 20x20 unpadded tile).
                answers[qk] = {
                    "type": "box",
                    "box": {"top": 0.5, "bottom": 0.8, "left": 0.5, "right": 0.8},
                    "confidence": 0.96,
                }
            else:
                answers[qk] = {"noul": 0.95}
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            answer={"model": "jev-1.16.0", "answers": answers},
            fallback_reason=None,
        )

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack,
        min_tile_side=512,
    )
    handler = make_jev_vision_handler(pyramid, element_store=store)
    try:
        res = handler(
            "Submit",
            app_origin="app://p1-1",
            route_pattern="/",
            viewport_hash="ctx-p1-1",
            params={"image_path": str(img)},
        )
        assert res["abstained"] is True
        assert res["matches"] == []
        assert res["abstain_reason"] == "bbox_outside_tile"
        assert store.lookup_tier0(app_origin="app://p1-1", route_pattern="/", viewport_hash="ctx-p1-1", query="Submit") is None
    finally:
        store.close()


def test_p1_2_adapter_retries_capped_max_retries_zero(tmp_path: Path) -> None:
    img = _write_test_png(tmp_path / "retry_cap.png", width=100, height=100)
    seen_max_retries: list[Any] = []

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> Any:
        seen_max_retries.append(kwargs.get("max_retries"))
        raise RuntimeError("429 Too Many Requests")

    budget = VisionSearchBudget(max_requests=2, max_cost_usd=0.10, max_seconds=30.0)
    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack,
        min_tile_side=512,
    )
    with pytest.raises(RuntimeError, match="429"):
        pyramid.find_target(img, "Submit", budget=budget)
    assert len(seen_max_retries) <= budget.max_requests
    assert seen_max_retries == [0]


def test_p1_3_expired_deadline_or_kill_switch_during_final_request_fails_closed(tmp_path: Path) -> None:
    from types import SimpleNamespace

    img = _write_test_png(tmp_path / "deadline_ks.png", width=100, height=100)

    # (a) Kill-switch triggered during final request fails closed with no ElementStore write-back.
    store_ks = ElementStore(db_path=tmp_path / "elem_p1_3_ks.db")
    ks_state = {"tripped": False, "n": 0}
    seen_timeouts: list[Any] = []

    def fake_ask_pack_ks(state: Any = None, questions: Any = None, **kwargs: Any) -> Any:
        seen_timeouts.append(kwargs.get("timeout_s"))
        ks_state["n"] += 1
        if ks_state["n"] == 1:
            qid = questions[0]["id"] if isinstance(questions, list) and questions else "t0"
            return SimpleNamespace(
                status="ok",
                answered_model="jev-1.16.0",
                answer={"model": "jev-1.16.0", "answers": {qid: {"noul": 0.95}}},
                fallback_reason=None,
            )
        ks_state["tripped"] = True
        answers: dict[str, Any] = {}
        for q in (questions or []):
            qk = q.get("id", "")
            if q.get("type") == "box" or "box" in qk:
                answers[qk] = {
                    "type": "box",
                    "box": {"top": 0.2, "bottom": 0.5, "left": 0.2, "right": 0.5},
                    "confidence": 0.95,
                }
            else:
                answers[qk] = {"noul": 0.95}
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            answer={"model": "jev-1.16.0", "answers": answers},
            fallback_reason=None,
        )

    pyramid_ks = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack_ks,
        kill_switch_fn=lambda: ks_state["tripped"],
    )
    handler_ks = make_jev_vision_handler(pyramid_ks, element_store=store_ks)
    try:
        with pytest.raises(KillSwitchError):
            handler_ks(
                "Submit",
                app_origin="app://p1-3-ks",
                route_pattern="/",
                viewport_hash="ctx-p1-3-ks",
                params={"image_path": str(img), "budget": VisionSearchBudget(max_seconds=5.0)},
            )
        assert store_ks.lookup_tier0(app_origin="app://p1-3-ks", route_pattern="/", viewport_hash="ctx-p1-3-ks", query="Submit") is None
        assert all(isinstance(t, float) and 0.0 < t <= 5.0 for t in seen_timeouts)
    finally:
        store_ks.close()

    # (b) Expired deadline during final request fails closed with no ElementStore write-back.
    store_dl = ElementStore(db_path=tmp_path / "elem_p1_3_dl.db")
    dl_step = {"n": 0}

    def fake_ask_pack_dl(state: Any = None, questions: Any = None, **kwargs: Any) -> Any:
        dl_step["n"] += 1
        if dl_step["n"] == 1:
            qid = questions[0]["id"] if isinstance(questions, list) and questions else "t0"
            return SimpleNamespace(
                status="ok",
                answered_model="jev-1.16.0",
                answer={"model": "jev-1.16.0", "answers": {qid: {"noul": 0.95}}},
                fallback_reason=None,
            )
        time.sleep(0.06)
        answers: dict[str, Any] = {}
        for q in (questions or []):
            qk = q.get("id", "")
            if q.get("type") == "box" or "box" in qk:
                answers[qk] = {
                    "type": "box",
                    "box": {"top": 0.2, "bottom": 0.5, "left": 0.2, "right": 0.5},
                    "confidence": 0.95,
                }
            else:
                answers[qk] = {"noul": 0.95}
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            answer={"model": "jev-1.16.0", "answers": answers},
            fallback_reason=None,
        )

    pyramid_dl = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_ask_pack_dl,
    )
    handler_dl = make_jev_vision_handler(pyramid_dl, element_store=store_dl)
    try:
        with pytest.raises(BudgetExhaustedError):
            handler_dl(
                "Submit",
                app_origin="app://p1-3-dl",
                route_pattern="/",
                viewport_hash="ctx-p1-3-dl",
                params={"image_path": str(img), "budget": VisionSearchBudget(max_seconds=0.05)},
            )
        assert store_dl.lookup_tier0(app_origin="app://p1-3-dl", route_pattern="/", viewport_hash="ctx-p1-3-dl", query="Submit") is None
    finally:
        store_dl.close()


def test_p1_4_pool_scheduler_reconciles_actual_tier3_vision_cost(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from fractalpus.cul.pool_scheduler import PoolScheduler

    store = ElementStore(db_path=tmp_path / "elem_p1_4.db")
    pool = PoolScheduler(db_path=tmp_path / "pool_p1_4.db", paid_budget_usd=1.00)
    try:
        def fake_vision_handler(query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "matches": [
                    {
                        "query": query,
                        "bbox_px": (10, 10, 20, 20),
                        "bbox_norm": (0.1, 0.3, 0.1, 0.3),
                        "confidence": 0.95,
                        "noul": 0.95,
                        "tile_id": "tile_r0c0",
                    }
                ],
                "abstained": False,
                "abstain_reason": None,
                "estimated_cost_usd": 0.05,
            }

        router = CulModalityRouter(
            element_store=store,
            native_bridge=SimpleNamespace(validate_origin=lambda o: o),
            pool_scheduler=pool,
            vision_handler=fake_vision_handler,
        )
        res = router.route("Submit", app_origin="app://p1-4", allow_free_tiers=False, allow_vision=True)
        assert res.success is True
        assert res.selected_tier == CulTier.VISION_FALLBACK
        assert res.stats.estimated_cost_usd == pytest.approx(0.05)
        assert pool.stats()["paid_spent_usd"] == pytest.approx(0.05)
    finally:
        pool.close()
        store.close()


def test_p1_5_vision_abstention_returns_declined_and_not_success(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from fractalpus.cul.modality_router import make_modality_router_adapters
    from fractalpus.cul.pool_scheduler import PoolScheduler
    from fractalpus.modality_router import ModalityOutcome, ModalityRouteRequest, ModalityTier

    store = ElementStore(db_path=tmp_path / "elem_p1_5.db")
    pool = PoolScheduler(db_path=tmp_path / "pool_p1_5.db", paid_budget_usd=1.00)
    try:
        def fake_abstain_vision(query: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "matches": [],
                "abstained": True,
                "abstain_reason": "no_confident_match",
                "estimated_cost_usd": 0.004,
            }

        router = CulModalityRouter(
            element_store=store,
            native_bridge=SimpleNamespace(validate_origin=lambda o: o),
            pool_scheduler=pool,
            vision_handler=fake_abstain_vision,
        )
        cul_res = router.route("Submit", app_origin="app://p1-5", allow_free_tiers=False, allow_vision=True)
        assert cul_res.success is False
        assert cul_res.selected_tier is None

        adapters = make_modality_router_adapters(router)
        req = ModalityRouteRequest(
            task_id="task-p1-5",
            action="click",
            params={"query": "Submit", "app_origin": "app://p1-5"},
        )
        attempt = adapters[ModalityTier.CUL_DIRTY_TILE_VISION](req)
        assert attempt.outcome == ModalityOutcome.DECLINED
        assert attempt.reason == "no_confident_match"
        assert attempt.cost_units == pytest.approx(0.004)
    finally:
        pool.close()
        store.close()


# ---------------------------------------------------------------------------
# 16. R7 Visual QA upgrades: dHash short-circuit, v2/v3 signature, provenance
# ---------------------------------------------------------------------------


def _make_gradient_png(width: int = 36, height: int = 32, *, noise: int = 0, invert: bool = False) -> bytes:
    rgb = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            base = int((x / max(1, width - 1)) * 220)
            if invert:
                base = 220 - base
            val = max(0, min(255, base + (noise if (x + y) % 2 == 0 else -noise)))
            off = (y * width + x) * 3
            rgb[off] = val
            rgb[off + 1] = val
            rgb[off + 2] = val
    return encode_png_rgb(width, height, bytes(rgb))


def test_dhash_determinism_validation_and_short_circuit() -> None:
    from fractalpus.cul.jev_vision_pyramid import (
        compute_dhash_64,
        dhash_hamming_distance,
        should_short_circuit_frames,
    )

    frame_a = _make_gradient_png(36, 32, noise=0)
    frame_a_noise = _make_gradient_png(36, 32, noise=3)
    frame_b = _make_gradient_png(36, 32, invert=True)

    # Determinism (stdlib)
    h1 = compute_dhash_64(frame_a, force_stdlib=True)
    h2 = compute_dhash_64(frame_a, force_stdlib=True)
    assert h1 == h2
    assert len(h1) == 16
    assert h1 == h1.lower()

    # Hamming validation
    assert dhash_hamming_distance(h1, h2) == 0
    for bad in ("", "1234", "g" * 16, "0" * 15, "0" * 17):
        with pytest.raises(ValueError):
            dhash_hamming_distance(bad, h1)
        with pytest.raises(ValueError):
            dhash_hamming_distance(h1, bad)

    # Exact SHA-256 short-circuit still computes deterministic dHash metadata
    skip_exact, reason_exact, meta_exact = should_short_circuit_frames(frame_a, frame_a, force_stdlib=True)
    assert skip_exact is True
    assert reason_exact == "exact_sha256_match"
    assert meta_exact["prev_dhash"] == h1
    assert meta_exact["curr_dhash"] == h1
    assert meta_exact["dhash_hamming"] == 0

    # Near-match AA/noise short-circuit via dHash
    skip_near, reason_near, meta_near = should_short_circuit_frames(
        frame_a, frame_a_noise, dhash_max_hamming=4, force_stdlib=True
    )
    assert skip_near is True
    assert reason_near == "dhash_near_match"
    assert meta_near["prev_sha256"] != meta_near["curr_sha256"]
    assert meta_near["dhash_hamming"] <= 4

    # Distinct frames do NOT short-circuit
    skip_diff, reason_diff, meta_diff = should_short_circuit_frames(
        frame_a, frame_b, dhash_max_hamming=4, force_stdlib=True
    )
    assert skip_diff is False
    assert reason_diff == "frame_changed"
    assert meta_diff["dhash_hamming"] > 4


def test_find_target_prev_image_short_circuit_zero_requests(tmp_path: Path) -> None:
    frame_a = _make_gradient_png(36, 32, noise=0)
    frame_a_noise = _make_gradient_png(36, 32, noise=2)
    calls = {"count": 0}

    def fake_ask_pack(state: Any = None, questions: Any = None, **kwargs: Any) -> dict[str, Any]:
        calls["count"] += 1
        return {"answers": {}, "model": "jev-1.16.0"}

    pyramid = JevVisualPyramid(coarse_grid=(1, 1), ask_pack_fn=fake_ask_pack)

    res_exact = pyramid.find_target(frame_a, "Submit", prev_image=frame_a, force_stdlib=True)
    assert res_exact.abstained is True
    assert res_exact.abstain_reason == "exact_sha256_match"
    assert res_exact.requests_made == 0
    assert res_exact.estimated_cost_usd == 0.0
    assert res_exact.cost_usd_est == 0.0
    assert calls["count"] == 0

    res_near = pyramid.find_target(
        frame_a_noise, "Submit", prev_image=frame_a, dhash_max_hamming=4, force_stdlib=True
    )
    assert res_near.abstained is True
    assert res_near.abstain_reason == "dhash_near_match"
    assert res_near.requests_made == 0
    assert res_near.estimated_cost_usd == 0.0
    assert res_near.cost_usd_est == 0.0
    assert calls["count"] == 0


def test_ask_pack_v2_and_v3_signature_compatibility() -> None:
    frame = _make_gradient_png(24, 24)
    v2_seen: list[dict[str, Any]] = []

    # v2: explicit params, NO parent_event_id / conversation_id / **kwargs
    def fake_v2(
        state: Any,
        questions: Any,
        *,
        assets: Any = None,
        enable_images: bool = False,
        model: str = "",
        base_url: str = "",
        timeout_s: float | None = None,
        max_retries: int = 0,
        caller_scope: str = "",
    ) -> dict[str, Any]:
        v2_seen.append(
            {
                "caller_scope": caller_scope,
                "enable_images": enable_images,
                "max_retries": max_retries,
                "assets_len": len(assets or {}),
            }
        )
        return {"answers": {q["id"]: {"noul": 0.1} for q in questions}, "model": "jev-v2"}

    p_v2 = JevVisualPyramid(coarse_grid=(1, 1), ask_pack_fn=fake_v2)
    res_v2 = p_v2.find_target(
        frame,
        "Button",
        caller_scope="custom.scope",
        parent_event_id="evt-123",
        conversation_id="conv-456",
        force_stdlib=True,
    )
    assert res_v2.requests_made == 1
    assert v2_seen[0]["caller_scope"] == "custom.scope"
    assert v2_seen[0]["enable_images"] is True
    assert v2_seen[0]["max_retries"] == 0

    # v3: accepts caller_scope, parent_event_id, conversation_id
    v3_seen: list[dict[str, Any]] = []

    def fake_v3(
        state: Any,
        questions: Any,
        *,
        assets: Any = None,
        enable_images: bool = False,
        model: str = "",
        base_url: str = "",
        timeout_s: float | None = None,
        max_retries: int = 0,
        caller_scope: str = "",
        parent_event_id: str | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        v3_seen.append(
            {
                "caller_scope": caller_scope,
                "parent_event_id": parent_event_id,
                "conversation_id": conversation_id,
            }
        )
        return {"answers": {q["id"]: {"noul": 0.1} for q in questions}, "model": "jev-v3"}

    p_v3 = JevVisualPyramid(coarse_grid=(1, 1), ask_pack_fn=fake_v3)
    res_v3 = p_v3.find_target(
        frame,
        "Button",
        caller_scope="custom.v3",
        parent_event_id="evt-789",
        conversation_id="conv-012",
        force_stdlib=True,
    )
    assert res_v3.requests_made == 1
    assert v3_seen[0] == {
        "caller_scope": "custom.v3",
        "parent_event_id": "evt-789",
        "conversation_id": "conv-012",
    }


def test_provenance_propagation_and_honest_unknown_cost() -> None:
    import hashlib
    from types import SimpleNamespace

    frame = _make_gradient_png(20, 15)
    step = {"n": 0}

    def fake_with_provenance(state: Any, questions: Any, **kwargs: Any) -> Any:
        step["n"] += 1
        if step["n"] == 1:
            return SimpleNamespace(
                status="ok",
                answered_model="jev-1.16.0",
                answer={"answers": {q["id"]: {"noul": 0.9} for q in questions}},
                call_id="call-coarse-1",
                parent_event_id="parent-1",
                input_tokens=1000,
                output_tokens=200,
                latency_ms=42.5,
                cost_usd_est=0.0012,
                state_digest="sd-1",
                judgment_key="jk-1",
                cache_hit=False,
                fallback_reason=None,
                error_code=None,
            )
        answers = {}
        for q in questions:
            if q["type"] == "box":
                answers[q["id"]] = {"top": 0.0, "bottom": 0.02, "left": 0.0, "right": 0.02, "confidence": 0.9}
            else:
                answers[q["id"]] = {"noul": 0.9}
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            answer={"answers": answers},
            call_id="call-zoom-2",
            parent_event_id="parent-1",
            input_tokens=500,
            output_tokens=100,
            latency_ms=31.0,
            cost_usd_est=0.0008,
            state_digest="sd-2",
            judgment_key="jk-2",
            cache_hit=True,
            fallback_reason=None,
            error_code=None,
        )

    pyramid = JevVisualPyramid(
        coarse_grid=(1, 1),
        overlap_ratio=0.0,
        ask_pack_fn=fake_with_provenance,
        min_tile_side=512,
    )
    res = pyramid.find_target(frame, "Icon", force_stdlib=True)
    assert res.requests_made == 2
    assert res.call_id == "call-zoom-2"
    assert res.input_tokens == 1500
    assert res.output_tokens == 300
    assert res.cost_usd_est == pytest.approx(0.0020)
    assert res.estimated_cost_usd == pytest.approx(0.0020)
    assert len(res.vision_receipts) == res.requests_made
    assert res.vision_receipts[0]["call_id"] == "call-coarse-1"
    assert res.vision_receipts[1]["cache_hit"] is True

    # Verify image_digests record raw PNG sha256 and padded_from_px metadata
    assert len(res.image_digests) == res.requests_made
    for digest in res.image_digests:
        assert digest["width_px"] == 512
        assert digest["height_px"] == 512
        assert digest["padded_from_px"] == [20, 15]
        assert digest["tile_bbox_px"] == [0, 0, 20, 15]
        assert len(digest["sha256"]) == 64
        assert digest["bytes"] > 0

    # Verify raw-byte sha256 matches actual base64 asset sent
    seen_assets: dict[str, bytes] = {}

    def fake_unknown_cost(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        for k, v in (kwargs.get("assets") or {}).items():
            seen_assets[k] = base64.b64decode(v["data_base64"])
        return {"answers": {q["id"]: {"noul": 0.1} for q in questions}, "model": "jev-test"}

    pyramid_unknown = JevVisualPyramid(
        coarse_grid=(1, 1), min_tile_side=0, ask_pack_fn=fake_unknown_cost
    )
    res_unknown = pyramid_unknown.find_target(frame, "Missing", force_stdlib=True)
    assert res_unknown.requests_made == 1
    assert res_unknown.cost_usd_est is None
    assert res_unknown.estimated_cost_usd == 0.0
    assert res_unknown.call_id is None
    digest0 = res_unknown.image_digests[0]
    assert digest0["sha256"] == hashlib.sha256(seen_assets[digest0["path_or_label"]]).hexdigest()
    assert digest0["padded_from_px"] is None


def test_token_rate_cost_estimate_fallback() -> None:
    from types import SimpleNamespace
    from fractalpus.cul.jev_vision_pyramid import (
        DEFAULT_INPUT_USD_PER_MTOK,
        DEFAULT_OUTPUT_USD_PER_MTOK,
    )

    frame = _make_gradient_png(24, 24)

    def fake_tokens_only(state: Any, questions: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            status="ok",
            answered_model="jev-1.16.0",
            answer={"answers": {q["id"]: {"noul": 0.1} for q in questions}},
            call_id="call-tok-1",
            input_tokens=2_000_000,
            output_tokens=500_000,
            cost_usd_est=None,
        )

    pyramid = JevVisualPyramid(coarse_grid=(1, 1), ask_pack_fn=fake_tokens_only)
    res = pyramid.find_target(frame, "Button", force_stdlib=True)
    expected = (
        2_000_000 * DEFAULT_INPUT_USD_PER_MTOK + 500_000 * DEFAULT_OUTPUT_USD_PER_MTOK
    ) / 1_000_000.0
    assert res.cost_usd_est == pytest.approx(expected)
    assert res.estimated_cost_usd == pytest.approx(expected)
    assert res.input_tokens == 2_000_000
    assert res.output_tokens == 500_000
