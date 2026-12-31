"""Behavioral tests for Epistemic Conformal Quorum Fusion & Online CRC Risk Control."""

from __future__ import annotations

import itertools

import pytest

from fractalpus.epistemic_calibration.conformal_quorum_fusion import (
    CalibrationSample,
    CorrelatedConformalQuorumFusion,
    OnlineConformalQuorumFusion,
    VerifierObservation,
    run_canonical_clone_invariance_check,
)
from fractalpus.epistemic_calibration.online_conformal_crc import (
    GRAPAEProcess,
    OnlineConformalCRC,
)


def test_empty_quorum_fails_closed() -> None:
    fusion = CorrelatedConformalQuorumFusion()
    with pytest.raises(ValueError, match="observations must be non-empty"):
        fusion.fuse([])

    online = OnlineConformalQuorumFusion()
    with pytest.raises(ValueError, match="observations must be non-empty"):
        online.fuse_and_decide([])


def test_brier_zero_consensus_fails_closed_to_escalate() -> None:
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=2)
    fusion.fit_calibration(
        [
            CalibrationSample(verifier_probs={"v1": 0.99, "v2": 0.99}, outcome=1),
            CalibrationSample(verifier_probs={"v1": 0.98, "v2": 0.97}, outcome=1),
            CalibrationSample(verifier_probs={"v1": 0.02, "v2": 0.03}, outcome=0),
        ]
    )
    receipt = fusion.fuse(
        [
            VerifierObservation(verifier_id="v1", probability=0.99),
            VerifierObservation(verifier_id="v2", probability=0.99),
        ],
        brier_weights={"v1": 0.0, "v2": 0.0},
    )
    assert receipt.decision == "escalate"
    assert receipt.conformal_set == (0, 1)


def test_conflicting_quorum_escalates() -> None:
    fusion = CorrelatedConformalQuorumFusion(alpha=0.1, min_stratum_samples=2)
    fusion.fit_calibration(
        [
            CalibrationSample(verifier_probs={"a": 0.9, "b": 0.9}, outcome=1),
            CalibrationSample(verifier_probs={"a": 0.1, "b": 0.1}, outcome=0),
            CalibrationSample(verifier_probs={"a": 0.85, "b": 0.85}, outcome=1),
            CalibrationSample(verifier_probs={"a": 0.15, "b": 0.15}, outcome=0),
        ]
    )
    receipt = fusion.fuse(
        [
            VerifierObservation(verifier_id="a", probability=0.95),
            VerifierObservation(verifier_id="b", probability=0.05),
        ]
    )
    assert receipt.decision == "escalate"
    assert 0.4 <= receipt.fused_probability <= 0.6


def test_canonical_clone_invariance_passes() -> None:
    result = run_canonical_clone_invariance_check()
    assert result["passed"] is True, result["violations"]
    assert result["clone_to_independent_ratio"] <= 1.15
    assert result["effective_sample_size"] < 2.5


def test_online_conformal_crc_monotone_threshold_updates() -> None:
    crc = OnlineConformalCRC(alpha=0.1, gamma=0.05, initial_tau=0.3, monotone=True)
    taus = [crc.predict_threshold("safety")]
    for loss in (0.0, 0.5, 0.0, 1.0, 0.0, 0.2):
        crc.update("safety", loss)
        taus.append(crc.predict_threshold("safety"))

    for earlier, later in itertools.pairwise(taus):
        assert later >= earlier
        assert 0.0 <= later <= 1.0

    # Abstention width is also non-decreasing as risk rises under monotone mode.
    dec_low = crc.calibrate_jev_outcome(0.5, domain="safety")
    crc.update("safety", 1.0)
    dec_high = crc.calibrate_jev_outcome(0.5, domain="safety")
    assert dec_high.abstention_width >= dec_low.abstention_width


def test_online_conformal_crc_non_monotone_default_adapts_both_ways() -> None:
    crc = OnlineConformalCRC(alpha=0.2, gamma=0.1, initial_tau=0.5)
    crc.update("routing", 1.0)
    tau_after_high = crc.predict_threshold("routing")
    assert tau_after_high > 0.5

    crc.update("routing", 0.0)
    tau_after_low = crc.predict_threshold("routing")
    assert tau_after_low < tau_after_high
    assert 0.0 <= tau_after_low <= 1.0


def test_online_conformal_crc_validation_and_regime_receipt() -> None:
    with pytest.raises(TypeError, match="monotone must be a bool"):
        OnlineConformalCRC(monotone="yes")  # type: ignore[arg-type]

    eproc = GRAPAEProcess(alpha=0.1, delta=0.05, lambda_max=0.5, domain="drift")
    assert eproc.compute_predictable_lambda() == 0.0
    for _ in range(10):
        eproc.update(1.0)
    assert eproc.step_count == 10
    assert eproc.log_wealth >= eproc.threshold_log_wealth
    assert eproc.alarm_triggered is True
