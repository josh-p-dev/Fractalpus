"""Darwin Gödel Machine (DGM) open-ended lineage archive and parent selection.

Implements an extensible lineage tree over arbitrary evolutionary artifacts
(strategies, smartscripts, specialist overlays, topology routers, guards, or
custom kinds) with child-penalized sigmoid parent selection:

    w_i = sigmoid(alpha * (s_i - s0)) / (1 + c_i)

where ``s_i`` is node score and ``c_i`` is the direct child count. This keeps
high-scoring nodes attractive while preserving stepping-stone diversity across
under-explored branches.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import json
import math
import os
import random
import tempfile
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi._io import file_lock

__all__ = [
    "DGMSelectionConfig",
    "DGMNode",
    "LineageEdge",
    "ParentSelectionReceipt",
    "sigmoid",
    "DGMLineageArchive",
]

_RETRYABLE_WINDOWS_REPLACE_ERRORS = frozenset({5, 32})


def _utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 ``Z``."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_finite_float(value: Any, *, name: str) -> float:
    """Validate that ``value`` is a real finite number (rejecting bool, NaN, inf)."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite float, got bool")
    if not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def _validate_non_empty_str(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _replace_with_windows_retry(
    src: str,
    dst: str,
    *,
    max_attempts: int = 12,
    base_delay_s: float = 0.015,
    max_delay_s: float = 0.25,
) -> None:
    """Replace ``dst`` with ``src``, retrying transient Windows WinError 5/32."""
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            retryable = (
                winerror in _RETRYABLE_WINDOWS_REPLACE_ERRORS
                if winerror is not None
                else os.name == "nt" and isinstance(exc, PermissionError)
            )
            if not retryable or attempt + 1 >= attempts:
                raise
            delay = min(max_delay_s, base_delay_s * (2**attempt) * (0.5 + random.random()))
            time.sleep(delay)


def sigmoid(x: float) -> float:
    """Numerically stable logistic sigmoid ``1 / (1 + exp(-x))``."""
    val = _validate_finite_float(x, name="x")
    if val >= 0.0:
        z = math.exp(-val)
        return 1.0 / (1.0 + z)
    z = math.exp(val)
    return z / (1.0 + z)


@dataclass(frozen=True)
class DGMSelectionConfig:
    """Configuration for DGM child-penalized sigmoid parent selection."""

    alpha: float = 4.0
    s0: float = 0.5
    min_weight: float = 0.0

    def __post_init__(self) -> None:
        alpha = _validate_finite_float(self.alpha, name="alpha")
        s0 = _validate_finite_float(self.s0, name="s0")
        min_weight = _validate_finite_float(self.min_weight, name="min_weight")
        if alpha <= 0.0:
            raise ValueError(f"alpha must be > 0, got {alpha!r}")
        if min_weight < 0.0:
            raise ValueError(f"min_weight must be >= 0, got {min_weight!r}")
        object.__setattr__(self, "alpha", alpha)
        object.__setattr__(self, "s0", s0)
        object.__setattr__(self, "min_weight", min_weight)

    def to_dict(self) -> dict[str, Any]:
        return {
            "alpha": self.alpha,
            "s0": self.s0,
            "min_weight": self.min_weight,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DGMSelectionConfig:
        if not isinstance(data, Mapping):
            raise ValueError("DGMSelectionConfig data must be a mapping")
        return cls(
            alpha=data.get("alpha", 4.0),
            s0=data.get("s0", 0.5),
            min_weight=data.get("min_weight", 0.0),
        )


@dataclass
class DGMNode:
    """Single evolutionary node in the DGM lineage archive."""

    node_id: str
    score: float
    artifact_kind: str
    parent_id: str | None = None
    child_count: int = 0
    created_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    artifact_ref: str = ""

    def __post_init__(self) -> None:
        self.node_id = _validate_non_empty_str(self.node_id, name="node_id")
        self.score = _validate_finite_float(self.score, name="score")
        self.artifact_kind = _validate_non_empty_str(self.artifact_kind, name="artifact_kind")
        if self.parent_id is not None:
            self.parent_id = _validate_non_empty_str(self.parent_id, name="parent_id")
        if isinstance(self.child_count, bool) or not isinstance(self.child_count, int):
            raise ValueError("child_count must be a non-negative int")
        if self.child_count < 0:
            raise ValueError(f"child_count must be >= 0, got {self.child_count!r}")
        if not isinstance(self.created_utc, str):
            raise ValueError("created_utc must be a string")
        if not isinstance(self.artifact_ref, str):
            raise ValueError("artifact_ref must be a string")
        if self.metadata is None:
            self.metadata = {}
        elif isinstance(self.metadata, Mapping):
            self.metadata = dict(self.metadata)
        else:
            raise ValueError("metadata must be a mapping")

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "score": self.score,
            "artifact_kind": self.artifact_kind,
            "parent_id": self.parent_id,
            "child_count": self.child_count,
            "created_utc": self.created_utc,
            "metadata": dict(self.metadata),
            "artifact_ref": self.artifact_ref,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DGMNode:
        if not isinstance(data, Mapping):
            raise ValueError("DGMNode data must be a mapping")
        return cls(
            node_id=data["node_id"],
            score=data["score"],
            artifact_kind=data["artifact_kind"],
            parent_id=data.get("parent_id"),
            child_count=data.get("child_count", 0),
            created_utc=data.get("created_utc", ""),
            metadata=dict(data.get("metadata") or {}),
            artifact_ref=data.get("artifact_ref", ""),
        )


@dataclass(frozen=True)
class LineageEdge:
    """Directed parent -> child mutation edge in the DGM lineage archive."""

    parent_id: str
    child_id: str
    mutation_label: str = ""
    score_delta: float = 0.0
    created_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        parent_id = _validate_non_empty_str(self.parent_id, name="parent_id")
        child_id = _validate_non_empty_str(self.child_id, name="child_id")
        score_delta = _validate_finite_float(self.score_delta, name="score_delta")
        if not isinstance(self.mutation_label, str):
            raise ValueError("mutation_label must be a string")
        if not isinstance(self.created_utc, str):
            raise ValueError("created_utc must be a string")
        meta = dict(self.metadata) if isinstance(self.metadata, Mapping) else {}
        object.__setattr__(self, "parent_id", parent_id)
        object.__setattr__(self, "child_id", child_id)
        object.__setattr__(self, "score_delta", score_delta)
        object.__setattr__(self, "metadata", meta)

    def to_dict(self) -> dict[str, Any]:
        return {
            "parent_id": self.parent_id,
            "child_id": self.child_id,
            "mutation_label": self.mutation_label,
            "score_delta": self.score_delta,
            "created_utc": self.created_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LineageEdge:
        if not isinstance(data, Mapping):
            raise ValueError("LineageEdge data must be a mapping")
        return cls(
            parent_id=data["parent_id"],
            child_id=data["child_id"],
            mutation_label=data.get("mutation_label", ""),
            score_delta=data.get("score_delta", 0.0),
            created_utc=data.get("created_utc", ""),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class ParentSelectionReceipt:
    """Verifiable receipt emitted for every DGM parent selection."""

    selected_node_id: str
    seed: int | None
    probability: float
    score: float
    child_count: int
    weight: float
    total_weight: float
    pool_size: int
    config: dict[str, Any]
    selected_utc: str
    probabilities: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_node_id": self.selected_node_id,
            "seed": self.seed,
            "probability": self.probability,
            "score": self.score,
            "child_count": self.child_count,
            "weight": self.weight,
            "total_weight": self.total_weight,
            "pool_size": self.pool_size,
            "config": dict(self.config),
            "selected_utc": self.selected_utc,
            "probabilities": dict(self.probabilities),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParentSelectionReceipt:
        if not isinstance(data, Mapping):
            raise ValueError("ParentSelectionReceipt data must be a mapping")
        return cls(
            selected_node_id=str(data["selected_node_id"]),
            seed=data.get("seed"),
            probability=_validate_finite_float(data["probability"], name="probability"),
            score=_validate_finite_float(data["score"], name="score"),
            child_count=int(data["child_count"]),
            weight=_validate_finite_float(data["weight"], name="weight"),
            total_weight=_validate_finite_float(data["total_weight"], name="total_weight"),
            pool_size=int(data["pool_size"]),
            config=dict(data.get("config") or {}),
            selected_utc=str(data.get("selected_utc", "")),
            probabilities={
                str(k): _validate_finite_float(v, name=f"probabilities[{k!r}]")
                for k, v in (data.get("probabilities") or {}).items()
            },
        )


class DGMLineageArchive:
    """Open-ended lineage archive with child-penalized sigmoid parent selection."""

    def __init__(
        self,
        config: DGMSelectionConfig | None = None,
        *,
        storage_path: Path | str | None = None,
    ) -> None:
        self._config = config if config is not None else DGMSelectionConfig()
        self._storage_path = Path(storage_path) if storage_path is not None else None
        self._nodes: dict[str, DGMNode] = {}
        self._edges: list[LineageEdge] = []
        self._children: dict[str, list[str]] = {}

    @property
    def config(self) -> DGMSelectionConfig:
        return self._config

    @property
    def storage_path(self) -> Path | None:
        return self._storage_path

    @property
    def nodes(self) -> dict[str, DGMNode]:
        return dict(self._nodes)

    @property
    def edges(self) -> tuple[LineageEdge, ...]:
        return tuple(self._edges)

    def has_node(self, node_id: str) -> bool:
        return node_id in self._nodes

    def get_node(self, node_id: str) -> DGMNode:
        if node_id not in self._nodes:
            raise KeyError(f"Unknown node_id: {node_id!r}")
        return self._nodes[node_id]

    def add_node(
        self,
        node_id: str,
        *,
        score: float,
        artifact_kind: str = "strategy",
        parent_id: str | None = None,
        mutation_label: str = "",
        artifact_ref: str = "",
        metadata: Mapping[str, Any] | None = None,
        created_utc: str | None = None,
    ) -> DGMNode:
        node_id = _validate_non_empty_str(node_id, name="node_id")
        artifact_kind = _validate_non_empty_str(artifact_kind, name="artifact_kind")
        score_val = _validate_finite_float(score, name="score")
        if node_id in self._nodes:
            raise ValueError(f"Duplicate node_id: {node_id!r}")
        if parent_id is not None:
            parent_id = _validate_non_empty_str(parent_id, name="parent_id")
            if parent_id not in self._nodes:
                raise ValueError(f"Unknown parent_id: {parent_id!r}")

        ts = created_utc if created_utc is not None else _utc_now_iso()
        meta = dict(metadata) if metadata is not None else {}

        node = DGMNode(
            node_id=node_id,
            score=score_val,
            artifact_kind=artifact_kind,
            parent_id=parent_id,
            child_count=0,
            created_utc=ts,
            metadata=meta,
            artifact_ref=artifact_ref,
        )
        self._nodes[node_id] = node
        self._children[node_id] = []

        if parent_id is not None:
            parent = self._nodes[parent_id]
            parent.child_count += 1
            self._children.setdefault(parent_id, []).append(node_id)
            self._edges.append(
                LineageEdge(
                    parent_id=parent_id,
                    child_id=node_id,
                    mutation_label=mutation_label,
                    score_delta=score_val - parent.score,
                    created_utc=ts,
                    metadata=dict(meta),
                )
            )

        return node

    def _resolve_pool(self, eligible_ids: Sequence[str] | None) -> list[str]:
        if eligible_ids is None:
            return list(self._nodes.keys())
        pool: list[str] = []
        seen: set[str] = set()
        for node_id in eligible_ids:
            if node_id not in self._nodes:
                raise ValueError(f"Unknown eligible_id: {node_id!r}")
            if node_id not in seen:
                seen.add(node_id)
                pool.append(node_id)
        return pool

    def selection_weights(
        self,
        *,
        eligible_ids: Sequence[str] | None = None,
    ) -> dict[str, float]:
        pool = self._resolve_pool(eligible_ids)
        alpha = self._config.alpha
        s0 = self._config.s0
        min_weight = self._config.min_weight
        weights: dict[str, float] = {}
        for node_id in pool:
            node = self._nodes[node_id]
            raw = sigmoid(alpha * (node.score - s0)) / (1 + node.child_count)
            weights[node_id] = max(min_weight, raw)
        return weights

    def selection_probabilities(
        self,
        *,
        eligible_ids: Sequence[str] | None = None,
    ) -> dict[str, float]:
        weights = self.selection_weights(eligible_ids=eligible_ids)
        if not weights:
            return {}
        total = sum(weights.values())
        if total <= 0.0:
            uniform = 1.0 / len(weights)
            return {node_id: uniform for node_id in weights}
        return {node_id: w / total for node_id, w in weights.items()}

    def select_parent(
        self,
        *,
        seed: int | None = None,
        eligible_ids: Sequence[str] | None = None,
    ) -> ParentSelectionReceipt:
        weights = self.selection_weights(eligible_ids=eligible_ids)
        if not weights:
            raise ValueError("Cannot select parent from an empty pool")

        total_weight = sum(weights.values())
        if total_weight <= 0.0:
            uniform = 1.0 / len(weights)
            probs = {node_id: uniform for node_id in weights}
            selection_total = float(len(weights))
            draw_weights = [1.0 for _ in weights]
        else:
            probs = {node_id: w / total_weight for node_id, w in weights.items()}
            selection_total = total_weight
            draw_weights = list(weights.values())

        node_ids = list(weights.keys())
        rng = random.Random(seed)
        target = rng.random() * selection_total
        cumulative = 0.0
        selected_id = node_ids[-1]
        for node_id, w in zip(node_ids, draw_weights):
            cumulative += w
            if target < cumulative:
                selected_id = node_id
                break

        selected = self._nodes[selected_id]
        return ParentSelectionReceipt(
            selected_node_id=selected_id,
            seed=seed,
            probability=probs[selected_id],
            score=selected.score,
            child_count=selected.child_count,
            weight=weights[selected_id],
            total_weight=total_weight,
            pool_size=len(node_ids),
            config=self._config.to_dict(),
            selected_utc=_utc_now_iso(),
            probabilities=probs,
        )

    def ancestry(
        self,
        node_id: str,
        *,
        include_self: bool = False,
    ) -> list[DGMNode]:
        current = self.get_node(node_id)
        chain: list[DGMNode] = []
        visited: set[str] = set()
        if include_self:
            chain.append(current)
            visited.add(current.node_id)
        else:
            visited.add(current.node_id)

        parent_id = current.parent_id
        while parent_id is not None and parent_id not in visited:
            parent = self._nodes.get(parent_id)
            if parent is None:
                break
            visited.add(parent.node_id)
            chain.append(parent)
            parent_id = parent.parent_id

        chain.reverse()
        return chain

    def descendants(
        self,
        node_id: str,
        *,
        include_self: bool = False,
    ) -> list[DGMNode]:
        root = self.get_node(node_id)
        result: list[DGMNode] = []
        visited: set[str] = {root.node_id}
        if include_self:
            result.append(root)

        queue: deque[str] = deque(self._children.get(root.node_id, ()))
        while queue:
            child_id = queue.popleft()
            if child_id in visited:
                continue
            visited.add(child_id)
            child = self._nodes.get(child_id)
            if child is None:
                continue
            result.append(child)
            for grandchild_id in self._children.get(child_id, ()):
                if grandchild_id not in visited:
                    queue.append(grandchild_id)
        return result

    def _node_depth(self, node_id: str) -> int:
        depth = 0
        visited: set[str] = {node_id}
        parent_id = self._nodes[node_id].parent_id
        while parent_id is not None and parent_id not in visited:
            visited.add(parent_id)
            parent = self._nodes.get(parent_id)
            if parent is None:
                break
            depth += 1
            parent_id = parent.parent_id
        return depth

    def lineage_stats(self) -> dict[str, Any]:
        node_count = len(self._nodes)
        if node_count == 0:
            return {
                "node_count": 0,
                "edge_count": 0,
                "root_count": 0,
                "max_depth": 0,
                "artifact_kinds": {},
                "max_score": None,
                "mean_score": None,
                "max_children": 0,
                "leaf_count": 0,
                "stepping_stone_entropy": 0.0,
            }

        artifact_kinds: dict[str, int] = {}
        root_count = 0
        max_depth = 0
        max_children = 0
        leaf_count = 0
        scores: list[float] = []

        for node_id, node in self._nodes.items():
            scores.append(node.score)
            artifact_kinds[node.artifact_kind] = artifact_kinds.get(node.artifact_kind, 0) + 1
            if node.parent_id is None:
                root_count += 1
            depth = self._node_depth(node_id)
            if depth > max_depth:
                max_depth = depth
            if node.child_count > max_children:
                max_children = node.child_count
            if node.child_count == 0:
                leaf_count += 1

        probs = self.selection_probabilities()
        entropy = 0.0
        for p in probs.values():
            if p > 0.0:
                entropy -= p * math.log(p)

        return {
            "node_count": node_count,
            "edge_count": len(self._edges),
            "root_count": root_count,
            "max_depth": max_depth,
            "artifact_kinds": artifact_kinds,
            "max_score": max(scores),
            "mean_score": sum(scores) / node_count,
            "max_children": max_children,
            "leaf_count": leaf_count,
            "stepping_stone_entropy": entropy,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "config": self._config.to_dict(),
            "nodes": [node.to_dict() for node in self._nodes.values()],
            "edges": [edge.to_dict() for edge in self._edges],
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        config: DGMSelectionConfig | None = None,
        storage_path: Path | str | None = None,
    ) -> DGMLineageArchive:
        if not isinstance(data, Mapping):
            raise ValueError("DGMLineageArchive data must be a mapping")
        resolved_config = (
            config
            if config is not None
            else DGMSelectionConfig.from_dict(data.get("config") or {})
        )
        archive = cls(config=resolved_config, storage_path=storage_path)

        raw_nodes = data.get("nodes") or []
        raw_edges = data.get("edges") or []
        if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
            raise ValueError("nodes and edges must be lists")

        for item in raw_nodes:
            node = DGMNode.from_dict(item)
            if node.node_id in archive._nodes:
                raise ValueError(f"Duplicate node_id in archive data: {node.node_id!r}")
            node.child_count = 0
            archive._nodes[node.node_id] = node
            archive._children[node.node_id] = []

        edge_by_pair: dict[tuple[str, str], LineageEdge] = {}
        for item in raw_edges:
            edge = LineageEdge.from_dict(item)
            if edge.parent_id not in archive._nodes:
                raise ValueError(f"Edge references unknown parent_id: {edge.parent_id!r}")
            if edge.child_id not in archive._nodes:
                raise ValueError(f"Edge references unknown child_id: {edge.child_id!r}")
            edge_by_pair[(edge.parent_id, edge.child_id)] = edge

        for node_id, node in archive._nodes.items():
            if node.parent_id is None:
                continue
            if node.parent_id not in archive._nodes:
                raise ValueError(
                    f"Node {node_id!r} references unknown parent_id: {node.parent_id!r}"
                )
            parent = archive._nodes[node.parent_id]
            parent.child_count += 1
            archive._children.setdefault(node.parent_id, []).append(node_id)
            edge = edge_by_pair.get((node.parent_id, node_id))
            if edge is None:
                edge = LineageEdge(
                    parent_id=node.parent_id,
                    child_id=node_id,
                    mutation_label="",
                    score_delta=node.score - parent.score,
                    created_utc=node.created_utc,
                    metadata=dict(node.metadata),
                )
            archive._edges.append(edge)

        return archive

    def save(self, path: Path | str | None = None) -> Path:
        target_raw = path if path is not None else self._storage_path
        if target_raw is None:
            raise ValueError("No storage path provided to save()")
        target = Path(target_raw)
        text = json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"

        with file_lock(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    newline="\n",
                    dir=str(target.parent),
                    prefix=f".{target.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp:
                    tmp_path = tmp.name
                    tmp.write(text)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                _replace_with_windows_retry(tmp_path, str(target))
                tmp_path = None
            finally:
                if tmp_path is not None:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass

        self._storage_path = target
        return target

    @classmethod
    def load(
        cls,
        path: Path | str,
        *,
        config: DGMSelectionConfig | None = None,
    ) -> DGMLineageArchive:
        target = Path(path)
        with file_lock(target):
            raw = target.read_text(encoding="utf-8")
        data = json.loads(raw)
        return cls.from_dict(data, config=config, storage_path=target)

    def append_jsonl(self, path: Path | str, record: Mapping[str, Any]) -> None:
        if not isinstance(record, Mapping):
            raise ValueError("record must be a mapping")
        target = Path(path)
        serialized = (
            json.dumps(dict(record), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            + "\n"
        )
        encoded = serialized.encode("utf-8")
        with file_lock(target):
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("ab") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
