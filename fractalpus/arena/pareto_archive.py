"""Pure-stdlib 4D Pareto Archive with DGM stepping-stone lineage sampling.

Stores evaluated arena candidates (``pcp_overlay``, ``prompt_cell``,
``smartscript_param``) in an integrity-hashed, lock-protected JSONL archive
with non-dominated sorting across 4 objectives:

- ``holdout_pass_rate`` (maximize, ``[0, 1]``)
- ``median_latency_ms`` (minimize, ``>= 0``)
- ``est_cost_usd`` (minimize, ``>= 0``)
- ``anti_fossilization_score`` (maximize, ``[0, 1]``)

Zero invented default caps: ``max_archive_size`` defaults to ``None``
(unbounded) and pruning only removes strictly dominated, non-promoted entries
older than an explicit ``dominated_ttl_seconds``.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi._io import (
    atomic_write_text,
    file_lock,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)

SCHEMA_VERSION = "fractalpus.arena.pareto_archive.v1"
VALID_ARTIFACT_KINDS = ("pcp_overlay", "prompt_cell", "smartscript_param")
VALID_ARCHIVE_STATUSES = ("archived_frontier", "promoted", "auto_reverted")

_DOMINANCE_EPS = 1e-12


class DuplicateContentError(ValueError):
    """Raised when inserting a node whose content+provenance key already exists."""

    def __init__(self, message: str, *, existing_candidate_id: str = "") -> None:
        super().__init__(message)
        self.existing_candidate_id = existing_candidate_id


def _require_finite_float(
    value: Any,
    name: str,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {type(value).__name__}")
    result = float(value)
    if math.isnan(result) or math.isinf(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_value is not None and result < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {result}")
    if max_value is not None and result > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {result}")
    return result


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _parse_utc_timestamp(ts: str) -> datetime:
    normalized = ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class ParetoMetrics:
    """4D objective metrics (plus optional character budget delta)."""

    holdout_pass_rate: float
    median_latency_ms: float
    est_cost_usd: float
    anti_fossilization_score: float
    char_budget_delta: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "holdout_pass_rate",
            _require_finite_float(
                self.holdout_pass_rate, "holdout_pass_rate", min_value=0.0, max_value=1.0
            ),
        )
        object.__setattr__(
            self,
            "median_latency_ms",
            _require_finite_float(
                self.median_latency_ms, "median_latency_ms", min_value=0.0
            ),
        )
        object.__setattr__(
            self,
            "est_cost_usd",
            _require_finite_float(self.est_cost_usd, "est_cost_usd", min_value=0.0),
        )
        object.__setattr__(
            self,
            "anti_fossilization_score",
            _require_finite_float(
                self.anti_fossilization_score,
                "anti_fossilization_score",
                min_value=0.0,
                max_value=1.0,
            ),
        )
        object.__setattr__(
            self,
            "char_budget_delta",
            _require_int(self.char_budget_delta, "char_budget_delta"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "holdout_pass_rate": self.holdout_pass_rate,
            "median_latency_ms": self.median_latency_ms,
            "est_cost_usd": self.est_cost_usd,
            "anti_fossilization_score": self.anti_fossilization_score,
            "char_budget_delta": self.char_budget_delta,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParetoMetrics:
        if not isinstance(data, Mapping):
            raise ValueError(f"metrics must be a mapping, got {type(data).__name__}")
        return cls(
            holdout_pass_rate=data["holdout_pass_rate"],
            median_latency_ms=data["median_latency_ms"],
            est_cost_usd=data["est_cost_usd"],
            anti_fossilization_score=data["anti_fossilization_score"],
            char_budget_delta=data.get("char_budget_delta", 0),
        )


@dataclass(frozen=True)
class ParetoArchiveNode:
    """Single immutable candidate record inside a Pareto Archive."""

    candidate_id: str
    parent_id: str | None
    artifact_kind: str
    target_path: str
    patch_sha256: str
    metrics: ParetoMetrics
    pareto_rank: int
    status: str
    jev_call_id: str | None
    timestamp_utc: str
    rationale: str = ""
    generation: int = 0
    children_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    node_sha256: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.candidate_id, str) or not self.candidate_id.strip():
            raise ValueError("candidate_id must be a non-empty string")
        if self.parent_id is not None and (
            not isinstance(self.parent_id, str) or not self.parent_id.strip()
        ):
            raise ValueError("parent_id must be None or a non-empty string")
        if self.artifact_kind not in VALID_ARTIFACT_KINDS:
            raise ValueError(
                f"artifact_kind must be one of {VALID_ARTIFACT_KINDS}, got {self.artifact_kind!r}"
            )
        if not isinstance(self.target_path, str):
            raise ValueError("target_path must be a string")
        if not isinstance(self.patch_sha256, str):
            raise ValueError("patch_sha256 must be a string")
        if not isinstance(self.metrics, ParetoMetrics):
            raise ValueError("metrics must be a ParetoMetrics instance")
        object.__setattr__(
            self,
            "pareto_rank",
            _require_int(self.pareto_rank, "pareto_rank", min_value=0),
        )
        if self.status not in VALID_ARCHIVE_STATUSES:
            raise ValueError(
                f"status must be one of {VALID_ARCHIVE_STATUSES}, got {self.status!r}"
            )
        if self.jev_call_id is not None and not isinstance(self.jev_call_id, str):
            raise ValueError("jev_call_id must be None or a string")
        if not isinstance(self.timestamp_utc, str) or not self.timestamp_utc.strip():
            raise ValueError("timestamp_utc must be a non-empty string")
        if not isinstance(self.rationale, str):
            raise ValueError("rationale must be a string")
        object.__setattr__(
            self,
            "generation",
            _require_int(self.generation, "generation", min_value=0),
        )
        object.__setattr__(
            self,
            "children_count",
            _require_int(self.children_count, "children_count", min_value=0),
        )
        if not isinstance(self.metadata, Mapping):
            raise ValueError("metadata must be a mapping")
        object.__setattr__(self, "metadata", dict(self.metadata))
        if not isinstance(self.node_sha256, str):
            raise ValueError("node_sha256 must be a string")
        if not self.node_sha256:
            object.__setattr__(self, "node_sha256", self.compute_node_sha256())

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "candidate_id": self.candidate_id,
            "parent_id": self.parent_id,
            "artifact_kind": self.artifact_kind,
            "target_path": self.target_path,
            "patch_sha256": self.patch_sha256,
            "metrics": self.metrics.to_dict(),
            "pareto_rank": self.pareto_rank,
            "status": self.status,
            "jev_call_id": self.jev_call_id,
            "timestamp_utc": self.timestamp_utc,
            "rationale": self.rationale,
            "generation": self.generation,
            "children_count": self.children_count,
            "metadata": self.metadata,
        }

    def compute_node_sha256(self) -> str:
        return sha256_canonical_json(self.canonical_payload())

    def to_dict(self) -> dict[str, Any]:
        payload = self.canonical_payload()
        payload["node_sha256"] = self.node_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParetoArchiveNode:
        if not isinstance(data, Mapping):
            raise ValueError(f"node record must be a mapping, got {type(data).__name__}")
        metrics = ParetoMetrics.from_dict(data["metrics"])
        return cls(
            candidate_id=data["candidate_id"],
            parent_id=data.get("parent_id"),
            artifact_kind=data["artifact_kind"],
            target_path=data.get("target_path", ""),
            patch_sha256=data.get("patch_sha256", ""),
            metrics=metrics,
            pareto_rank=data.get("pareto_rank", 0),
            status=data.get("status", "archived_frontier"),
            jev_call_id=data.get("jev_call_id"),
            timestamp_utc=data["timestamp_utc"],
            rationale=data.get("rationale", ""),
            generation=data.get("generation", 0),
            children_count=data.get("children_count", 0),
            metadata=data.get("metadata") or {},
            node_sha256=data.get("node_sha256", ""),
        )


def dominates_4d(a: ParetoMetrics, b: ParetoMetrics) -> bool:
    """Return True iff ``a`` Pareto-dominates ``b`` on the 4 objectives."""
    eps = _DOMINANCE_EPS
    ge_pass = a.holdout_pass_rate >= b.holdout_pass_rate - eps
    ge_anti = a.anti_fossilization_score >= b.anti_fossilization_score - eps
    le_lat = a.median_latency_ms <= b.median_latency_ms + eps
    le_cost = a.est_cost_usd <= b.est_cost_usd + eps
    if not (ge_pass and ge_anti and le_lat and le_cost):
        return False

    strictly_better = (
        a.holdout_pass_rate > b.holdout_pass_rate + eps
        or a.anti_fossilization_score > b.anti_fossilization_score + eps
        or a.median_latency_ms < b.median_latency_ms - eps
        or a.est_cost_usd < b.est_cost_usd - eps
    )
    return strictly_better


def compute_pareto_ranks(nodes: Sequence[ParetoArchiveNode]) -> dict[str, int]:
    """Perform non-dominated sorting and return ``{candidate_id: rank}``."""
    remaining = list(nodes)
    ranks: dict[str, int] = {}
    current_rank = 0
    while remaining:
        frontier_ids: set[str] = set()
        for i, candidate in enumerate(remaining):
            dominated = False
            for j, other in enumerate(remaining):
                if i == j:
                    continue
                if dominates_4d(other.metrics, candidate.metrics):
                    dominated = True
                    break
            if not dominated:
                frontier_ids.add(candidate.candidate_id)

        if not frontier_ids:
            # Defensive guard against any pathological cycle.
            for candidate in remaining:
                ranks[candidate.candidate_id] = current_rank
            break

        next_remaining: list[ParetoArchiveNode] = []
        for candidate in remaining:
            if candidate.candidate_id in frontier_ids:
                ranks[candidate.candidate_id] = current_rank
            else:
                next_remaining.append(candidate)
        remaining = next_remaining
        current_rank += 1
    return ranks


def _compute_crowding_scores(nodes: Sequence[ParetoArchiveNode]) -> dict[str, float]:
    """Compute normalized 4D crowding distance scores in ``[0, 1]``."""
    n = len(nodes)
    if n == 0:
        return {}
    if n <= 2:
        return {node.candidate_id: 1.0 for node in nodes}

    raw: dict[str, float] = {node.candidate_id: 0.0 for node in nodes}
    axes = (
        lambda m: m.holdout_pass_rate,
        lambda m: m.median_latency_ms,
        lambda m: m.est_cost_usd,
        lambda m: m.anti_fossilization_score,
    )
    for getter in axes:
        ordered = sorted(nodes, key=lambda node: getter(node.metrics))
        lo = getter(ordered[0].metrics)
        hi = getter(ordered[-1].metrics)
        span = hi - lo
        if span <= _DOMINANCE_EPS:
            continue
        raw[ordered[0].candidate_id] += 1.0
        raw[ordered[-1].candidate_id] += 1.0
        for idx in range(1, n - 1):
            prev_val = getter(ordered[idx - 1].metrics)
            next_val = getter(ordered[idx + 1].metrics)
            raw[ordered[idx].candidate_id] += (next_val - prev_val) / span

    max_score = max(raw.values(), default=0.0)
    if max_score <= _DOMINANCE_EPS:
        return {node.candidate_id: 0.5 for node in nodes}
    return {cid: val / max_score for cid, val in raw.items()}


def _with_derived_fields(
    nodes: Sequence[ParetoArchiveNode],
) -> list[ParetoArchiveNode]:
    """Recompute ``pareto_rank``, ``children_count``, and ``node_sha256``."""
    ranks = compute_pareto_ranks(nodes)
    child_counts: dict[str, int] = {node.candidate_id: 0 for node in nodes}
    for node in nodes:
        if node.parent_id is not None and node.parent_id in child_counts:
            child_counts[node.parent_id] += 1

    updated: list[ParetoArchiveNode] = []
    for node in nodes:
        new_rank = ranks.get(node.candidate_id, 0)
        new_children = child_counts.get(node.candidate_id, 0)
        rebuilt = ParetoArchiveNode(
            candidate_id=node.candidate_id,
            parent_id=node.parent_id,
            artifact_kind=node.artifact_kind,
            target_path=node.target_path,
            patch_sha256=node.patch_sha256,
            metrics=node.metrics,
            pareto_rank=new_rank,
            status=node.status,
            jev_call_id=node.jev_call_id,
            timestamp_utc=node.timestamp_utc,
            rationale=node.rationale,
            generation=node.generation,
            children_count=new_children,
            metadata=dict(node.metadata),
            node_sha256="",
        )
        updated.append(rebuilt)
    return updated


class ParetoArchive:
    """Lock-protected, integrity-hashed 4D Pareto archive backed by JSONL."""

    def __init__(
        self,
        archive_dir: Path | str,
        *,
        max_archive_size: int | None = None,
    ) -> None:
        if max_archive_size is not None:
            _require_int(max_archive_size, "max_archive_size", min_value=1)
        self.archive_dir = Path(archive_dir)
        self.max_archive_size = max_archive_size

    @property
    def archive_path(self) -> Path:
        return self.archive_dir / "pareto_archive.jsonl"

    def _load_nodes_unlocked(self) -> list[ParetoArchiveNode]:
        records = read_jsonl_safe(self.archive_path)
        return [ParetoArchiveNode.from_dict(rec) for rec in records]

    def _write_nodes_unlocked(self, nodes: Sequence[ParetoArchiveNode]) -> None:
        lines = [
            json.dumps(
                node.to_dict(),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            for node in nodes
        ]
        content = ("\n".join(lines) + "\n") if lines else ""
        atomic_write_text(self.archive_path, content)

    def nodes(self) -> list[ParetoArchiveNode]:
        """Return all active nodes with up-to-date ``pareto_rank`` and ``children_count``."""
        if not self.archive_path.exists():
            return []
        raw_nodes = self._load_nodes_unlocked()
        return _with_derived_fields(raw_nodes)

    def add_node(
        self,
        node: ParetoArchiveNode | None = None,
        *,
        candidate_id: str | None = None,
        parent_id: str | None = None,
        artifact_kind: str = "prompt_cell",
        target_path: str = "",
        patch_sha256: str = "",
        metrics: ParetoMetrics | None = None,
        status: str = "archived_frontier",
        jev_call_id: str | None = None,
        timestamp_utc: str | None = None,
        rationale: str = "",
        generation: int = 0,
        metadata: Mapping[str, Any] | None = None,
        dedup_content_key: tuple[str, ...] | None = None,
    ) -> ParetoArchiveNode:
        """Insert a candidate node, recompute ranks/lineage counts, and persist atomically."""
        if node is None:
            if not candidate_id:
                raise ValueError("candidate_id is required when node is not provided")
            if metrics is None:
                raise ValueError("metrics is required when node is not provided")
            new_node = ParetoArchiveNode(
                candidate_id=candidate_id,
                parent_id=parent_id,
                artifact_kind=artifact_kind,
                target_path=target_path,
                patch_sha256=patch_sha256,
                metrics=metrics,
                pareto_rank=0,
                status=status,
                jev_call_id=jev_call_id,
                timestamp_utc=timestamp_utc or utc_now_iso(),
                rationale=rationale,
                generation=generation,
                children_count=0,
                metadata=dict(metadata) if metadata is not None else {},
                node_sha256="",
            )
        else:
            if not isinstance(node, ParetoArchiveNode):
                raise ValueError("node must be a ParetoArchiveNode instance")
            new_node = node

        with file_lock(self.archive_path):
            existing = self._load_nodes_unlocked()
            if dedup_content_key is not None and new_node.patch_sha256:
                for item in existing:
                    if not item.patch_sha256:
                        continue
                    if len(dedup_content_key) >= 4:
                        item_prov = (
                            str(item.metadata.get("eval_provenance", "")).strip()
                            or "synthetic"
                        )
                        item_key: tuple[str, ...] = (
                            item.artifact_kind,
                            item.target_path,
                            item.patch_sha256,
                            item_prov,
                        )
                    else:
                        item_key = (
                            item.artifact_kind,
                            item.target_path,
                            item.patch_sha256,
                        )
                    if item_key == dedup_content_key:
                        raise DuplicateContentError(
                            f"Duplicate content in archive: {dedup_content_key!r} "
                            f"(existing={item.candidate_id!r})",
                            existing_candidate_id=item.candidate_id,
                        )
            existing_ids = {item.candidate_id for item in existing}
            if new_node.candidate_id in existing_ids:
                raise ValueError(
                    f"Duplicate candidate_id in archive: {new_node.candidate_id!r}"
                )

            existing.append(new_node)
            updated = _with_derived_fields(existing)

            if self.max_archive_size is not None and len(updated) > self.max_archive_size:
                # Only evict strictly dominated, non-promoted, oldest entries.
                # Rank-0 frontier and promoted nodes are never evicted.
                excess = len(updated) - self.max_archive_size
                evictable = [
                    item
                    for item in updated
                    if item.pareto_rank > 0
                    and item.status != "promoted"
                    and item.candidate_id != new_node.candidate_id
                ]
                evictable.sort(
                    key=lambda item: (
                        _parse_utc_timestamp(item.timestamp_utc),
                        -item.pareto_rank,
                        item.candidate_id,
                    )
                )
                evict_ids = {item.candidate_id for item in evictable[:excess]}
                if evict_ids:
                    updated = _with_derived_fields(
                        [item for item in updated if item.candidate_id not in evict_ids]
                    )

            self._write_nodes_unlocked(updated)
            for item in updated:
                if item.candidate_id == new_node.candidate_id:
                    return item
            return new_node  # pragma: no cover

    def frontier(self, *, artifact_kind: str | None = None) -> list[ParetoArchiveNode]:
        """Return rank-0 non-dominated nodes, optionally filtered by ``artifact_kind``."""
        if artifact_kind is not None and artifact_kind not in VALID_ARTIFACT_KINDS:
            raise ValueError(
                f"artifact_kind must be one of {VALID_ARTIFACT_KINDS}, got {artifact_kind!r}"
            )
        active = self.nodes()
        return [
            node
            for node in active
            if node.pareto_rank == 0
            and (artifact_kind is None or node.artifact_kind == artifact_kind)
        ]

    def sample_stepping_stone_parent(
        self,
        *,
        artifact_kind: str | None = None,
        seed: int | None = None,
        exploration_weight: float = 0.35,
    ) -> ParetoArchiveNode | None:
        """DGM stepping-stone parent selection weighted by rank, novelty, and crowding."""
        if artifact_kind is not None and artifact_kind not in VALID_ARTIFACT_KINDS:
            raise ValueError(
                f"artifact_kind must be one of {VALID_ARTIFACT_KINDS}, got {artifact_kind!r}"
            )
        w = _require_finite_float(
            exploration_weight, "exploration_weight", min_value=0.0, max_value=1.0
        )

        candidates = [
            node
            for node in self.nodes()
            if artifact_kind is None or node.artifact_kind == artifact_kind
        ]
        if not candidates:
            return None

        non_reverted = [node for node in candidates if node.status != "auto_reverted"]
        pool = non_reverted if non_reverted else candidates

        crowding = _compute_crowding_scores(pool)
        weights: list[float] = []
        for node in pool:
            rank_score = 1.0 / (1.0 + node.pareto_rank)
            novelty_score = 1.0 / (1.0 + node.children_count)
            crowding_score = crowding.get(node.candidate_id, 0.5)
            score = (1.0 - w) * rank_score + w * (
                0.5 * novelty_score + 0.5 * crowding_score
            )
            weights.append(max(_DOMINANCE_EPS, score))

        rng = random.Random(seed)
        return rng.choices(pool, weights=weights, k=1)[0]

    def prune_stale_dominated(
        self,
        *,
        dominated_ttl_seconds: float,
        now_utc: str | None = None,
    ) -> list[str]:
        """Prune only strictly dominated (rank > 0), non-promoted nodes older than TTL."""
        ttl = _require_finite_float(
            dominated_ttl_seconds, "dominated_ttl_seconds", min_value=0.0
        )
        now_dt = _parse_utc_timestamp(now_utc or utc_now_iso())

        with file_lock(self.archive_path):
            if not self.archive_path.exists():
                return []
            current = _with_derived_fields(self._load_nodes_unlocked())
            kept: list[ParetoArchiveNode] = []
            pruned_ids: list[str] = []
            for node in current:
                if node.pareto_rank > 0 and node.status != "promoted":
                    age_seconds = (
                        now_dt - _parse_utc_timestamp(node.timestamp_utc)
                    ).total_seconds()
                    if age_seconds > ttl:
                        pruned_ids.append(node.candidate_id)
                        continue
                kept.append(node)

            if pruned_ids:
                updated = _with_derived_fields(kept)
                self._write_nodes_unlocked(updated)
            return pruned_ids

    def lineage_chain(self, candidate_id: str) -> list[ParetoArchiveNode]:
        """Return ``[root, ..., node]`` following ``parent_id`` links (cycle-safe)."""
        by_id = {node.candidate_id: node for node in self.nodes()}
        if candidate_id not in by_id:
            return []
        chain: list[ParetoArchiveNode] = []
        visited: set[str] = set()
        current_id: str | None = candidate_id
        while current_id is not None and current_id not in visited:
            node = by_id.get(current_id)
            if node is None:
                break
            visited.add(current_id)
            chain.append(node)
            current_id = node.parent_id
        chain.reverse()
        return chain

    def verify_archive_integrity(self) -> tuple[bool, list[str]]:
        """Verify JSONL parsing, schema validity, hash digests, and ID uniqueness."""
        if not self.archive_path.exists():
            return True, []

        errors: list[str] = []
        seen_ids: set[str] = set()
        raw_text = self.archive_path.read_text(encoding="utf-8")
        for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except json.JSONDecodeError as exc:
                errors.append(f"line {line_no}: invalid JSON ({exc})")
                continue
            if not isinstance(record, dict):
                errors.append(f"line {line_no}: expected JSON object")
                continue

            stored_hash = record.get("node_sha256", "")
            if not isinstance(stored_hash, str) or not stored_hash:
                errors.append(f"line {line_no}: missing node_sha256")
                continue

            try:
                node = ParetoArchiveNode.from_dict(record)
            except (KeyError, TypeError, ValueError) as exc:
                errors.append(f"line {line_no}: invalid node ({exc})")
                continue

            expected_hash = node.compute_node_sha256()
            if stored_hash != expected_hash:
                errors.append(
                    f"line {line_no}: node_sha256 mismatch for {node.candidate_id!r} "
                    f"(stored={stored_hash}, expected={expected_hash})"
                )

            if node.candidate_id in seen_ids:
                errors.append(
                    f"line {line_no}: duplicate candidate_id {node.candidate_id!r}"
                )
            else:
                seen_ids.add(node.candidate_id)

        return len(errors) == 0, errors

    def to_summary_dict(self) -> dict[str, Any]:
        """Return a concise summary dict of the current archive state."""
        active = self.nodes()
        by_kind: dict[str, int] = {}
        frontier_count = 0
        promoted_count = 0
        auto_reverted_count = 0
        max_rank = 0
        for node in active:
            by_kind[node.artifact_kind] = by_kind.get(node.artifact_kind, 0) + 1
            if node.pareto_rank == 0:
                frontier_count += 1
            if node.status == "promoted":
                promoted_count += 1
            if node.status == "auto_reverted":
                auto_reverted_count += 1
            if node.pareto_rank > max_rank:
                max_rank = node.pareto_rank

        return {
            "schema_version": SCHEMA_VERSION,
            "archive_path": str(self.archive_path),
            "total_nodes": len(active),
            "frontier_count": frontier_count,
            "promoted_count": promoted_count,
            "auto_reverted_count": auto_reverted_count,
            "by_artifact_kind": by_kind,
            "max_rank": max_rank if active else -1,
            "max_archive_size": self.max_archive_size,
            "best_holdout_pass_rate": (
                max(node.metrics.holdout_pass_rate for node in active)
                if active
                else None
            ),
            "lowest_median_latency_ms": (
                min(node.metrics.median_latency_ms for node in active)
                if active
                else None
            ),
            "lowest_est_cost_usd": (
                min(node.metrics.est_cost_usd for node in active) if active else None
            ),
            "best_anti_fossilization_score": (
                max(node.metrics.anti_fossilization_score for node in active)
                if active
                else None
            ),
        }


__all__ = [
    "SCHEMA_VERSION",
    "VALID_ARCHIVE_STATUSES",
    "VALID_ARTIFACT_KINDS",
    "ParetoArchive",
    "ParetoArchiveNode",
    "ParetoMetrics",
    "compute_pareto_ranks",
    "dominates_4d",
]
