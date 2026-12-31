"""Fail-closed edge tests for fractalpus.jev_tuner calibration and evalue."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.jev_tuner.calibration import (
    brier_score,
    compute_calibration_summary,
    expected_calibration_error,
    item_brier_loss,
    item_log_loss,
    log_loss,
    multiclass_brier_score,
    temperature_scale_probabilities,
)
from fractalpus.jev_tuner.evalue import (
    EValueReport,
    SequentialEProcess,
    run_calibration_evalue_gate,
    run_paired_evalue_test,
)


def _res(probs: Any, decision: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(probabilities=probs, decision=decision)


@pytest.mark.parametrize("bad_prob", [-0.01, -1.0, 1.01, 2.5, float("nan"), float("inf"), float("-inf")])
def test_out_of_range_and_non_finite_probabilities_fail_closed(bad_prob: float) -> None:
    with pytest.raises(ValueError):
        brier_score([bad_prob], [1])
    with pytest.raises(ValueError):
        log_loss([bad_prob], [1])
    with pytest.raises(ValueError):
        expected_calibration_error([bad_prob], [1])
    with pytest.raises(ValueError):
        multiclass_brier_score([{"a": bad_prob, "b": 0.5}], ["a"])
    with pytest.raises(ValueError):
        item_brier_loss(_res({"yes": bad_prob, "no": 0.2}), {"gold": "yes"})
    with pytest.raises(ValueError):
        item_log_loss(_res({"yes": bad_prob, "no": 0.2}), {"gold": "yes"})
    with pytest.raises(ValueError):
        temperature_scale_probabilities({"a": bad_prob, "b": 0.5}, temperature=1.0)


def test_hidden_bad_prob_on_unselected_key_fails_closed() -> None:
    # Unselected binary key has NaN
    with pytest.raises(ValueError):
        item_brier_loss(_res({"yes": 0.8, "no": float("nan")}), {"gold": "yes"})
    with pytest.raises(ValueError):
        item_brier_loss(_res({"yes": 0.8, "no": 1.5}), {"gold": "yes"})

    # Extra key outside explicit classes list has Inf / negative value
    with pytest.raises(ValueError):
        multiclass_brier_score(
            [{"a": 0.7, "b": 0.3, "extra": float("inf")}],
            ["a"],
            classes=["a", "b"],
        )
    with pytest.raises(ValueError):
        multiclass_brier_score(
            [{"a": 0.7, "b": 0.3, "extra": -0.2}],
            ["a"],
            classes=["a", "b"],
        )


def test_malformed_records_and_bool_probabilities_fail_closed() -> None:
    with pytest.raises(TypeError):
        item_brier_loss(_res({"yes": 0.8, "no": 0.2}), "not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        item_brier_loss(_res({"yes": 0.8, "no": 0.2}), {"wrong_key": "yes"})
    with pytest.raises(ValueError):
        item_brier_loss(_res({}), {"gold": "yes"})
    with pytest.raises(ValueError):
        item_brier_loss(_res(["not", "a", "mapping"]), {"gold": "yes"})
    with pytest.raises(ValueError):
        multiclass_brier_score([{}], ["a"])
    with pytest.raises(ValueError):
        multiclass_brier_score(["bad"], ["a"])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        brier_score([True], [1])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        item_brier_loss(_res({"yes": True, "no": False}), {"gold": "yes"})  # type: ignore[dict-item]


def test_empty_sample_sets_fail_closed() -> None:
    with pytest.raises(ValueError):
        run_paired_evalue_test([], [])
    with pytest.raises(ValueError):
        run_calibration_evalue_gate([], [], [])
    with pytest.raises(ValueError):
        compute_calibration_summary([], [])


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")])
def test_evalue_non_finite_losses_and_futility_fail_closed(bad_val: float) -> None:
    with pytest.raises(ValueError):
        run_paired_evalue_test([bad_val], [0.1])
    with pytest.raises(ValueError):
        run_paired_evalue_test([0.1], [bad_val])
    with pytest.raises(ValueError):
        run_paired_evalue_test([0.5], [0.1], futility_threshold=bad_val)


def test_evalue_bool_and_invalid_type_guards() -> None:
    with pytest.raises(TypeError):
        SequentialEProcess(threshold=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SequentialEProcess(lambda_max=True)  # type: ignore[arg-type]
    proc = SequentialEProcess(threshold=10.0, lambda_max=0.5)
    with pytest.raises(TypeError):
        proc.update(True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_paired_evalue_test([0.5], [0.1], min_steps=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        run_paired_evalue_test([True], [0.1])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        run_paired_evalue_test([0.5], [0.1], futility_threshold=False)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_max_e", [float("nan"), float("inf"), -0.5])
def test_anytime_p_value_rejects_invalid_max_e_value(bad_max_e: float) -> None:
    report = EValueReport(
        e_value=1.0,
        max_e_value=bad_max_e,
        n_steps=1,
        threshold=20.0,
        promoted=False,
        stopped_early=False,
        stop_reason=None,
    )
    with pytest.raises(ValueError):
        _ = report.anytime_p_value

    proc = SequentialEProcess(threshold=20.0, lambda_max=0.5)
    proc._running_max = bad_max_e
    with pytest.raises(ValueError):
        _ = proc.anytime_p_value
