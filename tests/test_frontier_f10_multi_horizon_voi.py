"""Behavioral red-team falsification tests for budgeted multi-horizon VOI planning."""

from __future__ import annotations

import json
import math
import random
from typing import Mapping, Sequence

import pytest

from fractalpus.voi_planner.budgeted_multi_horizon_voi import (
    BudgetedMultiHorizonVOI,
    DecisionTreeNode,
    MultiHorizonVOIPlanReceiptV1,
    ProbeSpec,
    TerminalAction,
    canonical_two_stage_diagnostic_scenario,
    run_canonical_multi_horizon_check,
)


def _logsumexp(values: Sequence[float]) -> float:
    max_v = max(values)
    return max_v + math.log(sum(math.exp(v - max_v) for v in values))


def _enumerate_root_to_leaf_paths(
    node: DecisionTreeNode,
    *,
    state_probs: Mapping[str, float],
    actions_by_id: Mapping[str, TerminalAction],
    probes_by_id: Mapping[str, ProbeSpec],
    cum_cost: float = 0.0,
) -> list[tuple[float, float, float, float]]:
    """Return list of (joint_prob, utility, total_cost, path_prob_for_cost) leaves.

    Independently computes exact joint probabilities from the original prior and
    probe likelihoods without trusting the planner's reported beliefs or costs.
    """
    if node.node_type == "terminal":
        assert node.branches == {}
        assert node.probe_cost == pytest.approx(0.0, abs=1e-12)
        action = actions_by_id[node.chosen_action]
        leaves: list[tuple[float, float, float, float]] = []
        for state, prob in state_probs.items():
            if prob > 0.0:
                leaves.append((prob, action.utilities[state], cum_cost, prob))
        return leaves

    assert node.node_type == "probe"
    probe = probes_by_id[node.chosen_action]
    assert node.probe_cost == pytest.approx(probe.cost, abs=1e-12)
    leaves = []
    for outcome, child in node.branches.items():
        next_state_probs = {
            state: prob * probe.outcome_likelihoods[outcome][state]
            for state, prob in state_probs.items()
        }
        outcome_prob = sum(next_state_probs.values())
        assert outcome_prob > 0.0, f"unreachable zero-probability branch {outcome!r} kept"
        leaves.extend(
            _enumerate_root_to_leaf_paths(
                child,
                state_probs=next_state_probs,
                actions_by_id=actions_by_id,
                probes_by_id=probes_by_id,
                cum_cost=cum_cost + probe.cost,
            )
        )
    return leaves


def _ground_truth_tree_costs(
    node: DecisionTreeNode,
    *,
    state_probs: Mapping[str, float],
    probes_by_id: Mapping[str, ProbeSpec],
) -> tuple[float, float]:
    """Return (max_path_cost, expected_path_cost) from an arbitrary subtree."""
    total_prob = sum(state_probs.values())
    if node.node_type == "terminal":
        return (0.0, 0.0)

    probe = probes_by_id[node.chosen_action]
    max_child_cost = 0.0
    exp_child_cost = 0.0
    for outcome, child in node.branches.items():
        next_state_probs = {
            state: prob * probe.outcome_likelihoods[outcome][state]
            for state, prob in state_probs.items()
        }
        outcome_prob = sum(next_state_probs.values())
        child_max, child_exp = _ground_truth_tree_costs(
            child,
            state_probs=next_state_probs,
            probes_by_id=probes_by_id,
        )
        max_child_cost = max(max_child_cost, child_max)
        exp_child_cost += (outcome_prob / total_prob) * child_exp
    return (probe.cost + max_child_cost, probe.cost + exp_child_cost)


def _assert_tree_budget_and_costs(
    node: DecisionTreeNode,
    *,
    state_probs: Mapping[str, float],
    actions_by_id: Mapping[str, TerminalAction],
    probes_by_id: Mapping[str, ProbeSpec],
    root_budget: float,
    cum_cost: float = 0.0,
) -> None:
    """Recursively validate budget safety and reported costs at every node."""
    assert node.max_path_cost <= node.remaining_budget + 1e-12
    assert cum_cost + node.max_path_cost <= root_budget + 1e-12

    gt_max, gt_exp = _ground_truth_tree_costs(
        node, state_probs=state_probs, probes_by_id=probes_by_id
    )
    assert node.max_path_cost == pytest.approx(gt_max, abs=1e-9)
    assert node.expected_path_cost == pytest.approx(gt_exp, abs=1e-9)

    if node.node_type == "terminal":
        assert node.chosen_action in actions_by_id
        assert node.branches == {}
        assert cum_cost <= root_budget + 1e-12
        return

    assert node.node_type == "probe"
    probe = probes_by_id[node.chosen_action]
    assert probe.cost <= node.remaining_budget + 1e-12
    for outcome, child in node.branches.items():
        next_state_probs = {
            state: prob * probe.outcome_likelihoods[outcome][state]
            for state, prob in state_probs.items()
        }
        assert sum(next_state_probs.values()) > 0.0
        _assert_tree_budget_and_costs(
            child,
            state_probs=next_state_probs,
            actions_by_id=actions_by_id,
            probes_by_id=probes_by_id,
            root_budget=root_budget,
            cum_cost=cum_cost + probe.cost,
        )


def _exact_cara_ce(
    node: DecisionTreeNode,
    *,
    prior: Mapping[str, float],
    actions: Sequence[TerminalAction],
    probes: Sequence[ProbeSpec],
    gamma: float,
) -> float:
    """Compute -(1/gamma) * ln(E[exp(-gamma * (U - C))]) over all leaf paths."""
    actions_by_id = {a.action_id: a for a in actions}
    probes_by_id = {p.probe_id: p for p in probes}
    leaves = _enumerate_root_to_leaf_paths(
        node,
        state_probs=prior,
        actions_by_id=actions_by_id,
        probes_by_id=probes_by_id,
    )
    prob_sum = sum(p for p, _, _, _ in leaves)
    assert prob_sum == pytest.approx(1.0, abs=1e-9)
    log_terms = [math.log(p) - gamma * (u - c) for p, u, c, _ in leaves if p > 0.0]
    return -(1.0 / gamma) * _logsumexp(log_terms)


def _exact_linear_ev(
    node: DecisionTreeNode,
    *,
    prior: Mapping[str, float],
    actions: Sequence[TerminalAction],
    probes: Sequence[ProbeSpec],
) -> float:
    actions_by_id = {a.action_id: a for a in actions}
    probes_by_id = {p.probe_id: p for p in probes}
    leaves = _enumerate_root_to_leaf_paths(
        node,
        state_probs=prior,
        actions_by_id=actions_by_id,
        probes_by_id=probes_by_id,
    )
    return sum(p * (u - c) for p, u, c, _ in leaves)


def _three_stage_diagnostic_scenario() -> dict[str, object]:
    """Scenario where V(H=3) > V(H=2) > V(H=1) >= V(H=0) strictly."""
    return {
        "prior": {"good": 0.15, "bad": 0.85},
        "actions": [
            TerminalAction("deploy", {"good": 200.0, "bad": -250.0}),
            TerminalAction("abort", {"good": 0.0, "bad": 0.0}),
        ],
        "probes": [
            ProbeSpec(
                probe_id="p1_triage",
                cost=1.0,
                outcome_likelihoods={
                    "flag": {"good": 0.90, "bad": 0.20},
                    "clear": {"good": 0.10, "bad": 0.80},
                },
            ),
            ProbeSpec(
                probe_id="p2_screen",
                cost=4.0,
                outcome_likelihoods={
                    "flag": {"good": 0.90, "bad": 0.20},
                    "clear": {"good": 0.10, "bad": 0.80},
                },
            ),
            ProbeSpec(
                probe_id="p3_confirm",
                cost=20.0,
                outcome_likelihoods={
                    "flag": {"good": 0.95, "bad": 0.05},
                    "clear": {"good": 0.05, "bad": 0.95},
                },
            ),
        ],
        "budget": 30.0,
    }


def _make_random_scenario(rng: random.Random) -> dict[str, object]:
    n_states = rng.randint(2, 3)
    states = [f"s{i}" for i in range(n_states)]
    raw_prior = [rng.uniform(0.1, 2.0) for _ in range(n_states)]
    total_prior = sum(raw_prior)
    prior = {s: p / total_prior for s, p in zip(states, raw_prior)}

    n_actions = rng.randint(2, 3)
    actions = [
        TerminalAction(
            action_id=f"a{i}",
            utilities={s: round(rng.uniform(-120.0, 140.0), 2) for s in states},
        )
        for i in range(n_actions)
    ]

    n_probes = rng.randint(2, 4)
    probes: list[ProbeSpec] = []
    for p_idx in range(n_probes):
        n_outcomes = rng.randint(2, 3)
        outcomes = [f"o{o}" for o in range(n_outcomes)]
        # Build P(outcome | state) per state and normalize each column.
        likelihoods: dict[str, dict[str, float]] = {o: {} for o in outcomes}
        for s in states:
            weights = [rng.uniform(0.05, 1.5) for _ in outcomes]
            wsum = sum(weights)
            for o, w in zip(outcomes, weights):
                likelihoods[o][s] = w / wsum
        probes.append(
            ProbeSpec(
                probe_id=f"p{p_idx}",
                cost=round(rng.uniform(0.5, 18.0), 2),
                outcome_likelihoods=likelihoods,
            )
        )

    budget = round(rng.uniform(5.0, 35.0), 2)
    return {
        "prior": prior,
        "actions": actions,
        "probes": probes,
        "budget": budget,
    }


# ---------------------------------------------------------------------------
# 1. Multi-Horizon Beats Myopic Greedy
# ---------------------------------------------------------------------------


def test_canonical_two_stage_beats_myopic_greedy() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI()

    r1 = planner.plan(**scenario, horizon=1)
    assert r1.root_action_type == "terminal"
    assert r1.root_action == "hold"
    assert r1.expected_net_value == pytest.approx(0.0, abs=1e-9)
    assert r1.baseline_no_probe_value == pytest.approx(0.0, abs=1e-9)
    assert r1.myopic_expected_net_value == pytest.approx(0.0, abs=1e-9)
    assert r1.lookahead_gain_over_myopic == pytest.approx(0.0, abs=1e-9)
    assert r1.max_plan_cost == pytest.approx(0.0, abs=1e-9)
    assert r1.expected_plan_cost == pytest.approx(0.0, abs=1e-9)

    r2 = planner.plan(**scenario, horizon=2)
    assert r2.schema_version == "MultiHorizonVOIPlanReceiptV1"
    assert r2.root_action_type == "probe"
    assert r2.root_action == "probe_fast_screen"
    assert r2.expected_net_value == pytest.approx(4.60, abs=1e-9)
    assert r2.baseline_no_probe_value == pytest.approx(0.0, abs=1e-9)
    assert r2.myopic_expected_net_value == pytest.approx(0.0, abs=1e-9)
    assert r2.net_voi == pytest.approx(4.60, abs=1e-9)
    assert r2.lookahead_gain_over_myopic == pytest.approx(4.60, abs=1e-9)
    assert r2.max_plan_cost == pytest.approx(27.0, abs=1e-9)
    assert r2.expected_plan_cost == pytest.approx(11.50, abs=1e-9)

    root = r2.policy_tree
    assert set(root.branches.keys()) == {"clear", "flag"}

    clear_node = root.branches["clear"]
    assert clear_node.node_type == "terminal"
    assert clear_node.chosen_action == "hold"

    flag_node = root.branches["flag"]
    assert flag_node.node_type == "probe"
    assert flag_node.chosen_action == "probe_deep_audit"
    assert flag_node.branches["confirm"].node_type == "terminal"
    assert flag_node.branches["confirm"].chosen_action == "ship"
    assert flag_node.branches["reject"].node_type == "terminal"
    assert flag_node.branches["reject"].chosen_action == "hold"

    # Cross-check reported expected value against direct path enumeration.
    assert _exact_linear_ev(
        r2.policy_tree,
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
    ) == pytest.approx(4.60, abs=1e-9)


def test_run_canonical_multi_horizon_check_passes() -> None:
    result = run_canonical_multi_horizon_check()
    assert result["passed"] is True
    assert result["violations"] == []
    assert result["h1_value"] == pytest.approx(0.0, abs=1e-9)
    assert result["h2_value"] == pytest.approx(4.60, abs=1e-9)
    assert result["h3_value"] >= result["h2_value"] - 1e-12
    assert result["lookahead_gain"] == pytest.approx(4.60, abs=1e-9)
    assert result["max_plan_cost"] == pytest.approx(27.0, abs=1e-9)
    assert result["max_plan_cost"] <= result["budget"] + 1e-12
    assert isinstance(result["receipt_h2"], dict)
    json.dumps(result)


# ---------------------------------------------------------------------------
# 2. Strict Horizon Monotonicity (H=0 -> H=1 -> H=2 -> H=3)
# ---------------------------------------------------------------------------


def test_horizon_monotonicity_canonical_scenario() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI()
    receipts = planner.compare_horizons(**scenario, horizons=(0, 1, 2, 3))
    vals = [receipts[h].expected_net_value for h in (0, 1, 2, 3)]
    assert vals[0] <= vals[1] + 1e-12
    assert vals[1] < vals[2]
    assert vals[2] <= vals[3] + 1e-12
    for h, receipt in receipts.items():
        assert receipt.horizon == h
        assert receipt.net_voi >= -1e-12
        if h >= 1:
            assert receipt.lookahead_gain_over_myopic >= -1e-12


def test_three_stage_strict_horizon_monotonicity() -> None:
    scenario = _three_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI()
    receipts = planner.compare_horizons(**scenario, horizons=(0, 1, 2, 3))
    v0, v1, v2, v3 = (receipts[h].expected_net_value for h in (0, 1, 2, 3))
    assert v1 >= v0 - 1e-12
    assert v2 > v1
    assert v3 > v2

    # Independently confirm expected value matches direct tree enumeration.
    for h in (0, 1, 2, 3):
        ev = _exact_linear_ev(
            receipts[h].policy_tree,
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
        )
        assert receipts[h].expected_net_value == pytest.approx(ev, abs=1e-9)


@pytest.mark.parametrize("seed", [7, 19, 42, 101, 2025, 31415])
def test_horizon_monotonicity_randomized_linear_scenarios(seed: int) -> None:
    rng = random.Random(seed)
    scenario = _make_random_scenario(rng)
    planner = BudgetedMultiHorizonVOI(risk_aversion=0.0, allow_repeat_probes=False)
    receipts = planner.compare_horizons(**scenario, horizons=(0, 1, 2, 3))

    prev = -math.inf
    for h in (0, 1, 2, 3):
        rec = receipts[h]
        assert rec.expected_net_value >= prev - 1e-9
        ev = _exact_linear_ev(
            rec.policy_tree,
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
        )
        assert rec.expected_net_value == pytest.approx(ev, abs=1e-7)
        assert rec.max_plan_cost <= scenario["budget"] + 1e-12
        prev = rec.expected_net_value


@pytest.mark.parametrize("gamma", [0.005, 0.02, 0.05])
def test_cara_monotonicity_and_exact_path_enumeration_ce(gamma: float) -> None:
    scenarios = [
        canonical_two_stage_diagnostic_scenario(),
        _three_stage_diagnostic_scenario(),
        _make_random_scenario(random.Random(1337)),
        _make_random_scenario(random.Random(9001)),
    ]
    planner = BudgetedMultiHorizonVOI(risk_aversion=gamma, allow_repeat_probes=False)
    for scenario in scenarios:
        receipts = planner.compare_horizons(**scenario, horizons=(0, 1, 2, 3))
        prev = -math.inf
        for h in (0, 1, 2, 3):
            rec = receipts[h]
            assert rec.risk_aversion == pytest.approx(gamma, abs=1e-12)
            assert rec.expected_net_value >= prev - 1e-9
            exact_ce = _exact_cara_ce(
                rec.policy_tree,
                prior=scenario["prior"],
                actions=scenario["actions"],
                probes=scenario["probes"],
                gamma=gamma,
            )
            assert rec.expected_net_value == pytest.approx(exact_ce, abs=1e-7)
            assert rec.max_plan_cost <= scenario["budget"] + 1e-12
            prev = rec.expected_net_value


# ---------------------------------------------------------------------------
# 3. Strict Budget Enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("budget", [0.0, 1.99, 2.0, 10.0, 26.99, 27.0, 30.0, 100.0])
def test_strict_budget_enforcement_and_recursive_cost_audit(budget: float) -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    actions_by_id = {a.action_id: a for a in scenario["actions"]}
    probes_by_id = {p.probe_id: p for p in scenario["probes"]}
    planner = BudgetedMultiHorizonVOI()

    for h in (0, 1, 2, 3):
        rec = planner.plan(
            prior=scenario["prior"],
            actions=scenario["actions"],
            probes=scenario["probes"],
            budget=budget,
            horizon=h,
        )
        assert rec.budget == pytest.approx(budget, abs=1e-12)
        assert rec.max_plan_cost <= budget + 1e-12
        _assert_tree_budget_and_costs(
            rec.policy_tree,
            state_probs=scenario["prior"],
            actions_by_id=actions_by_id,
            probes_by_id=probes_by_id,
            root_budget=budget,
        )
        assert rec.max_plan_cost == pytest.approx(rec.policy_tree.max_path_cost, abs=1e-9)
        assert rec.expected_plan_cost == pytest.approx(
            rec.policy_tree.expected_path_cost, abs=1e-9
        )

    # Specifically verify the sharp threshold at 27.0 on the canonical scenario.
    r2 = planner.plan(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=budget,
        horizon=2,
    )
    if budget < 27.0 - 1e-12:
        assert r2.expected_net_value == pytest.approx(0.0, abs=1e-9)
        assert r2.root_action_type == "terminal"
    else:
        assert r2.expected_net_value == pytest.approx(4.60, abs=1e-9)
        assert r2.root_action == "probe_fast_screen"


# ---------------------------------------------------------------------------
# 4. Input Validation & Edge Cases
# ---------------------------------------------------------------------------


def test_input_validation_rejects_invalid_specs_and_plans() -> None:
    # TerminalAction validation
    with pytest.raises(ValueError):
        TerminalAction("", {"a": 1.0})
    with pytest.raises(ValueError):
        TerminalAction("ok", {})
    with pytest.raises(ValueError):
        TerminalAction("ok", {"a": math.nan})
    with pytest.raises(ValueError):
        TerminalAction("ok", {"a": math.inf})
    with pytest.raises(ValueError):
        TerminalAction("ok", {"a": True})  # type: ignore[dict-item]

    # ProbeSpec validation
    with pytest.raises(ValueError):
        ProbeSpec("", 1.0, {"o1": {"s1": 1.0}})
    with pytest.raises(ValueError):
        ProbeSpec("p", -0.1, {"o1": {"s1": 1.0}})
    with pytest.raises(ValueError):
        ProbeSpec("p", math.nan, {"o1": {"s1": 1.0}})
    with pytest.raises(ValueError):
        ProbeSpec("p", True, {"o1": {"s1": 1.0}})  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ProbeSpec("p", 1.0, {})
    with pytest.raises(ValueError):
        ProbeSpec("p", 1.0, {"o1": {"s1": -0.2}, "o2": {"s1": 1.2}})
    with pytest.raises(ValueError):
        ProbeSpec("p", 1.0, {"o1": {"s1": 0.4}, "o2": {"s1": 0.4}})
    with pytest.raises(ValueError):
        ProbeSpec("p", 1.0, {"o1": {"s1": math.nan}})

    # Planner constructor validation
    with pytest.raises(ValueError):
        BudgetedMultiHorizonVOI(horizon=-1)
    with pytest.raises(ValueError):
        BudgetedMultiHorizonVOI(horizon=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        BudgetedMultiHorizonVOI(risk_aversion=-0.5)
    with pytest.raises(ValueError):
        BudgetedMultiHorizonVOI(risk_aversion=math.inf)
    with pytest.raises(ValueError):
        BudgetedMultiHorizonVOI(risk_aversion=False)  # type: ignore[arg-type]

    # plan() validation
    planner = BudgetedMultiHorizonVOI()
    actions = [TerminalAction("hold", {"s1": 0.0, "s2": 0.0})]
    probes = [
        ProbeSpec(
            "p",
            1.0,
            {"o1": {"s1": 0.5, "s2": 0.5}, "o2": {"s1": 0.5, "s2": 0.5}},
        )
    ]

    with pytest.raises(ValueError):
        planner.plan(prior={}, actions=actions, probes=probes, budget=10.0)
    with pytest.raises(ValueError):
        planner.plan(prior={"s1": 0.6, "s2": 0.6}, actions=actions, probes=probes, budget=10.0)
    with pytest.raises(ValueError):
        planner.plan(prior={"s1": -0.2, "s2": 1.2}, actions=actions, probes=probes, budget=10.0)
    with pytest.raises(ValueError):
        planner.plan(prior={"s1": math.nan, "s2": 1.0}, actions=actions, probes=probes, budget=10.0)
    with pytest.raises(ValueError):
        planner.plan(prior={"s1": 0.5, "s2": 0.5}, actions=[], probes=probes, budget=10.0)
    with pytest.raises(ValueError):
        planner.plan(prior={"s1": 0.5, "s2": 0.5}, actions=actions, probes=probes, budget=-1.0)
    with pytest.raises(ValueError):
        planner.plan(prior={"s1": 0.5, "s2": 0.5}, actions=actions, probes=probes, budget=math.nan)


def test_empty_probes_returns_terminal_action() -> None:
    planner = BudgetedMultiHorizonVOI(horizon=3)
    rec = planner.plan(
        prior={"a": 0.3, "b": 0.7},
        actions=[
            TerminalAction("act1", {"a": 10.0, "b": 0.0}),
            TerminalAction("act2", {"a": 0.0, "b": 10.0}),
        ],
        probes=[],
        budget=50.0,
    )
    assert rec.root_action_type == "terminal"
    assert rec.root_action == "act2"
    assert rec.expected_net_value == pytest.approx(7.0, abs=1e-9)
    assert rec.net_voi == pytest.approx(0.0, abs=1e-9)
    assert rec.max_plan_cost == pytest.approx(0.0, abs=1e-9)
    assert rec.expected_plan_cost == pytest.approx(0.0, abs=1e-9)


def test_deterministic_receipt_id_and_json_serializability() -> None:
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI()

    rec_a = planner.plan(**scenario, horizon=2)
    rec_b = planner.plan(**scenario, horizon=2)
    assert isinstance(rec_a, MultiHorizonVOIPlanReceiptV1)
    assert rec_a.receipt_id == rec_b.receipt_id
    assert len(rec_a.receipt_id) == 64

    rec_diff_horizon = planner.plan(**scenario, horizon=1)
    assert rec_diff_horizon.receipt_id != rec_a.receipt_id

    rec_diff_budget = planner.plan(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=28.0,
        horizon=2,
    )
    assert rec_diff_budget.receipt_id != rec_a.receipt_id

    dumped = json.dumps(rec_a.to_dict())
    roundtrip = json.loads(dumped)
    assert roundtrip["receipt_id"] == rec_a.receipt_id
    assert roundtrip["policy_tree"]["chosen_action"] == "probe_fast_screen"

    tree_dumped = json.dumps(rec_a.policy_tree.to_dict())
    assert json.loads(tree_dumped)["node_type"] == "probe"


def test_zero_probability_outcomes_skipped_without_division_by_zero() -> None:
    # State "impossible" has prior 0.0; outcome "ghost" only occurs in that state.
    prior = {"real_a": 0.4, "real_b": 0.6, "impossible": 0.0}
    actions = [
        TerminalAction("pick_a", {"real_a": 100.0, "real_b": -50.0, "impossible": 0.0}),
        TerminalAction("pick_b", {"real_a": -50.0, "real_b": 100.0, "impossible": 0.0}),
    ]
    probes = [
        ProbeSpec(
            probe_id="perfect_on_real",
            cost=5.0,
            outcome_likelihoods={
                "obs_a": {"real_a": 1.0, "real_b": 0.0, "impossible": 0.0},
                "obs_b": {"real_a": 0.0, "real_b": 1.0, "impossible": 0.0},
                "ghost": {"real_a": 0.0, "real_b": 0.0, "impossible": 1.0},
            },
        )
    ]
    planner = BudgetedMultiHorizonVOI(horizon=2)
    rec = planner.plan(prior=prior, actions=actions, probes=probes, budget=20.0)
    assert rec.root_action == "perfect_on_real"
    assert "ghost" not in rec.policy_tree.branches
    assert set(rec.policy_tree.branches.keys()) == {"obs_a", "obs_b"}
    assert rec.expected_net_value == pytest.approx(95.0, abs=1e-9)
    _assert_tree_budget_and_costs(
        rec.policy_tree,
        state_probs=prior,
        actions_by_id={a.action_id: a for a in actions},
        probes_by_id={p.probe_id: p for p in probes},
        root_budget=20.0,
    )


def test_allow_repeat_probes_false_vs_true() -> None:
    prior = {"pass": 0.30, "fail": 0.70}
    actions = [
        TerminalAction("ship", {"pass": 100.0, "fail": -100.0}),
        TerminalAction("hold", {"pass": 0.0, "fail": 0.0}),
    ]
    noisy_probe = [
        ProbeSpec(
            probe_id="noisy_check",
            cost=2.0,
            outcome_likelihoods={
                "pos": {"pass": 0.80, "fail": 0.25},
                "neg": {"pass": 0.20, "fail": 0.75},
            },
        )
    ]

    no_repeat = BudgetedMultiHorizonVOI(horizon=2, allow_repeat_probes=False).plan(
        prior=prior, actions=actions, probes=noisy_probe, budget=20.0
    )
    allow_repeat = BudgetedMultiHorizonVOI(horizon=2, allow_repeat_probes=True).plan(
        prior=prior, actions=actions, probes=noisy_probe, budget=20.0
    )

    assert allow_repeat.expected_net_value > no_repeat.expected_net_value
    assert no_repeat.max_plan_cost <= 2.0 + 1e-12
    assert allow_repeat.max_plan_cost == pytest.approx(4.0, abs=1e-9)
    assert allow_repeat.root_action == "noisy_check"
    assert any(
        child.node_type == "probe" and child.chosen_action == "noisy_check"
        for child in allow_repeat.policy_tree.branches.values()
    )
