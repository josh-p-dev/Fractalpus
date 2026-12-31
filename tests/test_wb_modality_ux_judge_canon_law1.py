"""Behavioral tests for Modality-True UX Judge & Canon Law 1 enforcement (WB-3 / #7180)."""

from __future__ import annotations

import hashlib
import math
import struct
import wave
from dataclasses import replace
from pathlib import Path

import pytest

from fractalpus.multimodal_qa.modality_true_ux_judge import (
    ExpectedVisualDelta,
    HardwareTraceReceipt,
    ModalityTrueUXJudge,
    decode_png_rgb,
    encode_png_rgb,
    redact_png_regions_black,
    validate_canon_law_1_trace,
    verify_verdict_receipt,
)


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    r, g, b = rgb
    return encode_png_rgb(width, height, bytes([r, g, b]) * (width * height))


def _make_box_png(
    width: int,
    height: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
    box: tuple[int, int, int, int],
) -> bytes:
    x0, y0, x1, y1 = box
    buf = bytearray(bytes(bg) * (width * height))
    for y in range(max(0, y0), min(height, y1)):
        for x in range(max(0, x0), min(width, x1)):
            off = (y * width + x) * 3
            buf[off : off + 3] = bytes(fg)
    return encode_png_rgb(width, height, bytes(buf))


def _make_valid_trace(input_kind: str = "mouse_click", event_count: int = 3) -> HardwareTraceReceipt:
    digest = hashlib.sha256(f"{input_kind}:{event_count}".encode()).hexdigest()
    return HardwareTraceReceipt(
        input_kind=input_kind,
        event_count=event_count,
        trace_sha256=digest,
        hollow_bypass_detected=False,
        bypass_driver=None,
    )


def _write_sine_wav(path: Path, duration_s: float = 0.5, sample_rate: int = 16000) -> None:
    n_frames = int(duration_s * sample_rate)
    samples = bytearray()
    for i in range(n_frames):
        val = int(0.35 * 32767.0 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
        samples.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))


def test_proxy_metadata_claims_cannot_override_unchanged_pixels() -> None:
    judge = ModalityTrueUXJudge()
    frame = _make_box_png(32, 32, (20, 20, 20), (180, 180, 180), (4, 4, 28, 28))
    expected = ExpectedVisualDelta(
        action_id="generic_ui_action",
        modality="still",
        target_roi_norm_milli=(0, 0, 1000, 1000),
        min_target_change_ratio=0.05,
    )
    verdict = judge.evaluate_still(
        frame,
        frame,
        expected,
        metadata={
            "proxy_pass": True,
            "claimed_passed": True,
            "exit_code": 0,
            "log_pass": True,
            "text_only_ok": True,
            "skip_pixels": True,
        },
    )
    assert verdict.passed is False
    assert verdict.status == "mismatch"
    assert verdict.metrics["proxy_claims_ignored"] is True
    assert "proxy_pass" in verdict.metrics["ignored_proxy_keys"]
    assert "exit_code" in verdict.metrics["ignored_proxy_keys"]
    assert verify_verdict_receipt(verdict) is True


def test_verdict_receipt_detects_tampering() -> None:
    judge = ModalityTrueUXJudge()
    before = _make_box_png(32, 32, (10, 10, 10), (40, 40, 40), (0, 0, 16, 16))
    after = _make_box_png(32, 32, (10, 10, 10), (220, 220, 220), (0, 0, 16, 16))
    expected = ExpectedVisualDelta(
        action_id="generic_toggle",
        modality="still",
        target_roi_norm_milli=(0, 0, 500, 500),
        min_target_change_ratio=0.10,
    )
    verdict = judge.evaluate_still(
        before,
        after,
        expected,
        hardware_trace=_make_valid_trace("mouse_click", 2),
        require_hardware_trace=True,
    )
    assert verdict.passed is True
    assert verdict.status == "verified"
    assert verdict.metrics["canon_law_1_ok"] is True
    assert verify_verdict_receipt(verdict) is True

    tampered = replace(verdict, passed=False)
    assert verify_verdict_receipt(tampered) is False


@pytest.mark.parametrize(
    "driver",
    [
        "blender --background --python script.py",
        "bpy.ops.render",
        "fluidsynth",
        "reaper -renderproject foo.rpp",
        "CDP Runtime.evaluate",
        "WM_SETTEXT",
        "urllib.request",
        "curl https://example.invalid",
        "osc_bypass",
        "rpc_bypass",
        "headless_script",
    ],
)
def test_canon_law_1_rejects_hollow_bypass_drivers(driver: str) -> None:
    trace = HardwareTraceReceipt(
        input_kind="mouse_click",
        event_count=5,
        trace_sha256=hashlib.sha256(driver.encode()).hexdigest(),
        hollow_bypass_detected=False,
        bypass_driver=driver,
    )
    ok, reason = validate_canon_law_1_trace(trace, require_hardware_trace=True)
    assert ok is False
    assert reason is not None
    assert reason.startswith("canon_law_1_violation:")

    judge = ModalityTrueUXJudge()
    before = _make_box_png(32, 32, (10, 10, 10), (40, 40, 40), (0, 0, 16, 16))
    after = _make_box_png(32, 32, (10, 10, 10), (220, 220, 220), (0, 0, 16, 16))
    expected = ExpectedVisualDelta(action_id="action_x", modality="still")
    verdict = judge.evaluate_still(before, after, expected, hardware_trace=trace)
    assert verdict.passed is False
    assert verdict.status == "mismatch"
    assert verdict.replan.action == "escalate_authority"
    assert verify_verdict_receipt(verdict) is True


def test_require_hardware_trace_rejects_missing_or_empty_trace() -> None:
    judge = ModalityTrueUXJudge()
    before = _make_box_png(32, 32, (10, 10, 10), (40, 40, 40), (0, 0, 16, 16))
    after = _make_box_png(32, 32, (10, 10, 10), (220, 220, 220), (0, 0, 16, 16))
    expected = ExpectedVisualDelta(action_id="action_y", modality="still")

    missing = judge.evaluate_still(before, after, expected, require_hardware_trace=True)
    assert missing.passed is False
    assert missing.status == "needs_reobserve"
    assert "missing_hardware_trace_receipt" in missing.replan.reason

    empty = HardwareTraceReceipt(input_kind="mouse_move", event_count=0, trace_sha256="a" * 32)
    ok_empty, reason_empty = validate_canon_law_1_trace(empty, require_hardware_trace=True)
    assert ok_empty is False
    assert reason_empty == "missing_hardware_trace_receipt:empty_event_count"

    bad_hash = HardwareTraceReceipt(input_kind="keyboard_input", event_count=2, trace_sha256="short")
    ok_hash, reason_hash = validate_canon_law_1_trace(bad_hash, require_hardware_trace=True)
    assert ok_hash is False
    assert reason_hash == "missing_hardware_trace_receipt:invalid_trace_sha256"


def test_non_hardware_input_kind_is_rejected() -> None:
    trace = {
        "input_kind": "api_inject",
        "event_count": 1,
        "trace_sha256": "b" * 64,
    }
    ok, reason = validate_canon_law_1_trace(trace, require_hardware_trace=True)
    assert ok is False
    assert reason == "canon_law_1_violation:non_hardware_input_kind:api_inject"


def test_video_evaluation_is_strictly_causal_and_checks_hardware_trace() -> None:
    judge = ModalityTrueUXJudge()
    f0 = _make_box_png(24, 24, (10, 10, 10), (100, 20, 20), (0, 0, 16, 16))
    f1 = _make_box_png(24, 24, (10, 10, 10), (120, 120, 120), (0, 0, 16, 16))
    f2 = _make_box_png(24, 24, (10, 10, 10), (240, 240, 240), (0, 0, 16, 16))
    f3_alt = _make_solid_png(24, 24, (255, 0, 0))
    expected = ExpectedVisualDelta(
        action_id="causal_drag",
        modality="video",
        min_motion_frames=2,
        min_target_change_ratio=0.05,
    )
    v_a = judge.evaluate_video(
        [f0, f1, f2, f3_alt],
        expected,
        step_index=2,
        hardware_trace=_make_valid_trace("mouse_drag", 4),
        require_hardware_trace=True,
    )
    v_b = judge.evaluate_video(
        [f0, f1, f2],
        expected,
        step_index=2,
        hardware_trace=_make_valid_trace("mouse_drag", 4),
        require_hardware_trace=True,
    )
    assert v_a.passed is True
    assert v_a.causal_prefix_hash == v_b.causal_prefix_hash
    assert v_a.frame_scores == v_b.frame_scores
    assert verify_verdict_receipt(v_a) is True


def test_audio_evaluation_enforces_hardware_trace(tmp_path: Path) -> None:
    wav_path = tmp_path / "tone.wav"
    _write_sine_wav(wav_path, duration_s=0.4)
    judge = ModalityTrueUXJudge()
    expected = ExpectedVisualDelta(
        action_id="audio_check",
        modality="audio",
        expected_audio_min_duration_s=0.1,
    )
    missing = judge.evaluate_audio(wav_path, expected, require_hardware_trace=True)
    assert missing.passed is False
    assert missing.status == "needs_reobserve"

    bad = judge.evaluate_audio(
        wav_path,
        expected,
        hardware_trace=HardwareTraceReceipt(
            input_kind="mouse_click",
            event_count=1,
            trace_sha256="c" * 64,
            hollow_bypass_detected=True,
            bypass_driver="fluidsynth",
        ),
    )
    assert bad.passed is False
    assert bad.status == "mismatch"
    assert bad.replan.action == "escalate_authority"


def test_redact_png_regions_black_paints_roi_strict_black() -> None:
    png = _make_solid_png(20, 20, (200, 100, 50))
    redacted = redact_png_regions_black(png, [(0, 0, 500, 500)])
    w, h, rgb = decode_png_rgb(redacted)
    assert (w, h) == (20, 20)
    assert rgb[0:3] == b"\x00\x00\x00"
    # Bottom-right corner remains untouched.
    assert rgb[-3:] == bytes((200, 100, 50))


def test_zero_app_overfitting_across_action_ids() -> None:
    judge = ModalityTrueUXJudge()
    before = _make_box_png(24, 24, (15, 15, 15), (30, 30, 30), (0, 0, 12, 12))
    after = _make_box_png(24, 24, (15, 15, 15), (210, 210, 210), (0, 0, 12, 12))
    v1 = judge.evaluate_still(before, after, ExpectedVisualDelta(action_id="app_alpha_op", modality="still"))
    v2 = judge.evaluate_still(before, after, ExpectedVisualDelta(action_id="app_beta_op", modality="still"))
    assert v1.status == v2.status
    assert v1.passed == v2.passed
    assert v1.confidence == v2.confidence
    assert v1.frame_scores == v2.frame_scores
