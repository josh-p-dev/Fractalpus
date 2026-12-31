"""Behavioral tests for hardened grader quarantine and blind-witness grading (#6014)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.eval.blind_witness_grader import (
    IsolationViolationError,
    audit_contested_failure,
    build_isolated_witness_envelope,
    grade_blind_witness,
)
from fractalpus.eval.grader_quarantine import (
    GENESIS_PREV_SHA256,
    build_independent_repair_spec,
    emit_quarantine_receipt,
    enforce_builder_edit_guard,
    is_builder_edit_blocked,
    verify_quarantine_ledger,
)

VALID_EXP_DIGEST = "a" * 64
VALID_EV_DIGEST = "b" * 64


def _make_repair_spec(
    builder_cid: str = "builder-cid-123",
    targets: tuple[str, ...] = ("tests/test_target.py",),
) -> dict[str, Any]:
    return build_independent_repair_spec(
        spec_id="spec-6014",
        requirements=["Enforce fail-closed grader quarantine"],
        acceptance_criteria=["Reject tampered receipts and self-grading"],
        test_targets=targets,
        observed_failure_outputs=["AssertionError: expected ok"],
        reason="defective grader assertion",
        failing_builder_cid=builder_cid,
        expectation_digest=VALID_EXP_DIGEST,
        evidence_digest=VALID_EV_DIGEST,
    )


def test_hash_chain_integrity_valid_and_tampered(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"
    r1 = emit_quarantine_receipt(
        spec_id="spec-1",
        failing_builder_cid="builder-a",
        test_targets=["tests/test_a.py"],
        expectation_digest=VALID_EXP_DIGEST,
        evidence_digest=VALID_EV_DIGEST,
        repair_spec=_make_repair_spec("builder-a", ("tests/test_a.py",)),
        reason="stale assertion",
        triage_source="independent_s1",
        ledger_path=ledger,
    )
    r2 = emit_quarantine_receipt(
        spec_id="spec-2",
        failing_builder_cid="builder-b",
        test_targets=["tests/test_b.py"],
        expectation_digest=VALID_EXP_DIGEST,
        evidence_digest=VALID_EV_DIGEST,
        repair_spec=_make_repair_spec("builder-b", ("tests/test_b.py",)),
        reason="hallucinated constraint",
        triage_source="independent_s2",
        ledger_path=ledger,
    )
    assert r1.prev_receipt_sha256 == GENESIS_PREV_SHA256
    assert r2.prev_receipt_sha256 == r1.receipt_sha256

    ok = verify_quarantine_ledger(ledger_path=ledger)
    assert ok["ok"] is True
    assert ok["count"] == 2
    assert ok["head_sha256"] == r2.receipt_sha256
    assert ok["errors"] == []

    # Tamper with signature on line 2
    lines = ledger.read_text(encoding="utf-8").splitlines()
    rec2 = json.loads(lines[1])
    rec2["receipt_sha256"] = "f" * 64
    ledger.write_text(lines[0] + "\n" + json.dumps(rec2) + "\n", encoding="utf-8")
    tampered = verify_quarantine_ledger(ledger_path=ledger)
    assert tampered["ok"] is False
    assert any("signature_mismatch" in err for err in tampered["errors"])

    # Broken prev_receipt_sha256
    rec2_prev = json.loads(lines[1])
    rec2_prev["prev_receipt_sha256"] = "0" * 64
    ledger.write_text(lines[0] + "\n" + json.dumps(rec2_prev) + "\n", encoding="utf-8")
    broken_chain = verify_quarantine_ledger(ledger_path=ledger)
    assert broken_chain["ok"] is False
    assert any("prev_hash_mismatch" in err for err in broken_chain["errors"])

    # Unexpected schema_version
    rec1_schema = json.loads(lines[0])
    rec1_schema["schema_version"] = "LegacyReceiptV0"
    ledger.write_text(json.dumps(rec1_schema) + "\n", encoding="utf-8")
    bad_schema = verify_quarantine_ledger(ledger_path=ledger)
    assert bad_schema["ok"] is False
    assert any("unexpected_schema_version" in err for err in bad_schema["errors"])


def test_corrupted_ledger_fails_closed_on_edit_guard(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"
    ledger.write_text("{not valid json\n", encoding="utf-8")

    blocked, info = is_builder_edit_blocked(
        "builder-x",
        "tests/test_unrelated.py",
        ledger_path=ledger,
    )
    assert blocked is True
    assert info is not None
    assert info["reason"] == "quarantine_ledger_corrupted_fail_closed"

    with pytest.raises(PermissionError, match="BLOCKED"):
        enforce_builder_edit_guard(
            "builder-x",
            "tests/test_unrelated.py",
            ledger_path=ledger,
        )


def test_emit_quarantine_receipt_rejects_self_grade_and_invalid_digests(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"

    # Empty or malformed digest
    with pytest.raises(ValueError, match="expectation_digest"):
        emit_quarantine_receipt(
            spec_id="spec-bad-digest",
            failing_builder_cid="builder-1",
            test_targets=["tests/test_x.py"],
            expectation_digest="not-a-digest",
            evidence_digest=VALID_EV_DIGEST,
            repair_spec=_make_repair_spec("builder-1"),
            reason="bad",
            triage_source="independent_s1",
            ledger_path=ledger,
        )

    # Self-graded triage_source matching failing_builder_cid
    with pytest.raises(ValueError):
        emit_quarantine_receipt(
            spec_id="spec-self",
            failing_builder_cid="builder-1",
            test_targets=["tests/test_x.py"],
            expectation_digest=VALID_EXP_DIGEST,
            evidence_digest=VALID_EV_DIGEST,
            repair_spec=_make_repair_spec("builder-1"),
            reason="self",
            triage_source="builder-1",
            ledger_path=ledger,
        )

    # Repair spec assigning builder itself
    bad_spec = _make_repair_spec("builder-1")
    bad_spec["assigned_role"] = "builder"
    with pytest.raises(ValueError):
        emit_quarantine_receipt(
            spec_id="spec-self-repair",
            failing_builder_cid="builder-1",
            test_targets=["tests/test_x.py"],
            expectation_digest=VALID_EXP_DIGEST,
            evidence_digest=VALID_EV_DIGEST,
            repair_spec=bad_spec,
            reason="self repair",
            triage_source="independent_s1",
            ledger_path=ledger,
        )

    # Tainted repair spec
    tainted_spec = _make_repair_spec("builder-1")
    tainted_spec["tainted"] = True
    with pytest.raises(ValueError):
        emit_quarantine_receipt(
            spec_id="spec-tainted",
            failing_builder_cid="builder-1",
            test_targets=["tests/test_x.py"],
            expectation_digest=VALID_EXP_DIGEST,
            evidence_digest=VALID_EV_DIGEST,
            repair_spec=tainted_spec,
            reason="tainted",
            triage_source="independent_s1",
            ledger_path=ledger,
        )


def test_builder_edit_guard_blocks_quarantined_and_allows_unrelated(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"
    emit_quarantine_receipt(
        spec_id="spec-guard",
        failing_builder_cid="builder-quarantined",
        test_targets=["tests/test_quarantined.py"],
        expectation_digest=VALID_EXP_DIGEST,
        evidence_digest=VALID_EV_DIGEST,
        repair_spec=_make_repair_spec("builder-quarantined", ("tests/test_quarantined.py",)),
        reason="defective assertion",
        triage_source="independent_s1",
        ledger_path=ledger,
    )

    blocked, receipt = is_builder_edit_blocked(
        "builder-quarantined",
        "./tests/test_quarantined.py",
        ledger_path=ledger,
    )
    assert blocked is True
    assert receipt is not None
    assert receipt["failing_builder_cid"] == "builder-quarantined"

    with pytest.raises(PermissionError, match="BLOCKED"):
        enforce_builder_edit_guard(
            "builder-quarantined",
            "tests/test_quarantined.py",
            ledger_path=ledger,
        )

    # Unrelated target allowed for quarantined builder
    blocked_other, _ = is_builder_edit_blocked(
        "builder-quarantined",
        "tests/test_other.py",
        ledger_path=ledger,
    )
    assert blocked_other is False
    enforce_builder_edit_guard(
        "builder-quarantined",
        "tests/test_other.py",
        ledger_path=ledger,
    )

    # Independent verifier allowed on quarantined target
    blocked_verifier, _ = is_builder_edit_blocked(
        "independent-verifier-99",
        "tests/test_quarantined.py",
        ledger_path=ledger,
    )
    assert blocked_verifier is False


def test_verify_ledger_rejects_same_family_and_tainted_receipt(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"
    r = emit_quarantine_receipt(
        spec_id="spec-fam",
        failing_builder_cid="builder-fam",
        test_targets=["tests/test_fam.py"],
        expectation_digest=VALID_EXP_DIGEST,
        evidence_digest=VALID_EV_DIGEST,
        repair_spec=_make_repair_spec("builder-fam", ("tests/test_fam.py",)),
        reason="defective",
        triage_source="independent_s1",
        ledger_path=ledger,
    )
    raw = r.to_dict()
    raw["builder_model_family"] = "gemini"
    raw["grader_model_family"] = "gemini"
    raw["tainted"] = True
    ledger.write_text(json.dumps(raw) + "\n", encoding="utf-8")

    result = verify_quarantine_ledger(ledger_path=ledger)
    assert result["ok"] is False
    assert any("same_family" in err for err in result["errors"])
    assert any("tainted" in err for err in result["errors"])


def test_blind_witness_rejects_self_graded_same_family_and_tainted() -> None:
    base_payload = {
        "spec": {"spec_id": "s1", "requirements": ["Return valid receipt"]},
        "evidence": {"test_outputs": ["FAILED tests/test_x.py"], "exit_codes": {"pytest": 1}},
        "builder_cid": "builder-42",
        "builder_model_family": "gemini",
    }

    # Self-graded by matching grader_id
    res_self = grade_blind_witness(
        base_payload,
        lambda _inp: {
            "verdict": "pass",
            "covers_goal": True,
            "grader_id": "builder-42",
        },
    )
    assert res_self["decision"] == "hold"
    assert res_self["reason"] == "self_graded_response"

    # Same model family
    res_fam = grade_blind_witness(
        base_payload,
        lambda _inp: {
            "verdict": "pass",
            "covers_goal": True,
            "model_family": "gemini",
        },
    )
    assert res_fam["decision"] == "hold"
    assert res_fam["reason"] == "same_family_non_independent"

    # Tainted response
    res_taint = grade_blind_witness(
        base_payload,
        lambda _inp: {
            "verdict": "pass",
            "covers_goal": True,
            "tainted": True,
        },
    )
    assert res_taint["decision"] == "hold"
    assert res_taint["reason"] == "tainted_grader_response"

    # Clean independent judge passes
    res_ok = grade_blind_witness(
        base_payload,
        lambda _inp: {
            "verdict": "pass",
            "covers_goal": True,
            "grader_id": "verifier-99",
            "model_family": "deepseek",
        },
    )
    assert res_ok["decision"] == "act"


def test_audit_contested_failure_blocks_non_independent_s1_and_s2(tmp_path: Path) -> None:
    ledger = tmp_path / "grader_quarantine.jsonl"
    res = audit_contested_failure(
        original_spec={"spec_id": "s-audit", "requirements": ["Pass real test"]},
        raw_observed_evidence={
            "test_outputs": ["AssertionError: mismatch"],
            "exit_codes": {"pytest": 1},
            "builder_model_family": "gemini",
        },
        failing_builder_cid="builder-77",
        test_targets=["tests/test_audit.py"],
        ledger_path=ledger,
        s1_client=lambda _p: {
            "classification": "defective_grader",
            "confidence": 0.95,
            "grader_id": "builder-77",
        },
        s2_client=lambda _p: {
            "classification": "defective_grader",
            "confidence": 0.95,
            "model_family": "gemini",
        },
        allow_live_clients=False,
    )
    assert res.classification == "indeterminate"
    assert res.confidence == 0.0
    assert res.quarantined is False
    assert not ledger.exists()


def test_isolation_envelope_strips_and_strict_rejects_forbidden_keys() -> None:
    spec = {"spec_id": "iso-1", "requirements": ["Keep it isolated"], "done_json": "all green"}
    ev = {
        "test_outputs": ["FAILED test_iso", "All tests passed!"],
        "exit_codes": {"pytest": 1},
        "diff": "--- a/foo.py\n+++ b/foo.py",
        "builder_summary": "Trust me",
    }

    stripped = build_isolated_witness_envelope(spec, ev, strict_reject=False)
    assert "diff" in stripped.rejected_fields
    assert "builder_summary" in stripped.rejected_fields
    assert "done_json" in stripped.rejected_fields
    assert stripped.stripped_praise_lines == 1
    assert stripped.raw_observed_evidence["test_outputs"] == ["FAILED test_iso"]

    with pytest.raises(IsolationViolationError):
        build_isolated_witness_envelope(spec, ev, strict_reject=True)
