"""Salsa-style read-set memoization (Tier 1) and LuaJIT-style guarded traces (Tier 2).

Provides:
- ReadSetMemoGraph: transitive partial invalidation with early-cutoff and backdating.
- GuardedTrace: IRT_GUARD pre-checks with SNAP side-exit bailout to a T4 fallback.
- run_stack_descent_ablation: deterministic falsification benchmark comparing
  Baseline A (all T4), C2 (T4 -> T2 + T1 Salsa with guard bailout), and
  C3 (unguarded T2).
"""

from __future__ import annotations

import copy
import math
import random
import tempfile
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveTraceLedger,
    CognitiveTraceRecord,
    canonical_digest,
    safe_exc_str,
)

# ---------------------------------------------------------------------------
# Tier 1: Salsa-style Read-Set Memoization Graph
# ---------------------------------------------------------------------------


@dataclass
class _MemoNode:
    node_id: str
    read_set: tuple[str, ...]
    compute_fn: Callable[[dict[str, Any]], Any]
    dirty: bool = True
    has_value: bool = False
    value: Any = None
    output_digest: str | None = None
    last_read_digest: str | None = None
    recompute_count: int = 0
    cache_hits: int = 0
    early_cutoffs: int = 0
    backdated_count: int = 0


class ReadSetMemoGraph:
    """Dependency graph with Salsa-style early-cutoff and transitive invalidation."""

    def __init__(self) -> None:
        self._inputs: dict[str, Any] = {}
        self._input_digests: dict[str, str] = {}
        self._nodes: dict[str, _MemoNode] = {}
        self._dependents: dict[str, set[str]] = {}

    def set_input(self, key: str, value: Any) -> bool:
        """Store an input value; return True iff its canonical digest changed."""
        value_copy = copy.deepcopy(value)
        new_digest = canonical_digest(value_copy)
        if key in self._input_digests and self._input_digests[key] == new_digest:
            return False
        self._inputs[key] = value_copy
        self._input_digests[key] = new_digest
        self._invalidate_transitive(key)
        return True

    def define_node(
        self,
        node_id: str,
        read_set: Sequence[str],
        compute_fn: Callable[[dict[str, Any]], Any],
    ) -> None:
        """Define or redefine a derived memo node with cycle detection."""
        deduped = tuple(dict.fromkeys(read_set))
        if node_id in deduped:
            raise ValueError(f"Cycle detected: node {node_id!r} reads from itself")

        # Check if any dependency can already reach node_id (would form a cycle).
        if self._would_create_cycle(node_id, deduped):
            raise ValueError(f"Cycle detected while defining node {node_id!r}")

        # Remove old reverse edges if redefining.
        if node_id in self._nodes:
            old_node = self._nodes[node_id]
            for dep in old_node.read_set:
                deps = self._dependents.get(dep)
                if deps is not None:
                    deps.discard(node_id)

        self._nodes[node_id] = _MemoNode(
            node_id=node_id,
            read_set=deduped,
            compute_fn=compute_fn,
            dirty=True,
        )
        for dep in deduped:
            self._dependents.setdefault(dep, set()).add(node_id)

        self._invalidate_transitive(node_id)

    def _would_create_cycle(self, node_id: str, read_set: Sequence[str]) -> bool:
        # Traverse upstream from each dependency through already-defined nodes.
        visited: set[str] = set()
        stack = list(read_set)
        while stack:
            current = stack.pop()
            if current == node_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            upstream_node = self._nodes.get(current)
            if upstream_node is not None:
                stack.extend(upstream_node.read_set)
        return False

    def _invalidate_transitive(self, key: str) -> None:
        queue: deque[str] = deque(self._dependents.get(key, ()))
        visited: set[str] = set()
        while queue:
            dep_node_id = queue.popleft()
            if dep_node_id in visited:
                continue
            visited.add(dep_node_id)
            node = self._nodes.get(dep_node_id)
            if node is not None:
                node.dirty = True
            queue.extend(self._dependents.get(dep_node_id, ()))

    def get(self, node_id: str) -> Any:
        """Return a deep-copied value for a node or input, evaluating dirty upstream nodes."""
        if node_id not in self._nodes:
            if node_id in self._inputs:
                return copy.deepcopy(self._inputs[node_id])
            raise KeyError(f"Unknown memo node or input: {node_id!r}")

        node = self._nodes[node_id]
        if not node.dirty and node.has_value:
            node.cache_hits += 1
            return copy.deepcopy(node.value)

        # Evaluate dependencies and collect their values and digests.
        read_snapshot: dict[str, Any] = {}
        dep_digests: list[tuple[str, str | None]] = []
        for dep in node.read_set:
            if dep in self._nodes:
                dep_val = self.get(dep)
                read_snapshot[dep] = dep_val
                dep_digests.append((dep, self._nodes[dep].output_digest))
            elif dep in self._inputs:
                read_snapshot[dep] = copy.deepcopy(self._inputs[dep])
                dep_digests.append((dep, self._input_digests[dep]))
            else:
                raise KeyError(f"Missing dependency {dep!r} for node {node_id!r}")

        read_digest = canonical_digest(dep_digests)
        if node.has_value and node.last_read_digest == read_digest:
            node.early_cutoffs += 1
            node.dirty = False
            return copy.deepcopy(node.value)

        new_value = copy.deepcopy(node.compute_fn(read_snapshot))
        new_output_digest = canonical_digest(new_value)
        node.recompute_count += 1
        node.last_read_digest = read_digest

        if node.has_value and node.output_digest == new_output_digest:
            node.backdated_count += 1
            # Preserve the identical output_digest for downstream early-cutoff.
        else:
            node.output_digest = new_output_digest

        node.value = new_value
        node.has_value = True
        node.dirty = False
        return copy.deepcopy(node.value)

    def recompute_count(self, node_id: str) -> int:
        return self._nodes[node_id].recompute_count

    def is_dirty(self, node_id: str) -> bool:
        return self._nodes[node_id].dirty

    def node_digest(self, node_id: str) -> str | None:
        if node_id in self._nodes:
            return self._nodes[node_id].output_digest
        return self._input_digests.get(node_id)

    def stats(self, node_id: str | None = None) -> dict[str, Any]:
        if node_id is not None:
            node = self._nodes[node_id]
            return {
                "node_id": node.node_id,
                "dirty": node.dirty,
                "has_value": node.has_value,
                "output_digest": node.output_digest,
                "recompute_count": node.recompute_count,
                "cache_hits": node.cache_hits,
                "early_cutoffs": node.early_cutoffs,
                "backdated_count": node.backdated_count,
            }
        return {
            "total_nodes": len(self._nodes),
            "total_inputs": len(self._inputs),
            "total_recomputes": self.total_recomputes,
            "total_cache_hits": self.total_cache_hits,
            "total_early_cutoffs": self.total_early_cutoffs,
            "total_backdated": self.total_backdated,
        }

    @property
    def total_early_cutoffs(self) -> int:
        return sum(n.early_cutoffs for n in self._nodes.values())

    @property
    def total_cache_hits(self) -> int:
        return sum(n.cache_hits for n in self._nodes.values())

    @property
    def total_recomputes(self) -> int:
        return sum(n.recompute_count for n in self._nodes.values())

    @property
    def total_backdated(self) -> int:
        return sum(n.backdated_count for n in self._nodes.values())


# ---------------------------------------------------------------------------
# Tier 2: LuaJIT-style Guarded Trace (IRT_GUARD + SNAP Bailout)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IRTGuard:
    """Single runtime assumption check executed before a trace step."""

    name: str
    predicate: Callable[[dict[str, Any]], bool]
    expected_description: str
    observe_fn: Callable[[dict[str, Any]], Any] | None = None


def non_null_guard(key: str, *, name: str | None = None) -> IRTGuard:
    """Guard requiring that state[key] exists and is not None."""
    guard_name = name or f"non_null:{key}"
    return IRTGuard(
        name=guard_name,
        predicate=lambda state: key in state and state[key] is not None,
        expected_description=f"state[{key!r}] is present and not None",
        observe_fn=lambda state: state.get(key, "<MISSING>"),
    )


def _matches_expected_type(value: Any, expected_type: type | tuple[type, ...]) -> bool:
    types = expected_type if isinstance(expected_type, tuple) else (expected_type,)
    for t in types:
        if t is int and isinstance(value, bool):
            continue
        if isinstance(value, t):
            return True
    return False


def schema_guard(
    key: str,
    expected_type: type | tuple[type, ...],
    *,
    name: str | None = None,
) -> IRTGuard:
    """Guard checking isinstance while rejecting bool when int is expected."""
    guard_name = name or f"schema:{key}"
    type_label = (
        tuple(t.__name__ for t in expected_type)
        if isinstance(expected_type, tuple)
        else expected_type.__name__
    )
    return IRTGuard(
        name=guard_name,
        predicate=lambda state: key in state and _matches_expected_type(state[key], expected_type),
        expected_description=f"state[{key!r}] matches type {type_label}",
        observe_fn=lambda state: (
            "<MISSING>" if key not in state else f"{type(state[key]).__name__}({state[key]!r})"
        ),
    )


def range_guard(
    key: str,
    *,
    min_value: int | float | None = None,
    max_value: int | float | None = None,
    name: str | None = None,
) -> IRTGuard:
    """Guard checking a numeric value is within [min_value, max_value], rejecting bool."""
    for bound_name, bound_val in (("min_value", min_value), ("max_value", max_value)):
        if bound_val is None:
            continue
        if isinstance(bound_val, bool) or not isinstance(bound_val, (int, float)):
            raise TypeError(f"{bound_name} must be a non-bool int or float")
        if isinstance(bound_val, float) and (math.isnan(bound_val) or math.isinf(bound_val)):
            raise ValueError(f"{bound_name} must be finite, got {bound_val!r}")
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError(
            f"min_value ({min_value!r}) must be <= max_value ({max_value!r})"
        )

    guard_name = name or f"range:{key}"

    def _check(state: dict[str, Any]) -> bool:
        if key not in state:
            return False
        val = state[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return False
        if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
            return False
        if min_value is not None and val < min_value:
            return False
        if max_value is not None and val > max_value:
            return False
        return True

    bounds = f"[{min_value if min_value is not None else '-inf'}, {max_value if max_value is not None else '+inf'}]"
    return IRTGuard(
        name=guard_name,
        predicate=_check,
        expected_description=f"state[{key!r}] is numeric (not bool) in {bounds}",
        observe_fn=lambda state: state.get(key, "<MISSING>"),
    )


def digest_guard(
    key: str,
    expected_digest: str,
    *,
    name: str | None = None,
) -> IRTGuard:
    """Guard verifying that canonical_digest(state[key]) equals expected_digest."""
    guard_name = name or f"digest:{key}"
    return IRTGuard(
        name=guard_name,
        predicate=lambda state: key in state and canonical_digest(state[key]) == expected_digest,
        expected_description=f"canonical_digest(state[{key!r}]) == {expected_digest}",
        observe_fn=lambda state: (
            "<MISSING>" if key not in state else canonical_digest(state[key])
        ),
    )


@dataclass(frozen=True)
class TraceStep:
    """A single step in a GuardedTrace with pre-execution guards."""

    name: str
    guards: tuple[IRTGuard, ...]
    action: Callable[[dict[str, Any]], dict[str, Any]]

    def __init__(
        self,
        name: str,
        guards: Sequence[IRTGuard],
        action: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "guards", tuple(guards))
        object.__setattr__(self, "action", action)


@dataclass(frozen=True)
class SnapBailout:
    """Snapshot captured on a guard failure or exception (LuaJIT SNAP side-exit)."""

    step_index: int
    guard_name: str
    expected: str
    observed: Any
    snapshot_state: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "guard_name": self.guard_name,
            "expected": self.expected,
            "observed": self.observed,
            "snapshot_state": copy.deepcopy(self.snapshot_state),
        }


@dataclass(frozen=True)
class TraceExecutionResult:
    """Result of executing a GuardedTrace."""

    succeeded: bool
    final_state: dict[str, Any]
    steps_executed: int
    guard_result: str
    bailout: SnapBailout | None
    tokens_used: int
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": self.succeeded,
            "final_state": copy.deepcopy(self.final_state),
            "steps_executed": self.steps_executed,
            "guard_result": self.guard_result,
            "bailout": self.bailout.to_dict() if self.bailout is not None else None,
            "tokens_used": self.tokens_used,
            "wall_clock_ms": self.wall_clock_ms,
        }


class GuardedTrace:
    """Linear sequence of guarded steps with SNAP side-exit bailout to T4."""

    def __init__(
        self,
        name: str,
        steps: Sequence[TraceStep],
        *,
        trace_signature_hash: str | None = None,
    ) -> None:
        self.name = name
        self.steps: tuple[TraceStep, ...] = tuple(steps)
        self.trace_signature_hash = trace_signature_hash or canonical_digest(
            [(step.name, [g.name for g in step.guards]) for step in self.steps]
        )

    def execute(
        self,
        initial_state: dict[str, Any],
        fallback_t4: Callable[[SnapBailout], dict[str, Any]] | None = None,
        *,
        fallback_tokens: int = 1000,
    ) -> TraceExecutionResult:
        """Execute all guards before each step's action; bail out on first failure."""
        start = time.perf_counter()
        state = copy.deepcopy(initial_state)
        steps_executed = 0

        for step_index, step in enumerate(self.steps):
            for guard in step.guards:
                try:
                    ok = bool(guard.predicate(copy.deepcopy(state)))
                except Exception as exc:
                    observed = f"<EXCEPTION: {safe_exc_str(exc)}>"
                    bailout = SnapBailout(
                        step_index=step_index,
                        guard_name=guard.name,
                        expected=guard.expected_description,
                        observed=observed,
                        snapshot_state=copy.deepcopy(state),
                    )
                    if fallback_t4 is not None:
                        final_state = copy.deepcopy(fallback_t4(copy.deepcopy(bailout)))
                        tokens_used = fallback_tokens
                    else:
                        final_state = copy.deepcopy(state)
                        tokens_used = 0
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
                    return TraceExecutionResult(
                        succeeded=fallback_t4 is not None,
                        final_state=final_state,
                        steps_executed=steps_executed,
                        guard_result="bailout",
                        bailout=bailout,
                        tokens_used=tokens_used,
                        wall_clock_ms=elapsed_ms,
                    )

                if not ok:
                    raw_observed: Any = None
                    obs_called = False
                    try:
                        if guard.observe_fn is not None:
                            raw_observed = guard.observe_fn(copy.deepcopy(state))
                            obs_called = True
                            observed = copy.deepcopy(raw_observed)
                        else:
                            observed = "<GUARD_FALSE>"
                    except Exception as obs_exc:
                        if obs_called:
                            try:
                                observed = repr(raw_observed)
                            except Exception:
                                observed = f"<unserializable:{type(raw_observed).__name__}>"
                        else:
                            observed = f"<OBSERVE_ERROR: {safe_exc_str(obs_exc)}>"
                    bailout = SnapBailout(
                        step_index=step_index,
                        guard_name=guard.name,
                        expected=guard.expected_description,
                        observed=observed,
                        snapshot_state=copy.deepcopy(state),
                    )
                    if fallback_t4 is not None:
                        final_state = copy.deepcopy(fallback_t4(copy.deepcopy(bailout)))
                        tokens_used = fallback_tokens
                    else:
                        final_state = copy.deepcopy(state)
                        tokens_used = 0
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
                    return TraceExecutionResult(
                        succeeded=fallback_t4 is not None,
                        final_state=final_state,
                        steps_executed=steps_executed,
                        guard_result="bailout",
                        bailout=bailout,
                        tokens_used=tokens_used,
                        wall_clock_ms=elapsed_ms,
                    )

            state = copy.deepcopy(step.action(state))
            steps_executed += 1

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return TraceExecutionResult(
            succeeded=True,
            final_state=state,
            steps_executed=steps_executed,
            guard_result="pass",
            bailout=None,
            tokens_used=0,
            wall_clock_ms=elapsed_ms,
        )


# ---------------------------------------------------------------------------
# Built-in Falsification Benchmark: Stack-Descent Ablation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AblationArmMetrics:
    """Metrics for a single arm of the stack-descent ablation benchmark."""

    arm_name: str
    id_accuracy: float
    ood_accuracy: float
    id_tokens_total: int
    ood_tokens_total: int
    total_tokens: int
    id_bailout_rate: float
    ood_bailout_rate: float
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AblationReport:
    """Falsification report comparing Baseline A, C2, and C3."""

    seed: int
    id_count: int
    ood_count: int
    t4_tokens_per_call: int
    baseline_a: AblationArmMetrics
    c2_guarded_jit: AblationArmMetrics
    c3_unguarded_t2: AblationArmMetrics
    c2_id_token_reduction_pct: float
    c2_vs_c3_ood_accuracy_delta: float
    c2_ood_bailout_rate: float
    c2_id_bailout_rate: float
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "id_count": self.id_count,
            "ood_count": self.ood_count,
            "t4_tokens_per_call": self.t4_tokens_per_call,
            "baseline_a": self.baseline_a.to_dict(),
            "c2_guarded_jit": self.c2_guarded_jit.to_dict(),
            "c3_unguarded_t2": self.c3_unguarded_t2.to_dict(),
            "c2_id_token_reduction_pct": self.c2_id_token_reduction_pct,
            "c2_vs_c3_ood_accuracy_delta": self.c2_vs_c3_ood_accuracy_delta,
            "c2_ood_bailout_rate": self.c2_ood_bailout_rate,
            "c2_id_bailout_rate": self.c2_id_bailout_rate,
            "passed": self.passed,
        }


def _oracle_t4_compute(state: dict[str, Any]) -> dict[str, Any]:
    """Reference T4 solver handling both ID and OOD cases accurately."""
    kind = state.get("kind")
    if kind == "scale":
        value = state.get("value")
        factor = state.get("factor", 2)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"result": 0, "tier": "T4", "handled": True}
        return {"result": round(value * factor, 4), "tier": "T4", "handled": True}
    if kind == "offset":
        value = state.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return {"result": 0, "tier": "T4", "handled": True}
        return {"result": round(value + 100.0, 4), "tier": "T4", "handled": True}
    return {"result": -1, "tier": "T4", "handled": True}


def _run_ablation_with_ledger(
    ledger: CognitiveTraceLedger,
    *,
    seed: int,
    id_count: int,
    ood_count: int,
    t4_tokens_per_call: int,
) -> AblationReport:
    rng = random.Random(seed)

    id_cases: list[dict[str, Any]] = [
        {"case_id": f"id-{i}", "kind": "scale", "value": rng.randint(1, 50), "factor": 2}
        for i in range(id_count)
    ]
    ood_cases: list[dict[str, Any]] = []
    for i in range(ood_count):
        if i % 3 == 0:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "offset", "value": rng.randint(1, 50), "factor": 2})
        elif i % 3 == 1:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "scale", "value": True, "factor": 2})
        else:
            ood_cases.append({"case_id": f"ood-{i}", "kind": "scale", "value": rng.randint(500, 900), "factor": 2})

    expected_id = [_oracle_t4_compute(c)["result"] for c in id_cases]
    expected_ood = [_oracle_t4_compute(c)["result"] for c in ood_cases]

    # Build Tier 2 guarded trace for the ID distribution ("scale", numeric 0..100).
    def _fast_scale_step(state: dict[str, Any]) -> dict[str, Any]:
        out = dict(state)
        out["result"] = round(state["value"] * state["factor"], 4)
        out["tier"] = "T2"
        out["handled"] = True
        return out

    guarded_trace = GuardedTrace(
        name="scale_fast_path",
        steps=[
            TraceStep(
                name="check_and_scale",
                guards=[
                    non_null_guard("value"),
                    schema_guard("value", (int, float)),
                    range_guard("value", min_value=0, max_value=100),
                    IRTGuard(
                        name="kind_is_scale",
                        predicate=lambda s: s.get("kind") == "scale",
                        expected_description="state['kind'] == 'scale'",
                        observe_fn=lambda s: s.get("kind", "<MISSING>"),
                    ),
                ],
                action=_fast_scale_step,
            )
        ],
    )

    unguarded_trace = GuardedTrace(
        name="scale_unguarded",
        steps=[TraceStep(name="blind_scale", guards=(), action=_fast_scale_step)],
    )

    # Tier 1 Salsa memo graph used by C2 to cache repeated inputs.
    memo = ReadSetMemoGraph()
    memo.define_node(
        "scaled_result",
        read_set=("value", "factor"),
        compute_fn=lambda snap: round(snap["value"] * snap["factor"], 4),
    )

    def _fallback_t4(bailout: SnapBailout) -> dict[str, Any]:
        return _oracle_t4_compute(bailout.snapshot_state)

    # --- Arm 1: Baseline A (All T4) ---
    t0 = time.perf_counter()
    a_id_correct = sum(
        1 for c, exp in zip(id_cases, expected_id) if _oracle_t4_compute(c)["result"] == exp
    )
    a_ood_correct = sum(
        1 for c, exp in zip(ood_cases, expected_ood) if _oracle_t4_compute(c)["result"] == exp
    )
    a_id_tokens = id_count * t4_tokens_per_call
    a_ood_tokens = ood_count * t4_tokens_per_call
    a_ms = (time.perf_counter() - t0) * 1000.0
    baseline_a = AblationArmMetrics(
        arm_name="baseline_a_all_t4",
        id_accuracy=a_id_correct / max(id_count, 1),
        ood_accuracy=a_ood_correct / max(ood_count, 1),
        id_tokens_total=a_id_tokens,
        ood_tokens_total=a_ood_tokens,
        total_tokens=a_id_tokens + a_ood_tokens,
        id_bailout_rate=0.0,
        ood_bailout_rate=0.0,
        wall_clock_ms=a_ms,
    )

    # --- Arm 2: C2 (T4 -> T2 + T1 Salsa with IRT_GUARD/SNAP bailout) ---
    t0 = time.perf_counter()
    c2_id_correct = 0
    c2_ood_correct = 0
    c2_id_tokens = 0
    c2_ood_tokens = 0
    c2_id_bailouts = 0
    c2_ood_bailouts = 0

    for c, exp in zip(id_cases, expected_id):
        res = guarded_trace.execute(c, fallback_t4=_fallback_t4, fallback_tokens=t4_tokens_per_call)
        if res.guard_result == "bailout":
            c2_id_bailouts += 1
        else:
            memo.set_input("value", c["value"])
            memo.set_input("factor", c["factor"])
            res_val = memo.get("scaled_result")
            trace_val = res.final_state.get("result")
            is_correct = trace_val == exp and res_val == exp
            if is_correct:
                c2_id_correct += 1
            c2_id_tokens += res.tokens_used
            ledger.record_safely(
                CognitiveTraceRecord(
                    trace_signature_hash=guarded_trace.trace_signature_hash,
                    tier="T2",
                    perception_input_hash=canonical_digest(c),
                    perception_diff_bytes=len(str(c).encode("utf-8")),
                    read_set_keys=("value", "factor"),
                    binding_classification=BindingClassification(
                        constants=["factor"],
                        inputs=["value"],
                        transforms=["scale_fast_path"],
                        residual_llm_slots=0,
                    ),
                    guard_result=res.guard_result,
                    tokens_in=res.tokens_used,
                    tokens_out=0,
                    wall_clock_ms=res.wall_clock_ms,
                    outcome_verified=is_correct,
                )
            )
            continue
        c2_id_tokens += res.tokens_used
        is_bailout_correct = res.final_state.get("result") == exp
        if is_bailout_correct:
            c2_id_correct += 1
        ledger.record_safely(
            CognitiveTraceRecord(
                trace_signature_hash=guarded_trace.trace_signature_hash,
                tier="T4",
                perception_input_hash=canonical_digest(c),
                perception_diff_bytes=len(str(c).encode("utf-8")),
                read_set_keys=("value", "factor"),
                binding_classification=BindingClassification(
                    constants=["factor"],
                    inputs=["value"],
                    transforms=["scale_fast_path"],
                    residual_llm_slots=1,
                ),
                guard_result=res.guard_result,
                bailout_reason=(res.bailout.guard_name if res.bailout else None),
                tokens_in=res.tokens_used,
                tokens_out=0,
                wall_clock_ms=res.wall_clock_ms,
                outcome_verified=is_bailout_correct,
            )
        )

    for c, exp in zip(ood_cases, expected_ood):
        res = guarded_trace.execute(c, fallback_t4=_fallback_t4, fallback_tokens=t4_tokens_per_call)
        if res.guard_result == "bailout":
            c2_ood_bailouts += 1
        c2_ood_tokens += res.tokens_used
        if res.final_state.get("result") == exp:
            c2_ood_correct += 1
        ledger.record_safely(
            CognitiveTraceRecord(
                trace_signature_hash=guarded_trace.trace_signature_hash,
                tier="T4" if res.guard_result == "bailout" else "T2",
                perception_input_hash=canonical_digest(c),
                perception_diff_bytes=len(str(c).encode("utf-8")),
                read_set_keys=("value", "factor"),
                binding_classification=BindingClassification(
                    constants=["factor"],
                    inputs=["value"],
                    transforms=["scale_fast_path"],
                    residual_llm_slots=1 if res.guard_result == "bailout" else 0,
                ),
                guard_result=res.guard_result,
                bailout_reason=(res.bailout.guard_name if res.bailout else None),
                tokens_in=res.tokens_used,
                tokens_out=0,
                wall_clock_ms=res.wall_clock_ms,
                outcome_verified=(res.final_state.get("result") == exp),
            )
        )

    c2_ms = (time.perf_counter() - t0) * 1000.0
    c2_id_bailout_rate = c2_id_bailouts / max(id_count, 1)
    c2_ood_bailout_rate = c2_ood_bailouts / max(ood_count, 1)
    c2_metrics = AblationArmMetrics(
        arm_name="c2_guarded_jit_salsa",
        id_accuracy=c2_id_correct / max(id_count, 1),
        ood_accuracy=c2_ood_correct / max(ood_count, 1),
        id_tokens_total=c2_id_tokens,
        ood_tokens_total=c2_ood_tokens,
        total_tokens=c2_id_tokens + c2_ood_tokens,
        id_bailout_rate=c2_id_bailout_rate,
        ood_bailout_rate=c2_ood_bailout_rate,
        wall_clock_ms=c2_ms,
    )

    # --- Arm 3: C3 (Unguarded T2) ---
    t0 = time.perf_counter()
    c3_id_correct = 0
    c3_ood_correct = 0
    for c, exp in zip(id_cases, expected_id):
        res = unguarded_trace.execute(c)
        if res.final_state.get("result") == exp:
            c3_id_correct += 1
    for c, exp in zip(ood_cases, expected_ood):
        res = unguarded_trace.execute(c)
        if res.final_state.get("result") == exp:
            c3_ood_correct += 1
    c3_ms = (time.perf_counter() - t0) * 1000.0
    c3_metrics = AblationArmMetrics(
        arm_name="c3_unguarded_t2",
        id_accuracy=c3_id_correct / max(id_count, 1),
        ood_accuracy=c3_ood_correct / max(ood_count, 1),
        id_tokens_total=0,
        ood_tokens_total=0,
        total_tokens=0,
        id_bailout_rate=0.0,
        ood_bailout_rate=0.0,
        wall_clock_ms=c3_ms,
    )

    c2_id_token_reduction_pct = (
        ((baseline_a.id_tokens_total - c2_metrics.id_tokens_total) / baseline_a.id_tokens_total) * 100.0
        if baseline_a.id_tokens_total > 0
        else 0.0
    )
    c2_vs_c3_ood_accuracy_delta = c2_metrics.ood_accuracy - c3_metrics.ood_accuracy

    passed = (
        c2_id_token_reduction_pct >= 50.0
        and c2_vs_c3_ood_accuracy_delta >= 0.15
        and c2_ood_bailout_rate > 0.0
        and c2_id_bailout_rate < 0.10
    )

    return AblationReport(
        seed=seed,
        id_count=id_count,
        ood_count=ood_count,
        t4_tokens_per_call=t4_tokens_per_call,
        baseline_a=baseline_a,
        c2_guarded_jit=c2_metrics,
        c3_unguarded_t2=c3_metrics,
        c2_id_token_reduction_pct=c2_id_token_reduction_pct,
        c2_vs_c3_ood_accuracy_delta=c2_vs_c3_ood_accuracy_delta,
        c2_ood_bailout_rate=c2_ood_bailout_rate,
        c2_id_bailout_rate=c2_id_bailout_rate,
        passed=passed,
    )


def run_stack_descent_ablation(
    *,
    ledger_path: str | Path | None = None,
    seed: int = 42,
    id_count: int = 40,
    ood_count: int = 20,
    t4_tokens_per_call: int = 1000,
) -> AblationReport:
    """Run the deterministic stack-descent falsification benchmark."""
    if ledger_path is None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ledger = CognitiveTraceLedger(Path(tmpdir) / "ablation_ledger.jsonl")
            return _run_ablation_with_ledger(
                ledger,
                seed=seed,
                id_count=id_count,
                ood_count=ood_count,
                t4_tokens_per_call=t4_tokens_per_call,
            )

    ledger = CognitiveTraceLedger(Path(ledger_path))
    return _run_ablation_with_ledger(
        ledger,
        seed=seed,
        id_count=id_count,
        ood_count=ood_count,
        t4_tokens_per_call=t4_tokens_per_call,
    )
