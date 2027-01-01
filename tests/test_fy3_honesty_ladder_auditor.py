"""Behavioral tests for FY-3 #9055 Honesty Ladder receipt auditor."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.epistemic.honesty_ladder_auditor import (
    HONESTY_LADDER_ERROR_CODE,
    HonestyLadderViolationError,
    audit_honesty_ladder,
    classify_evidence_provenance,
    compute_file_sha384,
    verify_sha384_provenance,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    EngineStageReceipt,
    audit_stage_honesty_ladder,
    evaluate_dogfood_receipts,
)


def _write_artifact(tmp_path: Path, name: str = "receipt.txt", content: bytes = b"live-ok") -> dict[str, str]:
    artifact_path = tmp_path / name
    artifact_path.write_bytes(content)
    return {"path": str(artifact_path), "sha384": compute_file_sha384(artifact_path)}


def test_genuine_live_verified_receipt_passes(tmp_path: Path) -> None:
    artifact = _write_artifact(tmp_path, "live.log", b"real output")
    evidence = {
        "evidence_class": "live_local_os_or_fs",
        "command": "pytest -q",
        "exit_code": 0,
        "live_execution": True,
        "artifacts": [artifact],
    }

    assert classify_evidence_provenance(evidence) == "live_verified"
    result = audit_honesty_ladder("live_verified", evidence)
    assert result.honesty_ok is True
    assert result.error_code is None
    assert result.claimed_level == "live_verified"
    assert result.classified_level == "live_verified"
    assert len(result.verified_artifacts) == 1
    assert result.verified_artifacts[0]["sha384"] == artifact["sha384"]
    assert result.to_dict()["honesty_ok"] is True


def test_honest_unit_and_integration_classifications_pass() -> None:
    unit_ev = {"unit_verified": True, "test_scope": "unit"}
    assert classify_evidence_provenance(unit_ev) == "unit_verified"
    assert audit_honesty_ladder("unit_verified", unit_ev).honesty_ok is True

    int_ev = {"command": "python -m pytest tests/int", "exit_code": 0}
    assert classify_evidence_provenance(int_ev) == "integration_verified"
    assert audit_honesty_ladder("integration_verified", int_ev).honesty_ok is True


def test_mock_only_claiming_live_verified_fails_closed(tmp_path: Path) -> None:
    artifact = _write_artifact(tmp_path, "mock.log", b"fake")
    evidence = {
        "mocked": True,
        "command": "pytest -q",
        "exit_code": 0,
        "live_execution": True,
        "artifacts": [artifact],
    }

    result = audit_honesty_ladder("live_verified", evidence)
    assert result.honesty_ok is False
    assert result.error_code == HONESTY_LADDER_ERROR_CODE
    assert result.classified_level == "mock_only"

    with pytest.raises(HonestyLadderViolationError) as exc_info:
        audit_honesty_ladder("live_verified", evidence, raise_on_violation=True)
    assert exc_info.value.error_code == HONESTY_LADDER_ERROR_CODE


def test_unit_verified_claiming_live_verified_fails_closed() -> None:
    evidence = {"unit_verified": True, "test_scope": "unit"}
    result = audit_honesty_ladder("live_verified", evidence)
    assert result.honesty_ok is False
    assert result.error_code == HONESTY_LADDER_ERROR_CODE
    assert result.classified_level == "unit_verified"
    assert any("inflation" in v for v in result.violations)


def test_sha384_missing_malformed_and_mismatched_fail_closed(tmp_path: Path) -> None:
    artifact_path = tmp_path / "payload.bin"
    artifact_path.write_bytes(b"actual-bytes")
    real_hash = compute_file_sha384(artifact_path)

    _, missing_errs = verify_sha384_provenance([], require_at_least_one=True)
    assert missing_errs

    _, malformed_errs = verify_sha384_provenance([{"path": str(artifact_path), "sha384": "abc123"}])
    assert any("malformed" in e for e in malformed_errs)

    bad_hash = ("0" if real_hash[0] != "0" else "1") + real_hash[1:]
    _, mismatch_errs = verify_sha384_provenance([{"path": str(artifact_path), "sha384": bad_hash}])
    assert any("mismatch" in e for e in mismatch_errs)


def test_dogfood_receipt_evaluator_integration_and_backwards_compat(tmp_path: Path) -> None:
    artifact = _write_artifact(tmp_path, "stage.out", b"verified-stage")
    live_receipt = EngineStageReceipt(
        engine_id="fy3",
        stage_name="honesty-audit",
        status="ok",
        unit_verified=True,
        live_verified=True,
        latency_ms=12.5,
        evidence_class="live_local_os_or_fs",
        synthetic_smoke_ok=True,
        metrics={
            "command": "pytest -q",
            "exit_code": 0,
            "artifact_hashes": [artifact],
        },
        artifacts=[artifact["path"]],
    )
    audit = audit_stage_honesty_ladder(live_receipt, raise_on_violation=True)
    assert audit.honesty_ok is True

    verdict = evaluate_dogfood_receipts(
        [live_receipt],
        live_mode=True,
        require_sha384_provenance=True,
    )
    assert verdict["live_verified"] is True

    unhashed_live = EngineStageReceipt(
        engine_id="fy3-bad",
        stage_name="missing-sha",
        status="ok",
        unit_verified=True,
        live_verified=True,
        latency_ms=5.0,
        evidence_class="live_local_os_or_fs",
        synthetic_smoke_ok=True,
        metrics={"command": "pytest -q", "exit_code": 0},
    )
    # Default backwards-compatible mode stays unchanged.
    assert evaluate_dogfood_receipts([unhashed_live], live_mode=True)["live_verified"] is True
    # Strict provenance mode fails closed.
    with pytest.raises(HonestyLadderViolationError):
        evaluate_dogfood_receipts(
            [unhashed_live],
            live_mode=True,
            require_sha384_provenance=True,
        )
