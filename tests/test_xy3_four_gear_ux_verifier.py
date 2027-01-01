"""Tests for XY-3 (#7524): 4-Gear Modality-True UX Verifier."""

from __future__ import annotations

from dataclasses import replace

from fractalpus.multimodal_qa.four_gear_ux_verifier import (
    GearSignal,
    verify_four_gear_ux_receipt,
    verify_ux_four_gear,
)
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    HardwareTraceReceipt,
    ModalityTrueUXJudge,
    encode_png_rgb,
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


def _valid_trace() -> HardwareTraceReceipt:
    return HardwareTraceReceipt(
        input_kind="mouse_click",
        event_count=2,
        trace_sha256="a" * 64,
    )


def test_s0_detects_pixel_and_tile_delta() -> None:
    before = _solid_png(8, 8, (10, 10, 10))
    after = _solid_png(8, 8, (220, 220, 220))
    receipt = verify_ux_four_gear(
        before,
        after,
        action_id="act-1",
        capture_provenance="sandbox_browser_tab",
        hardware_trace=_valid_trace(),
    )
    assert receipt.passed is True
    assert receipt.status == "verified"
    assert receipt.provenance_level == "unit_verified"
    assert receipt.stage_b_paused is True
    assert verify_four_gear_ux_receipt(receipt) is True
    assert receipt.gears[0].gear == "S0"


def test_s1_blocks_disallowed_provenance() -> None:
    before = _solid_png(4, 4, (0, 0, 0))
    after = _solid_png(4, 4, (255, 255, 255))
    called = False

    def _s1(_b: bytes, _a: bytes, _ctx: dict[str, object]) -> GearSignal:
        nonlocal called
        called = True
        return GearSignal(gear="S1", status="verified", passed=True, confidence=0.95)

    receipt = verify_ux_four_gear(
        before,
        after,
        action_id="act-priv",
        capture_provenance="user_personal_desktop",
        s1_vision_hook=_s1,
    )
    assert called is False
    assert receipt.status == "blocked_privacy"
    assert receipt.passed is False
    assert receipt.provenance_level == "unit_verified"
    assert verify_four_gear_ux_receipt(receipt) is True


def test_live_verified_only_when_attested_valid_trace_no_proxy_keys() -> None:
    before = _solid_png(4, 4, (0, 0, 0))
    after = _solid_png(4, 4, (200, 200, 200))

    def _s1(_b: bytes, _a: bytes, _ctx: dict[str, object]) -> GearSignal:
        return GearSignal(
            gear="S1",
            status="verified",
            passed=True,
            confidence=0.92,
            live_attested=True,
        )

    live_receipt = verify_ux_four_gear(
        before,
        after,
        action_id="act-live",
        capture_provenance="isolated_hdesk_hwnd",
        hardware_trace=_valid_trace(),
        require_hardware_trace=True,
        s1_vision_hook=_s1,
        live_hosted_attested=True,
    )
    assert live_receipt.provenance_level == "live_verified"
    assert verify_four_gear_ux_receipt(live_receipt) is True

    proxy_receipt = verify_ux_four_gear(
        before,
        after,
        action_id="act-proxy",
        capture_provenance="isolated_hdesk_hwnd",
        hardware_trace=_valid_trace(),
        metadata={"proxy_pass": True, "exit_code": 0},
        s1_vision_hook=_s1,
        live_hosted_attested=True,
    )
    assert proxy_receipt.provenance_level == "unit_verified"
    assert "proxy_pass" in proxy_receipt.ignored_proxy_keys
    assert "exit_code" in proxy_receipt.ignored_proxy_keys


def test_s2_and_s2_5_escalate_only_on_conflict_or_low_confidence() -> None:
    before = _solid_png(4, 4, (0, 0, 0))
    after = _solid_png(4, 4, (200, 200, 200))
    s2_calls = 0
    s2_5_calls = 0

    def _s1_conflict(_b: bytes, _a: bytes, _ctx: dict[str, object]) -> GearSignal:
        return GearSignal(gear="S1", status="mismatch", passed=False, confidence=0.40)

    def _s2_uncertain(_ctx: dict[str, object]) -> GearSignal:
        nonlocal s2_calls
        s2_calls += 1
        return GearSignal(gear="S2", status="ambiguous_escalated", passed=False, confidence=0.50)

    def _s2_5_resolve(_ctx: dict[str, object]) -> GearSignal:
        nonlocal s2_5_calls
        s2_5_calls += 1
        return GearSignal(gear="S2.5", status="verified", passed=True, confidence=0.90)

    receipt = verify_ux_four_gear(
        before,
        after,
        action_id="act-esc",
        capture_provenance="repo_static_asset",
        s1_vision_hook=_s1_conflict,
        s2_critique_hook=_s2_uncertain,
        s2_5_escalation_hook=_s2_5_resolve,
        confidence_threshold=0.75,
    )
    assert s2_calls == 1
    assert s2_5_calls == 1
    assert receipt.passed is True
    assert [g.gear for g in receipt.gears] == ["S0", "S1", "S2", "S2.5"]
    assert verify_four_gear_ux_receipt(receipt) is True

    tampered = replace(receipt, passed=False)
    assert verify_four_gear_ux_receipt(tampered) is False


def test_judge_evaluate_four_gear_delegates_cleanly() -> None:
    judge = ModalityTrueUXJudge()
    before = _solid_png(4, 4, (5, 5, 5))
    after = _solid_png(4, 4, (5, 5, 5))
    receipt = judge.evaluate_four_gear(
        before,
        after,
        action_id="act-judge",
        capture_provenance="sandbox_browser_tab",
    )
    assert receipt.passed is False
    assert receipt.status == "mismatch"
    assert verify_four_gear_ux_receipt(receipt) is True
