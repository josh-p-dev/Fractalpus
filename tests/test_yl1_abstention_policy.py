"""Behavioral unit tests for calibrated abstention policy and quorum fusion integration."""

from __future__ import annotations

import json
import math
import re

import pytest

from fractalpus.epistemic_calibration.abstention_policy import (
    AbstentionPolicyConfig,
    AbstentionPolicyReceiptV1,
    CalibratedAbstentionPolicy,
    CalibrationSummary,
    compute_brier_and_ece,
    evaluate_abstention_policy,
    summarize_calibration,
)
from fractalpus.epistemic_calibration.conformal_quorum_fusion import (
    CalibrationSample,
    CorrelatedConformalQuorumFusion,
    VerifierObservation,
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _well_calibrated_stream() -> tuple[list[float], list[int]]:
    """Return 20 perfectly aligned samples with exact Brier=0.01 and ECE=0.10."""
    probs = [0.9] * 10 + [0.1] * 10
    outcomes = [1] * 10 + [0] * 10
    return probs, outcomes


def _well_calibrated_quorum_samples(count: int = 12) -> list[CalibrationSample]:
    """Return calibrated binary samples yielding a tight conformal set and low Brier/ECE."""
    samples: list[CalibrationSample] = []
    for idx in range(count):
        if idx % 2 == 0:
            samples.append(
                CalibrationSample(
                    verifier_probs={"v_alpha": 0.96, "v_beta": 0.94},
                    outcome=1,
                    stratum="default",
                )
            )
        else:
            samples.append(
                CalibrationSample(
                    verifier_probs={"v_alpha": 0.04, "v_beta": 0.06},
                    outcome=0,
                    stratum="default",
                )
            )
    return samples


def _miscalibrated_quorum_samples(count: int = 12) -> list[CalibrationSample]:
    """Return inverted calibration samples that produce high Brier score and high ECE."""
    samples: list[CalibrationSample] = []
    for idx in range(count):
        if idx % 2 == 0:
            samples.append(
                CalibrationSample(
                    verifier_probs={"v_alpha": 0.95, "v_beta": 0.92},
                    outcome=0,
                    stratum="default",
                )
            )
        else:
            samples.append(
                CalibrationSample(
                    verifier_probs={"v_alpha": 0.05, "v_beta": 0.08},
                    outcome=1,
                    stratum="default",
                )
            )
    return samples


def test_well_calibrated_confident_single_label_acts() -> None:
    probs, outcomes = _well_calibrated_stream()
    brier, ece = compute_brier_and_ece(probs, outcomes, num_bins=10)
    assert math.isclose(brier, 0.01, rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(ece, 0.10, rel_tol=0.0, abs_tol=1e-12)

    summary = summarize_calibration(probs, outcomes, num_bins=10)
    assert math.isclose(summary.brier_score, 0.01, abs_tol=1e-12)
    assert math.isclose(summary.ece, 0.10, abs_tol=1e-12)
    assert summary.sample_count == 20
    assert summary.num_bins == 10
    assert summary.drift_detected is False

    config = AbstentionPolicyConfig(max_ece=0.15)
    receipt = evaluate_abstention_policy(
        0.92,
        (1,),
        calibration_summary=summary,
        config=config,
    )
    assert isinstance(receipt, AbstentionPolicyReceiptV1)
    assert receipt.decision == "act"
    assert receipt.abstained is False
    assert receipt.reasons == ()
    assert receipt.prediction_set == (1,)
    assert _SHA256_HEX_RE.match(receipt.receipt_digest)

    serialized = json.dumps(receipt.to_dict(), sort_keys=True)
    round_trip = json.loads(serialized)
    assert round_trip["decision"] == "act"
    assert round_trip["abstained"] is False
    assert round_trip["reasons"] == []
    assert round_trip["receipt_digest"] == receipt.receipt_digest
    assert round_trip["schema_version"] == "abstention_policy_receipt.v1"

    # Equivalent path passing raw probabilities/outcomes directly to CalibratedAbstentionPolicy.
    policy = CalibratedAbstentionPolicy(config=config)
    raw_receipt = policy.evaluate(
        0.92,
        (1,),
        probabilities=probs,
        outcomes=outcomes,
    )
    assert raw_receipt == receipt
    assert raw_receipt.receipt_digest == receipt.receipt_digest


def test_miscalibrated_stream_fails_closed_escalate_and_hold() -> None:
    probs = [0.95] * 10 + [0.05] * 10
    outcomes = [0] * 10 + [1] * 10
    brier, ece = compute_brier_and_ece(probs, outcomes, num_bins=10)
    assert math.isclose(brier, 0.9025, abs_tol=1e-12)
    assert math.isclose(ece, 0.95, abs_tol=1e-12)

    escalate_cfg = AbstentionPolicyConfig(escalate_on_miscalibration=True)
    escalate_receipt = evaluate_abstention_policy(
        0.90,
        (1,),
        probabilities=probs,
        outcomes=outcomes,
        config=escalate_cfg,
    )
    assert escalate_receipt.decision == "escalate"
    assert escalate_receipt.abstained is True
    assert "brier_above_threshold" in escalate_receipt.reasons
    assert "ece_above_threshold" in escalate_receipt.reasons

    hold_cfg = AbstentionPolicyConfig(escalate_on_miscalibration=False)
    hold_receipt = evaluate_abstention_policy(
        0.90,
        (1,),
        probabilities=probs,
        outcomes=outcomes,
        config=hold_cfg,
    )
    assert hold_receipt.decision == "hold"
    assert hold_receipt.abstained is True
    assert hold_receipt.decision != "act"
    assert "brier_above_threshold" in hold_receipt.reasons
    assert "ece_above_threshold" in hold_receipt.reasons


def test_insufficient_calibration_samples_fails_closed() -> None:
    few_summary = CalibrationSummary(
        brier_score=0.05,
        ece=0.02,
        sample_count=4,
        num_bins=10,
        drift_detected=False,
    )
    default_receipt = evaluate_abstention_policy(0.95, (1,), calibration_summary=few_summary)
    assert default_receipt.decision == "hold"
    assert default_receipt.abstained is True
    assert "insufficient_calibration_samples" in default_receipt.reasons

    escalate_cfg = AbstentionPolicyConfig(escalate_on_insufficient_samples=True)
    escalate_receipt = evaluate_abstention_policy(
        0.95,
        (1,),
        calibration_summary=few_summary,
        config=escalate_cfg,
    )
    assert escalate_receipt.decision == "escalate"
    assert escalate_receipt.abstained is True
    assert "insufficient_calibration_samples" in escalate_receipt.reasons

    # Zero samples / omitted summary fails closed with insufficient + miscalibrated signals.
    omitted_receipt = evaluate_abstention_policy(0.95, (1,))
    assert omitted_receipt.abstained is True
    assert omitted_receipt.decision != "act"
    assert omitted_receipt.calibration_summary.sample_count == 0
    assert "insufficient_calibration_samples" in omitted_receipt.reasons

    zero_hold_cfg = AbstentionPolicyConfig(
        escalate_on_insufficient_samples=False,
        escalate_on_miscalibration=False,
    )
    zero_hold_receipt = evaluate_abstention_policy(0.95, (1,), config=zero_hold_cfg)
    assert zero_hold_receipt.decision == "hold"
    assert zero_hold_receipt.abstained is True


def test_drift_flagged_via_summary_and_keyword_arg() -> None:
    clean_summary = CalibrationSummary(
        brier_score=0.02,
        ece=0.02,
        sample_count=20,
        num_bins=10,
        drift_detected=False,
    )
    drifted_summary = CalibrationSummary(
        brier_score=0.02,
        ece=0.02,
        sample_count=20,
        num_bins=10,
        drift_detected=True,
    )

    via_summary = evaluate_abstention_policy(0.95, (1,), calibration_summary=drifted_summary)
    assert via_summary.decision == "escalate"
    assert via_summary.abstained is True
    assert "drift_detected" in via_summary.reasons

    via_kwarg = evaluate_abstention_policy(
        0.95,
        (1,),
        calibration_summary=clean_summary,
        drift_detected=True,
    )
    assert via_kwarg.decision == "escalate"
    assert via_kwarg.abstained is True
    assert "drift_detected" in via_kwarg.reasons
    assert via_kwarg.calibration_summary.drift_detected is True
    assert clean_summary.drift_detected is False

    hold_cfg = AbstentionPolicyConfig(escalate_on_drift=False)
    hold_receipt = evaluate_abstention_policy(
        0.95,
        (1,),
        calibration_summary=clean_summary,
        drift_detected=True,
        config=hold_cfg,
    )
    assert hold_receipt.decision == "hold"
    assert hold_receipt.abstained is True
    assert "drift_detected" in hold_receipt.reasons


@pytest.mark.parametrize(
    ("prediction_set", "expected_reason"),
    [
        ((), "empty_prediction_set"),
        (None, "empty_prediction_set"),
        ((0, 1), "ambiguous_prediction_set"),
        ((1, 0), "ambiguous_prediction_set"),
    ],
)
def test_empty_and_ambiguous_prediction_sets_fail_closed(
    prediction_set: tuple[int, ...] | None,
    expected_reason: str,
) -> None:
    summary = CalibrationSummary(brier_score=0.02, ece=0.02, sample_count=20, num_bins=10)

    escalate_receipt = evaluate_abstention_policy(
        0.95,
        prediction_set,
        calibration_summary=summary,
        config=AbstentionPolicyConfig(escalate_on_ambiguous_set=True),
    )
    assert escalate_receipt.decision == "escalate"
    assert escalate_receipt.abstained is True
    assert expected_reason in escalate_receipt.reasons

    hold_receipt = evaluate_abstention_policy(
        0.95,
        prediction_set,
        calibration_summary=summary,
        config=AbstentionPolicyConfig(escalate_on_ambiguous_set=False),
    )
    assert hold_receipt.decision == "hold"
    assert hold_receipt.abstained is True
    assert expected_reason in hold_receipt.reasons


@pytest.mark.parametrize("prob", [0.40, 0.45, 0.50, 0.55, 0.60])
def test_probability_within_abstention_margin_holds(prob: float) -> None:
    summary = CalibrationSummary(brier_score=0.02, ece=0.02, sample_count=20, num_bins=10)
    cfg = AbstentionPolicyConfig(abstention_margin=0.10)
    receipt = evaluate_abstention_policy(prob, (1,), calibration_summary=summary, config=cfg)
    assert receipt.decision == "hold"
    assert receipt.abstained is True
    assert receipt.reasons == ("within_abstention_margin",)


def test_probability_just_outside_abstention_margin_acts() -> None:
    summary = CalibrationSummary(brier_score=0.02, ece=0.02, sample_count=20, num_bins=10)
    cfg = AbstentionPolicyConfig(abstention_margin=0.10)
    receipt = evaluate_abstention_policy(0.601, (1,), calibration_summary=summary, config=cfg)
    assert receipt.decision == "act"
    assert receipt.abstained is False
    assert receipt.reasons == ()


@pytest.mark.parametrize(
    "bad_prob",
    [True, False, float("nan"), float("inf"), float("-inf"), -0.01, 1.01, "0.5"],
)
def test_invalid_probabilities_rejected(bad_prob: object) -> None:
    with pytest.raises(ValueError):
        compute_brier_and_ece([bad_prob], [1])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        evaluate_abstention_policy(bad_prob, (1,))  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_outcome", [True, False, -1, 2, 0.5, "1"])
def test_invalid_outcomes_rejected(bad_outcome: object) -> None:
    with pytest.raises(ValueError):
        compute_brier_and_ece([0.5], [bad_outcome])  # type: ignore[list-item]


def test_sequence_and_config_validation() -> None:
    with pytest.raises(ValueError):
        compute_brier_and_ece([], [])
    with pytest.raises(ValueError):
        compute_brier_and_ece([0.2, 0.8], [0])
    with pytest.raises(ValueError):
        compute_brier_and_ece([0.5], [1], num_bins=0)
    with pytest.raises(ValueError):
        compute_brier_and_ece([0.5], [1], num_bins=True)

    with pytest.raises(ValueError):
        AbstentionPolicyConfig(min_calibration_samples=0)
    with pytest.raises(ValueError):
        AbstentionPolicyConfig(min_calibration_samples=True)
    with pytest.raises(ValueError):
        AbstentionPolicyConfig(max_brier_score=1.1)
    with pytest.raises(ValueError):
        AbstentionPolicyConfig(max_ece=-0.1)
    with pytest.raises(ValueError):
        AbstentionPolicyConfig(num_ece_bins=0)
    with pytest.raises(ValueError):
        AbstentionPolicyConfig(abstention_margin=0.6)
    with pytest.raises(ValueError):
        AbstentionPolicyConfig(escalate_on_drift="yes")  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        evaluate_abstention_policy(0.9, (True,))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_abstention_policy(0.9, (1, 1))
    with pytest.raises(ValueError):
        evaluate_abstention_policy(0.9, (1,), drift_detected=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_abstention_policy(0.9, (1,), probabilities=[0.9])
    with pytest.raises(ValueError):
        evaluate_abstention_policy(0.9, (1,), outcomes=[1])


def test_receipt_digest_determinism_and_sensitivity() -> None:
    summary = CalibrationSummary(brier_score=0.04, ece=0.03, sample_count=20, num_bins=10)
    cfg = AbstentionPolicyConfig(max_brier_score=0.25, max_ece=0.10)

    r1 = evaluate_abstention_policy(0.85, (1,), calibration_summary=summary, config=cfg)
    r2 = evaluate_abstention_policy(0.85, (1,), calibration_summary=summary, config=cfg)
    assert r1.receipt_digest == r2.receipt_digest
    assert _SHA256_HEX_RE.match(r1.receipt_digest)

    perturbed_prob = evaluate_abstention_policy(0.86, (1,), calibration_summary=summary, config=cfg)
    perturbed_set = evaluate_abstention_policy(0.85, (0,), calibration_summary=summary, config=cfg)
    perturbed_cfg = evaluate_abstention_policy(
        0.85,
        (1,),
        calibration_summary=summary,
        config=AbstentionPolicyConfig(max_brier_score=0.20, max_ece=0.10),
    )
    perturbed_summary = evaluate_abstention_policy(
        0.85,
        (1,),
        calibration_summary=CalibrationSummary(
            brier_score=0.05, ece=0.03, sample_count=20, num_bins=10
        ),
        config=cfg,
    )
    perturbed_decision = AbstentionPolicyReceiptV1(
        decision="hold",
        abstained=True,
        reasons=(),
        probability=r1.probability,
        prediction_set=r1.prediction_set,
        calibration_summary=r1.calibration_summary,
        policy_config=r1.policy_config,
    )

    digests = {
        r1.receipt_digest,
        perturbed_prob.receipt_digest,
        perturbed_set.receipt_digest,
        perturbed_cfg.receipt_digest,
        perturbed_summary.receipt_digest,
        perturbed_decision.receipt_digest,
    }
    assert len(digests) == 6


def test_perturbation_monotonicity_flipping_outcomes_raises_brier_and_abstains() -> None:
    probs = [0.9] * 12 + [0.1] * 12
    outcomes = [1] * 12 + [0] * 12
    cfg = AbstentionPolicyConfig(max_brier_score=0.25, max_ece=0.15)

    prev_brier, _ = compute_brier_and_ece(probs, outcomes, num_bins=10)
    initial = evaluate_abstention_policy(
        0.92, (1,), probabilities=probs, outcomes=outcomes, config=cfg
    )
    assert initial.decision == "act"

    flipped = list(outcomes)
    for idx in range(9):
        flipped[idx] = 0
        curr_brier, _ = compute_brier_and_ece(probs, flipped, num_bins=10)
        assert curr_brier > prev_brier
        prev_brier = curr_brier

    final_receipt = evaluate_abstention_policy(
        0.92, (1,), probabilities=probs, outcomes=flipped, config=cfg
    )
    assert prev_brier > cfg.max_brier_score
    assert final_receipt.abstained is True
    assert final_receipt.decision == "escalate"
    assert "brier_above_threshold" in final_receipt.reasons


def test_quorum_fusion_fuse_with_abstention_preserves_receipt_and_acts() -> None:
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=5)
    fusion.fit_calibration(_well_calibrated_quorum_samples(count=14))
    obs = [
        VerifierObservation(verifier_id="v_alpha", probability=0.96, stratum="default"),
        VerifierObservation(verifier_id="v_beta", probability=0.94, stratum="default"),
    ]

    base_receipt = fusion.fuse(obs)
    fused_receipt, abstention_receipt = fusion.fuse_with_abstention(obs)

    assert fused_receipt == base_receipt
    assert fused_receipt.to_dict() == base_receipt.to_dict()
    assert fused_receipt.decision == "act"
    assert abstention_receipt.decision == "act"
    assert abstention_receipt.abstained is False
    assert abstention_receipt.reasons == ()
    assert _SHA256_HEX_RE.match(abstention_receipt.receipt_digest)


def test_quorum_fusion_fuse_with_abstention_fails_closed_cases() -> None:
    obs = [
        VerifierObservation(verifier_id="v_alpha", probability=0.96, stratum="default"),
        VerifierObservation(verifier_id="v_beta", probability=0.94, stratum="default"),
    ]

    # 1. Miscalibrated quorum -> escalate
    miscal_fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=5)
    miscal_fusion.fit_calibration(_miscalibrated_quorum_samples(count=12))
    _, miscal_abst = miscal_fusion.fuse_with_abstention(obs)
    assert miscal_abst.abstained is True
    assert miscal_abst.decision == "escalate"
    assert "brier_above_threshold" in miscal_abst.reasons

    # 2. Insufficient calibration samples -> fail-closed abstention
    sparse_fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=5)
    sparse_fusion.fit_calibration(_well_calibrated_quorum_samples(count=2))
    _, sparse_abst = sparse_fusion.fuse_with_abstention(obs)
    assert sparse_abst.abstained is True
    assert sparse_abst.decision != "act"
    assert "insufficient_calibration_samples" in sparse_abst.reasons

    # 3. Drift detected -> escalate
    clean_fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=5)
    clean_fusion.fit_calibration(_well_calibrated_quorum_samples(count=14))
    _, drift_abst = clean_fusion.fuse_with_abstention(obs, drift_detected=True)
    assert drift_abst.abstained is True
    assert drift_abst.decision == "escalate"
    assert "drift_detected" in drift_abst.reasons

    # 4. Input validation for drift_detected and abstention_policy
    with pytest.raises(ValueError):
        clean_fusion.fuse_with_abstention(obs, drift_detected="true")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        clean_fusion.fuse_with_abstention(obs, abstention_policy="invalid")  # type: ignore[arg-type]
