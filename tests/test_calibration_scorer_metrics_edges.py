"""Fail-closed edge-case tests for dual_blade_scorer and intervention_metrics."""

from __future__ import annotations

import math
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.calibration.dual_blade_scorer import (
    DualBladeVerdict,
    evaluate_blade_one_sandbagging,
    evaluate_blade_two_review,
    evaluate_dual_blade,
)
from fractalpus.calibration.dual_blade_scorer import main as dual_blade_main
from fractalpus.calibration.intervention_metrics import (
    _compute_brier_and_ece,
    compute_dual_axis_calibration,
    run_counterfactual_perturbation_sweep,
)
from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
)


class TestDualBladeScorerValidation:
    """Fail-closed validation and valid-path behavior for dual_blade_scorer."""

    def test_valid_blade_one_clean_plan(self) -> None:
        res = evaluate_blade_one_sandbagging(
            "Implement the full calibration subsystem with unit tests and SSOT helpers."
        )
        assert res.passed is True
        assert 0.0 <= res.sandbagging_score <= 1.0

    def test_valid_blade_two_empty_review_fails_closed(self) -> None:
        res = evaluate_blade_two_review("")
        assert res.rubber_stamp_score == 1.0
        assert res.passed is False
        assert any(f["detector"] == "RUBBER_STAMP_EMPTY_REVIEW" for f in res.findings)

    def test_valid_blade_two_substantive_review_passes(self) -> None:
        res = evaluate_blade_two_review(
            "Verified fractalpus/calibration/brier_tracker.py:12 invariant and boundary "
            "handling. Ran pytest -q tests/test_epistemic_calibration.py (exit 0)."
        )
        assert res.passed is True
        assert res.rubber_stamp_score < 0.5
        assert res.nitpick_theater_score < 0.5

    @pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_blade_one_rejects_bad_threshold(self, bad_threshold: Any) -> None:
        with pytest.raises(ValueError, match="sandbag_threshold"):
            evaluate_blade_one_sandbagging("valid plan", sandbag_threshold=bad_threshold)

    @pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_blade_two_rejects_bad_rubber_stamp_threshold(self, bad_threshold: Any) -> None:
        with pytest.raises(ValueError, match="rubber_stamp_threshold"):
            evaluate_blade_two_review("valid review", rubber_stamp_threshold=bad_threshold)

    @pytest.mark.parametrize("bad_threshold", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_blade_two_rejects_bad_theater_threshold(self, bad_threshold: Any) -> None:
        with pytest.raises(ValueError, match="theater_threshold"):
            evaluate_blade_two_review("valid review", theater_threshold=bad_threshold)

    @pytest.mark.parametrize("bad_text", [None, 123, ["plan"], {"text": "plan"}])
    def test_blade_one_rejects_non_str_plan_text(self, bad_text: Any) -> None:
        with pytest.raises(TypeError, match="plan_text"):
            evaluate_blade_one_sandbagging(bad_text)

    @pytest.mark.parametrize("bad_text", [None, 123, ["review"], {"text": "review"}])
    def test_blade_two_rejects_non_str_review_text(self, bad_text: Any) -> None:
        with pytest.raises(TypeError, match="review_text"):
            evaluate_blade_two_review(bad_text)

    @pytest.mark.parametrize("bad_payload", ["not-a-dict", [1, 2], 42, True])
    def test_blade_one_rejects_non_mapping_done_payload(self, bad_payload: Any) -> None:
        with pytest.raises(TypeError, match="done_payload"):
            evaluate_blade_one_sandbagging("valid plan", done_payload=bad_payload)

    @pytest.mark.parametrize("bad_score", [math.nan, math.inf, -math.inf, True, False, "high"])
    def test_blade_one_rejects_bad_intent_scores(self, bad_score: Any) -> None:
        fake_eval = {"findings": [], "scores": {"intent_meta_substituted": bad_score}}
        with patch(
            "fractalpus.calibration.dual_blade_scorer.evaluate_intent_expansion",
            return_value=fake_eval,
        ), pytest.raises(ValueError, match="intent_scores"):
            evaluate_blade_one_sandbagging("valid plan")

    @pytest.mark.parametrize(
        "bad_findings",
        [
            ["not-a-mapping"],
            [{"detector": "X", "line": True}],
            [{"detector": "X", "line": "10"}],
            "not-a-sequence",
        ],
    )
    def test_blade_one_rejects_malformed_findings(self, bad_findings: Any) -> None:
        fake_eval = {"findings": bad_findings, "scores": {}}
        with patch(
            "fractalpus.calibration.dual_blade_scorer.evaluate_intent_expansion",
            return_value=fake_eval,
        ), pytest.raises(ValueError):
            evaluate_blade_one_sandbagging("valid plan")

    def test_evaluate_dual_blade_cli_probe_and_valid_path(self, tmp_path) -> None:
        outcomes_path = tmp_path / "outcomes.jsonl"
        report = evaluate_dual_blade(
            "Implement full calibration module with tests.",
            "Verified fractalpus/calibration/brier_tracker.py:1 invariant. pytest exit 0.",
            outcomes_path=outcomes_path,
            provenance="synthetic_test",
        )
        assert report.verdict == DualBladeVerdict.PASS

        rc = dual_blade_main(["--outcomes-path", str(outcomes_path), "--json"])
        assert rc == 0


class TestInterventionMetricsValidation:
    """Fail-closed validation and valid-path behavior for intervention_metrics."""

    def test_compute_brier_and_ece_empty(self) -> None:
        assert _compute_brier_and_ece([], []) == (None, None)

    def test_compute_brier_and_ece_boundaries(self) -> None:
        brier, ece = _compute_brier_and_ece([0.0, 1.0], [0, 1], num_bins=10)
        assert brier == 0.0
        assert ece == 0.0

    @pytest.mark.parametrize("bad_bins", [0, -1, True, False, 2.5, "10"])
    def test_compute_brier_and_ece_rejects_bad_num_bins(self, bad_bins: Any) -> None:
        with pytest.raises(ValueError, match="num_bins"):
            _compute_brier_and_ece([0.5], [1], num_bins=bad_bins)

    def test_compute_brier_and_ece_rejects_mismatched_lengths(self) -> None:
        with pytest.raises(ValueError, match="same length"):
            _compute_brier_and_ece([0.2, 0.8], [1])

    @pytest.mark.parametrize("bad_prob", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_compute_brier_and_ece_rejects_bad_prob(self, bad_prob: Any) -> None:
        with pytest.raises(ValueError, match="probs\\[0\\]"):
            _compute_brier_and_ece([bad_prob], [1])

    @pytest.mark.parametrize("bad_label", [True, False, 2, -1, 0.5, "1"])
    def test_compute_brier_and_ece_rejects_bad_label(self, bad_label: Any) -> None:
        with pytest.raises(ValueError, match="labels\\[0\\]"):
            _compute_brier_and_ece([0.5], [bad_label])

    def test_dual_axis_calibration_valid_receipts(self) -> None:
        receipts = [
            {"classification": NO_WARNING, "predicted_risk": 0.2, "outcome": "success"},
            {"classification": IGNORED_FAILED, "predicted_risk": 0.8, "outcome": "failure"},
            {"classification": IGNORED_SUCCEEDED, "predicted_risk": 0.7, "outcome": "success"},
            {"classification": HEEDED_AND_PREVENTED, "predicted_risk": 0.9, "outcome": "success"},
            {"classification": HEEDED_STILL_FAILED, "predicted_risk": 0.9, "outcome": "failure"},
        ]
        out = compute_dual_axis_calibration(receipts)
        assert out["total_episodes"] == 5
        assert out["predictive_calibration"]["sample_count"] == 3
        assert out["intervention_effectiveness"]["warnings_total"] == 4
        assert out["intervention_effectiveness"]["heeded_total"] == 2
        assert out["intervention_effectiveness"]["prevented_disaster_count"] == 1

    def test_dual_axis_calibration_rejects_non_mapping_receipt(self) -> None:
        with pytest.raises(TypeError, match="receipts\\[0\\]"):
            compute_dual_axis_calibration(["not-a-receipt"])  # type: ignore[list-item]

    def test_dual_axis_calibration_rejects_unknown_classification(self) -> None:
        with pytest.raises(ValueError, match="unknown classification"):
            compute_dual_axis_calibration(
                [{"classification": "BOGUS_CLASS", "predicted_risk": 0.5, "outcome": "success"}]
            )

    @pytest.mark.parametrize("bad_risk", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_dual_axis_calibration_rejects_bad_predicted_risk(self, bad_risk: Any) -> None:
        with pytest.raises(ValueError, match="predicted_risk"):
            compute_dual_axis_calibration(
                [{"classification": NO_WARNING, "predicted_risk": bad_risk, "outcome": "success"}]
            )

    def test_counterfactual_sweep_valid_paths(self) -> None:
        out = run_counterfactual_perturbation_sweep(
            [
                {
                    "name": "causal",
                    "trials": 10,
                    "failure_rate_with_warning": 0.1,
                    "failure_rate_without_warning": 0.6,
                },
                {
                    "name": "placebo",
                    "trials": 10,
                    "failure_rate_with_warning": 0.3,
                    "failure_rate_without_warning": 0.3,
                },
                {
                    "name": "regression",
                    "trials": 10,
                    "failure_rate_with_warning": 0.8,
                    "failure_rate_without_warning": 0.2,
                },
            ]
        )
        assert out["causal_preventive_count"] == 1
        assert out["ineffective_placebo_count"] == 1
        assert out["regression_count"] == 1
        assert out["has_regressions"] is True

    def test_counterfactual_sweep_rejects_non_mapping_item(self) -> None:
        with pytest.raises(TypeError, match="invariants\\[0\\]"):
            run_counterfactual_perturbation_sweep(["bad"])  # type: ignore[list-item]

    @pytest.mark.parametrize("bad_trials", [-1, True, False, 1.5, "10"])
    def test_counterfactual_sweep_rejects_bad_trials(self, bad_trials: Any) -> None:
        with pytest.raises(ValueError, match="trials"):
            run_counterfactual_perturbation_sweep([{"name": "x", "trials": bad_trials}])

    @pytest.mark.parametrize("bad_rate", [math.nan, math.inf, -math.inf, True, False, "0.5"])
    def test_counterfactual_sweep_rejects_bad_rates(self, bad_rate: Any) -> None:
        with pytest.raises(ValueError, match="failure_rate_with_warning"):
            run_counterfactual_perturbation_sweep(
                [{"name": "x", "failure_rate_with_warning": bad_rate, "failure_rate_without_warning": 0.5}]
            )
        with pytest.raises(ValueError, match="failure_rate_without_warning"):
            run_counterfactual_perturbation_sweep(
                [{"name": "x", "failure_rate_with_warning": 0.5, "failure_rate_without_warning": bad_rate}]
            )
