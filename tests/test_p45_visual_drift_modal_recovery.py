"""Live-entrypoint pytest suite for P45 visual drift & modal recovery.

Exercises real ``fractalpus.ghost_hands.visual_recovery`` runtime entrypoints
using pure-stdlib PNG frames (``struct`` + ``zlib``). Zero mock-tautologies,
zero cement registry equality assertions, zero secrets or machine-local paths.
"""

from __future__ import annotations

import struct
import zlib
from typing import Any

import pytest

from fractalpus.ghost_hands.visual_recovery import (
    DeoptRecoveryLoop,
    ModalInterruptDetector,
    PixelAssertionGate,
    RecoveryPolicy,
)
from fractalpus.ghost_hands.visual_recovery.deopt_recovery_loop import (
    InputPurityViolation,
)


def _make_png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_rgb_png(width: int, height: int, pixels: bytearray) -> bytes:
    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        start = y * stride
        raw.extend(pixels[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=1)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _make_png_chunk(b"IHDR", ihdr)
        + _make_png_chunk(b"IDAT", idat)
        + _make_png_chunk(b"IEND", b"")
    )


def _make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    pixels = bytearray(rgb) * (width * height)
    return _encode_rgb_png(width, height, pixels)


def _draw_rect_png(
    width: int,
    height: int,
    bg_rgb: tuple[int, int, int],
    rects: list[tuple[int, int, int, int, tuple[int, int, int]]],
) -> bytes:
    pixels = bytearray(bg_rgb) * (width * height)
    for rx, ry, rw, rh, rgb in rects:
        x0 = max(0, rx)
        y0 = max(0, ry)
        x1 = min(width, rx + rw)
        y1 = min(height, ry + rh)
        r, g, b = rgb
        for y in range(y0, y1):
            row_off = y * width * 3
            for x in range(x0, x1):
                idx = row_off + x * 3
                pixels[idx] = r
                pixels[idx + 1] = g
                pixels[idx + 2] = b
    return _encode_rgb_png(width, height, pixels)


def _hardware_click_receipt(x: int, y: int) -> dict[str, Any]:
    return {
        "hardware_events": [
            {"event_type": "mouse_move", "x": x, "y": y, "source": "os_hardware"},
            {"event_type": "mouse_click", "x": x, "y": y, "button": "left", "source": "os_hardware"},
        ]
    }


def test_pixel_assertion_gate_expected_frame_mismatch_and_pass() -> None:
    gate = PixelAssertionGate(force_stdlib=True)
    expected = _draw_rect_png(
        64, 64, (240, 240, 240), [(8, 8, 24, 24, (20, 120, 220))]
    )
    diverged = _draw_rect_png(
        64, 64, (240, 240, 240), [(8, 8, 24, 24, (220, 40, 40))]
    )

    pass_verdict = gate.assert_expected_frame(expected, expected, max_mismatch_ratio=0.02)
    assert pass_verdict.ok is True
    assert pass_verdict.anomaly_state == "passed"

    fail_verdict = gate.assert_expected_frame(expected, diverged, max_mismatch_ratio=0.02)
    assert fail_verdict.ok is False
    assert fail_verdict.anomaly_state == "assertion_mismatch"


def test_pixel_assertion_gate_layout_drift_detection() -> None:
    gate = PixelAssertionGate(force_stdlib=True)
    baseline = _draw_rect_png(
        64, 64, (250, 250, 250), [(4, 4, 20, 20, (10, 80, 180))]
    )
    shifted = _draw_rect_png(
        64, 64, (250, 250, 250), [(36, 36, 20, 20, (10, 80, 180))]
    )

    no_drift = gate.detect_layout_drift(baseline, baseline)
    assert no_drift.drift_detected is False
    assert no_drift.drift_score == 0.0

    with_drift = gate.detect_layout_drift(baseline, shifted)
    assert with_drift.drift_detected is True
    assert with_drift.drift_score > 0.0
    assert len(with_drift.quadrant_changed_ratios) == 4


def test_modal_interrupt_detector_hybrid_uia_fallback() -> None:
    frame = _make_solid_png(128, 96, (200, 200, 200))

    def _jev_unavailable(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "hosted_jev_available": False,
            "status": "unavailable",
            "reason": "hosted jev offline in test",
        }

    detector = ModalInterruptDetector(jev_transport=_jev_unavailable, force_stdlib=True)
    uia_metadata = {
        "nodes": [
            {
                "role": "dialog",
                "name": "Unexpected Error",
                "is_modal": True,
                "dismiss_button": {"name": "OK", "bounds": [80, 56, 32, 20]},
            }
        ]
    }
    verdict = detector.detect(frame, uia_metadata=uia_metadata)
    assert verdict.interrupted is True
    assert verdict.execution_kind == "hybrid_uia_pixel"
    assert verdict.dismiss_box_px == (80, 56, 32, 20)


def test_modal_interrupt_detector_jev_transport_and_uia_box_enrichment() -> None:
    frame = _make_solid_png(128, 96, (180, 180, 180))

    def _jev_no_box(state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "hosted_jev_available": True,
            "modal_present": 0.92,
            "modal_kind": "error_modal",
            "confidence": 0.92,
            "dismiss_box_px": None,
            "model_id": "jev-1.16.0",
        }

    detector = ModalInterruptDetector(jev_transport=_jev_no_box, force_stdlib=True)
    uia_metadata = {
        "windows": [
            {
                "control_type": "dialog",
                "is_modal": True,
                "close_button": {"bounds": [92, 12, 20, 20]},
            }
        ]
    }
    verdict = detector.detect(frame, uia_metadata=uia_metadata)
    assert verdict.interrupted is True
    assert verdict.modal_kind == "error_modal"
    assert verdict.dismiss_box_px == (92, 12, 20, 20)


def test_deopt_recovery_loop_modal_dismiss_and_reground_convergence() -> None:
    pre_frame = _draw_rect_png(
        80, 80, (240, 240, 240), [(10, 10, 20, 20, (0, 120, 255))]
    )
    modal_frame = _draw_rect_png(
        80,
        80,
        (240, 240, 240),
        [(10, 10, 20, 20, (0, 120, 255)), (34, 20, 40, 40, (220, 50, 50))],
    )
    cleared_frame = _draw_rect_png(
        80, 80, (240, 240, 240), [(10, 10, 20, 20, (0, 120, 255))]
    )
    target_done_frame = _draw_rect_png(
        80, 80, (240, 240, 240), [(10, 10, 20, 20, (20, 180, 60))]
    )

    state = {"step": 0, "modal_open": True}
    executed_actions: list[dict[str, Any]] = []

    def _capture() -> bytes:
        state["step"] += 1
        if state["step"] == 1:
            return cleared_frame
        return target_done_frame

    def _executor(spec: dict[str, Any]) -> dict[str, Any]:
        executed_actions.append(spec)
        if spec.get("action") == "modal_dismiss_click":
            state["modal_open"] = False
            return _hardware_click_receipt(int(spec["x"]), int(spec["y"]))
        return _hardware_click_receipt(int(spec["x"]), int(spec["y"]))

    def _jev_modal_check(req_state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        if state["modal_open"]:
            return {
                "hosted_jev_available": True,
                "modal_kind": "error_modal",
                "confidence": 0.95,
                "dismiss_box_px": [44, 44, 16, 12],
            }
        return {
            "hosted_jev_available": True,
            "modal_kind": "none",
            "confidence": 0.05,
        }

    def _reground(frame: bytes, query: str) -> dict[str, Any]:
        return {"click_xy": (20, 20), "roi": (10, 10, 20, 20)}

    loop = DeoptRecoveryLoop(
        pixel_gate=PixelAssertionGate(force_stdlib=True),
        modal_detector=ModalInterruptDetector(jev_transport=_jev_modal_check, force_stdlib=True),
        policy=RecoveryPolicy(max_recovery_cycles=3, verify_input_purity=True),
    )
    result = loop.recover(
        pre_png=pre_frame,
        post_png=modal_frame,  # modal appeared -> triggers focus_shift / screen shift recovery
        capture_frame=_capture,
        hardware_executor=_executor,
        reground_target=_reground,
        target_query="submit button",
        target_roi=(10, 10, 20, 20),
    )
    assert result.recovered is True
    assert result.input_purity_verdict is not None
    assert result.input_purity_verdict.ok is True
    assert any(a.get("action") == "modal_dismiss_click" for a in executed_actions)
    assert "drift_telemetry" in result.receipt
    assert modal_frame != cleared_frame


def test_deopt_recovery_loop_expected_frame_mismatch_triggers_recovery() -> None:
    pre_frame = _make_solid_png(64, 64, (240, 240, 240))
    wrong_frame = _draw_rect_png(
        64, 64, (240, 240, 240), [(10, 10, 20, 20, (220, 40, 40))]
    )
    expected_frame = _draw_rect_png(
        64, 64, (240, 240, 240), [(10, 10, 20, 20, (20, 180, 60))]
    )

    def _no_modal(req_state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {"hosted_jev_available": True, "modal_kind": "none", "confidence": 0.0}

    loop = DeoptRecoveryLoop(
        pixel_gate=PixelAssertionGate(force_stdlib=True),
        modal_detector=ModalInterruptDetector(jev_transport=_no_modal, force_stdlib=True),
        policy=RecoveryPolicy(max_recovery_cycles=2, verify_input_purity=True),
    )
    result = loop.recover(
        pre_png=pre_frame,
        post_png=wrong_frame,
        expected_png=expected_frame,
        max_mismatch_ratio=0.02,
        capture_frame=lambda: expected_frame,
        hardware_executor=lambda spec: _hardware_click_receipt(int(spec["x"]), int(spec["y"])),
        reground_target=lambda frame, query: {"click_xy": (20, 20), "roi": (10, 10, 20, 20)},
        target_query="confirm",
        target_roi=(10, 10, 20, 20),
    )
    assert result.initial_verdict.anomaly_state == "assertion_mismatch"
    assert result.recovered is True
    assert result.final_verdict.ok is True


def test_deopt_recovery_loop_canon_law_1_rejects_banned_shortcut() -> None:
    pre_frame = _make_solid_png(64, 64, (240, 240, 240))
    post_action_frame = _draw_rect_png(
        64, 64, (240, 240, 240), [(10, 10, 20, 20, (20, 180, 60))]
    )

    def _no_modal(req_state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {"hosted_jev_available": True, "modal_kind": "none", "confidence": 0.0}

    def _banned_executor(spec: dict[str, Any]) -> dict[str, Any]:
        return {
            "backend": "playwright_dom_click",
            "shortcut": "cdp_synthetic_click",
            "hardware_events": [],
        }

    loop = DeoptRecoveryLoop(
        pixel_gate=PixelAssertionGate(force_stdlib=True),
        modal_detector=ModalInterruptDetector(jev_transport=_no_modal, force_stdlib=True),
        policy=RecoveryPolicy(max_recovery_cycles=2, verify_input_purity=True),
    )
    with pytest.raises(InputPurityViolation):
        loop.recover(
            pre_png=pre_frame,
            post_png=pre_frame,
            capture_frame=lambda: post_action_frame,
            hardware_executor=_banned_executor,
            reground_target=lambda frame, query: {"click_xy": (20, 20), "roi": (10, 10, 20, 20)},
            target_query="save",
            target_roi=(10, 10, 20, 20),
        )


def test_deopt_recovery_loop_multi_seat_non_halting_isolation() -> None:
    pre_frame = _make_solid_png(64, 64, (240, 240, 240))
    done_frame = _draw_rect_png(
        64, 64, (240, 240, 240), [(10, 10, 20, 20, (20, 180, 60))]
    )

    def _no_modal(req_state: dict[str, Any], questions: list[dict[str, Any]]) -> dict[str, Any]:
        return {"hosted_jev_available": True, "modal_kind": "none", "confidence": 0.0}

    loop = DeoptRecoveryLoop(
        pixel_gate=PixelAssertionGate(force_stdlib=True),
        modal_detector=ModalInterruptDetector(jev_transport=_no_modal, force_stdlib=True),
        policy=RecoveryPolicy(max_recovery_cycles=2, verify_input_purity=True),
    )
    seat_tasks = [
        {
            "seat_id": "seat-1",
            "pre_png": pre_frame,
            "post_png": pre_frame,
            "capture_frame": lambda: done_frame,
            "hardware_executor": lambda spec: _hardware_click_receipt(int(spec["x"]), int(spec["y"])),
            "reground_target": lambda frame, query: {"click_xy": (20, 20), "roi": (10, 10, 20, 20)},
            "target_query": "ok",
            "target_roi": (10, 10, 20, 20),
        },
        {
            "seat_id": "seat-2",
            "pre_png": pre_frame,
            "post_png": pre_frame,
            "capture_frame": lambda: done_frame,
            "hardware_executor": lambda spec: {
                "backend": "playwright_dom_click",
                "hardware_events": [],
            },
            "reground_target": lambda frame, query: {"click_xy": (20, 20), "roi": (10, 10, 20, 20)},
            "target_query": "ok",
            "target_roi": (10, 10, 20, 20),
        },
        {
            "seat_id": "seat-3",
            "pre_png": pre_frame,
            "post_png": pre_frame,
            "capture_frame": lambda: done_frame,
            "hardware_executor": lambda spec: _hardware_click_receipt(int(spec["x"]), int(spec["y"])),
            "reground_target": lambda frame, query: {"click_xy": (20, 20), "roi": (10, 10, 20, 20)},
            "target_query": "ok",
            "target_roi": (10, 10, 20, 20),
        },
    ]

    outcomes = loop.recover_multi_seat(seat_tasks)
    assert len(outcomes) == 3
    assert outcomes[0].seat_id == "seat-1"
    assert outcomes[0].recovered is True
    assert outcomes[1].seat_id == "seat-2"
    assert outcomes[1].recovered is False
    assert outcomes[1].status == "input_purity_violation"
    assert outcomes[2].seat_id == "seat-3"
    assert outcomes[2].recovered is True
