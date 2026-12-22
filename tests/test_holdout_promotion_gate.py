"""Unit tests for the read-only frontier holdout promotion gate."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.experiment_scientist import ExperimentScientist
from fractalpus.holdout_gate import (
    DEFAULT_HOLDOUT_PACK_PATH,
    FORBIDDEN_LEAK_FIELDS,
    HoldoutGateReceipt,
    compute_holdout_sha256,
    emit_holdout_gate_receipt,
    evaluate_holdout_gate,
    load_holdout_pack_readonly,
    sanitize_tasks_for_candidate,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_PACK = REPO_ROOT / DEFAULT_HOLDOUT_PACK_PATH


def test_passing_candidate_allowed_with_deterministic_sha256(tmp_path: Path) -> None:
    expected_sha = compute_holdout_sha256(HOLDOUT_PACK)
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        expected_holdout_sha256=expected_sha,
        evaluated_utc="2026-12-22T00:00:00Z",
    )

    assert receipt.allowed is True
    assert receipt.action == "allow"
    assert receipt.holdout_regressed is False
    assert receipt.regression_delta == 0.15
    assert receipt.astra_status == "pass"
    assert receipt.holdout_sha256 == expected_sha
    assert receipt.reasons == ()

    receipt_path = tmp_path / "pass_receipt.json"
    emit_holdout_gate_receipt(receipt, receipt_path)
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert payload == receipt.to_dict()
    assert payload["holdout_sha256"] == expected_sha


def test_holdout_regression_auto_reverts_and_blocks_promotion(tmp_path: Path) -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.80,
        candidate_score=0.65,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
    )

    assert receipt.allowed is False
    assert receipt.action == "auto_revert"
    assert receipt.holdout_regressed is True
    assert receipt.baseline_score == 0.80
    assert receipt.candidate_score == 0.65
    assert receipt.regression_delta == -0.15
    assert receipt.astra_status == "pass"
    assert receipt.holdout_sha256 == compute_holdout_sha256(HOLDOUT_PACK)
    assert any(r.startswith("holdout_regression:") for r in receipt.reasons)

    receipt_path = tmp_path / "regress_receipt.json"
    scientist = ExperimentScientist(state_dir=tmp_path / "state")
    with patch("fractalpus.experiment_scientist.promote_winner") as mock_promote:
        with pytest.raises(ValueError, match="Holdout promotion gate auto_revert"):
            scientist.promote_winner(
                proposal={"proposal_id": "p-1"},
                trial_receipt=object(),  # type: ignore[arg-type]
                holdout_receipt=receipt,
                holdout_receipt_path=receipt_path,
            )
        mock_promote.assert_not_called()

    assert receipt_path.exists()
    payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert payload["baseline_score"] == 0.80
    assert payload["candidate_score"] == 0.65
    assert payload["regression_delta"] == -0.15
    assert payload["astra_status"] == "pass"
    assert payload["holdout_sha256"] == receipt.holdout_sha256


def test_pass1_astra_fail_auto_reverts_and_blocks_promotion(tmp_path: Path) -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.80,
        astra_passed=False,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
    )

    assert receipt.allowed is False
    assert receipt.action == "auto_revert"
    assert receipt.holdout_regressed is False
    assert receipt.astra_status == "fail"
    assert "pass1_astra_failed" in receipt.reasons

    scientist = ExperimentScientist(state_dir=tmp_path / "state")
    with patch("fractalpus.experiment_scientist.promote_winner") as mock_promote:
        with pytest.raises(ValueError, match="pass1_astra_failed"):
            scientist.promote_winner(
                proposal={"proposal_id": "p-2"},
                trial_receipt=object(),  # type: ignore[arg-type]
                holdout_receipt=receipt,
            )
        mock_promote.assert_not_called()


def test_readonly_integrity_and_sanitize_tasks() -> None:
    sha_before = compute_holdout_sha256(HOLDOUT_PACK)
    tasks, loaded_sha = load_holdout_pack_readonly(HOLDOUT_PACK)
    assert loaded_sha == sha_before
    assert len(tasks) > 0

    evaluate_holdout_gate(
        baseline_score=0.75,
        candidate_score=0.75,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        expected_holdout_sha256=sha_before,
        evaluated_utc="2026-12-22T00:00:00Z",
    )
    sha_after = compute_holdout_sha256(HOLDOUT_PACK)
    assert sha_after == sha_before

    mismatch_receipt = evaluate_holdout_gate(
        baseline_score=0.75,
        candidate_score=0.90,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        expected_holdout_sha256="0" * 64,
        evaluated_utc="2026-12-22T00:00:00Z",
    )
    assert isinstance(mismatch_receipt, HoldoutGateReceipt)
    assert mismatch_receipt.allowed is False
    assert mismatch_receipt.action == "auto_revert"
    assert "holdout_sha256_mismatch" in mismatch_receipt.reasons

    sanitized = sanitize_tasks_for_candidate(tasks)
    assert len(sanitized) == len(tasks)
    for item in sanitized:
        assert FORBIDDEN_LEAK_FIELDS.isdisjoint(item.keys())
        assert "id" in item
        assert "title" in item


def test_non_finite_scores_and_tolerance_rejected() -> None:
    with pytest.raises(ValueError, match="candidate_score must be finite"):
        evaluate_holdout_gate(0.8, float("nan"), astra_passed=True, holdout_pack_path=HOLDOUT_PACK)
    with pytest.raises(ValueError, match="baseline_score must be finite"):
        evaluate_holdout_gate(float("inf"), 0.8, astra_passed=True, holdout_pack_path=HOLDOUT_PACK)
    with pytest.raises(ValueError, match="tolerance must be finite and non-negative"):
        evaluate_holdout_gate(0.8, 0.1, astra_passed=True, tolerance=float("nan"), holdout_pack_path=HOLDOUT_PACK)


def test_contradictory_astra_status_fails_closed() -> None:
    receipt = evaluate_holdout_gate(
        0.8,
        0.9,
        astra_passed=True,
        astra_status="fail",
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
    )
    assert receipt.allowed is False
    assert receipt.action == "auto_revert"
    assert receipt.astra_status == "fail"
    assert "pass1_astra_failed" in receipt.reasons
