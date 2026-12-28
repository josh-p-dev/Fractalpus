"""Behavioral-delta tests for calibrated 3-outcome decision bands (#3315)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import random

import pytest

from fractalpus.calibration.brier_tracker import CalibrationOutcome
from fractalpus.calibration.three_outcome_bands import (
    CalibrationReceipt,
    ThreeOutcomeBand,
    ThreeOutcomeDecision,
    calibrate_band,
    calibrate_band_from_outcomes,
    calibrate_bands_by_organ,
    evaluate_score,
    find_blind_half_thresholds,
    scan_file_for_blind_half_thresholds,
)


def _make_well_separated_receipts(
    n_per_class: int = 40,
    seed: int = 42,
) -> list[CalibrationReceipt]:
    rng = random.Random(seed)
    receipts: list[CalibrationReceipt] = []
    for _ in range(n_per_class):
        receipts.append(CalibrationReceipt(score=rng.uniform(0.05, 0.25), outcome=False))
        receipts.append(CalibrationReceipt(score=rng.uniform(0.75, 0.95), outcome=True))
    return receipts


def _make_noisy_receipts(
    n_per_class: int = 40,
    seed: int = 99,
) -> list[CalibrationReceipt]:
    rng = random.Random(seed)
    receipts: list[CalibrationReceipt] = []
    for _ in range(n_per_class):
        receipts.append(CalibrationReceipt(score=rng.uniform(0.25, 0.72), outcome=False))
        receipts.append(CalibrationReceipt(score=rng.uniform(0.28, 0.75), outcome=True))
    return receipts


def test_well_separated_band_routes_three_outcomes_with_conformal_coverage() -> None:
    cal_receipts = _make_well_separated_receipts(n_per_class=50, seed=7)
    holdout_receipts = _make_well_separated_receipts(n_per_class=60, seed=107)

    alpha = 0.10
    band = calibrate_band("review_gate", cal_receipts, alpha=alpha)

    assert band.organ == "review_gate"
    assert band.lower < band.upper
    assert band.is_fallback is False
    assert band.brier_score < 0.10
    assert band.conformal_upper <= band.upper
    assert band.conformal_lower >= band.lower

    high_pass = evaluate_score(0.92, band, evidence_ref="cand:pass")
    high_fail = evaluate_score(0.08, band, evidence_ref="cand:fail")
    ambiguous = evaluate_score(0.50, band, evidence_ref="cand:mid")

    assert isinstance(high_pass, ThreeOutcomeDecision)
    assert high_pass.action == "act" and high_pass.should_act
    assert high_fail.action == "hold" and high_fail.should_hold
    assert ambiguous.action == "escalate" and ambiguous.should_escalate
    assert high_pass.evidence_ref == "cand:pass"

    # Verify empirical finite-sample conformal coverage on held-out receipts:
    # false-act rate on negatives <= alpha, false-hold rate on positives <= alpha.
    neg_holdout = [r for r in holdout_receipts if not r.outcome]
    pos_holdout = [r for r in holdout_receipts if r.outcome]
    false_acts = sum(1 for r in neg_holdout if band.evaluate(r.score).action == "act")
    false_holds = sum(1 for r in pos_holdout if band.evaluate(r.score).action == "hold")

    assert (false_acts / len(neg_holdout)) <= alpha
    assert (false_holds / len(pos_holdout)) <= alpha


def test_small_and_noisy_samples_widen_escalate_band_without_collapsing_to_half() -> None:
    clean_large = _make_well_separated_receipts(n_per_class=60, seed=11)
    clean_small = _make_well_separated_receipts(n_per_class=3, seed=11)
    noisy_large = _make_noisy_receipts(n_per_class=60, seed=11)

    band_clean = calibrate_band("gate", clean_large, alpha=0.10, min_samples=20)
    band_small = calibrate_band("gate", clean_small, alpha=0.10, min_samples=20)
    band_noisy = calibrate_band("gate", noisy_large, alpha=0.10, min_samples=20)

    # Small sample widens the uncertain middle band relative to large clean sample.
    assert band_small.is_fallback is True
    assert band_small.escalate_width > band_clean.escalate_width
    assert band_small.lower < 0.5 < band_small.upper

    # Noisy (high-Brier) sample produces a strictly wider escalate band than clean.
    assert band_noisy.brier_score > band_clean.brier_score
    assert band_noisy.escalate_width > band_clean.escalate_width
    assert band_noisy.evaluate(0.50).action == "escalate"
    assert band_noisy.lower < band_noisy.upper


def test_empty_receipts_fail_closed_to_escalate() -> None:
    band = calibrate_band("cold_organ", [])
    assert band.is_fallback is True
    assert band.sample_count == 0
    assert band.lower == 0.0
    assert band.upper == 1.0
    assert band.reason == "empty_calibration_receipts"

    for s in (0.0, 0.25, 0.5, 0.75, 1.0):
        dec = band.evaluate(s)
        assert dec.action == "escalate"
        assert dec.is_fallback is True


def test_all_positive_and_all_negative_labels_stay_fail_closed() -> None:
    pos_only = [CalibrationReceipt(score=0.8 + 0.01 * i, outcome=True) for i in range(15)]
    pos_band = calibrate_band("pos_only", pos_only)
    assert pos_band.negative_count == 0
    assert pos_band.upper == 1.0
    assert pos_band.is_fallback is True
    assert pos_band.evaluate(0.95).action == "escalate"
    assert pos_band.evaluate(1.0).action == "escalate"
    assert pos_band.evaluate(0.10).action == "hold"

    neg_only = [CalibrationReceipt(score=0.1 + 0.01 * i, outcome=False) for i in range(15)]
    neg_band = calibrate_band("neg_only", neg_only)
    assert neg_band.positive_count == 0
    assert neg_band.lower == 0.0
    assert neg_band.is_fallback is True
    assert neg_band.evaluate(0.05).action == "escalate"
    assert neg_band.evaluate(0.0).action == "escalate"
    assert neg_band.evaluate(0.95).action == "act"


def test_exact_boundary_scores_route_deterministically() -> None:
    band = calibrate_band("boundary_gate", _make_well_separated_receipts(n_per_class=40))
    assert band.lower < band.upper

    at_lower = band.evaluate(band.lower)
    at_upper = band.evaluate(band.upper)
    just_above_lower = band.evaluate(min(1.0, band.lower + 1e-5))
    just_below_upper = band.evaluate(max(0.0, band.upper - 1e-5))

    assert at_lower.action == "hold"
    assert at_upper.action == "act"
    assert just_above_lower.action == "escalate"
    assert just_below_upper.action == "escalate"


def test_outcomes_adapter_grouping_and_serialization_roundtrip() -> None:
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    outcomes = [
        CalibrationOutcome("@skeptic", 0.9, True, "block", now),
        CalibrationOutcome("@skeptic", 0.1, False, "pass", now),
        CalibrationOutcome("@skeptic", 0.85, True, "block", now),
        CalibrationOutcome("@skeptic", 0.15, False, "pass", now),
        CalibrationOutcome("other_bot", 0.5, True, "warn", now),
    ]
    band = calibrate_band_from_outcomes("@skeptic", outcomes, persona="@skeptic")
    assert band.sample_count == 4
    assert band.positive_count == 2
    assert band.negative_count == 2

    restored = ThreeOutcomeBand.from_dict(band.to_dict())
    assert restored == band

    grouped = calibrate_bands_by_organ(
        [
            CalibrationReceipt(score=0.9, outcome=True, organ="alpha"),
            CalibrationReceipt(score=0.1, outcome=False, organ="alpha"),
            CalibrationReceipt(score=0.8, outcome=True, organ="beta"),
        ]
    )
    assert {"alpha", "beta"} <= set(grouped)
    assert grouped["alpha"].sample_count == 2
    assert grouped["beta"].sample_count == 1

    from fractalpus.calibration.brier_tracker import aggregate_colmad_verdict

    colmad = aggregate_colmad_verdict(
        {"@skeptic": 0.1},
        {"@skeptic": 1.0},
        outcomes=outcomes,
    )
    assert "three_outcome_decision" in colmad
    assert colmad["three_outcome_decision"]["organ"] == "colmad_consensus"
    assert colmad["three_outcome_decision"]["action"] in {"act", "escalate", "hold"}


def test_ast_check_detects_blind_half_thresholds_and_skips_safe_code() -> None:
    fixture = '''
"""Docstring mentioning score >= 0.5 must be ignored."""

def gate(score, prob, result, band, timeout, radius):
    # Comment mentioning prob > 0.5 must be ignored.
    note = "confidence <= 0.5 in a string literal"
    if score >= 0.5:
        return "pass"
    if prob > 0.5:
        return "pass"
    if result.confidence <= 0.5:
        return "hold"
    if 0.5 <= result.predicted_prob:
        return "pass"
    if score >= band.upper:
        return "act"
    if score <= band.lower:
        return "hold"
    if timeout > 0.5 or radius >= 0.5:
        return note
    return "escalate"
'''
    findings = find_blind_half_thresholds(fixture, filename="synthetic_gate.py")
    flagged_vars = [f.variable_name for f in findings]
    assert flagged_vars == ["score", "prob", "confidence", "predicted_prob"]
    assert [f.operator for f in findings] == [">=", ">", "<=", "<="]
    assert all(f.filename == "synthetic_gate.py" for f in findings)
    assert all(f.line >= 7 for f in findings)


def test_ast_check_clean_on_three_outcome_bands_module() -> None:
    module_path = Path("fractalpus/calibration/three_outcome_bands.py")
    findings = scan_file_for_blind_half_thresholds(module_path)
    assert findings == []


def test_invalid_inputs_raise_value_error() -> None:
    with pytest.raises(ValueError):
        calibrate_band("", [])
    with pytest.raises(ValueError):
        calibrate_band("gate", [], alpha=1.0)
    with pytest.raises(ValueError):
        CalibrationReceipt(score=1.2, outcome=True)
    with pytest.raises(ValueError):
        ThreeOutcomeBand(
            organ="bad",
            lower=0.8,
            upper=0.2,
            alpha=0.1,
            sample_count=10,
            positive_count=5,
            negative_count=5,
            brier_score=0.1,
            ece_10bin=0.1,
            uncertainty_margin=0.1,
            conformal_lower=0.2,
            conformal_upper=0.8,
            is_fallback=False,
            reason="invalid",
        )
