"""Pure-stdlib Bayesian Factor Graph and damped Loopy Belief Propagation."""

from __future__ import annotations

from dataclasses import dataclass, field
import itertools
import math
from typing import Any, Mapping, Sequence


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


def _validate_log_potential(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a numeric float, not bool")
    v = float(value)
    if math.isnan(v) or v == math.inf:
        raise ValueError(f"{name} cannot be NaN or +inf, got {value!r}")
    return v


def _validate_prob(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a numeric float, not bool")
    v = float(value)
    if not math.isfinite(v) or v < 0.0 or v > 1.0:
        raise ValueError(f"{name} must be finite in [0.0, 1.0], got {value!r}")
    return v


def _validate_finite(value: float, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a numeric float, not bool")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


def _safe_log(p: float) -> float:
    if p <= 0.0:
        return -math.inf
    return math.log(p)


def _float_to_json(value: float) -> float | str:
    v = _validate_log_potential(value, "log_potential")
    if v == -math.inf:
        return "-inf"
    return v


def _float_from_json(value: Any) -> float:
    if value == "-inf":
        return -math.inf
    if isinstance(value, bool):
        raise ValueError("log_potential cannot be bool")
    if isinstance(value, str):
        if value.strip().lower() in {"-inf", "-infinity"}:
            return -math.inf
        v = float(value)
    else:
        v = float(value)
    return _validate_log_potential(v, "log_potential")


def logsumexp(values: Sequence[float]) -> float:
    """Numerically stable log-sum-exp handling -inf and extreme values."""
    if not values:
        return -math.inf
    max_val = -math.inf
    parsed: list[float] = []
    for raw in values:
        v = _validate_log_potential(raw, "logsumexp value")
        parsed.append(v)
        if v > max_val:
            max_val = v
    if max_val == -math.inf:
        return -math.inf
    total = 0.0
    for v in parsed:
        if v != -math.inf:
            total += math.exp(v - max_val)
    if total <= 0.0:
        return -math.inf
    return max_val + math.log(total)


def kl_divergence_bits(
    p: Sequence[float],
    q: Sequence[float],
    *,
    eps: float = 1e-12,
) -> float:
    """Compute KL(p || q) in bits (base-2 log), clamped >= 0.0."""
    if len(p) != len(q) or not p:
        raise ValueError("p and q must be non-empty sequences of equal length")
    eps_f = _validate_finite(eps, "eps")
    if eps_f <= 0.0:
        raise ValueError("eps must be > 0.0")

    p_vals = [_validate_finite(x, "p") for x in p]
    q_vals = [_validate_finite(x, "q") for x in q]
    if any(x < 0.0 for x in p_vals) or any(x < 0.0 for x in q_vals):
        raise ValueError("p and q must be non-negative")

    sum_p = sum(p_vals)
    if sum_p <= 0.0:
        raise ValueError("p must have strictly positive sum")
    pn = [x / sum_p for x in p_vals]

    sum_q = sum(q_vals)
    if sum_q <= 0.0:
        q_base = [1.0 / len(q_vals)] * len(q_vals)
    else:
        q_base = [x / sum_q for x in q_vals]
    qf = [max(x, eps_f) for x in q_base]
    sum_qf = sum(qf)
    qn = [x / sum_qf for x in qf]

    kl = 0.0
    for pi, qi in zip(pn, qn):
        if pi > 0.0:
            kl += pi * math.log2(pi / qi)
    if not math.isfinite(kl):
        return 0.0
    return max(0.0, kl)


def _normalize_log_vector(values: Sequence[float], *, mode: str) -> list[float]:
    if mode == "sum_product":
        norm = logsumexp(values)
    else:
        norm = max(values) if values else -math.inf
    if norm == -math.inf:
        return [-math.inf] * len(values)
    return [-math.inf if v == -math.inf else v - norm for v in values]


def _log_vector_to_probs(values: Sequence[float]) -> list[float] | None:
    lse = logsumexp(values)
    if lse == -math.inf or not math.isfinite(lse):
        return None
    probs = [0.0 if v == -math.inf else math.exp(v - lse) for v in values]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        return None
    out = [p / total for p in probs]
    if any(not math.isfinite(p) or p < 0.0 for p in out):
        return None
    return out


def _damp_log_message(
    new_msg: Sequence[float],
    old_msg: Sequence[float],
    damping: float,
) -> list[float]:
    """Damp log-domain messages without ever computing 0.0 * (-inf)."""
    out: list[float] = []
    keep = damping
    update = 1.0 - damping
    for n, o in zip(new_msg, old_msg):
        if n == -math.inf:
            out.append(-math.inf)
        elif o == -math.inf:
            out.append(n)
        else:
            out.append(update * n + keep * o)
    return out


def _variable_prior_log_potentials(var: VariableNode) -> tuple[float, ...]:
    if var.prior_log_potentials is not None:
        return var.prior_log_potentials
    return (0.0,) * var.cardinality


def _variable_prior_probs(var: VariableNode) -> list[float]:
    if var.prior_log_potentials is not None:
        probs = _log_vector_to_probs(var.prior_log_potentials)
        if probs is not None:
            return probs
    u = 1.0 / var.cardinality
    return [u] * var.cardinality


@dataclass
class VariableNode:
    """Discrete random variable node in a FactorGraph."""

    var_id: str
    cardinality: int = 2
    state_names: tuple[str, ...] = ()
    prior_log_potentials: tuple[float, ...] | None = None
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

        if self.prior_log_potentials is not None:
            priors = tuple(
                _validate_log_potential(v, "prior_log_potentials")
                for v in self.prior_log_potentials
            )
            if len(priors) != self.cardinality:
                raise ValueError(
                    f"prior_log_potentials length ({len(priors)}) must match "
                    f"cardinality ({self.cardinality})"
                )
            self.prior_log_potentials = priors

        self.metadata = dict(self.metadata) if self.metadata is not None else {}


@dataclass
class FactorNode:
    """Discrete factor node storing row-major C-order log potentials."""

    factor_id: str
    scope: tuple[str, ...]
    log_potentials: tuple[float, ...]
    kind: str = "table"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.factor_id = _validate_non_empty_str(self.factor_id, "factor_id")
        scope_list = [_validate_non_empty_str(v, "scope variable") for v in self.scope]
        if not (1 <= len(scope_list) <= 4):
            raise ValueError(
                f"scope length must be in [1, 4], got {len(scope_list)}"
            )
        if len(set(scope_list)) != len(scope_list):
            raise ValueError(f"scope contains duplicate variables: {scope_list}")
        self.scope = tuple(scope_list)

        self.log_potentials = tuple(
            _validate_log_potential(v, "log_potentials") for v in self.log_potentials
        )
        self.kind = _validate_non_empty_str(self.kind, "kind")
        self.metadata = dict(self.metadata) if self.metadata is not None else {}


class FactorGraph:
    """Mutable Bayesian factor graph with fail-closed validation."""

    def __init__(self) -> None:
        self.variables: dict[str, VariableNode] = {}
        self.factors: dict[str, FactorNode] = {}

    def _require_var(self, var_id: str, *, binary_only: bool = False) -> VariableNode:
        vid = _validate_non_empty_str(var_id, "var_id")
        if vid not in self.variables:
            raise ValueError(f"unknown variable {vid!r}")
        var = self.variables[vid]
        if binary_only and var.cardinality != 2:
            raise ValueError(
                f"variable {vid!r} must be binary (cardinality=2), "
                f"got {var.cardinality}"
            )
        return var

    def add_variable(
        self,
        var_id: str,
        cardinality: int = 2,
        *,
        prior: Sequence[float] | None = None,
        state_names: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> VariableNode:
        vid = _validate_non_empty_str(var_id, "var_id")
        if vid in self.variables:
            raise ValueError(f"variable {vid!r} already exists")
        card = _validate_int_range(cardinality, "cardinality", low=2, high=4)

        prior_lp: tuple[float, ...] | None = None
        if prior is not None:
            if len(prior) != card:
                raise ValueError(
                    f"prior length ({len(prior)}) must match cardinality ({card})"
                )
            probs = [_validate_finite(p, "prior") for p in prior]
            if any(p < 0.0 for p in probs):
                raise ValueError("prior probabilities must be >= 0.0")
            total = sum(probs)
            if total <= 0.0:
                raise ValueError("prior probabilities must sum to > 0.0")
            prior_lp = tuple(_safe_log(p / total) for p in probs)

        node = VariableNode(
            var_id=vid,
            cardinality=card,
            state_names=tuple(state_names),
            prior_log_potentials=prior_lp,
            metadata=dict(metadata) if metadata is not None else {},
        )
        self.variables[node.var_id] = node
        return node

    def add_table_factor(
        self,
        factor_id: str,
        scope: Sequence[str],
        log_potentials: Sequence[float],
        *,
        kind: str = "table",
        metadata: Mapping[str, Any] | None = None,
    ) -> FactorNode:
        fid = _validate_non_empty_str(factor_id, "factor_id")
        if fid in self.factors:
            raise ValueError(f"factor {fid!r} already exists")
        scope_tuple = tuple(_validate_non_empty_str(v, "scope variable") for v in scope)
        for vid in scope_tuple:
            if vid not in self.variables:
                raise ValueError(f"unknown variable {vid!r} in factor {fid!r} scope")
        expected = math.prod(self.variables[v].cardinality for v in scope_tuple)
        if len(log_potentials) != expected:
            raise ValueError(
                f"log_potentials length ({len(log_potentials)}) does not match "
                f"expected table size ({expected}) for scope {scope_tuple}"
            )
        factor = FactorNode(
            factor_id=fid,
            scope=scope_tuple,
            log_potentials=tuple(log_potentials),
            kind=kind,
            metadata=dict(metadata) if metadata is not None else {},
        )
        self.factors[factor.factor_id] = factor
        return factor

    def add_noisy_or_factor(
        self,
        factor_id: str,
        child_id: str,
        parent_ids: Sequence[str],
        *,
        parent_weights: Sequence[float] | None = None,
        leak: float = 0.01,
    ) -> FactorNode:
        parents = [_validate_non_empty_str(p, "parent_id") for p in parent_ids]
        scope = (child_id, *parents)
        if len(scope) > 4:
            raise ValueError(
                f"noisy_or factor scope exceeds maximum arity 4: {len(scope)}"
            )
        for vid in scope:
            self._require_var(vid, binary_only=True)
        leak_f = _validate_prob(leak, "leak")
        if parent_weights is None:
            weights = (0.8,) * len(parents)
        else:
            if len(parent_weights) != len(parents):
                raise ValueError(
                    f"parent_weights length ({len(parent_weights)}) must match "
                    f"parent_ids length ({len(parents)})"
                )
            weights = tuple(_validate_prob(w, "parent_weight") for w in parent_weights)

        log_pots: list[float] = []
        for assignment in itertools.product((0, 1), repeat=len(scope)):
            x_c = assignment[0]
            x_p = assignment[1:]
            p0 = 1.0 - leak_f
            for w, xp in zip(weights, x_p):
                if xp == 1:
                    p0 *= 1.0 - w
            p1 = 1.0 - p0
            p = p1 if x_c == 1 else p0
            log_pots.append(_safe_log(p))

        return self.add_table_factor(
            factor_id,
            scope,
            log_pots,
            kind="noisy_or",
            metadata={"leak": leak_f, "parent_weights": list(weights)},
        )

    def add_noisy_and_factor(
        self,
        factor_id: str,
        child_id: str,
        parent_ids: Sequence[str],
        *,
        parent_inhibit: Sequence[float] | None = None,
        noise: float = 0.01,
    ) -> FactorNode:
        parents = [_validate_non_empty_str(p, "parent_id") for p in parent_ids]
        scope = (child_id, *parents)
        if len(scope) > 4:
            raise ValueError(
                f"noisy_and factor scope exceeds maximum arity 4: {len(scope)}"
            )
        for vid in scope:
            self._require_var(vid, binary_only=True)
        noise_f = _validate_prob(noise, "noise")
        if parent_inhibit is None:
            inhibits = (0.05,) * len(parents)
        else:
            if len(parent_inhibit) != len(parents):
                raise ValueError(
                    f"parent_inhibit length ({len(parent_inhibit)}) must match "
                    f"parent_ids length ({len(parents)})"
                )
            inhibits = tuple(
                _validate_prob(inh, "parent_inhibit") for inh in parent_inhibit
            )

        all_on_p1 = 1.0 - noise_f
        for inh in inhibits:
            all_on_p1 *= 1.0 - inh

        log_pots: list[float] = []
        for assignment in itertools.product((0, 1), repeat=len(scope)):
            x_c = assignment[0]
            x_p = assignment[1:]
            p1 = all_on_p1 if all(xp == 1 for xp in x_p) else noise_f
            p0 = 1.0 - p1
            p = p1 if x_c == 1 else p0
            log_pots.append(_safe_log(p))

        return self.add_table_factor(
            factor_id,
            scope,
            log_pots,
            kind="noisy_and",
            metadata={"noise": noise_f, "parent_inhibit": list(inhibits)},
        )

    def add_supersession_exclusion_factor(
        self,
        factor_id: str,
        belief_a: str,
        belief_b: str,
        *,
        active: bool = True,
    ) -> FactorNode:
        self._require_var(belief_a, binary_only=True)
        self._require_var(belief_b, binary_only=True)
        log_pots = (
            (0.0, 0.0, 0.0, -math.inf) if active else (0.0, 0.0, 0.0, 0.0)
        )
        return self.add_table_factor(
            factor_id,
            (belief_a, belief_b),
            log_pots,
            kind="supersession_exclusion",
            metadata={"active": bool(active)},
        )

    def add_verification_evidence_factor(
        self,
        factor_id: str,
        var_id: str,
        *,
        verified_score: float,
        strength: float = 2.0,
    ) -> FactorNode:
        self._require_var(var_id, binary_only=True)
        score = _validate_prob(verified_score, "verified_score")
        str_f = _validate_finite(strength, "strength")
        if str_f < 0.0:
            raise ValueError(f"strength must be >= 0.0, got {str_f}")
        bias = str_f * (2.0 * score - 1.0)
        return self.add_table_factor(
            factor_id,
            (var_id,),
            (-bias, bias),
            kind="verification_evidence",
            metadata={"verified_score": score, "strength": str_f},
        )

    def add_pheromone_prior_factor(
        self,
        factor_id: str,
        var_id: str,
        *,
        attract_strength: float = 0.0,
        repel_strength: float = 0.0,
        temperature: float = 1.0,
    ) -> FactorNode:
        self._require_var(var_id, binary_only=True)
        attract = _validate_finite(attract_strength, "attract_strength")
        repel = _validate_finite(repel_strength, "repel_strength")
        temp = _validate_finite(temperature, "temperature")
        if temp <= 0.0:
            raise ValueError(f"temperature must be > 0.0, got {temp}")
        bias = (attract - repel) / temp
        return self.add_table_factor(
            factor_id,
            (var_id,),
            (-0.5 * bias, 0.5 * bias),
            kind="pheromone_prior",
            metadata={
                "attract_strength": attract,
                "repel_strength": repel,
                "temperature": temp,
            },
        )

    def add_hard_constraint_factor(
        self,
        factor_id: str,
        var_id: str,
        *,
        forbidden_states: Sequence[int],
    ) -> FactorNode:
        var = self._require_var(var_id)
        forbidden: set[int] = set()
        for state in forbidden_states:
            idx = _validate_int_range(
                state, "forbidden_state", low=0, high=var.cardinality - 1
            )
            forbidden.add(idx)
        log_pots = tuple(
            -math.inf if s in forbidden else 0.0 for s in range(var.cardinality)
        )
        return self.add_table_factor(
            factor_id,
            (var.var_id,),
            log_pots,
            kind="hard_constraint",
            metadata={"forbidden_states": sorted(forbidden)},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "variables": [
                {
                    "var_id": v.var_id,
                    "cardinality": v.cardinality,
                    "state_names": list(v.state_names),
                    "prior_log_potentials": (
                        None
                        if v.prior_log_potentials is None
                        else [_float_to_json(x) for x in v.prior_log_potentials]
                    ),
                    "metadata": dict(v.metadata),
                }
                for v in self.variables.values()
            ],
            "factors": [
                {
                    "factor_id": f.factor_id,
                    "scope": list(f.scope),
                    "log_potentials": [_float_to_json(x) for x in f.log_potentials],
                    "kind": f.kind,
                    "metadata": dict(f.metadata),
                }
                for f in self.factors.values()
            ],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FactorGraph:
        if not isinstance(data, Mapping):
            raise ValueError("graph data must be a mapping")
        graph = cls()
        for raw_v in data.get("variables", ()):
            raw_prior = raw_v.get("prior_log_potentials")
            prior_lp = (
                None
                if raw_prior is None
                else tuple(_float_from_json(x) for x in raw_prior)
            )
            node = VariableNode(
                var_id=raw_v["var_id"],
                cardinality=raw_v.get("cardinality", 2),
                state_names=tuple(raw_v.get("state_names", ())),
                prior_log_potentials=prior_lp,
                metadata=dict(raw_v.get("metadata", {})),
            )
            if node.var_id in graph.variables:
                raise ValueError(f"duplicate variable {node.var_id!r}")
            graph.variables[node.var_id] = node

        for raw_f in data.get("factors", ()):
            factor = graph.add_table_factor(
                factor_id=raw_f["factor_id"],
                scope=raw_f["scope"],
                log_potentials=[
                    _float_from_json(x) for x in raw_f["log_potentials"]
                ],
                kind=raw_f.get("kind", "table"),
                metadata=raw_f.get("metadata", {}),
            )
            _ = factor
        return graph


def _connected_components(graph: FactorGraph) -> list[list[str]]:
    adj: dict[str, set[str]] = {vid: set() for vid in graph.variables}
    for factor in graph.factors.values():
        scope = factor.scope
        for i in range(len(scope)):
            for j in range(i + 1, len(scope)):
                adj[scope[i]].add(scope[j])
                adj[scope[j]].add(scope[i])

    visited: set[str] = set()
    components: list[list[str]] = []
    for vid in graph.variables:
        if vid in visited:
            continue
        stack = [vid]
        comp: list[str] = []
        visited.add(vid)
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in adj[cur]:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        components.append(comp)
    return components


def _factor_strides(cards: Sequence[int]) -> list[int]:
    strides = [1] * len(cards)
    for i in range(len(cards) - 2, -1, -1):
        strides[i] = strides[i + 1] * cards[i + 1]
    return strides


def exact_marginals(
    graph: FactorGraph,
    *,
    max_states: int = 4096,
) -> dict[str, list[float]]:
    """Compute exact normalized marginals by connected-component enumeration."""
    limit = _validate_int_range(max_states, "max_states", low=1, high=10_000_000)
    result: dict[str, list[float]] = {}

    for comp in _connected_components(graph):
        comp_set = set(comp)
        comp_cards = [graph.variables[v].cardinality for v in comp]
        total_states = math.prod(comp_cards)
        if total_states > limit:
            raise ValueError(
                f"component state space ({total_states}) exceeds max_states ({limit})"
            )

        comp_factors = [
            f for f in graph.factors.values() if f.scope[0] in comp_set
        ]
        var_pos = {v: idx for idx, v in enumerate(comp)}
        prior_lps = [
            _variable_prior_log_potentials(graph.variables[v]) for v in comp
        ]

        if not comp_factors:
            for v, lp in zip(comp, prior_lps):
                probs = _log_vector_to_probs(lp)
                if probs is None:
                    raise ValueError(
                        f"variable {v!r} has zero total prior probability"
                    )
                result[v] = probs
            continue

        compiled_factors = []
        for f in comp_factors:
            idxs = tuple(var_pos[v] for v in f.scope)
            f_cards = tuple(comp_cards[i] for i in idxs)
            strides = tuple(_factor_strides(f_cards))
            compiled_factors.append((idxs, strides, f.log_potentials))

        state_logs: list[list[list[float]]] = [
            [[] for _ in range(c)] for c in comp_cards
        ]

        ranges = [range(c) for c in comp_cards]
        for assignment in itertools.product(*ranges):
            lp = 0.0
            impossible = False
            for i, state in enumerate(assignment):
                pl = prior_lps[i][state]
                if pl == -math.inf:
                    impossible = True
                    break
                lp += pl
            if impossible:
                continue

            for idxs, strides, table in compiled_factors:
                flat = 0
                for pos, stride in zip(idxs, strides):
                    flat += assignment[pos] * stride
                fl = table[flat]
                if fl == -math.inf:
                    impossible = True
                    break
                lp += fl
            if impossible:
                continue

            for i, state in enumerate(assignment):
                state_logs[i][state].append(lp)

        for v, logs_per_state in zip(comp, state_logs):
            marg_lp = [logsumexp(bucket) for bucket in logs_per_state]
            probs = _log_vector_to_probs(marg_lp)
            if probs is None:
                raise ValueError(
                    f"component containing {v!r} has zero partition function"
                )
            result[v] = probs

    return result


@dataclass
class InferenceReceipt:
    """Receipt capturing belief propagation convergence and diagnostics."""

    schema_version: str = "BeliefInferenceReceiptV1"
    mode: str = "sum_product"
    converged: bool = False
    iterations: int = 0
    max_delta: float = 0.0
    bethe_free_energy: float = 0.0
    marginals: dict[str, list[float]] = field(default_factory=dict)
    map_assignment: dict[str, int] = field(default_factory=dict)
    kl_surprises: dict[str, float] = field(default_factory=dict)
    fallback_used: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "converged": self.converged,
            "iterations": self.iterations,
            "max_delta": self.max_delta,
            "bethe_free_energy": self.bethe_free_energy,
            "marginals": {k: list(v) for k, v in self.marginals.items()},
            "map_assignment": dict(self.map_assignment),
            "kl_surprises": dict(self.kl_surprises),
            "fallback_used": self.fallback_used,
        }


def _compute_bethe_free_energy(
    graph: FactorGraph,
    var_beliefs: Mapping[str, list[float]],
    var_to_factor_msgs: Mapping[tuple[str, str], list[float]],
) -> float:
    total = 0.0

    # Factor terms: sum_a sum_{x_a} b_a(x_a) * (log b_a(x_a) - log psi_a(x_a))
    for fid, factor in graph.factors.items():
        scope = factor.scope
        cards = [graph.variables[v].cardinality for v in scope]
        log_ba: list[float] = []
        for assignment in itertools.product(*(range(c) for c in cards)):
            flat = 0
            for state, card in zip(assignment, cards):
                flat = flat * card + state
            lp = factor.log_potentials[flat]
            if lp == -math.inf:
                log_ba.append(-math.inf)
                continue
            for vid, state in zip(scope, assignment):
                m = var_to_factor_msgs[(vid, fid)][state]
                if m == -math.inf:
                    lp = -math.inf
                    break
                lp += m
            log_ba.append(lp)

        ba = _log_vector_to_probs(log_ba)
        if ba is None:
            return 0.0
        for p, psi_lp in zip(ba, factor.log_potentials):
            if p <= 0.0:
                continue
            if psi_lp == -math.inf:
                return 0.0
            total += p * (math.log(p) - psi_lp)

    # Variable degrees
    degrees: dict[str, int] = {vid: 0 for vid in graph.variables}
    for factor in graph.factors.values():
        for vid in factor.scope:
            degrees[vid] += 1

    # Variable entropy & prior energy terms:
    # + sum_i (1 - d_i) sum_{x_i} b_i(x_i) log b_i(x_i)
    # - sum_i sum_{x_i} b_i(x_i) log psi_i(x_i)
    for vid, var in graph.variables.items():
        bi = var_beliefs[vid]
        deg = degrees[vid]
        prior_lp = _variable_prior_log_potentials(var)
        for p, plp in zip(bi, prior_lp):
            if p <= 0.0:
                continue
            total += (1.0 - deg) * p * math.log(p)
            if plp == -math.inf:
                return 0.0
            total -= p * plp

    if not math.isfinite(total):
        return 0.0
    return total


def _compute_kl_surprises(
    graph: FactorGraph,
    marginals: Mapping[str, list[float]],
    prior_marginals: Mapping[str, Sequence[float]] | None,
    threshold_bits: float,
) -> dict[str, float]:
    surprises: dict[str, float] = {}
    for vid, var in graph.variables.items():
        posterior = marginals[vid]
        if prior_marginals is not None and vid in prior_marginals:
            baseline = list(prior_marginals[vid])
        elif var.prior_log_potentials is not None:
            baseline = _variable_prior_probs(var)
        else:
            u = 1.0 / var.cardinality
            baseline = [u] * var.cardinality
        kl = kl_divergence_bits(posterior, baseline)
        if kl >= threshold_bits:
            surprises[vid] = kl
    return surprises


def _argmax(values: Sequence[float]) -> int:
    best_idx = 0
    best_val = values[0]
    for i in range(1, len(values)):
        if values[i] > best_val:
            best_val = values[i]
            best_idx = i
    return best_idx


def _compute_map_assignment(
    marginals: Mapping[str, list[float]],
) -> dict[str, int]:
    return {vid: _argmax(probs) for vid, probs in marginals.items()}


def _build_conservative_priors(graph: FactorGraph) -> dict[str, list[float]]:
    return {vid: _variable_prior_probs(var) for vid, var in graph.variables.items()}


def run_loopy_bp(
    graph: FactorGraph,
    *,
    mode: str = "sum_product",
    damping: float = 0.5,
    max_iter: int = 50,
    tol: float = 1e-4,
    exact_fallback_max_states: int = 0,
    prior_marginals: Mapping[str, Sequence[float]] | None = None,
    kl_surprise_threshold_bits: float = 0.25,
) -> InferenceReceipt:
    """Run log-domain damped Sum-Product or Max-Product Loopy BP."""
    if mode not in {"sum_product", "max_product"}:
        raise ValueError(
            f"mode must be 'sum_product' or 'max_product', got {mode!r}"
        )
    damp = _validate_finite(damping, "damping")
    if damp < 0.0 or damp >= 1.0:
        raise ValueError(f"damping must be in [0.0, 1.0), got {damp}")
    iters_limit = _validate_int_range(max_iter, "max_iter", low=1, high=1_000_000)
    tol_f = _validate_finite(tol, "tol")
    if tol_f < 0.0:
        raise ValueError(f"tol must be >= 0.0, got {tol_f}")
    fallback_limit = _validate_int_range(
        exact_fallback_max_states,
        "exact_fallback_max_states",
        low=0,
        high=10_000_000,
    )
    kl_thresh = _validate_finite(
        kl_surprise_threshold_bits, "kl_surprise_threshold_bits"
    )

    if not graph.variables:
        return InferenceReceipt(
            mode=mode,
            converged=True,
            iterations=0,
            max_delta=0.0,
            bethe_free_energy=0.0,
            marginals={},
            map_assignment={},
            kl_surprises={},
            fallback_used="none",
        )

    # Adjacency
    var_factors: dict[str, list[str]] = {vid: [] for vid in graph.variables}
    for fid, factor in graph.factors.items():
        for vid in factor.scope:
            var_factors[vid].append(fid)

    # Precompile factor assignments for fast message passing
    factor_assignments: dict[str, list[tuple[tuple[int, ...], float]]] = {}
    for fid, factor in graph.factors.items():
        cards = [graph.variables[v].cardinality for v in factor.scope]
        entries: list[tuple[tuple[int, ...], float]] = []
        for idx, assignment in enumerate(
            itertools.product(*(range(c) for c in cards))
        ):
            entries.append((assignment, factor.log_potentials[idx]))
        factor_assignments[fid] = entries

    # Initialize messages to uniform log potentials (0.0)
    f2v: dict[tuple[str, str], list[float]] = {}
    v2f: dict[tuple[str, str], list[float]] = {}
    for fid, factor in graph.factors.items():
        for vid in factor.scope:
            card = graph.variables[vid].cardinality
            f2v[(fid, vid)] = [0.0] * card
            v2f[(vid, fid)] = [0.0] * card

    prev_beliefs: dict[str, list[float]] = _build_conservative_priors(graph)
    cur_beliefs: dict[str, list[float]] = prev_beliefs
    converged = False
    invalid = False
    max_delta = 0.0
    iterations = 0

    for it in range(1, iters_limit + 1):
        iterations = it

        # 1. Variable -> Factor messages
        new_v2f: dict[tuple[str, str], list[float]] = {}
        for vid, var in graph.variables.items():
            prior_lp = _variable_prior_log_potentials(var)
            nbs = var_factors[vid]
            for fid in nbs:
                msg = list(prior_lp)
                for other_fid in nbs:
                    if other_fid == fid:
                        continue
                    incoming = f2v[(other_fid, vid)]
                    for s in range(var.cardinality):
                        if msg[s] == -math.inf or incoming[s] == -math.inf:
                            msg[s] = -math.inf
                        else:
                            msg[s] += incoming[s]
                norm_msg = _normalize_log_vector(msg, mode=mode)
                new_v2f[(vid, fid)] = _damp_log_message(
                    norm_msg, v2f[(vid, fid)], damp
                )

        # 2. Factor -> Variable messages
        new_f2v: dict[tuple[str, str], list[float]] = {}
        for fid, factor in graph.factors.items():
            scope = factor.scope
            entries = factor_assignments[fid]
            for target_pos, target_vid in enumerate(scope):
                target_card = graph.variables[target_vid].cardinality
                buckets: list[list[float]] = [[] for _ in range(target_card)]
                for assignment, lp in entries:
                    if lp == -math.inf:
                        continue
                    val = lp
                    impossible = False
                    for pos, vid in enumerate(scope):
                        if pos == target_pos:
                            continue
                        m = new_v2f[(vid, fid)][assignment[pos]]
                        if m == -math.inf:
                            impossible = True
                            break
                        val += m
                    if not impossible:
                        buckets[assignment[target_pos]].append(val)

                raw_msg: list[float] = []
                for b in buckets:
                    if not b:
                        raw_msg.append(-math.inf)
                    elif mode == "sum_product":
                        raw_msg.append(logsumexp(b))
                    else:
                        raw_msg.append(max(b))

                norm_msg = _normalize_log_vector(raw_msg, mode=mode)
                new_f2v[(fid, target_vid)] = _damp_log_message(
                    norm_msg, f2v[(fid, target_vid)], damp
                )

        v2f = new_v2f
        f2v = new_f2v

        # 3. Compute variable beliefs
        next_beliefs: dict[str, list[float]] = {}
        invalid = False
        for vid, var in graph.variables.items():
            b_lp = list(_variable_prior_log_potentials(var))
            for fid in var_factors[vid]:
                incoming = f2v[(fid, vid)]
                for s in range(var.cardinality):
                    if b_lp[s] == -math.inf or incoming[s] == -math.inf:
                        b_lp[s] = -math.inf
                    else:
                        b_lp[s] += incoming[s]
            probs = _log_vector_to_probs(b_lp)
            if probs is None:
                invalid = True
                break
            next_beliefs[vid] = probs

        if invalid:
            break

        # 4. Check convergence
        max_delta = 0.0
        for vid in graph.variables:
            for a, b in zip(prev_beliefs[vid], next_beliefs[vid]):
                d = abs(b - a)
                if d > max_delta:
                    max_delta = d

        cur_beliefs = next_beliefs
        prev_beliefs = next_beliefs

        if max_delta < tol_f:
            converged = True
            break

    if not invalid and converged:
        bethe = _compute_bethe_free_energy(graph, cur_beliefs, v2f)
        return InferenceReceipt(
            mode=mode,
            converged=True,
            iterations=iterations,
            max_delta=max_delta,
            bethe_free_energy=bethe,
            marginals=cur_beliefs,
            map_assignment=_compute_map_assignment(cur_beliefs),
            kl_surprises=_compute_kl_surprises(
                graph, cur_beliefs, prior_marginals, kl_thresh
            ),
            fallback_used="none",
        )

    # Non-convergent or invalid: try exact enumeration fallback if configured
    fallback_used = "conservative_prior"
    marginals: dict[str, list[float]]
    if fallback_limit > 0:
        try:
            marginals = exact_marginals(graph, max_states=fallback_limit)
            fallback_used = "exact_enumeration"
        except ValueError:
            marginals = _build_conservative_priors(graph)
            fallback_used = "conservative_prior"
    else:
        marginals = _build_conservative_priors(graph)
        fallback_used = "conservative_prior"

    bethe = (
        0.0
        if invalid
        else _compute_bethe_free_energy(graph, marginals, v2f)
    )
    return InferenceReceipt(
        mode=mode,
        converged=False,
        iterations=iterations,
        max_delta=max_delta if math.isfinite(max_delta) else 0.0,
        bethe_free_energy=bethe,
        marginals=marginals,
        map_assignment=_compute_map_assignment(marginals),
        kl_surprises=_compute_kl_surprises(
            graph, marginals, prior_marginals, kl_thresh
        ),
        fallback_used=fallback_used,
    )


__all__ = [
    "FactorGraph",
    "FactorNode",
    "InferenceReceipt",
    "VariableNode",
    "exact_marginals",
    "kl_divergence_bits",
    "logsumexp",
    "run_loopy_bp",
]
