"""Jevception SS-04 S0 Semantic Dependency Invalidation DAG.

Keyed by ``(project, profile_rev, cell_rev, model, state_digest)``.
Serves 100% cache hits on unchanged upstream nodes, invalidates ONLY the
exact transitive downstream cone when a single node's ``state_digest``
mutates, emits physical co-batching execution plans grouped by
``(topological_level, model)``, and returns structured cache-hit provenance
receipts.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.jev_cells.cache_keys import compute_state_digest


@dataclass(frozen=True)
class SemanticNodeKey:
    """Content-addressed composite key for a Jev semantic DAG node."""

    node_id: str
    project: str
    profile_rev: str
    cell_rev: str
    model: str
    state_digest: str
    upstream_digest: str = ""

    def composite_hash(self) -> str:
        payload = {
            "node_id": self.node_id,
            "project": self.project,
            "profile_rev": self.profile_rev,
            "cell_rev": self.cell_rev,
            "model": self.model,
            "state_digest": self.state_digest,
            "upstream_digest": self.upstream_digest,
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class SemanticNode:
    """Registered node inside the S0 semantic dependency DAG."""

    node_id: str
    project: str
    profile_rev: str
    cell_rev: str
    model: str
    state_digest: str
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoBatchGroup:
    """Physical co-batching group sharing topological level and model."""

    level: int
    model: str
    node_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "model": self.model,
            "node_ids": list(self.node_ids),
        }


@dataclass(frozen=True)
class DAGExecutionReceipt:
    """Structured cache-hit provenance and co-batching execution receipt."""

    cache_hits: tuple[str, ...]
    recomputed: tuple[str, ...]
    invalidated_cone: tuple[str, ...]
    hit_rate: float
    co_batches: tuple[CoBatchGroup, ...]
    node_keys: dict[str, str]
    results: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hits": list(self.cache_hits),
            "recomputed": list(self.recomputed),
            "invalidated_cone": list(self.invalidated_cone),
            "hit_rate": self.hit_rate,
            "co_batches": [b.to_dict() for b in self.co_batches],
            "node_keys": dict(self.node_keys),
            "results": dict(self.results),
        }


class SemanticDependencyDAG:
    """S0 Semantic Dependency Invalidation DAG with exact transitive cone invalidation."""

    def __init__(self, *, default_project: str = "fractalpus") -> None:
        self._default_project = default_project
        self._nodes: dict[str, SemanticNode] = {}
        self._dependents: dict[str, set[str]] = {}
        self._cache: dict[str, Any] = {}
        self._last_node_key: dict[str, str] = {}

    def register_node(
        self,
        node_id: str,
        *,
        state: Mapping[str, Any] | None = None,
        state_digest: str | None = None,
        project: str | None = None,
        profile_rev: str = "v1",
        cell_rev: str = "v1",
        model: str = HOSTED_JEV_MODEL_ID,
        dependencies: Sequence[str] = (),
    ) -> SemanticNode:
        """Register or update a node and validate DAG acyclicity."""
        if not node_id:
            raise ValueError("node_id must be non-empty")
        digest = state_digest if state_digest is not None else compute_state_digest(state or {})
        deps = tuple(dict.fromkeys(str(d) for d in dependencies))
        if node_id in deps:
            raise ValueError(f"Cycle detected: node {node_id!r} cannot depend on itself")

        node = SemanticNode(
            node_id=node_id,
            project=project or self._default_project,
            profile_rev=profile_rev,
            cell_rev=cell_rev,
            model=model,
            state_digest=digest,
            dependencies=deps,
        )
        old_node = self._nodes.get(node_id)
        self._nodes[node_id] = node
        self._dependents.setdefault(node_id, set())
        if old_node is not None:
            for prev_dep in old_node.dependencies:
                self._dependents.get(prev_dep, set()).discard(node_id)
        for dep in deps:
            self._dependents.setdefault(dep, set()).add(node_id)

        try:
            self._topological_levels()
        except ValueError:
            # Roll back node registration on cycle
            if old_node is not None:
                self._nodes[node_id] = old_node
            else:
                self._nodes.pop(node_id, None)
            for dep in deps:
                self._dependents.get(dep, set()).discard(node_id)
            raise
        return node

    def mutate_state(
        self,
        node_id: str,
        *,
        new_state: Mapping[str, Any] | None = None,
        new_state_digest: str | None = None,
    ) -> tuple[str, ...]:
        """Mutate a single node's ``state_digest`` and return its exact transitive cone."""
        if node_id not in self._nodes:
            raise KeyError(f"Unknown node_id: {node_id!r}")
        node = self._nodes[node_id]
        node.state_digest = (
            new_state_digest
            if new_state_digest is not None
            else compute_state_digest(new_state or {})
        )
        return self.transitive_downstream_cone(node_id)

    def transitive_downstream_cone(self, root_node_id: str) -> tuple[str, ...]:
        """Return ``root_node_id`` and all transitively dependent downstream nodes."""
        if root_node_id not in self._nodes:
            raise KeyError(f"Unknown node_id: {root_node_id!r}")
        visited: list[str] = []
        seen: set[str] = {root_node_id}
        queue: deque[str] = deque([root_node_id])
        while queue:
            cur = queue.popleft()
            visited.append(cur)
            for nxt in sorted(self._dependents.get(cur, set())):
                if nxt in self._nodes and nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        return tuple(visited)

    def _topological_levels(self) -> list[list[str]]:
        in_degree: dict[str, int] = {nid: 0 for nid in self._nodes}
        for nid, node in self._nodes.items():
            for dep in node.dependencies:
                if dep in self._nodes:
                    in_degree[nid] += 1

        ready = sorted(nid for nid, deg in in_degree.items() if deg == 0)
        levels: list[list[str]] = []
        visited_count = 0
        while ready:
            levels.append(list(ready))
            visited_count += len(ready)
            next_ready: list[str] = []
            for nid in ready:
                for dep_of in sorted(self._dependents.get(nid, set())):
                    if dep_of in in_degree:
                        in_degree[dep_of] -= 1
                        if in_degree[dep_of] == 0:
                            next_ready.append(dep_of)
            ready = sorted(next_ready)

        if visited_count != len(self._nodes):
            raise ValueError("Cycle detected in SemanticDependencyDAG")
        return levels

    def compute_composite_keys(self) -> dict[str, str]:
        """Compute Merkle-chained composite keys for all nodes in topological order."""
        levels = self._topological_levels()
        keys: dict[str, str] = {}
        for level in levels:
            for nid in level:
                node = self._nodes[nid]
                upstream_pairs = [
                    (dep, keys[dep]) for dep in sorted(node.dependencies) if dep in keys
                ]
                upstream_digest = (
                    hashlib.sha256(
                        json.dumps(upstream_pairs, separators=(",", ":")).encode("utf-8")
                    ).hexdigest()
                    if upstream_pairs
                    else ""
                )
                key_obj = SemanticNodeKey(
                    node_id=node.node_id,
                    project=node.project,
                    profile_rev=node.profile_rev,
                    cell_rev=node.cell_rev,
                    model=node.model,
                    state_digest=node.state_digest,
                    upstream_digest=upstream_digest,
                )
                keys[nid] = key_obj.composite_hash()
        return keys

    def plan_co_batches(self, target_nodes: Sequence[str] | None = None) -> tuple[CoBatchGroup, ...]:
        """Group nodes into physical co-batches by ``(topological_level, model)``."""
        levels = self._topological_levels()
        target_set = set(target_nodes) if target_nodes is not None else set(self._nodes.keys())
        groups: list[CoBatchGroup] = []
        for lvl_idx, level_nodes in enumerate(levels):
            by_model: dict[str, list[str]] = {}
            for nid in level_nodes:
                if nid not in target_set:
                    continue
                model = self._nodes[nid].model
                by_model.setdefault(model, []).append(nid)
            for model in sorted(by_model.keys()):
                groups.append(
                    CoBatchGroup(
                        level=lvl_idx,
                        model=model,
                        node_ids=tuple(sorted(by_model[model])),
                    )
                )
        return tuple(groups)

    def execute(
        self,
        evaluator: Callable[[str, Mapping[str, Any]], Any],
    ) -> DAGExecutionReceipt:
        """Execute DAG with 100% cache reuse on unchanged nodes and exact cone recomputation."""
        levels = self._topological_levels()
        composite_keys = self.compute_composite_keys()
        cache_hits: list[str] = []
        recomputed: list[str] = []
        results: dict[str, Any] = {}

        for level in levels:
            for nid in level:
                comp_key = composite_keys[nid]
                if comp_key in self._cache:
                    cache_hits.append(nid)
                    results[nid] = self._cache[comp_key]
                else:
                    dep_outputs = {
                        dep: results[dep] for dep in self._nodes[nid].dependencies if dep in results
                    }
                    val = evaluator(nid, dep_outputs)
                    self._cache[comp_key] = val
                    recomputed.append(nid)
                    results[nid] = val
                self._last_node_key[nid] = comp_key

        total = len(self._nodes)
        hit_rate = (len(cache_hits) / total) if total > 0 else 1.0
        co_batches = self.plan_co_batches(recomputed)
        return DAGExecutionReceipt(
            cache_hits=tuple(cache_hits),
            recomputed=tuple(recomputed),
            invalidated_cone=tuple(recomputed),
            hit_rate=round(hit_rate, 6),
            co_batches=co_batches,
            node_keys=composite_keys,
            results=results,
        )
