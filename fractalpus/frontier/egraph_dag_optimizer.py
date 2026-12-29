"""Effect-aware Equality Saturation (E-Graph) DAG Optimizer for Fractalpus.

Pure Python 3.10+ stdlib-only module providing:
1. Composable, immutable, JSON round-trippable DAG IR with cost/latency/effect
   and read/write footprint semantics.
2. Deterministic Union-Find e-graph core with hashconsing, worklist congruence
   closure, strict effect-signature merge guards, and 8 sound algebraic rewrite
   rules.
3. Effect-aware Statewalk Pareto DP extractor with cycle breaking and bounded
   Pareto frontiers.
4. Deterministic differential equivalence oracle validating final state,
   effect traces, and output hashes across seeded input vectors.
5. Benchmark DAG builders, self-verification suite, and fail-open organ
   activation telemetry (DecisionContractV1 + DecisionEffectV1).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import random
from typing import Any, Callable, Mapping, Sequence


ORGAN_ID = "fractalpus.frontier.egraph_dag_optimizer"
SCHEMA_VERSION = "1.0"
DEFAULT_PARETO_LIMIT = 8


def _canonical_json(payload: Any) -> str:
    """Serialize *payload* to deterministic compact sorted JSON."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(payload: Any) -> str:
    """Return lowercase SHA-256 hex digest of canonical JSON for *payload*."""
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1. Composable DAG IR
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PureOp:
    """Pure, side-effect-free computation node."""

    name: str
    cost_usd: float = 0.0
    latency_ms: float = 1.0
    reads: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    op_id: str = ""


@dataclass(frozen=True)
class EffectOp:
    """Side-effecting node tagged with an ordering effect identifier."""

    name: str
    effect_tag: str
    cost_usd: float = 0.0
    latency_ms: float = 1.0
    commutes_with: tuple[str, ...] = ()
    op_id: str = ""


@dataclass(frozen=True)
class Seq:
    """Sequential composition: execute ``left`` before ``right``."""

    left: DagNode
    right: DagNode


@dataclass(frozen=True)
class Par:
    """Parallel composition: execute ``left`` and ``right`` concurrently."""

    left: DagNode
    right: DagNode


@dataclass(frozen=True)
class Gate:
    """Guarded execution: run ``body`` only when ``guard`` evaluates true."""

    guard: str
    body: DagNode
    gate_cost_usd: float = 0.0
    gate_latency_ms: float = 0.5


@dataclass(frozen=True)
class Cache:
    """Transparent memoization wrapper around ``body``."""

    body: DagNode
    cache_key: str = ""
    hit_cost_usd: float = 0.0
    hit_latency_ms: float = 0.1


@dataclass(frozen=True)
class Speculate:
    """Speculative execution of ``speculative`` alongside ``primary``."""

    primary: DagNode
    speculative: DagNode
    guard: str = "default"


@dataclass(frozen=True)
class Fallback:
    """Fallback combinator running ``fallback`` when primary is not guaranteed."""

    primary: DagNode
    fallback: DagNode
    primary_guaranteed: bool = False


DagNode = PureOp | EffectOp | Seq | Par | Gate | Cache | Speculate | Fallback


@dataclass(frozen=True)
class CostVector:
    """Two-objective cost vector combining USD spend and latency in ms."""

    cost_usd: float
    latency_ms: float

    def to_dict(self) -> dict[str, float]:
        return {
            "cost_usd": round(float(self.cost_usd), 8),
            "latency_ms": round(float(self.latency_ms), 6),
        }

    def dominates(self, other: CostVector) -> bool:
        """Return True iff ``self`` Pareto-dominates ``other`` strictly."""
        return (
            self.cost_usd <= other.cost_usd
            and self.latency_ms <= other.latency_ms
            and (self.cost_usd < other.cost_usd or self.latency_ms < other.latency_ms)
        )

    def scalar(self, cost_weight: float = 1.0, latency_weight: float = 0.001) -> float:
        """Scalarize into a single comparable objective value."""
        return float(cost_weight) * float(self.cost_usd) + float(latency_weight) * float(self.latency_ms)


def dag_to_dict(node: DagNode) -> dict[str, Any]:
    """Convert a ``DagNode`` into a JSON-serializable dictionary."""
    if isinstance(node, PureOp):
        return {
            "kind": "PureOp",
            "name": str(node.name),
            "cost_usd": float(node.cost_usd),
            "latency_ms": float(node.latency_ms),
            "reads": list(node.reads),
            "writes": list(node.writes),
            "op_id": str(node.op_id),
        }
    if isinstance(node, EffectOp):
        return {
            "kind": "EffectOp",
            "name": str(node.name),
            "effect_tag": str(node.effect_tag),
            "cost_usd": float(node.cost_usd),
            "latency_ms": float(node.latency_ms),
            "commutes_with": list(node.commutes_with),
            "op_id": str(node.op_id),
        }
    if isinstance(node, Seq):
        return {
            "kind": "Seq",
            "left": dag_to_dict(node.left),
            "right": dag_to_dict(node.right),
        }
    if isinstance(node, Par):
        return {
            "kind": "Par",
            "left": dag_to_dict(node.left),
            "right": dag_to_dict(node.right),
        }
    if isinstance(node, Gate):
        return {
            "kind": "Gate",
            "guard": str(node.guard),
            "body": dag_to_dict(node.body),
            "gate_cost_usd": float(node.gate_cost_usd),
            "gate_latency_ms": float(node.gate_latency_ms),
        }
    if isinstance(node, Cache):
        return {
            "kind": "Cache",
            "body": dag_to_dict(node.body),
            "cache_key": str(node.cache_key),
            "hit_cost_usd": float(node.hit_cost_usd),
            "hit_latency_ms": float(node.hit_latency_ms),
        }
    if isinstance(node, Speculate):
        return {
            "kind": "Speculate",
            "primary": dag_to_dict(node.primary),
            "speculative": dag_to_dict(node.speculative),
            "guard": str(node.guard),
        }
    if isinstance(node, Fallback):
        return {
            "kind": "Fallback",
            "primary": dag_to_dict(node.primary),
            "fallback": dag_to_dict(node.fallback),
            "primary_guaranteed": bool(node.primary_guaranteed),
        }
    raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")


def dag_from_dict(data: Mapping[str, Any]) -> DagNode:
    """Reconstruct a ``DagNode`` from a dictionary produced by ``dag_to_dict``."""
    kind = data.get("kind")
    if kind == "PureOp":
        return PureOp(
            name=str(data["name"]),
            cost_usd=float(data.get("cost_usd", 0.0)),
            latency_ms=float(data.get("latency_ms", 1.0)),
            reads=tuple(str(x) for x in data.get("reads", ())),
            writes=tuple(str(x) for x in data.get("writes", ())),
            op_id=str(data.get("op_id", "")),
        )
    if kind == "EffectOp":
        return EffectOp(
            name=str(data["name"]),
            effect_tag=str(data["effect_tag"]),
            cost_usd=float(data.get("cost_usd", 0.0)),
            latency_ms=float(data.get("latency_ms", 1.0)),
            commutes_with=tuple(str(x) for x in data.get("commutes_with", ())),
            op_id=str(data.get("op_id", "")),
        )
    if kind == "Seq":
        return Seq(left=dag_from_dict(data["left"]), right=dag_from_dict(data["right"]))
    if kind == "Par":
        return Par(left=dag_from_dict(data["left"]), right=dag_from_dict(data["right"]))
    if kind == "Gate":
        return Gate(
            guard=str(data["guard"]),
            body=dag_from_dict(data["body"]),
            gate_cost_usd=float(data.get("gate_cost_usd", 0.0)),
            gate_latency_ms=float(data.get("gate_latency_ms", 0.5)),
        )
    if kind == "Cache":
        return Cache(
            body=dag_from_dict(data["body"]),
            cache_key=str(data.get("cache_key", "")),
            hit_cost_usd=float(data.get("hit_cost_usd", 0.0)),
            hit_latency_ms=float(data.get("hit_latency_ms", 0.1)),
        )
    if kind == "Speculate":
        return Speculate(
            primary=dag_from_dict(data["primary"]),
            speculative=dag_from_dict(data["speculative"]),
            guard=str(data.get("guard", "default")),
        )
    if kind == "Fallback":
        return Fallback(
            primary=dag_from_dict(data["primary"]),
            fallback=dag_from_dict(data["fallback"]),
            primary_guaranteed=bool(data.get("primary_guaranteed", False)),
        )
    raise ValueError(f"Unknown DAG node kind: {kind!r}")


def canonical_dag_hash(node: DagNode) -> str:
    """Return SHA-256 hex digest of canonical sorted compact JSON for *node*."""
    return _sha256_hex(dag_to_dict(node))


def dag_metrics(node: DagNode) -> CostVector:
    """Compute the static ``CostVector(cost_usd, latency_ms)`` for *node*."""
    if isinstance(node, (PureOp, EffectOp)):
        return CostVector(float(node.cost_usd), float(node.latency_ms))
    if isinstance(node, Seq):
        lm = dag_metrics(node.left)
        rm = dag_metrics(node.right)
        return CostVector(lm.cost_usd + rm.cost_usd, lm.latency_ms + rm.latency_ms)
    if isinstance(node, Par):
        lm = dag_metrics(node.left)
        rm = dag_metrics(node.right)
        return CostVector(lm.cost_usd + rm.cost_usd, max(lm.latency_ms, rm.latency_ms))
    if isinstance(node, Gate):
        bm = dag_metrics(node.body)
        return CostVector(bm.cost_usd + float(node.gate_cost_usd), bm.latency_ms + float(node.gate_latency_ms))
    if isinstance(node, Cache):
        bm = dag_metrics(node.body)
        return CostVector(bm.cost_usd + float(node.hit_cost_usd), bm.latency_ms + float(node.hit_latency_ms))
    if isinstance(node, Speculate):
        pm = dag_metrics(node.primary)
        sm = dag_metrics(node.speculative)
        return CostVector(pm.cost_usd + sm.cost_usd, max(pm.latency_ms, sm.latency_ms))
    if isinstance(node, Fallback):
        pm = dag_metrics(node.primary)
        if node.primary_guaranteed:
            return CostVector(pm.cost_usd + 0.0001, pm.latency_ms + 0.1)
        fm = dag_metrics(node.fallback)
        return CostVector(
            pm.cost_usd + 0.25 * fm.cost_usd + 0.001,
            pm.latency_ms + 0.25 * fm.latency_ms + 0.1,
        )
    raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")


def _combine_par_effects(left: tuple[str, ...], right: tuple[str, ...]) -> tuple[str, ...]:
    if not left:
        return right
    if not right:
        return left
    return tuple(sorted(left + right))


def _combine_fallback_effects(
    primary: tuple[str, ...],
    fallback: tuple[str, ...],
    primary_guaranteed: bool,
) -> tuple[str, ...]:
    if primary_guaranteed:
        return primary
    if primary == fallback:
        return primary
    if fallback:
        return primary + ("fallback:" + "|".join(fallback),)
    return primary


def dag_effect_signature(node: DagNode) -> tuple[str, ...]:
    """Return the canonical effect-ordering signature tuple for *node*."""
    if isinstance(node, PureOp):
        return ()
    if isinstance(node, EffectOp):
        return (str(node.effect_tag),)
    if isinstance(node, Seq):
        return dag_effect_signature(node.left) + dag_effect_signature(node.right)
    if isinstance(node, Par):
        return _combine_par_effects(dag_effect_signature(node.left), dag_effect_signature(node.right))
    if isinstance(node, Gate):
        return dag_effect_signature(node.body)
    if isinstance(node, Cache):
        return dag_effect_signature(node.body)
    if isinstance(node, Speculate):
        return dag_effect_signature(node.primary) + dag_effect_signature(node.speculative)
    if isinstance(node, Fallback):
        return _combine_fallback_effects(
            dag_effect_signature(node.primary),
            dag_effect_signature(node.fallback),
            bool(node.primary_guaranteed),
        )
    raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")


def is_pure_dag(node: DagNode) -> bool:
    """Return True iff *node* contains zero effectful operations."""
    return len(dag_effect_signature(node)) == 0


def dag_reads_writes(node: DagNode) -> tuple[frozenset[str], frozenset[str]]:
    """Return effective ``(reads, writes)`` sets for *node*."""
    if isinstance(node, PureOp):
        reads = frozenset(node.reads) if node.reads else frozenset({"x"})
        writes = frozenset(node.writes) if node.writes else frozenset({f"out_{node.name}"})
        return reads, writes
    if isinstance(node, EffectOp):
        return frozenset(), frozenset({f"effect_state_{node.effect_tag}"})
    if isinstance(node, Gate):
        b_reads, b_writes = dag_reads_writes(node.body)
        return b_reads | frozenset({f"guard_{node.guard}"}), b_writes
    if isinstance(node, Cache):
        return dag_reads_writes(node.body)
    if isinstance(node, Fallback):
        p_reads, p_writes = dag_reads_writes(node.primary)
        if node.primary_guaranteed:
            return p_reads, p_writes
        f_reads, f_writes = dag_reads_writes(node.fallback)
        return p_reads | f_reads | frozenset({"force_fallback"}), p_writes | f_writes
    if isinstance(node, (Seq, Par)):
        l_reads, l_writes = dag_reads_writes(node.left)
        r_reads, r_writes = dag_reads_writes(node.right)
        return l_reads | r_reads, l_writes | r_writes
    if isinstance(node, Speculate):
        p_reads, p_writes = dag_reads_writes(node.primary)
        s_reads, s_writes = dag_reads_writes(node.speculative)
        return p_reads | s_reads, p_writes | s_writes
    raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")


def _dag_commutes_map(node: DagNode) -> dict[str, frozenset[str]]:
    """Collect effect commutativity declarations from all EffectOps in *node*."""
    if isinstance(node, PureOp):
        return {}
    if isinstance(node, EffectOp):
        return {str(node.effect_tag): frozenset(str(t) for t in node.commutes_with)}
    if isinstance(node, (Seq, Par)):
        return _merge_commutes_maps(_dag_commutes_map(node.left), _dag_commutes_map(node.right))
    if isinstance(node, (Gate, Cache)):
        return _dag_commutes_map(node.body)
    if isinstance(node, Speculate):
        return _merge_commutes_maps(_dag_commutes_map(node.primary), _dag_commutes_map(node.speculative))
    if isinstance(node, Fallback):
        if node.primary_guaranteed:
            return _dag_commutes_map(node.primary)
        return _merge_commutes_maps(_dag_commutes_map(node.primary), _dag_commutes_map(node.fallback))
    raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")


def _merge_commutes_maps(
    left: Mapping[str, frozenset[str]],
    right: Mapping[str, frozenset[str]],
) -> dict[str, frozenset[str]]:
    merged: dict[str, frozenset[str]] = dict(left)
    for tag, peers in right.items():
        if tag in merged:
            merged[tag] = merged[tag] & peers
        else:
            merged[tag] = peers
    return merged


def _rw_disjoint(
    r1: frozenset[str],
    w1: frozenset[str],
    r2: frozenset[str],
    w2: frozenset[str],
) -> bool:
    """Return True iff two operations have no RAW, WAR, or WAW hazard."""
    return not (w1 & (r2 | w2)) and not (w2 & r1)


def _effects_mutually_commute(
    sig1: tuple[str, ...],
    comm1: Mapping[str, frozenset[str]],
    sig2: tuple[str, ...],
    comm2: Mapping[str, frozenset[str]],
) -> bool:
    """Return True iff every effect tag in ``sig1`` commutes with every tag in ``sig2``."""
    if not sig1 or not sig2:
        return True
    for t1 in sig1:
        if t1.startswith("fallback:"):
            return False
        peers1 = comm1.get(t1, frozenset())
        for t2 in sig2:
            if t2.startswith("fallback:"):
                return False
            peers2 = comm2.get(t2, frozenset())
            if t2 not in peers1 or t1 not in peers2:
                return False
    return True


def _extract_effect_tags_from_sig(sig: tuple[str, ...]) -> tuple[str, ...]:
    tags: list[str] = []
    for item in sig:
        if item.startswith("fallback:"):
            rest = item[len("fallback:"):]
            if rest:
                tags.extend(rest.split("|"))
        else:
            tags.append(item)
    return tuple(tags)


# ---------------------------------------------------------------------------
# 2. Union-Find E-Graph Core & Algebraic Rewrite Engine
# ---------------------------------------------------------------------------


class UnionFind:
    """Deterministic Union-Find with path compression and lowest-ID tie-breaking."""

    def __init__(self) -> None:
        self._parent: list[int] = []

    def make_set(self) -> int:
        eid = len(self._parent)
        self._parent.append(eid)
        return eid

    def find(self, eid: int) -> int:
        if eid < 0 or eid >= len(self._parent):
            raise IndexError(f"e-class id out of range: {eid}")
        root = eid
        while self._parent[root] != root:
            root = self._parent[root]
        cur = eid
        while self._parent[cur] != root:
            nxt = self._parent[cur]
            self._parent[cur] = root
            cur = nxt
        return root

    def union(self, id1: int, id2: int) -> int:
        r1 = self.find(id1)
        r2 = self.find(id2)
        if r1 == r2:
            return r1
        low, high = (r1, r2) if r1 < r2 else (r2, r1)
        self._parent[high] = low
        return low

    def __len__(self) -> int:
        return len(self._parent)


@dataclass(frozen=True)
class ENode:
    """Hashable e-graph node referencing child e-class IDs."""

    kind: str
    children: tuple[int, ...] = ()
    attrs: tuple[tuple[str, Any], ...] = ()

    def canonicalize(self, find_fn: Callable[[int], int]) -> ENode:
        canon_children = tuple(find_fn(c) for c in self.children)
        if canon_children == self.children:
            return self
        return ENode(kind=self.kind, children=canon_children, attrs=self.attrs)

    def attr_dict(self) -> dict[str, Any]:
        return dict(self.attrs)

    def to_dag(self, child_dags: Sequence[DagNode]) -> DagNode:
        a = self.attr_dict()
        if self.kind == "PureOp":
            return PureOp(
                name=str(a["name"]),
                cost_usd=float(a["cost_usd"]),
                latency_ms=float(a["latency_ms"]),
                reads=tuple(str(x) for x in a["reads"]),
                writes=tuple(str(x) for x in a["writes"]),
                op_id=str(a["op_id"]),
            )
        if self.kind == "EffectOp":
            return EffectOp(
                name=str(a["name"]),
                effect_tag=str(a["effect_tag"]),
                cost_usd=float(a["cost_usd"]),
                latency_ms=float(a["latency_ms"]),
                commutes_with=tuple(str(x) for x in a["commutes_with"]),
                op_id=str(a["op_id"]),
            )
        if self.kind == "Seq":
            return Seq(left=child_dags[0], right=child_dags[1])
        if self.kind == "Par":
            return Par(left=child_dags[0], right=child_dags[1])
        if self.kind == "Gate":
            return Gate(
                guard=str(a["guard"]),
                body=child_dags[0],
                gate_cost_usd=float(a["gate_cost_usd"]),
                gate_latency_ms=float(a["gate_latency_ms"]),
            )
        if self.kind == "Cache":
            return Cache(
                body=child_dags[0],
                cache_key=str(a["cache_key"]),
                hit_cost_usd=float(a["hit_cost_usd"]),
                hit_latency_ms=float(a["hit_latency_ms"]),
            )
        if self.kind == "Speculate":
            return Speculate(
                primary=child_dags[0],
                speculative=child_dags[1],
                guard=str(a["guard"]),
            )
        if self.kind == "Fallback":
            return Fallback(
                primary=child_dags[0],
                fallback=child_dags[1],
                primary_guaranteed=bool(a["primary_guaranteed"]),
            )
        raise ValueError(f"Unknown ENode kind: {self.kind!r}")

    def node_cost(self, child_costs: Sequence[CostVector]) -> CostVector:
        a = self.attr_dict()
        if self.kind in ("PureOp", "EffectOp"):
            return CostVector(float(a["cost_usd"]), float(a["latency_ms"]))
        if self.kind == "Seq":
            return CostVector(
                child_costs[0].cost_usd + child_costs[1].cost_usd,
                child_costs[0].latency_ms + child_costs[1].latency_ms,
            )
        if self.kind == "Par":
            return CostVector(
                child_costs[0].cost_usd + child_costs[1].cost_usd,
                max(child_costs[0].latency_ms, child_costs[1].latency_ms),
            )
        if self.kind == "Gate":
            return CostVector(
                child_costs[0].cost_usd + float(a["gate_cost_usd"]),
                child_costs[0].latency_ms + float(a["gate_latency_ms"]),
            )
        if self.kind == "Cache":
            return CostVector(
                child_costs[0].cost_usd + float(a["hit_cost_usd"]),
                child_costs[0].latency_ms + float(a["hit_latency_ms"]),
            )
        if self.kind == "Speculate":
            return CostVector(
                child_costs[0].cost_usd + child_costs[1].cost_usd,
                max(child_costs[0].latency_ms, child_costs[1].latency_ms),
            )
        if self.kind == "Fallback":
            if bool(a["primary_guaranteed"]):
                return CostVector(child_costs[0].cost_usd + 0.0001, child_costs[0].latency_ms + 0.1)
            return CostVector(
                child_costs[0].cost_usd + 0.25 * child_costs[1].cost_usd + 0.001,
                child_costs[0].latency_ms + 0.25 * child_costs[1].latency_ms + 0.1,
            )
        raise ValueError(f"Unknown ENode kind: {self.kind!r}")


@dataclass(frozen=True)
class EClass:
    """Snapshot of a canonical equivalence class in an ``EGraph``."""

    eclass_id: int
    nodes: tuple[ENode, ...]
    effect_signature: tuple[str, ...]
    is_pure: bool
    reads: frozenset[str]
    writes: frozenset[str]
    commutes_with: dict[str, frozenset[str]]


@dataclass(frozen=True)
class RewriteRule:
    """Named algebraic rewrite rule applied over an ``EGraph``."""

    name: str
    apply: Callable[[EGraph], tuple[int, int]]


@dataclass(frozen=True)
class SaturationReceipt:
    """Verifiable receipt emitted by ``EGraph.saturate``."""

    root_eclass: int
    iterations: int
    saturated: bool
    total_enodes: int
    total_eclasses: int
    rewrites_applied: int
    rewrites_by_rule: dict[str, int]
    effect_barriers_preserved: int
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_eclass": int(self.root_eclass),
            "iterations": int(self.iterations),
            "saturated": bool(self.saturated),
            "total_enodes": int(self.total_enodes),
            "total_eclasses": int(self.total_eclasses),
            "rewrites_applied": int(self.rewrites_applied),
            "rewrites_by_rule": {k: int(v) for k, v in sorted(self.rewrites_by_rule.items())},
            "effect_barriers_preserved": int(self.effect_barriers_preserved),
            "receipt_hash": str(self.receipt_hash),
        }


class _MutableEClass:
    __slots__ = ("nodes", "effect_signature", "reads", "writes", "commutes_with")

    def __init__(
        self,
        nodes: set[ENode],
        effect_signature: tuple[str, ...],
        reads: frozenset[str],
        writes: frozenset[str],
        commutes_with: dict[str, frozenset[str]],
    ) -> None:
        self.nodes = nodes
        self.effect_signature = effect_signature
        self.reads = reads
        self.writes = writes
        self.commutes_with = commutes_with


class EGraph:
    """Effect-aware E-Graph with deterministic hashconsing and congruence closure."""

    def __init__(self) -> None:
        self._uf = UnionFind()
        self._memo: dict[ENode, int] = {}
        self._classes: dict[int, _MutableEClass] = {}
        self._pending: list[int] = []
        self.root_eclass: int = -1
        self._max_nodes: int | None = None

    def find(self, eid: int) -> int:
        return self._uf.find(eid)

    def _compute_enode_meta(
        self,
        enode: ENode,
    ) -> tuple[tuple[str, ...], frozenset[str], frozenset[str], dict[str, frozenset[str]]]:
        a = enode.attr_dict()
        if enode.kind == "PureOp":
            reads_t = tuple(a["reads"])
            writes_t = tuple(a["writes"])
            reads = frozenset(reads_t) if reads_t else frozenset({"x"})
            writes = frozenset(writes_t) if writes_t else frozenset({f"out_{a['name']}"})
            return (), reads, writes, {}
        if enode.kind == "EffectOp":
            tag = str(a["effect_tag"])
            comm = {tag: frozenset(str(x) for x in a["commutes_with"])}
            return (tag,), frozenset(), frozenset({f"effect_state_{tag}"}), comm
        if enode.kind == "Seq":
            lc = self._classes[self.find(enode.children[0])]
            rc = self._classes[self.find(enode.children[1])]
            return (
                lc.effect_signature + rc.effect_signature,
                lc.reads | rc.reads,
                lc.writes | rc.writes,
                _merge_commutes_maps(lc.commutes_with, rc.commutes_with),
            )
        if enode.kind == "Par":
            lc = self._classes[self.find(enode.children[0])]
            rc = self._classes[self.find(enode.children[1])]
            return (
                _combine_par_effects(lc.effect_signature, rc.effect_signature),
                lc.reads | rc.reads,
                lc.writes | rc.writes,
                _merge_commutes_maps(lc.commutes_with, rc.commutes_with),
            )
        if enode.kind == "Gate":
            bc = self._classes[self.find(enode.children[0])]
            return (
                bc.effect_signature,
                bc.reads | frozenset({f"guard_{a['guard']}"}),
                bc.writes,
                dict(bc.commutes_with),
            )
        if enode.kind == "Cache":
            bc = self._classes[self.find(enode.children[0])]
            return bc.effect_signature, bc.reads, bc.writes, dict(bc.commutes_with)
        if enode.kind == "Speculate":
            pc = self._classes[self.find(enode.children[0])]
            sc = self._classes[self.find(enode.children[1])]
            return (
                pc.effect_signature + sc.effect_signature,
                pc.reads | sc.reads,
                pc.writes | sc.writes,
                _merge_commutes_maps(pc.commutes_with, sc.commutes_with),
            )
        if enode.kind == "Fallback":
            pc = self._classes[self.find(enode.children[0])]
            if bool(a["primary_guaranteed"]):
                return pc.effect_signature, pc.reads, pc.writes, dict(pc.commutes_with)
            fc = self._classes[self.find(enode.children[1])]
            return (
                _combine_fallback_effects(pc.effect_signature, fc.effect_signature, False),
                pc.reads | fc.reads | frozenset({"force_fallback"}),
                pc.writes | fc.writes,
                _merge_commutes_maps(pc.commutes_with, fc.commutes_with),
            )
        raise ValueError(f"Unknown ENode kind: {enode.kind!r}")

    def total_enodes(self) -> int:
        return sum(len(cls.nodes) for cls in self._classes.values())

    def total_eclasses(self) -> int:
        return len(self._classes)

    def can_add_node(self) -> bool:
        if self._max_nodes is None:
            return True
        return self.total_enodes() < self._max_nodes

    def add_enode(self, enode: ENode) -> int:
        """Hashcons *enode* into the e-graph and return its canonical e-class ID."""
        canon = enode.canonicalize(self.find)
        existing = self._memo.get(canon)
        if existing is not None:
            return self.find(existing)
        eid = self._uf.make_set()
        sig, reads, writes, comm = self._compute_enode_meta(canon)
        self._classes[eid] = _MutableEClass(
            nodes={canon},
            effect_signature=sig,
            reads=reads,
            writes=writes,
            commutes_with=comm,
        )
        self._memo[canon] = eid
        return eid

    def add_dag(self, node: DagNode) -> int:
        """Recursively insert *node* into the e-graph and return its root e-class ID."""
        if isinstance(node, PureOp):
            enode = ENode(
                kind="PureOp",
                children=(),
                attrs=(
                    ("cost_usd", float(node.cost_usd)),
                    ("latency_ms", float(node.latency_ms)),
                    ("name", str(node.name)),
                    ("op_id", str(node.op_id)),
                    ("reads", tuple(str(x) for x in node.reads)),
                    ("writes", tuple(str(x) for x in node.writes)),
                ),
            )
        elif isinstance(node, EffectOp):
            enode = ENode(
                kind="EffectOp",
                children=(),
                attrs=(
                    ("commutes_with", tuple(str(x) for x in node.commutes_with)),
                    ("cost_usd", float(node.cost_usd)),
                    ("effect_tag", str(node.effect_tag)),
                    ("latency_ms", float(node.latency_ms)),
                    ("name", str(node.name)),
                    ("op_id", str(node.op_id)),
                ),
            )
        elif isinstance(node, Seq):
            l_id = self.add_dag(node.left)
            r_id = self.add_dag(node.right)
            enode = ENode(kind="Seq", children=(l_id, r_id), attrs=())
        elif isinstance(node, Par):
            l_id = self.add_dag(node.left)
            r_id = self.add_dag(node.right)
            enode = ENode(kind="Par", children=(l_id, r_id), attrs=())
        elif isinstance(node, Gate):
            b_id = self.add_dag(node.body)
            enode = ENode(
                kind="Gate",
                children=(b_id,),
                attrs=(
                    ("gate_cost_usd", float(node.gate_cost_usd)),
                    ("gate_latency_ms", float(node.gate_latency_ms)),
                    ("guard", str(node.guard)),
                ),
            )
        elif isinstance(node, Cache):
            b_id = self.add_dag(node.body)
            enode = ENode(
                kind="Cache",
                children=(b_id,),
                attrs=(
                    ("cache_key", str(node.cache_key)),
                    ("hit_cost_usd", float(node.hit_cost_usd)),
                    ("hit_latency_ms", float(node.hit_latency_ms)),
                ),
            )
        elif isinstance(node, Speculate):
            p_id = self.add_dag(node.primary)
            s_id = self.add_dag(node.speculative)
            enode = ENode(
                kind="Speculate",
                children=(p_id, s_id),
                attrs=(("guard", str(node.guard)),),
            )
        elif isinstance(node, Fallback):
            p_id = self.add_dag(node.primary)
            f_id = self.add_dag(node.fallback)
            enode = ENode(
                kind="Fallback",
                children=(p_id, f_id),
                attrs=(("primary_guaranteed", bool(node.primary_guaranteed)),),
            )
        else:
            raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")
        eid = self.add_enode(enode)
        self.root_eclass = eid
        return eid

    def union(self, id1: int, id2: int) -> int:
        """Merge e-classes *id1* and *id2* after verifying effect compatibility."""
        r1 = self.find(id1)
        r2 = self.find(id2)
        if r1 == r2:
            return r1
        c1 = self._classes[r1]
        c2 = self._classes[r2]
        if c1.effect_signature != c2.effect_signature:
            raise ValueError(
                f"Cannot union e-classes {r1} and {r2} with incompatible effect signatures: "
                f"{c1.effect_signature!r} vs {c2.effect_signature!r}"
            )
        keep = self._uf.union(r1, r2)
        drop = r2 if keep == r1 else r1
        keep_cls = self._classes[keep]
        drop_cls = self._classes.pop(drop)
        keep_cls.nodes.update(drop_cls.nodes)
        keep_cls.reads = keep_cls.reads | drop_cls.reads
        keep_cls.writes = keep_cls.writes | drop_cls.writes
        keep_cls.commutes_with = _merge_commutes_maps(keep_cls.commutes_with, drop_cls.commutes_with)
        self._pending.append(keep)
        if self.root_eclass in (r1, r2):
            self.root_eclass = keep
        return keep

    def eclass(self, eid: int) -> EClass:
        """Return an immutable snapshot of canonical e-class *eid*."""
        root = self.find(eid)
        cls = self._classes[root]
        sorted_nodes = tuple(sorted(cls.nodes, key=_enode_sort_key))
        return EClass(
            eclass_id=root,
            nodes=sorted_nodes,
            effect_signature=cls.effect_signature,
            is_pure=len(cls.effect_signature) == 0,
            reads=cls.reads,
            writes=cls.writes,
            commutes_with=dict(cls.commutes_with),
        )

    @property
    def eclasses(self) -> dict[int, EClass]:
        """Return a mapping of canonical e-class ID to immutable ``EClass`` snapshot."""
        return {eid: self.eclass(eid) for eid in sorted(self._classes)}

    def rebuild(self) -> int:
        """Run worklist congruence closure until fixpoint; return merge count."""
        merges = 0
        while self._pending:
            self._pending.clear()
            new_memo: dict[ENode, int] = {}
            to_union: list[tuple[int, int]] = []
            for eid in sorted(list(self._classes)):
                if eid not in self._classes:
                    continue
                cls = self._classes[eid]
                rebuilt_nodes: set[ENode] = set()
                for node in cls.nodes:
                    canon = node.canonicalize(self.find)
                    rebuilt_nodes.add(canon)
                    prev = new_memo.get(canon)
                    if prev is None:
                        new_memo[canon] = eid
                    else:
                        p_root = self.find(prev)
                        e_root = self.find(eid)
                        if p_root != e_root:
                            to_union.append((p_root, e_root))
                cls.nodes = rebuilt_nodes
            self._memo = new_memo
            for a, b in to_union:
                if self.find(a) != self.find(b):
                    self.union(a, b)
                    merges += 1
        return merges

    def saturate(
        self,
        max_iterations: int = 12,
        max_nodes: int = 4096,
        rules: Sequence[RewriteRule] | None = None,
    ) -> SaturationReceipt:
        """Apply algebraic rewrite rules until fixpoint or budget exhaustion."""
        if max_iterations < 0:
            raise ValueError("max_iterations must be >= 0")
        if max_nodes < 1:
            raise ValueError("max_nodes must be >= 1")
        active_rules = tuple(rules) if rules is not None else default_rewrite_rules()
        self._max_nodes = max_nodes
        rewrites_by_rule: dict[str, int] = {r.name: 0 for r in active_rules}
        total_rewrites = 0
        total_barriers = 0
        saturated = False
        iterations = 0

        try:
            for it in range(1, max_iterations + 1):
                iterations = it
                before_nodes = self.total_enodes()
                before_classes = self.total_eclasses()
                iter_rewrites = 0
                for rule in active_rules:
                    applied, barriers = rule.apply(self)
                    rewrites_by_rule[rule.name] = rewrites_by_rule.get(rule.name, 0) + applied
                    total_rewrites += applied
                    iter_rewrites += applied
                    total_barriers += barriers
                    if self.total_enodes() >= max_nodes:
                        break
                merges = self.rebuild()
                after_nodes = self.total_enodes()
                after_classes = self.total_eclasses()
                if after_nodes >= max_nodes:
                    saturated = False
                    break
                if iter_rewrites == 0 and merges == 0 and after_nodes == before_nodes and after_classes == before_classes:
                    saturated = True
                    break
        finally:
            self._max_nodes = None

        root = self.find(self.root_eclass) if self.root_eclass >= 0 else -1
        payload = {
            "root_eclass": root,
            "iterations": iterations,
            "saturated": saturated,
            "total_enodes": self.total_enodes(),
            "total_eclasses": self.total_eclasses(),
            "rewrites_applied": total_rewrites,
            "rewrites_by_rule": {k: int(v) for k, v in sorted(rewrites_by_rule.items())},
            "effect_barriers_preserved": total_barriers,
        }
        return SaturationReceipt(
            root_eclass=root,
            iterations=iterations,
            saturated=saturated,
            total_enodes=payload["total_enodes"],
            total_eclasses=payload["total_eclasses"],
            rewrites_applied=total_rewrites,
            rewrites_by_rule=payload["rewrites_by_rule"],
            effect_barriers_preserved=total_barriers,
            receipt_hash=_sha256_hex(payload),
        )


def _enode_sort_key(enode: ENode) -> tuple[str, tuple[int, ...], str]:
    return (enode.kind, enode.children, _canonical_json(list(enode.attrs)))


def _classes_commute(eg: EGraph, a_id: int, b_id: int) -> tuple[bool, bool]:
    """Return ``(commutes, blocked_by_effect)`` for e-classes *a_id* and *b_id*."""
    ca = eg.eclass(a_id)
    cb = eg.eclass(b_id)
    rw_ok = _rw_disjoint(ca.reads, ca.writes, cb.reads, cb.writes)
    if ca.is_pure and cb.is_pure:
        return rw_ok, False
    effects_ok = _effects_mutually_commute(
        ca.effect_signature,
        ca.commutes_with,
        cb.effect_signature,
        cb.commutes_with,
    )
    if effects_ok and rw_ok:
        return True, False
    return False, True


def _add_and_union(eg: EGraph, target_eid: int, new_node: ENode) -> bool:
    """Add *new_node* and union with *target_eid* if novel; return True if graph changed."""
    canon = new_node.canonicalize(eg.find)
    existing = eg._memo.get(canon)
    if existing is not None:
        if eg.find(existing) == eg.find(target_eid):
            return False
        eg.union(target_eid, existing)
        return True
    if not eg.can_add_node():
        return False
    new_id = eg.add_enode(canon)
    eg.union(target_eid, new_id)
    return True


def _rule_par_commutativity(eg: EGraph) -> tuple[int, int]:
    applied = 0
    barriers = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Par":
                continue
            a, b = node.children
            commutes, blocked = _classes_commute(eg, a, b)
            if not commutes:
                if blocked:
                    barriers += 1
                continue
            swapped = ENode(kind="Par", children=(b, a), attrs=())
            if _add_and_union(eg, cls.eclass_id, swapped):
                applied += 1
    return applied, barriers


def _rule_par_associativity(eg: EGraph) -> tuple[int, int]:
    applied = 0
    barriers = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Par":
                continue
            left_id, right_id = node.children
            left_cls = eg.eclass(left_id)
            for lnode in left_cls.nodes:
                if lnode.kind != "Par":
                    continue
                a, b = lnode.children
                c = right_id
                ok_ab, blk_ab = _classes_commute(eg, a, b)
                ok_bc, blk_bc = _classes_commute(eg, b, c)
                ok_ac, blk_ac = _classes_commute(eg, a, c)
                if not (ok_ab and ok_bc and ok_ac):
                    if blk_ab or blk_bc or blk_ac:
                        barriers += 1
                    continue
                if not eg.can_add_node():
                    return applied, barriers
                bc_id = eg.add_enode(ENode(kind="Par", children=(b, c), attrs=()))
                if _add_and_union(eg, cls.eclass_id, ENode(kind="Par", children=(a, bc_id), attrs=())):
                    applied += 1
            right_cls = eg.eclass(right_id)
            for rnode in right_cls.nodes:
                if rnode.kind != "Par":
                    continue
                a = left_id
                b, c = rnode.children
                ok_ab, blk_ab = _classes_commute(eg, a, b)
                ok_bc, blk_bc = _classes_commute(eg, b, c)
                ok_ac, blk_ac = _classes_commute(eg, a, c)
                if not (ok_ab and ok_bc and ok_ac):
                    if blk_ab or blk_bc or blk_ac:
                        barriers += 1
                    continue
                if not eg.can_add_node():
                    return applied, barriers
                ab_id = eg.add_enode(ENode(kind="Par", children=(a, b), attrs=()))
                if _add_and_union(eg, cls.eclass_id, ENode(kind="Par", children=(ab_id, c), attrs=())):
                    applied += 1
    return applied, barriers


def _rule_seq_associativity(eg: EGraph) -> tuple[int, int]:
    applied = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Seq":
                continue
            left_id, right_id = node.children
            left_cls = eg.eclass(left_id)
            for lnode in left_cls.nodes:
                if lnode.kind != "Seq":
                    continue
                a, b = lnode.children
                c = right_id
                if not eg.can_add_node():
                    return applied, 0
                bc_id = eg.add_enode(ENode(kind="Seq", children=(b, c), attrs=()))
                if _add_and_union(eg, cls.eclass_id, ENode(kind="Seq", children=(a, bc_id), attrs=())):
                    applied += 1
            right_cls = eg.eclass(right_id)
            for rnode in right_cls.nodes:
                if rnode.kind != "Seq":
                    continue
                a = left_id
                b, c = rnode.children
                if not eg.can_add_node():
                    return applied, 0
                ab_id = eg.add_enode(ENode(kind="Seq", children=(a, b), attrs=()))
                if _add_and_union(eg, cls.eclass_id, ENode(kind="Seq", children=(ab_id, c), attrs=())):
                    applied += 1
    return applied, 0


def _rule_cache_idempotence(eg: EGraph) -> tuple[int, int]:
    applied = 0
    barriers = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Cache":
                continue
            outer_a = node.attr_dict()
            k2 = str(outer_a["cache_key"])
            inner_cls = eg.eclass(node.children[0])
            for inode in inner_cls.nodes:
                if inode.kind != "Cache":
                    continue
                inner_a = inode.attr_dict()
                k1 = str(inner_a["cache_key"])
                if not (k1 == k2 or not k1 or not k2):
                    continue
                x_id = inode.children[0]
                if not eg.eclass(x_id).is_pure:
                    barriers += 1
                    continue
                merged_key = k1 or k2
                hit_cost = min(float(outer_a["hit_cost_usd"]), float(inner_a["hit_cost_usd"]))
                hit_lat = min(float(outer_a["hit_latency_ms"]), float(inner_a["hit_latency_ms"]))
                collapsed = ENode(
                    kind="Cache",
                    children=(x_id,),
                    attrs=(
                        ("cache_key", merged_key),
                        ("hit_cost_usd", hit_cost),
                        ("hit_latency_ms", hit_lat),
                    ),
                )
                if _add_and_union(eg, cls.eclass_id, collapsed):
                    applied += 1
    return applied, barriers


def _rule_gate_idempotence(eg: EGraph) -> tuple[int, int]:
    applied = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Gate":
                continue
            outer_a = node.attr_dict()
            g_outer = str(outer_a["guard"])
            inner_cls = eg.eclass(node.children[0])
            for inode in inner_cls.nodes:
                if inode.kind != "Gate":
                    continue
                inner_a = inode.attr_dict()
                if str(inner_a["guard"]) != g_outer:
                    continue
                x_id = inode.children[0]
                g_cost = min(float(outer_a["gate_cost_usd"]), float(inner_a["gate_cost_usd"]))
                g_lat = min(float(outer_a["gate_latency_ms"]), float(inner_a["gate_latency_ms"]))
                collapsed = ENode(
                    kind="Gate",
                    children=(x_id,),
                    attrs=(
                        ("gate_cost_usd", g_cost),
                        ("gate_latency_ms", g_lat),
                        ("guard", g_outer),
                    ),
                )
                if _add_and_union(eg, cls.eclass_id, collapsed):
                    applied += 1
    return applied, 0


def _rule_pure_parallel_hoist(eg: EGraph) -> tuple[int, int]:
    applied = 0
    barriers = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Seq":
                continue
            a_id, b_id = node.children
            ca = eg.eclass(a_id)
            cb = eg.eclass(b_id)
            if not ca.is_pure or not cb.is_pure:
                barriers += 1
                continue
            if not _rw_disjoint(ca.reads, ca.writes, cb.reads, cb.writes):
                continue
            if _add_and_union(eg, cls.eclass_id, ENode(kind="Par", children=(a_id, b_id), attrs=())):
                applied += 1
    return applied, barriers


def _rule_pure_speculative_hoist(eg: EGraph) -> tuple[int, int]:
    applied = 0
    barriers = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind == "Seq":
                left_id, b_id = node.children
                left_cls = eg.eclass(left_id)
                cb = eg.eclass(b_id)
                for lnode in left_cls.nodes:
                    if lnode.kind != "Gate":
                        continue
                    g = str(lnode.attr_dict()["guard"])
                    a_id = lnode.children[0]
                    ca = eg.eclass(a_id)
                    if not cb.is_pure or not ca.is_pure:
                        barriers += 1
                        continue
                    if not _rw_disjoint(left_cls.reads, ca.writes, cb.reads, cb.writes):
                        continue
                    spec = ENode(
                        kind="Speculate",
                        children=(left_id, b_id),
                        attrs=(("guard", g),),
                    )
                    if _add_and_union(eg, cls.eclass_id, spec):
                        applied += 1
            elif node.kind == "Speculate":
                p_id, s_id = node.children
                cp = eg.eclass(p_id)
                cs = eg.eclass(s_id)
                if not cp.is_pure or not cs.is_pure:
                    barriers += 1
                    continue
                if not _rw_disjoint(cp.reads, cp.writes, cs.reads, cs.writes):
                    continue
                if _add_and_union(eg, cls.eclass_id, ENode(kind="Par", children=(p_id, s_id), attrs=())):
                    applied += 1
    return applied, barriers


def _rule_dead_fallback_elimination(eg: EGraph) -> tuple[int, int]:
    applied = 0
    for cls in list(eg.eclasses.values()):
        for node in cls.nodes:
            if node.kind != "Fallback":
                continue
            p_id, f_id = node.children
            pg = bool(node.attr_dict()["primary_guaranteed"])
            if pg or eg.find(p_id) == eg.find(f_id):
                p_root = eg.find(p_id)
                if p_root != cls.eclass_id:
                    eg.union(cls.eclass_id, p_root)
                    applied += 1
    return applied, 0


def default_rewrite_rules() -> tuple[RewriteRule, ...]:
    """Return the 8 sound default algebraic rewrite rules."""
    return (
        RewriteRule(name="par_commutativity", apply=_rule_par_commutativity),
        RewriteRule(name="par_associativity", apply=_rule_par_associativity),
        RewriteRule(name="seq_associativity", apply=_rule_seq_associativity),
        RewriteRule(name="cache_idempotence", apply=_rule_cache_idempotence),
        RewriteRule(name="gate_idempotence", apply=_rule_gate_idempotence),
        RewriteRule(name="pure_parallel_hoist", apply=_rule_pure_parallel_hoist),
        RewriteRule(name="pure_speculative_hoist", apply=_rule_pure_speculative_hoist),
        RewriteRule(name="dead_fallback_elimination", apply=_rule_dead_fallback_elimination),
    )


# ---------------------------------------------------------------------------
# 3. Effect-Aware Statewalk Pareto DP Extractor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtractionResult:
    """Result and audit metadata from ``StatewalkDPExtractor``."""

    extracted_dag: DagNode
    extracted_hash: str
    input_hash: str
    input_cost: CostVector
    extracted_cost: CostVector
    cost_delta_usd: float
    latency_delta_ms: float
    pareto_frontier_size: int
    dp_states_visited: int
    effect_signature_before: tuple[str, ...]
    effect_signature_after: tuple[str, ...]
    effect_barrier_preserved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "extracted_dag": dag_to_dict(self.extracted_dag),
            "extracted_hash": str(self.extracted_hash),
            "input_hash": str(self.input_hash),
            "input_cost": self.input_cost.to_dict(),
            "extracted_cost": self.extracted_cost.to_dict(),
            "cost_delta_usd": round(float(self.cost_delta_usd), 8),
            "latency_delta_ms": round(float(self.latency_delta_ms), 6),
            "pareto_frontier_size": int(self.pareto_frontier_size),
            "dp_states_visited": int(self.dp_states_visited),
            "effect_signature_before": list(self.effect_signature_before),
            "effect_signature_after": list(self.effect_signature_after),
            "effect_barrier_preserved": bool(self.effect_barrier_preserved),
        }


def _prune_pareto(
    candidates: Sequence[tuple[CostVector, DagNode]],
    *,
    cost_weight: float,
    latency_weight: float,
    limit: int,
) -> list[tuple[CostVector, DagNode]]:
    """Deduplicate by canonical DAG hash, remove dominated entries, and cap size."""
    by_hash: dict[str, tuple[CostVector, DagNode]] = {}
    for cv, dag in candidates:
        h = canonical_dag_hash(dag)
        prev = by_hash.get(h)
        if prev is None or cv.scalar(cost_weight, latency_weight) < prev[0].scalar(cost_weight, latency_weight):
            by_hash[h] = (cv, dag)

    items = list(by_hash.values())
    items.sort(key=lambda pair: (pair[0].scalar(cost_weight, latency_weight), pair[0].cost_usd, pair[0].latency_ms, canonical_dag_hash(pair[1])))
    frontier: list[tuple[CostVector, DagNode]] = []
    for cv, dag in items:
        if any(f_cv.dominates(cv) for f_cv, _ in frontier):
            continue
        frontier = [(f_cv, f_dag) for f_cv, f_dag in frontier if not cv.dominates(f_cv)]
        frontier.append((cv, dag))
    frontier.sort(key=lambda pair: (pair[0].scalar(cost_weight, latency_weight), canonical_dag_hash(pair[1])))
    return frontier[: max(1, limit)]


class StatewalkDPExtractor:
    """Effect-aware dynamic programming Pareto extractor over an ``EGraph``."""

    def __init__(
        self,
        egraph: EGraph | None = None,
        *,
        root_eclass: int | None = None,
        original_dag: DagNode | None = None,
        cost_weight: float = 1.0,
        latency_weight: float = 0.001,
        pareto_limit: int = DEFAULT_PARETO_LIMIT,
        max_dp_passes: int = 16,
    ) -> None:
        self._egraph = egraph
        self._root_eclass = root_eclass
        self._original_dag = original_dag
        self.cost_weight = float(cost_weight)
        self.latency_weight = float(latency_weight)
        self.pareto_limit = max(1, int(pareto_limit))
        self.max_dp_passes = max(1, int(max_dp_passes))

    def _combine_node_frontiers(
        self,
        node: ENode,
        child_frontiers: Sequence[list[tuple[CostVector, DagNode]]],
    ) -> list[tuple[CostVector, DagNode]]:
        if not child_frontiers:
            dag = node.to_dag(())
            return [(node.node_cost(()), dag)]
        if len(child_frontiers) == 1:
            return [
                (node.node_cost((c0,)), node.to_dag((d0,)))
                for c0, d0 in child_frontiers[0]
            ]
        out: list[tuple[CostVector, DagNode]] = []
        for c0, d0 in child_frontiers[0]:
            for c1, d1 in child_frontiers[1]:
                out.append((node.node_cost((c0, c1)), node.to_dag((d0, d1))))
        return out

    def extract(
        self,
        egraph: EGraph | None = None,
        root_eclass: int | None = None,
        original_dag: DagNode | None = None,
    ) -> ExtractionResult:
        """Extract the Pareto-optimal effect-preserving ``DagNode`` from *egraph*."""
        eg = egraph if egraph is not None else self._egraph
        r_id = root_eclass if root_eclass is not None else self._root_eclass
        orig = original_dag if original_dag is not None else self._original_dag
        if eg is None or r_id is None or orig is None:
            raise ValueError("extract() requires egraph, root_eclass, and original_dag")
        egraph = eg
        root_eclass = r_id
        original_dag = orig
        root = egraph.find(root_eclass)
        input_hash = canonical_dag_hash(original_dag)
        input_cost = dag_metrics(original_dag)
        sig_before = dag_effect_signature(original_dag)

        classes = list(egraph.eclasses.values())
        # DP state key: (eclass_id, effect_state_token)
        frontiers: dict[tuple[int, tuple[str, ...]], list[tuple[CostVector, DagNode]]] = {}
        dp_states_visited = 0

        # Track cycle-breaking visiting set for reachability inspection.
        visiting: set[tuple[int, tuple[str, ...]]] = set()

        def _state_key(eid: int) -> tuple[int, tuple[str, ...]]:
            canon = egraph.find(eid)
            return (canon, egraph.eclass(canon).effect_signature)

        # Iterative Bellman-Ford-style Pareto frontier fixpoint (cycle-safe).
        for _ in range(self.max_dp_passes):
            changed = False
            for cls in classes:
                skey = (cls.eclass_id, cls.effect_signature)
                if skey in visiting:
                    continue
                visiting.add(skey)
                dp_states_visited += 1
                try:
                    candidates: list[tuple[CostVector, DagNode]] = list(frontiers.get(skey, ()))
                    for node in cls.nodes:
                        if not node.children:
                            candidates.extend(self._combine_node_frontiers(node, ()))
                            continue
                        child_lists: list[list[tuple[CostVector, DagNode]]] = []
                        ready = True
                        for child_id in node.children:
                            ckey = _state_key(child_id)
                            cf = frontiers.get(ckey)
                            if not cf:
                                ready = False
                                break
                            child_lists.append(cf)
                        if ready:
                            candidates.extend(self._combine_node_frontiers(node, child_lists))
                    if not candidates:
                        continue
                    pruned = _prune_pareto(
                        candidates,
                        cost_weight=self.cost_weight,
                        latency_weight=self.latency_weight,
                        limit=self.pareto_limit,
                    )
                    prev = frontiers.get(skey, [])
                    prev_sig = [(canonical_dag_hash(d), c.cost_usd, c.latency_ms) for c, d in prev]
                    new_sig = [(canonical_dag_hash(d), c.cost_usd, c.latency_ms) for c, d in pruned]
                    if new_sig != prev_sig:
                        frontiers[skey] = pruned
                        changed = True
                finally:
                    visiting.discard(skey)
            if not changed:
                break

        root_key = (root, egraph.eclass(root).effect_signature)
        root_frontier = frontiers.get(root_key, [])
        valid_candidates = [
            (cv, dag)
            for cv, dag in root_frontier
            if dag_effect_signature(dag) == sig_before
        ]
        if not valid_candidates:
            valid_candidates = [(input_cost, original_dag)]

        valid_candidates = _prune_pareto(
            valid_candidates,
            cost_weight=self.cost_weight,
            latency_weight=self.latency_weight,
            limit=self.pareto_limit,
        )
        best_cost, best_dag = valid_candidates[0]
        sig_after = dag_effect_signature(best_dag)
        return ExtractionResult(
            extracted_dag=best_dag,
            extracted_hash=canonical_dag_hash(best_dag),
            input_hash=input_hash,
            input_cost=input_cost,
            extracted_cost=best_cost,
            cost_delta_usd=best_cost.cost_usd - input_cost.cost_usd,
            latency_delta_ms=best_cost.latency_ms - input_cost.latency_ms,
            pareto_frontier_size=len(valid_candidates),
            dp_states_visited=dp_states_visited,
            effect_signature_before=sig_before,
            effect_signature_after=sig_after,
            effect_barrier_preserved=(sig_after == sig_before),
        )


# ---------------------------------------------------------------------------
# 4. Differential Equivalence Oracle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExecutionTrace:
    """Deterministic execution trace for a DAG on one input state vector."""

    final_state: dict[str, Any]
    effect_trace: tuple[str, ...]
    output_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "final_state": dict(self.final_state),
            "effect_trace": list(self.effect_trace),
            "output_hash": str(self.output_hash),
        }


@dataclass(frozen=True)
class DifferentialReport:
    """Differential equivalence report across seeded test vectors."""

    equivalent: bool
    vectors_tested: int
    vectors_passed: int
    seed: int
    first_mismatch: dict[str, Any] | None
    effect_trace_match: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "equivalent": bool(self.equivalent),
            "vectors_tested": int(self.vectors_tested),
            "vectors_passed": int(self.vectors_passed),
            "seed": int(self.seed),
            "first_mismatch": dict(self.first_mismatch) if self.first_mismatch is not None else None,
            "effect_trace_match": bool(self.effect_trace_match),
        }


def _eval_node(
    node: DagNode,
    state: dict[str, Any],
    effect_trace: list[str],
) -> tuple[dict[str, Any], list[str]]:
    if isinstance(node, PureOp):
        reads = node.reads if node.reads else ("x",)
        writes = node.writes if node.writes else (f"out_{node.name}",)
        read_snapshot = {k: state.get(k) for k in sorted(reads)}
        digest = _sha256_hex({"op": node.name, "reads": read_snapshot})[:16]
        next_state = dict(state)
        for wk in writes:
            next_state[wk] = f"{node.name}:{digest}"
        return next_state, list(effect_trace)

    if isinstance(node, EffectOp):
        next_trace = list(effect_trace)
        next_trace.append(str(node.effect_tag))
        next_state = dict(state)
        # Check if previous effect state should be folded in cleanly.
        effect_key = f"effect_state_{node.effect_tag}"
        next_state[effect_key] = _sha256_hex(
            {
                "op": node.name,
                "tag": node.effect_tag,
                "prev": state.get(effect_key),
                "trace": next_trace,
            }
        )[:16]
        return next_state, next_trace

    if isinstance(node, Seq):
        mid_state, mid_trace = _eval_node(node.left, state, effect_trace)
        return _eval_node(node.right, mid_state, mid_trace)

    if isinstance(node, Par):
        snap_state = dict(state)
        snap_trace = list(effect_trace)
        l_state, l_trace = _eval_node(node.left, snap_state, snap_trace)
        r_state, r_trace = _eval_node(node.right, snap_state, snap_trace)
        prefix_len = len(snap_trace)
        l_new = l_trace[prefix_len:]
        r_new = r_trace[prefix_len:]

        merged = dict(snap_state)
        l_delta = {k: v for k, v in l_state.items() if snap_state.get(k) != v}
        r_delta = {k: v for k, v in r_state.items() if snap_state.get(k) != v}
        for key in sorted(set(l_delta) | set(r_delta)):
            if key in l_delta and key in r_delta and l_delta[key] != r_delta[key]:
                merged[key] = {"left": l_delta[key], "right": r_delta[key]}
            elif key in l_delta:
                merged[key] = l_delta[key]
            else:
                merged[key] = r_delta[key]

        l_sig = dag_effect_signature(node.left)
        r_sig = dag_effect_signature(node.right)
        if not l_new:
            combined_new = r_new
        elif not r_new:
            combined_new = l_new
        elif _effects_mutually_commute(l_sig, _dag_commutes_map(node.left), r_sig, _dag_commutes_map(node.right)):
            combined_new = sorted(l_new + r_new)
        else:
            combined_new = l_new + r_new
        return merged, snap_trace + combined_new

    if isinstance(node, Gate):
        if bool(state.get(f"guard_{node.guard}", True)):
            return _eval_node(node.body, state, effect_trace)
        return dict(state), list(effect_trace)

    if isinstance(node, Cache):
        return _eval_node(node.body, state, effect_trace)

    if isinstance(node, Speculate):
        mid_state, mid_trace = _eval_node(node.primary, state, effect_trace)
        return _eval_node(node.speculative, mid_state, mid_trace)

    if isinstance(node, Fallback):
        if not node.primary_guaranteed and bool(state.get("force_fallback", False)):
            return _eval_node(node.fallback, state, effect_trace)
        return _eval_node(node.primary, state, effect_trace)

    raise TypeError(f"Unsupported DAG node type: {type(node).__name__}")


def evaluate_dag(node: DagNode, initial_state: Mapping[str, Any]) -> ExecutionTrace:
    """Evaluate *node* deterministically on *initial_state*."""
    final_state, effect_trace = _eval_node(node, dict(initial_state), [])
    trace_tuple = tuple(effect_trace)
    output_hash = _sha256_hex({"final_state": final_state, "effect_trace": list(trace_tuple)})
    return ExecutionTrace(
        final_state=final_state,
        effect_trace=trace_tuple,
        output_hash=output_hash,
    )


def _collect_guards(node: DagNode) -> set[str]:
    if isinstance(node, (PureOp, EffectOp)):
        return set()
    if isinstance(node, Gate):
        return {str(node.guard)} | _collect_guards(node.body)
    if isinstance(node, Cache):
        return _collect_guards(node.body)
    if isinstance(node, (Seq, Par)):
        return _collect_guards(node.left) | _collect_guards(node.right)
    if isinstance(node, Speculate):
        return _collect_guards(node.primary) | _collect_guards(node.speculative)
    if isinstance(node, Fallback):
        return _collect_guards(node.primary) | _collect_guards(node.fallback)
    return set()


def _generate_input_vectors(
    original: DagNode,
    optimized: DagNode,
    *,
    num_vectors: int,
    seed: int,
) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    r1, _ = dag_reads_writes(original)
    r2, _ = dag_reads_writes(optimized)
    all_reads = sorted(k for k in (r1 | r2) if not k.startswith("guard_") and k != "force_fallback")
    if not all_reads:
        all_reads = ["x"]
    guards = sorted(_collect_guards(original) | _collect_guards(optimized))

    vectors: list[dict[str, Any]] = []
    for idx in range(max(1, num_vectors)):
        vec: dict[str, Any] = {}
        for key in all_reads:
            vec[key] = rng.randint(-1000, 1000) if idx % 2 == 0 else f"val_{rng.randint(0, 9999)}"
        for g_idx, g in enumerate(guards):
            vec[f"guard_{g}"] = bool((idx >> g_idx) & 1) if idx < (1 << min(len(guards), 6)) else rng.choice((True, False))
        vec["force_fallback"] = bool(idx % 3 == 0)
        vectors.append(vec)
    return vectors


def verify_differential_equivalence(
    original: DagNode,
    optimized: DagNode,
    *,
    num_vectors: int = 64,
    seed: int = 42,
) -> DifferentialReport:
    """Compare *original* and *optimized* across seeded deterministic state vectors."""
    vectors = _generate_input_vectors(original, optimized, num_vectors=num_vectors, seed=seed)
    passed = 0
    effect_trace_match = True
    first_mismatch: dict[str, Any] | None = None

    for idx, vec in enumerate(vectors):
        orig_trace = evaluate_dag(original, vec)
        opt_trace = evaluate_dag(optimized, vec)
        state_ok = orig_trace.final_state == opt_trace.final_state
        trace_ok = orig_trace.effect_trace == opt_trace.effect_trace
        hash_ok = orig_trace.output_hash == opt_trace.output_hash
        if not trace_ok:
            effect_trace_match = False
        if state_ok and trace_ok and hash_ok:
            passed += 1
        elif first_mismatch is None:
            first_mismatch = {
                "vector_index": idx,
                "input_state": dict(vec),
                "original": orig_trace.to_dict(),
                "optimized": opt_trace.to_dict(),
            }

    return DifferentialReport(
        equivalent=(passed == len(vectors)),
        vectors_tested=len(vectors),
        vectors_passed=passed,
        seed=int(seed),
        first_mismatch=first_mismatch,
        effect_trace_match=effect_trace_match,
    )


# ---------------------------------------------------------------------------
# 5. Top-Level Entrypoints, Benchmarks & Fail-Open Telemetry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptimizationResult:
    """End-to-end receipt returned by ``optimize_dag``."""

    input_hash: str
    extracted_hash: str
    improved: bool
    saturation: SaturationReceipt
    extraction: ExtractionResult
    differential: DifferentialReport
    receipt_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_hash": str(self.input_hash),
            "extracted_hash": str(self.extracted_hash),
            "improved": bool(self.improved),
            "saturation": self.saturation.to_dict(),
            "extraction": self.extraction.to_dict(),
            "differential": self.differential.to_dict(),
            "receipt_hash": str(self.receipt_hash),
        }


def build_benchmark_dag(scenario: str = "redundant_workflow") -> DagNode:
    """Construct a reproducible benchmark DAG for the named *scenario*."""
    if scenario == "redundant_workflow":
        cached_fetch = Cache(
            Cache(
                PureOp(
                    name="fetch_profile",
                    cost_usd=0.005,
                    latency_ms=12.0,
                    reads=("user_id",),
                    writes=("profile",),
                    op_id="op_fetch_profile",
                ),
                cache_key="profile_v1",
                hit_cost_usd=0.002,
                hit_latency_ms=3.0,
            ),
            cache_key="profile_v1",
            hit_cost_usd=0.002,
            hit_latency_ms=3.0,
        )
        gated_score = Gate(
            guard="g_auth",
            body=Gate(
                guard="g_auth",
                body=PureOp(
                    name="score_risk",
                    cost_usd=0.004,
                    latency_ms=10.0,
                    reads=("account_id",),
                    writes=("risk_score",),
                    op_id="op_score_risk",
                ),
                gate_cost_usd=0.001,
                gate_latency_ms=2.0,
            ),
            gate_cost_usd=0.001,
            gate_latency_ms=2.0,
        )
        dead_fb = Fallback(
            primary=PureOp(
                name="normalize_payload",
                cost_usd=0.003,
                latency_ms=8.0,
                reads=("raw_doc",),
                writes=("norm_doc",),
                op_id="op_normalize",
            ),
            fallback=PureOp(
                name="normalize_legacy",
                cost_usd=0.010,
                latency_ms=25.0,
                reads=("raw_doc",),
                writes=("norm_doc",),
                op_id="op_normalize_legacy",
            ),
            primary_guaranteed=True,
        )
        commit_effect = EffectOp(
            name="commit_audit",
            effect_tag="db_write",
            cost_usd=0.002,
            latency_ms=5.0,
            commutes_with=(),
            op_id="op_commit_audit",
        )
        return Seq(Seq(cached_fetch, gated_score), Seq(dead_fb, commit_effect))

    if scenario == "effect_barrier":
        prep = PureOp(
            name="prepare_order",
            cost_usd=0.001,
            latency_ms=4.0,
            reads=("cart",),
            writes=("order_draft",),
            op_id="op_prepare",
        )
        charge = EffectOp(
            name="charge_card",
            effect_tag="charge_card",
            cost_usd=0.004,
            latency_ms=18.0,
            commutes_with=(),
            op_id="op_charge",
        )
        receipt = EffectOp(
            name="send_receipt",
            effect_tag="send_receipt",
            cost_usd=0.001,
            latency_ms=6.0,
            commutes_with=(),
            op_id="op_receipt",
        )
        return Seq(prep, Seq(charge, receipt))

    if scenario == "speculative_pipeline":
        gated_primary = Gate(
            guard="g_flag",
            body=PureOp(
                name="fetch_a",
                cost_usd=0.003,
                latency_ms=14.0,
                reads=("seed_a",),
                writes=("out_a",),
                op_id="op_fetch_a",
            ),
            gate_cost_usd=0.0005,
            gate_latency_ms=1.0,
        )
        independent_prep = PureOp(
            name="prep_b",
            cost_usd=0.002,
            latency_ms=11.0,
            reads=("seed_b",),
            writes=("out_b",),
            op_id="op_prep_b",
        )
        return Seq(gated_primary, independent_prep)

    raise ValueError(f"Unknown benchmark scenario: {scenario!r}")


def _emit_organ_activation(
    *,
    action: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open DecisionContractV1 + DecisionEffectV1 emitter."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR")
    if not env_ops:
        return None
    ops_dir = Path(env_ops)
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:  # noqa: BLE001
        return None

    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": f"{ORGAN_ID}:{action}",
        "activation_mechanism": f"{ORGAN_ID}:{action}",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            ORGAN_ID,
            phase=f"frontier:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=ops_dir,
        )
    except Exception:  # noqa: BLE001
        return None


def saturate_dag(
    dag: DagNode,
    *,
    max_iterations: int = 12,
    max_nodes: int = 4096,
) -> dict[str, Any]:
    """Insert *dag* into a fresh ``EGraph``, saturate it, and return receipt dict."""
    eg = EGraph()
    eg.add_dag(dag)
    receipt = eg.saturate(max_iterations=max_iterations, max_nodes=max_nodes)
    receipt_dict = receipt.to_dict()
    return {
        "input_hash": canonical_dag_hash(dag),
        **receipt_dict,
        "saturation": receipt_dict,
    }


def optimize_dag(
    dag: DagNode,
    *,
    max_iterations: int = 12,
    max_nodes: int = 4096,
    cost_weight: float = 1.0,
    latency_weight: float = 0.001,
    verify_vectors: int = 64,
    seed: int = 42,
) -> OptimizationResult:
    """Run equality saturation, Pareto DP extraction, and differential verification."""
    input_hash = canonical_dag_hash(dag)
    eg = EGraph()
    root_id = eg.add_dag(dag)
    saturation = eg.saturate(max_iterations=max_iterations, max_nodes=max_nodes)

    extractor = StatewalkDPExtractor(
        cost_weight=cost_weight,
        latency_weight=latency_weight,
    )
    extraction = extractor.extract(eg, root_id, dag)
    differential = verify_differential_equivalence(
        dag,
        extraction.extracted_dag,
        num_vectors=verify_vectors,
        seed=seed,
    )
    improved = (
        differential.equivalent
        and (
            extraction.extracted_cost.dominates(extraction.input_cost)
            or extraction.extracted_cost.scalar(cost_weight, latency_weight)
            < extraction.input_cost.scalar(cost_weight, latency_weight) - 1e-12
        )
    )
    payload = {
        "input_hash": input_hash,
        "extracted_hash": extraction.extracted_hash,
        "improved": improved,
        "saturation_hash": saturation.receipt_hash,
        "differential_ok": differential.equivalent,
    }
    receipt_hash = _sha256_hex(payload)

    _emit_organ_activation(
        action="optimize_dag",
        before=f"cost={extraction.input_cost.cost_usd:.6f}:lat={extraction.input_cost.latency_ms:.3f}",
        after=f"cost={extraction.extracted_cost.cost_usd:.6f}:lat={extraction.extracted_cost.latency_ms:.3f}",
        receipt_id=receipt_hash,
        effective=bool(differential.equivalent),
        detail={
            "improved": improved,
            "rewrites_applied": saturation.rewrites_applied,
            "effect_barriers_preserved": saturation.effect_barriers_preserved,
            "vectors_tested": differential.vectors_tested,
        },
    )

    return OptimizationResult(
        input_hash=input_hash,
        extracted_hash=extraction.extracted_hash,
        improved=improved,
        saturation=saturation,
        extraction=extraction,
        differential=differential,
        receipt_hash=receipt_hash,
    )


def run_self_verification(*, seed: int = 42, num_vectors: int = 64) -> dict[str, Any]:
    """Run deterministic self-verification checks across built-in benchmark DAGs."""
    checks: list[dict[str, Any]] = []

    rw_dag = build_benchmark_dag("redundant_workflow")
    rw_res = optimize_dag(rw_dag, verify_vectors=num_vectors, seed=seed)
    rw_ok = (
        rw_res.differential.equivalent
        and rw_res.extraction.effect_barrier_preserved
        and rw_res.extraction.cost_delta_usd < 0.0
        and rw_res.extraction.latency_delta_ms < 0.0
    )
    checks.append(
        {
            "name": "redundant_workflow_improves_both_objectives",
            "ok": rw_ok,
            "cost_delta_usd": round(rw_res.extraction.cost_delta_usd, 8),
            "latency_delta_ms": round(rw_res.extraction.latency_delta_ms, 6),
            "equivalent": rw_res.differential.equivalent,
            "effect_signature": list(rw_res.extraction.effect_signature_after),
        }
    )

    eb_dag = build_benchmark_dag("effect_barrier")
    eb_res = optimize_dag(eb_dag, verify_vectors=num_vectors, seed=seed)
    eb_ok = (
        eb_res.differential.equivalent
        and eb_res.extraction.effect_signature_before == ("charge_card", "send_receipt")
        and eb_res.extraction.effect_signature_after == ("charge_card", "send_receipt")
        and eb_res.saturation.effect_barriers_preserved > 0
    )
    checks.append(
        {
            "name": "effect_barrier_preserves_order",
            "ok": eb_ok,
            "effect_signature_before": list(eb_res.extraction.effect_signature_before),
            "effect_signature_after": list(eb_res.extraction.effect_signature_after),
            "effect_barriers_preserved": eb_res.saturation.effect_barriers_preserved,
        }
    )

    sp_dag = build_benchmark_dag("speculative_pipeline")
    sp_res = optimize_dag(sp_dag, verify_vectors=num_vectors, seed=seed)
    sp_ok = (
        sp_res.differential.equivalent
        and sp_res.extraction.latency_delta_ms < 0.0
        and sp_res.extraction.effect_barrier_preserved
    )
    checks.append(
        {
            "name": "speculative_pipeline_reduces_latency",
            "ok": sp_ok,
            "latency_delta_ms": round(sp_res.extraction.latency_delta_ms, 6),
            "equivalent": sp_res.differential.equivalent,
        }
    )

    # Round-trip JSON check
    roundtrip_ok = canonical_dag_hash(dag_from_dict(dag_to_dict(rw_dag))) == canonical_dag_hash(rw_dag)
    checks.append({"name": "dag_json_roundtrip", "ok": roundtrip_ok})

    # Union guard check
    guard_ok = False
    eg = EGraph()
    id_a = eg.add_dag(EffectOp("a", effect_tag="t1"))
    id_b = eg.add_dag(EffectOp("b", effect_tag="t2"))
    try:
        eg.union(id_a, id_b)
    except ValueError:
        guard_ok = True
    checks.append({"name": "incompatible_effect_union_rejected", "ok": guard_ok})

    all_ok = all(bool(c["ok"]) for c in checks)
    payload = {
        "ok": all_ok,
        "checks": checks,
        "seed": int(seed),
        "num_vectors": int(num_vectors),
    }
    receipt_hash = _sha256_hex(payload)

    _emit_organ_activation(
        action="run_self_verification",
        before=f"checks={len(checks)}",
        after=f"ok={all_ok}",
        receipt_id=receipt_hash,
        effective=all_ok,
        detail={"passed": sum(1 for c in checks if c["ok"]), "total": len(checks)},
    )

    return {
        "ok": all_ok,
        "checks": checks,
        "seed": int(seed),
        "num_vectors": int(num_vectors),
        "receipt_hash": receipt_hash,
    }


__all__ = [
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "PureOp",
    "EffectOp",
    "Seq",
    "Par",
    "Gate",
    "Cache",
    "Speculate",
    "Fallback",
    "DagNode",
    "CostVector",
    "dag_to_dict",
    "dag_from_dict",
    "canonical_dag_hash",
    "dag_metrics",
    "dag_effect_signature",
    "is_pure_dag",
    "dag_reads_writes",
    "UnionFind",
    "ENode",
    "EClass",
    "RewriteRule",
    "SaturationReceipt",
    "EGraph",
    "default_rewrite_rules",
    "ExtractionResult",
    "StatewalkDPExtractor",
    "ExecutionTrace",
    "DifferentialReport",
    "evaluate_dag",
    "verify_differential_equivalence",
    "OptimizationResult",
    "build_benchmark_dag",
    "saturate_dag",
    "optimize_dag",
    "run_self_verification",
]
