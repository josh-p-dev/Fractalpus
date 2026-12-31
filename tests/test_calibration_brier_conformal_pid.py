"""Behavioral tests for Brier Tracker & Conformal PID v2 numerical bounds hardening."""

from __future__ import annotations

import math

import pytest

from fractalpus.calibration.brier_tracker import (
    CalibrationOutcome,
    TemperatureCalibrator,
    _compute_colmad_weight,
    aggregate_colmad_verdict,
    evaluate_persona,
)
from fractalpus.calibration.conformal_pid_v2 import (
    ConformalPIDController,
    PIDTierConfig,
)

_TS = "2026-12-31T00:00:00Z"


class TestBrierTrackerBounds:
    @pytest.mark.parametrize(
        "bad_prob",
        [float("nan"), float("inf"), float("-inf"), -1e-9, 1.0 + 1e-9, -1.0, 2.0, True, "0.5"],
    )
    def test_calibration_outcome_rejects_invalid_probability(self, bad_prob: object) -> None:
        with pytest.raises(ValueError):
            CalibrationOutcome(
                persona="verifier_a",
                predicted_prob=bad_prob,  # type: ignore[arg-type]
                actual_defect=True,
                verdict="block",
                timestamp_utc=_TS,
            )

    @pytest.mark.parametrize("bad_prior", [float("nan"), float("inf"), float("-inf"), -0.1, True])
    def test_evaluate_persona_rejects_nonfinite_or_negative_prior_strength(
        self, bad_prior: object
    ) -> None:
        outcome = CalibrationOutcome("p1", 0.8, True, "block", _TS)
        with pytest.raises(ValueError):
            evaluate_persona("p1", [outcome], prior_strength=bad_prior)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_metric", [float("nan"), float("inf"), float("-inf"), True])
    def test_compute_colmad_weight_rejects_nonfinite_metrics(self, bad_metric: object) -> None:
        with pytest.raises(ValueError):
            _compute_colmad_weight(
                sample_count=10,
                brier=bad_metric,  # type: ignore[arg-type]
                ece=0.05,
                f1=0.8,
                has_positive_activity=True,
                prior_strength=5.0,
            )
        with pytest.raises(ValueError):
            _compute_colmad_weight(
                sample_count=10,
                brier=0.1,
                ece=bad_metric,  # type: ignore[arg-type]
                f1=0.8,
                has_positive_activity=True,
                prior_strength=5.0,
            )
        with pytest.raises(ValueError):
            _compute_colmad_weight(
                sample_count=10,
                brier=0.1,
                ece=0.05,
                f1=bad_metric,  # type: ignore[arg-type]
                has_positive_activity=True,
                prior_strength=5.0,
            )

    @pytest.mark.parametrize("bad_weight", [float("nan"), float("inf"), float("-inf"), True])
    def test_aggregate_colmad_verdict_rejects_nonfinite_weight(self, bad_weight: object) -> None:
        with pytest.raises(ValueError):
            aggregate_colmad_verdict(
                {"p1": 0.7},
                {"p1": bad_weight},  # type: ignore[dict-item]
            )

    def test_temperature_calibrator_handles_boundary_probs_deterministically(self) -> None:
        probs = [0.0, 0.0, 0.1, 0.9, 1.0, 1.0]
        labels = [0, 0, 0, 1, 1, 1]
        c1 = TemperatureCalibrator().fit(probs, labels)
        c2 = TemperatureCalibrator().fit(probs, labels)
        assert c1.temperature == c2.temperature
        assert c1.bias == c2.bias
        out = c1.calibrate([0.0, 0.5, 1.0])
        assert all(math.isfinite(p) and 0.0 <= p <= 1.0 for p in out)

        with pytest.raises(ValueError):
            c1.calibrate_one(float("nan"))
        with pytest.raises(ValueError):
            c1.calibrate_one(1.01)


class TestConformalPIDV2Bounds:
    @pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), float("-inf"), True])
    def test_update_rejects_nonfinite_score(self, bad_score: object) -> None:
        ctrl = ConformalPIDController()
        tier = ctrl.risk_tiers[0]
        with pytest.raises(ValueError):
            ctrl.update(tier, bad_score)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_loss", [float("nan"), float("inf"), -0.01, 1.01, True])
    def test_update_rejects_out_of_bounds_loss(self, bad_loss: object) -> None:
        ctrl = ConformalPIDController()
        tier = ctrl.risk_tiers[0]
        with pytest.raises(ValueError):
            ctrl.update(tier, 0.3, loss=bad_loss)  # type: ignore[arg-type]

    def test_update_fails_closed_on_quantile_overflow(self) -> None:
        cfg = PIDTierConfig(eta=1e308, k_i=0.0, k_d=0.0, q_init=0.5, q_min=0.0, q_max=1.0)
        ctrl = ConformalPIDController(default_config=cfg)
        tier = ctrl.risk_tiers[0]
        # err_t = 1.0, err_diff = 0.9 -> 0.9 * 1e308 is finite, use larger via q_min/q_max=inf impossible
        # Directly simulate corrupted huge q_before so q_before + p_term overflows to Inf.
        ctrl._get_tier(tier).q = 1e308
        with pytest.raises(ValueError, match="non-finite"):
            ctrl.update(tier, 1e308, is_error=True)

    @pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), float("-inf")])
    def test_evaluate_fails_closed_to_escalate_on_nonfinite_score(self, bad_score: float) -> None:
        ctrl = ConformalPIDController()
        tier = ctrl.risk_tiers[0]
        dec = ctrl.evaluate(tier, bad_score)
        assert dec.action == "escalate"
        assert dec.reason == "invalid_score"

    def test_evaluate_fails_closed_to_escalate_on_invalid_ambiguity(self) -> None:
        ctrl = ConformalPIDController()
        tier = ctrl.risk_tiers[0]
        for amb in (float("nan"), float("inf"), -0.1):
            dec = ctrl.evaluate(tier, 0.2, ambiguity=amb)
            assert dec.action == "escalate"
            assert dec.reason == "invalid_ambiguity"

    def test_deterministic_pid_updates_and_saturation_bounds(self) -> None:
        cfg = PIDTierConfig(
            alpha_target=0.1,
            eta=0.05,
            k_i=0.01,
            k_d=0.02,
            integral_limit=0.5,
            q_init=0.5,
            q_min=0.1,
            q_max=0.9,
        )
        c1 = ConformalPIDController(default_config=cfg)
        c2 = ConformalPIDController(default_config=cfg)
        tier = c1.risk_tiers[0]
        scores = [0.2, 0.8, 0.95, 0.1, 0.6, 0.85, 0.9, 0.99, 0.05, 0.7]
        for s in scores:
            r1 = c1.update(tier, s)
            r2 = c2.update(tier, s)
            assert r1.q_after == r2.q_after
            assert r1.integral_err == r2.integral_err
            assert cfg.q_min <= r1.q_after <= cfg.q_max
            assert -cfg.integral_limit <= r1.integral_err <= cfg.integral_limit
            assert math.isfinite(r1.q_after)

        assert c1.crc_empirical_risk(tier) == c2.crc_empirical_risk(tier)
        with pytest.raises(ValueError):
            c1.crc_empirical_risk(tier, threshold=float("nan"))
