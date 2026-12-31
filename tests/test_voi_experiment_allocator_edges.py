"""Behavioral edge tests for VOI active experiment designer and allocator fail-closed validation."""

from __future__ import annotations

import math

import pytest

from fractalpus.voi_planner.active_experiment_designer import (
    ActiveExperimentDesigner,
    FalsifiableExperimentSpec,
    VerificationProbe,
)
from fractalpus.voi_planner.allocator import ScoutTarget, VoIScoutAllocator


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -0.01, True, False])
def test_verification_probe_rejects_invalid_numeric_fields(bad_value: object) -> None:
    with pytest.raises(ValueError):
        VerificationProbe(
            probe_id="p1",
            cost_usd=bad_value,  # type: ignore[arg-type]
            latency_ms=10.0,
            sensitivity=0.8,
            specificity=0.9,
        )
    with pytest.raises(ValueError):
        VerificationProbe(
            probe_id="p1",
            cost_usd=0.01,
            latency_ms=bad_value,  # type: ignore[arg-type]
            sensitivity=0.8,
            specificity=0.9,
        )


@pytest.mark.parametrize("bad_prob", [math.nan, math.inf, -math.inf, -0.1, 1.1, True, False])
def test_designer_rejects_invalid_risk_prob_across_entrypoints(bad_prob: object) -> None:
    designer = ActiveExperimentDesigner()
    probe = designer.probes[0]

    with pytest.raises(ValueError):
        designer.evaluate_probes(bad_prob)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        designer.should_stop(bad_prob)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        designer.design_plan_preview(bad_prob)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        designer.design_minimal_experiment(target_id="t1", risk_prob=bad_prob)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        designer.record_observation(
            probe,
            False,
            risk_prob=bad_prob,  # type: ignore[arg-type]
            selection_propensity=0.5,
        )
    with pytest.raises(ValueError):
        designer.run_sequential_plan(bad_prob, lambda _p: False)  # type: ignore[arg-type]


def test_designer_init_and_spec_reject_invalid_values() -> None:
    with pytest.raises(ValueError):
        ActiveExperimentDesigner(failure_loss_usd=math.nan)
    with pytest.raises(ValueError):
        ActiveExperimentDesigner(latency_weight_usd_per_ms=-1.0)
    with pytest.raises(ValueError):
        ActiveExperimentDesigner(min_propensity=1.5)
    with pytest.raises(ValueError):
        ActiveExperimentDesigner(exploration_temperature=math.inf)

    with pytest.raises(ValueError):
        FalsifiableExperimentSpec(
            experiment_id="",
            target_id="t1",
            hypothesis="h",
            falsification_condition="f",
            cost_estimate=0.1,
            latency_estimate_ms=10.0,
            expected_voi_lift=0.2,
            probe_id="p1",
        )
    with pytest.raises(ValueError):
        FalsifiableExperimentSpec(
            experiment_id="e1",
            target_id="t1",
            hypothesis="h",
            falsification_condition="f",
            cost_estimate=-0.1,
            latency_estimate_ms=10.0,
            expected_voi_lift=0.2,
            probe_id="p1",
        )
    with pytest.raises(ValueError):
        FalsifiableExperimentSpec(
            experiment_id="e1",
            target_id="t1",
            hypothesis="h",
            falsification_condition="f",
            cost_estimate=0.1,
            latency_estimate_ms=10.0,
            expected_voi_lift=math.nan,
            probe_id="p1",
        )


def test_allocator_rejects_invalid_budgets_and_observations() -> None:
    target = ScoutTarget(
        target_id="mod_a",
        path_or_topic="pkg/mod_a.py",
        prior_risk_prob=0.5,
        impact_weight=2.0,
        estimated_tokens=500,
        estimated_seconds=2.0,
    )
    allocator = VoIScoutAllocator([target], use_jev=False)

    with pytest.raises(ValueError):
        allocator.select_next_batch(budget_tokens=-1)
    with pytest.raises(ValueError):
        allocator.select_next_batch(budget_tokens=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        allocator.select_next_batch(budget_seconds=math.nan)
    with pytest.raises(ValueError):
        allocator.select_next_batch(budget_seconds=-0.5)
    with pytest.raises(ValueError):
        allocator.select_next_batch(min_net_voi=math.inf)

    with pytest.raises(ValueError):
        allocator.observe("mod_a", math.nan)
    with pytest.raises(ValueError):
        allocator.observe("mod_a", 1.5)
    with pytest.raises(ValueError):
        allocator.observe("mod_a", 0.5, confidence=math.inf)
    with pytest.raises(ValueError):
        allocator.observe("mod_a", 0.5, actual_tokens=-10)
    with pytest.raises(ValueError):
        allocator.observe("mod_a", 0.5, actual_seconds=math.nan)

    with pytest.raises(ValueError):
        allocator.run_active_inference_loop(lambda _t: 0.5, budget_tokens=-1)
    with pytest.raises(ValueError):
        allocator.run_active_inference_loop(lambda _t: 0.5, max_rounds=-1)
    with pytest.raises(ValueError):
        allocator.design_verification_experiment(math.nan)
