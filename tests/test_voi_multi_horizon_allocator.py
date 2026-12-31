"""Behavioral tests for budgeted_multi_horizon_voi and allocator hardening (AV-3 #6087)."""

from __future__ import annotations

import math

import pytest

from fractalpus.voi_planner.allocator import (
    ScoutTarget,
    VoIScoutAllocator,
    expected_information_gain,
    expected_value_of_sample_information,
    shannon_entropy,
)
from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
    BudgetedMultiHorizonVOI,
    EngineeringBet,
    ProbeSpec,
    TerminalAction,
    _cara_certainty_equivalent,
    canonical_two_stage_diagnostic_scenario,
)


# ---------------------------------------------------------------------------
# budgeted_multi_horizon_voi: NaN / Inf / -Inf / bool / negative rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True, False])
def test_terminal_action_rejects_non_finite_and_bool_utilities(bad_val: object) -> None:
    with pytest.raises(ValueError):
        TerminalAction("a1", {"s1": bad_val})  # type: ignore[dict-item]


@pytest.mark.parametrize("bad_cost", [math.nan, math.inf, -math.inf, -0.01, True, False])
def test_probe_spec_rejects_invalid_cost(bad_cost: object) -> None:
    with pytest.raises(ValueError):
        ProbeSpec(
            probe_id="p1",
            cost=bad_cost,  # type: ignore[arg-type]
            outcome_likelihoods={"ok": {"s1": 1.0}},
        )


@pytest.mark.parametrize("bad_prob", [math.nan, math.inf, -math.inf, -0.1, True, False])
def test_probe_spec_rejects_invalid_likelihood(bad_prob: object) -> None:
    with pytest.raises(ValueError):
        ProbeSpec(
            probe_id="p1",
            cost=1.0,
            outcome_likelihoods={"ok": {"s1": bad_prob}},  # type: ignore[dict-item]
        )


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, -1.0, True, False])
def test_engineering_bet_rejects_invalid_cost_and_duration(bad_val: object) -> None:
    with pytest.raises(ValueError):
        EngineeringBet(
            bet_id="b1",
            horizon=1,
            expected_info_gain=1.0,
            cost_usd=bad_val,  # type: ignore[arg-type]
            duration_seconds=1.0,
        )
    with pytest.raises(ValueError):
        EngineeringBet(
            bet_id="b1",
            horizon=1,
            expected_info_gain=1.0,
            cost_usd=1.0,
            duration_seconds=bad_val,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        EngineeringBet(
            bet_id="b1",
            horizon=1,
            expected_info_gain=bad_val,  # type: ignore[arg-type]
            cost_usd=1.0,
            duration_seconds=1.0,
        )


@pytest.mark.parametrize("bad_horizon", [0, -1, True, False, 1.5])
def test_engineering_bet_rejects_invalid_horizon(bad_horizon: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        EngineeringBet(
            bet_id="b1",
            horizon=bad_horizon,  # type: ignore[arg-type]
            expected_info_gain=1.0,
            cost_usd=1.0,
            duration_seconds=1.0,
        )


def test_planner_rejects_invalid_prior_budget_and_horizon() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI(horizon=2)

    with pytest.raises(ValueError):
        planner.plan(
            prior={"pass": math.nan, "fail": 0.5},
            actions=scenario["actions"],
            probes=scenario["probes"],
            budget=10.0,
        )
    with pytest.raises(ValueError):
        planner.plan(
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
            budget=-1.0,
        )
    with pytest.raises(ValueError):
        planner.plan(
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
            budget=math.inf,
        )
    with pytest.raises(ValueError):
        planner.plan(
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
            budget=10.0,
            horizon=-1,
        )


# ---------------------------------------------------------------------------
# Blackwell horizon monotonicity, budget safety & deterministic receipts
# ---------------------------------------------------------------------------


def test_blackwell_horizon_monotonicity_and_budget_safety() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI(horizon=2, risk_aversion=0.0, allow_repeat_probes=False)
    receipts = planner.compare_horizons(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=scenario["budget"],
        horizons=(0, 1, 2),
    )

    h0 = receipts[0].expected_net_value
    h1 = receipts[1].expected_net_value
    h2 = receipts[2].expected_net_value
    assert h0 <= h1 + 1e-12 <= h2 + 2e-12
    for h, receipt in receipts.items():
        assert receipt.max_plan_cost <= scenario["budget"] + 1e-12, f"horizon {h} exceeded budget"


def test_plan_receipt_id_is_deterministic() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI(horizon=2)
    r1 = planner.plan(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=scenario["budget"],
    )
    r2 = planner.plan(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=scenario["budget"],
    )
    assert r1.receipt_id == r2.receipt_id
    assert len(r1.receipt_id) == 64


def test_rank_engineering_bets_deterministic_tie_breaking() -> None:
    planner = BudgetedMultiHorizonVOI()
    bets_a = [
        EngineeringBet("bet_b", horizon=1, expected_info_gain=2.0, cost_usd=1.0, duration_seconds=1.0),
        EngineeringBet("bet_a", horizon=1, expected_info_gain=2.0, cost_usd=1.0, duration_seconds=1.0),
    ]
    bets_b = list(reversed(bets_a))

    ra = planner.rank_engineering_bets(bets_a, budget_usd=5.0)
    rb = planner.rank_engineering_bets(bets_b, budget_usd=5.0)
    assert [ev.bet_id for ev in ra.ranked_bets] == ["bet_a", "bet_b"]
    assert [ev.bet_id for ev in rb.ranked_bets] == ["bet_a", "bet_b"]
    assert ra.receipt_id == rb.receipt_id


# ---------------------------------------------------------------------------
# CARA certainty equivalent numerical stability
# ---------------------------------------------------------------------------


def test_cara_certainty_equivalent_stability_and_risk_neutral() -> None:
    vals = [(0.5, 1000.0), (0.5, 990.0)]
    rn = _cara_certainty_equivalent(vals, 0.0)
    assert math.isclose(rn, 995.0, rel_tol=1e-12)

    ra = _cara_certainty_equivalent(vals, 1.0)
    assert math.isfinite(ra)
    assert 990.0 <= ra <= 995.0

    with pytest.raises(ValueError):
        _cara_certainty_equivalent([], 0.5)


# ---------------------------------------------------------------------------
# allocator: NaN / Inf / negative / bool rejection & boundary behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_p", [math.nan, math.inf, -math.inf, -0.01, 1.01, True, False])
def test_shannon_entropy_rejects_invalid_probabilities(bad_p: object) -> None:
    with pytest.raises(ValueError):
        shannon_entropy(bad_p)  # type: ignore[arg-type]


def test_shannon_entropy_boundaries() -> None:
    assert shannon_entropy(0.0) == 0.0
    assert shannon_entropy(1.0) == 0.0
    assert math.isclose(shannon_entropy(0.5), 1.0, rel_tol=1e-12)


@pytest.mark.parametrize("bad_p", [math.nan, math.inf, -math.inf, -0.1, 1.1, True, False])
def test_eig_and_evsi_reject_invalid_inputs(bad_p: object) -> None:
    with pytest.raises(ValueError):
        expected_information_gain(bad_p)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        expected_value_of_sample_information(bad_p, impact_weight=1.0)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_w", [math.nan, math.inf, -math.inf, -1.0, True, False])
def test_evsi_rejects_invalid_impact_weight(bad_w: object) -> None:
    with pytest.raises(ValueError):
        expected_value_of_sample_information(0.5, impact_weight=bad_w)  # type: ignore[arg-type]


def test_eig_and_evsi_boundaries() -> None:
    assert expected_information_gain(0.0) == 0.0
    assert expected_information_gain(1.0) == 0.0
    assert expected_information_gain(0.5) > 0.0
    assert expected_value_of_sample_information(0.0, impact_weight=10.0) == 0.0
    assert expected_value_of_sample_information(0.5, impact_weight=0.0) == 0.0
    assert expected_value_of_sample_information(0.5, impact_weight=10.0) > 0.0


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, -0.5, True, False])
def test_scout_target_rejects_invalid_fields(bad_val: object) -> None:
    with pytest.raises(ValueError):
        ScoutTarget(target_id="t1", path_or_topic="a.py", impact_weight=bad_val)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ScoutTarget(target_id="t1", path_or_topic="a.py", estimated_seconds=bad_val)  # type: ignore[arg-type]


def test_scout_target_rejects_invalid_probability_and_tokens() -> None:
    with pytest.raises(ValueError):
        ScoutTarget(target_id="t1", path_or_topic="a.py", prior_risk_prob=math.nan)
    with pytest.raises(ValueError):
        ScoutTarget(target_id="t1", path_or_topic="a.py", estimated_tokens=0)
    with pytest.raises(ValueError):
        ScoutTarget(target_id="t1", path_or_topic="a.py", estimated_tokens=True)  # type: ignore[arg-type]


def test_multi_target_allocation_has_no_artificial_slot_cap() -> None:
    targets = [
        ScoutTarget(
            target_id=f"t{i:02d}",
            path_or_topic=f"mod_{i:02d}.py",
            prior_risk_prob=0.5,
            impact_weight=5.0,
            estimated_tokens=500,
            estimated_seconds=1.0,
        )
        for i in range(25)
    ]
    allocator = VoIScoutAllocator(targets, use_jev=False)
    decision = allocator.select_next_batch()
    assert not decision.should_stop
    assert len(decision.selected) == 25
    assert len(decision.skipped) == 0
