"""Real-behavior tests for P49 multi-horizon VOI ranking, pruning, and falsifiable experiment planning."""

from __future__ import annotations

import math

import pytest

from fractalpus.voi_planner.active_experiment_designer import (
    ActiveExperimentDesigner,
    FalsifiableExperimentSpec,
    VerificationProbe,
)
from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
    BudgetedMultiHorizonVOI,
    EngineeringBet,
    MultiHorizonBetRankingReceipt,
    canonical_two_stage_diagnostic_scenario,
    run_canonical_multi_horizon_check,
)


def _sample_multi_horizon_bets() -> list[EngineeringBet]:
    return [
        EngineeringBet(
            bet_id="bet_h1_fast_unit",
            horizon=1,
            expected_info_gain=1.2,
            cost_usd=0.5,
            duration_seconds=4.0,
            prior_success_prob=0.65,
            metadata={"lane": "unit"},
        ),
        EngineeringBet(
            bet_id="bet_h2_integration",
            horizon=2,
            expected_info_gain=3.0,
            cost_usd=2.0,
            duration_seconds=10.0,
            prior_success_prob=0.50,
            metadata={"lane": "integration"},
        ),
        EngineeringBet(
            bet_id="bet_h3_deep_fuzz",
            horizon=3,
            expected_info_gain=2.0,
            cost_usd=5.0,
            duration_seconds=20.0,
            prior_success_prob=0.35,
            metadata={"lane": "fuzz"},
        ),
    ]


def test_rank_engineering_bets_multi_horizon_ordering_totals_and_determinism() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=3)
    bets = _sample_multi_horizon_bets()

    receipt_a = planner.rank_engineering_bets(
        bets,
        budget_usd=10.0,
        budget_seconds=60.0,
    )
    receipt_b = planner.rank_engineering_bets(
        list(reversed(bets)),
        budget_usd=10.0,
        budget_seconds=60.0,
    )

    assert isinstance(receipt_a, MultiHorizonBetRankingReceipt)
    assert receipt_a.receipt_id
    assert receipt_a.receipt_id == receipt_b.receipt_id
    assert receipt_a.stop_reason == "all_viable_bets_selected"

    ranked_ids = [ev.bet_id for ev in receipt_a.ranked_bets]
    assert ranked_ids == ["bet_h1_fast_unit", "bet_h2_integration", "bet_h3_deep_fuzz"]

    vois = [ev.voi_per_dollar_second for ev in receipt_a.ranked_bets]
    assert vois[0] > vois[1] > vois[2] > 0.0
    assert math.isclose(vois[0], 1.2 / (0.5 * 4.0), rel_tol=1e-9)
    assert math.isclose(vois[1], 3.0 / (2.0 * 10.0), rel_tol=1e-9)
    assert math.isclose(vois[2], 2.0 / (5.0 * 20.0), rel_tol=1e-9)

    assert [ev.bet_id for ev in receipt_a.selected_bets] == ranked_ids
    assert receipt_a.pruned_bets == []
    assert math.isclose(receipt_a.total_cost_usd, 7.5, rel_tol=1e-9)
    assert math.isclose(receipt_a.total_duration_seconds, 34.0, rel_tol=1e-9)
    assert math.isclose(receipt_a.total_expected_info_gain, 6.2, rel_tol=1e-9)


def test_budget_aware_stopping_enforces_usd_and_seconds_caps() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=3)
    bets = _sample_multi_horizon_bets()

    usd_receipt = planner.rank_engineering_bets(
        bets,
        budget_usd=3.0,
        budget_seconds=100.0,
    )
    assert usd_receipt.total_cost_usd <= 3.0 + 1e-9
    assert usd_receipt.stop_reason == "budget_exhausted"
    assert [ev.bet_id for ev in usd_receipt.selected_bets] == [
        "bet_h1_fast_unit",
        "bet_h2_integration",
    ]
    pruned_by_id = {ev.bet_id: ev for ev in usd_receipt.pruned_bets}
    assert "bet_h3_deep_fuzz" in pruned_by_id
    assert pruned_by_id["bet_h3_deep_fuzz"].pruned is True
    assert pruned_by_id["bet_h3_deep_fuzz"].prune_reason == "budget_exceeded"

    sec_receipt = planner.rank_engineering_bets(
        bets,
        budget_usd=100.0,
        budget_seconds=12.0,
    )
    assert sec_receipt.total_duration_seconds <= 12.0 + 1e-9
    assert sec_receipt.stop_reason == "budget_exhausted"
    assert [ev.bet_id for ev in sec_receipt.selected_bets] == ["bet_h1_fast_unit"]
    sec_pruned = {ev.bet_id: ev for ev in sec_receipt.pruned_bets}
    assert sec_pruned["bet_h2_integration"].pruned is True
    assert sec_pruned["bet_h2_integration"].prune_reason == "budget_exceeded"
    assert sec_pruned["bet_h3_deep_fuzz"].pruned is True
    assert sec_pruned["bet_h3_deep_fuzz"].prune_reason == "budget_exceeded"


def test_dynamic_low_voi_pruning_in_ranking() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=2)
    bets = [
        EngineeringBet(
            bet_id="bet_high_voi",
            horizon=1,
            expected_info_gain=2.0,
            cost_usd=1.0,
            duration_seconds=2.0,
            prior_success_prob=0.5,
        ),
        EngineeringBet(
            bet_id="bet_zero_info",
            horizon=1,
            expected_info_gain=0.0,
            cost_usd=0.5,
            duration_seconds=1.0,
            prior_success_prob=0.5,
        ),
        EngineeringBet(
            bet_id="bet_below_threshold",
            horizon=2,
            expected_info_gain=0.1,
            cost_usd=5.0,
            duration_seconds=10.0,
            prior_success_prob=0.5,
        ),
    ]

    receipt = planner.rank_engineering_bets(
        bets,
        budget_usd=50.0,
        budget_seconds=100.0,
        min_voi_per_dollar_second=0.05,
    )

    assert [ev.bet_id for ev in receipt.selected_bets] == ["bet_high_voi"]
    pruned_by_id = {ev.bet_id: ev for ev in receipt.pruned_bets}
    assert pruned_by_id["bet_zero_info"].pruned is True
    assert pruned_by_id["bet_zero_info"].prune_reason == "non_positive_info_gain"
    assert pruned_by_id["bet_below_threshold"].pruned is True
    assert pruned_by_id["bet_below_threshold"].prune_reason == "below_min_voi_threshold"


def test_prune_low_voi_branches_on_canonical_policy_tree() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI(horizon=2)
    plan_receipt = planner.plan(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=scenario["budget"],
    )
    tree = plan_receipt.policy_tree
    assert tree.branches

    pruned_tree, pruned_paths = planner.prune_low_voi_branches(
        tree,
        min_branch_net_voi=1e6,
    )
    assert len(pruned_paths) >= 1
    assert len(pruned_tree.branches) < len(tree.branches)
    for path in pruned_paths:
        assert isinstance(path, str) and len(path) > 0


def test_design_minimal_experiment_generates_falsifiable_spec() -> None:
    designer = ActiveExperimentDesigner()
    budget_usd = 1.0
    spec = designer.design_minimal_experiment(
        target_id="module_auth_token_validator",
        risk_prob=0.45,
        budget_usd=budget_usd,
        horizon=2,
        domain="security",
    )

    assert isinstance(spec, FalsifiableExperimentSpec)
    assert spec.experiment_id.startswith("exp-")
    assert spec.target_id == "module_auth_token_validator"
    assert spec.hypothesis.strip() != ""
    assert spec.falsification_condition.strip() != ""
    assert spec.cost_estimate <= budget_usd + 1e-12
    assert math.isfinite(spec.expected_voi_lift)
    assert spec.probe_id in {p.probe_id for p in designer.probes}
    assert spec.horizon == 2
    assert spec.domain == "security"

    with pytest.raises(ValueError):
        designer.design_minimal_experiment(target_id="   ", risk_prob=0.4)


def test_bidirectional_runtime_wiring_and_canonical_end_to_end() -> None:
    bets = _sample_multi_horizon_bets()
    planner = BudgetedMultiHorizonVOI(horizon=3)
    designer = ActiveExperimentDesigner()

    from_planner = planner.design_falsifiable_experiments_for_bets(
        bets,
        budget_usd=3.0,
        budget_seconds=60.0,
        domain="ci",
    )
    from_designer = designer.plan_multi_horizon_experiments(
        bets=bets,
        budget_usd=3.0,
        budget_seconds=60.0,
        domain="ci",
    )

    for payload in (from_planner, from_designer):
        ranking = payload["ranking"]
        experiments = payload["experiments"]
        selected_ids = [ev["bet_id"] for ev in ranking["selected_bets"]]
        assert selected_ids == ["bet_h1_fast_unit", "bet_h2_integration"]
        assert len(experiments) == len(selected_ids)
        assert [exp["target_id"] for exp in experiments] == selected_ids
        for exp in experiments:
            assert exp["hypothesis"].strip() != ""
            assert exp["falsification_condition"].strip() != ""
            assert math.isfinite(exp["expected_voi_lift"])

    canonical_check = run_canonical_multi_horizon_check()
    assert canonical_check["passed"] is True
    assert canonical_check["h2_value"] > canonical_check["h1_value"]

    seq_receipt = designer.run_sequential_plan(
        initial_risk_prob=0.55,
        observe_fn=lambda _probe: False,
        domain="ci",
        record_activation=False,
    )
    assert seq_receipt.plan_id
    assert seq_receipt.recommended_decision in {"act", "hold", "escalate"}
    assert math.isfinite(seq_receipt.final_risk_prob)
    assert isinstance(seq_receipt.steps, list)
    assert all(isinstance(p, VerificationProbe) for p in designer.probes)
