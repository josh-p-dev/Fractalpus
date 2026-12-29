"""Pure-stdlib Structural Causal Model (SCM) & Pearl do-calculus engine.

Composes directly on ``fractalpus.belief_dag.bayesian_factor_graph`` for
observational, interventional (do-operator graph surgery), Average Treatment
Effect (ATE), exact Pearl 3-step counterfactual (Abduction -> Action ->
Prediction), and Expected Value of Intervention (EVOI) reasoning.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import heapq
import itertools
import math
from typing import Any, Callable, Mapping, Sequence

from .bayesian_factor_graph import (
    FactorGraph,
    InferenceReceipt,
    exact_marginals,
    run_loopy_bp,
)

# ---------------------------------------------------------------------------
# Validation & numeric helpers
# ---------------------------------------------------------------------------


def _validate_non_empty_str(value: str, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a non-empty string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must be a non-empty string")
    return stripped


def _validate_int_range(value: int, name: str, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < low or value > high:
        raise ValueError(f"{name} must be in [{low}, {high}], got {value}")
    return value


def _validate_finite(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a numeric float, not bool")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


def _validate_prob_dist(
    probs: Sequence[float],
    *,
    expected_len: int | None = None,
    name: str = "distribution",
    tol: float = 1e-6,
) -> tuple[float, ...]:
    vals = tuple(_validate_finite(p, name) for p in probs)
    if not vals:
        raise ValueError(f"{name} must be non-empty")
    if expected_len is not None and len(vals) != expected_len:
        raise ValueError(
            f"{name} length ({len(vals)}) must match expected ({expected_len})"
        )
    if any(p < 0.0 for p in vals):
        raise ValueError(f"{name} probabilities must be >= 0.0, got {vals}")
    total = sum(vals)
    if abs(total - 1.0) > tol:
        raise ValueError(
            f"{name} probabilities must sum to 1.0 within {tol}, got {total}"
        )
    return vals


def _safe_log(p: float) -> float:
    if p <= 0.0:
        return -math.inf
    return math.log(p)


def _logsumexp_local(values: Sequence[float]) -> float:
    if not values:
        return -math.inf
    max_val = max(values)
    if max_val == -math.inf:
        return -math.inf
    total = sum(math.exp(v - max_val) for v in values if v != -math.inf)
    if total <= 0.0:
        return -math.inf
    return max_val + math.log(total)


def _normalize_log_probs(log_vals: Sequence[float]) -> list[float] | None:
    lse = _logsumexp_local(log_vals)
    if lse == -math.inf or not math.isfinite(lse):
        return None
    probs = [0.0 if v == -math.inf else math.exp(v - lse) for v in log_vals]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        return None
    return [p / total for p in probs]


def _expected_value(
    dist: Sequence[float],
    state_values: Sequence[float] | None = None,
) -> float:
    if state_values is not None:
        if len(state_values) != len(dist):
            raise ValueError(
                f"state_values length ({len(state_values)}) must match "
                f"distribution length ({len(dist)})"
            )
        return sum(_validate_finite(sv, "state_value") * p for sv, p in zip(state_values, dist))
    return sum(idx * p for idx, p in enumerate(dist))


def _encode_parent_key(key: tuple[int, ...]) -> str:
    return ",".join(str(x) for x in key)


def _decode_parent_key(raw: str) -> tuple[int, ...]:
    if not raw:
        return ()
    return tuple(int(tok) for tok in raw.split(","))


def _encode_structural_key(pa: tuple[int, ...], u_state: int) -> str:
    return f"{_encode_parent_key(pa)}|{u_state}"


def _decode_structural_key(raw: str) -> tuple[tuple[int, ...], int]:
    pa_str, u_str = raw.split("|", 1)
    return _decode_parent_key(pa_str), int(u_str)


# ---------------------------------------------------------------------------
# Fail-open capability ledger emission
# ---------------------------------------------------------------------------


def _emit_evoi_activation(
    *,
    decision_var: str,
    best_state: int,
    best_utility: float,
    baseline_utility: float,
    value_of_intervention: float,
) -> None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        contract = {
            "schema_version": "DecisionContractV1",
            "producer_id": "belief_dag.causal_intervention_engine",
            "identified_consumer": "planner.evoi_selector",
            "activation_mechanism": "expected_value_of_intervention",
            "default_on": True,
        }
        effect = {
            "schema_version": "DecisionEffectV1",
            "producer_id": "belief_dag.causal_intervention_engine",
            "claimed_state": "INVOKED",
            "behavioral_delta": {
                "changed": value_of_intervention > 0.0,
                "before": f"baseline_eu={baseline_utility:.6f}",
                "after": f"do({decision_var}={best_state})_eu={best_utility:.6f}",
                "receipt_id": f"evoi:{decision_var}:{best_state}",
            },
        }
        record_organ_activation(
            "belief_dag.causal_intervention_engine",
            phase="causal_evoi",
            invoked=True,
            effective=False,
            detail={
                "decision_var": decision_var,
                "best_state": best_state,
                "value_of_intervention": value_of_intervention,
            },
            decision_contract=contract,
            decision_effect=effect,
        )
    except Exception:
        # Ledger telemetry is strictly fail-open.
        pass


# ---------------------------------------------------------------------------
# Data models & receipts
# ---------------------------------------------------------------------------


@dataclass
class CausalEdge:
    """Directed causal edge ``parent_id -> child_id``."""

    parent_id: str
    child_id: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.parent_id = _validate_non_empty_str(self.parent_id, "parent_id")
        self.child_id = _validate_non_empty_str(self.child_id, "child_id")
        if self.parent_id == self.child_id:
            raise ValueError(f"Causal cycle detected: self-loop on {self.parent_id!r}")
        self.metadata = dict(self.metadata) if self.metadata is not None else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_id": self.parent_id,
            "child_id": self.child_id,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CausalEdge:
        return cls(
            parent_id=data["parent_id"],
            child_id=data["child_id"],
            metadata=dict(data.get("metadata", {})),
        )


@dataclass
class CausalNode:
    """Discrete causal variable node with optional SCM structural equation."""

    var_id: str
    cardinality: int = 2
    state_names: tuple[str, ...] = ()
    parents: tuple[str, ...] = ()
    cpt: dict[tuple[int, ...], tuple[float, ...]] = field(default_factory=dict)
    exogenous_var: str | None = None
    exogenous_prior: tuple[float, ...] | None = None
    structural_table: dict[tuple[tuple[int, ...], int], int] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.var_id = _validate_non_empty_str(self.var_id, "var_id")
        self.cardinality = _validate_int_range(
            self.cardinality, "cardinality", low=2, high=4
        )
        names = tuple(str(s) for s in self.state_names)
        if names and len(names) != self.cardinality:
            raise ValueError(
                f"state_names length ({len(names)}) must match cardinality "
                f"({self.cardinality})"
            )
        self.state_names = names

        parent_list = [
            _validate_non_empty_str(p, "parent_id") for p in self.parents
        ]
        if len(parent_list) > 3:
            raise ValueError(
                f"node {self.var_id!r} has {len(parent_list)} parents; "
                f"maximum supported is 3 (factor scope arity <= 4)"
            )
        if len(set(parent_list)) != len(parent_list):
            raise ValueError(
                f"node {self.var_id!r} has duplicate parents: {parent_list}"
            )
        if self.var_id in parent_list:
            raise ValueError(f"Causal cycle detected: self-loop on {self.var_id!r}")
        self.parents = tuple(parent_list)

        if self.exogenous_var is not None:
            self.exogenous_var = _validate_non_empty_str(
                self.exogenous_var, "exogenous_var"
            )

        if self.exogenous_prior is not None:
            self.exogenous_prior = _validate_prob_dist(
                self.exogenous_prior,
                name=f"exogenous_prior[{self.var_id}]",
            )

        if self.structural_table is not None:
            cleaned_st: dict[tuple[tuple[int, ...], int], int] = {}
            for key, out_state in self.structural_table.items():
                pa_cfg, u_state = key
                pa_tuple = tuple(int(x) for x in pa_cfg)
                if len(pa_tuple) != len(self.parents):
                    raise ValueError(
                        f"structural_table parent key {pa_tuple} length does not "
                        f"match parents count ({len(self.parents)}) for {self.var_id!r}"
                    )
                u_idx = int(u_state)
                if self.exogenous_prior is not None:
                    _validate_int_range(
                        u_idx,
                        f"exogenous state for {self.var_id}",
                        low=0,
                        high=len(self.exogenous_prior) - 1,
                    )
                v_idx = _validate_int_range(
                    out_state,
                    f"structural output for {self.var_id}",
                    low=0,
                    high=self.cardinality - 1,
                )
                cleaned_st[(pa_tuple, u_idx)] = v_idx
            self.structural_table = cleaned_st

        cleaned_cpt: dict[tuple[int, ...], tuple[float, ...]] = {}
        for pa_cfg, probs in self.cpt.items():
            pa_tuple = tuple(int(x) for x in pa_cfg)
            if len(pa_tuple) != len(self.parents):
                raise ValueError(
                    f"CPT key {pa_tuple} length does not match parents count "
                    f"({len(self.parents)}) for {self.var_id!r}"
                )
            cleaned_cpt[pa_tuple] = _validate_prob_dist(
                probs,
                expected_len=self.cardinality,
                name=f"cpt[{self.var_id}][{pa_tuple}]",
            )
        self.cpt = cleaned_cpt
        self.metadata = dict(self.metadata) if self.metadata is not None else {}

    def clone(self) -> CausalNode:
        return CausalNode(
            var_id=self.var_id,
            cardinality=self.cardinality,
            state_names=self.state_names,
            parents=self.parents,
            cpt={k: tuple(v) for k, v in self.cpt.items()},
            exogenous_var=self.exogenous_var,
            exogenous_prior=(
                None if self.exogenous_prior is None else tuple(self.exogenous_prior)
            ),
            structural_table=(
                None
                if self.structural_table is None
                else dict(self.structural_table)
            ),
            metadata=dict(self.metadata),
        )


@dataclass
class InterventionReceipt:
    """Receipt for a Pearl do-calculus interventional query."""

    target: str
    interventions: dict[str, int]
    evidence: dict[str, int]
    distribution: list[float]
    expected_value: float
    inference_method: str
    mutilated_edges: list[tuple[str, str]]
    inference_receipt: InferenceReceipt | None = None
    schema_version: str = "CausalInterventionReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "target": self.target,
            "interventions": dict(self.interventions),
            "evidence": dict(self.evidence),
            "distribution": list(self.distribution),
            "expected_value": self.expected_value,
            "inference_method": self.inference_method,
            "mutilated_edges": [list(e) for e in self.mutilated_edges],
            "inference_receipt": (
                None
                if self.inference_receipt is None
                else self.inference_receipt.to_dict()
            ),
        }


@dataclass
class ATEReceipt:
    """Receipt for Average Treatment Effect and confounding bias diagnostics."""

    treatment: str
    outcome: str
    treat_state: int
    control_state: int
    p_outcome_do_treat: list[float]
    p_outcome_do_control: list[float]
    expected_treat: float
    expected_control: float
    ate: float
    observational_treat: list[float] | None = None
    observational_control: list[float] | None = None
    observational_diff: float | None = None
    confounding_bias: float | None = None
    schema_version: str = "CausalATEReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "treatment": self.treatment,
            "outcome": self.outcome,
            "treat_state": self.treat_state,
            "control_state": self.control_state,
            "p_outcome_do_treat": list(self.p_outcome_do_treat),
            "p_outcome_do_control": list(self.p_outcome_do_control),
            "expected_treat": self.expected_treat,
            "expected_control": self.expected_control,
            "ate": self.ate,
            "observational_treat": (
                None
                if self.observational_treat is None
                else list(self.observational_treat)
            ),
            "observational_control": (
                None
                if self.observational_control is None
                else list(self.observational_control)
            ),
            "observational_diff": self.observational_diff,
            "confounding_bias": self.confounding_bias,
        }


@dataclass
class CounterfactualReceipt:
    """Receipt for an Abduction-Action-Prediction counterfactual query."""

    outcome: str
    interventions: dict[str, int]
    evidence: dict[str, int]
    distribution: list[float]
    expected_value: float
    abduced_exogenous_posteriors: dict[str, list[float]]
    method: str
    schema_version: str = "CausalCounterfactualReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "outcome": self.outcome,
            "interventions": dict(self.interventions),
            "evidence": dict(self.evidence),
            "distribution": list(self.distribution),
            "expected_value": self.expected_value,
            "abduced_exogenous_posteriors": {
                k: list(v) for k, v in self.abduced_exogenous_posteriors.items()
            },
            "method": self.method,
        }


@dataclass
class EVOIReceipt:
    """Receipt for Expected Value of Intervention selection."""

    decision_var: str
    target_var: str | None
    best_state: int
    best_expected_utility: float
    state_utilities: dict[int, float]
    baseline_expected_utility: float
    value_of_intervention: float
    schema_version: str = "CausalEVOIReceiptV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "decision_var": self.decision_var,
            "target_var": self.target_var,
            "best_state": self.best_state,
            "best_expected_utility": self.best_expected_utility,
            "state_utilities": {str(k): v for k, v in self.state_utilities.items()},
            "baseline_expected_utility": self.baseline_expected_utility,
            "value_of_intervention": self.value_of_intervention,
        }


# ---------------------------------------------------------------------------
# Canonical inverse-CDF exogenous decomposition for CPT-only nodes
# ---------------------------------------------------------------------------


def _canonical_exogenous_from_cpt(
    node: CausalNode,
    parent_cards: tuple[int, ...],
) -> tuple[str, tuple[float, ...], dict[tuple[tuple[int, ...], int], int]]:
    """Construct an exact common-random-numbers exogenous noise model from CPT."""
    u_var = node.exogenous_var or f"U_{node.var_id}"
    pa_configs = (
        [()]
        if not parent_cards
        else list(itertools.product(*(range(c) for c in parent_cards)))
    )

    cdfs: dict[tuple[int, ...], list[float]] = {}
    cutpoints: list[float] = [0.0, 1.0]
    for pa in pa_configs:
        probs = node.cpt[pa]
        acc = 0.0
        cdf: list[float] = []
        for idx, p in enumerate(probs):
            acc = 1.0 if idx == len(probs) - 1 else min(1.0, acc + p)
            cdf.append(acc)
            cutpoints.append(acc)
        cdfs[pa] = cdf

    # Deduplicate sorted cutpoints with tight floating-point snap tolerance.
    cutpoints.sort()
    unique_cuts: list[float] = [cutpoints[0]]
    for c in cutpoints[1:]:
        if c - unique_cuts[-1] > 1e-12:
            unique_cuts.append(c)
    if unique_cuts[-1] < 1.0:
        unique_cuts.append(1.0)
    else:
        unique_cuts[-1] = 1.0

    exog_prior: list[float] = []
    mids: list[float] = []
    for lo, hi in zip(unique_cuts, unique_cuts[1:]):
        width = hi - lo
        if width > 1e-12:
            exog_prior.append(width)
            mids.append(0.5 * (lo + hi))

    total = sum(exog_prior)
    norm_prior = tuple(w / total for w in exog_prior)

    st_table: dict[tuple[tuple[int, ...], int], int] = {}
    for pa in pa_configs:
        cdf = cdfs[pa]
        for u_idx, mid in enumerate(mids):
            chosen = node.cardinality - 1
            for v_idx, boundary in enumerate(cdf):
                if mid <= boundary + 1e-12:
                    chosen = v_idx
                    break
            st_table[(pa, u_idx)] = chosen

    return u_var, norm_prior, st_table


# ---------------------------------------------------------------------------
# CausalDAGModel
# ---------------------------------------------------------------------------


class CausalDAGModel:
    """Directed Acyclic Structural Causal Model with exact & approximate inference."""

    def __init__(self) -> None:
        self.nodes: dict[str, CausalNode] = {}
        self.edges: dict[tuple[str, str], CausalEdge] = {}
        self.mutilated_edges: tuple[tuple[str, str], ...] = ()

    def _clone(self) -> CausalDAGModel:
        copy = CausalDAGModel()
        copy.nodes = {vid: node.clone() for vid, node in self.nodes.items()}
        copy.edges = {
            key: CausalEdge(
                parent_id=edge.parent_id,
                child_id=edge.child_id,
                metadata=dict(edge.metadata),
            )
            for key, edge in self.edges.items()
        }
        copy.mutilated_edges = tuple(self.mutilated_edges)
        return copy

    def _require_node(self, var_id: str) -> CausalNode:
        vid = _validate_non_empty_str(var_id, "var_id")
        if vid not in self.nodes:
            raise ValueError(f"unknown causal variable {vid!r}")
        return self.nodes[vid]

    def _validate_state(self, var_id: str, state: int) -> int:
        node = self._require_node(var_id)
        return _validate_int_range(
            state, f"state for {var_id!r}", low=0, high=node.cardinality - 1
        )

    def _validate_assignment_map(
        self, mapping: Mapping[str, int] | None, *, name: str
    ) -> dict[str, int]:
        if not mapping:
            return {}
        out: dict[str, int] = {}
        for vid, state in mapping.items():
            clean_vid = _validate_non_empty_str(vid, name)
            out[clean_vid] = self._validate_state(clean_vid, state)
        return out

    def _parent_configs(self, parents: Sequence[str]) -> list[tuple[int, ...]]:
        if not parents:
            return [()]
        cards = [self.nodes[p].cardinality for p in parents]
        return list(itertools.product(*(range(c) for c in cards)))

    def _normalize_cpt_input(
        self,
        var_id: str,
        cardinality: int,
        parents: tuple[str, ...],
        *,
        cpt: Mapping[tuple[int, ...], Sequence[float]] | Sequence[float] | None,
        prior: Sequence[float] | None,
    ) -> dict[tuple[int, ...], tuple[float, ...]]:
        pa_configs = self._parent_configs(parents)
        if not parents:
            if prior is not None and cpt is not None:
                raise ValueError(
                    f"node {var_id!r}: specify either prior or cpt, not both"
                )
            if prior is not None:
                return {
                    (): _validate_prob_dist(
                        prior, expected_len=cardinality, name=f"prior[{var_id}]"
                    )
                }
            if cpt is None:
                u = 1.0 / cardinality
                return {(): tuple(u for _ in range(cardinality))}
            if isinstance(cpt, Mapping):
                if () not in cpt or len(cpt) != 1:
                    raise ValueError(
                        f"root node {var_id!r} cpt mapping must have sole key ()"
                    )
                return {
                    (): _validate_prob_dist(
                        cpt[()], expected_len=cardinality, name=f"cpt[{var_id}][()]"
                    )
                }
            return {
                (): _validate_prob_dist(
                    cpt, expected_len=cardinality, name=f"cpt[{var_id}]"
                )
            }

        # Non-root node
        if prior is not None:
            raise ValueError(
                f"non-root node {var_id!r} with parents {parents} cannot specify prior"
            )
        if cpt is None:
            raise ValueError(
                f"non-root node {var_id!r} with parents {parents} must specify cpt"
            )

        if isinstance(cpt, Mapping):
            expected_set = set(pa_configs)
            got_set = {tuple(int(x) for x in k) for k in cpt.keys()}
            if got_set != expected_set:
                missing = sorted(expected_set - got_set)
                extra = sorted(got_set - expected_set)
                raise ValueError(
                    f"CPT for {var_id!r} must cover all parent assignments; "
                    f"missing={missing}, extra={extra}"
                )
            return {
                tuple(int(x) for x in pa): _validate_prob_dist(
                    probs,
                    expected_len=cardinality,
                    name=f"cpt[{var_id}][{tuple(int(x) for x in pa)}]",
                )
                for pa, probs in cpt.items()
            }

        # Flat row-major sequence over (*parents, var_id)
        flat = list(cpt)
        expected_len = len(pa_configs) * cardinality
        if len(flat) != expected_len:
            raise ValueError(
                f"flat CPT for {var_id!r} has length {len(flat)}, "
                f"expected {expected_len} over (*parents, var_id)"
            )
        parsed: dict[tuple[int, ...], tuple[float, ...]] = {}
        for idx, pa in enumerate(pa_configs):
            start = idx * cardinality
            parsed[pa] = _validate_prob_dist(
                flat[start : start + cardinality],
                expected_len=cardinality,
                name=f"cpt[{var_id}][{pa}]",
            )
        return parsed

    def add_node(
        self,
        var_id: str,
        *,
        cardinality: int = 2,
        parents: Sequence[str] = (),
        cpt: Mapping[tuple[int, ...], Sequence[float]] | Sequence[float] | None = None,
        prior: Sequence[float] | None = None,
        state_names: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> CausalNode:
        vid = _validate_non_empty_str(var_id, "var_id")
        if vid in self.nodes:
            raise ValueError(f"causal variable {vid!r} already exists")
        card = _validate_int_range(cardinality, "cardinality", low=2, high=4)
        pa_tuple = tuple(_validate_non_empty_str(p, "parent_id") for p in parents)
        if len(pa_tuple) > 3:
            raise ValueError(
                f"node {vid!r} has {len(pa_tuple)} parents; maximum supported is 3"
            )
        if vid in pa_tuple:
            raise ValueError(f"Causal cycle detected: self-loop on {vid!r}")
        for pid in pa_tuple:
            if pid not in self.nodes:
                raise ValueError(
                    f"unknown parent {pid!r} referenced when adding node {vid!r}"
                )

        cleaned_cpt = self._normalize_cpt_input(
            vid, card, pa_tuple, cpt=cpt, prior=prior
        )
        node = CausalNode(
            var_id=vid,
            cardinality=card,
            state_names=tuple(state_names),
            parents=pa_tuple,
            cpt=cleaned_cpt,
            metadata=dict(metadata) if metadata is not None else {},
        )
        self.nodes[vid] = node
        new_edges: list[tuple[str, str]] = []
        for pid in pa_tuple:
            edge = CausalEdge(parent_id=pid, child_id=vid)
            self.edges[(pid, vid)] = edge
            new_edges.append((pid, vid))
        try:
            self.validate_acyclic()
        except ValueError:
            del self.nodes[vid]
            for key in new_edges:
                self.edges.pop(key, None)
            raise
        return node

    def add_structural_node(
        self,
        var_id: str,
        *,
        cardinality: int = 2,
        parents: Sequence[str] = (),
        exogenous_prior: Sequence[float],
        structural_fn: Callable[[tuple[int, ...], int], int] | None = None,
        structural_table: Mapping[tuple[tuple[int, ...], int], int] | None = None,
        exogenous_var: str | None = None,
        state_names: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> CausalNode:
        vid = _validate_non_empty_str(var_id, "var_id")
        if vid in self.nodes:
            raise ValueError(f"causal variable {vid!r} already exists")
        card = _validate_int_range(cardinality, "cardinality", low=2, high=4)
        pa_tuple = tuple(_validate_non_empty_str(p, "parent_id") for p in parents)
        if len(pa_tuple) > 3:
            raise ValueError(
                f"node {vid!r} has {len(pa_tuple)} parents; maximum supported is 3"
            )
        if vid in pa_tuple:
            raise ValueError(f"Causal cycle detected: self-loop on {vid!r}")
        for pid in pa_tuple:
            if pid not in self.nodes:
                raise ValueError(
                    f"unknown parent {pid!r} referenced when adding node {vid!r}"
                )

        if (structural_fn is None) == (structural_table is None):
            raise ValueError(
                f"node {vid!r}: specify exactly one of structural_fn or structural_table"
            )

        u_prior = _validate_prob_dist(
            exogenous_prior, name=f"exogenous_prior[{vid}]"
        )
        u_name = (
            f"U_{vid}"
            if exogenous_var is None
            else _validate_non_empty_str(exogenous_var, "exogenous_var")
        )
        pa_configs = self._parent_configs(pa_tuple)
        compiled_table: dict[tuple[tuple[int, ...], int], int] = {}

        if structural_fn is not None:
            for pa in pa_configs:
                for u_state in range(len(u_prior)):
                    out = _validate_int_range(
                        structural_fn(pa, u_state),
                        f"structural_fn({pa}, {u_state}) for {vid!r}",
                        low=0,
                        high=card - 1,
                    )
                    compiled_table[(pa, u_state)] = out
        else:
            assert structural_table is not None
            for pa in pa_configs:
                for u_state in range(len(u_prior)):
                    key = (pa, u_state)
                    if key not in structural_table:
                        raise ValueError(
                            f"structural_table for {vid!r} missing entry {key}"
                        )
                    out = _validate_int_range(
                        structural_table[key],
                        f"structural_table[{key}] for {vid!r}",
                        low=0,
                        high=card - 1,
                    )
                    compiled_table[key] = out

        # Derive exact induced CPT: P(V=v|pa) = sum_{u: f(pa, u)=v} P(U=u)
        induced_cpt: dict[tuple[int, ...], tuple[float, ...]] = {}
        for pa in pa_configs:
            probs = [0.0] * card
            for u_state, p_u in enumerate(u_prior):
                v_out = compiled_table[(pa, u_state)]
                probs[v_out] += p_u
            induced_cpt[pa] = tuple(probs)

        node = CausalNode(
            var_id=vid,
            cardinality=card,
            state_names=tuple(state_names),
            parents=pa_tuple,
            cpt=induced_cpt,
            exogenous_var=u_name,
            exogenous_prior=u_prior,
            structural_table=compiled_table,
            metadata=dict(metadata) if metadata is not None else {},
        )
        self.nodes[vid] = node
        new_edges: list[tuple[str, str]] = []
        for pid in pa_tuple:
            edge = CausalEdge(parent_id=pid, child_id=vid)
            self.edges[(pid, vid)] = edge
            new_edges.append((pid, vid))
        try:
            self.validate_acyclic()
        except ValueError:
            del self.nodes[vid]
            for key in new_edges:
                self.edges.pop(key, None)
            raise
        return node

    def add_edge(
        self,
        parent_id: str,
        child_id: str,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> CausalEdge:
        pid = _validate_non_empty_str(parent_id, "parent_id")
        cid = _validate_non_empty_str(child_id, "child_id")
        self._require_node(pid)
        child = self._require_node(cid)
        if pid == cid:
            raise ValueError(f"Causal cycle detected: self-loop on {pid!r}")

        key = (pid, cid)
        if key in self.edges:
            if metadata is not None:
                self.edges[key].metadata.update(dict(metadata))
            return self.edges[key]

        if len(child.parents) >= 3:
            raise ValueError(
                f"node {cid!r} already has maximum 3 parents (factor scope arity <= 4)"
            )

        edge = CausalEdge(
            parent_id=pid,
            child_id=cid,
            metadata=dict(metadata) if metadata is not None else {},
        )
        # Temporarily insert and check acyclicity (fail-closed rollback).
        old_parents = child.parents
        self.edges[key] = edge
        child.parents = (*child.parents, pid)
        try:
            self.validate_acyclic()
        except ValueError:
            del self.edges[key]
            child.parents = old_parents
            raise
        return edge

    def topological_order(self) -> list[str]:
        """Deterministic Kahn's topological sort with lexicographical tie-break."""
        in_degree: dict[str, int] = {vid: 0 for vid in self.nodes}
        children: dict[str, list[str]] = {vid: [] for vid in self.nodes}
        for (pid, cid) in self.edges:
            if pid in in_degree and cid in in_degree:
                in_degree[cid] += 1
                children[pid].append(cid)

        heap: list[str] = [vid for vid, deg in in_degree.items() if deg == 0]
        heapq.heapify(heap)
        order: list[str] = []
        while heap:
            cur = heapq.heappop(heap)
            order.append(cur)
            for nxt in sorted(children[cur]):
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    heapq.heappush(heap, nxt)

        if len(order) != len(self.nodes):
            remaining = sorted(set(self.nodes) - set(order))
            raise ValueError(f"Causal cycle detected involving nodes: {remaining}")
        return order

    def validate_acyclic(self) -> None:
        self.topological_order()

    def to_factor_graph(
        self,
        *,
        evidence: Mapping[str, int] | None = None,
    ) -> FactorGraph:
        ev = self._validate_assignment_map(evidence, name="evidence")
        graph = FactorGraph()

        # 1. Add all variables (roots carry their prior directly).
        for vid in self.topological_order():
            node = self.nodes[vid]
            if not node.parents:
                graph.add_variable(
                    vid,
                    cardinality=node.cardinality,
                    prior=node.cpt[()],
                    state_names=node.state_names,
                    metadata=node.metadata,
                )
            else:
                graph.add_variable(
                    vid,
                    cardinality=node.cardinality,
                    state_names=node.state_names,
                    metadata=node.metadata,
                )

        # 2. Add CPT factors for non-root nodes in exact C-order over (var_id, *parents).
        for vid in self.topological_order():
            node = self.nodes[vid]
            if not node.parents:
                continue
            scope = (vid, *node.parents)
            parent_cards = [self.nodes[p].cardinality for p in node.parents]
            log_pots: list[float] = []
            for v_state in range(node.cardinality):
                for p_states in itertools.product(*(range(c) for c in parent_cards)):
                    p = node.cpt[p_states][v_state]
                    log_pots.append(_safe_log(p))
            graph.add_table_factor(
                f"cpt_{vid}",
                scope,
                log_pots,
                kind="causal_cpt",
                metadata={"child": vid, "parents": list(node.parents)},
            )

        # 3. Apply hard evidence constraints.
        for vid, obs_state in ev.items():
            card = self.nodes[vid].cardinality
            forbidden = [s for s in range(card) if s != obs_state]
            graph.add_hard_constraint_factor(
                f"ev_{vid}",
                vid,
                forbidden_states=forbidden,
            )

        return graph

    def do(self, interventions: Mapping[str, int]) -> CausalDAGModel:
        """Pure Pearl graph surgery: return a mutilated copy without mutating self."""
        clean_do = self._validate_assignment_map(interventions, name="interventions")
        mutilated = self._clone()
        severed: list[tuple[str, str]] = list(mutilated.mutilated_edges)

        for vid, x_val in clean_do.items():
            node = mutilated.nodes[vid]
            # Sever all incoming edges (p, vid)
            incoming = sorted(
                key for key in mutilated.edges if key[1] == vid
            )
            for key in incoming:
                del mutilated.edges[key]
                if key not in severed:
                    severed.append(key)

            # Replace CPT with point-mass delta at X = x_val
            delta = tuple(
                1.0 if s == x_val else 0.0 for s in range(node.cardinality)
            )
            node.parents = ()
            node.cpt = {(): delta}

            # For structural nodes, clamp structural equation to constant x_val
            if node.structural_table is not None:
                u_count = (
                    len(node.exogenous_prior)
                    if node.exogenous_prior is not None
                    else 1
                )
                node.structural_table = {
                    ((), u_state): x_val for u_state in range(u_count)
                }

        mutilated.mutilated_edges = tuple(severed)
        return mutilated

    def _infer_marginals(
        self,
        graph: FactorGraph,
        *,
        exact_max_states: int = 4096,
    ) -> tuple[dict[str, list[float]], str, InferenceReceipt | None]:
        limit = _validate_int_range(
            exact_max_states, "exact_max_states", low=1, high=10_000_000
        )
        try:
            marginals = exact_marginals(graph, max_states=limit)
            return marginals, "exact", None
        except ValueError as exc:
            if "exceeds max_states" not in str(exc):
                raise
            receipt = run_loopy_bp(
                graph,
                mode="sum_product",
                exact_fallback_max_states=limit,
            )
            return receipt.marginals, "loopy_bp", receipt

    def observational_distribution(
        self,
        target: str,
        *,
        evidence: Mapping[str, int] | None = None,
        exact_max_states: int = 4096,
    ) -> list[float]:
        target_vid = _validate_non_empty_str(target, "target")
        self._require_node(target_vid)
        graph = self.to_factor_graph(evidence=evidence)
        marginals, _, _ = self._infer_marginals(
            graph, exact_max_states=exact_max_states
        )
        return list(marginals[target_vid])

    def interventional_distribution(
        self,
        target: str,
        do: Mapping[str, int],
        *,
        evidence: Mapping[str, int] | None = None,
        exact_max_states: int = 4096,
        state_values: Sequence[float] | None = None,
    ) -> InterventionReceipt:
        target_vid = _validate_non_empty_str(target, "target")
        self._require_node(target_vid)
        clean_do = self._validate_assignment_map(do, name="do")
        clean_ev = self._validate_assignment_map(evidence, name="evidence")

        mutilated = self.do(clean_do)
        graph = mutilated.to_factor_graph(evidence=clean_ev)
        marginals, method, inf_receipt = self._infer_marginals(
            graph, exact_max_states=exact_max_states
        )
        dist = list(marginals[target_vid])
        ev_val = _expected_value(dist, state_values=state_values)

        return InterventionReceipt(
            target=target_vid,
            interventions=dict(clean_do),
            evidence=dict(clean_ev),
            distribution=dist,
            expected_value=ev_val,
            inference_method=method,
            mutilated_edges=list(mutilated.mutilated_edges),
            inference_receipt=inf_receipt,
        )

    def average_treatment_effect(
        self,
        treatment: str,
        outcome: str,
        *,
        treat_state: int = 1,
        control_state: int = 0,
        state_values: Sequence[float] | None = None,
        include_observational: bool = True,
        exact_max_states: int = 4096,
    ) -> ATEReceipt:
        t_vid = _validate_non_empty_str(treatment, "treatment")
        y_vid = _validate_non_empty_str(outcome, "outcome")
        t_on = self._validate_state(t_vid, treat_state)
        t_off = self._validate_state(t_vid, control_state)
        self._require_node(y_vid)

        r_treat = self.interventional_distribution(
            y_vid,
            do={t_vid: t_on},
            exact_max_states=exact_max_states,
            state_values=state_values,
        )
        r_ctrl = self.interventional_distribution(
            y_vid,
            do={t_vid: t_off},
            exact_max_states=exact_max_states,
            state_values=state_values,
        )
        ate = r_treat.expected_value - r_ctrl.expected_value

        obs_treat: list[float] | None = None
        obs_ctrl: list[float] | None = None
        obs_diff: float | None = None
        bias: float | None = None

        if include_observational:
            obs_treat = self.observational_distribution(
                y_vid, evidence={t_vid: t_on}, exact_max_states=exact_max_states
            )
            obs_ctrl = self.observational_distribution(
                y_vid, evidence={t_vid: t_off}, exact_max_states=exact_max_states
            )
            obs_ev_treat = _expected_value(obs_treat, state_values=state_values)
            obs_ev_ctrl = _expected_value(obs_ctrl, state_values=state_values)
            obs_diff = obs_ev_treat - obs_ev_ctrl
            bias = obs_diff - ate

        return ATEReceipt(
            treatment=t_vid,
            outcome=y_vid,
            treat_state=t_on,
            control_state=t_off,
            p_outcome_do_treat=list(r_treat.distribution),
            p_outcome_do_control=list(r_ctrl.distribution),
            expected_treat=r_treat.expected_value,
            expected_control=r_ctrl.expected_value,
            ate=ate,
            observational_treat=obs_treat,
            observational_control=obs_ctrl,
            observational_diff=obs_diff,
            confounding_bias=bias,
        )

    def _compile_scm_components(
        self,
    ) -> tuple[
        list[str],
        dict[str, str],
        dict[str, tuple[float, ...]],
        dict[str, dict[tuple[tuple[int, ...], int], int]],
    ]:
        order = self.topological_order()
        u_names: dict[str, str] = {}
        u_priors: dict[str, tuple[float, ...]] = {}
        st_tables: dict[str, dict[tuple[tuple[int, ...], int], int]] = {}
        for vid in order:
            node = self.nodes[vid]
            if node.exogenous_prior is not None and node.structural_table is not None:
                u_names[vid] = node.exogenous_var or f"U_{vid}"
                u_priors[vid] = node.exogenous_prior
                st_tables[vid] = node.structural_table
            else:
                pa_cards = tuple(self.nodes[p].cardinality for p in node.parents)
                u_var, u_prior, st_table = _canonical_exogenous_from_cpt(
                    node, pa_cards
                )
                u_names[vid] = u_var
                u_priors[vid] = u_prior
                st_tables[vid] = st_table
        return order, u_names, u_priors, st_tables

    def _twin_network_bp(
        self,
        order: list[str],
        u_names: dict[str, str],
        u_priors: dict[str, tuple[float, ...]],
        st_tables: dict[str, dict[tuple[tuple[int, ...], int], int]],
        *,
        outcome: str,
        interventions: dict[str, int],
        evidence: dict[str, int],
        state_values: Sequence[float] | None,
    ) -> CounterfactualReceipt:
        """Build Pearl's Twin Network FactorGraph sharing exogenous variables."""
        graph = FactorGraph()
        for vid in order:
            node = self.nodes[vid]
            u_var = u_names[vid]
            u_prior = u_priors[vid]
            if len(u_prior) > 4:
                raise ValueError(
                    f"twin_network_bp cannot represent exogenous variable {u_var!r} "
                    f"with cardinality {len(u_prior)} > 4 in FactorGraph; "
                    f"increase exact_max_exogenous_states"
                )
            if len(node.parents) + 2 > 4:
                raise ValueError(
                    f"twin_network_bp factor scope for {vid!r} exceeds FactorNode "
                    f"arity 4; increase exact_max_exogenous_states"
                )
            if len(u_prior) == 1:
                # FactorGraph requires cardinality >= 2; handle deterministic
                # exogenous noise by clamping directly inside the factor.
                continue
            graph.add_variable(u_var, cardinality=len(u_prior), prior=u_prior)

        for vid in order:
            node = self.nodes[vid]
            u_var = u_names[vid]
            u_prior = u_priors[vid]
            st_table = st_tables[vid]
            has_u_node = u_var in graph.variables
            pa_cards = [self.nodes[p].cardinality for p in node.parents]

            # Factual variable
            graph.add_variable(vid, cardinality=node.cardinality)
            f_scope = (
                (vid, *node.parents, u_var)
                if has_u_node
                else (vid, *node.parents)
            )
            f_lps: list[float] = []
            for v_s in range(node.cardinality):
                for p_s in itertools.product(*(range(c) for c in pa_cards)):
                    if has_u_node:
                        for u_s in range(len(u_prior)):
                            f_lps.append(0.0 if st_table[(p_s, u_s)] == v_s else -math.inf)
                    else:
                        f_lps.append(0.0 if st_table[(p_s, 0)] == v_s else -math.inf)
            graph.add_table_factor(f"twin_f_{vid}", f_scope, f_lps, kind="scm_factual")

            # Counterfactual variable
            cf_vid = f"{vid}__cf"
            graph.add_variable(cf_vid, cardinality=node.cardinality)
            if vid in interventions:
                x_val = interventions[vid]
                cf_lps = tuple(
                    0.0 if s == x_val else -math.inf for s in range(node.cardinality)
                )
                graph.add_table_factor(
                    f"twin_cf_do_{vid}", (cf_vid,), cf_lps, kind="scm_intervention"
                )
            else:
                cf_parents = tuple(f"{p}__cf" for p in node.parents)
                cf_scope = (
                    (cf_vid, *cf_parents, u_var)
                    if has_u_node
                    else (cf_vid, *cf_parents)
                )
                cf_lps_list: list[float] = []
                for v_s in range(node.cardinality):
                    for p_s in itertools.product(*(range(c) for c in pa_cards)):
                        if has_u_node:
                            for u_s in range(len(u_prior)):
                                cf_lps_list.append(
                                    0.0 if st_table[(p_s, u_s)] == v_s else -math.inf
                                )
                        else:
                            cf_lps_list.append(
                                0.0 if st_table[(p_s, 0)] == v_s else -math.inf
                            )
                graph.add_table_factor(
                    f"twin_cf_{vid}", cf_scope, cf_lps_list, kind="scm_counterfactual"
                )

        # Factual evidence
        for vid, obs_state in evidence.items():
            card = self.nodes[vid].cardinality
            forbidden = [s for s in range(card) if s != obs_state]
            graph.add_hard_constraint_factor(
                f"twin_ev_{vid}", vid, forbidden_states=forbidden
            )

        receipt = run_loopy_bp(graph, mode="sum_product")
        cf_dist = list(receipt.marginals[f"{outcome}__cf"])
        abduced: dict[str, list[float]] = {}
        for vid in order:
            u_var = u_names[vid]
            if u_var in receipt.marginals:
                abduced[u_var] = list(receipt.marginals[u_var])
            else:
                abduced[u_var] = [1.0]

        return CounterfactualReceipt(
            outcome=outcome,
            interventions=dict(interventions),
            evidence=dict(evidence),
            distribution=cf_dist,
            expected_value=_expected_value(cf_dist, state_values=state_values),
            abduced_exogenous_posteriors=abduced,
            method="twin_network_bp",
        )

    def counterfactual_query(
        self,
        outcome: str,
        do: Mapping[str, int],
        evidence: Mapping[str, int],
        *,
        state_values: Sequence[float] | None = None,
        exact_max_exogenous_states: int = 65536,
    ) -> CounterfactualReceipt:
        """Compute exact Pearl 3-step counterfactual (or twin-network BP fallback)."""
        y_vid = _validate_non_empty_str(outcome, "outcome")
        self._require_node(y_vid)
        clean_do = self._validate_assignment_map(do, name="do")
        clean_ev = self._validate_assignment_map(evidence, name="evidence")
        limit = _validate_int_range(
            exact_max_exogenous_states,
            "exact_max_exogenous_states",
            low=1,
            high=10_000_000,
        )

        order, u_names, u_priors, st_tables = self._compile_scm_components()
        total_u_states = math.prod(len(u_priors[v]) for v in order) if order else 1

        if total_u_states > limit:
            return self._twin_network_bp(
                order,
                u_names,
                u_priors,
                st_tables,
                outcome=y_vid,
                interventions=clean_do,
                evidence=clean_ev,
                state_values=state_values,
            )

        u_log_priors = [
            [_safe_log(p) for p in u_priors[v]] for v in order
        ]
        u_ranges = [range(len(u_priors[v])) for v in order]
        parents_list = [self.nodes[v].parents for v in order]
        tables_list = [st_tables[v] for v in order]

        ev_logs: list[float] = []
        abduced_logs: list[list[list[float]]] = [
            [[] for _ in range(len(u_priors[v]))] for v in order
        ]
        y_card = self.nodes[y_vid].cardinality
        cf_outcome_logs: list[list[float]] = [[] for _ in range(y_card)]

        for u_vec in itertools.product(*u_ranges):
            log_p_u = 0.0
            impossible = False
            for idx, u_state in enumerate(u_vec):
                lp = u_log_priors[idx][u_state]
                if lp == -math.inf:
                    impossible = True
                    break
                log_p_u += lp
            if impossible:
                continue

            # Step 1 (Abduction): simulate factual world & check evidence
            val_f: dict[str, int] = {}
            ev_match = True
            for idx, vid in enumerate(order):
                pa_vals = tuple(val_f[p] for p in parents_list[idx])
                v_val = tables_list[idx][(pa_vals, u_vec[idx])]
                val_f[vid] = v_val
                if vid in clean_ev and v_val != clean_ev[vid]:
                    ev_match = False
                    break
            if not ev_match:
                continue

            ev_logs.append(log_p_u)
            for idx, u_state in enumerate(u_vec):
                abduced_logs[idx][u_state].append(log_p_u)

            # Steps 2 & 3 (Action + Prediction): simulate counterfactual world
            val_cf: dict[str, int] = {}
            for idx, vid in enumerate(order):
                if vid in clean_do:
                    val_cf[vid] = clean_do[vid]
                else:
                    pa_vals = tuple(val_cf[p] for p in parents_list[idx])
                    val_cf[vid] = tables_list[idx][(pa_vals, u_vec[idx])]
            cf_outcome_logs[val_cf[y_vid]].append(log_p_u)

        if not ev_logs or _logsumexp_local(ev_logs) == -math.inf:
            raise ValueError(
                f"Evidence {clean_ev} has zero probability under the causal model"
            )

        abduced_posteriors: dict[str, list[float]] = {}
        for idx, vid in enumerate(order):
            u_marg_lp = [_logsumexp_local(b) for b in abduced_logs[idx]]
            probs = _normalize_log_probs(u_marg_lp)
            if probs is None:
                raise ValueError(
                    f"Failed to normalize abduced posterior for {u_names[vid]!r}"
                )
            abduced_posteriors[u_names[vid]] = probs

        cf_marg_lp = [_logsumexp_local(b) for b in cf_outcome_logs]
        cf_dist = _normalize_log_probs(cf_marg_lp)
        if cf_dist is None:
            raise ValueError("Failed to normalize counterfactual distribution")

        return CounterfactualReceipt(
            outcome=y_vid,
            interventions=dict(clean_do),
            evidence=dict(clean_ev),
            distribution=cf_dist,
            expected_value=_expected_value(cf_dist, state_values=state_values),
            abduced_exogenous_posteriors=abduced_posteriors,
            method="exact_joint_abduction",
        )

    def expected_value_of_intervention(
        self,
        decision_var: str,
        utility_fn: Callable[[dict[str, list[float]]], float]
        | Sequence[float]
        | Mapping[int, float],
        *,
        target_var: str | None = None,
        candidate_states: Sequence[int] | None = None,
        exact_max_states: int = 4096,
    ) -> EVOIReceipt:
        d_vid = _validate_non_empty_str(decision_var, "decision_var")
        d_node = self._require_node(d_vid)

        if candidate_states is None:
            states = list(range(d_node.cardinality))
        else:
            states = [self._validate_state(d_vid, s) for s in candidate_states]
            if not states:
                raise ValueError("candidate_states must be non-empty")

        def _eval_utility(marginals: dict[str, list[float]]) -> float:
            if callable(utility_fn):
                return _validate_finite(utility_fn(marginals), "utility")
            if target_var is None:
                raise ValueError(
                    "target_var is required when utility_fn is a sequence or mapping"
                )
            t_vid = _validate_non_empty_str(target_var, "target_var")
            self._require_node(t_vid)
            dist = marginals[t_vid]
            if isinstance(utility_fn, Mapping):
                return sum(
                    _validate_finite(utility_fn[s], f"utility[{s}]") * p
                    for s, p in enumerate(dist)
                )
            if len(utility_fn) != len(dist):
                raise ValueError(
                    f"utility_fn sequence length ({len(utility_fn)}) must match "
                    f"target_var {t_vid!r} cardinality ({len(dist)})"
                )
            return sum(
                _validate_finite(u, f"utility[{s}]") * p
                for s, (u, p) in enumerate(zip(utility_fn, dist))
            )

        # Baseline observational expected utility
        base_graph = self.to_factor_graph()
        base_marginals, _, _ = self._infer_marginals(
            base_graph, exact_max_states=exact_max_states
        )
        baseline_eu = _eval_utility(base_marginals)

        state_utilities: dict[int, float] = {}
        for s in states:
            mut = self.do({d_vid: s})
            graph = mut.to_factor_graph()
            marginals, _, _ = self._infer_marginals(
                graph, exact_max_states=exact_max_states
            )
            state_utilities[s] = _eval_utility(marginals)

        best_state = max(states, key=lambda s: state_utilities[s])
        best_eu = state_utilities[best_state]
        voi = best_eu - baseline_eu

        _emit_evoi_activation(
            decision_var=d_vid,
            best_state=best_state,
            best_utility=best_eu,
            baseline_utility=baseline_eu,
            value_of_intervention=voi,
        )

        return EVOIReceipt(
            decision_var=d_vid,
            target_var=target_var,
            best_state=best_state,
            best_expected_utility=best_eu,
            state_utilities=state_utilities,
            baseline_expected_utility=baseline_eu,
            value_of_intervention=voi,
        )

    # ------------------------------------------------------------------
    # JSON-compatible serialization
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        nodes_data: list[dict[str, Any]] = []
        for vid in self.topological_order():
            node = self.nodes[vid]
            entry: dict[str, Any] = {
                "var_id": node.var_id,
                "cardinality": node.cardinality,
                "state_names": list(node.state_names),
                "parents": list(node.parents),
                "cpt": {
                    _encode_parent_key(pa): list(probs)
                    for pa, probs in node.cpt.items()
                },
                "exogenous_var": node.exogenous_var,
                "exogenous_prior": (
                    None
                    if node.exogenous_prior is None
                    else list(node.exogenous_prior)
                ),
                "structural_table": (
                    None
                    if node.structural_table is None
                    else {
                        _encode_structural_key(pa, u): out
                        for (pa, u), out in node.structural_table.items()
                    }
                ),
                "metadata": dict(node.metadata),
            }
            nodes_data.append(entry)

        return {
            "schema_version": "CausalDAGModelV1",
            "nodes": nodes_data,
            "edges": [edge.to_dict() for edge in self.edges.values()],
            "mutilated_edges": [list(e) for e in self.mutilated_edges],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CausalDAGModel:
        if not isinstance(data, Mapping):
            raise ValueError("CausalDAGModel data must be a mapping")
        model = cls()
        for raw in data.get("nodes", ()):
            raw_cpt = raw.get("cpt", {})
            cpt = {
                _decode_parent_key(k): tuple(float(p) for p in v)
                for k, v in raw_cpt.items()
            }
            raw_u_prior = raw.get("exogenous_prior")
            u_prior = (
                None if raw_u_prior is None else tuple(float(p) for p in raw_u_prior)
            )
            raw_st = raw.get("structural_table")
            st_table = (
                None
                if raw_st is None
                else {
                    _decode_structural_key(k): int(v)
                    for k, v in raw_st.items()
                }
            )
            node = CausalNode(
                var_id=raw["var_id"],
                cardinality=raw.get("cardinality", 2),
                state_names=tuple(raw.get("state_names", ())),
                parents=tuple(raw.get("parents", ())),
                cpt=cpt,
                exogenous_var=raw.get("exogenous_var"),
                exogenous_prior=u_prior,
                structural_table=st_table,
                metadata=dict(raw.get("metadata", {})),
            )
            if node.var_id in model.nodes:
                raise ValueError(f"duplicate causal variable {node.var_id!r}")
            model.nodes[node.var_id] = node

        for raw_edge in data.get("edges", ()):
            edge = CausalEdge.from_dict(raw_edge)
            model._require_node(edge.parent_id)
            model._require_node(edge.child_id)
            model.edges[(edge.parent_id, edge.child_id)] = edge

        model.mutilated_edges = tuple(
            (str(e[0]), str(e[1])) for e in data.get("mutilated_edges", ())
        )
        model.validate_acyclic()
        return model


# ---------------------------------------------------------------------------
# Built-in analytical benchmark SCM constructors
# ---------------------------------------------------------------------------


def build_simpsons_paradox_dag() -> tuple[CausalDAGModel, dict[str, float]]:
    """Classic Simpson's Paradox DAG: Z -> X, Z -> Y, X -> Y.

    Treatment X genuinely helps within every stratum of confounder Z (+0.20),
    yet severe patients (Z=1) are far more likely to take X (0.9 vs 0.1), so
    the naive observational association has the opposite sign (-0.20).
    """
    dag = CausalDAGModel()
    dag.add_node("Z", cardinality=2, prior=[0.5, 0.5], state_names=("mild", "severe"))
    dag.add_node(
        "X",
        cardinality=2,
        parents=("Z",),
        cpt={(0,): [0.9, 0.1], (1,): [0.1, 0.9]},
        state_names=("control", "treat"),
    )
    dag.add_node(
        "Y",
        cardinality=2,
        parents=("Z", "X"),
        cpt={
            (0, 0): [0.3, 0.7],
            (0, 1): [0.1, 0.9],
            (1, 0): [0.8, 0.2],
            (1, 1): [0.6, 0.4],
        },
        state_names=("no_recovery", "recovered"),
    )
    truth = {
        "p_y1_do_x1": 0.65,
        "p_y1_do_x0": 0.45,
        "ate": 0.20,
        "p_y1_given_x1": 0.45,
        "p_y1_given_x0": 0.65,
        "observational_diff": -0.20,
        "confounding_bias": -0.40,
    }
    return dag, truth


def build_canonical_counterfactual_scm() -> tuple[CausalDAGModel, dict[str, float]]:
    """Pearl's classic drug-recovery SCM with 3-state exogenous patient type.

    Patient types U_Y:
      - u=0 (immune, p=0.2): always recovers (Y=1 regardless of X)
      - u=1 (responder, p=0.5): recovers iff treated (Y=X)
      - u=2 (refractory, p=0.3): never recovers (Y=0 regardless of X)

    Analytical posterior:
      P(Y_{X=0}=1 | X=1, Y=1) = P(U_Y=0 | U_Y in {0, 1}) = 0.2 / 0.7 = 2/7.
    """
    scm = CausalDAGModel()
    scm.add_structural_node(
        "X",
        cardinality=2,
        parents=(),
        exogenous_prior=[0.5, 0.5],
        structural_fn=lambda pa, u: u,
        exogenous_var="U_X",
        state_names=("no_drug", "drug"),
    )
    scm.add_structural_node(
        "Y",
        cardinality=2,
        parents=("X",),
        exogenous_prior=[0.2, 0.5, 0.3],
        structural_fn=lambda pa, u: 1 if (u == 0 or (u == 1 and pa[0] == 1)) else 0,
        exogenous_var="U_Y",
        state_names=("no_recovery", "recovered"),
    )
    truth = {
        "p_cf_y1_do_x0_given_x1_y1": 2.0 / 7.0,
        "p_cf_y0_do_x0_given_x1_y1": 5.0 / 7.0,
        "p_u_y_0_abduced": 2.0 / 7.0,
        "p_u_y_1_abduced": 5.0 / 7.0,
        "p_u_y_2_abduced": 0.0,
    }
    return scm, truth


__all__ = [
    "ATEReceipt",
    "CausalDAGModel",
    "CausalEdge",
    "CausalNode",
    "CounterfactualReceipt",
    "EVOIReceipt",
    "InterventionReceipt",
    "build_canonical_counterfactual_scm",
    "build_simpsons_paradox_dag",
]
