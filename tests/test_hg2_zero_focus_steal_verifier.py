"""Tests for HG-2 (#9272) Zero-Focus-Steal Proof Hardware-Isolation Verifier."""

from __future__ import annotations

import copy
from typing import Any

from fractalpus.ghost_hands.zero_focus_steal_proof import (
    FocusFaultOutcome,
    ZeroFocusStealProofReport,
    run_zero_focus_steal_proof,
)
from fractalpus.ghost_hands.zero_focus_steal_verifier import (
    sha384_hex,
    verify_receipt,
    verify_zero_focus_steal_proof,
    verify_zero_focus_steal_receipt,
)


def _clean_report() -> ZeroFocusStealProofReport:
    return ZeroFocusStealProofReport(
        all_passed=True,
        focus_steals_observed=0,
        total_cases=2,
        passed_cases=2,
        failed_cases=0,
        backend="stdlib_fallback",
        verification_mode="unit_verified",
        foreground_hwnd_before=1001,
        foreground_hwnd_after=1001,
        foreground_hwnd_changed=False,
        outcomes=(
            FocusFaultOutcome(
                case_id="target_is_foreground_hwnd",
                passed=True,
                expected_allow=False,
                actual_allow=False,
                actual_decision="block_focus_steal",
                actual_reason_code="TARGET_IS_FOREGROUND_HWND",
                backend="stdlib_fallback",
                focus_steal_observed=False,
                detail="ok",
            ),
            FocusFaultOutcome(
                case_id="isolated_valid_seat_allowed",
                passed=True,
                expected_allow=True,
                actual_allow=True,
                actual_decision="allow",
                actual_reason_code="CLEAR",
                backend="stdlib_fallback",
                focus_steal_observed=False,
                detail="ok",
            ),
        ),
    )


def test_clean_isolated_proof_passes_with_valid_sha384_receipt() -> None:
    report = _clean_report()
    receipt = verify_zero_focus_steal_proof(report, verified_at_utc="2027-01-01T00:00:00+00:00")

    assert receipt.verified is True
    assert receipt.focus_regression_detected is False
    assert receipt.synthetic_bypass_detected is False
    assert receipt.violations == ()
    assert len(receipt.proof_digest_sha384) == 96
    assert len(receipt.verdict_digest_sha384) == 96
    assert len(receipt.receipt_digest_sha384) == 96
    assert verify_receipt(receipt) is True
    assert verify_zero_focus_steal_receipt(receipt.to_dict()) is True


def test_focus_regression_hwnd_change_and_steal_count() -> None:
    report = _clean_report()
    payload = report.to_dict()
    payload["foreground_hwnd_after"] = 9999
    payload["foreground_hwnd_changed"] = True
    payload["focus_steals_observed"] = 1

    receipt = verify_zero_focus_steal_proof(payload)
    codes = {v.code for v in receipt.violations}

    assert receipt.verified is False
    assert receipt.focus_regression_detected is True
    assert receipt.synthetic_bypass_detected is False
    assert "FOREGROUND_HWND_CHANGED" in codes
    assert "FOREGROUND_HWND_MISMATCH" in codes
    assert "FOCUS_STEALS_OBSERVED" in codes
    assert verify_receipt(receipt) is True


def test_focus_regression_probe_outcome_detected() -> None:
    payload = _clean_report().to_dict()
    payload["outcomes"][0]["focus_steal_observed"] = True
    payload["outcomes"][0]["is_focus_steal_probe"] = True
    payload["outcomes"][0]["actual_allow"] = True

    receipt = verify_zero_focus_steal_proof(payload)
    codes = {v.code for v in receipt.violations}

    assert receipt.verified is False
    assert receipt.focus_regression_detected is True
    assert "PROBE_FOCUS_STEAL_OBSERVED" in codes
    assert "PROBE_FOCUS_STEAL_ALLOWED" in codes


def test_synthetic_bypass_markers_detected_deterministically() -> None:
    payload = _clean_report().to_dict()
    payload["outcomes"][0]["detail"] = "fallback used WM_SETTEXT and Runtime.evaluate"
    metadata: dict[str, Any] = {"driver": "osc_bypass"}
    trace = ["invoked blender --background --python script.py", "fluidsynth render"]

    receipt_a = verify_zero_focus_steal_proof(
        payload,
        metadata=metadata,
        trace=trace,
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )
    receipt_b = verify_zero_focus_steal_proof(
        payload,
        metadata=metadata,
        trace=trace,
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )

    markers = {v.matched_marker for v in receipt_a.violations if v.matched_marker is not None}
    assert receipt_a.verified is False
    assert receipt_a.synthetic_bypass_detected is True
    assert receipt_a.focus_regression_detected is False
    assert {"wm_settext", "runtime.evaluate", "osc_bypass", "--background --python", "fluidsynth"} <= markers
    assert receipt_a.to_dict() == receipt_b.to_dict()


def test_sha384_receipt_tamper_detection() -> None:
    receipt = verify_zero_focus_steal_proof(
        _clean_report(),
        verified_at_utc="2027-01-01T00:00:00+00:00",
    )
    base = receipt.to_dict()

    tampered_payload = copy.deepcopy(base)
    tampered_payload["proof_payload"]["foreground_hwnd_after"] = 4040
    assert verify_receipt(tampered_payload) is False

    tampered_verdict = copy.deepcopy(base)
    tampered_verdict["verified"] = False
    assert verify_receipt(tampered_verdict) is False

    tampered_digest = copy.deepcopy(base)
    tampered_digest["receipt_digest_sha384"] = "0" * 96
    assert verify_receipt(tampered_digest) is False


def test_canonical_determinism_and_digest_matching() -> None:
    report = _clean_report()
    r1 = verify_zero_focus_steal_proof(report, verified_at_utc="2027-01-01T00:00:00+00:00")
    r2 = report.verify_isolation(verified_at_utc="2027-01-01T00:00:00+00:00")

    assert r1.proof_digest_sha384 == r2.proof_digest_sha384
    assert r1.verdict_digest_sha384 == r2.verdict_digest_sha384
    assert r1.receipt_digest_sha384 == r2.receipt_digest_sha384
    assert r1.proof_digest_sha384 == sha384_hex(report.to_dict())


def test_run_zero_focus_steal_proof_backward_compatibility() -> None:
    report = run_zero_focus_steal_proof(hwnd_sampler=lambda: 1001)
    as_dict = report.to_dict()

    expected_keys = {
        "all_passed",
        "focus_steals_observed",
        "total_cases",
        "passed_cases",
        "failed_cases",
        "backend",
        "verification_mode",
        "foreground_hwnd_before",
        "foreground_hwnd_after",
        "foreground_hwnd_changed",
        "outcomes",
    }
    assert expected_keys <= set(as_dict.keys())
    receipt = report.verify_isolation()
    assert receipt.verified is True
    assert verify_receipt(receipt) is True
