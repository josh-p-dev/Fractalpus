"""Behavioral tests for IE-2 (#9448): Four-Gear UX Grounding Verifier."""

from __future__ import annotations

from dataclasses import replace

from fractalpus.multimodal_qa.four_gear_ux_grounding_verifier import (
    CANONICAL_GEAR_SEQUENCE,
    FourGearUXGroundingReport,
    verify_four_gear_ux_grounding,
    verify_grounding_report_hash,
)
from fractalpus.multimodal_qa.four_gear_ux_verifier import (
    GearSignal,
    verify_receipt_grounding,
    verify_ux_four_gear,
)
from fractalpus.multimodal_qa.modality_true_ux_judge import (
    HardwareTraceReceipt,
    encode_png_rgb,
)


def _solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    return encode_png_rgb(width, height, bytes(rgb) * (width * height))


def _valid_trace() -> HardwareTraceReceipt:
    return HardwareTraceReceipt(
        input_kind="mouse_click",
        event_count=2,
        trace_sha256="b" * 64,
    )


def _cited_gear(gear: str, rubric_id: str, *, passed: bool = True, confidence: float = 0.9) -> GearSignal:
    return GearSignal(
        gear=gear,  # type: ignore[arg-type]
        status="verified" if passed else "ambiguous_escalated",
        passed=passed,
        confidence=confidence,
        reason="ok",
        metrics=(
            ("rubric_citation", rubric_id),
            ("media_modality", "pixel"),
        ),
    )


def test_complete_cited_four_gear_run_passes() -> None:
    gears = [
        _cited_gear("S0", "rubric:pixel-delta"),
        _cited_gear("S1", "rubric:jev-vision"),
        _cited_gear("S2", "rubric:deepseek-critique"),
        _cited_gear("S2.5", "rubric:deep-escalation"),
    ]
    report = verify_four_gear_ux_grounding(
        action_id="ie2-valid",
        gears=gears,
        capture_provenance="isolated_hdesk_hwnd",
        hardware_trace=_valid_trace(),
        require_hardware_trace=True,
        media_modalities=("pixel", "audio"),
        passed=True,
        status="verified",
    )
    assert isinstance(report, FourGearUXGroundingReport)
    assert report.ok is True
    assert report.missing_gears == ()
    assert report.observed_gears == CANONICAL_GEAR_SEQUENCE
    assert report.cited_rubric_ids == (
        "rubric:pixel-delta",
        "rubric:jev-vision",
        "rubric:deepseek-critique",
        "rubric:deep-escalation",
    )
    assert report.violations == ()
    assert verify_grounding_report_hash(report) is True

    tampered = replace(report, ok=False)
    assert verify_grounding_report_hash(tampered) is False


def test_skipped_and_out_of_order_gears_rejected() -> None:
    skipped = verify_four_gear_ux_grounding(
        action_id="ie2-skipped",
        gears=[
            _cited_gear("S0", "rubric:pixel-delta"),
            _cited_gear("S2", "rubric:deepseek-critique"),
        ],
        capture_provenance="sandbox_browser_tab",
        hardware_trace=_valid_trace(),
        media_modalities=("pixel",),
    )
    assert skipped.ok is False
    assert skipped.missing_gears == ("S1", "S2.5")
    codes = {v.code for v in skipped.violations}
    assert "SKIPPED_GEAR" in codes

    out_of_order = verify_four_gear_ux_grounding(
        action_id="ie2-order",
        gears=[
            _cited_gear("S0", "rubric:s0"),
            _cited_gear("S2", "rubric:s2"),
            _cited_gear("S1", "rubric:s1"),
            _cited_gear("S2.5", "rubric:s25"),
        ],
        capture_provenance="sandbox_browser_tab",
        hardware_trace=_valid_trace(),
        media_modalities=("pixel",),
    )
    assert out_of_order.ok is False
    assert any(v.code == "OUT_OF_ORDER_GEAR" for v in out_of_order.violations)


def test_missing_rubric_citations_rejected() -> None:
    uncited = GearSignal(gear="S1", status="verified", passed=True, confidence=0.92)
    report = verify_four_gear_ux_grounding(
        action_id="ie2-uncited",
        gears=[
            _cited_gear("S0", "rubric:pixel-delta"),
            uncited,
            _cited_gear("S2", "rubric:deepseek-critique"),
            _cited_gear("S2.5", "rubric:deep-escalation"),
        ],
        capture_provenance="isolated_hdesk_hwnd",
        hardware_trace=_valid_trace(),
        media_modalities=("pixel",),
    )
    assert report.ok is False
    missing_cites = [v for v in report.violations if v.code == "MISSING_RUBRIC_CITATION"]
    assert len(missing_cites) == 1
    assert missing_cites[0].gear == "S1"


def test_canon_law_1_and_proxy_violations_rejected() -> None:
    gears = [
        GearSignal(
            gear="S0",
            status="verified",
            passed=True,
            confidence=0.9,
            metrics=(("rubric_citation", "rubric:pixel-delta"),),
        ),
        GearSignal(
            gear="S1",
            status="verified",
            passed=True,
            confidence=0.9,
            metrics=(("rubric_citation", "rubric:jev-vision"),),
        ),
    ]
    report = verify_four_gear_ux_grounding(
        action_id="ie2-cl1-bad",
        gears=gears,
        required_gears=("S0", "S1"),
        capture_provenance="user_personal_desktop",
        hardware_trace=None,
        require_hardware_trace=True,
        media_modalities=(),
        metadata={"proxy_pass": True, "bpy_bypass": True},
        passed=True,
        status="verified",
    )
    assert report.ok is False
    codes = {v.code for v in report.violations}
    assert "CANON_LAW_1_TRACE_INVALID" in codes
    assert "DISALLOWED_CAPTURE_PROVENANCE" in codes
    assert "MISSING_LIVE_MEDIA_MODALITY" in codes
    assert "PROXY_BYPASS_DETECTED" in codes
    assert "UNGROUNDED_PASS_VERDICT" in codes


def test_verify_receipt_grounding_integration() -> None:
    before = _solid_png(4, 4, (0, 0, 0))
    after = _solid_png(4, 4, (200, 200, 200))

    def _s1(_b: bytes, _a: bytes, _ctx: dict[str, object]) -> GearSignal:
        return _cited_gear("S1", "rubric:jev-vision", passed=True, confidence=0.92)

    receipt = verify_ux_four_gear(
        before,
        after,
        action_id="ie2-receipt",
        capture_provenance="isolated_hdesk_hwnd",
        hardware_trace=_valid_trace(),
        require_hardware_trace=True,
        s1_vision_hook=_s1,
    )
    report = verify_receipt_grounding(
        receipt,
        required_gears=("S0", "S1"),
        media_modalities=("pixel",),
    )
    # S0 emitted by verify_ux_four_gear has no rubric citation by default, so it is flagged cleanly
    assert report.ok is False
    assert any(v.code == "MISSING_RUBRIC_CITATION" and v.gear == "S0" for v in report.violations)
    assert verify_grounding_report_hash(report) is True

    # With rubric citation check disabled, the receipt passes grounding
    relaxed = verify_receipt_grounding(
        receipt,
        required_gears=("S0", "S1"),
        require_rubric_citations=False,
        media_modalities=("pixel",),
    )
    assert relaxed.ok is True
    assert verify_grounding_report_hash(relaxed) is True
