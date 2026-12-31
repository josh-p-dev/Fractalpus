"""Fail-closed behavioral edge tests for conformal_pid_v2 and ebh_wave_fdr."""

from __future__ import annotations

import math

import pytest

from fractalpus.calibration.conformal_pid_v2 import (
    ConformalPIDController,
    PIDTierConfig,
)
from fractalpus.calibration.ebh_wave_fdr import (
    BettingMartingaleEProcess,
    EBHWaveFDRSelector,
    ebh_fdr_select,
    merge_dependent_e_values,
)


def test_pid_config_from_dict_rejects_non_mapping() -> None:
    for bad in (None, [], "bad", 42):
        with pytest.raises(ValueError, match="mapping"):
            PIDTierConfig.from_dict(bad)  # type: ignore[arg-type]


def test_pid_evaluate_fails_closed_on_non_string_jev_status() -> None:
    ctrl = ConformalPIDController(risk_tiers=("low_risk",))
    for bad_status in (None, 123, ["ok"]):
        decision = ctrl.evaluate("low_risk", 0.01, jev_status=bad_status)  # type: ignore[arg-type]
        assert decision.action == "escalate"
        assert decision.reason == "invalid_jev_status"


def test_pid_evaluate_fails_closed_on_nan_inf_score_and_ambiguity() -> None:
    ctrl = ConformalPIDController(risk_tiers=("low_risk",))
    for bad in (math.nan, math.inf, -math.inf, True):
        dec = ctrl.evaluate("low_risk", bad)  # type: ignore[arg-type]
        assert dec.action == "escalate"
        assert dec.reason == "invalid_score"
    for bad_amb in (math.nan, math.inf, -0.1, True):
        dec = ctrl.evaluate("low_risk", 0.1, ambiguity=bad_amb)  # type: ignore[arg-type]
        assert dec.action == "escalate"
        assert dec.reason == "invalid_ambiguity"


def test_pid_update_rejects_non_finite_and_out_of_range_loss() -> None:
    ctrl = ConformalPIDController(risk_tiers=("low_risk",))
    for bad in (math.nan, math.inf, -math.inf, True):
        with pytest.raises(ValueError):
            ctrl.update("low_risk", bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ctrl.update("low_risk", 0.2, loss=1.5)
    with pytest.raises(ValueError):
        ctrl.update("low_risk", 0.2, loss=-0.1)


def test_pid_from_dict_rejects_missing_keys_duplicates_and_impossible_totals() -> None:
    ctrl = ConformalPIDController(risk_tiers=("t1",))
    ctrl.update("t1", 0.2, is_error=False)
    data = ctrl.to_dict()

    missing_default = dict(data)
    missing_default.pop("default_config")
    with pytest.raises(ValueError, match="default_config"):
        ConformalPIDController.from_dict(missing_default)

    dup_tiers = dict(data)
    dup_tiers["risk_tiers"] = ["t1", "t1"]
    with pytest.raises(ValueError, match="duplicates"):
        ConformalPIDController.from_dict(dup_tiers)

    missing_cfg = ctrl.to_dict()
    missing_cfg["tiers"]["t1"].pop("config")
    with pytest.raises(ValueError, match="config"):
        ConformalPIDController.from_dict(missing_cfg)

    missing_q = ctrl.to_dict()
    missing_q["tiers"]["t1"].pop("q")
    with pytest.raises(ValueError, match=r"\.q"):
        ConformalPIDController.from_dict(missing_q)

    bad_err = ctrl.to_dict()
    bad_err["tiers"]["t1"]["total_err"] = 5.0
    with pytest.raises(ValueError, match="total_err"):
        ConformalPIDController.from_dict(bad_err)

    bad_loss = ctrl.to_dict()
    bad_loss["tiers"]["t1"]["total_loss"] = 5.0
    with pytest.raises(ValueError, match="total_loss"):
        ConformalPIDController.from_dict(bad_loss)


def test_ebh_from_dict_rejects_missing_required_keys() -> None:
    proc = BettingMartingaleEProcess(mu_0=0.5, alpha=0.05)
    for key in ("mu_0", "alpha", "max_bet_fraction"):
        payload = proc.to_dict()
        payload.pop(key)
        with pytest.raises(ValueError, match=key):
            BettingMartingaleEProcess.from_dict(payload)


def test_ebh_select_and_merge_reject_nan_inf_negative_and_empty_merge() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        merge_dependent_e_values([])
    for bad in (math.nan, math.inf, -math.inf, -1.0, True):
        with pytest.raises(ValueError):
            merge_dependent_e_values([bad])  # type: ignore[list-item]
        with pytest.raises(ValueError):
            ebh_fdr_select({"a": bad})  # type: ignore[dict-item]

    empty_res = ebh_fdr_select({})
    assert empty_res.num_candidates == 0
    assert empty_res.k_star == 0
    assert empty_res.selected_ids == ()
    assert empty_res.threshold is None


def test_ebh_merge_and_select_rejects_non_mapping_weights() -> None:
    selector = EBHWaveFDRSelector(alpha=0.05)
    with pytest.raises(ValueError, match="weights must be a mapping"):
        selector.merge_and_select({"a": [1.0, 2.0]}, weights=[0.5, 0.5])  # type: ignore[arg-type]
