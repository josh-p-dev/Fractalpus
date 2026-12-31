"""Comprehensive behavioral tests for Conformal PID v2 and e-BH wave FDR."""

from __future__ import annotations

import math

import pytest

from fractalpus.calibration.conformal_pid_v2 import (
    ConformalGateV2,
    ConformalPIDController,
    PIDTierConfig,
)
from fractalpus.calibration.ebh_wave_fdr import (
    BettingMartingaleEProcess,
    EBHWaveFDRSelector,
    ebh_fdr_select,
    merge_dependent_e_values,
)
from fractalpus.conformal_gate import FAIL_CLOSED_JEV_STATUSES


class TestPIDTierConfigValidation:
    """Bounds and type validation for PIDTierConfig."""

    def test_defaults_valid_and_round_trip(self) -> None:
        cfg = PIDTierConfig()
        assert PIDTierConfig.from_dict(cfg.to_dict()) == cfg

    @pytest.mark.parametrize("bad_alpha", [0.0, 1.0, -0.1, 1.5, math.nan, math.inf, -math.inf, True, False, "0.1"])
    def test_invalid_alpha_target_rejected(self, bad_alpha: object) -> None:
        with pytest.raises(ValueError, match="alpha_target"):
            PIDTierConfig(alpha_target=bad_alpha)  # type: ignore[arg-type]

    @pytest.mark.parametrize("field", ["eta", "k_i", "k_d", "r_i_scale", "hold_band_ratio", "min_band", "mad_scale"])
    @pytest.mark.parametrize("bad_val", [-0.01, math.nan, math.inf, -math.inf, True, False])
    def test_nonneg_float_fields_rejected(self, field: str, bad_val: object) -> None:
        with pytest.raises(ValueError, match=field):
            PIDTierConfig(**{field: bad_val})  # type: ignore[arg-type]

    @pytest.mark.parametrize("field", ["c_sat", "integral_limit", "max_loss"])
    @pytest.mark.parametrize("bad_val", [0.0, -1.0, math.nan, math.inf, True, False])
    def test_positive_float_fields_rejected(self, field: str, bad_val: object) -> None:
        with pytest.raises(ValueError, match=field):
            PIDTierConfig(**{field: bad_val})  # type: ignore[arg-type]

    def test_q_bounds_and_init_validation(self) -> None:
        with pytest.raises(ValueError, match="q_min < q_max"):
            PIDTierConfig(q_min=0.5, q_max=0.5)
        with pytest.raises(ValueError, match="q_min < q_max"):
            PIDTierConfig(q_min=0.8, q_max=0.2)
        with pytest.raises(ValueError, match="q_init"):
            PIDTierConfig(q_min=0.2, q_max=0.8, q_init=0.1)
        with pytest.raises(ValueError, match="q_init"):
            PIDTierConfig(q_min=0.2, q_max=0.8, q_init=0.9)
        with pytest.raises(ValueError, match="q_min"):
            PIDTierConfig(q_min=math.nan)
        with pytest.raises(ValueError, match="q_max"):
            PIDTierConfig(q_max=math.inf)

    @pytest.mark.parametrize("field", ["window_size", "n_min"])
    @pytest.mark.parametrize("bad_val", [0, -5, True, False, 1.5, "10"])
    def test_positive_int_fields_rejected(self, field: str, bad_val: object) -> None:
        with pytest.raises(ValueError, match=field):
            PIDTierConfig(**{field: bad_val})  # type: ignore[arg-type]


class TestConformalPIDController:
    """Step updates, anti-windup, 3-outcome gating, CRC, and serialization."""

    def test_gate_v2_is_subclass(self) -> None:
        gate = ConformalGateV2(risk_tiers=("low", "gh_ui"))
        assert isinstance(gate, ConformalPIDController)

    def test_update_determinism_and_anti_windup_saturation(self) -> None:
        cfg = PIDTierConfig(
            alpha_target=0.1,
            eta=0.5,
            k_i=0.05,
            k_d=0.0,
            q_init=0.9,
            q_min=0.0,
            q_max=1.0,
            integral_limit=2.0,
            n_min=1,
        )
        ctrl = ConformalPIDController(default_config=cfg, risk_tiers=("low",))
        r1 = ctrl.update("low", 0.99, is_error=True)
        assert r1.q_after == pytest.approx(1.0)
        assert r1.err_t == 1.0

        # Already saturated at q_max with positive error diff -> anti-windup freezes integral
        r2 = ctrl.update("low", 0.99, is_error=True)
        assert r2.anti_windup_active is True
        assert r2.integral_err == pytest.approx(r1.integral_err)
        assert r2.q_after == pytest.approx(1.0)

        # Lower saturation anti-windup
        cfg_low = PIDTierConfig(
            alpha_target=0.5,
            eta=0.8,
            k_i=0.05,
            k_d=0.0,
            q_init=0.1,
            q_min=0.0,
            q_max=1.0,
            n_min=1,
        )
        ctrl_low = ConformalPIDController(default_config=cfg_low, risk_tiers=("low",))
        rl1 = ctrl_low.update("low", 0.01, is_error=False)
        assert rl1.q_after == pytest.approx(0.0)
        rl2 = ctrl_low.update("low", 0.01, is_error=False)
        assert rl2.anti_windup_active is True
        assert rl2.integral_err == pytest.approx(rl1.integral_err)
        assert rl2.q_after == pytest.approx(0.0)

    def test_update_rejects_bad_inputs(self) -> None:
        ctrl = ConformalPIDController(risk_tiers=("low",))
        for bad in (math.nan, math.inf, True, "0.5"):
            with pytest.raises(ValueError, match="nonconformity_score"):
                ctrl.update("low", bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="loss"):
            ctrl.update("low", 0.2, loss=1.5)
        with pytest.raises(ValueError, match="loss"):
            ctrl.update("low", 0.2, loss=-0.1)
        with pytest.raises(ValueError, match="is_error"):
            ctrl.update("low", 0.2, is_error=1)  # type: ignore[arg-type]

    def test_evaluate_three_outcomes_and_fail_closed(self) -> None:
        cfg = PIDTierConfig(q_init=0.6, hold_band_ratio=0.2, min_band=0.05, n_min=3)
        ctrl = ConformalPIDController(default_config=cfg, risk_tiers=("low", "gh_ui"))

        # Cold-start: low tier holds, high-risk tier escalates
        assert ctrl.evaluate("low", 0.1).action == "hold"
        assert ctrl.evaluate("low", 0.1).reason == "cold_start"
        assert ctrl.evaluate("gh_ui", 0.1).action == "escalate"
        assert ctrl.evaluate("gh_ui", 0.1).reason == "cold_start_high_risk"

        # Warm up low tier
        for _ in range(4):
            ctrl.update("low", 0.4, is_error=False)

        q = ctrl.quantile_for("low")
        d_act = ctrl.evaluate("low", 0.0)
        assert d_act.action == "act"
        d_hold = ctrl.evaluate("low", q)
        assert d_hold.action == "hold"
        d_esc = ctrl.evaluate("low", q + 0.05)
        assert d_esc.action == "escalate"
        assert d_esc.should_escalate is True

        # Fail-closed on invalid score, negative/NaN ambiguity, bad jev_status
        assert ctrl.evaluate("low", math.nan).action == "escalate"
        assert ctrl.evaluate("low", math.inf).action == "escalate"
        assert ctrl.evaluate("low", 0.1, ambiguity=-0.1).action == "escalate"
        assert ctrl.evaluate("low", 0.1, ambiguity=math.nan).action == "escalate"
        bad_jev = next(iter(FAIL_CLOSED_JEV_STATUSES))
        assert ctrl.evaluate("low", 0.1, jev_status=bad_jev).action == "escalate"

    def test_crc_empirical_risk_and_threshold(self) -> None:
        cfg = PIDTierConfig(alpha_target=0.2, q_init=0.5, max_loss=1.0, n_min=5)
        ctrl = ConformalPIDController(default_config=cfg, risk_tiers=("low",))
        assert ctrl.crc_empirical_risk("low") is None
        assert ctrl.crc_threshold_for("low") is None

        for s in (0.1, 0.2, 0.3, 0.4, 0.5):
            ctrl.update("low", s, is_error=False)

        risk_at_max = ctrl.crc_empirical_risk("low", threshold=1.0)
        assert risk_at_max is not None
        assert risk_at_max == pytest.approx(1.0 / 6.0)
        thr = ctrl.crc_threshold_for("low")
        assert thr is not None
        assert 0.5 <= thr <= 1.0

        with pytest.raises(ValueError, match="threshold"):
            ctrl.crc_empirical_risk("low", threshold=math.nan)

    def test_to_dict_from_dict_round_trip_and_tamper_rejection(self) -> None:
        cfg = PIDTierConfig(n_min=2)
        ctrl = ConformalPIDController(default_config=cfg, risk_tiers=("low", "gh_ui"))
        ctrl.update("low", 0.3, is_error=False)
        ctrl.update("low", 0.7, is_error=True)

        blob = ctrl.to_dict()
        restored = ConformalPIDController.from_dict(blob)
        assert restored.quantile_for("low") == pytest.approx(ctrl.quantile_for("low"))
        assert restored.summary("low") == ctrl.summary("low")

        # Tampered q out of bounds
        bad = ctrl.to_dict()
        bad["tiers"]["low"]["q"] = 999.0
        with pytest.raises(ValueError, match="must be in"):
            ConformalPIDController.from_dict(bad)

        # Tampered integral_err
        bad = ctrl.to_dict()
        bad["tiers"]["low"]["integral_err"] = 999.0
        with pytest.raises(ValueError, match="integral_err"):
            ConformalPIDController.from_dict(bad)

        # Tampered prev_err
        bad = ctrl.to_dict()
        bad["tiers"]["low"]["prev_err"] = 2.0
        with pytest.raises(ValueError, match="prev_err"):
            ConformalPIDController.from_dict(bad)

        # Tampered step_count=0 with nonzero history
        bad = ctrl.to_dict()
        bad["tiers"]["low"]["step_count"] = 0
        with pytest.raises(ValueError, match="history length"):
            ConformalPIDController.from_dict(bad)

        # Tampered history loss out of bounds
        bad = ctrl.to_dict()
        bad["tiers"]["low"]["history"][0][1] = -0.5
        with pytest.raises(ValueError, match="history"):
            ConformalPIDController.from_dict(bad)

        # Non-mapping root
        with pytest.raises(ValueError, match="mapping"):
            ConformalPIDController.from_dict("not-a-dict")  # type: ignore[arg-type]


class TestBettingMartingaleEProcess:
    """One-sided, two-sided, IEEE-754 cap safety, and tamper rejection."""

    def test_one_sided_and_two_sided_updates(self) -> None:
        proc1 = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05, two_sided=False)
        for _ in range(30):
            proc1.update(0.95)
        assert proc1.e_value > 1.0
        assert proc1.rejected is True
        assert proc1.step_count == 30

        proc2 = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05, two_sided=True)
        for _ in range(30):
            proc2.update(0.05)
        assert proc2.e_value > 1.0
        assert proc2.rejected is True

    def test_extreme_observations_stay_positive_and_finite(self) -> None:
        proc = BettingMartingaleEProcess(mu_0=0.5, max_bet_fraction=0.999999)
        for _ in range(20):
            ev = proc.update(1.0)
            assert math.isfinite(ev) and ev > 0.0
        ev_drop = proc.update(0.0)
        assert math.isfinite(ev_drop) and ev_drop > 0.0

    @pytest.mark.parametrize("bad_x", [-0.01, 1.01, math.nan, math.inf, True, False])
    def test_invalid_obs_rejected(self, bad_x: object) -> None:
        proc = BettingMartingaleEProcess()
        with pytest.raises(ValueError, match="x"):
            proc.update(bad_x)  # type: ignore[arg-type]

    def test_from_dict_round_trip_and_tamper_rejection(self) -> None:
        proc = BettingMartingaleEProcess(mu_0=0.4, alpha=0.05, two_sided=True)
        proc.update_many([0.8, 0.9, 0.7, 0.85])
        restored = BettingMartingaleEProcess.from_dict(proc.to_dict())
        assert restored.e_value == pytest.approx(proc.e_value)
        assert restored.step_count == proc.step_count
        assert restored.two_sided is True

        # Tampered log_e_value inconsistent with components
        bad = proc.to_dict()
        bad["log_e_value"] = bad["log_e_value"] + 5.0
        bad["max_log_e_value"] = bad["log_e_value"] + 1.0
        with pytest.raises(ValueError, match="inconsistent"):
            BettingMartingaleEProcess.from_dict(bad)

        # Tampered a_upper < 1.0
        bad = proc.to_dict()
        bad["a_upper"] = 0.5
        with pytest.raises(ValueError, match="a_upper"):
            BettingMartingaleEProcess.from_dict(bad)

        # Tampered step_count=0 with nonzero state
        bad = proc.to_dict()
        bad["step_count"] = 0
        with pytest.raises(ValueError, match="step_count=0"):
            BettingMartingaleEProcess.from_dict(bad)

        # Tampered max_log_e_value < log_e_value
        bad = proc.to_dict()
        bad["max_log_e_value"] = bad["log_e_value"] - 1.0
        with pytest.raises(ValueError, match="max_log_e_value"):
            BettingMartingaleEProcess.from_dict(bad)


class TestMergeAndEBHSelection:
    """Dependent e-value merging and exact Fraction-based e-BH FDR selection."""

    def test_merge_dependent_e_values(self) -> None:
        assert merge_dependent_e_values([0.0, 0.0, 0.0]) == 0.0
        assert merge_dependent_e_values([2.0, 4.0, 6.0]) == pytest.approx(4.0)
        assert merge_dependent_e_values([0.0, 10.0], weights=[0.25, 0.75]) == pytest.approx(7.5)

        with pytest.raises(ValueError, match="non-empty"):
            merge_dependent_e_values([])
        with pytest.raises(ValueError, match="sum to 1.0"):
            merge_dependent_e_values([1.0, 2.0], weights=[0.5, 0.6])
        with pytest.raises(ValueError, match="weights length"):
            merge_dependent_e_values([1.0, 2.0], weights=[1.0])
        with pytest.raises(ValueError, match="e_values"):
            merge_dependent_e_values([1.0, math.nan])
        with pytest.raises(ValueError, match="e_values"):
            merge_dependent_e_values([1.0, -0.5])
        with pytest.raises(ValueError, match="e_values"):
            merge_dependent_e_values([True, 1.0])  # type: ignore[list-item]

    def test_ebh_exact_cutoff_and_tie_breaking(self) -> None:
        # K=4, alpha=0.5 -> threshold at k=2 is 4 / (0.5 * 2) = 4.0
        res = ebh_fdr_select(
            [("b", 4.0), ("a", 4.0), ("c", 1.0), ("d", 0.5)],
            alpha=0.5,
        )
        assert res.k_star == 2
        assert res.selected_ids == ("a", "b")
        assert res.rejected_ids == ("c", "d")
        assert res.threshold == pytest.approx(4.0)

    def test_ebh_rejects_bad_candidates_and_duplicates(self) -> None:
        with pytest.raises(ValueError, match="duplicate"):
            ebh_fdr_select([("x", 2.0), ("x", 3.0)])
        with pytest.raises(ValueError, match="e_value"):
            ebh_fdr_select({"x": math.inf})
        with pytest.raises(ValueError, match="e_value"):
            ebh_fdr_select({"x": -1.0})
        with pytest.raises(ValueError, match="e_value"):
            ebh_fdr_select({"x": True})  # type: ignore[dict-item]
        with pytest.raises(ValueError, match="alpha"):
            ebh_fdr_select({"x": 2.0}, alpha=1.0)

    def test_selector_from_processes_and_merge_and_select(self) -> None:
        sel = EBHWaveFDRSelector(alpha=0.1)
        p_strong = BettingMartingaleEProcess(mu_0=0.5)
        p_strong.update_many([0.95] * 25)
        p_weak = BettingMartingaleEProcess(mu_0=0.5)
        p_weak.update_many([0.45] * 25)

        res1 = sel.select_from_processes({"strong": p_strong, "weak": p_weak})
        assert "strong" in res1.selected_ids
        assert "weak" in res1.rejected_ids

        res2 = sel.merge_and_select(
            {"cand_a": [30.0, 40.0], "cand_b": [0.1, 0.2]},
            weights={"cand_a": [0.5, 0.5], "cand_b": [0.5, 0.5]},
        )
        assert res2.selected_ids == ("cand_a",)
        assert len(sel.history) == 2
        sel.reset()
        assert sel.history == []
