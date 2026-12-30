"""Tests for online Brier-score drift tracking and conformal quorum fusion."""

from __future__ import annotations

import itertools
import math
import random

import pytest

from fractalpus.epistemic_calibration.conformal_quorum_fusion import (
    CalibrationSample,
    CorrelatedConformalQuorumFusion,
    OnlineConformalQuorumDecision,
    OnlineConformalQuorumFusion,
    QuorumFusionReceiptV1,
    VerifierObservation,
    run_canonical_clone_invariance_check,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    OnlineVerifierBrierTracker,
    VerifierBrierDriftSnapshot,
    weighted_verifier_vote,
)


class TestOnlineVerifierBrierTracker:
    """Rolling/online Brier tracking in EWMA and fixed-window modes."""

    def test_ewma_mode_exact_recurrence_and_summary(self) -> None:
        decay = 0.8
        tracker = OnlineVerifierBrierTracker(ewma_decay=decay, window_size=None)

        s1 = tracker.update("alpha-verifier", 0.9, 1)
        assert isinstance(s1, VerifierBrierDriftSnapshot)
        assert s1.verifier_id == "alpha-verifier"
        assert s1.observation_count == 1
        assert math.isclose(s1.rolling_brier, 0.01, rel_tol=1e-9, abs_tol=1e-12)

        s2 = tracker.update("alpha-verifier", 0.2, 1)
        expected_ewma = decay * 0.01 + (1.0 - decay) * (0.2 - 1.0) ** 2
        assert s2.observation_count == 2
        assert math.isclose(s2.rolling_brier, expected_ewma, rel_tol=1e-9, abs_tol=1e-12)

        summary = tracker.summary()
        assert summary["verifier_count"] == 1
        assert summary["total_observations"] == 2
        assert "alpha-verifier" in summary["snapshots"]
        assert math.isclose(
            summary["snapshots"]["alpha-verifier"]["rolling_brier"],
            expected_ewma,
            rel_tol=1e-9,
            abs_tol=1e-12,
        )

    def test_fixed_window_mode_evicts_old_observations(self) -> None:
        tracker = OnlineVerifierBrierTracker(window_size=3)

        # First 3 observations are bad predictions (sq_err = 0.81 each)
        for _ in range(3):
            snap = tracker.update("windowed-v", 0.1, 1)
        assert snap.observation_count == 3
        assert math.isclose(snap.rolling_brier, 0.81, rel_tol=1e-9, abs_tol=1e-12)

        # Next 3 observations are accurate (sq_err = 0.01 each); old errors must roll off
        for _ in range(3):
            snap = tracker.update("windowed-v", 0.9, 1)
        assert snap.observation_count == 6
        assert math.isclose(snap.rolling_brier, 0.01, rel_tol=1e-9, abs_tol=1e-12)

    def test_arbitrary_dynamic_verifier_ids_without_caps(self) -> None:
        tracker = OnlineVerifierBrierTracker(ewma_decay=0.85)
        dynamic_ids = [f"custom/domain:verifier-{i:03d}" for i in range(64)]

        batch_probs = {vid: 0.92 for vid in dynamic_ids}
        snapshots = tracker.update_batch(batch_probs, 1)

        assert len(snapshots) == 64
        for vid in dynamic_ids:
            assert vid in snapshots
            assert snapshots[vid].observation_count == 1

        norm_weights = tracker.get_weights(normalize=True)
        assert len(norm_weights) == 64
        assert math.isclose(sum(norm_weights.values()), 1.0, rel_tol=1e-9, abs_tol=1e-12)

        unseen = tracker.get_snapshot("never-seen-before")
        assert unseen.observation_count == 0
        assert unseen.drift_detected is False
        assert math.isclose(unseen.quorum_weight, tracker.prior_weight, rel_tol=1e-9)

    def test_validation_rejects_invalid_parameters(self) -> None:
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(ewma_decay=1.0)
        with pytest.raises(ValueError):
            OnlineVerifierBrierTracker(window_size=0)
        tracker = OnlineVerifierBrierTracker()
        with pytest.raises(ValueError):
            tracker.update("", 0.5, 1)
        with pytest.raises(ValueError):
            tracker.update("v1", 1.5, 1)
        with pytest.raises(ValueError):
            tracker.update("v1", 0.5, 2)


class TestBrierDriftDetectionAndDownWeighting:
    """Automatic drift detection and smooth down-weighting of miscalibrated verifiers."""

    def test_miscalibrated_verifier_detected_and_downweighted_vs_peers(self) -> None:
        tracker = OnlineVerifierBrierTracker(
            ewma_decay=0.8,
            drift_threshold=0.05,
            drift_sensitivity=6.0,
            prior_strength=2.0,
        )

        # Calibrated peers predict accurately; drifted verifier is overconfidently wrong
        for step in range(25):
            outcome = step % 2
            good_p = 0.92 if outcome == 1 else 0.08
            bad_p = 0.05 if outcome == 1 else 0.95
            tracker.update_batch(
                {
                    "peer_a": good_p,
                    "peer_b": good_p,
                    "peer_c": good_p,
                    "drifted_v": bad_p,
                },
                outcome,
            )

        snap_a = tracker.get_snapshot("peer_a")
        snap_b = tracker.get_snapshot("peer_b")
        snap_drifted = tracker.get_snapshot("drifted_v")

        assert snap_a.drift_detected is False
        assert snap_b.drift_detected is False
        assert snap_drifted.drift_detected is True
        assert snap_drifted.brier_drift > tracker.drift_threshold
        assert 0.0 < snap_drifted.drift_multiplier < 0.25
        assert snap_drifted.quorum_weight < snap_a.quorum_weight * 0.2
        assert "drifted_v" in tracker.summary()["drifting_verifiers"]

    def test_smooth_monotonic_decay_as_drift_worsens(self) -> None:
        tracker = OnlineVerifierBrierTracker(
            window_size=10,
            drift_threshold=0.04,
            drift_sensitivity=5.0,
            prior_strength=1.0,
        )

        # Warm up both verifiers as well-calibrated
        for step in range(10):
            outcome = step % 2
            p = 0.9 if outcome == 1 else 0.1
            tracker.update_batch({"steady": p, "degrading": p}, outcome)

        multipliers: list[float] = []
        weights: list[float] = []
        # Gradually feed bad predictions to "degrading"
        for step in range(10):
            outcome = step % 2
            good_p = 0.9 if outcome == 1 else 0.1
            bad_p = 0.1 if outcome == 1 else 0.9
            snaps = tracker.update_batch({"steady": good_p, "degrading": bad_p}, outcome)
            multipliers.append(snaps["degrading"].drift_multiplier)
            weights.append(snaps["degrading"].quorum_weight)

        # Each step increases rolling Brier, so multiplier and weight must monotonically decrease
        for prev_m, curr_m in itertools.pairwise(multipliers):
            assert curr_m <= prev_m + 1e-12
        for prev_w, curr_w in itertools.pairwise(weights):
            assert curr_w <= prev_w + 1e-12
        assert multipliers[-1] < multipliers[0]
        assert weights[-1] < weights[0]


class TestWeightedVerifierVoteWithBrierTracker:
    """Runtime wiring of OnlineVerifierBrierTracker into weighted_verifier_vote."""

    def test_drifted_verifier_downweighted_and_snapshots_returned(self) -> None:
        tracker = OnlineVerifierBrierTracker(
            ewma_decay=0.8,
            drift_threshold=0.05,
            drift_sensitivity=6.0,
            prior_strength=2.0,
        )

        for step in range(20):
            outcome = step % 2
            good_p = 0.92 if outcome == 1 else 0.08
            bad_p = 0.05 if outcome == 1 else 0.95
            tracker.update_batch(
                {"cal_1": good_p, "cal_2": good_p, "bad_1": bad_p},
                outcome,
            )

        # Calibrated verifiers say low bug probability (pass); bad verifier screams block
        votes = {"cal_1": 0.10, "cal_2": 0.12, "bad_1": 0.98}
        base_weights = {"cal_1": 1.0, "cal_2": 1.0, "bad_1": 1.0}

        res = weighted_verifier_vote(
            votes,
            base_weights,
            block_threshold=0.5,
            brier_tracker=tracker,
        )

        assert res["verdict"] == "pass"
        assert res["weighted_p_bug"] < 0.25
        assert res["contributions"]["bad_1"]["weight"] < res["contributions"]["cal_1"]["weight"] * 0.2
        assert "brier_drift_snapshots" in res
        snaps = res["brier_drift_snapshots"]
        assert snaps["bad_1"]["drift_detected"] is True
        assert snaps["cal_1"]["drift_detected"] is False
        assert snaps["cal_2"]["drift_detected"] is False

    def test_weighted_vote_uses_tracker_weights_when_base_weights_empty(self) -> None:
        tracker = OnlineVerifierBrierTracker(ewma_decay=0.8, prior_strength=1.0)
        for step in range(15):
            outcome = step % 2
            tracker.update_batch(
                {
                    "trusted": 0.95 if outcome == 1 else 0.05,
                    "noisy": 0.05 if outcome == 1 else 0.95,
                },
                outcome,
            )

        res = weighted_verifier_vote(
            {"trusted": 0.90, "noisy": 0.05},
            {},
            block_threshold=0.5,
            brier_tracker=tracker,
        )
        assert res["verdict"] == "block"
        assert res["weighted_p_bug"] > 0.75
        assert res["contributions"]["trusted"]["weight"] > res["contributions"]["noisy"]["weight"] * 5.0


class TestOnlineConformalQuorumFusion:
    """Three-outcome decisions, online coverage guarantees, and end-to-end drift resilience."""

    def test_three_outcome_decisions_accept_reject_abstain(self) -> None:
        fusion = OnlineConformalQuorumFusion(target_alpha=0.1, gamma=0.02, min_stratum_samples=5)

        # Calibrate with clean, well-separated binary outcomes
        for step in range(30):
            outcome = step % 2
            p = 0.92 if outcome == 1 else 0.08
            fusion.observe_outcome(
                {"v1": p, "v2": p, "v3": p},
                outcome,
                stratum="code_review",
            )

        accept_dec = fusion.fuse_and_decide(
            [
                VerifierObservation("v1", 0.95, stratum="code_review"),
                VerifierObservation("v2", 0.94, stratum="code_review"),
                VerifierObservation("v3", 0.96, stratum="code_review"),
            ]
        )
        reject_dec = fusion.fuse_and_decide(
            [
                VerifierObservation("v1", 0.05, stratum="code_review"),
                VerifierObservation("v2", 0.06, stratum="code_review"),
                VerifierObservation("v3", 0.04, stratum="code_review"),
            ]
        )
        abstain_dec = fusion.fuse_and_decide(
            [
                VerifierObservation("v1", 0.50, stratum="code_review"),
                VerifierObservation("v2", 0.50, stratum="code_review"),
                VerifierObservation("v3", 0.50, stratum="code_review"),
            ]
        )

        assert isinstance(accept_dec, OnlineConformalQuorumDecision)
        assert accept_dec.decision == "accept"
        assert accept_dec.conformal_set == (1,)
        assert accept_dec.to_dict()["decision"] == "accept"

        assert reject_dec.decision == "reject"
        assert reject_dec.conformal_set == (0,)

        assert abstain_dec.decision == "abstain"
        assert abstain_dec.conformal_set in {(0, 1), ()}

    def test_stationary_workload_online_conformal_coverage(self) -> None:
        rng = random.Random(20260401)
        target_alpha = 0.1
        fusion = OnlineConformalQuorumFusion(
            target_alpha=target_alpha,
            gamma=0.05,
            min_stratum_samples=10,
            calibration_window=100,
        )

        for _ in range(250):
            outcome = 1 if rng.random() < 0.5 else 0
            obs: list[VerifierObservation] = []
            for vid in ("v1", "v2", "v3"):
                # 88% accurate with moderate noise
                correct = rng.random() < 0.88
                base = 0.88 if (outcome == 1 if correct else outcome == 0) else 0.12
                prob = min(0.99, max(0.01, base + rng.gauss(0.0, 0.05)))
                obs.append(VerifierObservation(vid, prob, stratum="stationary"))

            dec = fusion.fuse_and_decide(obs, stratum="stationary")
            fusion.observe_outcome(obs, outcome, stratum="stationary", decision=dec)

        state = fusion.get_stratum_state("stationary")
        assert state["step_count"] == 250
        # Empirical miscoverage rate should stay close to target_alpha (0.10)
        assert abs(state["empirical_error_rate"] - target_alpha) < 0.06

    def test_distribution_shift_adapts_alpha_and_controls_error_rate(self) -> None:
        rng = random.Random(20260402)
        target_alpha = 0.1
        fusion = OnlineConformalQuorumFusion(
            target_alpha=target_alpha,
            gamma=0.08,
            min_stratum_samples=10,
            calibration_window=40,
        )

        # Phase 1: clean stationary regime (60 steps)
        for _ in range(60):
            outcome = 1 if rng.random() < 0.5 else 0
            obs = [
                VerifierObservation(
                    vid,
                    min(0.99, max(0.01, (0.93 if outcome == 1 else 0.07) + rng.gauss(0.0, 0.02))),
                    stratum="shifted",
                )
                for vid in ("v1", "v2", "v3")
            ]
            dec = fusion.fuse_and_decide(obs, stratum="shifted")
            fusion.observe_outcome(obs, outcome, stratum="shifted", decision=dec)

        alpha_before_shift = fusion.get_stratum_state("shifted")["adaptive_alpha"]

        # Phase 2: sudden distribution shift — much higher error rate in verifiers (180 steps)
        min_alpha_seen = alpha_before_shift
        for _ in range(180):
            outcome = 1 if rng.random() < 0.5 else 0
            obs = []
            for vid in ("v1", "v2", "v3"):
                flipped = rng.random() < 0.35
                effective_y = 1 - outcome if flipped else outcome
                base = 0.85 if effective_y == 1 else 0.15
                prob = min(0.99, max(0.01, base + rng.gauss(0.0, 0.06)))
                obs.append(VerifierObservation(vid, prob, stratum="shifted"))
            dec = fusion.fuse_and_decide(obs, stratum="shifted")
            res = fusion.observe_outcome(obs, outcome, stratum="shifted", decision=dec)
            min_alpha_seen = min(min_alpha_seen, res["adaptive_alpha_after"])

        state = fusion.get_stratum_state("shifted")
        assert state["step_count"] == 240
        # Adaptive alpha must have tightened (decreased) in response to shift errors
        assert min_alpha_seen < alpha_before_shift
        # Empirical error rate remains calibrated near target_alpha despite the shift
        assert abs(state["empirical_error_rate"] - target_alpha) < 0.07

    def test_end_to_end_midstream_verifier_drift_resilience(self) -> None:
        tracker = OnlineVerifierBrierTracker(
            ewma_decay=0.8,
            drift_threshold=0.05,
            drift_sensitivity=6.0,
            prior_strength=2.0,
        )
        fusion = OnlineConformalQuorumFusion(
            target_alpha=0.1,
            gamma=0.05,
            min_stratum_samples=5,
            calibration_window=60,
            brier_tracker=tracker,
        )

        # Phase 1: all 3 verifiers are well-calibrated
        for step in range(20):
            outcome = step % 2
            p = 0.92 if outcome == 1 else 0.08
            fusion.observe_outcome(
                {"v_cal_1": p, "v_cal_2": p, "v_rogue": p},
                outcome,
                stratum="prod",
            )

        # Phase 2: v_rogue drifts mid-stream and emits inverted high-confidence predictions
        for step in range(25):
            outcome = step % 2
            good_p = 0.92 if outcome == 1 else 0.08
            rogue_p = 0.05 if outcome == 1 else 0.95
            fusion.observe_outcome(
                {"v_cal_1": good_p, "v_cal_2": good_p, "v_rogue": rogue_p},
                outcome,
                stratum="prod",
            )

        # Now test live decision when v_rogue strongly disagrees with calibrated peers
        dec_pos = fusion.fuse_and_decide(
            [
                VerifierObservation("v_cal_1", 0.93, stratum="prod"),
                VerifierObservation("v_cal_2", 0.91, stratum="prod"),
                VerifierObservation("v_rogue", 0.04, stratum="prod"),
            ]
        )
        dec_neg = fusion.fuse_and_decide(
            [
                VerifierObservation("v_cal_1", 0.07, stratum="prod"),
                VerifierObservation("v_cal_2", 0.09, stratum="prod"),
                VerifierObservation("v_rogue", 0.96, stratum="prod"),
            ]
        )

        assert "v_rogue" in dec_pos.drifted_verifiers
        assert "v_cal_1" not in dec_pos.drifted_verifiers
        assert "v_cal_2" not in dec_pos.drifted_verifiers
        assert dec_pos.fused_weights["v_rogue"] < dec_pos.fused_weights["v_cal_1"] * 0.25
        assert dec_pos.decision == "accept"
        assert dec_pos.fused_probability > 0.75

        assert dec_neg.decision == "reject"
        assert dec_neg.fused_probability < 0.25


class TestCorrelatedConformalQuorumFusionBackwardCompatibility:
    """Backward compatibility of CorrelatedConformalQuorumFusion and canonical check."""

    def test_canonical_clone_invariance_check_passes(self) -> None:
        result = run_canonical_clone_invariance_check()
        assert result["passed"] is True
        assert result["violations"] == []
        assert result["clone_to_independent_ratio"] <= 1.15
        assert result["effective_sample_size"] < 2.5

    def test_legacy_fuse_without_brier_tracker_preserves_act_hold_escalate(self) -> None:
        fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=5)
        samples = [
            CalibrationSample(
                verifier_probs={"a": 0.92 if i % 2 else 0.08, "b": 0.90 if i % 2 else 0.10},
                outcome=i % 2,
                stratum="legacy",
            )
            for i in range(24)
        ]
        fusion.fit_calibration(samples)

        act_receipt = fusion.fuse(
            [VerifierObservation("a", 0.95, stratum="legacy"), VerifierObservation("b", 0.94, stratum="legacy")]
        )
        hold_receipt = fusion.fuse(
            [VerifierObservation("a", 0.05, stratum="legacy"), VerifierObservation("b", 0.06, stratum="legacy")]
        )
        esc_receipt = fusion.fuse(
            [VerifierObservation("a", 0.50, stratum="legacy"), VerifierObservation("b", 0.50, stratum="legacy")]
        )

        assert isinstance(act_receipt, QuorumFusionReceiptV1)
        assert act_receipt.decision == "act"
        assert hold_receipt.decision == "hold"
        assert esc_receipt.decision == "escalate"

    def test_correlated_fusion_accepts_optional_brier_tracker(self) -> None:
        tracker = OnlineVerifierBrierTracker(ewma_decay=0.8, prior_strength=1.0)
        for step in range(20):
            outcome = step % 2
            tracker.update_batch(
                {
                    "good": 0.92 if outcome == 1 else 0.08,
                    "bad": 0.08 if outcome == 1 else 0.92,
                },
                outcome,
            )

        fusion = CorrelatedConformalQuorumFusion(alpha=0.1, brier_tracker=tracker)
        receipt = fusion.fuse(
            [VerifierObservation("good", 0.90), VerifierObservation("bad", 0.10)]
        )
        assert receipt.raw_weights["good"] > receipt.raw_weights["bad"] * 5.0
        assert receipt.fused_probability > 0.75
