"""Behavioral & determinism tests for e-BH wave FDR and three-outcome bands."""

from __future__ import annotations

import math

import pytest

from fractalpus.calibration.ebh_wave_fdr import (
    BettingMartingaleEProcess,
    EBHWaveFDRSelector,
    ebh_fdr_select,
    merge_dependent_e_values,
)
from fractalpus.calibration.three_outcome_bands import (
    CalibrationReceipt,
    ThreeOutcomeBand,
    calibrate_band,
    evaluate_score,
)

INVALID_NUMBERS = [
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    "0.5",
    None,
    10**400,
]


class TestEBHWaveFDRDeterminism:
    @pytest.mark.parametrize("bad_alpha", [*INVALID_NUMBERS, 0.0, 1.0, -0.05, 1.5])
    def test_betting_martingale_rejects_invalid_alpha(self, bad_alpha: object) -> None:
        with pytest.raises(ValueError):
            BettingMartingaleEProcess(alpha=bad_alpha)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_x", [*INVALID_NUMBERS, -0.01, 1.01])
    def test_betting_martingale_rejects_invalid_observation(self, bad_x: object) -> None:
        proc = BettingMartingaleEProcess()
        with pytest.raises(ValueError):
            proc.update(bad_x)  # type: ignore[arg-type]

    def test_betting_martingale_normalizes_negative_zero(self) -> None:
        proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
        e_val = proc.update(-0.0)
        assert math.isfinite(e_val)
        assert e_val == 1.0
        assert proc.step_count == 1

    def test_betting_martingale_roundtrip_and_two_sided(self) -> None:
        proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05, two_sided=True)
        for _ in range(10):
            proc.update(0.95)
        restored = BettingMartingaleEProcess.from_dict(proc.to_dict())
        assert restored.step_count == proc.step_count
        assert math.isclose(restored.e_value, proc.e_value, rel_tol=1e-12)
        assert restored.rejected == proc.rejected

    @pytest.mark.parametrize("bad_e", [*INVALID_NUMBERS, -1.0])
    def test_merge_dependent_e_values_rejects_invalid(self, bad_e: object) -> None:
        with pytest.raises(ValueError):
            merge_dependent_e_values([1.0, bad_e])  # type: ignore[list-item]

    def test_merge_dependent_e_values_edge_cases(self) -> None:
        assert merge_dependent_e_values([0.0, -0.0]) == 0.0
        assert merge_dependent_e_values([2.0, 6.0]) == pytest.approx(4.0)
        assert merge_dependent_e_values([2.0, 6.0], weights=[0.25, 0.75]) == pytest.approx(5.0)
        with pytest.raises(ValueError):
            merge_dependent_e_values([])
        with pytest.raises(ValueError):
            merge_dependent_e_values([1.0, 2.0], weights=[0.5, 0.6])

    @pytest.mark.parametrize("bad_alpha", [*INVALID_NUMBERS, 0.0, 1.0, -0.1, 1.1])
    def test_ebh_fdr_select_rejects_invalid_alpha(self, bad_alpha: object) -> None:
        with pytest.raises(ValueError):
            ebh_fdr_select({"a": 10.0}, alpha=bad_alpha)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_e", [*INVALID_NUMBERS, -0.5])
    def test_ebh_fdr_select_rejects_invalid_e_value(self, bad_e: object) -> None:
        with pytest.raises(ValueError):
            ebh_fdr_select({"a": bad_e})  # type: ignore[dict-item]

    def test_ebh_fdr_select_exact_boundary_and_tie_break(self) -> None:
        # K = 2, alpha = 0.1 -> rank 1 threshold = 20, rank 2 threshold = 10.
        res = ebh_fdr_select([("b", -0.0), ("a", 10.0), ("c", 10.0)], alpha=0.1)
        # K = 3, alpha = 0.1 -> rank 2 threshold = 3 / (0.1 * 2) = 15 > 10 -> none selected.
        assert res.k_star == 0
        assert res.ordered_candidates == (("a", 10.0), ("c", 10.0), ("b", 0.0))
        assert res.ordered_candidates[2][1] == 0.0
        assert not math.copysign(1.0, res.ordered_candidates[2][1]) < 0.0

        # Exact boundary: K = 2, alpha = 0.1, e = [20.0, 10.0] -> both selected.
        res2 = ebh_fdr_select({"b": 10.0, "a": 20.0}, alpha=0.1)
        assert res2.k_star == 2
        assert res2.selected_ids == ("a", "b")
        assert res2.rejected_ids == ()
        assert res2.threshold == pytest.approx(10.0)

    def test_ebh_selector_validates_alpha_and_processes(self) -> None:
        with pytest.raises(ValueError):
            EBHWaveFDRSelector(alpha=float("nan"))
        sel = EBHWaveFDRSelector(alpha=0.1)
        proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
        proc.update_many([0.99] * 12)
        res = sel.select_from_processes({"p1": proc})
        assert res.num_candidates == 1
        assert len(sel.history) == 1
        with pytest.raises(TypeError):
            sel.select_from_processes({"p1": object()})  # type: ignore[dict-item]


class TestThreeOutcomeBandsDeterminism:
    def test_empty_receipts_always_escalate(self) -> None:
        band = calibrate_band("gate", [])
        assert band.is_fallback is True
        assert band.lower == 0.0
        assert band.upper == 1.0
        for s in (0.0, 0.25, 0.5, 0.75, 1.0):
            dec = evaluate_score(s, band)
            assert dec.action == "escalate"
            assert dec.reason == "empty_calibration_receipts"

    def test_all_positive_and_all_negative_bands_fail_closed_at_extremes(self) -> None:
        all_pos = calibrate_band("pos_only", [(0.8, True)] * 10)
        assert all_pos.is_fallback is True
        assert all_pos.upper == 1.0
        assert all_pos.evaluate(1.0).action == "escalate"
        assert all_pos.evaluate(0.99).action == "escalate"

        all_neg = calibrate_band("neg_only", [(0.2, False)] * 10)
        assert all_neg.is_fallback is True
        assert all_neg.lower == 0.0
        assert all_neg.evaluate(0.0).action == "escalate"
        assert all_neg.evaluate(0.01).action == "escalate"

    def test_equal_thresholds_exact_boundary_monotone(self) -> None:
        band = ThreeOutcomeBand(
            organ="tight",
            lower=0.5,
            upper=0.5,
            alpha=0.1,
            sample_count=10,
            positive_count=5,
            negative_count=5,
            brier_score=0.0,
            ece_10bin=0.0,
            uncertainty_margin=0.0,
            conformal_lower=0.5,
            conformal_upper=0.5,
            is_fallback=False,
            reason="unit_test",
        )
        assert band.evaluate(0.499999).action == "hold"
        assert band.evaluate(0.5).action == "act"
        assert band.evaluate(0.500001).action == "act"

    def test_monotonicity_across_score_grid(self) -> None:
        receipts = [(0.1, False)] * 15 + [(0.9, True)] * 15
        band = calibrate_band("mono", receipts, alpha=0.1)
        order = {"hold": 0, "escalate": 1, "act": 2}
        grid = [i / 20.0 for i in range(21)]
        actions = [order[band.evaluate(s).action] for s in grid]
        assert actions == sorted(actions)

    @pytest.mark.parametrize("bad_score", [*INVALID_NUMBERS, -0.001, 1.001])
    def test_invalid_scores_rejected(self, bad_score: object) -> None:
        band = calibrate_band("gate", [])
        with pytest.raises(ValueError):
            band.evaluate(bad_score)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CalibrationReceipt(score=bad_score, outcome=True)  # type: ignore[arg-type]
