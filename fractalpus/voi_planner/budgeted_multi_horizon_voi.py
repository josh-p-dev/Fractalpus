"""Budgeted multi-horizon Value of Information (VOI) expectimax planner.

Pure Python 3.10+ stdlib implementation supporting both risk-neutral (linear)
and Constant Absolute Risk Aversion (CARA) utility objectives, exact worst-case
budget enforcement, Blackwell horizon monotonicity, memoized backward induction,
and deterministic content-addressed plan receipts.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_PROB_SUM_TOL = 1e-6
_BUDGET_EPS = 1e-12
_TIE_EPS = 1e-12
_ZERO_PROB_EPS = 1e-15


def _validate_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (not bool)")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _validate_non_negative_float(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result!r}")
    return result


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a non-negative int (not bool)")  # noqa: TRY004
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def _validate_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a positive int (not bool)")
    if value < 1:
        raise ValueError(f"{name} must be >= 1, got {value!r}")
    return value


def _validate_probability(value: Any, name: str) -> float:
    result = _validate_finite_float(value, name)
    if result < 0.0 or result > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {result!r}")
    return result


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_hex(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _cara_certainty_equivalent(
    weighted_values: Sequence[tuple[float, float]],
    risk_aversion: float,
) -> float:
    """Compute -(1/gamma) * ln(sum_i w_i * exp(-gamma * v_i)) stably."""
    if not weighted_values:
        raise ValueError("weighted_values must be non-empty")
    if risk_aversion == 0.0:
        return sum(w * v for w, v in weighted_values)
    # Shift by maximum exponent for numerical stability.
    exponents = [-risk_aversion * v for _, v in weighted_values]
    max_exp = max(exponents)
    scaled_sum = 0.0
    for (w, _), exp_val in zip(weighted_values, exponents):
        if w > 0.0:
            scaled_sum += w * math.exp(exp_val - max_exp)
    if scaled_sum <= 0.0 or not math.isfinite(scaled_sum):
        raise ValueError("CARA log-sum-exp produced non-positive or non-finite sum")
    return -(max_exp + math.log(scaled_sum)) / risk_aversion


@dataclass(frozen=True)
class TerminalAction:
    """A terminal decision with state-dependent finite utilities."""

    action_id: str
    utilities: dict[str, float]

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.action_id, "action_id")
        if not isinstance(self.utilities, Mapping) or not self.utilities:
            raise ValueError("utilities must be a non-empty mapping")
        normalized: dict[str, float] = {}
        for state, utility in self.utilities.items():
            s = _validate_non_empty_str(state, "utility state")
            normalized[s] = _validate_finite_float(utility, f"utilities[{s!r}]")
        object.__setattr__(self, "utilities", normalized)


@dataclass(frozen=True)
class ProbeSpec:
    """Specification of an information-gathering probe and its likelihood model."""

    probe_id: str
    cost: float
    outcome_likelihoods: dict[str, dict[str, float]]
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.probe_id, "probe_id")
        cost_val = _validate_non_negative_float(self.cost, "cost")
        object.__setattr__(self, "cost", cost_val)

        if not isinstance(self.outcome_likelihoods, Mapping) or not self.outcome_likelihoods:
            raise ValueError("outcome_likelihoods must be a non-empty mapping")

        normalized_likelihoods: dict[str, dict[str, float]] = {}
        states_seen: set[str] = set()
        for outcome_id, state_probs in self.outcome_likelihoods.items():
            oid = _validate_non_empty_str(outcome_id, "outcome_id")
            if not isinstance(state_probs, Mapping) or not state_probs:
                raise ValueError(f"outcome_likelihoods[{oid!r}] must be a non-empty mapping")
            normalized_states: dict[str, float] = {}
            for state, prob in state_probs.items():
                s = _validate_non_empty_str(state, f"outcome_likelihoods[{oid!r}] state")
                p = _validate_non_negative_float(
                    prob, f"outcome_likelihoods[{oid!r}][{s!r}]"
                )
                normalized_states[s] = p
                states_seen.add(s)
            normalized_likelihoods[oid] = normalized_states

        for state in sorted(states_seen):
            total = sum(
                state_map.get(state, 0.0) for state_map in normalized_likelihoods.values()
            )
            if abs(total - 1.0) > _PROB_SUM_TOL:
                raise ValueError(
                    f"probe {self.probe_id!r} outcome likelihoods for state {state!r} "
                    f"must sum to 1.0 within {_PROB_SUM_TOL}, got {total!r}"
                )

        object.__setattr__(self, "outcome_likelihoods", normalized_likelihoods)
        object.__setattr__(self, "metadata", dict(self.metadata))


@dataclass(frozen=True)
class DecisionTreeNode:
    """Node in the optimal budgeted multi-horizon VOI policy tree."""

    node_type: str
    belief: dict[str, float]
    remaining_budget: float
    remaining_horizon: int
    expected_net_value: float
    chosen_action: str
    probe_cost: float
    max_path_cost: float
    expected_path_cost: float
    branches: dict[str, DecisionTreeNode]

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_type": self.node_type,
            "belief": {k: self.belief[k] for k in sorted(self.belief)},
            "remaining_budget": self.remaining_budget,
            "remaining_horizon": self.remaining_horizon,
            "expected_net_value": self.expected_net_value,
            "chosen_action": self.chosen_action,
            "probe_cost": self.probe_cost,
            "max_path_cost": self.max_path_cost,
            "expected_path_cost": self.expected_path_cost,
            "branches": {
                k: self.branches[k].to_dict() for k in sorted(self.branches)
            },
        }


@dataclass(frozen=True)
class MultiHorizonVOIPlanReceiptV1:
    """Immutable, content-addressed receipt for a multi-horizon VOI plan."""

    horizon: int
    budget: float
    risk_aversion: float
    baseline_no_probe_value: float
    expected_net_value: float
    net_voi: float
    myopic_expected_net_value: float
    lookahead_gain_over_myopic: float
    max_plan_cost: float
    expected_plan_cost: float
    root_action: str
    root_action_type: str
    policy_tree: DecisionTreeNode
    nodes_evaluated: int
    receipt_id: str
    schema_version: str = "MultiHorizonVOIPlanReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "horizon": self.horizon,
            "budget": self.budget,
            "risk_aversion": self.risk_aversion,
            "baseline_no_probe_value": self.baseline_no_probe_value,
            "expected_net_value": self.expected_net_value,
            "net_voi": self.net_voi,
            "myopic_expected_net_value": self.myopic_expected_net_value,
            "lookahead_gain_over_myopic": self.lookahead_gain_over_myopic,
            "max_plan_cost": self.max_plan_cost,
            "expected_plan_cost": self.expected_plan_cost,
            "root_action": self.root_action,
            "root_action_type": self.root_action_type,
            "policy_tree": self.policy_tree.to_dict(),
            "nodes_evaluated": self.nodes_evaluated,
        }


@dataclass(frozen=True)
class EngineeringBet:
    """Candidate engineering bet evaluated for multi-horizon VOI ranking."""

    bet_id: str
    horizon: int
    expected_info_gain: float
    cost_usd: float
    duration_seconds: float
    prior_success_prob: float = 0.5
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.bet_id, "bet_id")
        object.__setattr__(self, "horizon", _validate_positive_int(self.horizon, "horizon"))
        object.__setattr__(
            self,
            "expected_info_gain",
            _validate_non_negative_float(self.expected_info_gain, "expected_info_gain"),
        )
        object.__setattr__(
            self,
            "cost_usd",
            _validate_non_negative_float(self.cost_usd, "cost_usd"),
        )
        object.__setattr__(
            self,
            "duration_seconds",
            _validate_non_negative_float(self.duration_seconds, "duration_seconds"),
        )
        object.__setattr__(
            self,
            "prior_success_prob",
            _validate_probability(self.prior_success_prob, "prior_success_prob"),
        )
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "bet_id": self.bet_id,
            "horizon": self.horizon,
            "expected_info_gain": self.expected_info_gain,
            "cost_usd": self.cost_usd,
            "duration_seconds": self.duration_seconds,
            "prior_success_prob": self.prior_success_prob,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class RankedBetEvaluation:
    """Evaluation outcome for a single engineering bet under VOI ranking."""

    bet_id: str
    horizon: int
    expected_info_gain: float
    cost_usd: float
    duration_seconds: float
    voi_per_dollar: float
    voi_per_second: float
    voi_per_dollar_second: float
    pruned: bool
    prune_reason: str
    selected: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "bet_id": self.bet_id,
            "horizon": self.horizon,
            "expected_info_gain": self.expected_info_gain,
            "cost_usd": self.cost_usd,
            "duration_seconds": self.duration_seconds,
            "voi_per_dollar": self.voi_per_dollar,
            "voi_per_second": self.voi_per_second,
            "voi_per_dollar_second": self.voi_per_dollar_second,
            "pruned": self.pruned,
            "prune_reason": self.prune_reason,
            "selected": self.selected,
        }


@dataclass(frozen=True)
class MultiHorizonBetRankingReceipt:
    """Immutable, content-addressed receipt for multi-horizon engineering bet ranking."""

    budget_usd: float
    budget_seconds: float | None
    min_voi_per_dollar_second: float
    ranked_bets: list[RankedBetEvaluation]
    selected_bets: list[RankedBetEvaluation]
    pruned_bets: list[RankedBetEvaluation]
    total_cost_usd: float
    total_duration_seconds: float
    total_expected_info_gain: float
    stop_reason: str
    receipt_id: str
    schema_version: str = "MultiHorizonBetRankingReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "budget_usd": self.budget_usd,
            "budget_seconds": self.budget_seconds,
            "min_voi_per_dollar_second": self.min_voi_per_dollar_second,
            "ranked_bets": [ev.to_dict() for ev in self.ranked_bets],
            "selected_bets": [ev.to_dict() for ev in self.selected_bets],
            "pruned_bets": [ev.to_dict() for ev in self.pruned_bets],
            "total_cost_usd": self.total_cost_usd,
            "total_duration_seconds": self.total_duration_seconds,
            "total_expected_info_gain": self.total_expected_info_gain,
            "stop_reason": self.stop_reason,
        }


class BudgetedMultiHorizonVOI:
    """Exact backward-induction expectimax planner for budgeted sequential VOI."""

    def __init__(
        self,
        *,
        horizon: int = 2,
        risk_aversion: float = 0.0,
        allow_repeat_probes: bool = False,
    ) -> None:
        self.horizon = _validate_non_negative_int(horizon, "horizon")
        self.risk_aversion = _validate_non_negative_float(risk_aversion, "risk_aversion")
        if not isinstance(allow_repeat_probes, bool):
            raise ValueError("allow_repeat_probes must be a bool")  # noqa: TRY004
        self.allow_repeat_probes = allow_repeat_probes

    def _validate_inputs(
        self,
        prior: Mapping[str, float],
        actions: Sequence[TerminalAction],
        probes: Sequence[ProbeSpec],
        budget: float,
        horizon: int,
    ) -> tuple[list[str], dict[str, float], list[TerminalAction], list[ProbeSpec], float, int]:
        if not isinstance(prior, Mapping) or not prior:
            raise ValueError("prior must be a non-empty mapping")

        normalized_prior: dict[str, float] = {}
        for state, prob in prior.items():
            s = _validate_non_empty_str(state, "prior state")
            normalized_prior[s] = _validate_non_negative_float(prob, f"prior[{s!r}]")

        prior_sum = sum(normalized_prior.values())
        if abs(prior_sum - 1.0) > _PROB_SUM_TOL:
            raise ValueError(
                f"prior probabilities must sum to 1.0 within {_PROB_SUM_TOL}, got {prior_sum!r}"
            )
        states = sorted(normalized_prior)
        normalized_prior = {s: normalized_prior[s] / prior_sum for s in states}

        if not actions:
            raise ValueError("actions must be non-empty")
        seen_action_ids: set[str] = set()
        validated_actions: list[TerminalAction] = []
        for action in actions:
            if not isinstance(action, TerminalAction):
                raise ValueError("all actions must be TerminalAction instances")  # noqa: TRY004
            if action.action_id in seen_action_ids:
                raise ValueError(f"duplicate action_id: {action.action_id!r}")
            seen_action_ids.add(action.action_id)
            missing = [s for s in states if s not in action.utilities]
            if missing:
                raise ValueError(
                    f"action {action.action_id!r} missing utilities for states: {missing}"
                )
            validated_actions.append(action)
        validated_actions.sort(key=lambda a: a.action_id)

        seen_probe_ids: set[str] = set()
        validated_probes: list[ProbeSpec] = []
        for probe in probes:
            if not isinstance(probe, ProbeSpec):
                raise ValueError("all probes must be ProbeSpec instances")  # noqa: TRY004
            if probe.probe_id in seen_probe_ids:
                raise ValueError(f"duplicate probe_id: {probe.probe_id!r}")
            seen_probe_ids.add(probe.probe_id)
            for s in states:
                total = sum(
                    state_map.get(s, 0.0)
                    for state_map in probe.outcome_likelihoods.values()
                )
                if abs(total - 1.0) > _PROB_SUM_TOL:
                    raise ValueError(
                        f"probe {probe.probe_id!r} likelihoods for prior state {s!r} "
                        f"must sum to 1.0 within {_PROB_SUM_TOL}, got {total!r}"
                    )
            validated_probes.append(probe)
        validated_probes.sort(key=lambda p: p.probe_id)

        validated_budget = _validate_non_negative_float(budget, "budget")
        validated_horizon = _validate_non_negative_int(horizon, "horizon")
        return (
            states,
            normalized_prior,
            validated_actions,
            validated_probes,
            validated_budget,
            validated_horizon,
        )

    def _best_terminal(
        self,
        states: Sequence[str],
        belief: Mapping[str, float],
        actions: Sequence[TerminalAction],
        remaining_budget: float,
        remaining_horizon: int,
    ) -> DecisionTreeNode:
        best_action: TerminalAction | None = None
        best_value = -math.inf

        for action in actions:
            weighted_vals = [
                (belief[s], action.utilities[s])
                for s in states
                if belief[s] > 0.0
            ]
            value = _cara_certainty_equivalent(weighted_vals, self.risk_aversion)
            if best_action is None or value > best_value + _TIE_EPS or (
                abs(value - best_value) <= _TIE_EPS
                and action.action_id < best_action.action_id
            ):
                best_action = action
                best_value = value

        assert best_action is not None
        return DecisionTreeNode(
            node_type="terminal",
            belief={s: belief[s] for s in states},
            remaining_budget=remaining_budget,
            remaining_horizon=remaining_horizon,
            expected_net_value=best_value,
            chosen_action=best_action.action_id,
            probe_cost=0.0,
            max_path_cost=0.0,
            expected_path_cost=0.0,
            branches={},
        )

    def _solve(
        self,
        *,
        states: Sequence[str],
        prior: dict[str, float],
        actions: Sequence[TerminalAction],
        probes: Sequence[ProbeSpec],
        budget: float,
        horizon: int,
        memo: dict[tuple[tuple[float, ...], float, int, int], DecisionTreeNode] | None = None,
    ) -> tuple[DecisionTreeNode, int]:
        if memo is None:
            memo = {}
        nodes_evaluated = 0
        outcome_names = [sorted(probe.outcome_likelihoods.keys()) for probe in probes]

        def recurse(
            belief: dict[str, float],
            remaining_budget: float,
            remaining_horizon: int,
            used_mask: int,
        ) -> DecisionTreeNode:
            nonlocal nodes_evaluated
            rounded_belief = tuple(round(belief[s], 12) for s in states)
            rounded_budget = round(max(0.0, remaining_budget), 9)
            cache_key = (rounded_belief, rounded_budget, remaining_horizon, used_mask)
            cached = memo.get(cache_key)
            if cached is not None:
                return cached

            nodes_evaluated += 1
            best_node = self._best_terminal(
                states=states,
                belief=belief,
                actions=actions,
                remaining_budget=remaining_budget,
                remaining_horizon=remaining_horizon,
            )

            if remaining_horizon > 0:
                for idx, probe in enumerate(probes):
                    if not self.allow_repeat_probes and (used_mask & (1 << idx)):
                        continue
                    if probe.cost > remaining_budget + _BUDGET_EPS:
                        continue

                    child_budget = max(0.0, remaining_budget - probe.cost)
                    child_mask = used_mask if self.allow_repeat_probes else (used_mask | (1 << idx))
                    branches: dict[str, DecisionTreeNode] = {}
                    weighted_child_values: list[tuple[float, float]] = []
                    max_child_cost = 0.0
                    expected_child_cost = 0.0
                    total_outcome_prob = 0.0

                    for outcome in outcome_names[idx]:
                        lik = probe.outcome_likelihoods[outcome]
                        unnorm: dict[str, float] = {}
                        p_outcome = 0.0
                        for s in states:
                            w = belief[s] * lik.get(s, 0.0)
                            unnorm[s] = w
                            p_outcome += w
                        if p_outcome <= _ZERO_PROB_EPS:
                            continue
                        posterior = {s: unnorm[s] / p_outcome for s in states}
                        child = recurse(
                            belief=posterior,
                            remaining_budget=child_budget,
                            remaining_horizon=remaining_horizon - 1,
                            used_mask=child_mask,
                        )
                        branches[outcome] = child
                        weighted_child_values.append((p_outcome, child.expected_net_value))
                        total_outcome_prob += p_outcome
                        max_child_cost = max(max_child_cost, child.max_path_cost)
                        expected_child_cost += p_outcome * child.expected_path_cost

                    if not branches or total_outcome_prob <= 0.0:
                        continue

                    # Normalize branch probabilities in case negligible outcomes were skipped.
                    norm_weighted = [
                        (p / total_outcome_prob, v) for p, v in weighted_child_values
                    ]
                    expected_child_cost /= total_outcome_prob
                    probe_ce = -probe.cost + _cara_certainty_equivalent(
                        norm_weighted, self.risk_aversion
                    )
                    max_path_cost = probe.cost + max_child_cost
                    expected_path_cost = probe.cost + expected_child_cost

                    # Exact worst-case budget safety check.
                    if max_path_cost > remaining_budget + _BUDGET_EPS:
                        continue

                    is_tie_better = (
                        abs(probe_ce - best_node.expected_net_value) <= _TIE_EPS
                        and best_node.node_type == "probe"
                        and (
                            probe.cost + _TIE_EPS < best_node.probe_cost
                            or (
                                abs(probe.cost - best_node.probe_cost) <= _TIE_EPS
                                and (
                                    expected_path_cost + _TIE_EPS < best_node.expected_path_cost
                                    or (
                                        abs(expected_path_cost - best_node.expected_path_cost)
                                        <= _TIE_EPS
                                        and probe.probe_id < best_node.chosen_action
                                    )
                                )
                            )
                        )
                    )
                    should_replace = (
                        probe_ce > best_node.expected_net_value + _TIE_EPS or is_tie_better
                    )

                    if should_replace:
                        best_node = DecisionTreeNode(
                            node_type="probe",
                            belief={s: belief[s] for s in states},
                            remaining_budget=remaining_budget,
                            remaining_horizon=remaining_horizon,
                            expected_net_value=probe_ce,
                            chosen_action=probe.probe_id,
                            probe_cost=probe.cost,
                            max_path_cost=max_path_cost,
                            expected_path_cost=expected_path_cost,
                            branches=branches,
                        )

            memo[cache_key] = best_node
            return best_node

        root = recurse(prior, budget, horizon, 0)
        return root, nodes_evaluated

    def plan(
        self,
        *,
        prior: Mapping[str, float],
        actions: Sequence[TerminalAction],
        probes: Sequence[ProbeSpec],
        budget: float,
        horizon: int | None = None,
    ) -> MultiHorizonVOIPlanReceiptV1:
        target_horizon = self.horizon if horizon is None else horizon
        (
            states,
            norm_prior,
            validated_actions,
            validated_probes,
            validated_budget,
            validated_horizon,
        ) = self._validate_inputs(prior, actions, probes, budget, target_horizon)

        memo: dict[tuple[tuple[float, ...], float, int, int], DecisionTreeNode] = {}
        baseline_node, baseline_nodes = self._solve(
            states=states,
            prior=norm_prior,
            actions=validated_actions,
            probes=validated_probes,
            budget=validated_budget,
            horizon=0,
            memo=memo,
        )
        myopic_node, myopic_nodes = self._solve(
            states=states,
            prior=norm_prior,
            actions=validated_actions,
            probes=validated_probes,
            budget=validated_budget,
            horizon=1,
            memo=memo,
        )
        if validated_horizon == 0:
            root_node, plan_nodes = baseline_node, 0
        elif validated_horizon == 1:
            root_node, plan_nodes = myopic_node, 0
        else:
            root_node, plan_nodes = self._solve(
                states=states,
                prior=norm_prior,
                actions=validated_actions,
                probes=validated_probes,
                budget=validated_budget,
                horizon=validated_horizon,
                memo=memo,
            )

        total_nodes = baseline_nodes + myopic_nodes + plan_nodes
        baseline_value = baseline_node.expected_net_value
        myopic_value = myopic_node.expected_net_value
        expected_net_value = root_node.expected_net_value
        net_voi = expected_net_value - baseline_value
        lookahead_gain = expected_net_value - myopic_value

        payload_for_id = {
            "schema_version": "MultiHorizonVOIPlanReceiptV1",
            "horizon": validated_horizon,
            "budget": validated_budget,
            "risk_aversion": self.risk_aversion,
            "baseline_no_probe_value": baseline_value,
            "expected_net_value": expected_net_value,
            "net_voi": net_voi,
            "myopic_expected_net_value": myopic_value,
            "lookahead_gain_over_myopic": lookahead_gain,
            "max_plan_cost": root_node.max_path_cost,
            "expected_plan_cost": root_node.expected_path_cost,
            "root_action": root_node.chosen_action,
            "root_action_type": root_node.node_type,
            "policy_tree": root_node.to_dict(),
            "nodes_evaluated": total_nodes,
        }
        receipt_id = _sha256_hex(payload_for_id)

        return MultiHorizonVOIPlanReceiptV1(
            schema_version="MultiHorizonVOIPlanReceiptV1",
            receipt_id=receipt_id,
            horizon=validated_horizon,
            budget=validated_budget,
            risk_aversion=self.risk_aversion,
            baseline_no_probe_value=baseline_value,
            expected_net_value=expected_net_value,
            net_voi=net_voi,
            myopic_expected_net_value=myopic_value,
            lookahead_gain_over_myopic=lookahead_gain,
            max_plan_cost=root_node.max_path_cost,
            expected_plan_cost=root_node.expected_path_cost,
            root_action=root_node.chosen_action,
            root_action_type=root_node.node_type,
            policy_tree=root_node,
            nodes_evaluated=total_nodes,
        )

    def compare_horizons(
        self,
        *,
        prior: Mapping[str, float],
        actions: Sequence[TerminalAction],
        probes: Sequence[ProbeSpec],
        budget: float,
        horizons: Sequence[int] = (1, 2, 3),
    ) -> dict[int, MultiHorizonVOIPlanReceiptV1]:
        if not horizons:
            raise ValueError("horizons must be non-empty")
        results: dict[int, MultiHorizonVOIPlanReceiptV1] = {}
        for h in horizons:
            validated_h = _validate_non_negative_int(h, "horizon")
            results[validated_h] = self.plan(
                prior=prior,
                actions=actions,
                probes=probes,
                budget=budget,
                horizon=validated_h,
            )
        return results

    def rank_engineering_bets(
        self,
        bets: Sequence[EngineeringBet],
        *,
        budget_usd: float,
        budget_seconds: float | None = None,
        min_voi_per_dollar_second: float = 0.0,
    ) -> MultiHorizonBetRankingReceipt:
        """Rank engineering bets by VOI/(dollar*second) with dynamic pruning and budget stopping."""
        validated_budget_usd = _validate_non_negative_float(budget_usd, "budget_usd")
        validated_budget_seconds: float | None = None
        if budget_seconds is not None:
            validated_budget_seconds = _validate_non_negative_float(
                budget_seconds, "budget_seconds"
            )
        validated_min_voi = _validate_non_negative_float(
            min_voi_per_dollar_second, "min_voi_per_dollar_second"
        )

        seen_ids: set[str] = set()
        scored: list[tuple[EngineeringBet, float, float, float]] = []
        for bet in bets:
            if not isinstance(bet, EngineeringBet):
                raise TypeError("all bets must be EngineeringBet instances")
            if bet.bet_id in seen_ids:
                raise ValueError(f"duplicate bet_id: {bet.bet_id!r}")
            seen_ids.add(bet.bet_id)

            eff_cost = max(bet.cost_usd, 1e-6)
            eff_duration = max(bet.duration_seconds, 1e-6)
            voi_per_dollar = bet.expected_info_gain / eff_cost
            voi_per_second = bet.expected_info_gain / eff_duration
            voi_per_dollar_second = bet.expected_info_gain / max(
                eff_cost * eff_duration, 1e-12
            )
            if not (
                math.isfinite(voi_per_dollar)
                and math.isfinite(voi_per_second)
                and math.isfinite(voi_per_dollar_second)
            ):
                raise ValueError(
                    f"bet {bet.bet_id!r} produced non-finite VOI metric"
                )
            scored.append((bet, voi_per_dollar, voi_per_second, voi_per_dollar_second))

        scored.sort(
            key=lambda item: (
                -item[3],
                -item[0].expected_info_gain,
                item[0].cost_usd,
                item[0].duration_seconds,
                item[0].bet_id,
            )
        )

        ranked_bets: list[RankedBetEvaluation] = []
        selected_bets: list[RankedBetEvaluation] = []
        pruned_bets: list[RankedBetEvaluation] = []

        total_cost_usd = 0.0
        total_duration_seconds = 0.0
        total_expected_info_gain = 0.0
        any_budget_skipped = False

        for bet, voi_per_dollar, voi_per_second, voi_per_dollar_second in scored:
            if bet.expected_info_gain <= 0.0:
                ev = RankedBetEvaluation(
                    bet_id=bet.bet_id,
                    horizon=bet.horizon,
                    expected_info_gain=bet.expected_info_gain,
                    cost_usd=bet.cost_usd,
                    duration_seconds=bet.duration_seconds,
                    voi_per_dollar=voi_per_dollar,
                    voi_per_second=voi_per_second,
                    voi_per_dollar_second=voi_per_dollar_second,
                    pruned=True,
                    prune_reason="non_positive_info_gain",
                    selected=False,
                )
                ranked_bets.append(ev)
                pruned_bets.append(ev)
                continue

            if voi_per_dollar_second < validated_min_voi:
                ev = RankedBetEvaluation(
                    bet_id=bet.bet_id,
                    horizon=bet.horizon,
                    expected_info_gain=bet.expected_info_gain,
                    cost_usd=bet.cost_usd,
                    duration_seconds=bet.duration_seconds,
                    voi_per_dollar=voi_per_dollar,
                    voi_per_second=voi_per_second,
                    voi_per_dollar_second=voi_per_dollar_second,
                    pruned=True,
                    prune_reason="below_min_voi_threshold",
                    selected=False,
                )
                ranked_bets.append(ev)
                pruned_bets.append(ev)
                continue

            exceeds_usd = total_cost_usd + bet.cost_usd > validated_budget_usd + _BUDGET_EPS
            exceeds_sec = (
                validated_budget_seconds is not None
                and total_duration_seconds + bet.duration_seconds
                > validated_budget_seconds + _BUDGET_EPS
            )
            if exceeds_usd or exceeds_sec:
                any_budget_skipped = True
                ev = RankedBetEvaluation(
                    bet_id=bet.bet_id,
                    horizon=bet.horizon,
                    expected_info_gain=bet.expected_info_gain,
                    cost_usd=bet.cost_usd,
                    duration_seconds=bet.duration_seconds,
                    voi_per_dollar=voi_per_dollar,
                    voi_per_second=voi_per_second,
                    voi_per_dollar_second=voi_per_dollar_second,
                    pruned=True,
                    prune_reason="budget_exceeded",
                    selected=False,
                )
                ranked_bets.append(ev)
                pruned_bets.append(ev)
                continue

            total_cost_usd += bet.cost_usd
            total_duration_seconds += bet.duration_seconds
            total_expected_info_gain += bet.expected_info_gain
            ev = RankedBetEvaluation(
                bet_id=bet.bet_id,
                horizon=bet.horizon,
                expected_info_gain=bet.expected_info_gain,
                cost_usd=bet.cost_usd,
                duration_seconds=bet.duration_seconds,
                voi_per_dollar=voi_per_dollar,
                voi_per_second=voi_per_second,
                voi_per_dollar_second=voi_per_dollar_second,
                pruned=False,
                prune_reason="",
                selected=True,
            )
            ranked_bets.append(ev)
            selected_bets.append(ev)

        if any_budget_skipped:
            stop_reason = "budget_exhausted"
        elif not selected_bets:
            stop_reason = "all_bets_pruned"
        else:
            stop_reason = "all_viable_bets_selected"

        payload_for_id = {
            "schema_version": "MultiHorizonBetRankingReceiptV1",
            "budget_usd": validated_budget_usd,
            "budget_seconds": validated_budget_seconds,
            "min_voi_per_dollar_second": validated_min_voi,
            "ranked_bets": [ev.to_dict() for ev in ranked_bets],
            "selected_bets": [ev.to_dict() for ev in selected_bets],
            "pruned_bets": [ev.to_dict() for ev in pruned_bets],
            "total_cost_usd": total_cost_usd,
            "total_duration_seconds": total_duration_seconds,
            "total_expected_info_gain": total_expected_info_gain,
            "stop_reason": stop_reason,
        }
        receipt_id = _sha256_hex(payload_for_id)

        return MultiHorizonBetRankingReceipt(
            budget_usd=validated_budget_usd,
            budget_seconds=validated_budget_seconds,
            min_voi_per_dollar_second=validated_min_voi,
            ranked_bets=ranked_bets,
            selected_bets=selected_bets,
            pruned_bets=pruned_bets,
            total_cost_usd=total_cost_usd,
            total_duration_seconds=total_duration_seconds,
            total_expected_info_gain=total_expected_info_gain,
            stop_reason=stop_reason,
            receipt_id=receipt_id,
        )

    def prune_low_voi_branches(
        self,
        tree: DecisionTreeNode,
        *,
        min_branch_net_voi: float = 0.0,
        baseline_value: float | None = None,
    ) -> tuple[DecisionTreeNode, list[str]]:
        """Recursively prune decision-tree branches below ``min_branch_net_voi``."""
        validated_min_voi = _validate_finite_float(min_branch_net_voi, "min_branch_net_voi")
        validated_baseline: float | None = None
        if baseline_value is not None:
            validated_baseline = _validate_finite_float(baseline_value, "baseline_value")

        pruned_paths: list[str] = []

        def _prune_node(node: DecisionTreeNode, prefix: str) -> DecisionTreeNode:
            ref_baseline = (
                node.expected_net_value
                if validated_baseline is None
                else validated_baseline
            )
            surviving: dict[str, DecisionTreeNode] = {}
            for outcome in sorted(node.branches):
                child = node.branches[outcome]
                branch_path = f"{prefix}/{outcome}" if prefix else outcome
                if (child.expected_net_value - ref_baseline) < validated_min_voi:
                    pruned_paths.append(branch_path)
                    continue
                surviving[outcome] = _prune_node(child, branch_path)

            return DecisionTreeNode(
                node_type=node.node_type,
                belief=dict(node.belief),
                remaining_budget=node.remaining_budget,
                remaining_horizon=node.remaining_horizon,
                expected_net_value=node.expected_net_value,
                chosen_action=node.chosen_action,
                probe_cost=node.probe_cost,
                max_path_cost=node.max_path_cost,
                expected_path_cost=node.expected_path_cost,
                branches=surviving,
            )

        pruned_tree = _prune_node(tree, "")
        return pruned_tree, pruned_paths

    def design_falsifiable_experiments_for_bets(
        self,
        bets: Sequence[EngineeringBet],
        *,
        budget_usd: float,
        budget_seconds: float | None = None,
        min_voi_per_dollar_second: float = 0.0,
        domain: str = "default",
    ) -> dict[str, Any]:
        """Rank bets and design minimal falsifiable experiments for each selected bet."""
        ranking = self.rank_engineering_bets(
            bets,
            budget_usd=budget_usd,
            budget_seconds=budget_seconds,
            min_voi_per_dollar_second=min_voi_per_dollar_second,
        )
        from fractalpus.voi_planner.active_experiment_designer import (
            ActiveExperimentDesigner,
        )

        bet_map = {bet.bet_id: bet for bet in bets}
        designer = ActiveExperimentDesigner()
        experiments = [
            designer.design_minimal_experiment(
                target_id=ev.bet_id,
                risk_prob=1.0 - bet_map[ev.bet_id].prior_success_prob,
                budget_usd=ev.cost_usd,
                horizon=ev.horizon,
                domain=domain,
            )
            for ev in ranking.selected_bets
        ]
        return {
            "ranking": ranking.to_dict(),
            "experiments": [exp.to_dict() for exp in experiments],
        }


def canonical_two_stage_diagnostic_scenario() -> dict[str, Any]:
    """Return the canonical two-stage diagnostic VOI benchmark scenario."""
    return {
        "prior": {"pass": 0.20, "fail": 0.80},
        "actions": [
            TerminalAction("ship", {"pass": 100.0, "fail": -100.0}),
            TerminalAction("hold", {"pass": 0.0, "fail": 0.0}),
        ],
        "probes": [
            ProbeSpec(
                probe_id="probe_fast_screen",
                cost=2.0,
                outcome_likelihoods={
                    "flag": {"pass": 0.90, "fail": 0.25},
                    "clear": {"pass": 0.10, "fail": 0.75},
                },
            ),
            ProbeSpec(
                probe_id="probe_deep_audit",
                cost=25.0,
                outcome_likelihoods={
                    "confirm": {"pass": 0.95, "fail": 0.05},
                    "reject": {"pass": 0.05, "fail": 0.95},
                },
            ),
        ],
        "budget": 30.0,
    }


def run_canonical_multi_horizon_check() -> dict[str, Any]:
    """Run the canonical H=(1, 2, 3) check and report invariants."""
    scenario = canonical_two_stage_diagnostic_scenario()
    planner = BudgetedMultiHorizonVOI(
        horizon=2,
        risk_aversion=0.0,
        allow_repeat_probes=False,
    )
    receipts = planner.compare_horizons(
        prior=scenario["prior"],
        actions=scenario["actions"],
        probes=scenario["probes"],
        budget=scenario["budget"],
        horizons=(1, 2, 3),
    )

    h1 = receipts[1].expected_net_value
    h2 = receipts[2].expected_net_value
    h3 = receipts[3].expected_net_value
    budget = float(scenario["budget"])
    violations: list[str] = []

    if not (h2 > h1 + _TIE_EPS):
        violations.append(f"Expected h2 ({h2}) > h1 ({h1})")
    if not (h1 <= h2 + _TIE_EPS <= h3 + 2 * _TIE_EPS):
        violations.append(f"Expected monotonicity h1 ({h1}) <= h2 ({h2}) <= h3 ({h3})")

    max_plan_cost = 0.0
    for h, receipt in receipts.items():
        max_plan_cost = max(max_plan_cost, receipt.max_plan_cost)
        if receipt.max_plan_cost > budget + _BUDGET_EPS:
            violations.append(
                f"Horizon {h} max_plan_cost ({receipt.max_plan_cost}) exceeds budget ({budget})"
            )

    return {
        "passed": len(violations) == 0,
        "h1_value": h1,
        "h2_value": h2,
        "h3_value": h3,
        "lookahead_gain": h2 - h1,
        "max_plan_cost": max_plan_cost,
        "budget": budget,
        "receipt_h2": receipts[2].to_dict(),
        "violations": violations,
    }


__all__ = [
    "BudgetedMultiHorizonVOI",
    "DecisionTreeNode",
    "EngineeringBet",
    "MultiHorizonBetRankingReceipt",
    "MultiHorizonVOIPlanReceiptV1",
    "ProbeSpec",
    "RankedBetEvaluation",
    "TerminalAction",
    "canonical_two_stage_diagnostic_scenario",
    "run_canonical_multi_horizon_check",
]
