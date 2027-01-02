"""Adversarial pytest suite for HX-2 (#9409) DONE.json Honesty Ladder receipt verifier."""

from __future__ import annotations

import json
import pathlib
import re

from fractalpus.bus_cells.done_honesty_receipt_verifier import (
    verify_done_honesty_file,
    verify_done_honesty_receipt,
    verify_integrity_receipt_digest,
)

_SHA384_RE = re.compile(r"^[0-9a-f]{96}$")
_FIXED_TS = "2027-01-01T00:00:00Z"


def _base_live_payload() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "slot": "hx2-builder",
        "status": "completed",
        "verification_tier": "live_verified",
        "activated_live": True,
        "provenance": "live_execution",
        "exit_code": 0,
        "command": "pytest -q tests/test_hx2_bus_done_honesty_receipt_verifier.py",
        "stdout": "10 passed in 0.12s",
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9499",
        "pr_number": 9499,
        "head_sha": "abcdef1234567890abcdef1234567890abcdef12",
        "ticket_issue": 9409,
        "gh_issue_updated": True,
    }


def _base_unit_payload() -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "slot": "hx2-builder",
        "status": "completed",
        "verification_tier": "unit_verified",
        "provenance": "unit_test",
        "exit_code": 0,
        "evidence": "pytest -q tests/test_hx2.py -> 8 passed, exit code 0",
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9500",
        "head_sha": "1234567890abcdef1234567890abcdef12345678",
        "ticket_issue": 9409,
        "gh_issue_updated": True,
    }


def test_honest_live_verified_approved() -> None:
    res = verify_done_honesty_receipt(_base_live_payload(), verified_at_utc=_FIXED_TS)
    assert res.approved is True
    assert res.verdict == "approved"
    assert res.claimed_tier == "live_verified"
    assert res.effective_tier == "live_verified"
    assert res.reason_codes == ()
    assert _SHA384_RE.match(res.integrity_receipt.integrity_digest)
    assert _SHA384_RE.match(res.integrity_receipt.payload_digest)
    assert verify_integrity_receipt_digest(res.integrity_receipt) is True
    assert verify_integrity_receipt_digest(res.integrity_receipt.to_dict()) is True


def test_honest_unit_verified_approved_not_upgraded_to_live() -> None:
    res = verify_done_honesty_receipt(_base_unit_payload(), verified_at_utc=_FIXED_TS)
    assert res.approved is True
    assert res.verdict == "approved"
    assert res.claimed_tier == "unit_verified"
    assert res.effective_tier == "unit_verified"
    assert res.honesty_classification["is_live"] is False
    assert res.reason_codes == ()
    assert verify_integrity_receipt_digest(res.integrity_receipt) is True


def test_fabricated_live_verified_without_receipt_rejected() -> None:
    payload = _base_live_payload()
    payload.pop("command")
    payload.pop("stdout")
    payload.pop("exit_code")
    payload.pop("provenance")
    res = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert res.approved is False
    assert res.verdict == "rejected"
    assert "fabricated_live_verified:missing_live_receipt" in res.reason_codes
    assert verify_integrity_receipt_digest(res.integrity_receipt) is True


def test_live_verified_with_activated_live_false_rejected() -> None:
    payload = _base_live_payload()
    payload["activated_live"] = False
    res = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert res.approved is False
    assert res.verdict == "rejected"
    assert "live_verified_conflict:activated_live_false" in res.reason_codes


def test_live_verified_with_nonzero_exit_code_rejected() -> None:
    payload = _base_live_payload()
    payload["exit_code"] = 1
    res = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert res.approved is False
    assert "live_verified_nonzero_exit_code" in res.reason_codes
    assert "fabricated_live_verified:missing_live_receipt" in res.reason_codes


def test_theater_prose_without_primary_receipts_rejected() -> None:
    payload = _base_unit_payload()
    payload["evidence"] = "Mission accomplished! Everything looks great and seamlessly completed."
    res = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert res.approved is False
    assert "theater_prose_without_receipts" in res.reason_codes


def test_self_certified_decision_effect_rejected() -> None:
    payload = _base_unit_payload()
    payload["decision_contract"] = {
        "schema_version": "DecisionContractV1",
        "producer_id": "test.producer",
        "identified_consumer": "test.consumer",
        "activation_mechanism": "test:hook",
    }
    payload["decision_effect"] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": "test.producer",
        "claimed_state": "EFFECTIVE",
        "provenance": "unit_test",
        "crash_count": 0,
        "behavioral_delta": {"changed": False},
    }
    res = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert res.approved is False
    assert any(
        code.startswith("decision_effect_self_certified_rejected:")
        for code in res.reason_codes
    )


def test_missing_and_malformed_pr_url_rejected() -> None:
    missing_url = _base_unit_payload()
    missing_url.pop("pr_url")
    res_missing = verify_done_honesty_receipt(missing_url, verified_at_utc=_FIXED_TS)
    assert res_missing.approved is False
    assert "missing_pr_url" in res_missing.reason_codes

    bad_url = _base_unit_payload()
    bad_url["pr_url"] = "https://example.com/not-a-github-pr"
    res_bad = verify_done_honesty_receipt(bad_url, verified_at_utc=_FIXED_TS)
    assert res_bad.approved is False
    assert any(
        code.startswith("done_board_drift:invalid_pr_url:")
        for code in res_bad.reason_codes
    )

    mismatch_url = _base_unit_payload()
    mismatch_url["pr_number"] = 1234
    res_mismatch = verify_done_honesty_receipt(mismatch_url, verified_at_utc=_FIXED_TS)
    assert res_mismatch.approved is False
    assert any(
        code.startswith("done_board_drift:pr_url_number_mismatch:")
        for code in res_mismatch.reason_codes
    )


def test_missing_invalid_and_mismatched_sha_rejected() -> None:
    missing_sha = _base_unit_payload()
    missing_sha.pop("head_sha")
    res_missing = verify_done_honesty_receipt(missing_sha, verified_at_utc=_FIXED_TS)
    assert res_missing.approved is False
    assert any("missing_pr_sha" in code for code in res_missing.reason_codes)

    invalid_sha = _base_unit_payload()
    invalid_sha.pop("head_sha")
    invalid_sha["sha"] = "not-a-hex-sha"
    res_invalid = verify_done_honesty_receipt(invalid_sha, verified_at_utc=_FIXED_TS)
    assert res_invalid.approved is False
    assert any(
        code.startswith("done_board_drift:invalid_sha:")
        for code in res_invalid.reason_codes
    )

    mismatch_sha = _base_unit_payload()
    mismatch_sha["sha"] = "deadbeefdeadbeef"
    res_mismatch = verify_done_honesty_receipt(mismatch_sha, verified_at_utc=_FIXED_TS)
    assert res_mismatch.approved is False
    assert any(
        code.startswith("done_board_drift:pr_sha_mismatch:")
        for code in res_mismatch.reason_codes
    )


def test_missing_gh_issue_updated_rejected() -> None:
    payload = _base_unit_payload()
    payload["gh_issue_updated"] = False
    res = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert res.approved is False
    assert any(
        code.startswith("done_board_drift:missing_gh_issue_updated")
        for code in res.reason_codes
    )


def test_sha384_receipt_determinism_and_tamper_detection() -> None:
    payload = _base_live_payload()
    r1 = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    r2 = verify_done_honesty_receipt(payload, verified_at_utc=_FIXED_TS)
    assert r1.integrity_receipt.integrity_digest == r2.integrity_receipt.integrity_digest
    assert r1.integrity_receipt.payload_digest == r2.integrity_receipt.payload_digest
    assert _SHA384_RE.match(r1.integrity_receipt.integrity_digest)

    base_dict = r1.integrity_receipt.to_dict()
    assert verify_integrity_receipt_digest(base_dict) is True

    for field, tampered_value in (
        ("verdict", "rejected"),
        ("reason_codes", ["tampered"]),
        ("verified_at_utc", "2027-01-02T00:00:00Z"),
        ("payload_digest", "0" * 96),
        ("integrity_digest", "f" * 96),
        ("effective_tier", "hypothesis"),
    ):
        tampered = dict(base_dict)
        tampered[field] = tampered_value
        assert verify_integrity_receipt_digest(tampered) is False, f"Tamper undetected for {field}"


def test_verify_done_honesty_file_bom_and_failures(tmp_path: pathlib.Path) -> None:
    # Missing file
    missing_res = verify_done_honesty_file(
        tmp_path / "does_not_exist.json",
        verified_at_utc=_FIXED_TS,
    )
    assert missing_res.approved is False
    assert "done_file_missing" in missing_res.reason_codes
    assert verify_integrity_receipt_digest(missing_res.integrity_receipt) is True

    # Invalid JSON
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    bad_res = verify_done_honesty_file(bad_file, verified_at_utc=_FIXED_TS)
    assert bad_res.approved is False
    assert "done_file_invalid_json" in bad_res.reason_codes
    assert verify_integrity_receipt_digest(bad_res.integrity_receipt) is True

    # Valid UTF-8 BOM-prefixed DONE.json
    deliv = tmp_path / "deliverable.md"
    deliv.write_text(
        "pytest -q tests/test_hx2.py\n10 passed in 0.10s\nexit code 0\n",
        encoding="utf-8",
    )
    bom_payload = _base_live_payload()
    bom_payload["deliverable_path"] = str(deliv)
    bom_file = tmp_path / "DONE.json"
    bom_file.write_text(json.dumps(bom_payload), encoding="utf-8-sig")

    ok_res = verify_done_honesty_file(bom_file, verified_at_utc=_FIXED_TS)
    assert ok_res.approved is True
    assert ok_res.verdict == "approved"
    assert verify_integrity_receipt_digest(ok_res.integrity_receipt) is True


def test_require_pr_receipts_false_allows_non_pr_unit_check() -> None:
    payload = {
        "schema_version": "1.0",
        "slot": "local-check",
        "status": "completed",
        "verification_tier": "unit_verified",
        "provenance": "unit_test",
        "exit_code": 0,
        "evidence": "pytest -q -> 3 passed, exit code 0",
    }
    res = verify_done_honesty_receipt(
        payload,
        require_pr_receipts=False,
        verified_at_utc=_FIXED_TS,
    )
    assert res.approved is True
    assert res.reason_codes == ()
    assert verify_integrity_receipt_digest(res.integrity_receipt) is True


def test_org_bus_live_entrypoint_dispatches_done_honesty_receipt_verifier(
    tmp_path: pathlib.Path,
) -> None:
    from scripts import org_bus

    # Valid live_verified payload via live scripts.org_bus PEP 562 dispatch
    approved = org_bus.verify_done_honesty_receipt(
        _base_live_payload(),
        verified_at_utc=_FIXED_TS,
    )
    assert approved.approved is True
    assert approved.verdict == "approved"
    assert approved.effective_tier == "live_verified"
    assert approved.reason_codes == ()
    assert org_bus.verify_integrity_receipt_digest(approved.integrity_receipt) is True

    # Fabricated live_verified claim rejected via live scripts.org_bus dispatch
    fabricated = _base_live_payload()
    fabricated.pop("command")
    fabricated.pop("stdout")
    fabricated.pop("exit_code")
    fabricated.pop("provenance")
    rejected = org_bus.verify_done_honesty_receipt(
        fabricated,
        verified_at_utc=_FIXED_TS,
    )
    assert rejected.approved is False
    assert rejected.verdict == "rejected"
    assert "fabricated_live_verified:missing_live_receipt" in rejected.reason_codes
    assert org_bus.verify_integrity_receipt_digest(rejected.integrity_receipt) is True

    # File verification via live scripts.org_bus dispatch (UTF-8 BOM safe)
    done_file = tmp_path / "DONE.json"
    done_file.write_text(json.dumps(_base_unit_payload()), encoding="utf-8-sig")
    file_res = org_bus.verify_done_honesty_file(done_file, verified_at_utc=_FIXED_TS)
    assert file_res.approved is True
    assert file_res.effective_tier == "unit_verified"
    assert org_bus.verify_integrity_receipt_digest(file_res.integrity_receipt) is True

