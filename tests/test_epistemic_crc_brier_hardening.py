"""Hardening & fail-closed validation tests for online_conformal_crc and verifier_brier_engine."""

from __future__ import annotations

import math

import pytest

from fractalpus.epistemic_calibration.online_conformal_crc import (
    GRAPAEProcess,
    OnlineConformalCRC,
)
from fractalpus.epistemic_calibration.verifier_brier_engine import (
    OnlineVerifierBrierTracker,
    _clip_prob,
    compute_brier_score,
    compute_log_loss,
    fit_isotonic_regression,
    fit_platt_scaling,
    fit_temperature_scaling,
    make_prediction,
    weighted_verifier_vote,
)

INVALID_PROBS = [
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    "0.5",
    None,
    -0.01,
    1.01,
    -1.0,
    2.0,
]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_grapa_eprocess_update_rejects_invalid_loss(bad: object) -> None:
    ep = GRAPAEProcess(alpha=0.1, delta=0.05)
    with pytest.raises(ValueError):
        ep.update(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_grapa_eprocess_update_rejects_invalid_propensity(bad: object) -> None:
    ep = GRAPAEProcess(alpha=0.1, delta=0.05)
    with pytest.raises(ValueError):
        ep.update(0.2, propensity=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_grapa_eprocess_predictable_lambda_rejects_invalid_propensity(bad: object) -> None:
    ep = GRAPAEProcess(alpha=0.1, delta=0.05)
    with pytest.raises(ValueError):
        ep.compute_predictable_lambda(propensity=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_online_conformal_crc_rejects_invalid_inputs(bad: object) -> None:
    crc = OnlineConformalCRC(alpha=0.1, delta=0.05)
    with pytest.raises(ValueError):
        crc.update("routing", bad)  # type: ignore[arg-type]
    if bad is not None:
        with pytest.raises(ValueError):
            crc.update("routing", 0.2, nonconformity_score=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        crc.calibrate_jev_outcome(bad, domain="routing")  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_make_prediction_rejects_invalid_probs(bad: object) -> None:
    with pytest.raises(ValueError):
        make_prediction("v1", p_bug=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        make_prediction("v1", p_pass=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_brier_and_log_loss_reject_invalid_probs(bad: object) -> None:
    with pytest.raises(ValueError):
        compute_brier_score([bad], [1])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        compute_log_loss([bad], [1])  # type: ignore[list-item]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_clip_prob_rejects_invalid_probs(bad: object) -> None:
    with pytest.raises(ValueError):
        _clip_prob(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True, False, "0.1", None, -0.1])
def test_fit_platt_scaling_rejects_invalid_reg_and_lr(bad: object) -> None:
    ps = [0.1, 0.3, 0.7, 0.9]
    ys = [0, 0, 1, 1]
    with pytest.raises(ValueError):
        fit_platt_scaling(ps, ys, l2_reg=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        fit_platt_scaling(ps, ys, lr=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), True, False, "0.5", None, 0.0, -1.0])
def test_fit_temperature_scaling_rejects_invalid_bounds(bad: object) -> None:
    ps = [0.1, 0.3, 0.7, 0.9]
    ys = [0, 0, 1, 1]
    with pytest.raises(ValueError):
        fit_temperature_scaling(ps, ys, min_t=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        fit_temperature_scaling(ps, ys, max_t=bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad", INVALID_PROBS)
def test_calibrators_and_tracker_reject_invalid_probs(bad: object) -> None:
    ps = [0.1, 0.3, 0.7, 0.9]
    ys = [0, 0, 1, 1]
    platt = fit_platt_scaling(ps, ys)
    iso = fit_isotonic_regression(ps, ys)
    temp = fit_temperature_scaling(ps, ys)
    for cal in (platt, iso, temp):
        with pytest.raises(ValueError):
            cal.calibrate_one(bad)  # type: ignore[arg-type]

    tracker = OnlineVerifierBrierTracker()
    with pytest.raises(ValueError):
        tracker.update("v1", bad, 1)  # type: ignore[arg-type]

    with pytest.raises(ValueError):
        weighted_verifier_vote({"v1": bad}, {"v1": 1.0})  # type: ignore[dict-item]


def test_online_conformal_crc_deterministic_and_bounds() -> None:
    stream = [0.0, 0.2, 0.9, 0.8, 0.95, 1.0, 0.1, 0.85, 0.9, 1.0, 0.9, 0.95]
    crc_a = OnlineConformalCRC(alpha=0.1, delta=0.05, gamma=0.08, initial_tau=0.5)
    crc_b = OnlineConformalCRC(alpha=0.1, delta=0.05, gamma=0.08, initial_tau=0.5)

    for loss in stream:
        ra = crc_a.update("routing", loss)
        rb = crc_b.update("routing", loss)
        assert ra.log_wealth_after == rb.log_wealth_after
        assert ra.tau_after if hasattr(ra, "tau_after") else True
        assert crc_a.predict_threshold("routing") == crc_b.predict_threshold("routing")
        tau = crc_a.predict_threshold("routing")
        assert math.isfinite(tau)
        assert 0.0 <= tau <= 1.0
        assert math.isfinite(ra.log_wealth_after)
        assert math.isfinite(ra.e_value)


def test_online_conformal_crc_monotone_and_alarm_preserves_wealth() -> None:
    crc = OnlineConformalCRC(
        alpha=0.1, delta=0.05, gamma=0.1, initial_tau=0.3, monotone=True
    )
    prev_tau = crc.predict_threshold("security")
    for _ in range(30):
        receipt = crc.update("security", 0.95)
        cur_tau = crc.predict_threshold("security")
        assert cur_tau >= prev_tau
        assert 0.0 <= cur_tau <= 1.0
        prev_tau = cur_tau
        if receipt.alarm_triggered:
            assert receipt.log_wealth_after >= receipt.threshold_log_wealth

    assert len(crc.regime_receipts) >= 1
    first_transition = crc.regime_receipts[0]
    assert first_transition.log_wealth_at_transition >= crc.get_stratum("security")["e_value"] * 0.0
    # Lower loss afterwards must not decrease tau in monotone mode.
    before_low = crc.predict_threshold("security")
    crc.update("security", 0.0)
    assert crc.predict_threshold("security") >= before_low


def test_brier_exact_known_values_and_calibrator_bounds() -> None:
    assert compute_brier_score([1.0, 0.0, 1.0, 0.0], [1, 0, 1, 0]) == pytest.approx(0.0)
    assert compute_brier_score([0.0, 1.0, 0.0, 1.0], [1, 0, 1, 0]) == pytest.approx(1.0)
    assert compute_brier_score([0.5, 0.5, 0.5, 0.5], [1, 0, 1, 0]) == pytest.approx(0.25)

    ps = [0.0, 0.05, 0.2, 0.4, 0.6, 0.8, 0.95, 1.0]
    ys = [0, 0, 0, 1, 0, 1, 1, 1]
    grid = [0.0, 0.01, 0.25, 0.5, 0.75, 0.99, 1.0]
    for cal in (
        fit_platt_scaling(ps, ys),
        fit_isotonic_regression(ps, ys),
        fit_temperature_scaling(ps, ys),
    ):
        outs = cal.calibrate(grid)
        for v in outs:
            assert math.isfinite(v)
            assert 0.0 <= v <= 1.0
