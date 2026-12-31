"""Behavioral tests for budgeted multi-horizon VOI bounds & token accounting."""

from __future__ import annotations

import math

import pytest

from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
    BudgetedMultiHorizonVOI,
    EngineeringBet,
    ProbeSpec,
    TerminalAction,
    canonical_two_stage_diagnostic_scenario,
)
from fractalpus.voi_planner.token_accounting import (
    apply_token_delta,
    count_tokens_exact,
    validate_token_budget,
    validate_token_delta,
)


@pytest.mark.parametrize("bad_value", [-1.0, -1e-9, math.nan, math.inf, -math.inf, True, False])
def test_token_budget_and_delta_reject_invalid_values(bad_value: object) -> None:
    with pytest.raises(ValueError):
        validate_token_budget(bad_value)
    with pytest.raises(ValueError):
        validate_token_delta(bad_value)


def test_apply_token_delta_enforces_exact_bounds() -> None:
    assert apply_token_delta(100.0, 25.5) == pytest.approx(74.5)
    assert apply_token_delta(50.0, 50.0) == 0.0
    assert apply_token_delta(0.0, 0.0) == 0.0

    with pytest.raises(ValueError, match="exceeds remaining budget"):
        apply_token_delta(10.0, 10.0001)
    with pytest.raises(ValueError):
        apply_token_delta(-1.0, 0.0)
    with pytest.raises(ValueError):
        apply_token_delta(10.0, math.nan)


def test_count_tokens_exact_is_deterministic() -> None:
    sample = "def compute_voi(budget_usd: float) -> float: return budget_usd * 0.5"
    c1, m1 = count_tokens_exact(sample)
    c2, m2 = count_tokens_exact(sample)
    assert c1 == c2 >= 1
    assert m1 == m2


@pytest.mark.parametrize("bad_budget", [-0.1, math.nan, math.inf, -math.inf])
def test_voi_planner_rejects_invalid_budgets(bad_budget: float) -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI(horizon=2)
    with pytest.raises(ValueError):
        planner.plan(
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
            budget=bad_budget,
        )
    with pytest.raises(ValueError):
        planner.rank_engineering_bets([], budget_usd=bad_budget)


def test_rank_engineering_bets_overflow_fails_closed() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=2)
    huge_bet = EngineeringBet(
        bet_id="huge",
        horizon=1,
        expected_info_gain=1e305,
        cost_usd=0.0,
        duration_seconds=0.0,
    )
    with pytest.raises(ValueError, match="non-finite VOI metric"):
        planner.rank_engineering_bets([huge_bet], budget_usd=10.0)


def test_rank_engineering_bets_deterministic_tie_breaking() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=2)
    bets_a = [
        EngineeringBet("bet_c", horizon=1, expected_info_gain=10.0, cost_usd=2.0, duration_seconds=5.0),
        EngineeringBet("bet_a", horizon=1, expected_info_gain=10.0, cost_usd=2.0, duration_seconds=5.0),
        EngineeringBet("bet_b", horizon=1, expected_info_gain=10.0, cost_usd=2.0, duration_seconds=5.0),
    ]
    bets_b = list(reversed(bets_a))

    r1 = planner.rank_engineering_bets(bets_a, budget_usd=5.0)
    r2 = planner.rank_engineering_bets(bets_b, budget_usd=5.0)

    assert [b.bet_id for b in r1.ranked_bets] == ["bet_a", "bet_b", "bet_c"]
    assert [b.bet_id for b in r2.ranked_bets] == ["bet_a", "bet_b", "bet_c"]
    assert [b.bet_id for b in r1.selected_bets] == ["bet_a", "bet_b"]
    assert r1.receipt_id == r2.receipt_id


def test_plan_determinism_under_reordered_inputs() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=2)
    actions = [
        TerminalAction("ship", {"pass": 100.0, "fail": -100.0}),
        TerminalAction("hold", {"pass": 0.0, "fail": 0.0}),
    ]
    probes = [
        ProbeSpec(
            "p_a",
            cost=5.0,
            outcome_likelihoods={"ok": {"pass": 0.8, "fail": 0.2}, "no": {"pass": 0.2, "fail": 0.8}},
        ),
        ProbeSpec(
            "p_b",
            cost=5.0,
            outcome_likelihoods={"ok": {"pass": 0.8, "fail": 0.2}, "no": {"pass": 0.2, "fail": 0.8}},
        ),
    ]
    r1 = planner.plan(prior={"pass": 0.5, "fail": 0.5}, actions=actions, probes=probes, budget=10.0)
    r2 = planner.plan(
        prior={"fail": 0.5, "pass": 0.5},
        actions=list(reversed(actions)),
        probes=list(reversed(probes)),
        budget=10.0,
    )
    assert r1.root_action == r2.root_action == "p_a"
    assert r1.receipt_id == r2.receipt_id
