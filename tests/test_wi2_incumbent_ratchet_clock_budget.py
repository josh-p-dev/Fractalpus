"""Tests for incumbent ratchet and clock-budget promotion guard."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

from fractalpus.quality.deliverable_qa_gate import evaluate_incumbent_promotion_gate
from fractalpus.quality.incumbent_ratchet import (
    ClockBudgetPhase,
    IncumbentRatchet,
    evaluate_clock_budget,
    evaluate_promotion,
)


def test_atomic_promotion_higher_is_better(tmp_path: Path) -> None:
    incumbent = tmp_path / "incumbent.txt"
    archive = tmp_path / "archive"
    cand1 = tmp_path / "cand1.txt"
    cand2 = tmp_path / "cand2.txt"
    cand1.write_text("v1 payload", encoding="utf-8")
    cand2.write_text("v2 improved payload", encoding="utf-8")

    ratchet = IncumbentRatchet(incumbent, archive, direction="higher_is_better")

    d1 = ratchet.promote(
        cand1,
        10.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        verification_receipt={"run_id": "r1"},
    )
    assert d1.promoted is True
    assert d1.incumbent_seq == 1
    assert incumbent.read_text(encoding="utf-8") == "v1 payload"

    d2 = ratchet.promote(
        cand2,
        12.5,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        verification_receipt={"run_id": "r2"},
    )
    assert d2.promoted is True
    assert d2.incumbent_seq == 2
    assert d2.incumbent_metric == 10.0
    assert d2.candidate_metric == 12.5
    assert incumbent.read_text(encoding="utf-8") == "v2 improved payload"


def test_atomic_promotion_lower_is_better(tmp_path: Path) -> None:
    incumbent = tmp_path / "incumbent.bin"
    archive = tmp_path / "archive"
    cand1 = tmp_path / "cand1.bin"
    cand2 = tmp_path / "cand2.bin"
    cand1.write_bytes(b"slow")
    cand2.write_bytes(b"fast")

    ratchet = IncumbentRatchet(incumbent, archive, direction="lower_is_better")

    d1 = ratchet.promote(
        cand1,
        50.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
    )
    assert d1.promoted is True
    assert incumbent.read_bytes() == b"slow"

    d2 = ratchet.promote(
        cand2,
        42.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
    )
    assert d2.promoted is True
    assert d2.incumbent_seq == 2
    assert incumbent.read_bytes() == b"fast"


@pytest.mark.parametrize(
    ("candidate_metric", "expected_error"),
    [
        (9.5, "METRIC_REGRESSION_REJECTED"),
        (10.0, "METRIC_TIE_REJECTED"),
        (math.nan, "INVALID_CANDIDATE_METRIC"),
        (math.inf, "INVALID_CANDIDATE_METRIC"),
        (-math.inf, "INVALID_CANDIDATE_METRIC"),
    ],
)
def test_rejection_on_regression_tie_and_non_finite_metrics(
    tmp_path: Path, candidate_metric: float, expected_error: str
) -> None:
    incumbent = tmp_path / "incumbent.txt"
    archive = tmp_path / "archive"
    cand1 = tmp_path / "cand1.txt"
    cand2 = tmp_path / "cand2.txt"
    cand1.write_text("baseline", encoding="utf-8")
    cand2.write_text("candidate", encoding="utf-8")

    ratchet = IncumbentRatchet(incumbent, archive, direction="higher_is_better")
    assert (
        ratchet.promote(
            cand1,
            10.0,
            correctness_passed=True,
            anti_monkey_paw_passed=True,
        ).promoted
        is True
    )

    decision = ratchet.promote(
        cand2,
        candidate_metric,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
    )
    assert decision.promoted is False
    assert expected_error in decision.errors
    assert incumbent.read_text(encoding="utf-8") == "baseline"


def test_rejection_on_failed_correctness_and_anti_monkey_paw() -> None:
    d_corr = evaluate_promotion(
        incumbent_metric=1.0,
        candidate_metric=2.0,
        correctness_passed=False,
        anti_monkey_paw_passed=True,
    )
    assert d_corr.promoted is False
    assert "CORRECTNESS_CHECK_FAILED" in d_corr.errors

    d_amp = evaluate_promotion(
        incumbent_metric=1.0,
        candidate_metric=2.0,
        correctness_passed=True,
        anti_monkey_paw_passed=False,
    )
    assert d_amp.promoted is False
    assert "ANTI_MONKEY_PAW_FAILED" in d_amp.errors


def test_backup_manifest_and_lossless_rollback(tmp_path: Path) -> None:
    incumbent = tmp_path / "incumbent.txt"
    archive = tmp_path / "archive"
    ratchet = IncumbentRatchet(incumbent, archive, direction="higher_is_better")

    c1 = tmp_path / "c1.txt"
    c2 = tmp_path / "c2.txt"
    c1_bytes = b"version one"
    c2_bytes = b"version two"
    c1.write_bytes(c1_bytes)
    c2.write_bytes(c2_bytes)

    d1 = ratchet.promote(
        c1,
        1.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        verification_receipt={"id": "r1"},
    )
    d2 = ratchet.promote(
        c2,
        2.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        verification_receipt={"id": "r2"},
    )
    assert d1.promoted is True and d2.promoted is True
    assert d1.backup_manifest_path is not None

    manifest = json.loads(Path(d1.backup_manifest_path).read_text(encoding="utf-8"))
    assert manifest["seq"] == 1
    assert manifest["timestamp_utc"]
    assert manifest["metric"] == 1.0
    assert manifest["verification_digest"] == d1.verification_digest
    assert manifest["content_sha256"] == hashlib.sha256(c1_bytes).hexdigest()

    backups = ratchet.list_backups()
    assert [b["seq"] for b in backups] == [1, 2]

    rb_specific = ratchet.rollback(target_seq=1)
    assert rb_specific.promoted is True
    assert rb_specific.incumbent_seq == 1
    assert incumbent.read_bytes() == c1_bytes

    rb_latest = ratchet.rollback()
    assert rb_latest.promoted is True
    assert rb_latest.incumbent_seq == 2
    assert incumbent.read_bytes() == c2_bytes


def test_safe_swap_lock_clock_budget_transition() -> None:
    # 1000s total, 850s elapsed -> 150s remaining (15% exactly).
    # Use final_verification_window_s=60.0 so we stay in safe_swap_lock.
    status = evaluate_clock_budget(
        1000.0,
        850.0,
        safe_swap_lock_fraction=0.15,
        final_verification_window_s=60.0,
    )
    assert status.phase == ClockBudgetPhase.SAFE_SWAP_LOCK.value
    assert status.safe_swap_lock_active is True
    assert status.final_verification_active is False

    blocked = evaluate_promotion(
        incumbent_metric=1.0,
        candidate_metric=2.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        clock_status=status,
        verified_safe_swap=False,
    )
    assert blocked.promoted is False
    assert "SAFE_SWAP_LOCK_REQUIRES_VERIFIED_SWAP" in blocked.errors

    allowed_swap = evaluate_promotion(
        incumbent_metric=1.0,
        candidate_metric=2.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        clock_status=status,
        verified_safe_swap=True,
    )
    assert allowed_swap.promoted is True

    allowed_rollback = evaluate_promotion(
        incumbent_metric=2.0,
        candidate_metric=1.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        clock_status=status,
        is_rollback=True,
    )
    assert allowed_rollback.promoted is True


def test_final_verification_window_transition() -> None:
    default_status = evaluate_clock_budget(1200.0, 1020.0)
    assert default_status.remaining_s == 180.0
    assert default_status.phase == ClockBudgetPhase.FINAL_VERIFICATION.value
    assert default_status.final_verification_active is True

    custom_status = evaluate_clock_budget(
        1200.0,
        1080.0,
        final_verification_window_s=120.0,
    )
    assert custom_status.phase == ClockBudgetPhase.FINAL_VERIFICATION.value
    assert custom_status.final_verification_active is True

    blocked = evaluate_promotion(
        incumbent_metric=1.0,
        candidate_metric=2.0,
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        clock_status=default_status,
        verified_safe_swap=True,
    )
    assert blocked.promoted is False
    assert "FINAL_VERIFICATION_LOCK_ACTIVE" in blocked.errors


def test_deliverable_qa_gate_integration() -> None:
    approved = evaluate_incumbent_promotion_gate(
        incumbent_metric=5.0,
        candidate_metric=6.0,
        direction="higher_is_better",
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        total_budget_s=1000.0,
        elapsed_s=200.0,
        verification_receipt={"check": "ok"},
    )
    assert approved.promoted is True
    assert approved.clock_phase == ClockBudgetPhase.NORMAL.value

    locked = evaluate_incumbent_promotion_gate(
        incumbent_metric=5.0,
        candidate_metric=6.0,
        direction="higher_is_better",
        correctness_passed=True,
        anti_monkey_paw_passed=True,
        total_budget_s=1000.0,
        elapsed_s=900.0,
        final_verification_window_s=180.0,
    )
    assert locked.promoted is False
    assert locked.final_verification_active is True
    assert "FINAL_VERIFICATION_LOCK_ACTIVE" in locked.errors
