"""Behavioral tests for ``fractalpus.ghost_hands.focus_bridge_parity_verifier``."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.focus_bridge_parity_verifier import (
    FocusBridgeParityReport,
    FocusBridgeParityVerdict,
    verify_focus_bridge_parity,
    verify_focus_bridge_parity_batch,
)
from fractalpus.ghost_hands.native_focus_guard_bridge import (
    verify_focus_guard_parity,
)


def _clean_allow_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "foreground_hwnd": 100,
        "human_desktop_id": "human-desk",
        "lease_owner": "seat-a",
        "lease_desktop_id": "agent-desk-1",
        "lease_expires_at_ms": 10_000,
        "last_human_input_ms": 1_000,
        "seat_id": "seat-a",
        "desktop_id": "agent-desk-1",
        "target_hwnd": 200,
        "requires_focus": True,
        "requested_at_ms": 5_000,
        "cooldown_ms": 2_000,
    }
    payload.update(overrides)
    return payload


def _is_valid_utc_iso(ts: str) -> bool:
    parsed = datetime.fromisoformat(ts)
    return parsed.tzinfo is not None and parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def test_clean_allow_parity_match() -> None:
    payload = _clean_allow_payload()

    def _native_ok(inp: dict[str, Any], **_: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "decision": "allow",
            "reason_code": "CLEAR",
            "allow": True,
            "reason_codes": ["CLEAR"],
        }

    verdict = verify_focus_bridge_parity(
        payload,
        expected_focus_hwnd=100,
        expected_target_hwnd=200,
        expected_desktop_id="agent-desk-1",
        native_evaluator=_native_ok,
    )
    assert isinstance(verdict, FocusBridgeParityVerdict)
    assert verdict.status == "ok"
    assert verdict.allow is True
    assert verdict.parity_ok is True
    assert verdict.focus_theft_detected is False
    assert verdict.backend == "native_blood_s0"
    assert verdict.reasons == ("CLEAR",)
    assert _is_valid_utc_iso(verdict.checked_at)

    serialized = json.loads(json.dumps(verdict.to_dict()))
    assert serialized["status"] == "ok"
    assert serialized["allow"] is True
    assert serialized["parity_ok"] is True


def test_focus_theft_target_is_foreground_hwnd_fails_closed() -> None:
    payload = _clean_allow_payload(foreground_hwnd=200, target_hwnd=200, requires_focus=True)
    verdict = verify_focus_bridge_parity(payload)
    assert verdict.status == "fail_closed"
    assert verdict.allow is False
    assert verdict.focus_theft_detected is True
    assert "TARGET_IS_FOREGROUND_HWND" in verdict.reasons
    assert "block_focus_steal" in verdict.reasons


def test_focus_theft_human_desktop_fails_closed() -> None:
    payload = _clean_allow_payload(
        desktop_id="human-desk",
        lease_desktop_id="human-desk",
        human_desktop_id="human-desk",
        requires_focus=True,
    )
    verdict = verify_focus_bridge_parity(payload)
    assert verdict.status == "fail_closed"
    assert verdict.allow is False
    assert verdict.focus_theft_detected is True
    assert "FOCUS_ON_HUMAN_DESKTOP" in verdict.reasons
    assert "block_focus_steal" in verdict.reasons


def test_expected_state_mismatch_fails_closed() -> None:
    payload = _clean_allow_payload(foreground_hwnd=100, target_hwnd=200, desktop_id="agent-desk-1")
    verdict = verify_focus_bridge_parity(
        payload,
        expected_focus_hwnd=999,
        expected_target_hwnd=888,
        expected_desktop_id="other-desk",
    )
    assert verdict.status == "fail_closed"
    assert verdict.allow is False
    assert verdict.focus_theft_detected is True
    assert "EXPECTED_FOREGROUND_HWND_MISMATCH" in verdict.reasons
    assert "EXPECTED_TARGET_HWND_MISMATCH" in verdict.reasons
    assert "EXPECTED_DESKTOP_ID_MISMATCH" in verdict.reasons


def test_parity_divergence_fails_closed() -> None:
    payload = _clean_allow_payload()

    def _native_divergent(inp: dict[str, Any], **_: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "decision": "block_focus_steal",
            "reason_code": "TARGET_IS_FOREGROUND_HWND",
            "allow": False,
            "reason_codes": ["TARGET_IS_FOREGROUND_HWND"],
        }

    verdict = verify_focus_bridge_parity(payload, native_evaluator=_native_divergent)
    assert verdict.status == "fail_closed"
    assert verdict.allow is False
    assert verdict.parity_ok is False
    assert verdict.focus_theft_detected is True
    assert "PARITY_MISMATCH" in verdict.reasons


def test_require_native_missing_binary_fails_closed(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does_not_exist_focus_guard_s0"
    verdict = verify_focus_bridge_parity(
        _clean_allow_payload(),
        binary_path=missing_bin,
        require_native=True,
    )
    assert verdict.status == "fail_closed"
    assert verdict.allow is False
    assert verdict.parity_ok is False
    assert "NATIVE_BRIDGE_UNAVAILABLE" in verdict.reasons


def test_malformed_and_empty_inputs_fail_closed() -> None:
    empty_verdict = verify_focus_bridge_parity("   ")
    assert empty_verdict.status == "fail_closed"
    assert empty_verdict.allow is False
    assert "EMPTY_INPUT" in empty_verdict.reasons

    bad_json_verdict = verify_focus_bridge_parity("{not valid json")
    assert bad_json_verdict.status == "fail_closed"
    assert bad_json_verdict.allow is False
    assert "MALFORMED_INPUT" in bad_json_verdict.reasons


def test_batch_verification_report_and_json_serializability() -> None:
    cases = [
        _clean_allow_payload(),
        _clean_allow_payload(foreground_hwnd=200, target_hwnd=200, requires_focus=True),
        "{bad json",
    ]
    report = verify_focus_bridge_parity_batch(cases)
    assert isinstance(report, FocusBridgeParityReport)
    assert report.status == "fail_closed"
    assert report.allow is False
    assert report.total_checked == 3
    assert report.passed_count == 1
    assert report.fail_closed_count == 2
    assert report.focus_theft_count == 1
    assert _is_valid_utc_iso(report.checked_at)

    serialized = json.loads(json.dumps(report.to_dict()))
    assert serialized["total_checked"] == 3
    assert len(serialized["verdicts"]) == 3


def test_live_bridge_entrypoint_verify_focus_guard_parity() -> None:
    """Invoke ``native_focus_guard_bridge.verify_focus_guard_parity`` end-to-end."""

    def _native_ok(inp: dict[str, Any], **_: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "backend": "native_blood_s0",
            "decision": "allow",
            "reason_code": "CLEAR",
            "allow": True,
            "reason_codes": ["CLEAR"],
        }

    ok_verdict = verify_focus_guard_parity(
        _clean_allow_payload(),
        expected_focus_hwnd=100,
        expected_target_hwnd=200,
        expected_desktop_id="agent-desk-1",
        native_evaluator=_native_ok,
    )
    assert isinstance(ok_verdict, FocusBridgeParityVerdict)
    assert ok_verdict.status == "ok"
    assert ok_verdict.allow is True
    assert ok_verdict.parity_ok is True
    assert ok_verdict.focus_theft_detected is False
    assert ok_verdict.backend == "native_blood_s0"
    assert ok_verdict.reasons == ("CLEAR",)
    assert _is_valid_utc_iso(ok_verdict.checked_at)

    theft_verdict = verify_focus_guard_parity(
        _clean_allow_payload(foreground_hwnd=200, target_hwnd=200, requires_focus=True),
    )
    assert isinstance(theft_verdict, FocusBridgeParityVerdict)
    assert theft_verdict.status == "fail_closed"
    assert theft_verdict.allow is False
    assert theft_verdict.focus_theft_detected is True
    assert "TARGET_IS_FOREGROUND_HWND" in theft_verdict.reasons
    assert "block_focus_steal" in theft_verdict.reasons

    serialized = json.loads(json.dumps(theft_verdict.to_dict()))
    assert serialized["status"] == "fail_closed"
    assert serialized["allow"] is False
    assert serialized["focus_theft_detected"] is True
