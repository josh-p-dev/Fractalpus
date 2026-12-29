"""Blind-council red-team tests for fractalpus.multimodal_qa.modality_true_ux_judge.

All PNG and WAV fixtures are generated strictly in-memory or under pytest ``tmp_path``
with zero real desktop screenshots and zero machine-local paths.
"""

from __future__ import annotations

import ast
import inspect
import math
import random
import struct
import time
import wave
import zlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.cul.gta1_grounding_judge import (
    MonitorDpiGeometry,
    RoiNormMilli,
    roi_norm_milli_to_px_box,
    verify_redacted_regions_black,
)
from fractalpus.multimodal_qa import modality_true_ux_judge as mod
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    ExpectedVisualDelta,
    HostedJevVisionBoundary,
    MODEL_SLUG_JEV_1_16_0,
    ModalityTrueUXJudge,
    ModalityTrueUXVerdict,
    ReplanRecommendation,
    decode_png_rgb,
    encode_png_rgb,
    redact_png_regions_black,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------------------
# Synthetic PNG & WAV builders (pure stdlib)
# ---------------------------------------------------------------------------


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _build_filtered_png(
    width: int,
    height: int,
    pixel_bytes: bytes,
    *,
    color_type: int,
    filter_types: list[int],
) -> bytes:
    """Build a valid PNG with explicit per-row PNG scanline filter types (0..4)."""
    channels = 4 if color_type == 6 else 3
    stride = width * channels
    bpp = channels
    assert len(pixel_bytes) == height * stride
    assert len(filter_types) == height

    raw_scanlines = bytearray()
    prev_row = bytes(stride)
    for y in range(height):
        row = pixel_bytes[y * stride : (y + 1) * stride]
        ftype = filter_types[y]
        raw_scanlines.append(ftype)
        if ftype == 0:
            raw_scanlines.extend(row)
        elif ftype == 1:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                raw_scanlines.append((row[i] - left) & 0xFF)
        elif ftype == 2:
            for i in range(stride):
                raw_scanlines.append((row[i] - prev_row[i]) & 0xFF)
        elif ftype == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                raw_scanlines.append((row[i] - ((left + up) >> 1)) & 0xFF)
        elif ftype == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                raw_scanlines.append((row[i] - _paeth_predictor(left, up, up_left)) & 0xFF)
        else:
            raise ValueError(f"Unsupported filter type: {ftype}")
        prev_row = row

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(raw_scanlines))
    return _PNG_SIGNATURE + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _make_rgb_canvas(
    width: int,
    height: int,
    bg: tuple[int, int, int] = (24, 30, 42),
    *,
    checker_bg: bool = True,
) -> bytearray:
    """Create a non-blank synthetic RGB canvas with subtle deterministic texture."""
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 3
            if checker_bg and ((x // 4 + y // 4) % 2 == 0):
                buf[off] = min(255, bg[0] + 18)
                buf[off + 1] = min(255, bg[1] + 18)
                buf[off + 2] = min(255, bg[2] + 18)
            else:
                buf[off] = bg[0]
                buf[off + 1] = bg[1]
                buf[off + 2] = bg[2]
    return buf


def _fill_rect_rgb(
    buf: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int],
) -> None:
    r, g, b = color
    for y in range(max(0, y0), min(height, y1)):
        for x in range(max(0, x0), min(width, x1)):
            off = (y * width + x) * 3
            buf[off] = r
            buf[off + 1] = g
            buf[off + 2] = b


def _make_progress_sequence(
    num_frames: int = 6,
    width: int = 64,
    height: int = 64,
    roi_px: tuple[int, int, int, int] = (16, 16, 48, 48),
) -> list[bytes]:
    """Generate monotonically progressing bright bar frames inside ROI."""
    x0, y0, x1, y1 = roi_px
    roi_w = x1 - x0
    frames: list[bytes] = []
    for idx in range(num_frames):
        buf = _make_rgb_canvas(width, height, (20, 24, 34))
        # Dark trough inside ROI so luminance contrast is crisp and monotonic.
        _fill_rect_rgb(buf, width, height, x0, y0, x1, y1, (10, 12, 18))
        frac = (idx + 1) / float(num_frames)
        bar_x1 = x0 + max(1, int(round(roi_w * frac)))
        _fill_rect_rgb(buf, width, height, x0, y0, bar_x1, y1, (220, 235, 250))
        frames.append(encode_png_rgb(width, height, bytes(buf)))
    return frames


def _make_random_noise_png(width: int = 64, height: int = 64, seed: int = 999) -> bytes:
    rng = random.Random(seed)
    rgb = bytes(rng.randrange(0, 256) for _ in range(width * height * 3))
    return encode_png_rgb(width, height, rgb)


def _write_sine_wav(
    path: Path,
    *,
    duration_s: float = 0.5,
    sample_rate: int = 16000,
    freq_hz: float = 440.0,
    amplitude: float = 0.2,
) -> Path:
    """Write a deterministic mono 16-bit PCM WAV file."""
    n_frames = int(round(duration_s * sample_rate))
    samples = bytearray()
    two_pi_f = 2.0 * math.pi * freq_hz
    for i in range(n_frames):
        val = int(round(max(-1.0, min(1.0, amplitude * math.sin(two_pi_f * i / sample_rate))) * 32767.0))
        samples.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))
    return path


def _make_ambiguous_still_pair(
    width: int = 64,
    height: int = 64,
) -> tuple[bytes, bytes, ExpectedVisualDelta]:
    """Create a before/after PNG pair producing moderate/ambiguous confidence if needed."""
    before_buf = _make_rgb_canvas(width, height, (30, 34, 44))
    after_buf = bytearray(before_buf)
    # Paint a modest partial change inside the ROI.
    _fill_rect_rgb(after_buf, width, height, 16, 16, 28, 28, (90, 100, 115))
    expected = ExpectedVisualDelta(
        action_id="ambig_action",
        modality="still",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        max_unrelated_drift_ratio=0.50,
    )
    return (
        encode_png_rgb(width, height, bytes(before_buf)),
        encode_png_rgb(width, height, bytes(after_buf)),
        expected,
    )


# ---------------------------------------------------------------------------
# 1. SSOT check
# ---------------------------------------------------------------------------


def test_ssot_model_slug_matches_ledger_and_no_raw_duplicate() -> None:
    assert MODEL_SLUG_JEV_1_16_0 == HOSTED_JEV_MODEL_ID
    source = inspect.getsource(mod)
    assert HOSTED_JEV_MODEL_ID not in source, (
        "modality_true_ux_judge.py must alias HOSTED_JEV_MODEL_ID instead of duplicating the literal"
    )
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert node.value != HOSTED_JEV_MODEL_ID


# ---------------------------------------------------------------------------
# 2. PNG codec roundtrip, all 5 filters, RGBA, errors, redaction
# ---------------------------------------------------------------------------


def test_png_codec_roundtrip_exact_bytes() -> None:
    w, h = 24, 18
    rng = random.Random(42)
    rgb = bytes(rng.randrange(0, 256) for _ in range(w * h * 3))
    encoded = encode_png_rgb(w, h, rgb)
    assert encoded.startswith(_PNG_SIGNATURE)
    dec_w, dec_h, dec_rgb = decode_png_rgb(encoded)
    assert (dec_w, dec_h) == (w, h)
    assert dec_rgb == rgb


def test_png_decode_all_five_filter_types_rgb() -> None:
    w, h = 16, 10
    rng = random.Random(7)
    rgb = bytes(rng.randrange(0, 256) for _ in range(w * h * 3))
    # Cycle through filters 0, 1, 2, 3, 4 twice (including row 0 with Sub/Up/Avg/Paeth edge cases).
    filter_types = [0, 1, 2, 3, 4, 4, 3, 2, 1, 0]
    png_bytes = _build_filtered_png(w, h, rgb, color_type=2, filter_types=filter_types)
    dec_w, dec_h, dec_rgb = decode_png_rgb(png_bytes)
    assert (dec_w, dec_h) == (w, h)
    assert dec_rgb == rgb


def test_png_decode_rgba_color_type_6() -> None:
    w, h = 8, 5
    rgba = bytearray()
    expected_rgb = bytearray()
    for y in range(h):
        for x in range(w):
            r = (x * 31) & 0xFF
            g = (y * 47) & 0xFF
            b = ((x + y) * 19) & 0xFF
            a = 255 if (x + y) % 2 == 0 else 128
            rgba.extend((r, g, b, a))
            if a == 255:
                expected_rgb.extend((r, g, b))
            else:
                expected_rgb.extend(((r * a + 127) // 255, (g * a + 127) // 255, (b * a + 127) // 255))
    png_bytes = _build_filtered_png(w, h, bytes(rgba), color_type=6, filter_types=[0, 1, 2, 3, 4])
    dec_w, dec_h, dec_rgb = decode_png_rgb(png_bytes)
    assert (dec_w, dec_h) == (w, h)
    assert dec_rgb == bytes(expected_rgb)


@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"",
        b"not a png at all",
        _PNG_SIGNATURE + b"\x00\x00\x00\x0dIHDRtruncated",
        encode_png_rgb(8, 8, bytes(8 * 8 * 3))[:-12],
        _PNG_SIGNATURE + _png_chunk(b"IEND", b""),
    ],
)
def test_png_decode_invalid_raises_value_error(bad_bytes: bytes) -> None:
    with pytest.raises(ValueError):
        decode_png_rgb(bad_bytes)


def test_redact_png_regions_black_and_preserves_outside_pixels() -> None:
    w, h = 40, 40
    canvas = _make_rgb_canvas(w, h, (110, 140, 170), checker_bg=False)
    orig_png = encode_png_rgb(w, h, bytes(canvas))
    roi = (250, 250, 750, 750)  # px box: (10, 10, 20, 20)
    redacted_png = redact_png_regions_black(orig_png, [roi])

    px_box = roi_norm_milli_to_px_box(
        RoiNormMilli.from_tuple(roi),
        MonitorDpiGeometry(width_px=w, height_px=h),
    )
    assert verify_redacted_regions_black(redacted_png, [px_box]) is True

    rw, rh, rgb = decode_png_rgb(redacted_png)
    assert (rw, rh) == (w, h)
    rx, ry, bw, bh = px_box
    for y in range(h):
        for x in range(w):
            off = (y * w + x) * 3
            px = (rgb[off], rgb[off + 1], rgb[off + 2])
            if rx <= x < rx + bw and ry <= y < ry + bh:
                assert px == (0, 0, 0)
            else:
                assert px == (110, 140, 170)


# ---------------------------------------------------------------------------
# 3. Invariant #2 — Causal Mask & Modality-True Ablation (video)
# ---------------------------------------------------------------------------


def test_video_clean_progressive_passes_local_zero_cost() -> None:
    frames = _make_progress_sequence(num_frames=6)
    expected = ExpectedVisualDelta(
        action_id="progress_bar_advance",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
        max_freeze_run=2,
        max_flicker_ratio=0.45,
    )
    judge = ModalityTrueUXJudge()
    verdict = judge.evaluate_video(frames, expected, text_snapshot="status: advancing")
    assert isinstance(verdict, ModalityTrueUXVerdict)
    assert verdict.status == "verified"
    assert verdict.passed is True
    assert verdict.execution_kind == "local_zero_cost"
    assert verdict.modality == "video"
    assert len(verdict.frame_scores) == len(frames)
    assert verdict.model_slug is None
    assert verdict.receipt_hash


def test_video_causal_mask_future_corruption_invariance() -> None:
    frames = _make_progress_sequence(num_frames=7)
    step_t = 3
    corrupted = list(frames)
    for idx in range(step_t + 1, len(corrupted)):
        corrupted[idx] = _make_random_noise_png(64, 64, seed=1000 + idx)

    expected = ExpectedVisualDelta(
        action_id="causal_video_check",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
        max_freeze_run=2,
        max_flicker_ratio=0.45,
    )
    judge = ModalityTrueUXJudge()
    v_clean_t = judge.evaluate_video(frames, expected, step_index=step_t)
    v_corrupt_t = judge.evaluate_video(corrupted, expected, step_index=step_t)

    assert v_clean_t.causal_prefix_hash == v_corrupt_t.causal_prefix_hash
    assert abs(v_clean_t.confidence - v_corrupt_t.confidence) <= 1e-9
    assert abs(v_clean_t.frame_scores[step_t] - v_corrupt_t.frame_scores[step_t]) <= 1e-9
    for idx in range(step_t + 1):
        assert abs(v_clean_t.frame_scores[idx] - v_corrupt_t.frame_scores[idx]) <= 1e-9


def test_video_causal_mask_corrupt_future_bytes_not_even_decoded() -> None:
    frames = _make_progress_sequence(num_frames=6)
    step_t = 2
    corrupted = list(frames)
    corrupted[3] = b"NOT_A_PNG_FUTURE_GARBAGE"
    corrupted[4] = b"\x00\x01\x02"
    corrupted[5] = b""

    expected = ExpectedVisualDelta(
        action_id="causal_skip_future",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
    )
    judge = ModalityTrueUXJudge()
    v_clean = judge.evaluate_video(frames, expected, step_index=step_t)
    v_corrupt = judge.evaluate_video(corrupted, expected, step_index=step_t)

    assert v_clean.causal_prefix_hash == v_corrupt.causal_prefix_hash
    assert abs(v_clean.confidence - v_corrupt.confidence) <= 1e-9
    assert v_clean.frame_scores == v_corrupt.frame_scores


def test_video_freeze_middle_frames_flips_to_mismatch() -> None:
    frames = _make_progress_sequence(num_frames=6)
    frozen = [frames[0], frames[1], frames[1], frames[1], frames[1], frames[5]]
    expected = ExpectedVisualDelta(
        action_id="freeze_detect",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
        max_freeze_run=2,
    )
    judge = ModalityTrueUXJudge()
    assert judge.evaluate_video(frames, expected).passed is True
    v_frozen = judge.evaluate_video(frozen, expected)
    assert v_frozen.status == "mismatch"
    assert v_frozen.passed is False
    assert v_frozen.replan.action != "none"


def test_video_flicker_oscillation_flips_to_mismatch() -> None:
    w, h = 64, 64
    dark = _make_rgb_canvas(w, h, (20, 24, 34))
    _fill_rect_rgb(dark, w, h, 16, 16, 48, 48, (10, 12, 18))
    bright = _make_rgb_canvas(w, h, (20, 24, 34))
    _fill_rect_rgb(bright, w, h, 16, 16, 48, 48, (240, 245, 250))
    dark_png = encode_png_rgb(w, h, bytes(dark))
    bright_png = encode_png_rgb(w, h, bytes(bright))

    flicker_frames = [dark_png, bright_png, dark_png, bright_png, dark_png, bright_png]
    expected = ExpectedVisualDelta(
        action_id="flicker_detect",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
        max_flicker_ratio=0.45,
    )
    judge = ModalityTrueUXJudge()
    verdict = judge.evaluate_video(flicker_frames, expected)
    assert verdict.status == "mismatch"
    assert verdict.passed is False
    assert verdict.replan.action != "none"


def test_video_static_roi_single_frame_corrupt_and_error_marker_fail_closed() -> None:
    frames = _make_progress_sequence(num_frames=6)
    expected = ExpectedVisualDelta(
        action_id="video_fail_closed",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
        rollback_id="rb-vid-01",
    )
    judge = ModalityTrueUXJudge()

    # Static frames
    v_static = judge.evaluate_video([frames[0]] * 6, expected)
    assert v_static.status == "mismatch"
    assert v_static.passed is False

    # Single frame
    v_single = judge.evaluate_video([frames[0]], expected)
    assert v_single.status == "mismatch"
    assert v_single.passed is False

    # Corrupt frame inside prefix
    v_corrupt = judge.evaluate_video([frames[0], b"corrupt_png", frames[2]], expected)
    assert v_corrupt.status == "mismatch"
    assert v_corrupt.passed is False

    # Forbidden error marker in text_snapshot
    v_err = judge.evaluate_video(frames, expected, text_snapshot="Fatal Exception occurred")
    assert v_err.status == "mismatch"
    assert v_err.passed is False
    assert v_err.replan.action == "rollback"
    assert v_err.replan.rollback_id == "rb-vid-01"


def test_video_metadata_ablation_invariance() -> None:
    frames = _make_progress_sequence(num_frames=6)
    expected = ExpectedVisualDelta(
        action_id="meta_inv_video",
        modality="video",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        min_motion_frames=2,
    )
    judge = ModalityTrueUXJudge()
    v1 = judge.evaluate_video(frames, expected, metadata={"trace_tag": "x"})
    v2 = judge.evaluate_video(frames, expected, metadata={"trace_tag": "y", "extra": 123})
    assert v1.status == v2.status
    assert v1.passed == v2.passed
    assert v1.confidence == v2.confidence
    assert v1.frame_scores == v2.frame_scores
    assert v1.causal_prefix_hash == v2.causal_prefix_hash


# ---------------------------------------------------------------------------
# 4. Still-Gate Latency & Anti-Silent-Success
# ---------------------------------------------------------------------------


def test_still_latency_p95_under_250ms() -> None:
    w, h = 64, 64
    before_buf = _make_rgb_canvas(w, h, (25, 30, 40))
    after_buf = bytearray(before_buf)
    _fill_rect_rgb(after_buf, w, h, 16, 16, 48, 48, (210, 225, 240))
    before_png = encode_png_rgb(w, h, bytes(before_buf))
    after_png = encode_png_rgb(w, h, bytes(after_buf))
    expected = ExpectedVisualDelta(
        action_id="still_latency",
        modality="still",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
    )
    judge = ModalityTrueUXJudge()

    timings_ms: list[float] = []
    for _ in range(25):
        t0 = time.perf_counter()
        v = judge.evaluate_still(before_png, after_png, expected)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert v.passed is True
        assert v.execution_kind == "local_zero_cost"

    timings_ms.sort()
    p95 = timings_ms[int(math.ceil(0.95 * len(timings_ms))) - 1]
    assert p95 <= 250.0, f"Expected p95 <= 250ms, got {p95:.2f}ms"


def test_still_anti_silent_success_and_metadata_invariance() -> None:
    w, h = 64, 64
    before_buf = _make_rgb_canvas(w, h, (25, 30, 40))
    after_buf = bytearray(before_buf)
    _fill_rect_rgb(after_buf, w, h, 16, 16, 48, 48, (220, 235, 250))
    before_png = encode_png_rgb(w, h, bytes(before_buf))
    after_png = encode_png_rgb(w, h, bytes(after_buf))
    blank_png = encode_png_rgb(w, h, bytes([128] * (w * h * 3)))

    expected = ExpectedVisualDelta(
        action_id="still_click_submit",
        modality="still",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
        expected_text_markers=("Saved",),
        rollback_id="rb-still-42",
    )
    judge = ModalityTrueUXJudge()

    # Valid transition passes
    v_ok_1 = judge.evaluate_still(
        before_png, after_png, expected, text_snapshot="Saved successfully", metadata={"trace_tag": "a"}
    )
    v_ok_2 = judge.evaluate_still(
        before_png, after_png, expected, text_snapshot="Saved successfully", metadata={"trace_tag": "b", "k": 9}
    )
    assert v_ok_1.status == "verified"
    assert v_ok_1.passed is True
    assert v_ok_1.execution_kind == "local_zero_cost"
    assert v_ok_1.status == v_ok_2.status
    assert v_ok_1.passed == v_ok_2.passed
    assert v_ok_1.confidence == v_ok_2.confidence
    assert v_ok_1.causal_prefix_hash == v_ok_2.causal_prefix_hash

    # Zero-change before/after fails with concrete replan
    v_zero = judge.evaluate_still(before_png, before_png, expected, text_snapshot="Saved")
    assert v_zero.status == "mismatch"
    assert v_zero.passed is False
    assert isinstance(v_zero.replan, ReplanRecommendation)
    assert v_zero.replan.action != "none"

    # Forbidden error modal fails closed with rollback_id propagated
    v_err = judge.evaluate_still(before_png, after_png, expected, text_snapshot="Saved - Error: access denied")
    assert v_err.status == "mismatch"
    assert v_err.passed is False
    assert v_err.replan.action == "rollback"
    assert v_err.replan.rollback_id == "rb-still-42"

    # Missing expected_text_markers fails closed
    v_missing_marker = judge.evaluate_still(before_png, after_png, expected, text_snapshot="Pending...")
    assert v_missing_marker.status == "mismatch"
    assert v_missing_marker.passed is False

    # Corrupt PNG fails closed
    v_corrupt = judge.evaluate_still(before_png, b"corrupt-bytes", expected, text_snapshot="Saved")
    assert v_corrupt.status == "mismatch"
    assert v_corrupt.passed is False

    # Blank uniform PNG fails closed
    v_blank = judge.evaluate_still(before_png, blank_png, expected, text_snapshot="Saved")
    assert v_blank.status == "mismatch"
    assert v_blank.passed is False


# ---------------------------------------------------------------------------
# 5. Audio-Gate Delegation
# ---------------------------------------------------------------------------


def test_audio_gate_delegation_valid_missing_short_silent(tmp_path: Path) -> None:
    judge = ModalityTrueUXJudge()

    # Valid 0.5s sine wave at ~ -14 dBFS peak (~ -17.7 LUFS)
    valid_wav = _write_sine_wav(tmp_path / "valid_tone.wav", duration_s=0.5, amplitude=0.2)
    exp_valid = ExpectedVisualDelta(
        action_id="audio_valid",
        modality="audio",
        expected_audio_min_duration_s=0.3,
    )
    v_valid = judge.evaluate_audio(valid_wav, exp_valid)
    assert v_valid.status == "verified"
    assert v_valid.passed is True
    assert v_valid.execution_kind == "local_zero_cost"
    assert v_valid.modality == "audio"

    # Missing WAV fails closed
    v_missing = judge.evaluate_audio(tmp_path / "does_not_exist.wav", exp_valid)
    assert v_missing.status == "mismatch"
    assert v_missing.passed is False

    # Too-short WAV fails closed
    short_wav = _write_sine_wav(tmp_path / "short_tone.wav", duration_s=0.1, amplitude=0.2)
    v_short = judge.evaluate_audio(short_wav, exp_valid)
    assert v_short.status == "mismatch"
    assert v_short.passed is False

    # Silent WAV fails closed
    silent_wav = _write_sine_wav(tmp_path / "silent.wav", duration_s=0.5, amplitude=0.0)
    v_silent = judge.evaluate_audio(silent_wav, exp_valid)
    assert v_silent.status == "mismatch"
    assert v_silent.passed is False


# ---------------------------------------------------------------------------
# 6. Hosted jev-1.16.0 Egress Boundary, Redaction, Cache, Circuit Breaker, Dispatch
# ---------------------------------------------------------------------------


def test_hosted_boundary_skips_outside_ambiguity_band() -> None:
    calls: list[dict[str, Any]] = []

    def transport(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return {"passed": True, "confidence": 0.9, "reason": "ok"}

    boundary = HostedJevVisionBoundary(
        ambiguity_low=0.35,
        ambiguity_high=0.75,
        transport=transport,
    )
    judge = ModalityTrueUXJudge(hosted_boundary=boundary)
    w, h = 64, 64
    before_buf = _make_rgb_canvas(w, h, (20, 20, 25))
    after_buf = bytearray(before_buf)
    _fill_rect_rgb(after_buf, w, h, 16, 16, 48, 48, (240, 240, 245))
    expected = ExpectedVisualDelta(
        action_id="clear_high_conf",
        modality="still",
        target_roi_norm_milli=(250, 250, 750, 750),
        min_target_change_ratio=0.05,
    )
    verdict = judge.evaluate_still(
        encode_png_rgb(w, h, bytes(before_buf)),
        encode_png_rgb(w, h, bytes(after_buf)),
        expected,
    )
    assert verdict.execution_kind == "local_zero_cost"
    assert len(calls) == 0


@pytest.mark.parametrize(
    "bad_provenance",
    ["raw_host_desktop", "local_ephemeral_only", "full_monitor"],
)
def test_hosted_boundary_blocks_disallowed_provenance(bad_provenance: str) -> None:
    calls: list[dict[str, Any]] = []

    def transport(payload: dict[str, Any]) -> dict[str, Any]:
        calls.append(payload)
        return {"passed": True, "confidence": 0.9}

    boundary = HostedJevVisionBoundary(
        ambiguity_low=0.35,
        ambiguity_high=0.75,
        transport=transport,
    )
    _, after_png, expected = _make_ambiguous_still_pair()
    verdict = boundary.evaluate_ambiguous(
        after_png,
        expected,
        capture_provenance=bad_provenance,
        local_confidence=0.55,
    )
    assert verdict.status == "blocked_privacy"
    assert verdict.passed is False
    assert len(calls) == 0


def test_hosted_boundary_redacts_sensitive_rois_before_egress_and_caches(tmp_path: Path) -> None:
    w, h = 48, 48
    canvas = _make_rgb_canvas(w, h, (180, 90, 60), checker_bg=False)
    # Put bright secret pixels inside the sensitive ROI.
    _fill_rect_rgb(canvas, w, h, 12, 12, 24, 24, (255, 255, 0))
    img_bytes = encode_png_rgb(w, h, bytes(canvas))
    sensitive_roi = (250, 250, 500, 500)  # px box: (12, 12, 12, 12)
    px_box = roi_norm_milli_to_px_box(
        RoiNormMilli.from_tuple(sensitive_roi),
        MonitorDpiGeometry(width_px=w, height_px=h),
    )

    calls: list[dict[str, Any]] = []

    def transport(payload: dict[str, Any]) -> dict[str, Any]:
        assert payload["model"] == HOSTED_JEV_MODEL_ID
        wire_png = payload["image_bytes"]
        assert verify_redacted_regions_black(wire_png, [px_box]) is True
        calls.append(payload)
        return {"passed": True, "confidence": 0.88, "reason": "confirmed"}

    boundary = HostedJevVisionBoundary(
        ambiguity_low=0.35,
        ambiguity_high=0.75,
        transport=transport,
        cache_dir=tmp_path / "jev_cache",
    )
    expected = ExpectedVisualDelta(
        action_id="ambig_redacted",
        modality="still",
        target_roi_norm_milli=(0, 0, 1000, 1000),
    )

    v1 = boundary.evaluate_ambiguous(
        img_bytes,
        expected,
        capture_provenance="repo_static_asset",
        sensitive_rois=[sensitive_roi],
        local_confidence=0.55,
    )
    assert v1.passed is True
    assert v1.execution_kind == "hosted_api"
    assert v1.model_slug == HOSTED_JEV_MODEL_ID
    assert len(calls) == 1

    # Second identical query must hit deterministic cache.
    v2 = boundary.evaluate_ambiguous(
        img_bytes,
        expected,
        capture_provenance="repo_static_asset",
        sensitive_rois=[sensitive_roi],
        local_confidence=0.55,
    )
    assert v2.passed is True
    assert len(calls) == 1


def test_hosted_boundary_circuit_breaker_trips_and_fails_honestly() -> None:
    call_count = 0

    def failing_transport(_payload: dict[str, Any]) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        raise RuntimeError("simulated hosted jev outage")

    boundary = HostedJevVisionBoundary(
        ambiguity_low=0.35,
        ambiguity_high=0.75,
        transport=failing_transport,
        max_failures=2,
        timeout_s=2.0,
    )
    _, after_png, expected = _make_ambiguous_still_pair()

    for idx in range(4):
        verdict = boundary.evaluate_ambiguous(
            after_png,
            ExpectedVisualDelta(
                action_id=f"cb_action_{idx}",
                modality="still",
                target_roi_norm_milli=(250, 250, 750, 750),
            ),
            capture_provenance="repo_static_asset",
            local_confidence=0.50,
        )
        assert verdict.execution_kind == "local_zero_cost"
        assert verdict.passed is False
        assert verdict.status == "needs_reobserve"
        assert verdict.replan.action == "reobserve"

    # Circuit must trip after max_failures=2 and make zero further transport calls.
    assert call_count == 2


def test_unified_evaluate_dispatcher_and_to_dict_scrubs_local_paths(tmp_path: Path) -> None:
    judge = ModalityTrueUXJudge()

    # Still route
    w, h = 64, 64
    b = _make_rgb_canvas(w, h, (20, 24, 34))
    a = bytearray(b)
    _fill_rect_rgb(a, w, h, 16, 16, 48, 48, (230, 240, 250))
    v_still = judge.evaluate(
        ExpectedVisualDelta(action_id="disp_still", modality="still", target_roi_norm_milli=(250, 250, 750, 750)),
        before_png=encode_png_rgb(w, h, bytes(b)),
        after_png=encode_png_rgb(w, h, bytes(a)),
    )
    assert v_still.modality == "still"
    assert v_still.passed is True

    # Video route
    frames = _make_progress_sequence(num_frames=5)
    v_vid = judge.evaluate(
        ExpectedVisualDelta(
            action_id="disp_vid",
            modality="video",
            target_roi_norm_milli=(250, 250, 750, 750),
            min_target_change_ratio=0.05,
            min_motion_frames=2,
        ),
        frames_png=frames,
    )
    assert v_vid.modality == "video"
    assert v_vid.passed is True

    # Audio route
    wav_path = _write_sine_wav(tmp_path / "disp.wav", duration_s=0.5, amplitude=0.2)
    v_aud = judge.evaluate(
        ExpectedVisualDelta(action_id="disp_aud", modality="audio", expected_audio_min_duration_s=0.2),
        audio_path=wav_path,
    )
    assert v_aud.modality == "audio"
    assert v_aud.passed is True

    # to_dict() scrubs Windows and POSIX local user paths
    fake_win_root = "C:\\" + "Users\\" + "alice"
    fake_nix_root = "/ho" + "me/" + "bob"
    verdict = ModalityTrueUXVerdict(
        status="mismatch",
        passed=False,
        modality="still",
        confidence=0.1,
        execution_kind="local_zero_cost",
        replan=ReplanRecommendation(
            action="reobserve",
            reason=f"failed reading {fake_win_root}\\secret\\frame.png and {fake_nix_root}/data.png",
        ),
        metrics={"win": f"{fake_win_root}\\foo.png", "nix": f"{fake_nix_root}/bar.png"},
        frame_scores=[0.1],
        causal_prefix_hash="abc123",
        latency_ms=1.5,
        receipt_hash="def456",
        model_slug=None,
    )
    dumped = str(verdict.to_dict())
    assert "alice" not in dumped
    assert "bob" not in dumped
