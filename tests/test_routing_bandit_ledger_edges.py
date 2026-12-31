"""Behavioral edge-case tests for fail-closed bandit calibration and decision ledger."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.routing.bandit_calibration import (
    CalibrationObservation,
    evaluate_calibration,
    evaluate_observations,
    load_calibration_observations,
    parse_observation_row,
)
from fractalpus.routing.decision_ledger import (
    join_decision_ledger,
    record_decision_contract,
    record_decision_effect,
    record_routing_ledger_outcome,
)


def test_parse_observation_row_rejects_negative_and_non_finite_cost() -> None:
    """Poisoned negative or non-finite costs are rejected instead of coerced to zero."""
    assert parse_observation_row({"arm_id": "a", "passed": True, "cost_usd": -0.5}) is None
    assert parse_observation_row({"arm_id": "a", "passed": True, "cost_usd": float("nan")}) is None
    assert parse_observation_row({"arm_id": "a", "passed": True, "cost_usd": float("inf")}) is None
    obs = parse_observation_row({"arm_id": "a", "passed": True, "cost_usd": 1.25})
    assert obs is not None
    assert obs.cost_usd == pytest.approx(1.25)


def test_load_calibration_observations_rejects_non_finite_json_constants(tmp_path: Path) -> None:
    """NaN/Infinity/-Infinity JSON tokens are counted as malformed rows, never loaded."""
    ledger = tmp_path / "routing_ledger.jsonl"
    ledger.write_text(
        "\n".join(
            [
                '{"arm_id": "a", "passed": true, "predicted_prob": NaN}',
                '{"arm_id": "a", "passed": true, "cost_usd": Infinity}',
                '{"arm_id": "a", "passed": false, "predicted_prob": -Infinity}',
                json.dumps({"arm_id": "a", "passed": True, "predicted_prob": 0.7, "cost_usd": 0.1}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    observations, total_rows, malformed_rows, skipped_rows = load_calibration_observations(ledger)
    assert total_rows == 4
    assert malformed_rows == 3
    assert skipped_rows == 0
    assert len(observations) == 1
    assert observations[0].predicted_prob == pytest.approx(0.7)

    report = evaluate_calibration(ledger, min_samples=1)
    assert report.malformed_rows == 3
    assert report.valid_observations == 1
    assert report.brier_score is not None and math.isfinite(report.brier_score)
    assert report.ece is not None and math.isfinite(report.ece)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"num_bins": 0},
        {"num_bins": -3},
        {"num_bins": True},
        {"min_samples": -1},
        {"min_samples": False},
        {"prior_alpha": 0.0},
        {"prior_alpha": -1.0},
        {"prior_alpha": float("nan")},
        {"prior_alpha": float("inf")},
        {"prior_beta": float("nan")},
        {"prior_beta": float("-inf")},
        {"ece_threshold": -0.01},
        {"ece_threshold": float("nan")},
        {"brier_threshold": float("inf")},
        {"brier_threshold": True},
    ],
)
def test_evaluate_observations_rejects_invalid_hyperparameters(kwargs: dict[str, object]) -> None:
    """Invalid calibration parameters fail closed with ValueError."""
    obs = [CalibrationObservation(arm_id="a", passed=True, merged=True, predicted_prob=0.8)]
    with pytest.raises(ValueError):
        evaluate_observations(obs, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_obs",
    [
        CalibrationObservation(arm_id="", passed=True, merged=True),
        CalibrationObservation(arm_id="   ", passed=True, merged=True),
        CalibrationObservation(arm_id="a", passed=True, merged=True, predicted_prob=float("nan")),
        CalibrationObservation(arm_id="a", passed=True, merged=True, predicted_prob=float("inf")),
        CalibrationObservation(arm_id="a", passed=True, merged=True, predicted_prob=-0.1),
        CalibrationObservation(arm_id="a", passed=True, merged=True, predicted_prob=1.1),
        CalibrationObservation(arm_id="a", passed=True, merged=True, cost_usd=float("nan")),
        CalibrationObservation(arm_id="a", passed=True, merged=True, cost_usd=float("inf")),
        CalibrationObservation(arm_id="a", passed=True, merged=True, cost_usd=-1.0),
    ],
)
def test_evaluate_observations_rejects_poisoned_observations(
    bad_obs: CalibrationObservation,
) -> None:
    """Poisoned observations fail closed instead of propagating NaN/Inf or silent skew."""
    with pytest.raises(ValueError):
        evaluate_observations([bad_obs])


@pytest.mark.parametrize("bad_cost", [float("nan"), float("inf"), float("-inf"), -0.01, True])
def test_record_routing_ledger_outcome_rejects_bad_cost(tmp_path: Path, bad_cost: object) -> None:
    """Routing outcome ledger rejects non-finite, negative, or bool token costs."""
    ledger = tmp_path / "routing_ledger.jsonl"
    with pytest.raises((ValueError, TypeError)):
        record_routing_ledger_outcome(
            source="unit-test",
            passed=True,
            token_cost_usd=bad_cost,  # type: ignore[arg-type]
            ledger_path=ledger,
        )
    assert not ledger.exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"latency_ms": float("nan")},
        {"latency_ms": float("inf")},
        {"latency_ms": -5.0},
        {"latency_ms": True},
        {"token_cost_usd": float("nan")},
        {"token_cost_usd": float("-inf")},
        {"token_cost_usd": -0.25},
        {"token_cost_usd": False},
        {"behavioral_delta_score": float("nan")},
        {"behavioral_delta_score": float("inf")},
        {"behavioral_delta_score": True},
    ],
)
def test_record_decision_effect_rejects_non_finite_or_negative_metrics(
    tmp_path: Path, kwargs: dict[str, object]
) -> None:
    """Decision effect recording fails closed on poisoned numeric inputs."""
    ledger = tmp_path / "decision_ledger.jsonl"
    with pytest.raises((ValueError, TypeError)):
        record_decision_effect(
            decision_id="dec-1",
            ci_passed=True,
            ledger_path=ledger,
            **kwargs,  # type: ignore[arg-type]
        )
    assert not ledger.exists()


def test_join_decision_ledger_isolates_corrupt_and_non_finite_lines(tmp_path: Path) -> None:
    """Poisoned JSONL lines are counted as corrupt while valid contract/effect pairs still join."""
    ledger = tmp_path / "decision_ledger.jsonl"
    record_decision_contract(decision_id="dec-good", arm_id="arm-a", ledger_path=ledger)
    with ledger.open("a", encoding="utf-8") as fh:
        fh.write('{"record_type":"effect","schema_version":"DecisionEffectV1","decision_id":"dec-nan","behavioral_delta_score":NaN}\n')
        fh.write('{"record_type":"effect","schema_version":"DecisionEffectV1","decision_id":"dec-inf","latency_ms":Infinity}\n')
        fh.write('{"record_type":"contract","schema_version":"DecisionContractV1","decision_id":"   "}\n')
        fh.write("not-json\n")
    record_decision_effect(
        decision_id="dec-good",
        ci_passed=True,
        latency_ms=100.0,
        token_cost_usd=0.05,
        ledger_path=ledger,
    )

    joined = join_decision_ledger(ledger_path=ledger)
    assert joined["corrupt_lines"] == 4
    assert joined["contracts_count"] == 1
    assert joined["effects_count"] == 1
    assert joined["joined_count"] == 1
    assert joined["joined"][0]["decision_id"] == "dec-good"
    assert joined["joined"][0]["arm_id"] == "arm-a"
