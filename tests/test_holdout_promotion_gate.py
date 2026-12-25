"""Unit tests for the read-only frontier holdout promotion gate."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.rsi.experiment import ExperimentScientist
from fractalpus.holdout_gate import (
    DEFAULT_HOLDOUT_PACK_PATH,
    FORBIDDEN_LEAK_FIELDS,
    HoldoutGateReceipt,
    check_holdout_contamination,
    compute_holdout_sha256,
    emit_holdout_gate_receipt,
    evaluate_holdout_gate,
    load_holdout_pack_readonly,
    sanitize_tasks_for_candidate,
    verify_holdout_receipt,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
HOLDOUT_PACK = REPO_ROOT / DEFAULT_HOLDOUT_PACK_PATH


def _make_evaluator(pass_count: int):
    """Return a deterministic evaluator that passes the first ``pass_count`` tasks."""
    state = {"seen": 0}

    def _eval(_task: dict) -> bool:
        idx = state["seen"]
        state["seen"] += 1
        return idx < pass_count

    return _eval


def test_passing_candidate_allowed_with_deterministic_sha256(tmp_path: Path) -> None:
    expected_sha = compute_holdout_sha256(HOLDOUT_PACK)
    tasks, _ = load_holdout_pack_readonly(HOLDOUT_PACK)
    pass_count = len(tasks)
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        expected_holdout_sha256=expected_sha,
        evaluated_utc="2026-12-22T00:00:00Z",
        evaluator=_make_evaluator(pass_count),
    )

    assert receipt.allowed is True
    assert receipt.action == "allow"
    assert receipt.holdout_regressed is False
    assert receipt.execution_mode == "evaluated"
    assert receipt.executed_tasks_count == len(tasks)
    assert receipt.candidate_score == 1.0
    assert receipt.regression_delta == pytest.approx(0.30)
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
        evaluator=_make_evaluator(0),
    )

    assert receipt.allowed is False
    assert receipt.action == "auto_revert"
    assert receipt.holdout_regressed is True
    assert receipt.baseline_score == 0.80
    assert receipt.candidate_score == 0.0
    assert receipt.regression_delta == -0.80
    assert receipt.astra_status == "pass"
    assert receipt.holdout_sha256 == compute_holdout_sha256(HOLDOUT_PACK)
    assert any(r.startswith("holdout_regression:") for r in receipt.reasons)

    receipt_path = tmp_path / "regress_receipt.json"
    scientist = ExperimentScientist(state_dir=tmp_path / "state")
    with patch("fractalpus.rsi.lineage.promote_winner") as mock_promote:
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
    assert payload["candidate_score"] == 0.0
    assert payload["regression_delta"] == -0.80
    assert payload["astra_status"] == "pass"
    assert payload["holdout_sha256"] == receipt.holdout_sha256


def test_pass1_astra_fail_auto_reverts_and_blocks_promotion(tmp_path: Path) -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.80,
        astra_passed=False,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        evaluator=_make_evaluator(999),
    )

    assert receipt.allowed is False
    assert receipt.action == "auto_revert"
    assert receipt.holdout_regressed is False
    assert receipt.astra_status == "fail"
    assert "pass1_astra_failed" in receipt.reasons

    scientist = ExperimentScientist(state_dir=tmp_path / "state")
    with patch("fractalpus.rsi.lineage.promote_winner") as mock_promote:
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


def test_valid_bound_receipt_roundtrip_and_sha256_stability() -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        proposal_id="prop-1386",
        proposal_digest="sha256:prop-digest-1386",
        trial_digest="sha256:trial-digest-1386",
        evaluator=_make_evaluator(999),
    )

    digest_1 = receipt.compute_receipt_sha256()
    digest_2 = receipt.compute_receipt_sha256()
    assert digest_1 == digest_2
    assert receipt.receipt_sha256 == digest_1

    roundtripped = HoldoutGateReceipt.from_dict(receipt.to_dict())
    assert roundtripped == receipt
    assert roundtripped.compute_receipt_sha256() == digest_1

    verified = verify_holdout_receipt(
        roundtripped,
        proposal_id="prop-1386",
        proposal_digest="sha256:prop-digest-1386",
        trial_digest="sha256:trial-digest-1386",
        holdout_pack_path=HOLDOUT_PACK,
        require_binding=True,
    )
    assert verified == receipt


def test_missing_receipt_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="missing_holdout_receipt"):
        verify_holdout_receipt(None)

    scientist = ExperimentScientist(state_dir=tmp_path / "state")
    with patch("fractalpus.rsi.lineage.promote_winner") as mock_promote:
        with pytest.raises(ValueError, match="missing_holdout_receipt"):
            scientist.promote_winner(
                proposal={"proposal_id": "prop-1386", "proposal_digest": "p-dig"},
                trial_receipt={"trial_digest": "t-dig"},  # type: ignore[arg-type]
                holdout_receipt=None,
                dry_run=False,
            )
        mock_promote.assert_not_called()


@pytest.mark.parametrize(
    ("override_kwargs", "expected_error"),
    [
        ({"proposal_id": "prop-other"}, "holdout_receipt_proposal_id_mismatch"),
        ({"proposal_digest": "sha256:other-prop"}, "holdout_receipt_proposal_digest_mismatch"),
        ({"trial_digest": "sha256:other-trial"}, "holdout_receipt_trial_digest_mismatch"),
    ],
)
def test_mismatched_receipt_binding_fails_closed(
    override_kwargs: dict[str, str],
    expected_error: str,
) -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        proposal_id="prop-1386",
        proposal_digest="sha256:prop-digest-1386",
        trial_digest="sha256:trial-digest-1386",
        evaluator=_make_evaluator(999),
    )

    verify_kwargs = {
        "proposal_id": "prop-1386",
        "proposal_digest": "sha256:prop-digest-1386",
        "trial_digest": "sha256:trial-digest-1386",
        "holdout_pack_path": HOLDOUT_PACK,
        "require_binding": True,
    }
    verify_kwargs.update(override_kwargs)

    with pytest.raises(ValueError, match=expected_error):
        verify_holdout_receipt(receipt, **verify_kwargs)


def test_tampered_receipt_fails_closed() -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        proposal_id="prop-1386",
        proposal_digest="sha256:prop-digest-1386",
        trial_digest="sha256:trial-digest-1386",
        evaluator=_make_evaluator(999),
    )

    tampered = replace(receipt, candidate_score=0.99)
    assert tampered.receipt_sha256 == receipt.receipt_sha256
    assert tampered.compute_receipt_sha256() != tampered.receipt_sha256

    with pytest.raises(ValueError, match="holdout_receipt_tampered"):
        verify_holdout_receipt(
            tampered,
            proposal_id="prop-1386",
            proposal_digest="sha256:prop-digest-1386",
            trial_digest="sha256:trial-digest-1386",
            holdout_pack_path=HOLDOUT_PACK,
        )


def test_stale_pack_sha256_fails_closed(tmp_path: Path) -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.70,
        candidate_score=0.85,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        proposal_id="prop-1386",
        proposal_digest="sha256:prop-digest-1386",
        trial_digest="sha256:trial-digest-1386",
        evaluator=_make_evaluator(999),
    )

    modified_pack = tmp_path / "modified_holdout_pack.json"
    tasks = json.loads(HOLDOUT_PACK.read_text(encoding="utf-8"))
    tasks.append({"id": "tampered-task", "title": "Added after signing"})
    modified_pack.write_text(json.dumps(tasks), encoding="utf-8")

    with pytest.raises(ValueError, match="holdout_receipt_stale_pack_sha256"):
        verify_holdout_receipt(
            receipt,
            proposal_id="prop-1386",
            proposal_digest="sha256:prop-digest-1386",
            trial_digest="sha256:trial-digest-1386",
            holdout_pack_path=modified_pack,
        )


def test_default_astra_passed_omitted_fails_closed() -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.50,
        candidate_score=0.90,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        evaluator=_make_evaluator(999),
    )
    assert receipt.allowed is False
    assert receipt.astra_status == "fail"
    assert "pass1_astra_failed" in receipt.reasons


def test_omitting_evaluator_fails_closed_by_default() -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.50,
        candidate_score=0.90,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
    )
    assert receipt.allowed is False
    assert receipt.execution_mode == "unexecuted"
    assert receipt.executed_tasks_count == 0
    assert "holdout_tasks_unexecuted" in receipt.reasons


def test_hmac_signing_and_verification() -> None:
    receipt = evaluate_holdout_gate(
        baseline_score=0.50,
        candidate_score=0.90,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        evaluator=_make_evaluator(999),
        secret_key="test-secret-key",
    )
    assert receipt.hmac_signature is not None

    verified = verify_holdout_receipt(
        receipt,
        holdout_pack_path=HOLDOUT_PACK,
        require_binding=False,
        secret_key="test-secret-key",
    )
    assert verified == receipt

    with pytest.raises(ValueError, match="holdout_receipt_hmac_invalid"):
        verify_holdout_receipt(
            receipt,
            holdout_pack_path=HOLDOUT_PACK,
            require_binding=False,
            secret_key="wrong-secret-key",
        )

    unsigned = replace(receipt, hmac_signature=None)
    unsigned = replace(unsigned, receipt_sha256=unsigned.compute_receipt_sha256())
    with pytest.raises(ValueError, match="holdout_receipt_hmac_invalid"):
        verify_holdout_receipt(
            unsigned,
            holdout_pack_path=HOLDOUT_PACK,
            require_binding=False,
            secret_key="test-secret-key",
        )


def test_recursive_sanitize_tasks_strips_nested_leak_fields() -> None:
    nested = [
        {
            "id": "t1",
            "title": "Public title",
            "witness_solution": "secret-top",
            "meta": {
                "contamination_canary": "canary-nested",
                "expected_behavior": "should-be-stripped",
                "safe": "keep-me",
                "items": [
                    {"counterexample": "cx-1", "scoring_criteria": "rubric-1", "ok": True}
                ],
            },
        }
    ]
    sanitized = sanitize_tasks_for_candidate(nested)
    item = sanitized[0]
    assert "witness_solution" not in item
    assert item["meta"]["safe"] == "keep-me"
    assert "contamination_canary" not in item["meta"]
    assert "expected_behavior" not in item["meta"]
    assert item["meta"]["items"] == [{"ok": True}]


def test_check_holdout_contamination_catches_nested_leaks() -> None:
    holdout_tasks = [
        {
            "id": "HO-999",
            "canary_hash": "canary_abc123",
            "witness_solution": "witness_xyz789",
        }
    ]
    payload = {
        "prompt": "clean",
        "nested": [{"notes": "mentions HO-999 and canary_abc123 and witness_xyz789"}],
    }
    matches = check_holdout_contamination(payload, holdout_tasks)
    assert matches == ["HO-999", "canary_abc123", "witness_xyz789"]


def test_verify_receipt_rejects_unexecuted_or_zero_tasks_without_hmac_key(monkeypatch) -> None:
    """DEF-RG-04: forged allowed=True unexecuted receipts fail closed even when HMAC key is unset."""
    monkeypatch.delenv("FRACTALPUS_HOLDOUT_HMAC_KEY", raising=False)
    unexecuted = evaluate_holdout_gate(
        baseline_score=0.50,
        candidate_score=0.90,
        astra_passed=True,
        holdout_pack_path=HOLDOUT_PACK,
        evaluated_utc="2026-12-22T00:00:00Z",
        require_execution=False,
    )
    assert unexecuted.allowed is True
    assert unexecuted.execution_mode == "unexecuted"
    assert unexecuted.executed_tasks_count == 0
    with pytest.raises(ValueError, match="holdout_receipt_unexecuted"):
        verify_holdout_receipt(unexecuted, require_binding=False)

    zero_tasks = HoldoutGateReceipt(
        action="allow",
        allowed=True,
        baseline_score=0.50,
        candidate_score=0.90,
        regression_delta=0.40,
        holdout_regressed=False,
        astra_status="pass",
        holdout_sha256=compute_holdout_sha256(HOLDOUT_PACK),
        holdout_pack_path=HOLDOUT_PACK.as_posix(),
        reasons=(),
        evaluated_utc="2026-12-22T00:00:00Z",
        execution_mode="evaluated",
        executed_tasks_count=0,
    )
    with pytest.raises(ValueError, match="holdout_receipt_unexecuted"):
        verify_holdout_receipt(zero_tasks, require_binding=False)


def test_load_and_evaluate_reject_empty_and_duplicate_holdout_packs(tmp_path: Path) -> None:
    """DEF-RG-05: empty [] and duplicate task ID holdout packs raise ValueError."""
    empty_pack = tmp_path / "empty_pack.json"
    empty_pack.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="must not be empty"):
        load_holdout_pack_readonly(empty_pack)
    with pytest.raises(ValueError, match="must not be empty"):
        evaluate_holdout_gate(0.5, 0.9, astra_passed=True, holdout_pack_path=empty_pack)

    dup_pack = tmp_path / "dup_pack.json"
    dup_pack.write_text(
        json.dumps([{"id": "HO-1", "title": "First"}, {"id": "HO-1", "title": "Dup"}]),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate holdout task id"):
        load_holdout_pack_readonly(dup_pack)
    with pytest.raises(ValueError, match="Duplicate holdout task id"):
        evaluate_holdout_gate(0.5, 0.9, astra_passed=True, holdout_pack_path=dup_pack)
