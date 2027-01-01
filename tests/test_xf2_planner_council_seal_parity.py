"""Behavioral invariant tests for Planner Council Contract & Native Plan-Seal Bridge parity."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.planner_council.contract import (
    compute_contract_sha256,
    seal_plan_contract,
    validate_plan_contract_dict,
    validate_plan_seal_native,
    verify_plan_contract,
)
from fractalpus.planner_council.council import run_planner_council
from fractalpus.planner_council.native_plan_seal_bridge import (
    evaluate_plan_seal,
    evaluate_plan_seal_stdlib,
)

_HEX_HASH = "a" * 64
_BASE_SHA = "1234567890abcdef"
_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
_EXPIRY = (_NOW + timedelta(hours=48)).isoformat().replace("+00:00", "Z")


def _valid_seal_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "work_id": "xf2-test-001",
        "expected_hash": _HEX_HASH,
        "computed_hash": _HEX_HASH,
        "council_seat_count": 2,
        "required_quorum": 2,
        "has_independent_verifier": True,
        "skeptic_verdict": "SEALED",
        "force_reject": False,
    }
    payload.update(overrides)
    return payload


def _seal_sample_contract(**overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "work_id": "xf2-contract-001",
        "repo": "josh-p-dev/Fractalpus",
        "base_sha": _BASE_SHA,
        "owned_globs": ["fractalpus/planner_council/contract.py"],
        "intent": "Harden planner council seal parity and fail-closed verification.",
        "alternatives_rejected": ["Keep silent fallbacks without reason codes."],
        "invariants": ["Duplicate council seats never satisfy quorum."],
        "verification": ["pytest -q tests/test_xf2_planner_council_seal_parity.py"],
        "consumer_wiring_proof": {
            "producer_paths": ["fractalpus/planner_council/council.py"],
            "runtime_callers": ["fractalpus/planner_council/contract.py"],
            "autonomic_trigger": "plan_council_seal_gate",
        },
        "council_seats": ["a_1:E+A+C+N-O+", "a_2:E+A-C+N-O+"],
        "independent_verifier": "a_2:E+A-C+N-O+",
        "a2_skeptic_verdict": "SEALED",
        "sealed_utc": _NOW.isoformat().replace("+00:00", "Z"),
        "expiry": _EXPIRY,
    }
    kwargs.update(overrides)
    return seal_plan_contract(**kwargs)


@pytest.mark.parametrize("verdict", ["SEALED", "sealed", "PASS", "approved", "Approve"])
def test_stdlib_bridge_accepts_canonical_verdicts(verdict: str) -> None:
    res = evaluate_plan_seal_stdlib(_valid_seal_payload(skeptic_verdict=verdict))
    assert res["ok"] is True
    assert res["sealed"] is True
    assert res["action"] == "accept"
    assert res["reason_codes"] == ["SEAL_VALID"]


def test_stdlib_bridge_normalizes_hash_case_and_whitespace() -> None:
    res = evaluate_plan_seal_stdlib(
        _valid_seal_payload(
            expected_hash=f"  {_HEX_HASH.upper()}  ",
            computed_hash=_HEX_HASH.lower(),
        )
    )
    assert res["sealed"] is True
    assert res["action"] == "accept"


@pytest.mark.parametrize(
    ("override", "expected_reason"),
    [
        ({"force_reject": True}, "FORCE_REJECT"),
        ({"work_id": "   "}, "EMPTY_WORK_ID"),
        ({"expected_hash": ""}, "MISSING_HASH"),
        ({"computed_hash": "b" * 64}, "HASH_MISMATCH"),
        ({"council_seat_count": 1, "required_quorum": 2}, "QUORUM_NOT_MET"),
        ({"council_seat_count": "not-an-int"}, "INVALID_QUORUM"),
        ({"required_quorum": "bad"}, "INVALID_QUORUM"),
        ({"council_seat_count": True}, "INVALID_QUORUM"),
        ({"required_quorum": 0}, "INVALID_QUORUM"),
        ({"has_independent_verifier": False}, "MISSING_INDEPENDENT_VERIFIER"),
        ({"skeptic_verdict": "CONTESTED"}, "SKEPTIC_VERDICT_INVALID"),
    ],
)
def test_stdlib_bridge_fails_closed(override: dict[str, Any], expected_reason: str) -> None:
    res = evaluate_plan_seal_stdlib(_valid_seal_payload(**override))
    assert res["sealed"] is False
    assert res["action"] == "reject"
    assert expected_reason in res["reason_codes"]


def test_evaluate_plan_seal_reports_fallback_reason_on_missing_explicit_binary(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does_not_exist_plan_seal_s0"
    res = evaluate_plan_seal(_valid_seal_payload(), binary_path=str(missing))
    assert res["backend"] == "python_stdlib_fallback"
    assert res["fallback_reason"] == "explicit_binary_missing"
    assert res["sealed"] is True


def test_evaluate_plan_seal_reports_fallback_reason_on_native_nonzero_exit(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "plan_seal_s0.exe"
    fake_bin.write_bytes(b"stub")
    completed = subprocess.CompletedProcess(
        args=[str(fake_bin), "eval"], returncode=2, stdout=b"", stderr=b"boom"
    )
    with patch("fractalpus.planner_council.native_plan_seal_bridge.subprocess.run", return_value=completed):
        res = evaluate_plan_seal(_valid_seal_payload(), binary_path=str(fake_bin))
    assert res["backend"] == "python_stdlib_fallback"
    assert res["fallback_reason"] == "native_nonzero_exit:2"


def test_evaluate_plan_seal_reports_fallback_reason_on_native_invalid_json(
    tmp_path: Path,
) -> None:
    fake_bin = tmp_path / "plan_seal_s0.exe"
    fake_bin.write_bytes(b"stub")
    completed = subprocess.CompletedProcess(
        args=[str(fake_bin), "eval"], returncode=0, stdout=b"not-json", stderr=b""
    )
    with patch("fractalpus.planner_council.native_plan_seal_bridge.subprocess.run", return_value=completed):
        res = evaluate_plan_seal(_valid_seal_payload(), binary_path=str(fake_bin))
    assert res["backend"] == "python_stdlib_fallback"
    assert res["fallback_reason"] == "native_invalid_json"


def test_evaluate_plan_seal_returns_native_verdict_when_valid(tmp_path: Path) -> None:
    fake_bin = tmp_path / "plan_seal_s0.exe"
    fake_bin.write_bytes(b"stub")
    native_reply = {
        "ok": True,
        "backend": "blood_s0_native",
        "work_id": "xf2-test-001",
        "sealed": True,
        "action": "accept",
        "reason_codes": ["SEAL_VALID"],
    }
    completed = subprocess.CompletedProcess(
        args=[str(fake_bin), "eval"],
        returncode=0,
        stdout=json.dumps(native_reply).encode("utf-8"),
        stderr=b"",
    )
    with patch("fractalpus.planner_council.native_plan_seal_bridge.subprocess.run", return_value=completed):
        res = evaluate_plan_seal(_valid_seal_payload(), binary_path=str(fake_bin))
    assert res == native_reply


def test_validate_plan_seal_native_deduplicates_seats_case_insensitively() -> None:
    res = validate_plan_seal_native(
        work_id="xf2-dup-001",
        expected_hash=_HEX_HASH,
        computed_hash=_HEX_HASH,
        council_seats=["a_1:BOLD", "A_1:bold"],
        independent_verifier="a_2:SKEPTIC",
        a2_skeptic_verdict="SEALED",
        required_quorum=2,
    )
    assert res["sealed"] is False
    assert res["council_seat_count"] == 1
    assert "QUORUM_NOT_MET" in res["reason_codes"]


def test_contract_seal_verify_round_trip_and_tamper_rejection(tmp_path: Path) -> None:
    contract = _seal_sample_contract()
    out = contract.save_atomic(tmp_path / "contract.json")

    ok_res = verify_plan_contract(
        out,
        repo="josh-p-dev/Fractalpus",
        current_base_sha=_BASE_SHA,
        target_paths=["fractalpus/planner_council/contract.py"],
        now_utc=_NOW,
        expected_work_id="xf2-contract-001",
    )
    assert ok_res.ok is True
    assert ok_res.reason == "ok"

    # Expired check
    exp_res = verify_plan_contract(out, now_utc=_NOW + timedelta(hours=72))
    assert exp_res.ok is False
    assert exp_res.reason == "contract_expired"

    # Scope violation
    scope_res = verify_plan_contract(
        out,
        target_paths=["fractalpus/other/module.py"],
        now_utc=_NOW,
    )
    assert scope_res.ok is False
    assert scope_res.reason == "scope_violation"

    # Tamper detection
    data = contract.to_dict()
    data["intent"] = "Tampered intent"
    errs = validate_plan_contract_dict(data)
    assert "approval_receipt.contract_sha256_mismatch" in errs


def test_contract_rejects_duplicate_seats_case_insensitively() -> None:
    with pytest.raises(ValueError, match="insufficient_council_seats"):
        _seal_sample_contract(council_seats=["a_1:bold", "A_1:BOLD"])


def test_run_planner_council_forwards_timeout_kwargs_and_seals_with_native_bridge_parity(
    tmp_path: Path,
) -> None:
    def fake_llm(seat: str, _system: str, _prompt: str) -> dict[str, Any]:
        base = {
            "intent": "Keep planner council seal bridge semantics in parity.",
            "alternatives_rejected": ["Ignore native bridge fallback reasons."],
            "invariants": ["SEALED verdict is accepted by native bridge parity."],
            "verification": ["pytest -q tests/test_xf2_planner_council_seal_parity.py"],
            "consumer_wiring_proof": {
                "producer_paths": ["fractalpus/planner_council/council.py"],
                "runtime_callers": ["fractalpus/planner_council/contract.py"],
                "autonomic_trigger": "plan_council_seal_gate",
            },
        }
        if seat == "a_2":
            base["verdict"] = "SEALED"
            base["critique"] = "All invariants verified and concrete."
        return base

    result = run_planner_council(
        repo_root=tmp_path,
        work_id="xf2-e2e-001",
        repo="josh-p-dev/Fractalpus",
        base_sha=_BASE_SHA,
        owned_globs=["fractalpus/planner_council/contract.py"],
        intent="Keep planner council seal bridge semantics in parity.",
        llm_runner=fake_llm,
        allow_live_clients=False,
        now_utc=_NOW,
        llm_timeout_seconds=15.0,
        astra_timeout_seconds=15.0,
        git_timeout_seconds=5.0,
    )
    assert result.ok is True
    assert result.contract is not None

    contract_dict = result.contract.to_dict()
    recomputed = compute_contract_sha256(contract_dict)
    seal_res = validate_plan_seal_native(
        work_id=result.contract.work_id,
        expected_hash=result.contract.approval_receipt["contract_sha256"],
        computed_hash=recomputed,
        council_seats=result.contract.approval_receipt["council_seats"],
        independent_verifier=result.contract.approval_receipt["independent_verifier"],
        a2_skeptic_verdict=result.contract.approval_receipt["a2_skeptic_verdict"],
        required_quorum=2,
    )
    assert seal_res["sealed"] is True
    assert seal_res["action"] == "accept"
