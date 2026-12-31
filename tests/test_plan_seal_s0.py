"""Behavioral and parity tests for plan_seal_s0 and its stdlib bridge."""

from __future__ import annotations

from fractalpus.planner_council.native_plan_seal_bridge import (
    evaluate_plan_seal,
    evaluate_plan_seal_stdlib,
)


def _base_payload() -> dict[str, object]:
    return {
        "work_id": "pb12-1",
        "expected_hash": "deadbeef" * 8,
        "computed_hash": "deadbeef" * 8,
        "council_seat_count": 3,
        "required_quorum": 2,
        "has_independent_verifier": True,
        "skeptic_verdict": "PASS",
        "force_reject": False,
    }


def test_valid_plan_seal_accepted() -> None:
    res = evaluate_plan_seal_stdlib(_base_payload())
    assert res["ok"] is True
    assert res["sealed"] is True
    assert res["action"] == "accept"
    assert res["reason_codes"] == ["SEAL_VALID"]
    assert res["work_id"] == "pb12-1"


def test_hash_mismatch_and_missing_hash_rejected() -> None:
    mismatch = _base_payload()
    mismatch["computed_hash"] = "cafebabe" * 8
    res = evaluate_plan_seal_stdlib(mismatch)
    assert res["sealed"] is False
    assert res["action"] == "reject"
    assert "HASH_MISMATCH" in res["reason_codes"]

    missing = _base_payload()
    missing["expected_hash"] = ""
    res_missing = evaluate_plan_seal_stdlib(missing)
    assert res_missing["sealed"] is False
    assert "MISSING_HASH" in res_missing["reason_codes"]


def test_quorum_not_met_and_invalid_quorum() -> None:
    short = _base_payload()
    short["council_seat_count"] = 1
    short["required_quorum"] = 3
    res_short = evaluate_plan_seal_stdlib(short)
    assert res_short["sealed"] is False
    assert "QUORUM_NOT_MET" in res_short["reason_codes"]

    invalid = _base_payload()
    invalid["required_quorum"] = 0
    res_invalid = evaluate_plan_seal_stdlib(invalid)
    assert res_invalid["sealed"] is False
    assert "INVALID_QUORUM" in res_invalid["reason_codes"]


def test_missing_verifier_bad_skeptic_and_force_reject() -> None:
    payload = _base_payload()
    payload["work_id"] = "   "
    payload["has_independent_verifier"] = False
    payload["skeptic_verdict"] = "REJECT"
    payload["force_reject"] = True
    res = evaluate_plan_seal_stdlib(payload)
    assert res["sealed"] is False
    assert "FORCE_REJECT" in res["reason_codes"]
    assert "EMPTY_WORK_ID" in res["reason_codes"]
    assert "MISSING_INDEPENDENT_VERIFIER" in res["reason_codes"]
    assert "SKEPTIC_VERDICT_INVALID" in res["reason_codes"]


def test_bridge_fallback_when_binary_missing() -> None:
    res = evaluate_plan_seal(_base_payload(), binary_path="__nonexistent_plan_seal_s0__")
    assert res["backend"] == "python_stdlib_fallback"
    assert res["sealed"] is True
    assert res["action"] == "accept"


def test_contract_validate_plan_seal_native_caller() -> None:
    from fractalpus.planner_council.contract import validate_plan_seal_native

    res = validate_plan_seal_native(
        work_id="pb12-1",
        expected_hash="abc123",
        computed_hash="abc123",
        council_seats=("s1", "s2", "s3"),
        independent_verifier="verifier-a",
        a2_skeptic_verdict="PASS",
        required_quorum=2,
    )
    assert res["sealed"] is True
    assert res["action"] == "accept"
    assert res["reason_codes"] == ["SEAL_VALID"]

    bad = validate_plan_seal_native(
        work_id="pb12-1",
        expected_hash="abc123",
        computed_hash="zzz999",
        council_seats=("s1",),
        independent_verifier="",
        a2_skeptic_verdict="FAIL",
        required_quorum=2,
    )
    assert bad["sealed"] is False
    assert "HASH_MISMATCH" in bad["reason_codes"]
    assert "QUORUM_NOT_MET" in bad["reason_codes"]
    assert "MISSING_INDEPENDENT_VERIFIER" in bad["reason_codes"]
    assert "SKEPTIC_VERDICT_INVALID" in bad["reason_codes"]
