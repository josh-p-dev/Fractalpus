"""Behavioral tests for XQ-2 online Brier/ECE calibration drift monitor."""

from __future__ import annotations

import pytest

from fractalpus.epistemic_calibration.drift_monitor import (
    CalibrationDriftMonitor,
    CalibrationDriftReceipt,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    weighted_verifier_vote,
)


def test_insufficient_samples_is_honest() -> None:
    monitor = CalibrationDriftMonitor(min_samples=5, baseline_brier=0.25)
    receipt = monitor.record("v-alpha", 0.95, 0, tier="S1")
    assert isinstance(receipt, CalibrationDriftReceipt)
    assert receipt.sample_count == 1
    assert receipt.brier is None
    assert receipt.ece is None
    assert receipt.overconfidence_bias is None
    assert receipt.brier_delta is None
    assert receipt.drift_detected is False
    assert receipt.overconfident_flag is False
    assert receipt.reason == "insufficient_samples"
    payload = receipt.to_dict()
    assert payload["verifier_id"] == "v-alpha"
    assert payload["tier"] == "S1"
    assert payload["reason"] == "insufficient_samples"


def test_well_calibrated_no_drift() -> None:
    monitor = CalibrationDriftMonitor(
        window_size=20,
        min_samples=10,
        baseline_brier=0.25,
        brier_drift_threshold=0.05,
        ece_drift_threshold=0.15,
        overconfidence_threshold=0.15,
    )
    for i in range(10):
        outcome = 1 if i % 2 == 0 else 0
        prob = 0.95 if outcome == 1 else 0.05
        receipt = monitor.record("v-good", prob, outcome, tier="S2")

    assert receipt.sample_count == 10
    assert receipt.brier is not None and receipt.brier < 0.1
    assert receipt.ece is not None and receipt.ece <= 0.25
    assert receipt.drift_detected is False
    assert receipt.overconfident_flag is False
    assert receipt.reason == "calibrated"


def test_overconfident_s1_drift_detected() -> None:
    monitor = CalibrationDriftMonitor(
        window_size=20,
        min_samples=5,
        baseline_brier=0.20,
        brier_drift_threshold=0.05,
        ece_drift_threshold=0.15,
        overconfidence_threshold=0.15,
        high_conf_threshold=0.85,
        high_conf_miss_limit=2,
    )
    receipt: CalibrationDriftReceipt | None = None
    for _ in range(6):
        receipt = monitor.record("s1-fast", 0.95, 0, tier="S1")

    assert receipt is not None
    assert receipt.drift_detected is True
    assert receipt.overconfident_flag is True
    assert receipt.overconfidence_bias is not None and receipt.overconfidence_bias > 0.8
    assert receipt.brier is not None and receipt.brier > 0.8
    assert "high_confidence_misses" in receipt.reason
    assert "overconfidence_bias_exceeded" in receipt.reason


def test_high_confidence_miss_flagging_on_low_bias() -> None:
    monitor = CalibrationDriftMonitor(
        window_size=10,
        min_samples=5,
        baseline_brier=0.25,
        brier_drift_threshold=0.5,
        ece_drift_threshold=0.9,
        overconfidence_threshold=0.9,
        high_conf_threshold=0.85,
        high_conf_miss_limit=2,
    )
    # 3 confident hits + 2 confident misses
    for _ in range(3):
        monitor.record("s2-deep", 0.9, 1, tier="S2")
    monitor.record("s2-deep", 0.9, 0, tier="S2")
    receipt = monitor.record("s2-deep", 0.9, 0, tier="S2")

    assert receipt.overconfident_flag is True
    assert receipt.drift_detected is True
    assert "high_confidence_misses" in receipt.reason


def test_dynamic_unknown_verifier_and_tier() -> None:
    monitor = CalibrationDriftMonitor(min_samples=2)
    r = monitor.record("custom-oracle-99", 0.7, 1, tier="S7-custom")
    assert r.verifier_id == "custom-oracle-99"
    assert r.tier == "S7-custom"
    summary = monitor.summary()
    assert summary["verifier_count"] == 1
    assert "custom-oracle-99" in summary["latest_receipts"]
    filtered = monitor.get_receipts(verifier_id="custom-oracle-99", tier="S7-custom")
    assert len(filtered) == 1


@pytest.mark.parametrize("bad_prob", [True, False, -0.1, 1.1, float("nan"), float("inf")])
def test_invalid_probability_rejected(bad_prob: object) -> None:
    monitor = CalibrationDriftMonitor()
    with pytest.raises(ValueError):
        monitor.record("v1", bad_prob, 1)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_outcome", [True, False, -1, 2, 0.5, float("nan")])
def test_invalid_outcome_rejected(bad_outcome: object) -> None:
    monitor = CalibrationDriftMonitor()
    with pytest.raises(ValueError):
        monitor.record("v1", 0.5, bad_outcome)  # type: ignore[arg-type]


def test_empty_verifier_or_tier_rejected() -> None:
    monitor = CalibrationDriftMonitor()
    with pytest.raises(ValueError):
        monitor.record("   ", 0.5, 1)
    with pytest.raises(ValueError):
        monitor.record("v1", 0.5, 1, tier="")


def test_weighted_verifier_vote_integration() -> None:
    monitor = CalibrationDriftMonitor(min_samples=3)
    for _ in range(3):
        monitor.record("v1", 0.95, 0, tier="S1")

    res = weighted_verifier_vote(
        {"v1": 0.8, "v2": 0.2},
        {"v1": 0.5, "v2": 0.5},
        drift_monitor=monitor,
    )
    assert "calibration_drift_receipts" in res
    receipts = res["calibration_drift_receipts"]
    assert "v1" in receipts and "v2" in receipts
    assert receipts["v1"]["drift_detected"] is True
    assert receipts["v2"]["reason"] == "insufficient_samples"

    # Backwards compatible when drift_monitor is omitted
    res_plain = weighted_verifier_vote({"v1": 0.8}, {"v1": 1.0})
    assert "calibration_drift_receipts" not in res_plain
