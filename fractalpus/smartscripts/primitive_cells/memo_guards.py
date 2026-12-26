"""Read-set memoization graph and runtime IRT guards for SmartScripts.

Extracted verbatim from ``fractalpus/smartscripts/_primitives.py``.
"""

from __future__ import annotations

import copy
import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from fractalpus.cognitive_profiler import canonical_digest

__all__ = [
    "_MemoNode",
    "ReadSetMemoGraph",
    "IRTGuard",
    "non_null_guard",
    "_matches_expected_type",
    "schema_guard",
    "range_guard",
    "digest_guard",
]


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

        if self._would_create_cycle(node_id, deduped):
            raise ValueError(f"Cycle detected while defining node {node_id!r}")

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


# ===========================================================================
# Tier 2: LuaJIT-style Guarded Trace (from trace_jit.py)
# ===========================================================================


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
