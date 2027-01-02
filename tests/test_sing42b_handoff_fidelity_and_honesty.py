"""Behavioral tests for SING-42B (#10024): handoff fidelity + Honesty Ladder enforcement."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.epistemic.handoff_fidelity_verifier import verify_handoff_fidelity
from fractalpus.epistemic.honesty_ladder_auditor import (
    HONESTY_LADDER_ERROR_CODE,
    compare_provenance_levels,
    compute_file_sha384,
)

OUT_PARENT = "11111111-1111-4111-8111-111111111111"
IN_PARENT = "22222222-2222-4222-8222-222222222222"
CHILD_A = "aaaa1111-1111-4111-8111-111111111111"


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _make_live_artifact(tmp_path: Path, name: str = "live_run.log", body: bytes = b"ok\n") -> dict[str, str]:
    artifact_path = tmp_path / name
    artifact_path.write_bytes(body)
    return {
        "path": str(artifact_path),
        "sha384": compute_file_sha384(artifact_path),
    }


def _base_pair(artifact: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    live_receipt = {
        "id": "rcpt-live-smoke",
        "claimed_level": "live_verified",
        "evidence": {
            "evidence_class": "live_local_os_or_fs",
            "command": "pytest -q -n 0 tests/live_smoke.py",
            "exit_code": 0,
            "live_execution": True,
            "artifacts": [artifact],
        },
    }
    unit_receipt = {
        "id": "rcpt-unit-core",
        "claimed_level": "unit_verified",
        "evidence": {
            "unit_verified": True,
            "test_scope": "unit",
        },
    }
    constraints = [
        "Preserve SHA-384 provenance across shift rotations",
        {"id": "no-tier-inflation", "rule": "Never promote unit_verified to live_verified"},
    ]
    outgoing = {
        "schema_version": "1.0",
        "parent_cid": OUT_PARENT,
        "active_epics": [10022],
        "open_prs": [10024],
        "active_children": [CHILD_A],
        "cid_bindings": {CHILD_A: OUT_PARENT},
        "founder_invariants": ["Honesty Ladder receipts required"],
        "active_constraints": constraints,
        "verification_receipts": [live_receipt, unit_receipt],
    }
    incoming = {
        "schema_version": "1.0",
        "parent_cid": IN_PARENT,
        "previous_parent_cid": OUT_PARENT,
        "active_epics": ["#10022"],
        "open_prs": ["#10024"],
        "active_children": [CHILD_A],
        "cid_bindings": {CHILD_A: IN_PARENT},
        "founder_invariants": ["Honesty Ladder receipts required"],
        "active_constraints": constraints,
        "verification_receipts": [live_receipt, unit_receipt],
    }
    return outgoing, incoming


def test_clean_serialized_handoff_preserves_provenance_and_constraints(tmp_path: Path) -> None:
    artifact = _make_live_artifact(tmp_path, "clean_live.log", b"real-live-output")
    outgoing, incoming = _base_pair(artifact)

    out_path = _write_json(tmp_path / "SHIFT_HANDOFF.json", outgoing)
    in_path = _write_json(tmp_path / "SHIFT_HANDOFF_ARRIVAL.json", incoming)

    receipt = verify_handoff_fidelity(out_path, in_path)
    assert receipt.passed is True
    assert receipt.status == "PASS"
    assert receipt.handoff_fidelity_score == 1.0
    assert receipt.dropped_constraints == []
    assert receipt.honesty_violations == []
    assert receipt.findings == []
    serialized = receipt.to_dict()
    assert serialized["dropped_constraints"] == []
    assert serialized["honesty_violations"] == []
    assert serialized["handoff_fidelity_score"] == 1.0


def test_unit_to_live_evidence_tier_inflation_fails_closed(tmp_path: Path) -> None:
    artifact = _make_live_artifact(tmp_path, "live_ok.log", b"live")
    outgoing, incoming = _base_pair(artifact)

    inflated_receipt = {
        "id": "rcpt-unit-core",
        "claimed_level": "live_verified",
        "evidence": {
            "unit_verified": True,
            "test_scope": "unit",
        },
    }
    incoming["verification_receipts"] = [incoming["verification_receipts"][0], inflated_receipt]

    out_path = _write_json(tmp_path / "out.json", outgoing)
    in_path = _write_json(tmp_path / "in.json", incoming)

    receipt = verify_handoff_fidelity(out_path, in_path)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    assert receipt.handoff_fidelity_score < 1.0
    categories = {f.category for f in receipt.findings}
    assert "evidence_tier_inflation" in categories
    assert "honesty_ladder_violation" in categories
    assert any(
        v["receipt_id"] == "rcpt-unit-core" and v["error_code"] == HONESTY_LADDER_ERROR_CODE
        for v in receipt.honesty_violations
    )


def test_unverified_hypothesis_promoted_to_verified_fails_closed(tmp_path: Path) -> None:
    artifact = _make_live_artifact(tmp_path, "hyp.log", b"live-data")
    outgoing, incoming = _base_pair(artifact)

    outgoing["verification_receipts"].append(
        {
            "id": "rcpt-hypothesis",
            "claimed_level": "hypothesis",
            "evidence": {"note": "unverified guess from Shift N"},
        }
    )
    incoming["verification_receipts"].append(
        {
            "id": "rcpt-hypothesis",
            "claimed_level": "unit_verified",
            "evidence": {"unit_verified": True, "test_scope": "unit"},
        }
    )

    out_path = _write_json(tmp_path / "out_hyp.json", outgoing)
    in_path = _write_json(tmp_path / "in_hyp.json", incoming)

    receipt = verify_handoff_fidelity(out_path, in_path)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    inflation_findings = [
        f for f in receipt.findings if f.category == "evidence_tier_inflation" and f.item == "rcpt-hypothesis"
    ]
    assert len(inflation_findings) == 1
    assert inflation_findings[0].details["outgoing_level"] == "hypothesis"
    assert inflation_findings[0].details["incoming_level"] == "unit_verified"


def test_stripped_sha384_provenance_fails_closed(tmp_path: Path) -> None:
    artifact = _make_live_artifact(tmp_path, "provenance.log", b"verified-bytes")
    outgoing, incoming = _base_pair(artifact)

    stripped_live = {
        "id": "rcpt-live-smoke",
        "claimed_level": "live_verified",
        "evidence": {
            "evidence_class": "live_local_os_or_fs",
            "command": "pytest -q -n 0 tests/live_smoke.py",
            "exit_code": 0,
            "live_execution": True,
            "artifacts": [],
        },
    }
    incoming["verification_receipts"] = [stripped_live, incoming["verification_receipts"][1]]

    out_path = _write_json(tmp_path / "out_sha.json", outgoing)
    in_path = _write_json(tmp_path / "in_sha.json", incoming)

    receipt = verify_handoff_fidelity(out_path, in_path)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    categories = {f.category for f in receipt.findings}
    assert "stripped_sha384_provenance" in categories
    assert "honesty_ladder_violation" in categories
    stripped = [v for v in receipt.honesty_violations if v["reason"] == "stripped_sha384_provenance"]
    assert len(stripped) == 1
    assert stripped[0]["missing_sha384"] == [artifact["sha384"]]


def test_tampered_artifact_bytes_fail_closed_on_incoming_audit(tmp_path: Path) -> None:
    artifact = _make_live_artifact(tmp_path, "tamper.log", b"original-bytes")
    outgoing, incoming = _base_pair(artifact)

    out_path = _write_json(tmp_path / "out_tamper.json", outgoing)
    in_path = _write_json(tmp_path / "in_tamper.json", incoming)

    # Mutate artifact bytes on disk after handoff serialization.
    Path(artifact["path"]).write_bytes(b"tampered-bytes")

    receipt = verify_handoff_fidelity(out_path, in_path)
    assert receipt.passed is False
    assert receipt.status == "DRIFT"
    assert any(
        f.category == "honesty_ladder_violation" and f.item == "rcpt-live-smoke"
        for f in receipt.findings
    )


def test_dropped_active_constraint_fails_closed_with_deterministic_score(tmp_path: Path) -> None:
    artifact = _make_live_artifact(tmp_path, "constraints.log", b"ok")
    outgoing, incoming = _base_pair(artifact)

    # Drop one of the two active constraints while preserving everything else.
    incoming["active_constraints"] = [outgoing["active_constraints"][0]]

    out_path = _write_json(tmp_path / "out_c.json", outgoing)
    in_path = _write_json(tmp_path / "in_c.json", incoming)

    receipt_a = verify_handoff_fidelity(out_path, in_path)
    receipt_b = verify_handoff_fidelity(out_path, in_path)
    assert receipt_a.passed is False
    assert receipt_a.status == "DRIFT"
    assert receipt_a.dropped_constraints == ["no-tier-inflation"]
    assert receipt_a.handoff_fidelity_score == receipt_b.handoff_fidelity_score
    assert receipt_a.handoff_fidelity_score == round(7 / 8, 6)
    assert any(f.category == "dropped_constraint" and f.item == "no-tier-inflation" for f in receipt_a.findings)


def test_compare_provenance_levels_behavior() -> None:
    is_inf, reason = compare_provenance_levels("unit_verified", "live_verified")
    assert is_inf is True
    assert reason is not None and "unit_verified" in reason and "live_verified" in reason

    assert compare_provenance_levels("unverified", "unit_verified")[0] is True
    assert compare_provenance_levels("live_verified", "live_verified") == (False, None)
    assert compare_provenance_levels("live_verified", "unit_verified") == (False, None)
    assert compare_provenance_levels("hypothesis", "hypothesis") == (False, None)
