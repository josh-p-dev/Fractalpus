"""Behavioral tests for HK-2 readiness-probe integrity verifier."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.readiness_probe import (
    HONESTY_LADDER_STATES,
    CreativeSeatReadiness,
    WindowsReadinessSnapshot,
    build_readiness_recovery_plan,
    evaluate_creative_seat_readiness,
    probe_windows_readiness,
    validate_readiness_snapshot,
    verify_readiness_integrity,
)
from fractalpus.ghost_hands.readiness_probe_integrity_verifier import (
    SCHEMA_VERSION,
    verify_readiness_probe_integrity,
    verify_recovery_plan_integrity,
    verify_seat_readiness_integrity,
    verify_snapshot_honesty,
)


def _synthetic_gh_path() -> str:
    return str(Path("synthetic") / "bin" / "gh")


def _healthy_snapshot(**overrides: Any) -> WindowsReadinessSnapshot:
    base: dict[str, Any] = {
        "platform": "win32",
        "cpu_count": 8,
        "cpu_load_1m": 1.25,
        "cpu_load_source": "windows.GetSystemTimes",
        "gh_cli_path": _synthetic_gh_path(),
        "gh_cli_available": True,
        "orchestrator_exportable": True,
        "yield_gate_ready": True,
        "focus_guard_ready": True,
        "timed_out": False,
        "error": None,
    }
    base.update(overrides)
    return WindowsReadinessSnapshot(**base)


def test_healthy_snapshot_seat_and_recovery_plan_pass() -> None:
    snap = _healthy_snapshot()
    validation = validate_readiness_snapshot(snap)
    assert validation.ok is True

    seat = evaluate_creative_seat_readiness(
        "seat-alpha", snap, window_alive=True, lease_active=True
    )
    assert seat.state == "live_verified"
    assert seat.live_verified is True

    plan = build_readiness_recovery_plan([seat])
    receipt = verify_readiness_probe_integrity(
        snap,
        seats=[seat],
        recovery_plan=plan,
        window_alive=True,
        lease_active=True,
        claimed_state="live_verified",
    )

    assert receipt.ok is True
    assert receipt.status == "pass"
    assert receipt.schema_version == SCHEMA_VERSION
    assert receipt.honesty_state == "live_verified"
    assert receipt.summary["error_count"] == 0
    assert receipt.summary["warning_count"] == 0
    assert receipt.hardware_capabilities["cpu_load_real"] is True
    assert receipt.hardware_capabilities["canon_law_1_hardware_input_only"] is True

    payload = receipt.to_dict()
    encoded = json.dumps(payload, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded["ok"] is True
    assert decoded["honesty_state"] in HONESTY_LADDER_STATES
    assert decoded["summary"]["seats_checked"] == 1
    assert decoded["summary"]["recovery_plan_checked"] is True


def test_live_probe_windows_readiness_produces_valid_receipt() -> None:
    snap = probe_windows_readiness()
    seat = evaluate_creative_seat_readiness("seat-live", snap)
    plan = build_readiness_recovery_plan([seat])
    receipt = verify_readiness_probe_integrity(
        snap,
        seats=[seat],
        recovery_plan=plan,
        verification_mode="live_probe",
    )

    assert receipt.verification_mode == "live_probe"
    assert receipt.hardware_capabilities["snapshot_present"] is True
    assert receipt.honesty_state in HONESTY_LADDER_STATES
    assert receipt.checked_at.endswith("+00:00")
    assert json.loads(json.dumps(receipt.to_dict()))["schema_version"] == SCHEMA_VERSION


def test_detects_fake_live_verified_on_fallback_cpu_source() -> None:
    snap = _healthy_snapshot(cpu_load_1m=0.0, cpu_load_source="fallback.unavailable")
    findings = verify_snapshot_honesty(snap, claimed_state="live_verified")
    codes = {f.code for f in findings}
    assert "cpu_load_fallback_source" in codes
    assert "fake_live_verified_claim" in codes

    forged_seat = CreativeSeatReadiness(
        seat_id="seat-forged",
        state="live_verified",
        live_verified=True,
        reasons=(),
        recovery_actions=(),
    )
    seat_findings = verify_seat_readiness_integrity(forged_seat, snap)
    seat_codes = {f.code for f in seat_findings}
    assert "seat_overstates_snapshot_state" in seat_codes
    assert "seat_missing_expected_reasons" in seat_codes


def test_detects_nonzero_cpu_load_with_fallback_source() -> None:
    snap = _healthy_snapshot(cpu_load_1m=2.5, cpu_load_source="fallback.unavailable")
    findings = verify_snapshot_honesty(snap)
    assert any(f.code == "cpu_load_fallback_nonzero_value" for f in findings)


def test_detects_missing_and_contradictory_gh_cli_path() -> None:
    missing_path = _healthy_snapshot(gh_cli_available=True, gh_cli_path=None)
    missing_findings = verify_snapshot_honesty(missing_path, claimed_state="live_verified")
    missing_codes = {f.code for f in missing_findings}
    assert "snapshot_validation_missing_gh_cli_path" in missing_codes
    assert "fake_live_verified_claim" in missing_codes

    contradictory = _healthy_snapshot(
        gh_cli_available=False, gh_cli_path=_synthetic_gh_path()
    )
    contra_findings = verify_snapshot_honesty(contradictory)
    assert any(f.code == "contradictory_gh_cli_state" for f in contra_findings)


def test_detects_timeout_and_error_masking() -> None:
    timed_out_snap = _healthy_snapshot(timed_out=True, error="yield_gate_timeout")
    findings = verify_snapshot_honesty(timed_out_snap, claimed_state="live_verified")
    codes = {f.code for f in findings}
    assert "snapshot_validation_probe_timed_out" in codes
    assert "snapshot_validation_probe_error" in codes
    assert "fake_live_verified_claim" in codes


def test_detects_false_guard_and_orchestrator_flags() -> None:
    snap = _healthy_snapshot(
        yield_gate_ready=False,
        focus_guard_ready=False,
        orchestrator_exportable=False,
    )
    receipt = verify_readiness_probe_integrity(snap, claimed_state="live_verified")
    assert receipt.ok is False
    assert receipt.honesty_state == "unavailable"
    codes = {f.code for f in receipt.findings}
    assert "yield_gate_ready_false" in codes
    assert "focus_guard_ready_false" in codes
    assert "orchestrator_unavailable" in codes
    assert "fake_live_verified_claim" in codes


def test_detects_stale_and_future_timestamps() -> None:
    base = _healthy_snapshot().to_dict()
    stale = {**base, "timestamp_ns": 1_000}
    stale_findings = verify_snapshot_honesty(
        stale, now_ns=10_000, max_age_ns=5_000, claimed_state="live_verified"
    )
    stale_codes = {f.code for f in stale_findings}
    assert "snapshot_validation_stale_timestamp" in stale_codes
    assert "fake_live_verified_claim" in stale_codes

    future = {**base, "timestamp_ns": 20_000}
    future_findings = verify_snapshot_honesty(
        future, now_ns=10_000, max_age_ns=5_000, claimed_state="live_verified"
    )
    future_codes = {f.code for f in future_findings}
    assert "snapshot_validation_future_timestamp" in future_codes
    assert "fake_live_verified_claim" in future_codes


def test_detects_missing_optional_probe_keys() -> None:
    partial_dict: dict[str, Any] = {
        "platform": "win32",
        "cpu_count": 4,
        "cpu_load_1m": 0.5,
        "cpu_load_source": "windows.GetSystemTimes",
        "gh_cli_path": _synthetic_gh_path(),
        "gh_cli_available": True,
        "orchestrator_exportable": True,
    }
    findings = verify_snapshot_honesty(partial_dict)
    codes = {f.code for f in findings}
    assert "missing_yield_gate_ready_probe" in codes
    assert "missing_focus_guard_ready_probe" in codes
    assert "missing_timed_out_field" in codes
    assert "missing_error_field" in codes


def test_detects_missing_snapshot_and_fake_live_claim() -> None:
    receipt = verify_readiness_probe_integrity(None, claimed_state="live_verified")
    assert receipt.ok is False
    assert receipt.honesty_state == "unverified"
    codes = {f.code for f in receipt.findings}
    assert "missing_snapshot" in codes
    assert "fake_live_verified_missing_snapshot" in codes


def test_seat_validation_catches_internal_contradictions() -> None:
    snap = _healthy_snapshot()
    mismatched_flag = CreativeSeatReadiness(
        seat_id="seat-bad-flag",
        state="degraded",
        live_verified=True,
        reasons=(),
        recovery_actions=(),
    )
    findings = verify_seat_readiness_integrity(mismatched_flag, snap)
    codes = {f.code for f in findings}
    assert "seat_live_verified_mismatch" in codes
    assert "missing_non_live_reasons" in codes
    assert "missing_recovery_actions" in codes


def test_recovery_plan_integrity_detects_tampering() -> None:
    healthy = _healthy_snapshot()
    degraded = _healthy_snapshot(yield_gate_ready=False)
    seat_a = evaluate_creative_seat_readiness("seat-a", healthy)
    seat_b = evaluate_creative_seat_readiness("seat-b", degraded)
    seats = [seat_a, seat_b]

    valid_plan = build_readiness_recovery_plan(seats)
    assert verify_recovery_plan_integrity(valid_plan, seats) == ()

    tampered = dict(valid_plan)
    tampered["all_live_verified"] = True
    tampered["recovery_queue"] = []
    findings = verify_recovery_plan_integrity(tampered, seats)
    codes = {f.code for f in findings}
    assert "recovery_plan_all_live_mismatch" in codes
    assert "recovery_queue_seat_mismatch" in codes


def test_live_entrypoint_verify_readiness_integrity_end_to_end() -> None:
    snap = _healthy_snapshot()
    seat = evaluate_creative_seat_readiness(
        "seat-entrypoint", snap, window_alive=True, lease_active=True
    )
    plan = build_readiness_recovery_plan([seat])
    receipt_dict = verify_readiness_integrity(
        snap,
        seats=[seat],
        recovery_plan=plan,
        window_alive=True,
        lease_active=True,
        claimed_state="live_verified",
        verification_mode="live_entrypoint",
    )
    assert receipt_dict["ok"] is True
    assert receipt_dict["status"] == "pass"
    assert receipt_dict["schema_version"] == SCHEMA_VERSION
    assert receipt_dict["verification_mode"] == "live_entrypoint"
    assert receipt_dict["honesty_state"] == "live_verified"
    assert receipt_dict["summary"]["seats_checked"] == 1
    assert receipt_dict["summary"]["recovery_plan_checked"] is True
    assert json.loads(json.dumps(receipt_dict))["ok"] is True

    bad_snap = _healthy_snapshot(cpu_load_1m=0.0, cpu_load_source="fallback.unavailable")
    bad_dict = verify_readiness_integrity(bad_snap, claimed_state="live_verified")
    assert bad_dict["ok"] is False
    assert bad_dict["status"] == "fail"
    assert any(f["code"] == "fake_live_verified_claim" for f in bad_dict["findings"])
