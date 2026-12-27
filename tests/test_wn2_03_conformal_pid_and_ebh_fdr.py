"""Tests for WN2-03: Conformal PID v2, bounded-loss CRC, ONS e-process, and e-BH FDR."""

from __future__ import annotations

import json
import math
import random
import statistics
from pathlib import Path

import pytest

from fractalpus.calibration import (
    BettingMartingaleEProcess,
    ConformalGateV2,
    ConformalPIDController,
    EBHSelectionResult,
    EBHWaveFDRSelector,
    PIDDecision,
    PIDTierConfig,
    PIDUpdateReceipt,
    ebh_fdr_select,
    merge_dependent_e_values,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    evaluate_decision_effect_gates,
)


def _simulate_step_shift(
    cfg: PIDTierConfig,
    *,
    seed: int,
    t_pre: int = 100,
    t_shift: int = 200,
    shift: float = 0.35,
) -> tuple[int, float, float, float]:
    rng = random.Random(seed)
    ctrl = ConformalPIDController(default_config=cfg)
    qs: list[float] = []
    errs: list[float] = []
    for t in range(t_pre + t_shift):
        score = max(
            0.0, min(1.0, rng.gauss(0.25, 0.05) + (shift if t >= t_pre else 0.0))
        )
        receipt = ctrl.update("unit_fix", score)
        qs.append(receipt.q_after)
        errs.append(receipt.err_t)
    target_q = 0.25 + shift + 1.28155 * 0.05
    rec_step = next(
        (
            i - t_pre + 1
            for i in range(t_pre, t_pre + t_shift)
            if qs[i] >= target_q - 0.03
        ),
        t_shift,
    )
    post = qs[t_pre + 15 :]
    overshoot_var = statistics.pvariance([q - target_q for q in post])
    emp_err = sum(errs) / len(errs)
    post_err = sum(errs[t_pre:]) / t_shift
    return rec_step, overshoot_var, emp_err, post_err


class TestConformalPIDV2:
    def test_step_shift_recovery_and_overshoot_variance_vs_aci(self) -> None:
        pid_cfg = PIDTierConfig(q_init=0.35)
        # Same-eta first-order ACI baseline (equal proportional gain, no I/D terms).
        same_eta_aci_cfg = PIDTierConfig(q_init=0.35, eta=pid_cfg.eta, k_i=0.0, k_d=0.0)
        # Fast/aggressive ACI baseline (2x eta, tuned for rapid step-shift recovery).
        fast_aci_cfg = PIDTierConfig(q_init=0.35, eta=0.08, k_i=0.0, k_d=0.0)

        pid_results = [_simulate_step_shift(pid_cfg, seed=s) for s in range(25)]
        same_eta_results = [
            _simulate_step_shift(same_eta_aci_cfg, seed=s) for s in range(25)
        ]
        fast_aci_results = [
            _simulate_step_shift(fast_aci_cfg, seed=s) for s in range(25)
        ]

        pid_mean_rec = statistics.mean(r[0] for r in pid_results)
        pid_mean_var = statistics.mean(r[1] for r in pid_results)
        pid_mean_err = statistics.mean(r[2] for r in pid_results)
        pid_post_err = statistics.mean(r[3] for r in pid_results)

        same_eta_rec = statistics.mean(r[0] for r in same_eta_results)
        same_eta_post_err = statistics.mean(r[3] for r in same_eta_results)

        fast_aci_var = statistics.mean(r[1] for r in fast_aci_results)
        fast_aci_err = statistics.mean(r[2] for r in fast_aci_results)

        # At equal eta, PID genuinely recovers faster and tracks post-shift risk
        # much tighter than same-eta ACI (which has comparable variance only because
        # it lags below target with steady error bias).
        assert pid_mean_rec <= 15.0
        assert pid_mean_rec < same_eta_rec
        assert abs(pid_post_err - pid_cfg.alpha_target) < abs(
            same_eta_post_err - pid_cfg.alpha_target
        )

        # Against fast/aggressive ACI (eta=0.08), PID achieves >=40% lower post-shift
        # overshoot variance while maintaining tighter overall empirical error tracking.
        assert abs(pid_mean_err - pid_cfg.alpha_target) <= 0.02
        assert abs(pid_mean_err - pid_cfg.alpha_target) <= abs(
            fast_aci_err - pid_cfg.alpha_target
        )
        variance_reduction = (fast_aci_var - pid_mean_var) / fast_aci_var
        assert variance_reduction >= 0.40, (
            f"expected >=40% lower overshoot variance vs fast ACI (eta=0.08), "
            f"got {variance_reduction:.2%}"
        )

    def test_gradual_drift_tracks_target_alpha(self) -> None:
        rng = random.Random(77)
        cfg = PIDTierConfig(alpha_target=0.10, q_init=0.30)
        ctrl = ConformalPIDController(default_config=cfg)
        n_steps = 400
        for t in range(n_steps):
            drift = 0.45 * (t / n_steps)
            score = max(0.0, min(1.0, rng.gauss(0.20 + drift, 0.05)))
            ctrl.update("unit_fix", score)
        summary = ctrl.summary("unit_fix")
        assert abs(summary["empirical_err"] - cfg.alpha_target) <= 0.03
        assert summary["quantile"] > 0.55

    def test_first_step_derivative_is_zero_and_anti_windup_engages(self) -> None:
        cfg = PIDTierConfig(q_init=0.95, q_min=0.0, q_max=1.0, integral_limit=1.0)
        ctrl = ConformalPIDController(default_config=cfg)
        r0 = ctrl.update("docs_lint", 0.99, is_error=True)
        assert isinstance(r0, PIDUpdateReceipt)
        assert r0.d_term == 0.0

        # Push q to q_max and confirm anti-windup prevents unbounded integral growth.
        last = r0
        for _ in range(40):
            last = ctrl.update("docs_lint", 0.99, is_error=True)
        assert last.q_after == pytest.approx(1.0)
        assert abs(last.integral_err) <= cfg.integral_limit + 1e-12
        assert last.anti_windup_active is True

    def test_three_outcome_act_hold_escalate_and_fail_closed(self) -> None:
        cfg = PIDTierConfig(
            alpha_target=0.10, q_init=0.65, n_min=5, hold_band_ratio=0.15, min_band=0.05
        )
        ctrl = ConformalGateV2(default_config=cfg)

        # Cold start: high-risk escalates, lower-risk holds.
        cs_high = ctrl.evaluate("core_bus_hooks_security", 0.1)
        cs_low = ctrl.evaluate("docs_lint", 0.1)
        assert isinstance(cs_high, PIDDecision)
        assert cs_high.action == "escalate"
        assert cs_high.reason == "cold_start_high_risk"
        assert cs_low.action == "hold"
        assert cs_low.reason == "cold_start"

        # Warm up past n_min with scores near 0.25..0.60 so q shifts away from 0.5.
        for s in (0.20, 0.25, 0.30, 0.35, 0.40, 0.45):
            ctrl.update("unit_fix", s, is_error=False)
        q_now = ctrl.quantile_for("unit_fix")
        assert abs(q_now - 0.5) > 1e-3

        act_dec = ctrl.evaluate("unit_fix", 0.05)
        assert act_dec.action == "act"
        assert act_dec.should_escalate is False

        hold_score = 0.5 * (act_dec.act_threshold + act_dec.escalate_threshold)
        hold_dec = ctrl.evaluate("unit_fix", hold_score)
        assert hold_dec.action == "hold"

        esc_dec = ctrl.evaluate("unit_fix", act_dec.escalate_threshold + 0.05)
        assert esc_dec.action == "escalate"
        assert esc_dec.should_escalate is True

        # Fail-closed conditions.
        assert ctrl.evaluate("unit_fix", 0.05, jev_status="error").action == "escalate"
        assert (
            ctrl.evaluate("unit_fix", 0.05, jev_status="unavailable").action
            == "escalate"
        )
        assert ctrl.evaluate("unit_fix", math.nan).action == "escalate"
        assert ctrl.evaluate("unit_fix", True).action == "escalate"  # type: ignore[arg-type]
        assert ctrl.evaluate("unit_fix", 0.05, ambiguity=-0.1).action == "escalate"

    def test_bounded_loss_crc_and_validation(self) -> None:
        cfg = PIDTierConfig(alpha_target=0.20, max_loss=2.0, n_min=5)
        ctrl = ConformalPIDController(default_config=cfg)
        assert ctrl.crc_empirical_risk("unit_fix") is None
        assert ctrl.crc_threshold_for("unit_fix") is None

        for score, loss in (
            (0.1, 0.2),
            (0.2, 0.4),
            (0.3, 0.5),
            (0.4, 1.0),
            (0.5, 1.5),
            (0.8, 2.0),
        ):
            ctrl.update("unit_fix", score, loss=loss)

        crc_q = ctrl.crc_threshold_for("unit_fix")
        assert crc_q is not None
        risk_at_crc_q = ctrl.crc_empirical_risk("unit_fix", threshold=crc_q)
        assert risk_at_crc_q is not None
        assert risk_at_crc_q <= cfg.alpha_target + 1e-12

        # Reject invalid losses and numeric args.
        for bad_loss in (-0.1, 2.1, math.nan, math.inf, True):
            with pytest.raises(ValueError):
                ctrl.update("unit_fix", 0.2, loss=bad_loss)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            PIDTierConfig(alpha_target=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            PIDTierConfig(q_min=0.8, q_max=0.2)
        with pytest.raises(ValueError):
            ConformalPIDController(consumer_id="calibration.conformal_pid_v2")

    def test_serialization_roundtrip_reset_and_summary(self) -> None:
        ctrl = ConformalPIDController()
        for i in range(12):
            ctrl.update("unit_fix", 0.05 * i, is_error=(i % 4 == 0))
        payload = ctrl.to_dict()
        restored = ConformalPIDController.from_dict(payload)
        assert restored.to_dict() == payload
        assert restored.summary("unit_fix") == ctrl.summary("unit_fix")

        ctrl.reset("unit_fix")
        assert ctrl.summary("unit_fix")["step_count"] == 0
        assert ctrl.quantile_for("unit_fix") == ctrl.default_config.q_init


class TestBettingMartingaleAndEBH:
    def test_ons_continuous_peeking_null_type_i_error(self) -> None:
        rng = random.Random(2026)
        alpha = 0.05
        trials = 2000
        rejections = 0
        for _ in range(trials):
            proc = BettingMartingaleEProcess(mu_0=0.5, alpha=alpha)
            for _ in range(100):
                e_val = proc.update(rng.random())
                assert e_val > 0.0
                if proc.rejected:
                    rejections += 1
                    break
        emp_type_i = rejections / trials
        assert emp_type_i <= 0.055, f"expected Type-I <= 0.055, got {emp_type_i:.4f}"

    def test_ons_alternative_power_and_two_sided_mode(self) -> None:
        rng = random.Random(99)
        rejections = 0
        for _ in range(200):
            proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
            for _ in range(100):
                x = max(0.0, min(1.0, rng.gauss(0.75, 0.15)))
                proc.update(x)
                if proc.rejected:
                    rejections += 1
                    break
        assert rejections >= 195

        # Two-sided rejects low mean too.
        low_proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05, two_sided=True)
        for _ in range(80):
            low_proc.update(max(0.0, min(1.0, rng.gauss(0.20, 0.10))))
        assert low_proc.rejected is True

    def test_ons_validation_and_roundtrip(self) -> None:
        proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
        for bad_x in (-0.01, 1.01, math.nan, math.inf, True):
            with pytest.raises(ValueError):
                proc.update(bad_x)  # type: ignore[arg-type]

        proc.update_many([0.7, 0.8, 0.6, 0.9])
        data = proc.to_dict()
        restored = BettingMartingaleEProcess.from_dict(data)
        assert restored.to_dict() == data
        assert restored.e_value == pytest.approx(proc.e_value)
        assert restored.current_lambda == pytest.approx(proc.current_lambda)
        proc.reset()
        assert proc.step_count == 0
        assert proc.e_value == pytest.approx(1.0)

    def test_merge_dependent_e_values(self) -> None:
        assert merge_dependent_e_values([2.0, 6.0]) == pytest.approx(4.0)
        assert merge_dependent_e_values(
            [2.0, 10.0], weights=[0.25, 0.75]
        ) == pytest.approx(8.0)

        with pytest.raises(ValueError):
            merge_dependent_e_values([])
        with pytest.raises(ValueError):
            merge_dependent_e_values([-1.0, 2.0])
        with pytest.raises(ValueError):
            merge_dependent_e_values([1.0, 2.0], weights=[0.4, 0.4])
        with pytest.raises(ValueError):
            merge_dependent_e_values([1.0, 2.0], weights=[1.0])
        with pytest.raises(ValueError):
            merge_dependent_e_values([1.0, math.nan])
        with pytest.raises(ValueError):
            merge_dependent_e_values([True, 1.0])  # type: ignore[list-item]

        # Correlated null e-values merged keep E[E] <= 1.0.
        rng = random.Random(314)
        totals = []
        for _ in range(1000):
            u = rng.random()
            # Two valid dependent null e-values with E=1 each.
            e1 = 2.0 * u
            e2 = 2.0 * (1.0 - u)
            totals.append(merge_dependent_e_values([e1, e2], weights=[0.3, 0.7]))
        assert sum(totals) / len(totals) <= 1.05

    def test_ebh_fdr_control_under_dependent_waves(self) -> None:
        rng = random.Random(555)
        alpha = 0.10
        n_waves = 1000
        k_total = 10
        n_null = 7
        fdr_sum = 0.0

        for _ in range(n_waves):
            # Adversarial common-shock null e-values: exact expectation <= 1.0,
            # heavy spike at high value with low probability to genuinely hit e-BH boundary.
            u = rng.random()
            e_map: dict[str, float] = {}
            null_ids: set[str] = set()
            for i in range(k_total):
                cid = f"wave_{i}"
                if i < n_null:
                    null_ids.add(cid)
                    # Discrete valid null e-value: P(E = 25) = 0.04, else 0 -> E[E] = 1.0
                    # Correlated across block via shared shock u.
                    e_map[cid] = 25.0 if (u < 0.04) else 0.0
                else:
                    e_map[cid] = 150.0 + 50.0 * rng.random()
            res = ebh_fdr_select(e_map, alpha=alpha)
            if res.k_star > 0:
                false_disc = sum(1 for cid in res.selected_ids if cid in null_ids)
                fdr_sum += false_disc / res.k_star

        emp_fdr = fdr_sum / n_waves
        assert emp_fdr <= alpha, f"expected empirical FDR <= {alpha}, got {emp_fdr:.4f}"

    def test_ebh_exact_boundary_and_edge_cases(self) -> None:
        # K=4, alpha=0.1 -> rank 1 needs 40.0, rank 2 needs 20.0.
        exact_pass = ebh_fdr_select(
            [("a", 45.0), ("b", 20.0), ("c", 1.0), ("d", 0.5)], alpha=0.1
        )
        assert isinstance(exact_pass, EBHSelectionResult)
        assert exact_pass.k_star == 2
        assert exact_pass.selected_ids == ("a", "b")
        assert exact_pass.threshold == pytest.approx(20.0)

        strict_below = ebh_fdr_select(
            [("a", 45.0), ("b", 20.0 - 1e-12), ("c", 1.0), ("d", 0.5)],
            alpha=0.1,
        )
        assert strict_below.k_star == 1
        assert strict_below.selected_ids == ("a",)

        # Empty, all-null, single candidate.
        assert ebh_fdr_select({}, alpha=0.05).k_star == 0
        assert ebh_fdr_select({"a": 0.5, "b": 1.0}, alpha=0.05).k_star == 0
        assert ebh_fdr_select({"only": 20.0}, alpha=0.05).selected_ids == ("only",)

        with pytest.raises(ValueError):
            ebh_fdr_select([("dup", 1.0), ("dup", 2.0)], alpha=0.05)
        with pytest.raises(ValueError):
            ebh_fdr_select({"neg": -0.1}, alpha=0.05)
        with pytest.raises(ValueError):
            ebh_fdr_select({"a": 1.0}, alpha=1.0)

    def test_selector_from_processes_and_merge_and_select(self) -> None:
        sig = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
        nul = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
        sig.update_many([0.9] * 25)
        nul.update_many([0.45, 0.55] * 12)
        selector = EBHWaveFDRSelector(alpha=0.05)
        res = selector.select_from_processes({"sig": sig, "nul": nul})
        assert "sig" in res.selected_ids
        assert "nul" not in res.selected_ids
        assert len(selector.history) == 1

        merged_res = selector.merge_and_select(
            {"sig": [80.0, 100.0], "nul": [0.2, 0.5]},
            weights={"sig": [0.5, 0.5], "nul": [0.4, 0.6]},
        )
        assert merged_res.selected_ids == ("sig",)
        selector.reset()
        assert selector.history == []


class TestDecisionContractReceipts:
    def test_pid_and_ebh_receipts_pass_four_gates_and_ledger_isolation(
        self, tmp_path: Path
    ) -> None:
        ctrl = ConformalPIDController()
        upd = ctrl.update("unit_fix", 0.9, is_error=True, provenance="live_execution")
        upd_gate = evaluate_decision_effect_gates(upd.to_dict())
        assert upd.decision_contract["schema_version"] == DECISION_CONTRACT_SCHEMA
        assert upd.decision_effect["schema_version"] == DECISION_EFFECT_SCHEMA
        assert all(upd_gate["gates"].values())
        assert upd_gate["downgraded"] is False
        assert upd_gate["effective_state"] == "EFFECTIVE"
        assert upd.decision_effect["behavioral_delta"]["changed"] is True

        # Default ops_dir=None must NOT create a ledger file in cwd.
        repo_ledger = Path.cwd() / ".ops" / "capability_ledger.jsonl"
        existed_before = repo_ledger.exists()
        size_before = repo_ledger.stat().st_size if existed_before else 0

        dec = ctrl.evaluate("unit_fix", 0.99, provenance="live_execution")
        dec_gate = evaluate_decision_effect_gates(dec.to_dict())
        assert all(dec_gate["gates"].values())
        assert dec_gate["effective_state"] == "EFFECTIVE"

        ebh_res = ebh_fdr_select(
            {"w1": 100.0, "w2": 0.5}, alpha=0.05, provenance="live_execution"
        )
        ebh_gate = evaluate_decision_effect_gates(ebh_res.to_dict())
        assert all(ebh_gate["gates"].values())
        assert ebh_gate["downgraded"] is False
        assert ebh_gate["effective_state"] == "EFFECTIVE"

        existed_after = repo_ledger.exists()
        size_after = repo_ledger.stat().st_size if existed_after else 0
        assert existed_after == existed_before
        assert size_after == size_before

        # Explicit ops_dir=tmp_path writes valid ledger records.
        ctrl.update(
            "unit_fix",
            0.85,
            is_error=True,
            provenance="live_execution",
            ops_dir=tmp_path,
        )
        ebh_fdr_select(
            {"w1": 100.0, "w2": 0.5},
            alpha=0.05,
            provenance="live_execution",
            ops_dir=tmp_path,
        )
        ledger_path = tmp_path / "capability_ledger.jsonl"
        assert ledger_path.is_file()
        rows = [
            json.loads(line)
            for line in ledger_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(rows) >= 2
        assert any(
            r["organ_id"] == "calibration.conformal_pid_v2"
            and r["event_type"] == "effective"
            for r in rows
        )
        assert any(
            r["organ_id"] == "calibration.ebh_wave_fdr"
            and r["event_type"] == "effective"
            for r in rows
        )


class TestPass1AstraRegressions:
    def test_p1_1_crc_counterfactual_misses_on_default_indicator_updates(self) -> None:
        # Ten default updates alternating 0.1, 0.4: 5 scores strictly > 0.1.
        ctrl = ConformalPIDController()
        for i in range(10):
            ctrl.update("unit_fix", 0.1 if i % 2 == 0 else 0.4)
        assert ctrl.crc_empirical_risk("unit_fix", threshold=0.1) == pytest.approx(
            6.0 / 11.0
        )

    def test_p1_2_crc_threshold_returns_none_when_uncertified(self) -> None:
        # alpha_target=0.05 with n=10 -> min possible bound 1/11 > 0.05 -> None.
        ctrl_low_alpha = ConformalPIDController(
            default_config=PIDTierConfig(alpha_target=0.05, n_min=10)
        )
        for _ in range(10):
            ctrl_low_alpha.update("unit_fix", 0.2)
        assert ctrl_low_alpha.crc_threshold_for("unit_fix") is None

        # q_max=0.6 with ten scores of 0.8 -> even q_max fails -> None.
        ctrl_capped = ConformalPIDController(
            default_config=PIDTierConfig(
                alpha_target=0.20, q_init=0.5, q_min=0.0, q_max=0.6, n_min=10
            )
        )
        for _ in range(10):
            ctrl_capped.update("unit_fix", 0.8)
        assert ctrl_capped.crc_threshold_for("unit_fix") is None

    def test_p1_3_ons_conditional_mean_null_validity(self) -> None:
        # Adversarial time-varying conditional stream with E[X_t | F_{t-1}] <= mu_0.
        rng = random.Random(4242)
        mu_0 = 0.5
        trials = 1000
        rejections = 0
        for _ in range(trials):
            proc = BettingMartingaleEProcess(mu_0=mu_0, alpha=0.05)
            prev = 0.5
            for _ in range(80):
                # Switch conditional distribution based on previous outcome while
                # keeping conditional mean strictly <= mu_0.
                if prev > 0.5:
                    x = rng.uniform(0.0, 0.9)  # E = 0.45 <= 0.5
                else:
                    x = 1.0 if rng.random() < 0.5 else 0.0  # E = 0.50 <= 0.5
                proc.update(x)
                prev = x
                if proc.rejected:
                    rejections += 1
                    break
        assert rejections / trials <= 0.055

    def test_p1_4_ons_strict_positivity_ieee754_edge_cases(self) -> None:
        extreme_frac = math.nextafter(1.0, 0.0)
        for two_sided in (False, True):
            up = BettingMartingaleEProcess(
                mu_0=0.75,
                alpha=0.05,
                max_bet_fraction=extreme_frac,
                two_sided=two_sided,
            )
            for x in (1.0, 1.0, 1.0, 0.0):
                e = up.update(x)
                assert e > 0.0 and math.isfinite(e)

            lo = BettingMartingaleEProcess(
                mu_0=0.25,
                alpha=0.05,
                max_bet_fraction=extreme_frac,
                two_sided=two_sided,
            )
            for x in (0.0, 0.0, 0.0, 1.0):
                e = lo.update(x)
                assert e > 0.0 and math.isfinite(e)

    def test_p1_5_ebh_exact_rational_boundary(self) -> None:
        below = math.nextafter(20.0, 0.0)
        res_below = ebh_fdr_select({"a": below, "b": below, "c": below}, alpha=0.05)
        assert res_below.k_star == 0

        # K=145, alpha=0.01, k=29 -> K / (alpha * k) = 145 / 0.29 = 500 exactly.
        cands = {f"s{i}": 500.0 for i in range(29)}
        cands.update({f"z{i}": 0.0 for i in range(116)})
        res_exact = ebh_fdr_select(cands, alpha=0.01)
        assert res_exact.k_star == 29

    def test_p1_6_merge_dependent_e_values_normalization_and_overflow(self) -> None:
        # Weight slightly above 1.0 within tol must be normalized so no inflation.
        merged = merge_dependent_e_values([19.99999999], [1.0000000006])
        assert merged <= 19.99999999

        # Large finite values must not overflow to inf.
        big = merge_dependent_e_values([1e308, 1e308])
        assert math.isfinite(big) and big == pytest.approx(1e308)

    def test_p1_7_receipt_effectiveness_no_fake_credit(self) -> None:
        # e-BH keeping all candidates: changed=False -> INVOKED.
        keep_all = ebh_fdr_select({"a": 100.0, "b": 100.0}, alpha=0.05)
        assert keep_all.k_star == 2
        assert keep_all.decision_effect["behavioral_delta"]["changed"] is False
        assert keep_all.decision_effect["claimed_state"] == "INVOKED"

        # e-BH removing all candidates (k_total > 0, k_star == 0): changed=True -> EFFECTIVE.
        drop_all = ebh_fdr_select({"a": 0.5, "b": 0.1}, alpha=0.05)
        assert drop_all.k_star == 0
        assert drop_all.decision_effect["behavioral_delta"]["changed"] is True
        assert drop_all.decision_effect["claimed_state"] == "EFFECTIVE"
        drop_gate = evaluate_decision_effect_gates(drop_all.to_dict())
        assert drop_gate["effective_state"] == "EFFECTIVE"

        # e-BH empty input: changed=False -> INVOKED.
        empty_res = ebh_fdr_select({}, alpha=0.05)
        assert empty_res.decision_effect["behavioral_delta"]["changed"] is False
        assert empty_res.decision_effect["claimed_state"] == "INVOKED"

        # PID dust update where rounded before == after == 0.5: changed=False -> INVOKED.
        tiny_ctrl = ConformalPIDController(
            default_config=PIDTierConfig(q_init=0.5, eta=1e-9, k_i=0.0, k_d=0.0)
        )
        upd = tiny_ctrl.update("unit_fix", 0.9, is_error=True)
        assert upd.decision_effect["behavioral_delta"]["before"] == 0.5
        assert upd.decision_effect["behavioral_delta"]["after"] == 0.5
        assert upd.decision_effect["behavioral_delta"]["changed"] is False
        assert upd.decision_effect["claimed_state"] == "INVOKED"

    def test_p1_8_strict_deserialization_and_cold_start_validation(self) -> None:
        # BettingMartingaleEProcess.from_dict rejects inf & nonzero wealth at step_count=0.
        bad_proc = BettingMartingaleEProcess().to_dict()
        bad_proc["log_e_value"] = math.inf
        with pytest.raises(ValueError):
            BettingMartingaleEProcess.from_dict(bad_proc)

        bad_zero = BettingMartingaleEProcess().to_dict()
        bad_zero["log_e_upper"] = 1.0
        bad_zero["log_e_value"] = 1.0
        bad_zero["max_log_e_value"] = 1.0
        with pytest.raises(ValueError):
            BettingMartingaleEProcess.from_dict(bad_zero)

        # ConformalPIDController.from_dict rejects bool history at step_count=0,
        # out-of-range q, and non-finite fields.
        bad_hist = ConformalPIDController().to_dict()
        bad_hist["tiers"]["unit_fix"]["history"] = [[False, False]] * 10
        with pytest.raises(ValueError):
            ConformalPIDController.from_dict(bad_hist)

        bad_q = ConformalPIDController().to_dict()
        bad_q["tiers"]["unit_fix"]["q"] = 1.5
        with pytest.raises(ValueError):
            ConformalPIDController.from_dict(bad_q)

        bad_nan = ConformalPIDController().to_dict()
        bad_nan["tiers"]["unit_fix"]["integral_err"] = math.nan
        with pytest.raises(ValueError):
            ConformalPIDController.from_dict(bad_nan)
