"""Counterfactual Shapley credit assignment and THEMIS interventional auditing.

Pure Python 3.10+ stdlib implementation for:
- Validated workflow execution DAGs with fail-closed cycle detection
- Exact interventional Shapley values (subset memoized)
- Stratified-antithetic permutation Monte Carlo Shapley estimation
- THEMIS observational-vs-interventional consistency audits
- Safety-bounded skip candidate recommendations ("Learning What to Skip")
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import math
import random
from typing import Any

SHAPLEY_RECEIPT_SCHEMA = "CounterfactualShapleyReceiptV1"
THEMIS_AUDIT_SCHEMA = "THEMISConsistencyAuditV1"
SKIP_CANDIDATE_SCHEMA = "SkipCandidateV1"
SKIP_REPORT_SCHEMA = "SkipRecommendationReportV1"
DECISION_CONTRACT_SCHEMA = "DecisionContractV1"
DECISION_EFFECT_SCHEMA = "DecisionEffectV1"

DEFAULT_CONFIDENCE_Z = 1.959963984540054
DEFAULT_EXACT_THRESHOLD = 10
DEFAULT_NUM_PAIRS = 256
DEFAULT_SEED = 42
ORGAN_ID = "consolidation.counterfactual_shapley_credit"


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string, got {value!r}")
    return value


def _require_non_negative_finite(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number >= 0.0, got {value!r}")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{field_name} must be a finite number >= 0.0, got {value!r}")
    return result


def _require_finite(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field_name} must be a finite number, got {value!r}")
    return result


def _confidence_level_from_z(confidence_z: float) -> float:
    return math.erf(confidence_z / math.sqrt(2.0))


@dataclass(frozen=True)
class ExecutionStep:
    """Single step in a workflow execution DAG."""

    step_id: str
    organ_id: str
    cost_ms: float = 0.0
    cost_usd: float = 0.0
    dependencies: tuple[str, ...] = ()
    critical_protected: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        step_id = _require_non_empty_str(self.step_id, "step_id")
        organ_id = _require_non_empty_str(self.organ_id, "organ_id")
        cost_ms = _require_non_negative_finite(self.cost_ms, "cost_ms")
        cost_usd = _require_non_negative_finite(self.cost_usd, "cost_usd")

        seen_deps: set[str] = set()
        normalized_deps: list[str] = []
        for dep in self.dependencies:
            dep_str = _require_non_empty_str(dep, "dependency")
            if dep_str not in seen_deps:
                seen_deps.add(dep_str)
                normalized_deps.append(dep_str)

        object.__setattr__(self, "step_id", step_id)
        object.__setattr__(self, "organ_id", organ_id)
        object.__setattr__(self, "cost_ms", cost_ms)
        object.__setattr__(self, "cost_usd", cost_usd)
        object.__setattr__(self, "dependencies", tuple(normalized_deps))
        object.__setattr__(self, "critical_protected", bool(self.critical_protected))
        object.__setattr__(self, "metadata", dict(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "organ_id": self.organ_id,
            "cost_ms": self.cost_ms,
            "cost_usd": self.cost_usd,
            "dependencies": list(self.dependencies),
            "critical_protected": self.critical_protected,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExecutionStep:
        return cls(
            step_id=data["step_id"],
            organ_id=data["organ_id"],
            cost_ms=data.get("cost_ms", 0.0),
            cost_usd=data.get("cost_usd", 0.0),
            dependencies=tuple(data.get("dependencies", ())),
            critical_protected=bool(data.get("critical_protected", False)),
            metadata=dict(data.get("metadata", {})),
        )


class WorkflowExecutionDAG:
    """Fail-closed directed acyclic graph of workflow execution steps."""

    def __init__(self, steps: Sequence[ExecutionStep]) -> None:
        self._steps_by_id: dict[str, ExecutionStep] = {}
        ordered_steps: list[ExecutionStep] = []

        for step in steps:
            if not isinstance(step, ExecutionStep):
                raise TypeError(f"Expected ExecutionStep, got {type(step).__name__}")
            if step.step_id in self._steps_by_id:
                raise ValueError(f"Duplicate step_id in workflow DAG: {step.step_id!r}")
            self._steps_by_id[step.step_id] = step
            ordered_steps.append(step)

        self._steps: tuple[ExecutionStep, ...] = tuple(ordered_steps)
        self._step_ids: tuple[str, ...] = tuple(s.step_id for s in self._steps)

        # Validate dependency references and self-loops.
        dependents: dict[str, list[str]] = {sid: [] for sid in self._step_ids}
        indegree: dict[str, int] = {sid: 0 for sid in self._step_ids}

        for step in self._steps:
            for dep in step.dependencies:
                if dep not in self._steps_by_id:
                    raise ValueError(
                        f"Unknown dependency {dep!r} referenced by step {step.step_id!r}"
                    )
                if dep == step.step_id:
                    raise ValueError(
                        f"Workflow DAG contains a cycle: {step.step_id} -> {step.step_id}"
                    )
                dependents[dep].append(step.step_id)
                indegree[step.step_id] += 1

        # Kahn's topological sort for fail-closed cycle detection.
        queue: deque[str] = deque(sid for sid in self._step_ids if indegree[sid] == 0)
        topo: list[str] = []
        while queue:
            current = queue.popleft()
            topo.append(current)
            for nxt in dependents[current]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)

        if len(topo) != len(self._step_ids):
            cycle_nodes = [sid for sid in self._step_ids if indegree[sid] > 0]
            raise ValueError(
                f"Workflow DAG contains a cycle: {', '.join(cycle_nodes)}"
            )

        self._topo_order: tuple[str, ...] = tuple(topo)

        # Precompute transitive dependency sets in topological order.
        transitive: dict[str, frozenset[str]] = {}
        for sid in self._topo_order:
            deps_set: set[str] = set()
            for dep in self._steps_by_id[sid].dependencies:
                deps_set.add(dep)
                deps_set.update(transitive[dep])
            transitive[sid] = frozenset(deps_set)
        self._transitive_deps: dict[str, frozenset[str]] = transitive

    @property
    def steps(self) -> tuple[ExecutionStep, ...]:
        return self._steps

    @property
    def step_ids(self) -> tuple[str, ...]:
        return self._step_ids

    def get_step(self, step_id: str) -> ExecutionStep:
        return self._steps_by_id[step_id]

    def topological_order(self) -> list[str]:
        return list(self._topo_order)

    def effective_coalition(
        self,
        coalition: Iterable[str],
        *,
        cascade_dependencies: bool = False,
    ) -> frozenset[str]:
        members: set[str] = set()
        for sid in coalition:
            if sid not in self._steps_by_id:
                raise ValueError(f"Unknown step_id in coalition: {sid!r}")
            members.add(sid)

        if not cascade_dependencies:
            return frozenset(members)

        return frozenset(
            sid for sid in members if self._transitive_deps[sid].issubset(members)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "steps": [step.to_dict() for step in self._steps],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowExecutionDAG:
        raw_steps = data.get("steps", ())
        return cls([ExecutionStep.from_dict(item) for item in raw_steps])


@dataclass(frozen=True)
class ShapleyStepAttribution:
    """Shapley value, confidence interval, and cost-adjusted utility for one step."""

    step_id: str
    organ_id: str
    shapley_value: float
    std_error: float
    ci_low: float
    ci_high: float
    cost_ms: float
    cost_usd: float
    cost_penalty: float
    net_utility: float
    net_utility_ci_low: float
    net_utility_ci_high: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "organ_id": self.organ_id,
            "shapley_value": self.shapley_value,
            "std_error": self.std_error,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "cost_ms": self.cost_ms,
            "cost_usd": self.cost_usd,
            "cost_penalty": self.cost_penalty,
            "net_utility": self.net_utility,
            "net_utility_ci_low": self.net_utility_ci_low,
            "net_utility_ci_high": self.net_utility_ci_high,
        }


@dataclass(frozen=True)
class ShapleyCreditReceipt:
    """Receipt produced by exact or stratified-antithetic MC Shapley computation."""

    method: str
    num_steps: int
    grand_coalition_value: float
    empty_coalition_value: float
    efficiency_gap: float
    attributions: dict[str, ShapleyStepAttribution]
    samples_used: int
    seed: int | None
    confidence_level: float = 0.95
    schema_version: str = SHAPLEY_RECEIPT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "method": self.method,
            "num_steps": self.num_steps,
            "grand_coalition_value": self.grand_coalition_value,
            "empty_coalition_value": self.empty_coalition_value,
            "efficiency_gap": self.efficiency_gap,
            "attributions": {
                sid: attr.to_dict() for sid, attr in self.attributions.items()
            },
            "samples_used": self.samples_used,
            "seed": self.seed,
            "confidence_level": self.confidence_level,
        }


@dataclass(frozen=True)
class THEMISStepAudit:
    """Per-step observational-vs-interventional consistency audit."""

    step_id: str
    organ_id: str
    shapley_value: float
    observational_lift: float | None
    present_count: int
    absent_count: int
    confounding_gap: float | None
    bystander_inflated: bool
    sign_reversed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "organ_id": self.organ_id,
            "shapley_value": self.shapley_value,
            "observational_lift": self.observational_lift,
            "present_count": self.present_count,
            "absent_count": self.absent_count,
            "confounding_gap": self.confounding_gap,
            "bystander_inflated": self.bystander_inflated,
            "sign_reversed": self.sign_reversed,
        }


@dataclass(frozen=True)
class THEMISAuditReceipt:
    """Aggregate THEMIS consistency audit receipt."""

    inflation_threshold: float
    step_audits: dict[str, THEMISStepAudit]
    flagged_bystanders: list[str]
    flagged_reversals: list[str]
    consistent: bool
    schema_version: str = THEMIS_AUDIT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "inflation_threshold": self.inflation_threshold,
            "step_audits": {
                sid: audit.to_dict() for sid, audit in self.step_audits.items()
            },
            "flagged_bystanders": list(self.flagged_bystanders),
            "flagged_reversals": list(self.flagged_reversals),
            "consistent": self.consistent,
        }


@dataclass(frozen=True)
class SkipCandidateV1:
    """Recommendation to skip a redundant, harmful, or negative-utility step."""

    step_id: str
    organ_id: str
    shapley_value: float
    ci_high: float
    net_utility: float
    net_utility_ci_high: float
    reason: str
    confidence_bounded: bool
    estimated_savings_ms: float
    estimated_savings_usd: float
    schema_version: str = SKIP_CANDIDATE_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "step_id": self.step_id,
            "organ_id": self.organ_id,
            "shapley_value": self.shapley_value,
            "ci_high": self.ci_high,
            "net_utility": self.net_utility,
            "net_utility_ci_high": self.net_utility_ci_high,
            "reason": self.reason,
            "confidence_bounded": self.confidence_bounded,
            "estimated_savings_ms": self.estimated_savings_ms,
            "estimated_savings_usd": self.estimated_savings_usd,
        }


@dataclass(frozen=True)
class SkipRecommendationReport:
    """Decision-gated report of skip candidates, bottlenecks, and uncertain steps."""

    skip_candidates: list[SkipCandidateV1]
    protected_bottlenecks: list[str]
    uncertain_steps: list[str]
    total_estimated_savings_ms: float
    total_estimated_savings_usd: float
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    schema_version: str = SKIP_REPORT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "skip_candidates": [cand.to_dict() for cand in self.skip_candidates],
            "protected_bottlenecks": list(self.protected_bottlenecks),
            "uncertain_steps": list(self.uncertain_steps),
            "total_estimated_savings_ms": self.total_estimated_savings_ms,
            "total_estimated_savings_usd": self.total_estimated_savings_usd,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


def _normalize_dag(
    steps: WorkflowExecutionDAG | Sequence[ExecutionStep],
) -> WorkflowExecutionDAG:
    if isinstance(steps, WorkflowExecutionDAG):
        return steps
    return WorkflowExecutionDAG(steps)


def _canonical_table_key(key: frozenset[str] | str) -> frozenset[str]:
    if isinstance(key, frozenset):
        return frozenset(str(item) for item in key)
    if isinstance(key, str):
        parts = [part.strip() for part in key.split(",") if part.strip()]
        return frozenset(parts)
    raise TypeError(
        f"Table key must be frozenset[str] or canonical comma-separated str, got {type(key).__name__}"
    )


def value_oracle_from_table(
    table: Mapping[frozenset[str], float] | Mapping[str, float],
    *,
    default: float = 0.0,
) -> Callable[[frozenset[str]], float]:
    """Build a coalition value oracle from a lookup table.

    Accepts ``frozenset[str]`` keys or canonical comma-separated sorted string
    keys (e.g. ``""``, ``"a"``, ``"a,b"``).
    """
    default_val = _require_finite(default, "default")
    normalized: dict[frozenset[str], float] = {}
    for raw_key, raw_val in table.items():
        coalition_key = _canonical_table_key(raw_key)
        normalized[coalition_key] = _require_finite(raw_val, f"table[{raw_key!r}]")

    def oracle(coalition: frozenset[str]) -> float:
        return normalized.get(frozenset(coalition), default_val)

    return oracle


def _build_attribution(
    step: ExecutionStep,
    shapley_value: float,
    std_error: float,
    ci_low: float,
    ci_high: float,
    *,
    cost_weight_usd: float,
    cost_weight_ms: float,
) -> ShapleyStepAttribution:
    shapley_value = _require_finite(shapley_value, f"shapley_value[{step.step_id!r}]")
    std_error = _require_non_negative_finite(std_error, f"std_error[{step.step_id!r}]")
    ci_low = _require_finite(ci_low, f"ci_low[{step.step_id!r}]")
    ci_high = _require_finite(ci_high, f"ci_high[{step.step_id!r}]")
    cost_penalty = _require_finite(
        cost_weight_usd * step.cost_usd + cost_weight_ms * step.cost_ms,
        f"cost_penalty[{step.step_id!r}]",
    )
    net_utility = _require_finite(shapley_value - cost_penalty, f"net_utility[{step.step_id!r}]")
    net_utility_ci_low = _require_finite(
        ci_low - cost_penalty, f"net_utility_ci_low[{step.step_id!r}]"
    )
    net_utility_ci_high = _require_finite(
        ci_high - cost_penalty, f"net_utility_ci_high[{step.step_id!r}]"
    )
    return ShapleyStepAttribution(
        step_id=step.step_id,
        organ_id=step.organ_id,
        shapley_value=shapley_value,
        std_error=std_error,
        ci_low=ci_low,
        ci_high=ci_high,
        cost_ms=step.cost_ms,
        cost_usd=step.cost_usd,
        cost_penalty=cost_penalty,
        net_utility=net_utility,
        net_utility_ci_low=net_utility_ci_low,
        net_utility_ci_high=net_utility_ci_high,
    )


def exact_interventional_shapley(
    steps: WorkflowExecutionDAG | Sequence[ExecutionStep],
    value_oracle: Callable[[frozenset[str]], float],
    *,
    max_exact_n: int = DEFAULT_EXACT_THRESHOLD,
    cost_weight_usd: float = 0.0,
    cost_weight_ms: float = 0.0,
    cascade_dependencies: bool = False,
) -> ShapleyCreditReceipt:
    """Compute exact interventional Shapley values via memoized subset enumeration."""
    dag = _normalize_dag(steps)
    ids = dag.step_ids
    n = len(ids)
    if n == 0:
        raise ValueError("Cannot compute Shapley values for an empty workflow.")
    if n > max_exact_n:
        raise ValueError(
            f"Workflow has {n} steps, exceeding max_exact_n={max_exact_n}. "
            "Use amortized_antithetic_shapley or compute_interventional_shapley."
        )
    w_usd = _require_non_negative_finite(cost_weight_usd, "cost_weight_usd")
    w_ms = _require_non_negative_finite(cost_weight_ms, "cost_weight_ms")

    num_subsets = 1 << n
    oracle_cache: dict[frozenset[str], float] = {}
    subset_values = [0.0] * num_subsets

    for mask in range(num_subsets):
        raw = frozenset(ids[i] for i in range(n) if mask & (1 << i))
        eff = dag.effective_coalition(raw, cascade_dependencies=cascade_dependencies)
        if eff not in oracle_cache:
            oracle_cache[eff] = _require_finite(
                value_oracle(eff), f"value_oracle({sorted(eff)!r})"
            )
        subset_values[mask] = oracle_cache[eff]

    factorials = [math.factorial(k) for k in range(n + 1)]
    n_fact = factorials[n]
    weights = [factorials[s] * factorials[n - s - 1] / n_fact for s in range(n)]

    attributions: dict[str, ShapleyStepAttribution] = {}
    phi_values: list[float] = []

    for i, sid in enumerate(ids):
        bit = 1 << i
        terms: list[float] = []
        for mask in range(num_subsets):
            if mask & bit:
                continue
            s_size = mask.bit_count()
            marginal = subset_values[mask | bit] - subset_values[mask]
            terms.append(weights[s_size] * marginal)
        phi_i = math.fsum(terms)
        phi_values.append(phi_i)
        step = dag.get_step(sid)
        attributions[sid] = _build_attribution(
            step,
            phi_i,
            0.0,
            phi_i,
            phi_i,
            cost_weight_usd=w_usd,
            cost_weight_ms=w_ms,
        )

    grand_val = subset_values[num_subsets - 1]
    empty_val = subset_values[0]
    efficiency_gap = abs(math.fsum(phi_values) - (grand_val - empty_val))

    return ShapleyCreditReceipt(
        method="exact",
        num_steps=n,
        grand_coalition_value=grand_val,
        empty_coalition_value=empty_val,
        efficiency_gap=efficiency_gap,
        attributions=attributions,
        samples_used=num_subsets,
        seed=None,
        confidence_level=1.0,
    )


def amortized_antithetic_shapley(
    steps: WorkflowExecutionDAG | Sequence[ExecutionStep],
    value_oracle: Callable[[frozenset[str]], float],
    *,
    num_pairs: int = DEFAULT_NUM_PAIRS,
    seed: int = DEFAULT_SEED,
    confidence_z: float = DEFAULT_CONFIDENCE_Z,
    normalize_efficiency: bool = True,
    cost_weight_usd: float = 0.0,
    cost_weight_ms: float = 0.0,
    cascade_dependencies: bool = False,
) -> ShapleyCreditReceipt:
    """Estimate interventional Shapley values via stratified-antithetic permutation MC."""
    dag = _normalize_dag(steps)
    ids = list(dag.step_ids)
    n = len(ids)
    if n == 0:
        raise ValueError("Cannot compute Shapley values for an empty workflow.")
    if isinstance(num_pairs, bool) or not isinstance(num_pairs, int) or num_pairs < 1:
        raise ValueError(f"num_pairs must be an integer >= 1, got {num_pairs!r}")
    z_val = _require_finite(confidence_z, "confidence_z")
    if z_val <= 0.0:
        raise ValueError(f"confidence_z must be > 0.0, got {confidence_z!r}")
    w_usd = _require_non_negative_finite(cost_weight_usd, "cost_weight_usd")
    w_ms = _require_non_negative_finite(cost_weight_ms, "cost_weight_ms")

    oracle_cache: dict[frozenset[str], float] = {}

    def eval_coalition(coalition: frozenset[str]) -> float:
        eff = dag.effective_coalition(coalition, cascade_dependencies=cascade_dependencies)
        if eff not in oracle_cache:
            oracle_cache[eff] = _require_finite(
                value_oracle(eff), f"value_oracle({sorted(eff)!r})"
            )
        return oracle_cache[eff]

    empty_val = eval_coalition(frozenset())
    grand_val = eval_coalition(frozenset(ids))

    rng = random.Random(seed)
    pair_samples: dict[str, list[float]] = {sid: [] for sid in ids}

    for m in range(num_pairs):
        start_idx = m % n
        start_item = ids[start_idx]
        rest = ids[:start_idx] + ids[start_idx + 1 :]
        rng.shuffle(rest)
        perm = [start_item] + rest
        perm_rev = list(reversed(perm))

        delta_fwd: dict[str, float] = {}
        cur: frozenset[str] = frozenset()
        cur_val = empty_val
        for sid in perm:
            nxt = cur | {sid}
            nxt_val = eval_coalition(nxt)
            delta_fwd[sid] = nxt_val - cur_val
            cur = nxt
            cur_val = nxt_val

        delta_rev: dict[str, float] = {}
        cur = frozenset()
        cur_val = empty_val
        for sid in perm_rev:
            nxt = cur | {sid}
            nxt_val = eval_coalition(nxt)
            delta_rev[sid] = nxt_val - cur_val
            cur = nxt
            cur_val = nxt_val

        for sid in ids:
            pair_samples[sid].append(0.5 * (delta_fwd[sid] + delta_rev[sid]))

    means: dict[str, float] = {}
    std_errors: dict[str, float] = {}
    for sid in ids:
        xs = pair_samples[sid]
        mean_i = math.fsum(xs) / num_pairs
        means[sid] = mean_i
        if num_pairs > 1:
            var_i = math.fsum((x - mean_i) ** 2 for x in xs) / (num_pairs - 1)
            std_errors[sid] = math.sqrt(var_i / num_pairs)
        else:
            std_errors[sid] = 0.0

    target = grand_val - empty_val
    if normalize_efficiency:
        shift = (target - math.fsum(means.values())) / n
        for sid in ids:
            means[sid] += shift

    attributions: dict[str, ShapleyStepAttribution] = {}
    for sid in ids:
        phi_i = means[sid]
        se_i = std_errors[sid]
        half_width = z_val * se_i
        ci_low = phi_i - half_width
        ci_high = phi_i + half_width
        step = dag.get_step(sid)
        attributions[sid] = _build_attribution(
            step,
            phi_i,
            se_i,
            ci_low,
            ci_high,
            cost_weight_usd=w_usd,
            cost_weight_ms=w_ms,
        )

    efficiency_gap = abs(math.fsum(means.values()) - target)

    return ShapleyCreditReceipt(
        method="stratified_antithetic_mc",
        num_steps=n,
        grand_coalition_value=grand_val,
        empty_coalition_value=empty_val,
        efficiency_gap=efficiency_gap,
        attributions=attributions,
        samples_used=2 * num_pairs,
        seed=seed,
        confidence_level=_confidence_level_from_z(z_val),
    )


def compute_interventional_shapley(
    steps: WorkflowExecutionDAG | Sequence[ExecutionStep],
    value_oracle: Callable[[frozenset[str]], float],
    *,
    exact_threshold: int = DEFAULT_EXACT_THRESHOLD,
    num_pairs: int = DEFAULT_NUM_PAIRS,
    seed: int = DEFAULT_SEED,
    confidence_z: float = DEFAULT_CONFIDENCE_Z,
    normalize_efficiency: bool = True,
    cost_weight_usd: float = 0.0,
    cost_weight_ms: float = 0.0,
    cascade_dependencies: bool = False,
) -> ShapleyCreditReceipt:
    """Dispatch to exact Shapley for small DAGs and stratified-antithetic MC for larger ones."""
    dag = _normalize_dag(steps)
    if len(dag.step_ids) <= exact_threshold:
        return exact_interventional_shapley(
            dag,
            value_oracle,
            max_exact_n=exact_threshold,
            cost_weight_usd=cost_weight_usd,
            cost_weight_ms=cost_weight_ms,
            cascade_dependencies=cascade_dependencies,
        )
    return amortized_antithetic_shapley(
        dag,
        value_oracle,
        num_pairs=num_pairs,
        seed=seed,
        confidence_z=confidence_z,
        normalize_efficiency=normalize_efficiency,
        cost_weight_usd=cost_weight_usd,
        cost_weight_ms=cost_weight_ms,
        cascade_dependencies=cascade_dependencies,
    )


def audit_themis_consistency(
    shapley_receipt: ShapleyCreditReceipt,
    observational_outcomes: Sequence[Mapping[str, Any]],
    *,
    inflation_threshold: float = 0.15,
    reversal_tol: float = 1e-6,
) -> THEMISAuditReceipt:
    """Audit interventional Shapley attributions against naive observational lift."""
    threshold = _require_non_negative_finite(inflation_threshold, "inflation_threshold")
    tol = _require_non_negative_finite(reversal_tol, "reversal_tol")

    parsed: list[tuple[frozenset[str], float]] = []
    for obs in observational_outcomes:
        active = obs.get("active_steps")
        if active is None:
            active = obs.get("steps", ())
        outcome = _require_finite(obs["outcome"], "observation.outcome")
        parsed.append((frozenset(active), outcome))

    step_audits: dict[str, THEMISStepAudit] = {}
    flagged_bystanders: list[str] = []
    flagged_reversals: list[str] = []

    for sid, attr in shapley_receipt.attributions.items():
        phi = _require_finite(attr.shapley_value, f"attributions[{sid!r}].shapley_value")
        present_outcomes = [y for active, y in parsed if sid in active]
        absent_outcomes = [y for active, y in parsed if sid not in active]
        present_count = len(present_outcomes)
        absent_count = len(absent_outcomes)

        if present_count > 0 and absent_count > 0:
            obs_lift: float | None = (
                math.fsum(present_outcomes) / present_count
                - math.fsum(absent_outcomes) / absent_count
            )
            confounding_gap: float | None = obs_lift - phi
        else:
            obs_lift = None
            confounding_gap = None

        bystander_inflated = confounding_gap is not None and confounding_gap > threshold
        sign_reversed = obs_lift is not None and (
            (obs_lift > tol and phi < -tol)
            or (obs_lift < -tol and phi > tol)
        )

        if bystander_inflated:
            flagged_bystanders.append(sid)
        if sign_reversed:
            flagged_reversals.append(sid)

        step_audits[sid] = THEMISStepAudit(
            step_id=sid,
            organ_id=attr.organ_id,
            shapley_value=attr.shapley_value,
            observational_lift=obs_lift,
            present_count=present_count,
            absent_count=absent_count,
            confounding_gap=confounding_gap,
            bystander_inflated=bystander_inflated,
            sign_reversed=sign_reversed,
        )

    consistent = (not flagged_bystanders) and (not flagged_reversals)
    return THEMISAuditReceipt(
        inflation_threshold=threshold,
        step_audits=step_audits,
        flagged_bystanders=flagged_bystanders,
        flagged_reversals=flagged_reversals,
        consistent=consistent,
    )


def recommend_skip_candidates(
    shapley_receipt: ShapleyCreditReceipt,
    steps: WorkflowExecutionDAG | Sequence[ExecutionStep],
    *,
    zero_tol: float = 1e-9,
    require_ci_upper_nonpositive: bool = True,
    protect_positive_shapley: bool = True,
    emit_receipt: bool = True,
) -> SkipRecommendationReport:
    """Identify safe-to-skip steps while protecting critical causal bottlenecks."""
    dag = _normalize_dag(steps)
    tol = _require_non_negative_finite(zero_tol, "zero_tol")

    skip_candidates: list[SkipCandidateV1] = []
    protected_bottlenecks: list[str] = []
    uncertain_steps: list[str] = []

    for sid in dag.step_ids:
        step = dag.get_step(sid)
        if sid not in shapley_receipt.attributions:
            uncertain_steps.append(sid)
            continue
        attr = shapley_receipt.attributions[sid]
        _require_finite(attr.shapley_value, f"attributions[{sid!r}].shapley_value")
        _require_finite(attr.ci_high, f"attributions[{sid!r}].ci_high")
        _require_finite(attr.net_utility, f"attributions[{sid!r}].net_utility")
        _require_finite(attr.net_utility_ci_high, f"attributions[{sid!r}].net_utility_ci_high")

        if step.critical_protected:
            protected_bottlenecks.append(sid)
            continue

        if attr.shapley_value > tol:
            if (
                protect_positive_shapley
                or attr.net_utility >= -tol
                or (require_ci_upper_nonpositive and attr.net_utility_ci_high > tol)
            ):
                protected_bottlenecks.append(sid)
            else:
                skip_candidates.append(
                    SkipCandidateV1(
                        step_id=sid,
                        organ_id=step.organ_id,
                        shapley_value=attr.shapley_value,
                        ci_high=attr.ci_high,
                        net_utility=attr.net_utility,
                        net_utility_ci_high=attr.net_utility_ci_high,
                        reason="negative_net_utility",
                        confidence_bounded=attr.net_utility_ci_high <= tol,
                        estimated_savings_ms=step.cost_ms,
                        estimated_savings_usd=step.cost_usd,
                    )
                )
        elif attr.shapley_value < -tol:
            if not require_ci_upper_nonpositive or attr.ci_high <= tol:
                skip_candidates.append(
                    SkipCandidateV1(
                        step_id=sid,
                        organ_id=step.organ_id,
                        shapley_value=attr.shapley_value,
                        ci_high=attr.ci_high,
                        net_utility=attr.net_utility,
                        net_utility_ci_high=attr.net_utility_ci_high,
                        reason="harmful_negative_credit",
                        confidence_bounded=attr.ci_high <= tol,
                        estimated_savings_ms=step.cost_ms,
                        estimated_savings_usd=step.cost_usd,
                    )
                )
            else:
                uncertain_steps.append(sid)
        else:
            if not require_ci_upper_nonpositive or attr.ci_high <= tol:
                skip_candidates.append(
                    SkipCandidateV1(
                        step_id=sid,
                        organ_id=step.organ_id,
                        shapley_value=attr.shapley_value,
                        ci_high=attr.ci_high,
                        net_utility=attr.net_utility,
                        net_utility_ci_high=attr.net_utility_ci_high,
                        reason="redundant_zero_credit",
                        confidence_bounded=attr.ci_high <= tol,
                        estimated_savings_ms=step.cost_ms,
                        estimated_savings_usd=step.cost_usd,
                    )
                )
            else:
                uncertain_steps.append(sid)

    total_savings_ms = math.fsum(c.estimated_savings_ms for c in skip_candidates)
    total_savings_usd = math.fsum(c.estimated_savings_usd for c in skip_candidates)

    decision_contract: dict[str, Any] = {
        "schema_version": DECISION_CONTRACT_SCHEMA,
        "producer_id": ORGAN_ID,
        "identified_consumer": "workflow_scheduler",
        "activation_mechanism": "skip_candidate_recommendation",
        "default_on": True,
        "protect_positive_shapley": protect_positive_shapley,
        "require_ci_upper_nonpositive": require_ci_upper_nonpositive,
    }
    decision_effect: dict[str, Any] = {
        "schema_version": DECISION_EFFECT_SCHEMA,
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if skip_candidates else "INVOKED",
        "behavioral_delta": {
            "changed": bool(skip_candidates),
            "before": f"{len(dag.step_ids)} active steps",
            "after": f"{len(dag.step_ids) - len(skip_candidates)} active steps",
            "skip_step_ids": [c.step_id for c in skip_candidates],
            "protected_step_ids": list(protected_bottlenecks),
        },
    }

    if emit_receipt:
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            record_organ_activation(
                ORGAN_ID,
                phase="consolidation",
                invoked=True,
                effective=bool(skip_candidates),
                latency_ms=0.0,
                cost_usd_saved=total_savings_usd,
                detail={
                    "skip_count": len(skip_candidates),
                    "protected_count": len(protected_bottlenecks),
                    "uncertain_count": len(uncertain_steps),
                    "estimated_savings_ms": total_savings_ms,
                },
                decision_contract=decision_contract,
                decision_effect=decision_effect,
            )
        except Exception:
            pass

    return SkipRecommendationReport(
        skip_candidates=skip_candidates,
        protected_bottlenecks=protected_bottlenecks,
        uncertain_steps=uncertain_steps,
        total_estimated_savings_ms=total_savings_ms,
        total_estimated_savings_usd=total_savings_usd,
        decision_contract=decision_contract,
        decision_effect=decision_effect,
    )


def build_canonical_skip_workflow() -> tuple[
    WorkflowExecutionDAG,
    Callable[[frozenset[str]], float],
    list[dict[str, Any]],
]:
    """Build a canonical 5-step workflow demonstrating Shapley credit and confounding.

    Contains:
    - ``causal_bottleneck``: critical causal bottleneck (phi > 0, critical_protected)
    - ``helper_a`` & ``helper_b``: symmetric helper steps (phi_a == phi_b > 0)
    - ``redundant_bystander``: null player (phi == 0.0) confounded to look positive
    - ``harmful_step``: negative-credit step (phi < 0)
    """
    steps = [
        ExecutionStep(
            step_id="causal_bottleneck",
            organ_id="planner.core",
            cost_ms=120.0,
            cost_usd=0.02,
            critical_protected=True,
        ),
        ExecutionStep(
            step_id="helper_a",
            organ_id="verifier.alpha",
            cost_ms=40.0,
            cost_usd=0.005,
            dependencies=("causal_bottleneck",),
        ),
        ExecutionStep(
            step_id="helper_b",
            organ_id="verifier.beta",
            cost_ms=40.0,
            cost_usd=0.005,
            dependencies=("causal_bottleneck",),
        ),
        ExecutionStep(
            step_id="redundant_bystander",
            organ_id="telemetry.echo",
            cost_ms=80.0,
            cost_usd=0.01,
        ),
        ExecutionStep(
            step_id="harmful_step",
            organ_id="noise.injector",
            cost_ms=60.0,
            cost_usd=0.015,
        ),
    ]
    dag = WorkflowExecutionDAG(steps)

    def value_oracle(coalition: frozenset[str]) -> float:
        score = 0.0
        if "causal_bottleneck" in coalition:
            score += 1.0
        has_a = "helper_a" in coalition
        has_b = "helper_b" in coalition
        if has_a:
            score += 0.4
        if has_b:
            score += 0.4
        if has_a and has_b:
            score += 0.2
        if "harmful_step" in coalition:
            score -= 0.3
        # redundant_bystander always contributes 0.0
        return score

    # Observational data strongly correlates redundant_bystander with the
    # successful runs (confounding), while causal_bottleneck drives the outcome.
    observational_outcomes: list[dict[str, Any]] = [
        {"active_steps": ["causal_bottleneck", "helper_a", "helper_b", "redundant_bystander"], "outcome": 2.0},
        {"active_steps": ["causal_bottleneck", "helper_a", "redundant_bystander"], "outcome": 1.4},
        {"active_steps": ["causal_bottleneck", "helper_b", "redundant_bystander"], "outcome": 1.4},
        {"active_steps": ["causal_bottleneck", "redundant_bystander"], "outcome": 1.0},
        {"active_steps": ["helper_a", "harmful_step"], "outcome": 0.1},
        {"active_steps": ["helper_b", "harmful_step"], "outcome": 0.1},
        {"active_steps": ["harmful_step"], "outcome": -0.3},
        {"active_steps": [], "outcome": 0.0},
    ]

    return dag, value_oracle, observational_outcomes


__all__ = [
    "DECISION_CONTRACT_SCHEMA",
    "DECISION_EFFECT_SCHEMA",
    "ExecutionStep",
    "SHAPLEY_RECEIPT_SCHEMA",
    "SKIP_CANDIDATE_SCHEMA",
    "SKIP_REPORT_SCHEMA",
    "ShapleyCreditReceipt",
    "ShapleyStepAttribution",
    "SkipCandidateV1",
    "SkipRecommendationReport",
    "THEMISAuditReceipt",
    "THEMISStepAudit",
    "THEMIS_AUDIT_SCHEMA",
    "WorkflowExecutionDAG",
    "amortized_antithetic_shapley",
    "audit_themis_consistency",
    "build_canonical_skip_workflow",
    "compute_interventional_shapley",
    "exact_interventional_shapley",
    "recommend_skip_candidates",
    "value_oracle_from_table",
]
