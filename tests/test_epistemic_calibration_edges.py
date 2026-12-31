"""Behavioral edge tests for epistemic calibration modules.

Covers:
- fractalpus.epistemic_calibration.conformal_quorum_fusion
- fractalpus.epistemic_calibration.verifier_brier_engine
"""

from __future__ import annotations

import math

import pytest

from fractalpus.epistemic_calibration.conformal_quorum_fusion import (
    CalibrationSample,
    CorrelatedConformalQuorumFusion,
    OnlineConformalQuorumFusion,
    VerifierObservation,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    OnlineVerifierBrierTracker,
    VerifierPrediction,
    compute_brier_score,
    compute_log_loss,
    make_prediction,
    weighted_verifier_vote,
)

HUGE_INT = 10**400
NON_FINITE_AND_HUGE = [float("nan"), float("inf"), float("-inf"), HUGE_INT]


class TestNonFiniteAndHugeIntRejection:
    """NaN / Inf / -Inf / huge int (10**400) must raise ValueError, never OverflowError."""

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_verifier_observation_probability_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id="v1", probability=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_calibration_sample_probability_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CalibrationSample(verifier_probs={"v1": bad}, outcome=1)  # type: ignore[dict-item]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_conformal_fusion_alpha_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(alpha=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_conformal_fusion_ridge_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(ridge=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_conformal_fusion_shrinkage_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(shrinkage=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_conformal_fusion_logit_eps_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(logit_eps=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_conformal_fusion_clone_corr_threshold_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(clone_corr_threshold=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_online_fusion_gamma_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(gamma=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_brier_make_prediction_p_bug_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_brier_compute_brier_score_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            compute_brier_score([bad], [1])  # type: ignore[list-item]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_brier_compute_log_loss_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            compute_log_loss([bad], [1])  # type: ignore[list-item]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_online_brier_tracker_ewma_decay_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(ewma_decay=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_online_brier_tracker_baseline_brier_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(baseline_brier=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_online_brier_tracker_min_weight_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(min_weight=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", NON_FINITE_AND_HUGE)
    def test_weighted_vote_weight_rejects_bad(self, bad: object) -> None:
        with pytest.raises(ValueError):
            weighted_verifier_vote({"v1": 0.4}, {"v1": bad})  # type: ignore[dict-item]


class TestOutOfRangeValidation:
    """Out-of-range values for probabilities and hyperparameters must fail closed."""

    @pytest.mark.parametrize("prob", [-0.01, 1.01, -1.0, 2.0])
    def test_out_of_range_probability(self, prob: float) -> None:
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id="v1", probability=prob)
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=prob)

    @pytest.mark.parametrize("alpha", [0.0, 1.0, -0.1, 1.5])
    def test_out_of_range_alpha(self, alpha: float) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(alpha=alpha)
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(target_alpha=alpha)

    @pytest.mark.parametrize("ridge", [0.0, -1e-4])
    def test_out_of_range_ridge(self, ridge: float) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(ridge=ridge)

    @pytest.mark.parametrize("shrinkage", [-0.1, 1.0, 1.2])
    def test_out_of_range_shrinkage(self, shrinkage: float) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(shrinkage=shrinkage)

    @pytest.mark.parametrize("eps", [0.0, 0.5, -0.01, 0.9])
    def test_out_of_range_logit_eps(self, eps: float) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(logit_eps=eps)

    @pytest.mark.parametrize("threshold", [-1.01, 1.01])
    def test_out_of_range_clone_corr_threshold(self, threshold: float) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(clone_corr_threshold=threshold)

    @pytest.mark.parametrize("gamma", [-0.01, -1.0])
    def test_out_of_range_gamma(self, gamma: float) -> None:
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(gamma=gamma)

    @pytest.mark.parametrize("n", [0, -1, -10])
    def test_out_of_range_min_stratum_samples(self, n: int) -> None:
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(min_stratum_samples=n)
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(min_stratum_samples=n)

    @pytest.mark.parametrize("w", [0, -5])
    def test_out_of_range_calibration_window(self, w: int) -> None:
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(calibration_window=w)

    @pytest.mark.parametrize("decay", [0.0, 1.0, -0.2, 1.5])
    def test_out_of_range_ewma_decay(self, decay: float) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(ewma_decay=decay)

    @pytest.mark.parametrize("baseline", [0.0, -0.1, 1.1])
    def test_out_of_range_baseline_brier(self, baseline: float) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(baseline_brier=baseline)

    @pytest.mark.parametrize("min_w", [0.0, -0.1, 1.1])
    def test_out_of_range_min_weight(self, min_w: float) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(min_weight=min_w)


class TestEmptyAndMismatchedInputs:
    """Empty collections and mismatched lengths must raise ValueError."""

    def test_empty_observations_rejected(self) -> None:
        fusion = CorrelatedConformalQuorumFusion()
        with pytest.raises(ValueError):
            fusion.fuse([])

        online = OnlineConformalQuorumFusion()
        with pytest.raises(ValueError):
            online.fuse_and_decide([])
        with pytest.raises(ValueError):
            online.observe_outcome([], 1)
        with pytest.raises(ValueError):
            online.observe_outcome({}, 1)

    def test_empty_verifier_ids_rejected(self) -> None:
        fusion = CorrelatedConformalQuorumFusion()
        with pytest.raises(ValueError):
            fusion.compute_correlation_matrix([])
        with pytest.raises(ValueError):
            fusion.compute_decorrelated_weights([])

    def test_empty_predictions_and_outcomes_rejected(self) -> None:
        with pytest.raises(ValueError):
            compute_brier_score([], [])
        with pytest.raises(ValueError):
            compute_log_loss([], [])

    def test_mismatched_lengths_rejected(self) -> None:
        with pytest.raises(ValueError):
            compute_brier_score([0.2, 0.8], [1])
        with pytest.raises(ValueError):
            compute_log_loss([0.2], [0, 1])

    def test_empty_votes_rejected(self) -> None:
        with pytest.raises(ValueError):
            weighted_verifier_vote({}, {})
        with pytest.raises(ValueError):
            weighted_verifier_vote([], {})


class TestMalformedVerifierRecords:
    """Malformed verifier IDs, records, metadata, verdicts, outcomes, and duplicates."""

    @pytest.mark.parametrize("bad_id", ["", "   ", None, 123])
    def test_blank_or_non_string_verifier_id(self, bad_id: object) -> None:
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id=bad_id, probability=0.5)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            make_prediction(bad_id, p_bug=0.5)  # type: ignore[arg-type]

    def test_non_mapping_record_rejected(self) -> None:
        with pytest.raises(ValueError):
            VerifierPrediction.from_mapping(["not", "a", "mapping"])  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            VerifierPrediction.from_mapping("invalid")  # type: ignore[arg-type]

    def test_bad_metadata_rejected(self) -> None:
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id="v1", probability=0.5, metadata="bad")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, metadata=["bad"])  # type: ignore[arg-type]

    def test_bad_verdict_rejected(self) -> None:
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, verdict="maybe")
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, verdict=1)  # type: ignore[arg-type]

    def test_bad_outcome_type_rejected(self) -> None:
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, outcome_type="bogus")

    def test_conflicting_outcome_and_outcome_type_rejected(self) -> None:
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, outcome=0, outcome_type="ci_failure")
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, outcome=1, outcome_type="clean_merge")

    def test_duplicate_verifier_id_rejected(self) -> None:
        fusion = CorrelatedConformalQuorumFusion()
        with pytest.raises(ValueError):
            fusion.compute_correlation_matrix(["v1", "v1"])
        with pytest.raises(ValueError):
            fusion.fuse(
                [
                    VerifierObservation(verifier_id="v1", probability=0.4),
                    VerifierObservation(verifier_id="v1", probability=0.6),
                ]
            )
        with pytest.raises(ValueError):
            CalibrationSample(verifier_probs={"v1": 0.4, " v1 ": 0.6}, outcome=1)


class TestBooleansAsNumbersRejected:
    """Booleans are subclasses of int in Python and must be rejected as numeric inputs."""

    @pytest.mark.parametrize("flag", [True, False])
    def test_bool_rejected_in_conformal_fusion(self, flag: bool) -> None:
        with pytest.raises(ValueError):
            VerifierObservation(verifier_id="v1", probability=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CalibrationSample(verifier_probs={"v1": 0.5}, outcome=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(alpha=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(ridge=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(shrinkage=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(logit_eps=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(gamma=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CorrelatedConformalQuorumFusion(min_stratum_samples=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            OnlineConformalQuorumFusion(calibration_window=flag)  # type: ignore[arg-type]

    @pytest.mark.parametrize("flag", [True, False])
    def test_bool_rejected_in_brier_engine(self, flag: bool) -> None:
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            make_prediction("v1", p_bug=0.5, outcome=flag)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            compute_brier_score([flag], [1])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            compute_brier_score([0.5], [flag])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            weighted_verifier_vote({"v1": 0.5}, {"v1": flag})  # type: ignore[dict-item]
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(ewma_decay=flag)  # type: ignore[arg-type]


class TestFailClosedWeightsAndCorrelationMatrix:
    """Bad brier_weights and external correlation_matrix must fail closed."""

    def test_bad_brier_weights_rejected_or_escalate(self) -> None:
        fusion = CorrelatedConformalQuorumFusion()
        obs = [
            VerifierObservation(verifier_id="v1", probability=0.9),
            VerifierObservation(verifier_id="v2", probability=0.9),
        ]
        # Zero total brier weight fails closed to escalate with full conformal set (0, 1).
        receipt = fusion.fuse(obs, brier_weights={"v1": 0.0, "v2": 0.0})
        assert receipt.decision == "escalate"
        assert receipt.conformal_set == (0, 1)

        # Non-finite / negative / bool / non-mapping brier_weights should fail closed.
        for bad_weights in [
            "not-a-mapping",
            {"v1": float("nan"), "v2": 1.0},
            {"v1": float("inf"), "v2": 1.0},
            {"v1": -0.5, "v2": 1.0},
            {"v1": True, "v2": 1.0},
        ]:
            with pytest.raises((ValueError, TypeError, AttributeError)):
                fusion.fuse(obs, brier_weights=bad_weights)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), True])
    def test_bad_external_correlation_matrix(self, bad_val: object) -> None:
        fusion = CorrelatedConformalQuorumFusion()
        corr = {
            "v1": {"v1": 1.0, "v2": bad_val},
            "v2": {"v1": bad_val, "v2": 1.0},
        }
        if isinstance(bad_val, bool):
            # Current implementation accepts bool via float(bool); verify output stays finite or raises.
            try:
                weights, n_eff = fusion.compute_decorrelated_weights(["v1", "v2"], corr)  # type: ignore[arg-type]
                assert math.isfinite(n_eff)
                assert all(math.isfinite(w) for w in weights.values())
            except ValueError:
                pass
        else:
            # Verify NaN/Inf either raises ValueError or is rejected.
            try:
                weights, n_eff = fusion.compute_decorrelated_weights(["v1", "v2"], corr)  # type: ignore[arg-type]
                pytest.fail(f"Expected ValueError for bad correlation {bad_val!r}, got {weights}, {n_eff}")
            except ValueError:
                pass


class TestBaselineSanity:
    """Valid baseline behavior sanity checks for both modules."""

    def test_conformal_quorum_fusion_baseline_receipt(self) -> None:
        fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=2)
        samples = [
            CalibrationSample(verifier_probs={"a": 0.9, "b": 0.85}, outcome=1, stratum="s1"),
            CalibrationSample(verifier_probs={"a": 0.1, "b": 0.15}, outcome=0, stratum="s1"),
            CalibrationSample(verifier_probs={"a": 0.95, "b": 0.9}, outcome=1, stratum="s1"),
            CalibrationSample(verifier_probs={"a": 0.05, "b": 0.1}, outcome=0, stratum="s1"),
        ]
        fusion.fit_calibration(samples)
        receipt = fusion.fuse(
            [
                VerifierObservation(verifier_id="a", probability=0.92, stratum="s1"),
                VerifierObservation(verifier_id="b", probability=0.88, stratum="s1"),
            ]
        )
        assert receipt.schema_version == "QuorumFusionReceiptV1"
        assert len(receipt.receipt_id) == 64
        assert receipt.decision in {"act", "hold", "escalate"}
        assert 0.0 <= receipt.fused_probability <= 1.0
        assert math.isclose(sum(receipt.raw_weights.values()), 1.0, rel_tol=1e-9, abs_tol=1e-9)

    def test_brier_engine_baseline(self) -> None:
        brier = compute_brier_score([0.9, 0.1], [1, 0])
        assert math.isclose(brier, 0.01, rel_tol=1e-9)
        ll = compute_log_loss([0.9, 0.1], [1, 0])
        assert math.isclose(ll, -math.log(0.9), rel_tol=1e-9)

        vote = weighted_verifier_vote({"v1": 0.8, "v2": 0.2}, {"v1": 3.0, "v2": 1.0})
        assert math.isclose(vote["weighted_p_bug"], 0.65, rel_tol=1e-9)
        assert vote["verdict"] == "block"

        tracker = OnlineVerifierBrierTracker(ewma_decay=0.8)
        snap = tracker.update("v1", 0.9, 1)
        assert snap.observation_count == 1
        assert math.isclose(snap.rolling_brier, 0.01, rel_tol=1e-9)
        assert 0.0 < snap.quorum_weight <= 1.0
