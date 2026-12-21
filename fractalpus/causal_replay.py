"""Causal replay, counterfactual blame attribution, doubly-robust OPE, and vouch contracts.

Pure Python 3.10+ standard library implementation (`python -I` compatible).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import itertools
import json
import math
import random
import re
import sys
from typing import Any, Callable, Iterable, Mapping, Sequence

try:
    from fractalpus.rsi.telemetry_miner import TelemetryMiner as _TelemetryMiner
except ImportError:
    _TelemetryMiner = None  # type: ignore[assignment]


_WIN_HOME_RE = re.compile(r"[A-Za-z]:[\\/]Users[\\/][^\\/\s]+", re.IGNORECASE)
_POSIX_HOME_RE = re.compile(r"/(?:home|Users)/[^/\s]+")
_WORKSPACE_RE = re.compile(r"[A-Za-z]:[\\/]Fractalpus[^\s\"']*", re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"(?:gh[pous]_[A-Za-z0-9_]{8,}|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]+)",
    re.IGNORECASE,
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|api_key|apikey|secret|password|passwd)\s*([=:])\s*([^\s,;\"']+)"
)
_PRIVATE_REPO_RE = re.compile(r"\bjosh-p-dev/Fractalpus(?:-[A-Za-z0-9_.-]+)?\b", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def sanitize_text(text: str) -> str:
    """Strip local paths, home directories, tokens, and private repo names."""
    if not isinstance(text, str):
        return ""
    if _TelemetryMiner is not None and hasattr(_TelemetryMiner, "sanitize_text"):
        try:
            return str(_TelemetryMiner.sanitize_text(text))
        except Exception:
            pass
    cleaned = _WIN_HOME_RE.sub("<HOME>", text)
    cleaned = _POSIX_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _WORKSPACE_RE.sub("<WORKSPACE>", cleaned)
    cleaned = _TOKEN_RE.sub("<REDACTED_TOKEN>", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2<REDACTED>", cleaned)
    cleaned = _PRIVATE_REPO_RE.sub("<PRIVATE_REPO>", cleaned)
    return cleaned


@dataclass
class CausalNode:
    """A node in an execution causal DAG."""

    node_id: str
    parents: tuple[str, ...] = ()
    mechanism: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None
    value: Any = None
    metadata: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "parents": list(self.parents),
            "value": self.value,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CausalNode:
        parents_raw = data.get("parents", ())
        parents = tuple(str(p) for p in parents_raw) if parents_raw else ()
        meta_raw = data.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else None
        return cls(
            node_id=str(data["node_id"]),
            parents=parents,
            mechanism=None,
            value=data.get("value"),
            metadata=metadata,
        )


@dataclass
class ExecutionDAG:
    """Directed acyclic graph representing an execution trace."""

    nodes: dict[str, CausalNode]
    trace_id: str = ""
    metadata: dict[str, Any] | None = None

    def topological_order(self) -> list[str]:
        """Return node IDs in topological order; raise ValueError on cycles or missing parents."""
        in_degree: dict[str, int] = {nid: 0 for nid in self.nodes}
        children: dict[str, list[str]] = {nid: [] for nid in self.nodes}

        for nid, node in self.nodes.items():
            for parent in node.parents:
                if parent not in self.nodes:
                    raise ValueError(f"Missing parent node {parent!r} referenced by {nid!r}")
                in_degree[nid] += 1
                children[parent].append(nid)

        queue: list[str] = sorted(nid for nid, deg in in_degree.items() if deg == 0)
        order: list[str] = []

        while queue:
            current = queue.pop(0)
            order.append(current)
            for child in sorted(children[current]):
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    queue.append(child)
            queue.sort()

        if len(order) != len(self.nodes):
            raise ValueError("ExecutionDAG contains a cycle")
        return order

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "metadata": dict(self.metadata) if self.metadata is not None else None,
            "nodes": {nid: node.to_dict() for nid, node in self.nodes.items()},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExecutionDAG:
        nodes_raw = data.get("nodes", {})
        nodes: dict[str, CausalNode] = {}
        if isinstance(nodes_raw, Mapping):
            for nid, node_data in nodes_raw.items():
                if isinstance(node_data, Mapping):
                    node = CausalNode.from_dict(node_data)
                    nodes[node.node_id] = node
        meta_raw = data.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else None
        return cls(
            nodes=nodes,
            trace_id=str(data.get("trace_id", "")),
            metadata=metadata,
        )


@dataclass(frozen=True)
class BlameScore:
    """Causal blame attribution score for a single node."""

    node_id: str
    responsibility: float
    shapley_value: float
    interventional_delta: float
    is_root_cause: bool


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
        factual_val = dag.nodes[outcome_node].value if baseline_outcome is None else baseline_outcome
        cf_val = cf_dag.nodes[outcome_node].value

        delta: float | None = None
        if isinstance(factual_val, (int, float)) and isinstance(cf_val, (int, float)):
            delta = float(cf_val) - float(factual_val)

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
class LoggedTrace:
    """A single logged bandit/policy trace for off-policy evaluation."""

    trace_id: str
    context: dict[str, Any]
    action: str
    propensity: float
    reward: float
    outcome_pred: float | None = None
    metadata: dict[str, Any] | None = None

    @classmethod
    def from_any(cls, item: LoggedTrace | Mapping[str, Any]) -> LoggedTrace:
        if isinstance(item, LoggedTrace):
            return item
        meta = item.get("metadata")
        ctx = item.get("context", {})
        return cls(
            trace_id=str(item.get("trace_id", "")),
            context=dict(ctx) if isinstance(ctx, Mapping) else {},
            action=str(item.get("action", "")),
            propensity=float(item.get("propensity", 0.0)),
            reward=float(item.get("reward", 0.0)),
            outcome_pred=(
                float(item["outcome_pred"]) if item.get("outcome_pred") is not None else None
            ),
            metadata=dict(meta) if isinstance(meta, Mapping) else None,
        )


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
        weights: list[float] = []
        rewards: list[float] = []
        mu_target: list[float] = []
        dr_terms: list[float] = []
        clipped_count = 0

        for tr in traces:
            target_act = cls._resolve_target_action(target_policy, tr.context, tr.action)
            pi_e = 1.0 if target_act == tr.action else 0.0
            prop = (
                float(propensity_fn(tr.context, tr.action))
                if propensity_fn is not None
                else float(tr.propensity)
            )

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
                mu_t = float(outcome_model(tr.context, target_act))
                mu_l = float(outcome_model(tr.context, tr.action))
            else:
                fallback_mu = float(tr.outcome_pred) if tr.outcome_pred is not None else 0.0
                mu_t = fallback_mu
                mu_l = fallback_mu

            weights.append(w)
            rewards.append(tr.reward)
            mu_target.append(mu_t)
            dr_terms.append(mu_t + w * (tr.reward - mu_l))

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

        low_idx = max(0, min(iters - 1, int(math.floor((alpha / 2.0) * iters))))
        high_idx = max(0, min(iters - 1, int(math.ceil((1.0 - alpha / 2.0) * iters)) - 1))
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

    ctx = item.get("context")
    if not isinstance(ctx, Mapping):
        ctx = item.get("features") if isinstance(item.get("features"), Mapping) else {}
    action = str(
        item.get("action")
        or item.get("model")
        or item.get("routed_model")
        or item.get("selected_model")
        or item.get("tier")
        or ""
    )
    prop_raw = item.get("propensity", item.get("p_log", item.get("prob", 0.0)))
    reward_raw = item.get("reward", item.get("utility", item.get("outcome", 0.0)))
    if isinstance(reward_raw, bool):
        reward_raw = 1.0 if reward_raw else 0.0
    mu_raw = item.get("outcome_pred", item.get("mu_hat", item.get("q_hat")))
    return LoggedTrace(
        trace_id=str(item.get("trace_id") or item.get("task_id") or ""),
        context=dict(ctx),
        action=action,
        propensity=float(prop_raw),
        reward=float(reward_raw),
        outcome_pred=float(mu_raw) if mu_raw is not None else None,
        metadata=dict(item["metadata"]) if isinstance(item.get("metadata"), Mapping) else None,
    )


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
        cid = contract_id or hashlib.sha256(
            f"{policy_name}:{json.dumps(intervention, sort_keys=True)}".encode("utf-8")
        ).hexdigest()[:16]
        payload_hash = cls._compute_hash(
            cid,
            policy_name,
            intervention,
            predicted_delta_tokens,
            predicted_delta_latency_s,
            predicted_delta_pass_rate,
        )
        return cls(
            contract_id=cid,
            policy_name=policy_name,
            intervention=dict(intervention),
            predicted_delta_tokens=float(predicted_delta_tokens),
            predicted_delta_latency_s=float(predicted_delta_latency_s),
            predicted_delta_pass_rate=float(predicted_delta_pass_rate),
            payload_hash=payload_hash,
            created_at=_utc_now_iso(),
        )

    @classmethod
    def audit_contract(
        cls,
        contract: VouchContract,
        observed_outcome: Mapping[str, float],
    ) -> VouchAuditReceipt:
        expected_hash = cls._compute_hash(
            contract.contract_id,
            contract.policy_name,
            contract.intervention,
            contract.predicted_delta_tokens,
            contract.predicted_delta_latency_s,
            contract.predicted_delta_pass_rate,
        )
        obs_dict = {str(k): float(v) for k, v in observed_outcome.items()}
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


def _run_self_test() -> int:
    # 1. sanitize_text
    sanitized = sanitize_text(
        "C:\\" + "Users\\alice\\secret token=" + "ghp_" + "1234567890abcdef josh-p-dev/Fractalpus"
    )
    assert "alice" not in sanitized
    assert "ghp_1234567890abcdef" not in sanitized

    # 2. ExecutionDAG + cycle rejection + round-trip
    n1 = CausalNode("a", value=1.0)
    n2 = CausalNode("b", parents=("a",), mechanism=lambda p, _: p["a"] * 2.0, value=2.0)
    n3 = CausalNode("c", parents=("b",), mechanism=lambda p, _: p["b"] + 3.0, value=5.0)
    dag = ExecutionDAG(nodes={"a": n1, "b": n2, "c": n3}, trace_id="t1")
    assert dag.topological_order() == ["a", "b", "c"]
    assert ExecutionDAG.from_dict(dag.to_dict()).topological_order() == ["a", "b", "c"]

    cyclic = ExecutionDAG(
        nodes={
            "x": CausalNode("x", parents=("y",)),
            "y": CausalNode("y", parents=("x",)),
        }
    )
    try:
        cyclic.topological_order()
        raise AssertionError("Expected ValueError on cyclic DAG")
    except ValueError:
        pass

    # 3. CausalSCM intervene, counterfactual_replay, attribute_causal_blame
    cf = CausalSCM.counterfactual_replay(dag, do={"a": 0.0}, outcome_node="c")
    assert cf["counterfactual_outcome"] == 3.0
    assert cf["delta"] == -2.0
    blame = CausalSCM.attribute_causal_blame(dag, outcome_node="c")
    assert len(blame) == 2
    assert any(b.is_root_cause for b in blame)

    # 4. DoublyRobustOPE (confirmed + fail-closed ESS)
    traces = [
        LoggedTrace(
            trace_id=f"tr-{i}",
            context={"state": "s0"},
            action="new_policy",
            propensity=0.5,
            reward=1.0,
            outcome_pred=0.8,
        )
        for i in range(40)
    ]
    ope_ok = DoublyRobustOPE.evaluate_counterfactual_policy(
        traces, {"s0": "new_policy"}, min_ess=30.0, baseline_value=0.0
    )
    assert ope_ok.verdict == "CONFIRMED", f"Expected CONFIRMED, got {ope_ok}"

    ope_low_ess = DoublyRobustOPE.evaluate_counterfactual_policy(
        traces[:5], {"s0": "new_policy"}, min_ess=30.0
    )
    assert ope_low_ess.verdict == "INCONCLUSIVE"

    # 5. VouchContract + tamper detection
    contract = VouchContract.commit_prediction("p1", {"k": 1}, -100.0, -0.5, 0.2)
    receipt = VouchContract.audit_contract(
        contract, {"delta_tokens": -90.0, "delta_latency_s": -0.4, "delta_pass_rate": 0.2}
    )
    assert receipt.hash_verified and receipt.status == "VERIFIED"

    tampered = VouchContract(
        contract_id=contract.contract_id,
        policy_name=contract.policy_name,
        intervention=contract.intervention,
        predicted_delta_tokens=999.0,
        predicted_delta_latency_s=contract.predicted_delta_latency_s,
        predicted_delta_pass_rate=contract.predicted_delta_pass_rate,
        payload_hash=contract.payload_hash,
        created_at=contract.created_at,
    )
    tamper_receipt = VouchContract.audit_contract(tampered, {"delta_pass_rate": 0.2})
    assert not tamper_receipt.hash_verified and tamper_receipt.status == "TAMPERED"
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fractalpus causal replay module.")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test.")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
