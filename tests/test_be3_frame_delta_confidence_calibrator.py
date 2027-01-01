"""Tests for multimodal frame-delta confidence calibrator and visual_gate integration."""

from __future__ import annotations

import json
import math
import struct
import zlib
from pathlib import Path

import pytest

from fractalpus.multimodal_qa.frame_delta_confidence_calibrator import (
    SCHEMA_VERSION,
    calibrate_frame_delta_confidence,
)
from fractalpus.multimodal_qa.visual_gate import grade_visual_frame_pair


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_rgb_png(width: int, height: int, rows: list[list[tuple[int, int, int]]]) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = bytearray()
    for row in rows:
        raw.append(0)
        for r, g, b in row:
            raw.extend((r & 0xFF, g & 0xFF, b & 0xFF))
    idat = zlib.compress(bytes(raw))
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def test_noise_floor_suppression_keeps_confidence_low() -> None:
    res = calibrate_frame_delta_confidence(
        0.002,
        0.002,
        noise_floor_ratio=0.005,
        noise_floor_mad=0.005,
        raw_confidence=0.95,
        provenance="synthetic_render",
    )
    assert res.calibrated is True
    assert res.above_noise_floor is False
    assert res.status == "fail"
    assert res.decision == "hold"
    assert res.calibrated_confidence <= 0.25
    assert res.verification_tier == "unit_verified"
    assert "signal_below_noise_floor" in res.issues


def test_clear_above_floor_delta_high_confidence_and_honest_tier() -> None:
    res_synth = calibrate_frame_delta_confidence(
        0.15,
        0.12,
        noise_floor_ratio=0.005,
        noise_floor_mad=0.005,
        provenance="synthetic_render",
    )
    assert res_synth.calibrated is True
    assert res_synth.above_noise_floor is True
    assert res_synth.status == "pass"
    assert res_synth.decision == "act"
    assert res_synth.calibrated_confidence > 0.9
    assert res_synth.verification_tier == "unit_verified"

    res_live = calibrate_frame_delta_confidence(
        0.15,
        0.12,
        noise_floor_ratio=0.005,
        noise_floor_mad=0.005,
        provenance="local_ephemeral_only",
    )
    assert res_live.above_noise_floor is True
    assert res_live.calibrated_confidence > 0.9
    assert res_live.verification_tier == "live_verified"


@pytest.mark.parametrize(
    ("ratio", "mad", "raw_conf"),
    [
        (None, 0.05, None),
        (0.05, None, None),
        (math.nan, 0.05, None),
        (0.05, math.inf, None),
        (-0.01, 0.05, None),
        (1.5, 0.05, None),
        (0.05, -0.02, None),
        (0.05, 0.05, math.nan),
        (0.05, 0.05, 1.2),
    ],
)
def test_invalid_metrics_fail_closed(
    ratio: float | None,
    mad: float | None,
    raw_conf: float | None,
) -> None:
    res = calibrate_frame_delta_confidence(
        ratio,
        mad,
        raw_confidence=raw_conf,
        provenance="local_ephemeral_only",
    )
    assert res.calibrated is False
    assert res.status == "hold"
    assert res.decision == "hold"
    assert res.calibrated_confidence == 0.0
    assert res.verification_tier == "unit_verified"
    assert len(res.issues) >= 1


def test_atomic_receipt_write_and_privacy_scrubbing(tmp_path: Path) -> None:
    receipt_file = tmp_path / "cal_receipt.json"
    home_like = "C:" + "\\" + "Users" + "\\" + "example_person" + "\\" + "work"
    res = calibrate_frame_delta_confidence(
        0.1,
        0.08,
        provenance=f"unknown:{home_like}",
        receipt_path=receipt_file,
    )
    assert receipt_file.is_file()
    payload = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["verification_tier"] == "unit_verified"
    assert payload["calibrated_confidence"] == res.calibrated_confidence
    assert "example_person" not in json.dumps(payload)


def test_grade_visual_frame_pair_integration_with_receipt(tmp_path: Path) -> None:
    before_path = tmp_path / "before.png"
    after_path = tmp_path / "after.png"
    receipt_path = tmp_path / "frame_pair_cal.json"

    # Left half dark, right half light (non-blank)
    before_rows = [[(20, 20, 20) if x < 8 else (220, 220, 220) for x in range(16)] for _ in range(16)]
    # Flip middle block so there is a strong frame delta
    after_rows = [
        [(200, 200, 200) if x < 8 else (40, 40, 40) for x in range(16)]
        for _ in range(16)
    ]
    before_path.write_bytes(_make_rgb_png(16, 16, before_rows))
    after_path.write_bytes(_make_rgb_png(16, 16, after_rows))

    result = grade_visual_frame_pair(
        before_path,
        after_path,
        provenance="synthetic_render",
        noise_floor_ratio=0.01,
        noise_floor_mad=0.01,
        receipt_path=receipt_path,
    )
    assert result["ok"] is True
    assert result["status"] == "PASS"
    assert "confidence_calibration" in result
    cal = result["confidence_calibration"]
    assert cal["above_noise_floor"] is True
    assert cal["calibrated_confidence"] > 0.9
    assert cal["verification_tier"] == "unit_verified"

    assert receipt_path.is_file()
    saved = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == SCHEMA_VERSION
    assert saved["above_noise_floor"] is True
