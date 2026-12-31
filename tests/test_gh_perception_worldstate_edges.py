"""Behavioral edge tests for Ghost Hands perception & world-state hardening."""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from fractalpus.ghost_hands.perception import (
    AxElement,
    build_som_index,
    encode_png,
    ground_with_hosted_jev,
    unmap_jev_box_to_px,
    validate_captured_frame,
)
from fractalpus.ghost_hands.seat_runtime import CapturedFrame
from fractalpus.ghost_hands.world_state import (
    WorldStateFabric,
    _normalize_bbox,
    _percentile_95,
)


def _make_valid_frame(width: int = 4, height: int = 4) -> CapturedFrame:
    import hashlib

    pixels = bytes([10, 20, 30, 255] * (width * height))
    png = encode_png(width, height, pixels, channels=4)
    sha = hashlib.sha256(png).hexdigest()
    return CapturedFrame(
        png_bytes=png,
        width=width,
        height=height,
        seat_id="seat-0",
        surface_kind="desktop",
        timestamp_ns=1_000_000,
        frame_sha256=sha,
        origin_px=(0, 0),
        dpi_scale=1.0,
    )


class TestPerceptionValidationEdges:
    """Fail-closed validation tests for perception.py."""

    @pytest.mark.parametrize("bad_dim", [True, False, 0, -1, 1.5])
    def test_encode_png_rejects_invalid_dimensions(self, bad_dim: Any) -> None:
        pixels = b"\x00" * 16
        with pytest.raises((TypeError, ValueError)):
            encode_png(bad_dim, 2, pixels, channels=4)
        with pytest.raises((TypeError, ValueError)):
            encode_png(2, bad_dim, pixels, channels=4)

    @pytest.mark.parametrize("bad_ch", [True, False, 2, 5])
    def test_encode_png_rejects_invalid_channels(self, bad_ch: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            encode_png(1, 1, b"\x00\x00\x00\xff", channels=bad_ch)

    @pytest.mark.parametrize("bad_coord", [math.nan, math.inf, -math.inf, True, "10"])
    def test_build_som_index_rejects_bad_bbox_coords(self, bad_coord: Any) -> None:
        frame = _make_valid_frame()
        elem = AxElement(
            element_id="e1",
            role="button",
            name="Save",
            bbox=(0, 0, bad_coord, 10),
        )
        with pytest.raises((TypeError, ValueError)):
            build_som_index(frame, [elem])

    @pytest.mark.parametrize(
        "bad_frame",
        [
            (math.nan, 0.0, 1.0, 1.0),
            (0.0, math.inf, 1.0, 1.0),
            (0.0, 0.0, -math.inf, 1.0),
            (0.0, 0.0, 1.0, True),
        ],
    )
    def test_unmap_jev_box_rejects_invalid_content_frame(
        self, bad_frame: tuple[Any, Any, Any, Any]
    ) -> None:
        box = {"left": 0.1, "right": 0.5, "top": 0.1, "bottom": 0.5}
        with pytest.raises((TypeError, ValueError)):
            unmap_jev_box_to_px(box, bad_frame, (100, 100))

    @pytest.mark.parametrize("bad_size", [(True, 100), (100, False), (100.5, 100)])
    def test_unmap_jev_box_rejects_invalid_orig_size(
        self, bad_size: tuple[Any, Any]
    ) -> None:
        box = {"left": 0.1, "right": 0.5, "top": 0.1, "bottom": 0.5}
        with pytest.raises((TypeError, ValueError)):
            unmap_jev_box_to_px(box, (0.0, 0.0, 1.0, 1.0), bad_size)

    def test_unmap_jev_box_returns_zero_on_non_positive_dims(self) -> None:
        box = {"left": 0.1, "right": 0.5, "top": 0.1, "bottom": 0.5}
        assert unmap_jev_box_to_px(box, (0.0, 0.0, 0.0, 1.0), (100, 100)) == (0, 0, 0, 0)
        assert unmap_jev_box_to_px(box, (0.0, 0.0, 1.0, 1.0), (0, 100)) == (0, 0, 0, 0)

    def test_ground_with_hosted_jev_rejects_non_dict_response(self) -> None:
        frame = _make_valid_frame()
        with pytest.raises(TypeError):
            ground_with_hosted_jev(frame, "ok", transport=lambda _p: ["bad"])  # type: ignore[arg-type,return-value]

    @pytest.mark.parametrize(
        "payload",
        [
            {"confidence": math.nan},
            {"confidence": math.inf},
            {"confidence": True},
            {"target_mark_id": True},
            {"latency_ms": -1.0},
            {"latency_ms": math.nan},
            {"usage": {"input_tokens": True}},
            {"usage": {"output_tokens": -5}},
            {"answers": {"present": {"noul": math.inf}}},
        ],
    )
    def test_ground_with_hosted_jev_rejects_malformed_response_fields(
        self, payload: dict[str, Any]
    ) -> None:
        frame = _make_valid_frame()
        with pytest.raises((TypeError, ValueError)):
            ground_with_hosted_jev(frame, "ok", transport=lambda _p: payload)

    def test_ground_with_hosted_jev_valid_receipt(self) -> None:
        frame = _make_valid_frame()
        receipt = ground_with_hosted_jev(
            frame,
            "Save button",
            transport=lambda _p: {
                "target_mark_id": 1,
                "confidence": 0.92,
                "latency_ms": 12.5,
                "usage": {"input_tokens": 100, "output_tokens": 10},
                "answers": {
                    "present": {"noul": 0.95},
                    "locate": {
                        "box": {"left": 0.25, "right": 0.75, "top": 0.25, "bottom": 0.75}
                    },
                },
            },
        )
        assert receipt.execution_kind == "hosted_api"
        assert receipt.target_mark_id == 1
        assert math.isclose(receipt.confidence, 0.92)
        assert math.isclose(receipt.noul_probability, 0.95)
        assert receipt.input_tokens == 100
        assert receipt.output_tokens == 10

    def test_validate_captured_frame_rejects_non_finite_dpi(self) -> None:
        base = _make_valid_frame()
        bad = CapturedFrame(
            png_bytes=base.png_bytes,
            width=base.width,
            height=base.height,
            seat_id=base.seat_id,
            surface_kind=base.surface_kind,
            timestamp_ns=base.timestamp_ns,
            frame_sha256=base.frame_sha256,
            origin_px=base.origin_px,
            dpi_scale=math.nan,
        )
        res = validate_captured_frame(bad)
        assert not res.ok
        assert "invalid_dpi_scale" in res.reasons


class TestWorldStateValidationEdges:
    """Fail-closed validation tests for world_state.py."""

    @pytest.mark.parametrize(
        "bad_bbox",
        [
            (True, 0, 10, 10),
            (0, math.nan, 10, 10),
            (0, 0, math.inf, 10),
            {"x1": 0, "y1": 0, "x2": -math.inf, "y2": 10},
            {"x": 0, "y": 0, "w": True, "h": 10},
        ],
    )
    def test_normalize_bbox_rejects_invalid_coords(self, bad_bbox: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            _normalize_bbox(bad_bbox)

    @pytest.mark.parametrize("bad_sample", [math.nan, math.inf, -math.inf, True])
    def test_percentile_95_rejects_non_finite_or_bool(self, bad_sample: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            _percentile_95([1.0, bad_sample, 2.0])

    @pytest.mark.parametrize("bad_ttl", [math.nan, math.inf, -1.0, True])
    def test_init_rejects_invalid_default_ttl(self, tmp_path: Path, bad_ttl: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            WorldStateFabric(storage_dir=tmp_path / "ws", default_ttl_s=bad_ttl)

    @pytest.mark.parametrize("bad_cost", [math.nan, math.inf, -0.1, False])
    def test_init_rejects_invalid_cost(self, tmp_path: Path, bad_cost: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            WorldStateFabric(storage_dir=tmp_path / "ws", estimated_hosted_cost_usd=bad_cost)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"confidence": math.nan},
            {"confidence": 1.5},
            {"confidence": -0.1},
            {"confidence": True},
            {"pixel_delta": math.inf},
            {"pixel_delta": -0.01},
            {"pixel_delta": True},
            {"ttl_s": math.nan},
            {"ttl_s": math.inf},
            {"ttl_s": True},
        ],
    )
    def test_record_discovery_rejects_invalid_numerics(
        self, tmp_path: Path, kwargs: dict[str, Any]
    ) -> None:
        fabric = WorldStateFabric(storage_dir=tmp_path / "ws")
        try:
            with pytest.raises((TypeError, ValueError)):
                fabric.record_discovery("app", "click_ok", (0, 0, 10, 10), {"op": "click"}, **kwargs)
        finally:
            fabric.close()

    def test_load_index_skips_corrupted_rows(self, tmp_path: Path) -> None:
        ws_dir = tmp_path / "ws"
        fabric = WorldStateFabric(storage_dir=ws_dir)
        fabric.record_discovery("app", "good", (1, 2, 3, 4), {"op": "click"}, confidence=0.8)
        fabric.close()

        db_path = ws_dir / "world_state.sqlite3"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                INSERT INTO world_state_entries VALUES (
                    'app', 'bad_bbox', '[true, 0, 10, 10]', '{}', 'a', 'g2',
                    0.5, 0.0, NULL, '{}', 100.0, 100.0, NULL, 0, 0
                )
                """
            )
            conn.execute(
                """
                INSERT INTO world_state_entries VALUES (
                    'app', 'bad_conf', '[0, 0, 10, 10]', '{}', 'a', 'g2',
                    1e999, 0.0, NULL, '{}', 100.0, 100.0, NULL, 0, 0
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

        reloaded = WorldStateFabric(storage_dir=ws_dir)
        try:
            assert reloaded.lookup("app", "good") is not None
            assert reloaded.lookup("app", "bad_bbox") is None
            assert reloaded.lookup("app", "bad_conf") is None
        finally:
            reloaded.close()
