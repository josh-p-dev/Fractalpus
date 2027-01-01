"""Tests for BQ-3 concrete-receipt density and jargon-budget gate (#8214)."""

from __future__ import annotations

from fractalpus.humanizer.anti_slop_prose_gate import audit_mobile_scannable_prose
from fractalpus.humanizer.anti_slop_prose_gate import (
    evaluate_receipt_density as wired_evaluate_receipt_density,
)
from fractalpus.humanizer.receipt_density_gate import (
    ReceiptDensityVerdict,
    evaluate_receipt_density,
)


def test_low_density_slop_block_fails() -> None:
    slop = (
        "Our holistic synergistic paradigm leverages stigmergic pheromone alignment "
        "across the orchestrator ecosystem to operationalize next-gen transformative "
        "deliverables with seamless bandwidth and cutting-edge north star value-add."
    )
    verdict = evaluate_receipt_density(slop)
    assert isinstance(verdict, ReceiptDensityVerdict)
    assert verdict.passed is False
    assert verdict.receipt_density == 0.0
    assert verdict.jargon_ratio > 0.08
    assert len(verdict.offending_terms) >= 3
    assert "stigmergic" in verdict.offending_terms


def test_concrete_plain_english_short_receipt_passes() -> None:
    short = "PR #8214 merged, 12/12 pytest green."
    verdict = evaluate_receipt_density(short)
    assert verdict.passed is True
    assert verdict.receipt_density > 0.0
    assert verdict.jargon_ratio == 0.0
    assert verdict.offending_terms == ()


def test_concrete_plain_english_with_path_and_exit_code_passes() -> None:
    prose = (
        "Updated fractalpus/humanizer/receipt_density_gate.py and verified "
        "exit_code=0 with 100% pass rate on commit d5585785."
    )
    verdict = evaluate_receipt_density(prose)
    assert verdict.passed is True
    assert verdict.receipt_count >= 3
    assert verdict.jargon_ratio == 0.0


def test_adversarial_empty_and_whitespace_fail_closed() -> None:
    for sample in ("", "   ", "\n\t  \n"):
        verdict = evaluate_receipt_density(sample)
        assert verdict.passed is False
        assert verdict.receipt_density == 0.0
        assert verdict.jargon_ratio == 0.0
        assert verdict.offending_terms == ()


def test_anti_slop_prose_gate_wiring() -> None:
    assert wired_evaluate_receipt_density is evaluate_receipt_density
    slop_result = audit_mobile_scannable_prose(
        "Our holistic paradigm leverages stigmergic pheromone alignment to circle back."
    )
    assert "receipt_density" in slop_result
    assert slop_result["receipt_density"]["passed"] is False
    assert slop_result["receipt_density"]["jargon_ratio"] > 0.0
    assert len(slop_result["receipt_density"]["offending_terms"]) >= 1

    clean_result = audit_mobile_scannable_prose(
        "PR #8214 merged, 12/12 pytest green, exit_code=0."
    )
    assert clean_result["receipt_density"]["passed"] is True
    assert clean_result["receipt_density"]["receipt_density"] > 0.0
