"""Unit tests for Canon Law 1 live perception roundtrip proof (YW-1 / #7691)."""

from __future__ import annotations

import hashlib
import time

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.live_perception_roundtrip_proof import (
    run_perception_roundtrip_proof,
    verify_jev_provenance,
    verify_redaction_applied,
)
from fractalpus.ghost_hands.perception import (
    JevGroundingReceipt,
    dispatch_perception,
    encode_png,
    redact_sensitive_regions,
)
from fractalpus.ghost_hands.seat_runtime import CanonLawViolationError, CapturedFrame


def _make_frame(width: int = 8, height: int = 8, color: tuple[int, int, int, int] = (200, 100, 50, 255)) -> CapturedFrame:
    pixels = bytes(color) * (width * height)
    png = encode_png(width, height, pixels, channels=4)
    return CapturedFrame(
        png_bytes=png,
        width=width,
        height=height,
        seat_id="seat-1",
        surface_kind="desktop",
        timestamp_ns=time.time_ns(),
        frame_sha256=hashlib.sha256(png).hexdigest(),
    )


def _mock_jev_transport(_payload: dict) -> dict:
    return {
        "call_id": "req-yw1-001",
        "confidence": 0.94,
        "target_mark_id": 1,
        "usage": {"input_tokens": 1000, "output_tokens": 20},
        "answers": {
            "present": {"noul": 0.94},
            "locate": {"box": {"top": 0.1, "bottom": 0.4, "left": 0.1, "right": 0.5}},
        },
    }


def test_roundtrip_proof_succeeds_end_to_end() -> None:
    before = _make_frame(8, 8, (200, 100, 50, 255))
    after = _make_frame(8, 8, (20, 100, 50, 255))
    ax_tree = {
        "role": "window",
        "name": "Editor",
        "bbox": [0, 0, 8, 8],
        "children": [
            {"role": "button", "name": "Run", "bbox": [1, 1, 5, 4]},
        ],
    }

    report = run_perception_roundtrip_proof(
        before,
        after_frame=after,
        ax_tree=ax_tree,
        prompt="Click Run button",
        sensitive_regions=[(0, 0, 2, 2)],
        transport=_mock_jev_transport,
    )

    assert report.ok is True
    assert report.reasons == ()
    assert report.frame_validation.ok is True
    assert report.redaction_verification.ok is True
    assert report.redaction_verification.verified_black_pixels == 4
    assert report.pixel_delta is not None
    assert report.pixel_delta.changed_pixels == 64
    assert report.pixel_delta.changed_ratio == pytest.approx(1.0)
    assert report.ax_elements_count == 2
    assert report.ax_readonly_enforced is True
    assert report.som_marks_count == 2
    assert report.jev_provenance.ok is True
    assert report.jev_provenance.execution_kind == "hosted_api"
    assert report.jev_provenance.model == HOSTED_JEV_MODEL_ID
    assert report.jev_provenance.endpoint == HOSTED_JEV_ENDPOINT
    assert len(report.proof_sha256) == 64


def test_roundtrip_proof_rejects_write_action_in_ax_tree() -> None:
    frame = _make_frame(4, 4)
    bad_tree = {
        "role": "button",
        "name": "Submit",
        "bbox": [0, 0, 4, 4],
        "action": "click",
    }

    with pytest.raises(CanonLawViolationError):
        run_perception_roundtrip_proof(
            frame,
            ax_tree=bad_tree,
            transport=_mock_jev_transport,
        )


def test_roundtrip_proof_rejects_allow_write_flag() -> None:
    frame = _make_frame(4, 4)
    with pytest.raises(CanonLawViolationError):
        run_perception_roundtrip_proof(
            frame,
            ax_tree={"role": "window", "name": "App"},
            allow_write=True,
            transport=_mock_jev_transport,
        )


def test_verify_redaction_detects_unredacted_pixels() -> None:
    frame = _make_frame(4, 4, (255, 0, 0, 255))
    bad = verify_redaction_applied(frame.png_bytes, [(0, 0, 2, 2)])
    assert bad.ok is False
    assert "unredacted_pixel_in_sensitive_region" in bad.reasons

    redacted = redact_sensitive_regions(frame.png_bytes, [(0, 0, 2, 2)])
    good = verify_redaction_applied(redacted, [(0, 0, 2, 2)])
    assert good.ok is True
    assert good.verified_black_pixels == 4


def test_verify_jev_provenance_rejects_local_only_and_zero_cost_spoof() -> None:
    sha = "a" * 64
    receipt = JevGroundingReceipt(
        model=HOSTED_JEV_MODEL_ID,
        execution_kind="local_only",
        redaction_applied=True,
        redacted_regions_count=1,
        frame_sha256=sha,
        redacted_frame_sha256=sha,
        target_mark_id=1,
        confidence=0.9,
        raw_response={"local_only": True, "zero_cost": True},
    )
    res = verify_jev_provenance(receipt)
    assert res.ok is False
    assert any("invalid_execution_kind" in r for r in res.reasons)
    assert "forbidden_local_only_claim:local_only" in res.reasons
    assert "forbidden_zero_cost_claim:zero_cost" in res.reasons


def test_dispatch_perception_roundtrip_proof_wiring() -> None:
    frame = _make_frame(4, 4)
    result = dispatch_perception(
        "roundtrip-proof",
        before_frame=frame,
        ax_tree={"role": "window", "name": "Test", "bbox": [0, 0, 4, 4]},
        sensitive_regions=[(0, 0, 1, 1)],
        transport=_mock_jev_transport,
    )
    assert result["ok"] is True
    assert result["jev_provenance"]["execution_kind"] == "hosted_api"
