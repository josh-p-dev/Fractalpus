"""Deterministic unit tests for >= 512x512 RGB PNG auto-padding in JevVisualPyramid."""

from __future__ import annotations

import base64
import hashlib
import struct
from typing import Any

from fractalpus.cul.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    encode_png_rgb,
    pad_png_min_size,
    project_bbox_to_full_frame,
)


def _parse_png_ihdr(png_bytes: bytes) -> tuple[int, int, int, int]:
    """Return (width, height, bit_depth, color_type) from a PNG byte string."""
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    length, chunk_type = struct.unpack(">I4s", png_bytes[8:16])
    assert chunk_type == b"IHDR" and length == 13
    width, height, bit_depth, color_type, _c, _f, _i = struct.unpack(
        ">IIBBBBB", png_bytes[16:29]
    )
    return width, height, bit_depth, color_type


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int] = (200, 30, 40)) -> bytes:
    pixels = bytes(rgb) * (width * height)
    return encode_png_rgb(width, height, pixels)


def test_default_min_tile_side_is_512_even_with_custom_ask_pack_fn() -> None:
    def _dummy_ask(_state: dict[str, Any], _questions: list[dict[str, Any]], **_kw: Any) -> dict[str, Any]:
        return {"answers": {}}

    pyramid = JevVisualPyramid(ask_pack_fn=_dummy_ask)
    assert pyramid.min_tile_side == 512


def test_pad_png_min_size_64x64_and_256x128() -> None:
    for orig_w, orig_h in ((64, 64), (256, 128)):
        raw = _make_solid_png(orig_w, orig_h)
        padded, pw, ph = pad_png_min_size(raw, min_side=512, force_stdlib=True)
        assert pw == 512 and ph == 512
        ihdr_w, ihdr_h, bit_depth, color_type = _parse_png_ihdr(padded)
        assert (ihdr_w, ihdr_h, bit_depth, color_type) == (512, 512, 8, 2)


def test_pad_png_min_size_passthrough_for_large_image() -> None:
    raw = _make_solid_png(600, 512)
    out, out_w, out_h = pad_png_min_size(raw, min_side=512, force_stdlib=True)
    assert out == raw
    assert (out_w, out_h) == (600, 512)


def test_project_bbox_to_full_frame_with_padded_size() -> None:
    # A 128x64 tile at (10, 20) padded to 512x512.
    # Normalized box [0, 0.125, 0, 0.25] relative to 512x512 -> (0..128, 0..64) in tile -> full tile.
    bbox_px, bbox_norm = project_bbox_to_full_frame(
        (0.0, 0.125, 0.0, 0.25),
        (10, 20, 128, 64),
        (1000, 1000),
        padded_size=(512, 512),
    )
    assert bbox_px == (10, 20, 128, 64)
    assert bbox_norm == (0.02, 0.084, 0.01, 0.138)

    # Box extending into right/bottom padding should clamp to the unpadded tile region.
    clamped_px, _clamped_norm = project_bbox_to_full_frame(
        (0.0, 0.9, 0.0, 0.9),
        (10, 20, 128, 64),
        (1000, 1000),
        padded_size=(512, 512),
    )
    assert clamped_px == (10, 20, 128, 64)

    # Backward compatibility when padded_size is None: scale by tile (tw, th).
    compat_px, _compat_norm = project_bbox_to_full_frame(
        (0.0, 0.5, 0.0, 0.5),
        (10, 20, 128, 64),
        (1000, 1000),
    )
    assert compat_px == (10, 20, 64, 32)


def test_find_target_pads_small_tiles_and_matches_digests() -> None:
    # 64x64 image with a 1x1 grid produces a single 64x64 tile padded to 512x512.
    img = _make_solid_png(64, 64)
    captured_assets: list[dict[str, dict[str, str]]] = []

    def _mock_ask_pack(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        *,
        assets: dict[str, dict[str, str]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        captured_assets.append(dict(assets))
        answers: dict[str, Any] = {}
        for q in questions:
            if q["type"] == "noul":
                answers[q["id"]] = {"noul": 0.95}
            elif q["type"] == "box":
                # (0..0.125) on 512x512 maps exactly to (0..64) on the unpadded 64x64 frame.
                answers[q["id"]] = {
                    "top": 0.0,
                    "bottom": 0.125,
                    "left": 0.0,
                    "right": 0.125,
                    "confidence": 0.9,
                }
        return {"model": "jev-1.16.0", "answers": answers}

    pyramid = JevVisualPyramid(
        ask_pack_fn=_mock_ask_pack,
        coarse_grid=(1, 1),
        default_budget=VisionSearchBudget(max_requests=4, max_tiles=4, max_cost_usd=1.0),
    )
    result = pyramid.find_target(img, "red square", force_stdlib=True)

    assert not result.abstained
    assert len(result.matches) == 1
    assert result.matches[0].bbox_px == (0, 0, 64, 64)
    assert len(captured_assets) == 2  # Stage 1 coarse + Stage 2 zoom

    asset_map: dict[str, bytes] = {}
    for batch in captured_assets:
        for key, asset in batch.items():
            decoded = base64.b64decode(asset["data_base64"])
            w, h, bit_depth, color_type = _parse_png_ihdr(decoded)
            assert w >= 512 and h >= 512
            assert bit_depth == 8 and color_type == 2
            asset_map[key] = decoded

    assert len(result.image_digests) == 2
    for digest in result.image_digests:
        raw_sent = asset_map[digest["path_or_label"]]
        assert digest["sha256"] == hashlib.sha256(raw_sent).hexdigest()
        assert digest["bytes"] == len(raw_sent)
        assert digest["width_px"] == 512 and digest["height_px"] == 512
        assert digest["padded_from_px"] == [64, 64]


def test_inspect_visual_defects_passthrough_and_padding() -> None:
    # 256x128 padded to 512x512 in inspect_visual_defects.
    small_img = _make_solid_png(256, 128)
    seen_small: dict[str, bytes] = {}

    def _mock_small(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        *,
        assets: dict[str, dict[str, str]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        for k, a in assets.items():
            seen_small[k] = base64.b64decode(a["data_base64"])
        answers: dict[str, Any] = {}
        for q in questions:
            if q["type"] == "noul":
                answers[q["id"]] = {"noul": 0.9}
            else:
                # 0..0.5 of 512 = 0..256 (x), 0..0.25 of 512 = 0..128 (y)
                answers[q["id"]] = {
                    "top": 0.0,
                    "bottom": 0.25,
                    "left": 0.0,
                    "right": 0.5,
                    "confidence": 0.85,
                    "severity": "high",
                    "label": "clip",
                }
        return {"model": "jev-1.16.0", "answers": answers}

    p_small = JevVisualPyramid(ask_pack_fn=_mock_small, coarse_grid=(1, 1))
    r_small = p_small.inspect_visual_defects(small_img, "clipping", force_stdlib=True)
    assert not r_small.abstained
    assert r_small.matches[0].bbox_px == (0, 0, 256, 128)
    for d in r_small.image_digests:
        raw = seen_small[d["path_or_label"]]
        w, h, _bd, ct = _parse_png_ihdr(raw)
        assert w >= 512 and h >= 512 and ct == 2
        assert d["sha256"] == hashlib.sha256(raw).hexdigest()
        assert d["padded_from_px"] == [256, 128]

    # 512x512 passes through unpadded with identical bytes and padded_from_px is None.
    large_img = _make_solid_png(512, 512)
    seen_large: dict[str, bytes] = {}

    def _mock_large(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        *,
        assets: dict[str, dict[str, str]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        for k, a in assets.items():
            seen_large[k] = base64.b64decode(a["data_base64"])
        return {
            "model": "jev-1.16.0",
            "answers": {q["id"]: {"noul": 0.0} for q in questions},
        }

    p_large = JevVisualPyramid(ask_pack_fn=_mock_large, coarse_grid=(1, 1))
    r_large = p_large.inspect_visual_defects(large_img, "overlap", force_stdlib=True)
    assert r_large.abstained
    assert len(r_large.image_digests) == 1
    d_large = r_large.image_digests[0]
    assert d_large["padded_from_px"] is None
    assert d_large["width_px"] == 512 and d_large["height_px"] == 512
    assert d_large["sha256"] == hashlib.sha256(seen_large[d_large["path_or_label"]]).hexdigest()
