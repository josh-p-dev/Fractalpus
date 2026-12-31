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
from pathlib import Path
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
_PRIVATE_REPO_RE = re.compile(r"josh-p-dev/Fractalpus(?:-[A-Za-z0-9_.-]+)?", re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_finite_float(value: Any, name: str) -> float:
    """Validate that value is a non-bool finite real number and return float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def sanitize_text(text: str) -> str:
    """Strip local paths, home directories, tokens, and private repo names."""
    if not isinstance(text, str):
        return ""
    cleaned = text
    if _TelemetryMiner is not None and hasattr(_TelemetryMiner, "sanitize_text"):
        try:
            cleaned = str(_TelemetryMiner.sanitize_text(text))
        except Exception:
            cleaned = text
    cleaned = _WIN_HOME_RE.sub("<HOME>", cleaned)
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
        if not isinstance(data, Mapping):
            raise TypeError(f"data must be a Mapping, got {type(data).__name__}")
        if "nodes" in data and not isinstance(data["nodes"], Mapping):
            raise TypeError(f"nodes must be a Mapping, got {type(data['nodes']).__name__}")
        nodes_raw = data.get("nodes", {})
        nodes: dict[str, CausalNode] = {}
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
        if not isinstance(item, Mapping):
            raise TypeError(f"item must be LoggedTrace or Mapping, got {type(item).__name__}")
        meta = item.get("metadata")
        ctx = item.get("context", {})
        propensity = _require_finite_float(item.get("propensity", 0.0), "propensity")
        reward = _require_finite_float(item.get("reward", 0.0), "reward")
        outcome_raw = item.get("outcome_pred")
        outcome_pred = (
            _require_finite_float(outcome_raw, "outcome_pred")
            if outcome_raw is not None
            else None
        )
        return cls(
            trace_id=str(item.get("trace_id", "")),
            context=dict(ctx) if isinstance(ctx, Mapping) else {},
            action=str(item.get("action", "")),
            propensity=propensity,
            reward=reward,
            outcome_pred=outcome_pred,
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
            f"{policy_name}:{json.dumps(intervention, sort_keys=True)}".encode("utf-8")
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


# ---------------------------------------------------------------------------
# Wave Causal Replay Attribution Engine
# ---------------------------------------------------------------------------

_DEFAULT_PRIOR_WEIGHTS: dict[str, float] = {
    "specialization_overlay": 0.35,
    "decomposition_topology": 0.25,
    "tool_reflex": 0.20,
    "model_tier": 0.15,
    "guard_policy": 0.05,
}
_DEFAULT_CUSTOM_PRIOR_WEIGHT = 0.15
_EPSILON = 1e-9
_VALID_RSI_ACTIONS = frozenset(
    {
        "promote_overlay",
        "revert_overlay",
        "tune_topology",
        "quarantine_reflex",
        "hold_inconclusive",
    }
)


def _is_numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _to_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else default
    if isinstance(value, str):
        try:
            fval = float(value.strip())
            return fval if math.isfinite(fval) else default
        except ValueError:
            return default
    return default


def _values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if _is_numeric(a) and _is_numeric(b):
        return abs(float(a) - float(b)) <= 1e-12
    return bool(a == b)


def _normalize_complexity(value: Any) -> float:
    if value is None:
        return 0.5
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if _is_numeric(value):
        return float(value)
    if isinstance(value, str):
        key = value.strip().lower()
        mapping = {"low": 0.2, "medium": 0.5, "high": 0.8}
        if key in mapping:
            return mapping[key]
        return _to_float(key, 0.5)
    return 0.5


def _normalize_overlay_value(value: Any) -> str:
    if value is None:
        return "none"
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else "none"
    if isinstance(value, (set, frozenset)):
        parts = sorted(str(x).strip() for x in value if str(x).strip())
        return ",".join(parts) if parts else "none"
    if isinstance(value, (list, tuple)):
        parts = [str(x).strip() for x in value if str(x).strip()]
        return ",".join(parts) if parts else "none"
    return str(value)


def _sanitize_value(obj: Any) -> Any:
    if isinstance(obj, str):
        return sanitize_text(obj)
    if isinstance(obj, Mapping):
        return {
            (sanitize_text(k) if isinstance(k, str) else k): _sanitize_value(v)
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return [_sanitize_value(v) for v in obj]
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    return sanitize_text(str(obj))


def _extract_outcome(record: Mapping[str, Any]) -> tuple[str, float]:
    for key in ("outcome", "verified_pass", "pass_rate"):
        if key in record and record[key] is not None:
            return key, _to_float(record[key], 0.0)
    return "outcome", 0.0


def _pick_first(record: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return default


def _extract_spurious_factors(
    wave_record: Mapping[str, Any],
    baseline_values: Mapping[str, Any],
    reserved_ids: set[str],
) -> list[WaveExecutionFactor]:
    extracted: list[WaveExecutionFactor] = []
    seen_ids: set[str] = set()

    def _add(fid: str, name: str, val: Any, bval: Any = None, meta: Mapping[str, Any] | None = None) -> None:
        fid_clean = str(fid).strip()
        if not fid_clean or fid_clean in reserved_ids or fid_clean in seen_ids:
            return
        seen_ids.add(fid_clean)
        if bval is None:
            if fid_clean in baseline_values:
                bval = baseline_values[fid_clean]
            else:
                bval = CausalSCM._default_baseline(val)
        extracted.append(
            WaveExecutionFactor(
                factor_id=fid_clean,
                factor_kind="spurious_correlate",
                name=str(name),
                value=val,
                baseline_value=bval,
                parents=("task_complexity",),
                metadata=dict(meta) if isinstance(meta, Mapping) else {},
            )
        )

    for key in ("spurious_correlate", "spurious_covariate", "spurious_factors"):
        if key not in wave_record or wave_record[key] is None:
            continue
        raw = wave_record[key]
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                _add(str(k), str(k), v)
        elif isinstance(raw, (list, tuple)):
            for idx, item in enumerate(raw):
                if isinstance(item, WaveExecutionFactor):
                    _add(
                        item.factor_id,
                        item.name,
                        item.value,
                        item.baseline_value,
                        item.metadata,
                    )
                elif isinstance(item, Mapping):
                    fid = str(item.get("factor_id") or item.get("name") or f"{key}_{idx}")
                    name = str(item.get("name") or fid)
                    val = item.get("value", 1.0)
                    bval = item.get("baseline_value")
                    _add(fid, name, val, bval, item.get("metadata"))
                else:
                    fid = str(item)
                    _add(fid, fid, 1.0, 0.0)
        else:
            _add(key, key, raw)

    return extracted


def _coerce_wave_factor(item: WaveExecutionFactor | Mapping[str, Any]) -> WaveExecutionFactor:
    if isinstance(item, WaveExecutionFactor):
        return item
    fid = str(item.get("factor_id") or item.get("name") or "")
    fkind = str(item.get("factor_kind") or "custom")
    name = str(item.get("name") or fid)
    parents_raw = item.get("parents", ())
    parents = tuple(str(p) for p in parents_raw) if isinstance(parents_raw, (list, tuple)) else ()
    meta_raw = item.get("metadata")
    meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
    return WaveExecutionFactor(
        factor_id=fid,
        factor_kind=fkind,
        name=name,
        value=item.get("value"),
        baseline_value=item.get("baseline_value"),
        parents=parents,
        metadata=meta,
    )


def _direction_from_shapley(shapley_value: float) -> str:
    if shapley_value > _EPSILON:
        return "win_driver"
    if shapley_value < -_EPSILON:
        return "regression_driver"
    return "neutral"


def _build_rsi_recommendation(
    *,
    factor_kind: str,
    name: str,
    shapley_value: float,
    interventional_delta: float,
    direction: str,
    dr_ope_verdict: str | None = None,
) -> dict[str, Any]:
    low_magnitude = abs(shapley_value) < 0.02
    ope_rejected = dr_ope_verdict == "REJECTED"

    if direction == "neutral" or factor_kind == "spurious_correlate":
        action = "hold_inconclusive"
        mast_tag = "insufficient_causal_evidence"
        rationale = (
            f"Factor {factor_kind}={name} showed negligible causal effect "
            f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
        )
    elif factor_kind == "specialization_overlay":
        if direction == "win_driver":
            if low_magnitude or ope_rejected:
                action = "hold_inconclusive"
                mast_tag = "ope_rejected" if ope_rejected else "insufficient_causal_evidence"
                reason = "DR-OPE rejected" if ope_rejected else "effect magnitude below 0.02"
                rationale = (
                    f"Overlay {name} appears positive (shapley={shapley_value:+.4f}) "
                    f"but held inconclusive because {reason}."
                )
            else:
                action = "promote_overlay"
                mast_tag = "verified_overlay_gain"
                rationale = (
                    f"Overlay {name} drove positive outcome attribution "
                    f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
                )
        else:
            action = "revert_overlay"
            mast_tag = "overlay_regression"
            rationale = (
                f"Overlay {name} drove outcome regression "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
            )
    elif factor_kind == "decomposition_topology":
        action = "tune_topology"
        mast_tag = "topology_gain" if direction == "win_driver" else "topology_regression"
        rationale = (
            f"Topology {name} acted as a {direction} "
            f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
        )
    elif factor_kind == "tool_reflex":
        if direction == "regression_driver":
            action = "quarantine_reflex"
            mast_tag = "reflex_regression"
            rationale = (
                f"Tool reflex {name} caused outcome regression "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f}); quarantine recommended."
            )
        elif low_magnitude or ope_rejected:
            action = "hold_inconclusive"
            mast_tag = "ope_rejected" if ope_rejected else "insufficient_causal_evidence"
            rationale = (
                f"Tool reflex {name} showed modest positive attribution "
                f"(shapley={shapley_value:+.4f}); holding pending stronger evidence."
            )
        else:
            action = "tune_topology"
            mast_tag = "reflex_gain"
            rationale = (
                f"Tool reflex {name} contributed positive outcome gain "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
            )
    else:
        if direction == "win_driver" and (low_magnitude or ope_rejected):
            action = "hold_inconclusive"
            mast_tag = "ope_rejected" if ope_rejected else "insufficient_causal_evidence"
            rationale = (
                f"Factor {factor_kind}={name} held inconclusive "
                f"(shapley={shapley_value:+.4f}, ope={dr_ope_verdict or 'none'})."
            )
        else:
            action = "tune_topology"
            mast_tag = "factor_gain" if direction == "win_driver" else "factor_regression"
            rationale = (
                f"Factor {factor_kind}={name} acted as a {direction} "
                f"(shapley={shapley_value:+.4f}, interventional_delta={interventional_delta:+.4f})."
            )

    assert action in _VALID_RSI_ACTIONS
    return {
        "action": sanitize_text(action),
        "mast_tag": sanitize_text(mast_tag),
        "factor_kind": sanitize_text(factor_kind),
        "name": sanitize_text(name),
        "shapley_value": float(shapley_value),
        "interventional_delta": float(interventional_delta),
        "direction": sanitize_text(direction),
        "rationale": sanitize_text(rationale),
    }


def _normalize_historical_traces(
    historical_traces: Iterable[Any],
) -> list[LoggedTrace]:
    raw_items = list(historical_traces)
    if not raw_items:
        return []

    parsed: list[dict[str, Any]] = []
    action_counts: dict[str, int] = {}

    for idx, item in enumerate(raw_items):
        if isinstance(item, LoggedTrace):
            action_counts[item.action] = action_counts.get(item.action, 0) + 1
            parsed.append({"trace": item})
            continue
        if not isinstance(item, Mapping):
            continue

        ctx = item.get("context")
        if not isinstance(ctx, Mapping):
            ctx = item.get("features") if isinstance(item.get("features"), Mapping) else {}

        action_raw = _pick_first(
            item,
            (
                "action",
                "specialization_overlay",
                "overlay",
                "role",
                "model_tier",
                "tier",
                "model",
                "routed_model",
                "selected_model",
            ),
            "",
        )
        if isinstance(action_raw, (list, tuple, set, frozenset)):
            action = _normalize_overlay_value(action_raw)
        else:
            action = str(action_raw)

        reward_raw = _pick_first(
            item,
            ("reward", "utility", "outcome", "verified_pass", "pass_rate"),
            0.0,
        )
        reward = _to_float(reward_raw, 0.0)

        prop_raw = _pick_first(item, ("propensity", "p_log", "prob"), None)
        prop_val: float | None = None
        if prop_raw is not None:
            cand = _to_float(prop_raw, 0.0)
            if cand > 0.0:
                prop_val = cand

        mu_raw = _pick_first(item, ("outcome_pred", "mu_hat", "q_hat"), None)
        mu_val = _to_float(mu_raw, 0.0) if mu_raw is not None else None

        meta = item.get("metadata")
        trace_id = str(item.get("trace_id") or item.get("task_id") or f"hist-{idx}")

        action_counts[action] = action_counts.get(action, 0) + 1
        parsed.append(
            {
                "trace": None,
                "trace_id": trace_id,
                "context": dict(ctx),
                "action": action,
                "propensity": prop_val,
                "reward": reward,
                "outcome_pred": mu_val,
                "metadata": dict(meta) if isinstance(meta, Mapping) else None,
            }
        )

    total = max(1, len(parsed))
    normalized: list[LoggedTrace] = []
    for entry in parsed:
        if entry["trace"] is not None:
            tr: LoggedTrace = entry["trace"]
            if tr.propensity <= 0.0 or not math.isfinite(tr.propensity):
                emp = action_counts.get(tr.action, 1) / total
                prop = min(0.95, max(0.05, emp))
                normalized.append(
                    LoggedTrace(
                        trace_id=tr.trace_id,
                        context=dict(tr.context),
                        action=tr.action,
                        propensity=prop,
                        reward=tr.reward,
                        outcome_pred=tr.outcome_pred,
                        metadata=dict(tr.metadata) if tr.metadata is not None else None,
                    )
                )
            else:
                normalized.append(tr)
            continue

        prop = entry["propensity"]
        if prop is None or prop <= 0.0:
            emp = action_counts.get(entry["action"], 1) / total
            prop = min(0.95, max(0.05, emp))

        normalized.append(
            LoggedTrace(
                trace_id=entry["trace_id"],
                context=entry["context"],
                action=entry["action"],
                propensity=float(prop),
                reward=float(entry["reward"]),
                outcome_pred=entry["outcome_pred"],
                metadata=entry["metadata"],
            )
        )

    return normalized


@dataclass(frozen=True)
class WaveExecutionFactor:
    """A single causal or spurious factor in a wave execution record."""

    factor_id: str
    factor_kind: str
    name: str
    value: Any
    baseline_value: Any
    parents: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "factor_kind": self.factor_kind,
            "name": self.name,
            "value": self.value,
            "baseline_value": self.baseline_value,
            "parents": list(self.parents),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WaveAttributionEntry:
    """Causal attribution score and counterfactual deltas for a single wave factor."""

    factor_id: str
    factor_kind: str
    name: str
    responsibility: float
    shapley_value: float
    interventional_delta: float
    counterfactual_pass_delta: float
    counterfactual_cost_delta: float
    direction: str
    is_root_cause: bool
    confidence: float
    evidence_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "factor_id": self.factor_id,
            "factor_kind": self.factor_kind,
            "name": self.name,
            "responsibility": self.responsibility,
            "shapley_value": self.shapley_value,
            "interventional_delta": self.interventional_delta,
            "counterfactual_pass_delta": self.counterfactual_pass_delta,
            "counterfactual_cost_delta": self.counterfactual_cost_delta,
            "direction": self.direction,
            "is_root_cause": self.is_root_cause,
            "confidence": self.confidence,
            "evidence_count": self.evidence_count,
        }


@dataclass(frozen=True)
class WaveCausalAttributionReport:
    """Complete counterfactual attribution report for a single wave execution."""

    wave_id: str
    trace_id: str
    outcome_metric: str
    factual_outcome: float
    baseline_outcome: float
    net_delta: float
    attributions: tuple[WaveAttributionEntry, ...]
    top_win_drivers: tuple[str, ...]
    top_regression_drivers: tuple[str, ...]
    confounding_adjusted: bool
    dr_ope_summary: dict[str, Any] | None
    rsi_recommendations: tuple[dict[str, Any], ...]
    report_sha256: str

    def _payload_without_sha(self) -> dict[str, Any]:
        return {
            "wave_id": self.wave_id,
            "trace_id": self.trace_id,
            "outcome_metric": self.outcome_metric,
            "factual_outcome": self.factual_outcome,
            "baseline_outcome": self.baseline_outcome,
            "net_delta": self.net_delta,
            "attributions": [entry.to_dict() for entry in self.attributions],
            "top_win_drivers": list(self.top_win_drivers),
            "top_regression_drivers": list(self.top_regression_drivers),
            "confounding_adjusted": self.confounding_adjusted,
            "dr_ope_summary": dict(self.dr_ope_summary) if self.dr_ope_summary is not None else None,
            "rsi_recommendations": [dict(rec) for rec in self.rsi_recommendations],
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_without_sha()
        payload["report_sha256"] = self.report_sha256
        return payload

    def canonical_sha256(self) -> str:
        canonical = json.dumps(
            self._payload_without_sha(),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_rsi_evidence(self) -> dict[str, Any]:
        sanitized = _sanitize_value(self.to_dict())
        sanitized["report_sha256"] = self.report_sha256
        return sanitized


def build_wave_execution_dag(
    wave_record: Mapping[str, Any],
    *,
    mechanism_weights: Mapping[str, float] | None = None,
) -> ExecutionDAG:
    """Build a structural ExecutionDAG from a wave or PR execution record."""
    wave_id = str(wave_record.get("wave_id", ""))
    trace_id = str(wave_record.get("trace_id") or wave_id or "wave-trace")
    outcome_metric, factual_outcome = _extract_outcome(wave_record)
    baseline_outcome = _to_float(wave_record.get("baseline_outcome"), 0.0)
    cost_usd = _to_float(wave_record.get("cost_usd"), 0.0)
    baseline_cost_usd = _to_float(wave_record.get("baseline_cost_usd"), cost_usd)
    complexity = _normalize_complexity(wave_record.get("task_complexity", 0.5))

    baseline_values_raw = wave_record.get("baseline_values")
    baseline_values: dict[str, Any] = (
        dict(baseline_values_raw) if isinstance(baseline_values_raw, Mapping) else {}
    )

    factor_cost_effects_raw = wave_record.get("factor_cost_effects")
    factor_cost_effects: dict[str, float] = (
        {str(k): _to_float(v, 0.0) for k, v in factor_cost_effects_raw.items()}
        if isinstance(factor_cost_effects_raw, Mapping)
        else {}
    )

    explicit_effects: dict[str, float] = {}
    if isinstance(mechanism_weights, Mapping):
        for k, v in mechanism_weights.items():
            explicit_effects[str(k)] = _to_float(v, 0.0)
    factor_effects_raw = wave_record.get("factor_effects")
    if isinstance(factor_effects_raw, Mapping):
        for k, v in factor_effects_raw.items():
            explicit_effects[str(k)] = _to_float(v, 0.0)

    topo_val = _pick_first(wave_record, ("decomposition_topology", "topology"), "default")
    topo_str = str(topo_val)
    topo_base = str(_pick_first(baseline_values, ("decomposition_topology", "topology"), "default"))

    overlay_raw = _pick_first(
        wave_record, ("specialization_overlay", "overlay", "overlay_ids"), "none"
    )
    overlay_str = _normalize_overlay_value(overlay_raw)
    overlay_base_raw = _pick_first(
        baseline_values, ("specialization_overlay", "overlay", "overlay_ids"), "none"
    )
    overlay_base = _normalize_overlay_value(overlay_base_raw)

    reflex_val = _pick_first(wave_record, ("tool_reflex", "reflex_id"), "none")
    reflex_str = str(reflex_val)
    reflex_base = str(_pick_first(baseline_values, ("tool_reflex", "reflex_id"), "none"))

    tier_val = wave_record.get("model_tier", "default")
    tier_str = str(tier_val) if tier_val is not None else "default"
    tier_base = str(baseline_values.get("model_tier", "default"))

    causal_factors: list[WaveExecutionFactor] = [
        WaveExecutionFactor(
            factor_id="decomposition_topology",
            factor_kind="decomposition_topology",
            name=topo_str,
            value=topo_str,
            baseline_value=topo_base,
            parents=("task_complexity",),
        ),
        WaveExecutionFactor(
            factor_id="specialization_overlay",
            factor_kind="specialization_overlay",
            name=overlay_str,
            value=overlay_str,
            baseline_value=overlay_base,
            parents=("task_complexity", "decomposition_topology"),
        ),
        WaveExecutionFactor(
            factor_id="tool_reflex",
            factor_kind="tool_reflex",
            name=reflex_str,
            value=reflex_str,
            baseline_value=reflex_base,
            parents=("task_complexity",),
        ),
        WaveExecutionFactor(
            factor_id="model_tier",
            factor_kind="model_tier",
            name=tier_str,
            value=tier_str,
            baseline_value=tier_base,
            parents=("task_complexity",),
        ),
    ]

    if "guard_policy" in wave_record and wave_record["guard_policy"] is not None:
        guard_str = str(wave_record["guard_policy"])
        guard_base = str(baseline_values.get("guard_policy", "default"))
        causal_factors.append(
            WaveExecutionFactor(
                factor_id="guard_policy",
                factor_kind="guard_policy",
                name=guard_str,
                value=guard_str,
                baseline_value=guard_base,
                parents=("task_complexity",),
            )
        )

    causal_ids = {f.factor_id for f in causal_factors}
    spurious_factors: list[WaveExecutionFactor] = []

    raw_extra = wave_record.get("factors")
    if isinstance(raw_extra, (list, tuple)):
        for item in raw_extra:
            if not isinstance(item, (WaveExecutionFactor, Mapping)):
                continue
            factor = _coerce_wave_factor(item)
            if not factor.factor_id or factor.factor_id in ("task_complexity", "outcome"):
                continue
            if factor.factor_kind == "spurious_correlate":
                spurious_factors.append(
                    WaveExecutionFactor(
                        factor_id=factor.factor_id,
                        factor_kind="spurious_correlate",
                        name=factor.name,
                        value=factor.value,
                        baseline_value=(
                            factor.baseline_value
                            if factor.baseline_value is not None
                            else baseline_values.get(
                                factor.factor_id, CausalSCM._default_baseline(factor.value)
                            )
                        ),
                        parents=("task_complexity",),
                        metadata=dict(factor.metadata),
                    )
                )
            elif factor.factor_id not in causal_ids:
                parents = factor.parents if factor.parents else ("task_complexity",)
                bval = (
                    factor.baseline_value
                    if factor.baseline_value is not None
                    else baseline_values.get(
                        factor.factor_id, CausalSCM._default_baseline(factor.value)
                    )
                )
                causal_factors.append(
                    WaveExecutionFactor(
                        factor_id=factor.factor_id,
                        factor_kind=factor.factor_kind,
                        name=factor.name,
                        value=factor.value,
                        baseline_value=bval,
                        parents=parents,
                        metadata=dict(factor.metadata),
                    )
                )
                causal_ids.add(factor.factor_id)

    reserved_ids = set(causal_ids) | {"task_complexity", "outcome"} | {
        f.factor_id for f in spurious_factors
    }
    spurious_factors.extend(
        _extract_spurious_factors(wave_record, baseline_values, reserved_ids)
    )

    causal_parent_ids = [f.factor_id for f in causal_factors]
    spurious_ids = [f.factor_id for f in spurious_factors]
    all_node_ids = {"task_complexity", "outcome", *causal_parent_ids, *spurious_ids}

    # Compute structural effects for each causal factor.
    has_explicit_for_causal = any(pid in explicit_effects for pid in causal_parent_ids)
    effects_map: dict[str, float] = {}
    if has_explicit_for_causal:
        for f in causal_factors:
            effects_map[f.factor_id] = float(explicit_effects.get(f.factor_id, 0.0))
    else:
        net_delta = factual_outcome - baseline_outcome
        active_factors = [f for f in causal_factors if not _values_equal(f.value, f.baseline_value)]
        total_weight = sum(
            _DEFAULT_PRIOR_WEIGHTS.get(f.factor_kind, _DEFAULT_CUSTOM_PRIOR_WEIGHT)
            for f in active_factors
        )
        for f in causal_factors:
            if not _values_equal(f.value, f.baseline_value) and total_weight > 0.0:
                w = _DEFAULT_PRIOR_WEIGHTS.get(f.factor_kind, _DEFAULT_CUSTOM_PRIOR_WEIGHT)
                effects_map[f.factor_id] = net_delta * (w / total_weight)
            else:
                effects_map[f.factor_id] = 0.0

    nodes: dict[str, CausalNode] = {
        "task_complexity": CausalNode(
            node_id="task_complexity",
            parents=(),
            value=complexity,
            metadata={
                "factor_kind": "confounder",
                "name": "task_complexity",
                "baseline_value": 0.5,
                "causal": False,
            },
        )
    }

    for f in causal_factors:
        valid_parents = tuple(p for p in f.parents if p in all_node_ids and p != f.factor_id)
        if not valid_parents:
            valid_parents = ("task_complexity",)
        factual_val = f.value

        def _make_passthrough(default_val: Any, nid: str) -> Callable[[dict[str, Any], dict[str, Any]], Any]:
            return lambda _pvals, noise: noise.get(nid, default_val)

        meta = dict(f.metadata)
        meta.update(
            {
                "factor_kind": f.factor_kind,
                "name": f.name,
                "baseline_value": f.baseline_value,
                "effect": effects_map[f.factor_id],
                "cost_effect": factor_cost_effects.get(f.factor_id),
                "causal": True,
            }
        )
        nodes[f.factor_id] = CausalNode(
            node_id=f.factor_id,
            parents=valid_parents,
            mechanism=_make_passthrough(factual_val, f.factor_id),
            value=factual_val,
            metadata=meta,
        )

    for s in spurious_factors:
        meta = dict(s.metadata)
        meta.update(
            {
                "factor_kind": "spurious_correlate",
                "name": s.name,
                "baseline_value": s.baseline_value,
                "effect": 0.0,
                "cost_effect": 0.0,
                "causal": False,
            }
        )
        nodes[s.factor_id] = CausalNode(
            node_id=s.factor_id,
            parents=("task_complexity",),
            mechanism=lambda _pvals, noise, _nid=s.factor_id, _v=s.value: noise.get(_nid, _v),
            value=s.value,
            metadata=meta,
        )

    custom_mechanism = wave_record.get("mechanism")
    if callable(custom_mechanism):
        outcome_mech = custom_mechanism
    else:
        factual_map = {f.factor_id: f.value for f in causal_factors}
        baseline_map = {f.factor_id: f.baseline_value for f in causal_factors}
        eff_snapshot = dict(effects_map)
        pids_snapshot = tuple(causal_parent_ids)

        def outcome_mech(parent_vals: dict[str, Any], noise: dict[str, Any]) -> float:
            val = factual_outcome + float(noise.get("outcome", 0.0))
            for pid in pids_snapshot:
                ep = eff_snapshot[pid]
                if ep == 0.0:
                    continue
                fp = factual_map[pid]
                bp = baseline_map[pid]
                pv = parent_vals.get(pid, fp)
                if _values_equal(pv, fp):
                    continue
                if (
                    _is_numeric(fp)
                    and _is_numeric(pv)
                    and _is_numeric(bp)
                    and abs(float(fp) - float(bp)) > 1e-12
                ):
                    val += ep * ((float(pv) - float(fp)) / (float(fp) - float(bp)))
                else:
                    val -= ep
            return float(val)

    nodes["outcome"] = CausalNode(
        node_id="outcome",
        parents=tuple(causal_parent_ids),
        mechanism=outcome_mech,
        value=factual_outcome,
        metadata={
            "factor_kind": "outcome",
            "name": outcome_metric,
            "baseline_value": baseline_outcome,
            "causal": False,
        },
    )

    dag = ExecutionDAG(
        nodes=nodes,
        trace_id=trace_id,
        metadata={
            "wave_id": wave_id,
            "outcome_metric": outcome_metric,
            "factual_outcome": factual_outcome,
            "baseline_outcome": baseline_outcome,
            "cost_usd": cost_usd,
            "baseline_cost_usd": baseline_cost_usd,
            "rework_cycles": wave_record.get("rework_cycles"),
            "wall_sec": wave_record.get("wall_sec"),
            "causal_factors": list(causal_parent_ids),
            "spurious_factors": list(spurious_ids),
        },
    )
    # Validate acyclicity immediately.
    dag.topological_order()
    return dag


def attribute_wave_outcome(
    wave_record: Mapping[str, Any],
    *,
    baseline_record: Mapping[str, Any] | None = None,
    outcome_node: str = "outcome",
    historical_traces: Iterable[Any] | None = None,
    min_ess: float = 20.0,
) -> WaveCausalAttributionReport:
    """Attribute a wave execution outcome across causal and spurious factors with optional DR-OPE."""
    merged_record: dict[str, Any] = dict(wave_record)
    merged_baselines: dict[str, Any] = (
        dict(wave_record["baseline_values"])
        if isinstance(wave_record.get("baseline_values"), Mapping)
        else {}
    )

    if baseline_record is not None:
        _, base_rec_outcome = _extract_outcome(baseline_record)
        if "baseline_outcome" not in merged_record or merged_record["baseline_outcome"] is None:
            merged_record["baseline_outcome"] = base_rec_outcome
        if "baseline_cost_usd" not in merged_record or merged_record["baseline_cost_usd"] is None:
            if "cost_usd" in baseline_record and baseline_record["cost_usd"] is not None:
                merged_record["baseline_cost_usd"] = _to_float(baseline_record["cost_usd"], 0.0)
        for key in (
            "decomposition_topology",
            "topology",
            "specialization_overlay",
            "overlay",
            "overlay_ids",
            "tool_reflex",
            "reflex_id",
            "model_tier",
            "guard_policy",
        ):
            if key in baseline_record and baseline_record[key] is not None:
                merged_baselines.setdefault(key, baseline_record[key])
        for sp_key in ("spurious_correlate", "spurious_covariate", "spurious_factors"):
            if sp_key in baseline_record and baseline_record[sp_key] is not None:
                sp_val = baseline_record[sp_key]
                if isinstance(sp_val, Mapping):
                    for k, v in sp_val.items():
                        merged_baselines.setdefault(str(k), v)
                elif isinstance(sp_val, (list, tuple)):
                    for idx, item in enumerate(sp_val):
                        if isinstance(item, WaveExecutionFactor):
                            merged_baselines.setdefault(item.factor_id, item.value)
                        elif isinstance(item, Mapping):
                            fid = str(item.get("factor_id") or item.get("name") or f"{sp_key}_{idx}")
                            if "value" in item:
                                merged_baselines.setdefault(fid, item["value"])
                else:
                    merged_baselines.setdefault(sp_key, sp_val)

    merged_record["baseline_values"] = merged_baselines

    dag = build_wave_execution_dag(merged_record)
    dag_meta = dag.metadata or {}
    wave_id = str(dag_meta.get("wave_id", ""))
    outcome_metric = str(dag_meta.get("outcome_metric", "outcome"))
    factual_outcome = _to_float(dag.nodes[outcome_node].value, 0.0)
    baseline_outcome = _to_float(dag_meta.get("baseline_outcome"), 0.0)
    net_delta = factual_outcome - baseline_outcome
    factual_cost = _to_float(dag_meta.get("cost_usd"), 0.0)
    baseline_cost = _to_float(dag_meta.get("baseline_cost_usd"), factual_cost)

    causal_ids = [str(nid) for nid in dag_meta.get("causal_factors", []) if nid in dag.nodes]
    spurious_ids = [str(nid) for nid in dag_meta.get("spurious_factors", []) if nid in dag.nodes]
    candidates = causal_ids + spurious_ids

    baselines: dict[str, Any] = {}
    for nid in candidates:
        meta = dag.nodes[nid].metadata or {}
        if "baseline_value" in meta:
            baselines[nid] = meta["baseline_value"]
        else:
            baselines[nid] = CausalSCM._default_baseline(dag.nodes[nid].value)

    blame_scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node=outcome_node,
        candidate_nodes=candidates,
        baseline_values=baselines,
    )
    score_by_id = {s.node_id: s for s in blame_scores}

    # Confounding adjustment via DoublyRobustOPE when historical traces are provided.
    confounding_adjusted = False
    dr_ope_summary: dict[str, Any] | None = None
    norm_traces: list[LoggedTrace] = []
    if historical_traces is not None:
        norm_traces = _normalize_historical_traces(historical_traces)
        if norm_traces:
            factual_overlay = str(dag.nodes["specialization_overlay"].value) if "specialization_overlay" in dag.nodes else "none"
            factual_tier = str(dag.nodes["model_tier"].value) if "model_tier" in dag.nodes else "default"
            if factual_overlay not in ("", "none", "default"):
                primary_action = factual_overlay
            elif factual_tier not in ("", "default"):
                primary_action = factual_tier
            else:
                primary_action = "default"

            ope_res = evaluate_routing_policy_dr_ope(
                norm_traces,
                {"default": primary_action},
                baseline_value=baseline_outcome,
                min_ess=min_ess,
            )
            confounding_adjusted = True
            dr_ope_summary = {
                "ips": ope_res.ips,
                "snips": ope_res.snips,
                "dm": ope_res.dm,
                "dr": ope_res.dr,
                "ess": ope_res.ess,
                "ci_low": ope_res.ci_low,
                "ci_high": ope_res.ci_high,
                "standard_error": ope_res.standard_error,
                "verdict": ope_res.verdict,
                "n_traces": ope_res.n_traces,
                "clipping_rate": ope_res.clipping_rate,
                "reason": ope_res.reason,
            }

    evidence_count = max(1, len(norm_traces))
    ope_verdict = dr_ope_summary["verdict"] if dr_ope_summary is not None else None

    entries: list[WaveAttributionEntry] = []
    for nid in candidates:
        node = dag.nodes[nid]
        meta = node.metadata or {}
        score = score_by_id.get(
            nid,
            BlameScore(
                node_id=nid,
                responsibility=0.0,
                shapley_value=0.0,
                interventional_delta=0.0,
                is_root_cause=False,
            ),
        )
        cf_res = CausalSCM.counterfactual_replay(
            dag,
            do={nid: baselines[nid]},
            outcome_node=outcome_node,
            baseline_outcome=factual_outcome,
        )
        cf_pass_delta = (
            float(cf_res["counterfactual_outcome"]) - factual_outcome
            if cf_res["counterfactual_outcome"] is not None
            else 0.0
        )

        is_causal = bool(meta.get("causal", False))
        unchanged = _values_equal(node.value, baselines[nid])
        cost_eff = meta.get("cost_effect")
        if not is_causal or unchanged:
            cf_cost_delta = 0.0
        elif cost_eff is not None:
            cf_cost_delta = -float(cost_eff)
        else:
            cf_cost_delta = (baseline_cost - factual_cost) * score.responsibility

        direction = _direction_from_shapley(score.shapley_value)
        if not is_causal or direction == "neutral":
            confidence = 0.0
        else:
            mag = min(1.0, abs(score.shapley_value) / 0.25)
            if confounding_adjusted:
                sample_factor = min(1.0, 0.5 + 0.5 * (evidence_count / max(1.0, min_ess)))
                if ope_verdict == "CONFIRMED":
                    ope_factor = 1.0
                elif ope_verdict == "REJECTED":
                    ope_factor = 0.35 if direction == "win_driver" else 1.0
                else:
                    ope_factor = 0.65
            else:
                sample_factor = 0.6
                ope_factor = 0.85
            confidence = max(0.0, min(1.0, mag * sample_factor * ope_factor))

        entries.append(
            WaveAttributionEntry(
                factor_id=nid,
                factor_kind=str(meta.get("factor_kind", nid)),
                name=str(meta.get("name", nid)),
                responsibility=float(score.responsibility),
                shapley_value=float(score.shapley_value),
                interventional_delta=float(score.interventional_delta),
                counterfactual_pass_delta=float(cf_pass_delta),
                counterfactual_cost_delta=float(cf_cost_delta),
                direction=direction,
                is_root_cause=bool(score.is_root_cause and is_causal),
                confidence=float(confidence),
                evidence_count=evidence_count,
            )
        )

    entries.sort(key=lambda e: (-e.responsibility, -abs(e.shapley_value), e.factor_id))

    top_win_drivers = tuple(
        e.name
        for e in sorted(
            (x for x in entries if x.direction == "win_driver"),
            key=lambda x: (-x.shapley_value, x.factor_id),
        )
    )
    top_regression_drivers = tuple(
        e.name
        for e in sorted(
            (x for x in entries if x.direction == "regression_driver"),
            key=lambda x: (x.shapley_value, x.factor_id),
        )
    )

    recs: list[dict[str, Any]] = []
    for e in sorted(entries, key=lambda x: (-abs(x.shapley_value), x.factor_id)):
        if e.direction == "neutral" or e.factor_kind == "spurious_correlate":
            continue
        recs.append(
            _build_rsi_recommendation(
                factor_kind=e.factor_kind,
                name=e.name,
                shapley_value=e.shapley_value,
                interventional_delta=e.interventional_delta,
                direction=e.direction,
                dr_ope_verdict=ope_verdict,
            )
        )
    if not recs:
        recs.append(
            _build_rsi_recommendation(
                factor_kind="wave",
                name=wave_id or dag.trace_id,
                shapley_value=0.0,
                interventional_delta=0.0,
                direction="neutral",
                dr_ope_verdict=ope_verdict,
            )
        )

    provisional = WaveCausalAttributionReport(
        wave_id=wave_id,
        trace_id=dag.trace_id,
        outcome_metric=outcome_metric,
        factual_outcome=factual_outcome,
        baseline_outcome=baseline_outcome,
        net_delta=net_delta,
        attributions=tuple(entries),
        top_win_drivers=top_win_drivers,
        top_regression_drivers=top_regression_drivers,
        confounding_adjusted=confounding_adjusted,
        dr_ope_summary=dr_ope_summary,
        rsi_recommendations=tuple(recs),
        report_sha256="",
    )
    return WaveCausalAttributionReport(
        wave_id=provisional.wave_id,
        trace_id=provisional.trace_id,
        outcome_metric=provisional.outcome_metric,
        factual_outcome=provisional.factual_outcome,
        baseline_outcome=provisional.baseline_outcome,
        net_delta=provisional.net_delta,
        attributions=provisional.attributions,
        top_win_drivers=provisional.top_win_drivers,
        top_regression_drivers=provisional.top_regression_drivers,
        confounding_adjusted=provisional.confounding_adjusted,
        dr_ope_summary=provisional.dr_ope_summary,
        rsi_recommendations=provisional.rsi_recommendations,
        report_sha256=provisional.canonical_sha256(),
    )


def attribute_wave_cohort(
    wave_records: Sequence[Mapping[str, Any]],
    *,
    baseline_records: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    historical_traces: Iterable[Any] | None = None,
    wave_id: str = "",
) -> dict[str, Any]:
    """Aggregate causal wave attribution across a cohort of execution records."""
    trace_list = list(historical_traces) if historical_traces is not None else None
    reports: list[WaveCausalAttributionReport] = []

    for idx, rec in enumerate(wave_records):
        if isinstance(baseline_records, Mapping):
            base_rec: Mapping[str, Any] | None = baseline_records
        elif isinstance(baseline_records, Sequence) and idx < len(baseline_records):
            base_rec = baseline_records[idx]
        else:
            base_rec = None
        reports.append(
            attribute_wave_outcome(
                rec,
                baseline_record=base_rec,
                historical_traces=trace_list,
            )
        )

    record_count = len(reports)
    if record_count == 0:
        empty_rec = _build_rsi_recommendation(
            factor_kind="cohort",
            name=wave_id or "empty",
            shapley_value=0.0,
            interventional_delta=0.0,
            direction="neutral",
            dr_ope_verdict=None,
        )
        rsi_evidence = _sanitize_value(
            {
                "wave_id": wave_id,
                "record_count": 0,
                "mean_factual_outcome": 0.0,
                "mean_baseline_outcome": 0.0,
                "mean_net_delta": 0.0,
                "top_win_drivers": [],
                "top_regression_drivers": [],
                "confounding_adjusted": False,
                "dr_ope_summary": None,
                "rsi_recommendations": [empty_rec],
            }
        )
        return {
            "wave_id": wave_id,
            "record_count": 0,
            "mean_factual_outcome": 0.0,
            "mean_baseline_outcome": 0.0,
            "mean_net_delta": 0.0,
            "by_factor": [],
            "top_win_drivers": [],
            "top_regression_drivers": [],
            "confounding_adjusted": False,
            "dr_ope_summary": None,
            "rsi_recommendations": [empty_rec],
            "rsi_evidence": rsi_evidence,
            "reports": [],
        }

    resolved_wave_id = wave_id or reports[0].wave_id
    mean_factual = sum(r.factual_outcome for r in reports) / record_count
    mean_baseline = sum(r.baseline_outcome for r in reports) / record_count
    mean_net = sum(r.net_delta for r in reports) / record_count

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for report in reports:
        for entry in report.attributions:
            key = (entry.factor_kind, entry.name)
            bucket = grouped.get(key)
            if bucket is None:
                bucket = {
                    "factor_kind": entry.factor_kind,
                    "name": entry.name,
                    "count": 0,
                    "total_shapley": 0.0,
                    "total_responsibility": 0.0,
                    "total_interventional_delta": 0.0,
                    "total_cf_pass_delta": 0.0,
                    "total_cf_cost_delta": 0.0,
                    "win_count": 0,
                    "regression_count": 0,
                    "neutral_count": 0,
                }
                grouped[key] = bucket
            bucket["count"] += 1
            bucket["total_shapley"] += entry.shapley_value
            bucket["total_responsibility"] += entry.responsibility
            bucket["total_interventional_delta"] += entry.interventional_delta
            bucket["total_cf_pass_delta"] += entry.counterfactual_pass_delta
            bucket["total_cf_cost_delta"] += entry.counterfactual_cost_delta
            if entry.direction == "win_driver":
                bucket["win_count"] += 1
            elif entry.direction == "regression_driver":
                bucket["regression_count"] += 1
            else:
                bucket["neutral_count"] += 1

    by_factor: list[dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        b = grouped[key]
        cnt = b["count"]
        mean_shapley = b["total_shapley"] / cnt
        by_factor.append(
            {
                "factor_kind": b["factor_kind"],
                "name": b["name"],
                "count": cnt,
                "mean_shapley": mean_shapley,
                "total_shapley": b["total_shapley"],
                "mean_responsibility": b["total_responsibility"] / cnt,
                "mean_interventional_delta": b["total_interventional_delta"] / cnt,
                "mean_counterfactual_pass_delta": b["total_cf_pass_delta"] / cnt,
                "mean_counterfactual_cost_delta": b["total_cf_cost_delta"] / cnt,
                "win_count": b["win_count"],
                "regression_count": b["regression_count"],
                "neutral_count": b["neutral_count"],
                "direction": _direction_from_shapley(mean_shapley),
            }
        )

    top_win_drivers = sorted(
        (d for d in by_factor if d["mean_shapley"] > _EPSILON),
        key=lambda d: (-d["mean_shapley"], d["factor_kind"], d["name"]),
    )
    top_regression_drivers = sorted(
        (d for d in by_factor if d["mean_shapley"] < -_EPSILON),
        key=lambda d: (d["mean_shapley"], d["factor_kind"], d["name"]),
    )

    confounding_adjusted = any(r.confounding_adjusted for r in reports)
    dr_ope_summary = next(
        (dict(r.dr_ope_summary) for r in reports if r.dr_ope_summary is not None),
        None,
    )
    ope_verdict = dr_ope_summary["verdict"] if dr_ope_summary is not None else None

    cohort_recs: list[dict[str, Any]] = []
    for d in sorted(by_factor, key=lambda x: (-abs(x["mean_shapley"]), x["factor_kind"], x["name"])):
        if d["direction"] == "neutral" or d["factor_kind"] == "spurious_correlate":
            continue
        cohort_recs.append(
            _build_rsi_recommendation(
                factor_kind=d["factor_kind"],
                name=d["name"],
                shapley_value=d["mean_shapley"],
                interventional_delta=d["mean_interventional_delta"],
                direction=d["direction"],
                dr_ope_verdict=ope_verdict,
            )
        )
    if not cohort_recs:
        cohort_recs.append(
            _build_rsi_recommendation(
                factor_kind="cohort",
                name=resolved_wave_id or "cohort",
                shapley_value=0.0,
                interventional_delta=0.0,
                direction="neutral",
                dr_ope_verdict=ope_verdict,
            )
        )

    rsi_evidence = _sanitize_value(
        {
            "wave_id": resolved_wave_id,
            "record_count": record_count,
            "mean_factual_outcome": mean_factual,
            "mean_baseline_outcome": mean_baseline,
            "mean_net_delta": mean_net,
            "top_win_drivers": top_win_drivers,
            "top_regression_drivers": top_regression_drivers,
            "confounding_adjusted": confounding_adjusted,
            "dr_ope_summary": dr_ope_summary,
            "rsi_recommendations": cohort_recs,
        }
    )

    return {
        "wave_id": resolved_wave_id,
        "record_count": record_count,
        "mean_factual_outcome": mean_factual,
        "mean_baseline_outcome": mean_baseline,
        "mean_net_delta": mean_net,
        "by_factor": by_factor,
        "top_win_drivers": top_win_drivers,
        "top_regression_drivers": top_regression_drivers,
        "confounding_adjusted": confounding_adjusted,
        "dr_ope_summary": dr_ope_summary,
        "rsi_recommendations": cohort_recs,
        "rsi_evidence": rsi_evidence,
        "reports": [r.to_dict() for r in reports],
    }


# ---------------------------------------------------------------------------
# Causal Squad Synergy Attribution Engine
# ---------------------------------------------------------------------------

_GENERALIST_ARM_LABELS = frozenset({"generalist", "generalist_matched_budget", "baseline"})
_VALID_MEMBER_STATUSES = frozenset(
    {"synergy_driver", "solid_contributor", "redundant", "regressing", "spurious_neutral"}
)
_VALID_SQUAD_RECOMMENDATIONS = frozenset(
    {"promote_squad", "expand_squad", "prune_member", "retire_squad", "hold_inconclusive"}
)


def _to_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("false", "0", "no", "off", "absent"):
            return False
        if low in ("true", "1", "yes", "on", "present"):
            return True
    return bool(value)


@dataclass(frozen=True)
class SquadMemberAttributionV1:
    """Causal synergy attribution for a single member inside a squad."""

    member_id: str
    base_role: str
    overlay_id: str
    shapley_contribution: float
    counterfactual_drop_delta: float
    solo_pass_rate: float
    marginal_synergy: float
    status: str
    evidence_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_id": self.member_id,
            "base_role": self.base_role,
            "overlay_id": self.overlay_id,
            "shapley_contribution": self.shapley_contribution,
            "counterfactual_drop_delta": self.counterfactual_drop_delta,
            "solo_pass_rate": self.solo_pass_rate,
            "marginal_synergy": self.marginal_synergy,
            "status": self.status,
            "evidence_count": self.evidence_count,
        }


@dataclass(frozen=True)
class SquadSynergyAttributionV1:
    """Complete causal synergy attribution report for a specialist squad."""

    squad_id: str
    squad_pass_rate: float
    best_solo_pass_rate: float
    generalist_pass_rate: float
    synergy_delta: float
    super_additive_synergy: float
    member_attributions: tuple[SquadMemberAttributionV1, ...]
    spurious_attributions: tuple[dict[str, Any], ...]
    synergy_drivers: tuple[str, ...]
    redundant_members: tuple[str, ...]
    regressing_members: tuple[str, ...]
    recommendation: str
    confounding_adjusted: bool
    dr_ope_summary: dict[str, Any] | None
    evidence_count: int
    report_sha256: str

    def _payload_without_sha(self) -> dict[str, Any]:
        return {
            "squad_id": self.squad_id,
            "squad_pass_rate": self.squad_pass_rate,
            "best_solo_pass_rate": self.best_solo_pass_rate,
            "generalist_pass_rate": self.generalist_pass_rate,
            "synergy_delta": self.synergy_delta,
            "super_additive_synergy": self.super_additive_synergy,
            "member_attributions": [m.to_dict() for m in self.member_attributions],
            "spurious_attributions": [dict(s) for s in self.spurious_attributions],
            "synergy_drivers": list(self.synergy_drivers),
            "redundant_members": list(self.redundant_members),
            "regressing_members": list(self.regressing_members),
            "recommendation": self.recommendation,
            "confounding_adjusted": self.confounding_adjusted,
            "dr_ope_summary": dict(self.dr_ope_summary) if self.dr_ope_summary is not None else None,
            "evidence_count": self.evidence_count,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_without_sha()
        payload["report_sha256"] = self.report_sha256
        return payload

    def canonical_sha256(self) -> str:
        canonical = json.dumps(
            self._payload_without_sha(),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_rsi_evidence(self) -> dict[str, Any]:
        raw = {
            "squad_id": self.squad_id,
            "recommendation": self.recommendation,
            "synergy_delta": self.synergy_delta,
            "super_additive_synergy": self.super_additive_synergy,
            "synergy_drivers": list(self.synergy_drivers),
            "redundant_members": list(self.redundant_members),
            "regressing_members": list(self.regressing_members),
            "evidence_count": self.evidence_count,
            "report_sha256": self.report_sha256,
        }
        sanitized = _sanitize_value(raw)
        sanitized["report_sha256"] = self.report_sha256
        return sanitized


def attribute_squad_synergy(
    squad_records: Sequence[Mapping[str, Any]],
    solo_records: Sequence[Mapping[str, Any]],
    *,
    squad_id: str = "",
    historical_traces: Iterable[Any] | None = None,
    min_ess: float = 20.0,
    min_synergy_lift: float = 0.05,
    min_evidence: int = 3,
) -> SquadSynergyAttributionV1:
    """Attribute squad outcome synergy across members and spurious covariates via ExecutionDAG + CausalSCM."""
    resolved_squad_id = str(squad_id).strip()
    evidence_count = len(squad_records)

    # 1. Parse squad records, members, ablation subsets, and spurious covariates.
    member_order: list[str] = []
    member_meta: dict[str, dict[str, Any]] = {}
    member_contrib_scores: dict[str, list[float]] = {}
    member_active_counts: dict[str, int] = {}
    subset_outcomes: dict[frozenset[str], list[float]] = {}
    squad_generalist_outcomes: list[float] = []
    complexities: list[float] = []
    spurious_by_id: dict[str, WaveExecutionFactor] = {}
    reserved_spurious = {"task_complexity", "squad_interaction", "outcome"}

    for rec in squad_records:
        if not resolved_squad_id:
            cand_sid = str(rec.get("squad_id") or "").strip()
            if cand_sid:
                resolved_squad_id = cand_sid

        _, outcome = _extract_outcome(rec)
        if "task_complexity" in rec and rec["task_complexity"] is not None:
            complexities.append(_normalize_complexity(rec["task_complexity"]))

        for gkey in ("generalist_outcome", "baseline_outcome"):
            if gkey in rec and rec[gkey] is not None:
                squad_generalist_outcomes.append(_to_float(rec[gkey], 0.0))
                break

        for sf in _extract_spurious_factors(rec, {}, reserved_spurious):
            if sf.factor_id not in spurious_by_id:
                spurious_by_id[sf.factor_id] = sf

        raw_members = rec.get("members")
        active_ids: set[str] = set()
        if isinstance(raw_members, (list, tuple)):
            for m in raw_members:
                if isinstance(m, str):
                    mid = m.strip()
                    if not mid:
                        continue
                    if ":" in mid:
                        base_role, overlay_id = mid.split(":", 1)
                    else:
                        base_role, overlay_id = mid, "none"
                    is_active = True
                    c_score: float | None = None
                elif isinstance(m, Mapping):
                    base_role = str(_pick_first(m, ("base_role", "role"), "")).strip()
                    overlay_raw = _pick_first(m, ("overlay_id", "overlay"), None)
                    overlay_id = (
                        _normalize_overlay_value(overlay_raw) if overlay_raw is not None else "none"
                    )
                    mid_raw = _pick_first(m, ("member_id", "slot_suffix", "role_id"), None)
                    if mid_raw is not None and str(mid_raw).strip():
                        mid = str(mid_raw).strip()
                    elif base_role:
                        mid = f"{base_role}:{overlay_id}" if overlay_id != "none" else base_role
                    else:
                        mid = overlay_id
                    if not mid:
                        continue
                    if not base_role:
                        base_role = mid.split(":", 1)[0] if ":" in mid else mid
                    if "active" in m and m["active"] is not None:
                        is_active = _to_bool(m["active"], True)
                    elif "present" in m and m["present"] is not None:
                        is_active = _to_bool(m["present"], True)
                    else:
                        is_active = True
                    c_raw = m.get("contribution_score")
                    c_score = _to_float(c_raw, 0.0) if c_raw is not None else None
                else:
                    continue

                if mid not in member_meta:
                    member_order.append(mid)
                    member_meta[mid] = {"base_role": base_role, "overlay_id": overlay_id}
                    member_contrib_scores[mid] = []
                    member_active_counts[mid] = 0
                else:
                    if not member_meta[mid]["base_role"] and base_role:
                        member_meta[mid]["base_role"] = base_role
                    if member_meta[mid]["overlay_id"] in ("", "none") and overlay_id not in ("", "none"):
                        member_meta[mid]["overlay_id"] = overlay_id

                if c_score is not None:
                    member_contrib_scores[mid].append(c_score)
                if is_active:
                    active_ids.add(mid)

        for mid in active_ids:
            member_active_counts[mid] = member_active_counts.get(mid, 0) + 1

        subset_key = frozenset(active_ids)
        subset_outcomes.setdefault(subset_key, []).append(outcome)

    full_member_set = frozenset(member_order)
    subset_pass_rates: dict[frozenset[str], float] = {
        s: (sum(vals) / len(vals)) for s, vals in subset_outcomes.items() if vals
    }

    if full_member_set in subset_pass_rates:
        squad_pass_rate = subset_pass_rates[full_member_set]
    elif subset_outcomes:
        max_size = max(len(s) for s in subset_outcomes)
        largest_vals: list[float] = []
        for s, vals in subset_outcomes.items():
            if len(s) == max_size:
                largest_vals.extend(vals)
        squad_pass_rate = (sum(largest_vals) / len(largest_vals)) if largest_vals else 0.0
    else:
        squad_pass_rate = 0.0

    # 2. Parse solo records & generalist baseline.
    generalist_solo_outcomes: list[float] = []
    other_solo_outcomes: list[float] = []
    solo_by_key: dict[str, list[float]] = {}

    for rec in solo_records:
        _, outcome = _extract_outcome(rec)
        arm = str(rec.get("arm") or "").strip()
        mid = str(rec.get("member_id") or "").strip()
        slot = str(rec.get("slot_suffix") or "").strip()
        rid = str(rec.get("role_id") or "").strip()
        base_role = str(_pick_first(rec, ("base_role", "role"), "")).strip()
        overlay_raw = _pick_first(rec, ("overlay_id", "overlay"), None)
        overlay_id = _normalize_overlay_value(overlay_raw) if overlay_raw is not None else ""

        is_generalist = any(
            lbl.lower() in _GENERALIST_ARM_LABELS for lbl in (arm, mid, rid, base_role) if lbl
        )
        if is_generalist:
            generalist_solo_outcomes.append(outcome)
        else:
            other_solo_outcomes.append(outcome)

        keys_to_add: list[str] = []
        if mid:
            keys_to_add.append(mid)
        if slot:
            keys_to_add.append(slot)
        if rid:
            keys_to_add.append(rid)
        if base_role and overlay_id and overlay_id != "none":
            keys_to_add.append(f"{base_role}:{overlay_id}")
        if base_role:
            keys_to_add.append(base_role)
        if overlay_id and overlay_id != "none":
            keys_to_add.append(overlay_id)
        if arm and not is_generalist:
            keys_to_add.append(arm)

        for key in set(keys_to_add):
            solo_by_key.setdefault(key, []).append(outcome)

    def _lookup_member_solo(mid: str) -> float | None:
        meta = member_meta[mid]
        base_role = str(meta["base_role"])
        overlay_id = str(meta["overlay_id"])
        candidates: list[str] = [mid]
        if base_role and overlay_id and overlay_id != "none":
            candidates.append(f"{base_role}:{overlay_id}")
        if base_role:
            candidates.append(base_role)
        if overlay_id and overlay_id != "none":
            candidates.append(overlay_id)
        for key in candidates:
            vals = solo_by_key.get(key)
            if vals:
                return sum(vals) / len(vals)
        return None

    matched_member_solo: dict[str, float] = {}
    for mid in member_order:
        found = _lookup_member_solo(mid)
        if found is not None:
            matched_member_solo[mid] = found

    if generalist_solo_outcomes:
        generalist_pass_rate = sum(generalist_solo_outcomes) / len(generalist_solo_outcomes)
    elif squad_generalist_outcomes:
        generalist_pass_rate = sum(squad_generalist_outcomes) / len(squad_generalist_outcomes)
    elif matched_member_solo:
        generalist_pass_rate = sum(matched_member_solo.values()) / len(matched_member_solo)
    elif other_solo_outcomes:
        generalist_pass_rate = sum(other_solo_outcomes) / len(other_solo_outcomes)
    else:
        generalist_pass_rate = 0.0

    member_solo_rates: dict[str, float] = {
        mid: matched_member_solo.get(mid, generalist_pass_rate) for mid in member_order
    }

    best_solo_candidates = [member_solo_rates[mid] for mid in member_order]
    if generalist_solo_outcomes:
        best_solo_candidates.append(generalist_pass_rate)
    best_solo_pass_rate = max(best_solo_candidates) if best_solo_candidates else 0.0

    synergy_delta = squad_pass_rate - best_solo_pass_rate
    if member_order:
        super_additive_synergy = squad_pass_rate - (
            generalist_pass_rate
            + sum(member_solo_rates[mid] - generalist_pass_rate for mid in member_order)
        )
    else:
        super_additive_synergy = 0.0

    # 3. Structural Causal ExecutionDAG + CausalSCM blame & counterfactual replay.
    mean_complexity = (sum(complexities) / len(complexities)) if complexities else 0.5
    member_node_ids = [f"member::{mid}" for mid in member_order]
    member_node_map = {mid: f"member::{mid}" for mid in member_order}
    spurious_order = sorted(spurious_by_id.keys())
    spurious_node_ids = [f"spurious::{fid}" for fid in spurious_order]
    spurious_node_map = {fid: f"spurious::{fid}" for fid in spurious_order}

    full_set = frozenset(member_order)
    main_effects: dict[str, float] = {}
    eligible_interaction_members: set[str] = set()
    for mid in member_order:
        c_scores = member_contrib_scores.get(mid, [])
        solo_gain = member_solo_rates[mid] - generalist_pass_rate
        loo_subset = full_set - {mid}
        loo_non_positive = (
            loo_subset in subset_pass_rates
            and subset_pass_rates[loo_subset] >= squad_pass_rate - 0.015
        )
        if c_scores:
            c_mean = sum(c_scores) / len(c_scores)
            if c_mean < -0.02 or abs(c_mean) <= 0.015:
                main_effects[mid] = c_mean
            else:
                main_effects[mid] = solo_gain if mid in matched_member_solo else c_mean
                if not loo_non_positive:
                    eligible_interaction_members.add(mid)
        else:
            main_effects[mid] = solo_gain
            if not loo_non_positive:
                eligible_interaction_members.add(mid)

    interaction_total = squad_pass_rate - (
        generalist_pass_rate + sum(main_effects[mid] for mid in member_order)
    )

    def _active_from_pvals(pvals: Mapping[str, Any]) -> frozenset[str]:
        return frozenset(
            mid
            for mid, nid in member_node_map.items()
            if _to_float(pvals.get(nid, 0.0), 0.0) > 0.5
        )

    def _interaction_mech(pvals: dict[str, Any], _noise: dict[str, Any]) -> float:
        active = _active_from_pvals(pvals)
        if active in subset_pass_rates:
            return float(
                subset_pass_rates[active]
                - (generalist_pass_rate + sum(main_effects[mid] for mid in active))
            )
        if len(active) <= 1:
            return 0.0
        k = len(active & eligible_interaction_members)
        cap_k = len(eligible_interaction_members)
        if k < 2 or cap_k < 2:
            return 0.0
        return float(interaction_total * (k * (k - 1)) / (cap_k * (cap_k - 1)))

    def _outcome_mech(pvals: dict[str, Any], noise: dict[str, Any]) -> float:
        active = _active_from_pvals(pvals)
        return float(
            generalist_pass_rate
            + sum(main_effects[mid] for mid in active)
            + _to_float(pvals.get("squad_interaction", 0.0), 0.0)
            + _to_float(noise.get("outcome", 0.0), 0.0)
        )

    dag_nodes: dict[str, CausalNode] = {
        "task_complexity": CausalNode(
            node_id="task_complexity",
            parents=(),
            value=mean_complexity,
            metadata={"factor_kind": "confounder", "causal": False},
        )
    }

    baselines: dict[str, Any] = {}
    for mid in member_order:
        nid = member_node_map[mid]
        baselines[nid] = 0.0
        dag_nodes[nid] = CausalNode(
            node_id=nid,
            parents=("task_complexity",),
            mechanism=lambda _pvals, noise, _nid=nid: noise.get(_nid, 1.0),
            value=1.0,
            metadata={
                "factor_kind": "squad_member",
                "member_id": mid,
                "baseline_value": 0.0,
                "causal": True,
            },
        )

    dag_nodes["squad_interaction"] = CausalNode(
        node_id="squad_interaction",
        parents=tuple(member_node_ids),
        mechanism=_interaction_mech,
        value=interaction_total,
        metadata={"factor_kind": "squad_interaction", "causal": True},
    )

    for fid in spurious_order:
        sf = spurious_by_id[fid]
        nid = spurious_node_map[fid]
        bval = (
            sf.baseline_value
            if sf.baseline_value is not None
            else CausalSCM._default_baseline(sf.value)
        )
        baselines[nid] = bval
        dag_nodes[nid] = CausalNode(
            node_id=nid,
            parents=("task_complexity",),
            mechanism=lambda _pvals, noise, _nid=nid, _v=sf.value: noise.get(_nid, _v),
            value=sf.value,
            metadata={
                "factor_kind": "spurious_correlate",
                "factor_id": sf.factor_id,
                "name": sf.name,
                "baseline_value": bval,
                "causal": False,
            },
        )

    dag_nodes["outcome"] = CausalNode(
        node_id="outcome",
        parents=tuple(member_node_ids) + ("squad_interaction",),
        mechanism=_outcome_mech,
        value=squad_pass_rate,
        metadata={"factor_kind": "outcome", "causal": False},
    )

    dag = ExecutionDAG(
        nodes=dag_nodes,
        trace_id=resolved_squad_id or "squad-synergy",
        metadata={
            "squad_id": resolved_squad_id,
            "squad_pass_rate": squad_pass_rate,
            "best_solo_pass_rate": best_solo_pass_rate,
            "generalist_pass_rate": generalist_pass_rate,
            "evidence_count": evidence_count,
        },
    )
    dag.topological_order()

    candidate_nodes = member_node_ids + spurious_node_ids
    blame_scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node="outcome",
        candidate_nodes=candidate_nodes,
        baseline_values=baselines,
    )
    score_by_id = {s.node_id: s for s in blame_scores}

    member_attributions_list: list[SquadMemberAttributionV1] = []
    for mid in member_order:
        nid = member_node_map[mid]
        score = score_by_id.get(nid)
        shapley_val = float(score.shapley_value) if score is not None else 0.0
        if abs(shapley_val) < 1e-12:
            shapley_val = 0.0

        cf = CausalSCM.counterfactual_replay(
            dag,
            do={nid: baselines[nid]},
            outcome_node="outcome",
            baseline_outcome=squad_pass_rate,
        )
        cf_drop_delta = float(cf["delta"]) if cf["delta"] is not None else 0.0
        if abs(cf_drop_delta) < 1e-12:
            cf_drop_delta = 0.0

        solo_rate = member_solo_rates[mid]
        marginal_synergy = shapley_val - (solo_rate - generalist_pass_rate)
        if abs(marginal_synergy) < 1e-12:
            marginal_synergy = 0.0

        if shapley_val < -0.02 or cf_drop_delta > 0.02:
            status = "regressing"
        elif abs(shapley_val) <= 0.015 and abs(cf_drop_delta) <= 0.015:
            status = "redundant"
        elif shapley_val >= 0.04 and (marginal_synergy > 0.0 or synergy_delta > 0.0):
            status = "synergy_driver"
        else:
            status = "solid_contributor"
        assert status in _VALID_MEMBER_STATUSES

        member_attributions_list.append(
            SquadMemberAttributionV1(
                member_id=mid,
                base_role=str(member_meta[mid]["base_role"]),
                overlay_id=str(member_meta[mid]["overlay_id"]),
                shapley_contribution=shapley_val,
                counterfactual_drop_delta=cf_drop_delta,
                solo_pass_rate=solo_rate,
                marginal_synergy=marginal_synergy,
                status=status,
                evidence_count=member_active_counts.get(mid, 0),
            )
        )

    member_attributions_list.sort(key=lambda m: (-m.shapley_contribution, m.member_id))
    member_attributions = tuple(member_attributions_list)

    spurious_attributions_list: list[dict[str, Any]] = []
    for fid in spurious_order:
        sf = spurious_by_id[fid]
        nid = spurious_node_map[fid]
        score = score_by_id.get(nid)
        sp_shapley = float(score.shapley_value) if score is not None else 0.0
        if abs(sp_shapley) < 1e-12:
            sp_shapley = 0.0
        sp_cf = CausalSCM.counterfactual_replay(
            dag,
            do={nid: baselines[nid]},
            outcome_node="outcome",
            baseline_outcome=squad_pass_rate,
        )
        sp_drop = float(sp_cf["delta"]) if sp_cf["delta"] is not None else 0.0
        if abs(sp_drop) < 1e-12:
            sp_drop = 0.0
        spurious_attributions_list.append(
            {
                "factor_id": sf.factor_id,
                "name": sf.name,
                "shapley_contribution": sp_shapley,
                "counterfactual_drop_delta": sp_drop,
                "status": "spurious_neutral",
            }
        )
    spurious_attributions = tuple(spurious_attributions_list)

    synergy_drivers = tuple(
        m.member_id
        for m in sorted(
            (x for x in member_attributions if x.status == "synergy_driver"),
            key=lambda x: (-x.shapley_contribution, x.member_id),
        )
    )
    redundant_members = tuple(
        m.member_id
        for m in sorted(
            (x for x in member_attributions if x.status == "redundant"),
            key=lambda x: (abs(x.shapley_contribution), x.member_id),
        )
    )
    regressing_members = tuple(
        m.member_id
        for m in sorted(
            (x for x in member_attributions if x.status == "regressing"),
            key=lambda x: (x.shapley_contribution, x.member_id),
        )
    )

    # 4. Optional confounding adjustment via DoublyRobustOPE.
    confounding_adjusted = False
    dr_ope_summary: dict[str, Any] | None = None
    if historical_traces is not None:
        norm_traces = _normalize_historical_traces(historical_traces)
        if norm_traces:
            trace_actions = {tr.action for tr in norm_traces}
            if resolved_squad_id and resolved_squad_id in trace_actions:
                target_action = resolved_squad_id
            elif "squad" in trace_actions:
                target_action = "squad"
            else:
                target_action = resolved_squad_id

            ope_res = evaluate_routing_policy_dr_ope(
                norm_traces,
                {"default": target_action},
                baseline_value=best_solo_pass_rate,
                min_ess=min_ess,
            )
            confounding_adjusted = True
            dr_ope_summary = {
                "ips": ope_res.ips,
                "snips": ope_res.snips,
                "dm": ope_res.dm,
                "dr": ope_res.dr,
                "ess": ope_res.ess,
                "ci_low": ope_res.ci_low,
                "ci_high": ope_res.ci_high,
                "standard_error": ope_res.standard_error,
                "verdict": ope_res.verdict,
                "n_traces": ope_res.n_traces,
                "clipping_rate": ope_res.clipping_rate,
                "reason": ope_res.reason,
            }

    # 5. Surgical recommendation.
    if evidence_count < min_evidence:
        recommendation = "hold_inconclusive"
    elif synergy_delta < -0.02:
        recommendation = "retire_squad"
    elif regressing_members:
        recommendation = "retire_squad" if synergy_delta <= 0.0 else "prune_member"
    elif synergy_delta >= min_synergy_lift and not redundant_members:
        if (
            confounding_adjusted
            and dr_ope_summary is not None
            and dr_ope_summary.get("verdict") == "REJECTED"
        ):
            recommendation = "hold_inconclusive"
        else:
            recommendation = "promote_squad"
    elif synergy_delta > 0.0 and redundant_members:
        recommendation = "prune_member"
    elif 0.0 < synergy_delta < min_synergy_lift and squad_pass_rate < 0.85:
        recommendation = "expand_squad"
    else:
        recommendation = "hold_inconclusive"
    assert recommendation in _VALID_SQUAD_RECOMMENDATIONS

    provisional = SquadSynergyAttributionV1(
        squad_id=resolved_squad_id,
        squad_pass_rate=squad_pass_rate,
        best_solo_pass_rate=best_solo_pass_rate,
        generalist_pass_rate=generalist_pass_rate,
        synergy_delta=synergy_delta,
        super_additive_synergy=super_additive_synergy,
        member_attributions=member_attributions,
        spurious_attributions=spurious_attributions,
        synergy_drivers=synergy_drivers,
        redundant_members=redundant_members,
        regressing_members=regressing_members,
        recommendation=recommendation,
        confounding_adjusted=confounding_adjusted,
        dr_ope_summary=dr_ope_summary,
        evidence_count=evidence_count,
        report_sha256="",
    )
    return SquadSynergyAttributionV1(
        squad_id=provisional.squad_id,
        squad_pass_rate=provisional.squad_pass_rate,
        best_solo_pass_rate=provisional.best_solo_pass_rate,
        generalist_pass_rate=provisional.generalist_pass_rate,
        synergy_delta=provisional.synergy_delta,
        super_additive_synergy=provisional.super_additive_synergy,
        member_attributions=provisional.member_attributions,
        spurious_attributions=provisional.spurious_attributions,
        synergy_drivers=provisional.synergy_drivers,
        redundant_members=provisional.redundant_members,
        regressing_members=provisional.regressing_members,
        recommendation=provisional.recommendation,
        confounding_adjusted=provisional.confounding_adjusted,
        dr_ope_summary=provisional.dr_ope_summary,
        evidence_count=provisional.evidence_count,
        report_sha256=provisional.canonical_sha256(),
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

    # 6. Wave Causal Replay Attribution Engine
    tok = "ghp_" + "1234567890abcdef"
    win_path = "C:\\" + "Users\\alice\\repo"
    wave_rec = {
        "wave_id": f"w7-{win_path}",
        "trace_id": "wave-tr-1",
        "task_complexity": "high",
        "decomposition_topology": "sharded_l3",
        "specialization_overlay": ["overlay_alpha", "overlay_beta"],
        "tool_reflex": "bad_reflex_x",
        "model_tier": "tier_high",
        "guard_policy": "strict_guard",
        "spurious_correlate": {"coffee_cups": 7, "weekday": "friday"},
        "outcome": 0.85,
        "baseline_outcome": 0.60,
        "cost_usd": 1.20,
        "baseline_cost_usd": 1.50,
        "factor_effects": {
            "specialization_overlay": 0.40,
            "decomposition_topology": 0.05,
            "tool_reflex": -0.20,
            "model_tier": 0.0,
            "guard_policy": 0.0,
        },
        "baseline_values": {
            "specialization_overlay": "none",
            "decomposition_topology": "default",
            "tool_reflex": "none",
            "model_tier": "tier_high",
            "guard_policy": "strict_guard",
            "coffee_cups": 0,
            "weekday": "monday",
        },
    }
    wave_dag = build_wave_execution_dag(wave_rec)
    topo_order = wave_dag.topological_order()
    assert topo_order.index("task_complexity") < topo_order.index("decomposition_topology")
    assert topo_order.index("decomposition_topology") < topo_order.index("specialization_overlay")
    assert topo_order.index("specialization_overlay") < topo_order.index("outcome")
    assert "coffee_cups" not in wave_dag.nodes["outcome"].parents
    assert "weekday" not in wave_dag.nodes["outcome"].parents
    # Verify zero indirect path from spurious correlates to outcome.
    cf_spurious = CausalSCM.counterfactual_replay(wave_dag, do={"coffee_cups": 0}, outcome_node="outcome")
    assert abs(float(cf_spurious["counterfactual_outcome"]) - 0.85) < 1e-9

    report = attribute_wave_outcome(wave_rec)
    assert report.report_sha256 == report.canonical_sha256()
    by_fid = {e.factor_id: e for e in report.attributions}
    assert by_fid["specialization_overlay"].direction == "win_driver"
    assert abs(by_fid["specialization_overlay"].shapley_value - 0.40) < 1e-9
    assert by_fid["tool_reflex"].direction == "regression_driver"
    assert abs(by_fid["tool_reflex"].shapley_value - (-0.20)) < 1e-9
    assert abs(by_fid["coffee_cups"].shapley_value) < 1e-9
    assert by_fid["coffee_cups"].direction == "neutral"
    assert abs(by_fid["weekday"].shapley_value) < 1e-9
    assert by_fid["weekday"].direction == "neutral"
    assert "overlay_alpha,overlay_beta" in report.top_win_drivers
    assert "bad_reflex_x" in report.top_regression_drivers
    rec_actions = {r["factor_kind"]: r["action"] for r in report.rsi_recommendations}
    assert rec_actions.get("specialization_overlay") == "promote_overlay"
    assert rec_actions.get("tool_reflex") == "quarantine_reflex"

    # Verify sanitization in to_rsi_evidence().
    private_repo = "josh-p-dev/" + "Fractalpus-private"
    dirty_rec = dict(wave_rec)
    dirty_rec["wave_id"] = f"wave-{win_path}-{tok}-{private_repo}"
    dirty_rec["specialization_overlay"] = f"ov-{tok}-{private_repo}"
    dirty_report = attribute_wave_outcome(dirty_rec)
    evidence = dirty_report.to_rsi_evidence()
    evidence_json = json.dumps(evidence)
    assert "alice" not in evidence_json
    assert tok not in evidence_json
    assert private_repo not in evidence_json
    assert "<PRIVATE_REPO>" in evidence_json

    # Verify attribute_wave_cohort aggregation.
    wave_rec_2 = dict(wave_rec)
    wave_rec_2["trace_id"] = "wave-tr-2"
    wave_rec_2["outcome"] = 0.90
    wave_rec_2["factor_effects"] = {
        "specialization_overlay": 0.30,
        "decomposition_topology": 0.10,
        "tool_reflex": -0.10,
        "model_tier": 0.0,
        "guard_policy": 0.0,
    }
    cohort = attribute_wave_cohort([wave_rec, wave_rec_2], wave_id="cohort-w7")
    assert cohort["record_count"] == 2
    assert cohort["wave_id"] == "cohort-w7"
    assert len(cohort["reports"]) == 2
    assert cohort["top_win_drivers"]
    assert cohort["top_regression_drivers"]
    assert cohort["top_win_drivers"][0]["name"] == "overlay_alpha,overlay_beta"
    assert abs(cohort["top_win_drivers"][0]["mean_shapley"] - 0.35) < 1e-9
    assert cohort["top_regression_drivers"][0]["name"] == "bad_reflex_x"
    assert abs(cohort["top_regression_drivers"][0]["mean_shapley"] - (-0.15)) < 1e-9

    # 7. Causal Squad Synergy Attribution
    solo_base = [
        {"arm": "generalist_matched_budget", "outcome": 0.50},
        {"arm": "generalist_matched_budget", "outcome": 0.50},
        {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch", "outcome": 0.60},
        {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl", "outcome": 0.60},
    ]
    synergy_squad_recs = [
        {
            "squad_id": "squad-alpha",
            "outcome": 0.90,
            "members": [
                {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch"},
                {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl"},
            ],
            "spurious_covariate": {"coffee_cups": 5},
        }
        for _ in range(3)
    ]
    syn_rep = attribute_squad_synergy(synergy_squad_recs, solo_base)
    assert syn_rep.squad_id == "squad-alpha"
    assert syn_rep.recommendation == "promote_squad"
    assert abs(syn_rep.synergy_delta - 0.30) < 1e-9
    assert abs(syn_rep.super_additive_synergy - 0.20) < 1e-9
    assert syn_rep.report_sha256 == syn_rep.canonical_sha256()
    assert set(syn_rep.synergy_drivers) == {"m_arch", "m_impl"}
    assert len(syn_rep.spurious_attributions) == 1
    assert syn_rep.spurious_attributions[0]["shapley_contribution"] == 0.0
    assert syn_rep.spurious_attributions[0]["counterfactual_drop_delta"] == 0.0
    assert syn_rep.spurious_attributions[0]["status"] == "spurious_neutral"

    # Regressing member -> prune_member
    solo_reg = solo_base + [
        {"member_id": "m_bad", "base_role": "critic", "overlay_id": "ov_bad", "outcome": 0.55},
    ]
    reg_squad_recs = [
        {
            "squad_id": "squad-beta",
            "outcome": 0.80,
            "members": [
                {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch", "contribution_score": 0.25},
                {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl", "contribution_score": 0.20},
                {"member_id": "m_bad", "base_role": "critic", "overlay_id": "ov_bad", "contribution_score": -0.10},
            ],
        }
        for _ in range(3)
    ]
    reg_rep = attribute_squad_synergy(reg_squad_recs, solo_reg)
    assert reg_rep.recommendation == "prune_member"
    assert "m_bad" in reg_rep.regressing_members
    reg_by_id = {m.member_id: m for m in reg_rep.member_attributions}
    assert reg_by_id["m_bad"].status == "regressing"
    assert reg_by_id["m_bad"].shapley_contribution < -0.02
    assert reg_by_id["m_bad"].counterfactual_drop_delta > 0.02

    # Underperforming squad -> retire_squad
    under_recs = [
        {
            "squad_id": "squad-gamma",
            "outcome": 0.45,
            "members": [
                {"member_id": "m_arch", "base_role": "architect", "overlay_id": "ov_arch"},
                {"member_id": "m_impl", "base_role": "implementer", "overlay_id": "ov_impl"},
            ],
        }
        for _ in range(3)
    ]
    under_rep = attribute_squad_synergy(under_recs, solo_base)
    assert under_rep.recommendation == "retire_squad"
    assert under_rep.synergy_delta < -0.02

    # Sanitized to_rsi_evidence() redaction
    dirty_squad_recs = [
        {
            "squad_id": f"sq-{win_path}-{tok}-{private_repo}",
            "outcome": 0.90,
            "members": [
                {"member_id": f"m-{tok}", "base_role": "architect", "overlay_id": "ov_arch"},
                {"member_id": f"m-{private_repo}", "base_role": "implementer", "overlay_id": "ov_impl"},
            ],
        }
        for _ in range(3)
    ]
    dirty_syn = attribute_squad_synergy(dirty_squad_recs, solo_base)
    rsi_ev = dirty_syn.to_rsi_evidence()
    assert set(rsi_ev.keys()) == {
        "squad_id",
        "recommendation",
        "synergy_delta",
        "super_additive_synergy",
        "synergy_drivers",
        "redundant_members",
        "regressing_members",
        "evidence_count",
        "report_sha256",
    }
    rsi_ev_json = json.dumps(rsi_ev)
    assert "alice" not in rsi_ev_json
    assert tok not in rsi_ev_json
    assert private_repo not in rsi_ev_json
    assert "<PRIVATE_REPO>" in rsi_ev_json
    assert rsi_ev["report_sha256"] == dirty_syn.report_sha256
    return 0


CAUSAL_BLAME_LEDGER_FILENAME = "causal_blame.jsonl"
CAUSAL_BLAME_SCHEMA_VERSION = "CausalBlameRecordV1"
_LINE_NUM_RE = re.compile(r":\d+\b|\bline\s+\d+\b", re.IGNORECASE)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE)


def _normalize_signature_fragment(text: str) -> str:
    cleaned = sanitize_text(text)
    cleaned = _LINE_NUM_RE.sub("", cleaned)
    cleaned = _HEX_ADDR_RE.sub("<HEX>", cleaned)
    return " ".join(cleaned.lower().split())[:160]


def compute_failure_signature(
    *,
    failure_category: str,
    failure_source: str,
    error_signals: Sequence[Mapping[str, Any]] = (),
    command: str | None = None,
) -> str:
    """Compute a stable SHA-256 failure signature resilient to line/path churn."""
    sig_parts: list[str] = []
    has_specific_signal = False
    for sig in error_signals[:3]:
        if isinstance(sig, Mapping):
            kind = _normalize_signature_fragment(str(sig.get("kind", "")))
            summary = _normalize_signature_fragment(str(sig.get("summary", "")))
            if kind or summary:
                sig_parts.append(f"{kind}:{summary}")
                if kind and kind != "exit_code":
                    has_specific_signal = True
    if not has_specific_signal and command:
        sig_parts.append(f"cmd:{_normalize_signature_fragment(command)}")
    canonical = json.dumps(
        {
            "category": _normalize_signature_fragment(failure_category),
            "source": _normalize_signature_fragment(failure_source),
            "signals": sorted(set(sig_parts)),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return f"sig-{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]}"


def _or_blame_mechanism(parent_values: dict[str, Any], _noise: dict[str, Any]) -> float:
    return 1.0 if any(bool(v) and float(v) > 0.0 for v in parent_values.values()) else 0.0


def build_retire_causal_blame_record(
    *,
    conversation_id: str,
    wave_id: str = "",
    role: str = "coordinator",
    level: str = "L2",
    model: str = "",
    active_gear: str = "unknown",
    pr_number: int | None = None,
    candidate_sha: str = "",
    outcome_verified: bool = False,
    retirement_only: bool = False,
    verified_pass: bool = False,
    rolled_back: bool = False,
    merged: bool = False,
    ci_passed: bool | None = None,
    first_pass_ci: bool | None = None,
    independent_verifier_passed: bool | None = None,
    verifier_verdict: str = "",
    operational_credit: float = 0.0,
    decision_effect_state: str = "",
    decision_effect_enforced: bool = False,
    predicted_prob: float | None = None,
    failure_source: str = "retire",
    failure_category: str = "",
    error_signals: Sequence[Mapping[str, Any]] = (),
    blame_id: str | None = None,
) -> dict[str, Any]:
    """Attribute causal blame over a retired worker's ExecutionDAG using CausalSCM."""
    consumption_failed = bool(
        decision_effect_enforced and not rolled_back and float(operational_credit) <= 0.0
    )
    verifier_failed = verifier_verdict.upper() == "FAIL" or independent_verifier_passed is False
    ci_failed = bool(outcome_verified and (ci_passed is False or first_pass_ci is False))
    worker_failed = bool(outcome_verified and not verified_pass)
    is_defect = bool(
        rolled_back or verifier_failed or consumption_failed or (outcome_verified and not verified_pass)
    )
    defect_val = 1.0 if is_defect else 0.0

    # Active causal factors (1.0 = defect factor present, 0.0 = healthy).
    nodes: dict[str, CausalNode] = {
        "worker_execution": CausalNode(
            node_id="worker_execution",
            value=1.0 if (worker_failed and not (rolled_back or verifier_failed or consumption_failed)) else 0.0,
            metadata={"kind": "worker", "label": f"{role}:{active_gear}"},
        ),
        "ci_verification": CausalNode(
            node_id="ci_verification",
            value=1.0 if ci_failed else 0.0,
            metadata={"kind": "ci", "label": "ci_verification"},
        ),
        "independent_verifier": CausalNode(
            node_id="independent_verifier",
            value=1.0 if verifier_failed else 0.0,
            metadata={"kind": "verifier", "label": verifier_verdict or "independent_verifier"},
        ),
        "downstream_consumption": CausalNode(
            node_id="downstream_consumption",
            value=1.0 if consumption_failed else 0.0,
            metadata={"kind": "decision_effect", "label": decision_effect_state or "operational_credit"},
        ),
        "rollback_event": CausalNode(
            node_id="rollback_event",
            value=1.0 if rolled_back else 0.0,
            metadata={"kind": "rollback", "label": "rollback_event"},
        ),
    }
    outcome_parents = tuple(nodes.keys())
    nodes["outcome"] = CausalNode(
        node_id="outcome",
        parents=outcome_parents,
        mechanism=_or_blame_mechanism,
        value=defect_val,
        metadata={"kind": "outcome", "label": "verified_defect"},
    )
    rec_digest = hashlib.sha256(
        f"{conversation_id}:{wave_id}:{pr_number}:{candidate_sha}:{defect_val}:{consumption_failed}:{rolled_back}".encode("utf-8")
    ).hexdigest()[:16]
    resolved_blame_id = blame_id or f"blame-{rec_digest}"
    dag = ExecutionDAG(nodes=nodes, trace_id=resolved_blame_id)
    scores = CausalSCM.attribute_causal_blame(
        dag,
        outcome_node="outcome",
        baseline_values={p: 0.0 for p in outcome_parents},
        failure_predicate=lambda v: float(v) > 0.0,
    )
    root_causes = [s.node_id for s in scores if s.is_root_cause]
    cf = CausalSCM.counterfactual_replay(
        dag,
        do={nid: 0.0 for nid in root_causes},
        outcome_node="outcome",
    )
    cf_reproduced = bool(
        is_defect
        and isinstance(cf.get("counterfactual_outcome"), (int, float))
        and float(cf["counterfactual_outcome"]) < defect_val
    )
    if not failure_category:
        if rolled_back:
            failure_category = "rollback"
        elif consumption_failed:
            failure_category = "unconsumed_decision_effect"
        elif verifier_failed:
            failure_category = "verifier_rejection"
        elif ci_failed:
            failure_category = "ci_failure"
        else:
            failure_category = "verified_outcome" if outcome_verified else "retirement_only"
    failure_sig = compute_failure_signature(
        failure_category=failure_category,
        failure_source=failure_source,
        error_signals=error_signals,
    )
    primary = scores[0] if scores and scores[0].responsibility > 0.0 else None
    score_dicts = [
        {
            "node_id": s.node_id,
            "responsibility": round(float(s.responsibility), 6),
            "shapley_value": round(float(s.shapley_value), 6),
            "interventional_delta": round(float(s.interventional_delta), 6),
            "is_root_cause": bool(s.is_root_cause),
        }
        for s in scores
    ]
    return {
        "schema_version": CAUSAL_BLAME_SCHEMA_VERSION,
        "blame_id": resolved_blame_id,
        "recorded_utc": _utc_now_iso(),
        "source": sanitize_text(failure_source),
        "conversation_id": sanitize_text(conversation_id),
        "wave_id": sanitize_text(wave_id),
        "role": sanitize_text(role),
        "level": sanitize_text(level),
        "model": sanitize_text(model),
        "active_gear": sanitize_text(active_gear),
        "pr_number": pr_number,
        "candidate_sha": sanitize_text(candidate_sha),
        "failure_category": sanitize_text(failure_category),
        "failure_signature": failure_sig,
        "outcome_verified": bool(outcome_verified),
        "retirement_only": bool(retirement_only),
        "verified_pass": bool(verified_pass and not consumption_failed and not rolled_back),
        "rolled_back": bool(rolled_back),
        "merged": bool(merged),
        "verifier_verdict": sanitize_text(verifier_verdict),
        "operational_credit": round(float(operational_credit), 6),
        "decision_effect_state": sanitize_text(decision_effect_state),
        "decision_effect_enforced": bool(decision_effect_enforced),
        "predicted_prob": float(predicted_prob) if predicted_prob is not None else None,
        "actual_defect": is_defect,
        "blame_scores": score_dicts,
        "root_causes": root_causes,
        "primary_blame_node": primary.node_id if primary is not None else "",
        "primary_blame_responsibility": round(float(primary.responsibility), 6) if primary is not None else 0.0,
        "counterfactual_reproduced": cf_reproduced,
        "counterfactual_delta": cf.get("delta"),
    }


def append_causal_blame_record(
    ops_dir: Path | str,
    record: Mapping[str, Any],
    *,
    ledger_path: Path | str | None = None,
) -> Path:
    """Append a sanitized causal blame record to ``causal_blame.jsonl``."""
    target = Path(ledger_path) if ledger_path is not None else (Path(ops_dir) / CAUSAL_BLAME_LEDGER_FILENAME)
    sanitized = _sanitize_value(dict(record))
    try:
        from fractalpus.storage_io import locked_append_jsonl
    except ImportError:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sanitized, sort_keys=True, ensure_ascii=False) + "\n")
    else:
        locked_append_jsonl(target, sanitized)
    return target


def load_causal_blame_records(
    ops_dir: Path | str,
    *,
    failure_signature: str | None = None,
    conversation_id: str | None = None,
    source: str | None = None,
    ledger_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Load causal blame records from ``causal_blame.jsonl`` skipping corrupt lines."""
    target = Path(ledger_path) if ledger_path is not None else (Path(ops_dir) / CAUSAL_BLAME_LEDGER_FILENAME)
    if not target.is_file():
        return []
    out: list[dict[str, Any]] = []
    for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        if failure_signature is not None and row.get("failure_signature") != failure_signature:
            continue
        if conversation_id is not None and row.get("conversation_id") != conversation_id:
            continue
        if source is not None and row.get("source") != source:
            continue
        out.append(row)
    return out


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
