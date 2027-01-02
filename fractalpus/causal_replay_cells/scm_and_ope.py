"""Structural causal model, doubly-robust OPE, and vouch contracts.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
Extracted from `fractalpus/causal_replay.py` (SING-18B #9804).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import random
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.bus.causal_trace_reducer import (
    BlameScore,
    CausalNode,
    ExecutionDAG,
    LoggedTrace,
    _require_finite_float,
    _utc_now_iso,
)
from fractalpus.strangler_cells.replay_and_harvester_helpers import (
    extract_routing_trace_kwargs as _extract_routing_trace_kwargs,
)

__all__ = [
    "CausalSCM",
    "DoublyRobustOPE",
    "OPEResult",
    "VouchAuditReceipt",
    "VouchContract",
    "_normalize_routing_trace",
    "evaluate_routing_policy_dr_ope",
]


class CausalSCM:
    """Structural causal model operations over ExecutionDAGs."""

    @staticmethod
    def intervene(
        dag: ExecutionDAG,
        do: dict[str, Any],
        noise: dict[str, Any] | None = None,
    ) -> ExecutionDAG:
        """Apply do-intervention and propagate mechanisms in topological order."""
        order = dag.topological_order()
        noise_map = dict(noise) if noise is not None else {}
        new_nodes: dict[str, CausalNode] = {}

        for nid in order:
            orig = dag.nodes[nid]
            meta = dict(orig.metadata) if orig.metadata is not None else None
            if nid in do:
                new_nodes[nid] = CausalNode(
                    node_id=nid,
                    parents=orig.parents,
                    mechanism=orig.mechanism,
                    value=do[nid],
                    metadata=meta,
                )
            else:
                parent_values = {p: new_nodes[p].value for p in orig.parents}
                if orig.mechanism is not None:
                    val = orig.mechanism(parent_values, noise_map)
                else:
                    val = orig.value
                new_nodes[nid] = CausalNode(
                    node_id=nid,
                    parents=orig.parents,
                    mechanism=orig.mechanism,
                    value=val,
                    metadata=meta,
                )

        return ExecutionDAG(
            nodes=new_nodes,
            trace_id=dag.trace_id,
            metadata=dict(dag.metadata) if dag.metadata is not None else None,
        )

    @classmethod
    def counterfactual_replay(
        cls,
        dag: ExecutionDAG,
        do: dict[str, Any],
        outcome_node: str,
        baseline_outcome: float | None = None,
    ) -> dict[str, Any]:
        """Replay an execution DAG under intervention `do` and compare outcome."""
        if outcome_node not in dag.nodes:
            raise KeyError(f"Outcome node {outcome_node!r} not found in DAG")

        cf_dag = cls.intervene(dag, do)
        if baseline_outcome is not None:
            factual_val: Any = _require_finite_float(baseline_outcome, "baseline_outcome")
        else:
            factual_val = dag.nodes[outcome_node].value
        cf_val = cf_dag.nodes[outcome_node].value

        delta: float | None = None
        if (
            not isinstance(factual_val, bool)
            and isinstance(factual_val, (int, float))
            and not isinstance(cf_val, bool)
            and isinstance(cf_val, (int, float))
        ):
            delta = float(cf_val) - float(factual_val)
            if not math.isfinite(delta):
                raise ValueError(f"counterfactual delta must be finite, got {delta!r}")

        return {
            "trace_id": dag.trace_id,
            "outcome_node": outcome_node,
            "do": dict(do),
            "factual_outcome": factual_val,
            "counterfactual_outcome": cf_val,
            "delta": delta,
            "dag": cf_dag.to_dict(),
        }

    @staticmethod
    def _default_baseline(value: Any) -> Any:
        if isinstance(value, bool):
            return False
        if isinstance(value, (int, float)):
            return 0.0
        return None

    @staticmethod
    def _outcome_score(value: Any, failure_predicate: Callable[[Any], bool] | None) -> float:
        if failure_predicate is not None:
            return 1.0 if failure_predicate(value) else 0.0
        if isinstance(value, bool):
            return 1.0 if value else 0.0
        if isinstance(value, (int, float)):
            return float(value)
        return 0.0

    @classmethod
    def attribute_causal_blame(
        cls,
        dag: ExecutionDAG,
        outcome_node: str,
        candidate_nodes: Sequence[str] | None = None,
        baseline_values: dict[str, Any] | None = None,
        failure_predicate: Callable[[Any], bool] | None = None,
    ) -> list[BlameScore]:
        """Attribute causal blame to candidate nodes using Shapley values."""
        if outcome_node not in dag.nodes:
            raise KeyError(f"Outcome node {outcome_node!r} not found in DAG")

        order = dag.topological_order()
        if candidate_nodes is None:
            candidates = [nid for nid in order if nid != outcome_node]
        else:
            candidates = [nid for nid in candidate_nodes if nid in dag.nodes and nid != outcome_node]

        if not candidates:
            return []

        baselines = {
            nid: (
                baseline_values[nid]
                if baseline_values is not None and nid in baseline_values
                else cls._default_baseline(dag.nodes[nid].value)
            )
            for nid in candidates
        }

        factual_score = cls._outcome_score(dag.nodes[outcome_node].value, failure_predicate)

        def coalition_value(coalition: Sequence[str]) -> float:
            if not coalition:
                return 0.0
            do_map = {nid: baselines[nid] for nid in coalition}
            cf_dag = cls.intervene(dag, do_map)
            cf_score = cls._outcome_score(cf_dag.nodes[outcome_node].value, failure_predicate)
            return factual_score - cf_score

        n = len(candidates)
        shapley: dict[str, float] = {nid: 0.0 for nid in candidates}
        interventional_deltas: dict[str, float] = {
            nid: coalition_value([nid]) for nid in candidates
        }

        if n <= 8:
            # Exact Shapley computation over all 2^n subsets.
            fact_n = math.factorial(n)
            for k in range(n):
                weight = math.factorial(k) * math.factorial(n - k - 1) / fact_n
                for subset in itertools.combinations(candidates, k):
                    subset_set = set(subset)
                    v_s = coalition_value(subset)
                    for nid in candidates:
                        if nid not in subset_set:
                            v_s_with = coalition_value([*subset, nid])
                            shapley[nid] += weight * (v_s_with - v_s)
        else:
            # Deterministic permutation sampling for larger candidate sets.
            rng = random.Random(42)
            n_perms = 64
            perm = list(candidates)
            for _ in range(n_perms):
                rng.shuffle(perm)
                prefix: list[str] = []
                prev_val = 0.0
                for nid in perm:
                    prefix.append(nid)
                    curr_val = coalition_value(prefix)
                    shapley[nid] += (curr_val - prev_val) / n_perms
                    prev_val = curr_val

        abs_sum = sum(abs(v) for v in shapley.values())
        responsibilities = {
            nid: (abs(shapley[nid]) / abs_sum if abs_sum > 0.0 else 0.0)
            for nid in candidates
        }
        max_resp = max(responsibilities.values(), default=0.0)

        scores = [
            BlameScore(
                node_id=nid,
                responsibility=responsibilities[nid],
                shapley_value=shapley[nid],
                interventional_delta=interventional_deltas[nid],
                is_root_cause=(max_resp > 0.0 and responsibilities[nid] >= max_resp - 1e-12),
            )
            for nid in candidates
        ]
        scores.sort(key=lambda s: (-s.responsibility, s.node_id))
        return scores


@dataclass
@dataclass(frozen=True)
class OPEResult:
    """Result of doubly-robust off-policy evaluation."""

    ips: float
    snips: float
    dm: float
    dr: float
    ess: float
    ci_low: float
    ci_high: float
    standard_error: float
    verdict: str
    n_traces: int
    clipping_rate: float
    reason: str


class DoublyRobustOPE:
    """Doubly-robust off-policy evaluator with fail-closed ESS and clipping gates."""

    @staticmethod
    def _resolve_target_action(
        target_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
        context: dict[str, Any],
        fallback_action: str,
    ) -> str:
        if callable(target_policy):
            return str(target_policy(context))
        state_key = str(context.get("state", context.get("task_type", "")))
        if state_key in target_policy:
            return str(target_policy[state_key])
        return str(target_policy.get("default", fallback_action))

    @classmethod
    def _compute_dr_components(
        cls,
        traces: Sequence[LoggedTrace],
        target_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
        propensity_fn: Callable[[dict[str, Any], str], float] | None = None,
        outcome_model: Callable[[dict[str, Any], str], float] | None = None,
        *,
        clip_min: float = 0.05,
        clip_max: float = 20.0,
    ) -> tuple[list[float], list[float], list[float], list[float], int]:
        clip_min = _require_finite_float(clip_min, "clip_min")
        clip_max = _require_finite_float(clip_max, "clip_max")
        if clip_min <= 0.0:
            raise ValueError(f"clip_min must be > 0, got {clip_min!r}")
        if clip_max < clip_min:
            raise ValueError(f"clip_max ({clip_max!r}) must be >= clip_min ({clip_min!r})")

        weights: list[float] = []
        rewards: list[float] = []
        mu_target: list[float] = []
        dr_terms: list[float] = []
        clipped_count = 0

        for tr in traces:
            target_act = cls._resolve_target_action(target_policy, tr.context, tr.action)
            pi_e = 1.0 if target_act == tr.action else 0.0
            prop = _require_finite_float(
                propensity_fn(tr.context, tr.action)
                if propensity_fn is not None
                else tr.propensity,
                "propensity",
            )
            reward = _require_finite_float(tr.reward, "reward")

            if pi_e > 0.0:
                if prop <= 0.0:
                    w_raw = clip_max
                    clipped_count += 1
                else:
                    w_raw = pi_e / prop
                    if w_raw < clip_min or w_raw > clip_max:
                        clipped_count += 1
                w = min(clip_max, max(clip_min, w_raw))
            else:
                w = 0.0

            if outcome_model is not None:
                mu_t = _require_finite_float(outcome_model(tr.context, target_act), "mu_target")
                mu_l = _require_finite_float(outcome_model(tr.context, tr.action), "mu_logged")
            else:
                fallback_mu = (
                    _require_finite_float(tr.outcome_pred, "outcome_pred")
                    if tr.outcome_pred is not None
                    else 0.0
                )
                mu_t = fallback_mu
                mu_l = fallback_mu

            weights.append(w)
            rewards.append(reward)
            mu_target.append(mu_t)
            dr_terms.append(mu_t + w * (reward - mu_l))

        return weights, rewards, mu_target, dr_terms, clipped_count

    @classmethod
    def compute_dr_terms(
        cls,
        logged_traces: Sequence[LoggedTrace | dict[str, Any]],
        target_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
        propensity_fn: Callable[[dict[str, Any], str], float] | None = None,
        outcome_model: Callable[[dict[str, Any], str], float] | None = None,
        *,
        clip_min: float = 0.05,
        clip_max: float = 20.0,
    ) -> list[float]:
        """Compute per-episode continuous doubly-robust (DR) terms."""
        traces = [LoggedTrace.from_any(t) for t in logged_traces]
        if not traces:
            return []
        _, _, _, dr_terms, _ = cls._compute_dr_components(
            traces,
            target_policy,
            propensity_fn=propensity_fn,
            outcome_model=outcome_model,
            clip_min=clip_min,
            clip_max=clip_max,
        )
        return dr_terms

    @classmethod
    def evaluate_counterfactual_policy(
        cls,
        logged_traces: Sequence[LoggedTrace | dict[str, Any]],
        target_policy: Callable[[dict[str, Any]], str] | Mapping[str, str],
        propensity_fn: Callable[[dict[str, Any], str], float] | None = None,
        outcome_model: Callable[[dict[str, Any], str], float] | None = None,
        *,
        min_ess: float = 30.0,
        clip_min: float = 0.05,
        clip_max: float = 20.0,
        alpha: float = 0.05,
        baseline_value: float = 0.0,
        n_bootstrap: int = 200,
        seed: int = 42,
    ) -> OPEResult:
        min_ess = _require_finite_float(min_ess, "min_ess")
        if min_ess < 0.0:
            raise ValueError(f"min_ess must be >= 0, got {min_ess!r}")
        alpha = _require_finite_float(alpha, "alpha")
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must satisfy 0 < alpha < 1, got {alpha!r}")
        baseline_value = _require_finite_float(baseline_value, "baseline_value")
        if isinstance(n_bootstrap, bool) or not isinstance(n_bootstrap, int) or n_bootstrap < 1:
            raise ValueError(f"n_bootstrap must be a non-bool int >= 1, got {n_bootstrap!r}")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise TypeError(f"seed must be a non-bool int, got {type(seed).__name__}")

        traces = [LoggedTrace.from_any(t) for t in logged_traces]
        n = len(traces)
        if n == 0:
            return OPEResult(
                ips=0.0,
                snips=0.0,
                dm=0.0,
                dr=0.0,
                ess=0.0,
                ci_low=0.0,
                ci_high=0.0,
                standard_error=0.0,
                verdict="INCONCLUSIVE",
                n_traces=0,
                clipping_rate=0.0,
                reason="no_traces",
            )

        weights, rewards, mu_target, dr_terms, clipped_count = cls._compute_dr_components(
            traces,
            target_policy,
            propensity_fn=propensity_fn,
            outcome_model=outcome_model,
            clip_min=clip_min,
            clip_max=clip_max,
        )

        sum_w = sum(weights)
        sum_w_sq = sum(w * w for w in weights)
        ips = sum(w * r for w, r in zip(weights, rewards)) / n
        snips = (sum(w * r for w, r in zip(weights, rewards)) / sum_w) if sum_w > 0.0 else 0.0
        dm = sum(mu_target) / n
        dr = sum(dr_terms) / n
        ess = (sum_w * sum_w / sum_w_sq) if sum_w_sq > 0.0 else 0.0
        clipping_rate = clipped_count / n

        # Bootstrap CI over per-trace DR terms.
        rng = random.Random(seed)
        boot_means: list[float] = []
        iters = max(1, n_bootstrap)
        for _ in range(iters):
            sample_sum = 0.0
            for _ in range(n):
                sample_sum += dr_terms[rng.randrange(n)]
            boot_means.append(sample_sum / n)
        boot_means.sort()

        low_idx = max(0, min(iters - 1, math.floor((alpha / 2.0) * iters)))
        high_idx = max(0, min(iters - 1, math.ceil((1.0 - alpha / 2.0) * iters) - 1))
        ci_low = boot_means[low_idx]
        ci_high = boot_means[high_idx]

        mean_b = sum(boot_means) / iters
        var_b = sum((x - mean_b) ** 2 for x in boot_means) / max(1, iters - 1)
        standard_error = math.sqrt(var_b)

        # Fail-closed gates.
        if sum_w <= 0.0:
            verdict = "INCONCLUSIVE"
            reason = "weights_collapsed"
        elif ess < min_ess:
            verdict = "INCONCLUSIVE"
            reason = f"ess_below_min ({ess:.2f} < {min_ess:.2f})"
        elif clipping_rate > 0.25:
            verdict = "INCONCLUSIVE"
            reason = f"excessive_clipping ({clipping_rate:.2%} > 25.00%)"
        elif ci_low > baseline_value:
            verdict = "CONFIRMED"
            reason = "ci_above_baseline"
        elif ci_high < baseline_value:
            verdict = "REJECTED"
            reason = "ci_below_baseline"
        else:
            verdict = "INCONCLUSIVE"
            reason = "ci_straddles_baseline"

        return OPEResult(
            ips=ips,
            snips=snips,
            dm=dm,
            dr=dr,
            ess=ess,
            ci_low=ci_low,
            ci_high=ci_high,
            standard_error=standard_error,
            verdict=verdict,
            n_traces=n,
            clipping_rate=clipping_rate,
            reason=reason,
        )


def _normalize_routing_trace(item: LoggedTrace | Mapping[str, Any]) -> LoggedTrace:
    """Bridge LoggedTrace or .ops/routing_ledger.jsonl dict records into LoggedTrace."""
    if isinstance(item, LoggedTrace):
        return item
    if "action" in item and "propensity" in item and "reward" in item:
        return LoggedTrace.from_any(item)
    return LoggedTrace(**_extract_routing_trace_kwargs(item))


def evaluate_routing_policy_dr_ope(
    traces: Iterable[LoggedTrace | Mapping[str, Any]],
    target_policy: Mapping[str, str] | Callable[[dict[str, Any]], str],
    *,
    baseline_value: float = 0.0,
    min_ess: float = 20.0,
    clip_min: float = 0.05,
    clip_max: float = 20.0,
    alpha: float = 0.05,
    switch_tau: float | None = None,
) -> OPEResult:
    """Evaluate a routing policy using Doubly-Robust OPE with optional Switch-DR and empirical-Bernstein CI."""
    baseline_value = _require_finite_float(baseline_value, "baseline_value")
    min_ess = _require_finite_float(min_ess, "min_ess")
    if min_ess < 0.0:
        raise ValueError(f"min_ess must be >= 0, got {min_ess!r}")
    clip_min = _require_finite_float(clip_min, "clip_min")
    clip_max = _require_finite_float(clip_max, "clip_max")
    if clip_min <= 0.0:
        raise ValueError(f"clip_min must be > 0, got {clip_min!r}")
    if clip_max < clip_min:
        raise ValueError(f"clip_max ({clip_max!r}) must be >= clip_min ({clip_min!r})")
    alpha = _require_finite_float(alpha, "alpha")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must satisfy 0 < alpha < 1, got {alpha!r}")
    if switch_tau is not None:
        switch_tau = _require_finite_float(switch_tau, "switch_tau")
        if switch_tau < 0.0:
            raise ValueError(f"switch_tau must be >= 0, got {switch_tau!r}")

    norm_traces = [_normalize_routing_trace(t) for t in traces]
    n = len(norm_traces)
    if n == 0:
        return OPEResult(
            ips=0.0,
            snips=0.0,
            dm=0.0,
            dr=0.0,
            ess=0.0,
            ci_low=0.0,
            ci_high=0.0,
            standard_error=0.0,
            verdict="INCONCLUSIVE",
            n_traces=0,
            clipping_rate=0.0,
            reason="no_traces",
        )

    weights, rewards, mu_target, dr_terms, clipped_count = DoublyRobustOPE._compute_dr_components(
        norm_traces,
        target_policy,
        clip_min=clip_min,
        clip_max=clip_max,
    )

    if switch_tau is not None:
        tau = float(switch_tau)
        for i in range(n):
            if weights[i] > tau:
                weights[i] = 0.0
                dr_terms[i] = mu_target[i]

    sum_w = sum(weights)
    sum_w_sq = sum(w * w for w in weights)
    ips = sum(w * r for w, r in zip(weights, rewards)) / n
    snips = (sum(w * r for w, r in zip(weights, rewards)) / sum_w) if sum_w > 0.0 else 0.0
    dm = sum(mu_target) / n
    dr = sum(dr_terms) / n
    ess = (sum_w * sum_w / sum_w_sq) if sum_w_sq > 0.0 else 0.0
    clipping_rate = clipped_count / n

    var = sum((x - dr) ** 2 for x in dr_terms) / max(1, n - 1)
    standard_error = math.sqrt(var / n)
    value_range = max(1.0, max(dr_terms) - min(dr_terms))
    log_term = math.log(max(2.0, 2.0 / max(1e-9, alpha)))
    half_width = math.sqrt(2.0 * var * log_term / n) + (
        7.0 * value_range * log_term
    ) / (3.0 * max(1, n - 1))
    ci_low = dr - half_width
    ci_high = dr + half_width

    if sum_w <= 0.0:
        verdict = "INCONCLUSIVE"
        reason = "weights_collapsed"
    elif ess < min_ess:
        verdict = "INCONCLUSIVE"
        reason = f"ess_below_min ({ess:.2f} < {min_ess:.2f})"
    elif clipping_rate > 0.25:
        verdict = "INCONCLUSIVE"
        reason = f"excessive_clipping ({clipping_rate:.2%} > 25.00%)"
    elif ci_low > baseline_value:
        verdict = "CONFIRMED"
        reason = "ci_above_baseline"
    elif ci_high < baseline_value:
        verdict = "REJECTED"
        reason = "ci_below_baseline"
    else:
        verdict = "INCONCLUSIVE"
        reason = "ci_straddles_baseline"

    return OPEResult(
        ips=ips,
        snips=snips,
        dm=dm,
        dr=dr,
        ess=ess,
        ci_low=ci_low,
        ci_high=ci_high,
        standard_error=standard_error,
        verdict=verdict,
        n_traces=n,
        clipping_rate=clipping_rate,
        reason=reason,
    )


@dataclass(frozen=True)
class VouchAuditReceipt:
    """Audit receipt verifying a VouchContract against observed outcomes."""

    contract_id: str
    hash_verified: bool
    status: str
    brier_score: float
    calibration_error: float
    observed_outcome: dict[str, float]
    audited_at: str


@dataclass(frozen=True)
class VouchContract:
    """Cryptographically hashed pre-registration of predicted intervention deltas."""

    contract_id: str
    policy_name: str
    intervention: dict[str, Any]
    predicted_delta_tokens: float
    predicted_delta_latency_s: float
    predicted_delta_pass_rate: float
    payload_hash: str
    created_at: str

    @staticmethod
    def _compute_hash(
        contract_id: str,
        policy_name: str,
        intervention: Mapping[str, Any],
        predicted_delta_tokens: float,
        predicted_delta_latency_s: float,
        predicted_delta_pass_rate: float,
    ) -> str:
        canonical = json.dumps(
            {
                "contract_id": contract_id,
                "policy_name": policy_name,
                "intervention": dict(intervention),
                "predicted_delta_tokens": float(predicted_delta_tokens),
                "predicted_delta_latency_s": float(predicted_delta_latency_s),
                "predicted_delta_pass_rate": float(predicted_delta_pass_rate),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def commit_prediction(
        cls,
        policy_name: str,
        intervention: dict[str, Any],
        predicted_delta_tokens: float,
        predicted_delta_latency_s: float,
        predicted_delta_pass_rate: float,
        *,
        contract_id: str | None = None,
    ) -> VouchContract:
        if not isinstance(policy_name, str) or not policy_name.strip():
            raise ValueError("policy_name must be a non-empty str")
        if not isinstance(intervention, Mapping):
            raise TypeError(f"intervention must be a Mapping, got {type(intervention).__name__}")
        pred_tokens = _require_finite_float(predicted_delta_tokens, "predicted_delta_tokens")
        pred_latency = _require_finite_float(
            predicted_delta_latency_s, "predicted_delta_latency_s"
        )
        pred_pass = _require_finite_float(predicted_delta_pass_rate, "predicted_delta_pass_rate")
        cid = contract_id or hashlib.sha256(
            f"{policy_name}:{json.dumps(intervention, sort_keys=True)}".encode()
        ).hexdigest()[:16]
        payload_hash = cls._compute_hash(
            cid,
            policy_name,
            intervention,
            pred_tokens,
            pred_latency,
            pred_pass,
        )
        return cls(
            contract_id=cid,
            policy_name=policy_name,
            intervention=dict(intervention),
            predicted_delta_tokens=pred_tokens,
            predicted_delta_latency_s=pred_latency,
            predicted_delta_pass_rate=pred_pass,
            payload_hash=payload_hash,
            created_at=_utc_now_iso(),
        )

    @classmethod
    def audit_contract(
        cls,
        contract: VouchContract,
        observed_outcome: Mapping[str, float],
    ) -> VouchAuditReceipt:
        if not isinstance(observed_outcome, Mapping):
            raise TypeError(
                f"observed_outcome must be a Mapping, got {type(observed_outcome).__name__}"
            )
        expected_hash = cls._compute_hash(
            contract.contract_id,
            contract.policy_name,
            contract.intervention,
            contract.predicted_delta_tokens,
            contract.predicted_delta_latency_s,
            contract.predicted_delta_pass_rate,
        )
        obs_dict = {
            str(k): _require_finite_float(v, f"observed_outcome[{k!r}]")
            for k, v in observed_outcome.items()
        }
        if expected_hash != contract.payload_hash:
            return VouchAuditReceipt(
                contract_id=contract.contract_id,
                hash_verified=False,
                status="TAMPERED",
                brier_score=1.0,
                calibration_error=1.0,
                observed_outcome=obs_dict,
                audited_at=_utc_now_iso(),
            )

        obs_pass = obs_dict.get("delta_pass_rate", 0.0)
        brier_score = (contract.predicted_delta_pass_rate - obs_pass) ** 2

        obs_tokens = obs_dict.get("delta_tokens", 0.0)
        obs_latency = obs_dict.get("delta_latency_s", 0.0)
        calibration_error = (
            abs(contract.predicted_delta_pass_rate - obs_pass)
            + abs(contract.predicted_delta_latency_s - obs_latency)
            + abs(contract.predicted_delta_tokens - obs_tokens) / 1000.0
        ) / 3.0

        return VouchAuditReceipt(
            contract_id=contract.contract_id,
            hash_verified=True,
            status="VERIFIED",
            brier_score=brier_score,
            calibration_error=calibration_error,
            observed_outcome=obs_dict,
            audited_at=_utc_now_iso(),
        )
