"""Pure S0 deterministic evidence-dependency DAG tracker for faculty formation.

Provides content-addressed SHA-256 node digests, typed nodes, immediate
topological cycle rejection, transitive stale-evidence invalidation on
upstream retraction, and deterministic provenance export.
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

VALID_NODE_TYPES = frozenset(
    {
        "evidence",
        "cluster",
        "faculty",
        "upgrade_receipt",
        "candidate_artifact",
        "blind_witness_verdict",
        "perturbation_receipt",
        "eval_verdict",
    }
)


class CycleError(ValueError):
    """Raised when inserting an edge or validating a DAG would form a cycle."""


class IntegrityError(ValueError):
    """Raised when DAG integrity verification fails."""


def canonical_digest(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class EvidenceNode:
    """Typed, content-addressed node in the faculty evidence DAG."""

    node_id: str
    node_type: str
    payload: dict[str, Any]
    canonical_digest: str
    status: str = "active"
    invalidation_reason: str | None = None
    invalidated_by: str | None = None
    causal_lineage: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_type": self.node_type,
            "payload": dict(self.payload),
            "canonical_digest": self.canonical_digest,
            "status": self.status,
            "invalidation_reason": self.invalidation_reason,
            "invalidated_by": self.invalidated_by,
            "causal_lineage": list(self.causal_lineage),
        }


@dataclass(frozen=True)
class EvidenceEdge:
    """Directed dependency edge ``parent_id -> child_id``."""

    parent_id: str
    child_id: str
    relation: str = "supports"

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_id": self.parent_id,
            "child_id": self.child_id,
            "relation": self.relation,
        }


class FacultyEvidenceDAG:
    """Deterministic S0 evidence-dependency DAG with cycle rejection and transitive invalidation."""

    def __init__(self) -> None:
        self._nodes: dict[str, EvidenceNode] = {}
        self._edges: list[EvidenceEdge] = []
        self._children: dict[str, list[str]] = {}
        self._parents: dict[str, list[str]] = {}

    @property
    def nodes(self) -> Mapping[str, EvidenceNode]:
        return self._nodes

    @property
    def edges(self) -> tuple[EvidenceEdge, ...]:
        return tuple(self._edges)

    def add_node(
        self,
        node_id: str,
        node_type: str,
        payload: Mapping[str, Any],
    ) -> EvidenceNode:
        """Add a typed content-addressed node to the DAG."""
        cleaned_id = str(node_id).strip()
        if not cleaned_id:
            raise ValueError("node_id must be a non-empty string")
        if node_type not in VALID_NODE_TYPES:
            raise ValueError(f"Unsupported node_type {node_type!r}; expected one of {sorted(VALID_NODE_TYPES)}")
        if cleaned_id in self._nodes:
            raise ValueError(f"Duplicate node_id: {cleaned_id!r}")

        payload_copy = dict(payload)
        digest = canonical_digest({"node_id": cleaned_id, "node_type": node_type, "payload": payload_copy})
        node = EvidenceNode(
            node_id=cleaned_id,
            node_type=node_type,
            payload=payload_copy,
            canonical_digest=digest,
        )
        self._nodes[cleaned_id] = node
        self._children[cleaned_id] = []
        self._parents[cleaned_id] = []
        return node

    def _is_reachable(self, start_id: str, target_id: str) -> bool:
        visited: set[str] = set()
        queue: deque[str] = deque([start_id])
        while queue:
            current = queue.popleft()
            if current == target_id:
                return True
            if current in visited:
                continue
            visited.add(current)
            for nxt in self._children.get(current, ()):
                if nxt not in visited:
                    queue.append(nxt)
        return False

    def add_edge(self, parent_id: str, child_id: str, *, relation: str = "supports") -> EvidenceEdge:
        """Add a directed dependency edge ``parent_id -> child_id``, rejecting cycles immediately."""
        if parent_id not in self._nodes:
            raise KeyError(f"Unknown parent_id: {parent_id!r}")
        if child_id not in self._nodes:
            raise KeyError(f"Unknown child_id: {child_id!r}")
        if parent_id == child_id:
            raise CycleError(f"Self-loop cycle rejected on node {parent_id!r}")
        if self._is_reachable(child_id, parent_id):
            raise CycleError(f"Adding edge {parent_id!r} -> {child_id!r} would introduce a cycle")

        for existing in self._edges:
            if existing.parent_id == parent_id and existing.child_id == child_id and existing.relation == relation:
                return existing

        edge = EvidenceEdge(parent_id=parent_id, child_id=child_id, relation=relation)
        self._edges.append(edge)
        self._children[parent_id].append(child_id)
        self._parents[child_id].append(parent_id)
        return edge

    def topological_order(self) -> list[str]:
        """Return deterministic topological order via Kahn's algorithm; raises CycleError on cycle."""
        in_degree: dict[str, int] = {nid: len(self._parents[nid]) for nid in self._nodes}
        ready = sorted(nid for nid, deg in in_degree.items() if deg == 0)
        order: list[str] = []

        while ready:
            current = ready.pop(0)
            order.append(current)
            for child in sorted(self._children[current]):
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    ready.append(child)
                    ready.sort()

        if len(order) != len(self._nodes):
            raise CycleError("DAG contains a cycle; topological ordering does not exist")
        return order

    def validate_acyclic(self) -> bool:
        """Validate that the graph is strictly acyclic."""
        self.topological_order()
        return True

    def retract_evidence(self, node_id: str, *, reason: str) -> list[str]:
        """Retract an upstream node and transitively invalidate all dependent downstream nodes."""
        if node_id not in self._nodes:
            raise KeyError(f"Unknown node_id: {node_id!r}")
        cleaned_reason = str(reason).strip() or "upstream_evidence_retracted"

        invalidated: list[str] = []
        queue: deque[tuple[str, tuple[str, ...]]] = deque([(node_id, (node_id,))])
        visited: set[str] = set()

        while queue:
            current_id, lineage = queue.popleft()
            if current_id in visited:
                continue
            visited.add(current_id)

            node = self._nodes[current_id]
            node.status = "invalidated"
            node.invalidation_reason = cleaned_reason
            node.invalidated_by = node_id
            node.causal_lineage = lineage
            invalidated.append(current_id)

            for child_id in sorted(self._children.get(current_id, ())):
                if child_id not in visited:
                    queue.append((child_id, lineage + (child_id,)))

        return invalidated

    def _root_to_leaf_lineages(self) -> list[list[str]]:
        roots = sorted(nid for nid in self._nodes if not self._parents[nid])
        lineages: list[list[str]] = []

        def _dfs(current: str, path: list[str]) -> None:
            children = sorted(self._children[current])
            if not children:
                lineages.append(list(path))
                return
            for child in children:
                _dfs(child, path + [child])

        for root in roots:
            _dfs(root, [root])
        return lineages

    def export_provenance(self) -> dict[str, Any]:
        """Export deterministic topological provenance, lineages, status, and Merkle/DAG root digest."""
        topo = self.topological_order()
        roots = sorted(nid for nid in self._nodes if not self._parents[nid])
        leaves = sorted(nid for nid in self._nodes if not self._children[nid])
        active_ids = [nid for nid in topo if self._nodes[nid].status == "active"]
        invalidated_ids = [nid for nid in topo if self._nodes[nid].status == "invalidated"]

        nodes_payload = [self._nodes[nid].to_dict() for nid in topo]
        edges_payload = [
            e.to_dict() for e in sorted(self._edges, key=lambda e: (e.parent_id, e.child_id, e.relation))
        ]
        lineages = self._root_to_leaf_lineages()

        core = {
            "topological_order": topo,
            "root_nodes": roots,
            "leaf_nodes": leaves,
            "active_nodes": active_ids,
            "invalidated_nodes": invalidated_ids,
            "lineages": lineages,
            "nodes": nodes_payload,
            "edges": edges_payload,
        }
        dag_root_digest = canonical_digest(core)
        return {
            **core,
            "dag_root_digest": dag_root_digest,
        }

    def query_lineage(self, node_id: str) -> dict[str, Any]:
        """Return deterministic lineage metadata for a single node."""
        if node_id not in self._nodes:
            raise KeyError(f"Unknown node_id: {node_id!r}")

        node = self._nodes[node_id]

        ancestors: set[str] = set()
        up_queue: deque[str] = deque(self._parents.get(node_id, ()))
        while up_queue:
            current = up_queue.popleft()
            if current in ancestors:
                continue
            ancestors.add(current)
            for parent in self._parents.get(current, ()):
                if parent not in ancestors:
                    up_queue.append(parent)

        descendants: set[str] = set()
        down_queue: deque[str] = deque(self._children.get(node_id, ()))
        while down_queue:
            current = down_queue.popleft()
            if current in descendants:
                continue
            descendants.add(current)
            for child in self._children.get(current, ()):
                if child not in descendants:
                    down_queue.append(child)

        root_paths: list[list[str]] = []

        def _collect_root_paths(current: str, rev_path: list[str]) -> None:
            parents = sorted(set(self._parents.get(current, ())))
            if not parents:
                root_paths.append(list(reversed(rev_path)))
                return
            for parent in parents:
                if parent not in rev_path:
                    _collect_root_paths(parent, rev_path + [parent])

        _collect_root_paths(node_id, [node_id])
        root_paths.sort()

        return {
            "node_id": node.node_id,
            "node_type": node.node_type,
            "status": node.status,
            "canonical_digest": node.canonical_digest,
            "ancestors": sorted(ancestors),
            "descendants": sorted(descendants),
            "root_paths": root_paths,
            "invalidated_by": node.invalidated_by,
            "invalidation_reason": node.invalidation_reason,
        }

    def verify_integrity(self) -> dict[str, Any]:
        """Fail-closed integrity check over acyclicity, edge endpoints, and node digests."""
        self.validate_acyclic()

        for edge in self._edges:
            if edge.parent_id not in self._nodes:
                raise IntegrityError(f"Edge references unknown parent_id: {edge.parent_id!r}")
            if edge.child_id not in self._nodes:
                raise IntegrityError(f"Edge references unknown child_id: {edge.child_id!r}")

        for node in self._nodes.values():
            expected = canonical_digest(
                {
                    "node_id": node.node_id,
                    "node_type": node.node_type,
                    "payload": node.payload,
                }
            )
            if node.canonical_digest != expected:
                raise IntegrityError(
                    f"Digest mismatch for node {node.node_id!r}: "
                    f"expected {expected}, got {node.canonical_digest}"
                )

        return {
            "valid": True,
            "node_count": len(self._nodes),
            "edge_count": len(self._edges),
            "dag_root_digest": self.export_provenance()["dag_root_digest"],
        }

    def record_eval_provenance(
        self,
        *,
        candidate_id: str,
        candidate_payload: Mapping[str, Any],
        blind_witness_verdict: Mapping[str, Any],
        perturbation_receipt: Mapping[str, Any],
        final_decision: str,
        final_reason: str,
    ) -> dict[str, Any]:
        """Record evaluation provenance nodes and edges for a candidate and verify DAG integrity."""
        candidate_node_id = f"candidate:{candidate_id}"
        blind_witness_node_id = f"blind_witness:{candidate_id}"
        perturbation_node_id = f"perturbation:{candidate_id}"
        eval_verdict_node_id = f"eval_verdict:{candidate_id}"

        self.add_node(candidate_node_id, "candidate_artifact", dict(candidate_payload))
        self.add_node(blind_witness_node_id, "blind_witness_verdict", dict(blind_witness_verdict))
        self.add_node(perturbation_node_id, "perturbation_receipt", dict(perturbation_receipt))
        self.add_node(
            eval_verdict_node_id,
            "eval_verdict",
            {
                "candidate_id": candidate_id,
                "decision": final_decision,
                "reason": final_reason,
            },
        )

        self.add_edge(candidate_node_id, blind_witness_node_id, relation="graded_by")
        self.add_edge(candidate_node_id, perturbation_node_id, relation="perturbed_by")
        self.add_edge(blind_witness_node_id, eval_verdict_node_id, relation="supports")
        self.add_edge(perturbation_node_id, eval_verdict_node_id, relation="supports")

        self.verify_integrity()
        return self.export_provenance()
