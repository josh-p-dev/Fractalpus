"""Living-memory tombstone cycle-free invariant & SHA-384 compaction auditor (GT-2 #9198).

Audits before/after snapshots of living-memory supersession graphs to prove that
tombstone compaction is strictly lossless over the active node set and keeps the
supersession graph acyclic:
- Computes canonical ``SHA-384`` fingerprints per active node and over the sorted
  active-node set before and after compaction.
- Records exact byte and node reduction metrics from canonical JSON encodings.
- Runs explicit cycle detection over ``superseded_by`` edges on both snapshots.
- Fails closed (``audit_passed=False``) on active-node loss, active-node payload
  mutation, unexpected active-node addition, supersession cycles, empty/duplicate
  node IDs, or invalid ``now`` timestamps.

Pure Python 3.10+ stdlib only. Zero concurrency caps.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.supersession_tombstone_reconciler import (
    MemorySupersessionNode,
    reconcile_memory_supersessions,
)

TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION: str = "gt2.tombstone_compaction_auditor.v1"

_TOMBSTONE_STATUSES: frozenset[str] = frozenset(
    {"tombstone", "tombstoned", "superseded", "archived", "deleted"}
)


def _canonical_json_bytes(obj: Any) -> bytes:
    """Serialize *obj* to canonical compact UTF-8 JSON bytes."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def _parse_utc_timestamp(raw: datetime | str | None) -> datetime | None:
    """Parse a datetime or ISO-8601 string and normalize to UTC."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return raw.replace(tzinfo=timezone.utc)
        return raw.astimezone(timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_nodes(
    nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
) -> list[MemorySupersessionNode]:
    return [
        item if isinstance(item, MemorySupersessionNode) else MemorySupersessionNode.from_dict(item)
        for item in nodes
    ]


def _serialized_graph_bytes(nodes: Sequence[MemorySupersessionNode]) -> int:
    """Return exact canonical UTF-8 JSON byte length for a node snapshot."""
    sorted_payload = [node.to_dict() for node in sorted(nodes, key=lambda item: item.id)]
    return len(_canonical_json_bytes(sorted_payload))


def _node_sha384(node: MemorySupersessionNode) -> str:
    """Compute canonical SHA-384 hex digest for a single node."""
    return hashlib.sha384(_canonical_json_bytes(node.to_dict())).hexdigest()


def _active_set_sha384(
    active_nodes: Mapping[str, MemorySupersessionNode],
) -> tuple[str, dict[str, str]]:
    """Compute per-node and aggregate canonical SHA-384 digests for active nodes."""
    per_node = {
        node_id: _node_sha384(active_nodes[node_id])
        for node_id in sorted(active_nodes)
    }
    aggregate = hashlib.sha384(_canonical_json_bytes(per_node)).hexdigest()
    return aggregate, per_node


def _detect_supersession_cycles(
    nodes: Sequence[MemorySupersessionNode],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Detect cycles in ``superseded_by`` edges with exact member IDs and paths."""
    edge_by_id: dict[str, str | None] = {}
    for node in nodes:
        if node.id and node.id not in edge_by_id:
            edge_by_id[node.id] = node.superseded_by

    resolved_acyclic: set[str] = set()
    cycle_ids: set[str] = set()
    cycle_paths: set[str] = set()

    for start_id in sorted(edge_by_id):
        if start_id in resolved_acyclic:
            continue

        path: list[str] = []
        path_index: dict[str, int] = {}
        current_id: str | None = start_id

        while current_id is not None:
            if current_id in resolved_acyclic:
                resolved_acyclic.update(path)
                break
            if current_id in path_index:
                cycle_slice = path[path_index[current_id] :]
                cycle_ids.update(cycle_slice)
                cycle_paths.add(" -> ".join([*cycle_slice, current_id]))
                resolved_acyclic.update(path)
                break
            if current_id not in edge_by_id:
                resolved_acyclic.update(path)
                break
            path_index[current_id] = len(path)
            path.append(current_id)
            current_id = edge_by_id[current_id]
        else:
            resolved_acyclic.update(path)

    return tuple(sorted(cycle_ids)), tuple(sorted(cycle_paths))


def _partition_active_nodes(
    nodes: Sequence[MemorySupersessionNode],
    *,
    label: str,
    now_dt: datetime,
    errors: set[str],
) -> dict[str, MemorySupersessionNode]:
    """Validate snapshot IDs and return mapping of active node ID -> node."""
    node_by_id: dict[str, MemorySupersessionNode] = {}
    for node in nodes:
        if not node.id:
            errors.add(f"{label}: empty node id encountered")
            continue
        if node.id in node_by_id:
            errors.add(f"{label}: duplicate node id {node.id!r}")
            continue
        node_by_id[node.id] = node

    recon = reconcile_memory_supersessions(nodes, now_utc=now_dt)
    tombstoned_ids: set[str] = set(recon.tombstoned_ids)
    for node_id, node in node_by_id.items():
        if node.superseded_by is not None or node.status.lower() in _TOMBSTONE_STATUSES:
            tombstoned_ids.add(node_id)

    return {
        node_id: node
        for node_id, node in node_by_id.items()
        if node_id not in tombstoned_ids
    }


@dataclass(frozen=True)
class CompactionAuditReceipt:
    """Deterministic receipt emitted by ``audit_tombstone_compaction``."""

    schema_version: str = TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION
    audit_passed: bool = False
    status: str = "failed"
    before_active_digest: str = ""
    after_active_digest: str = ""
    digests_match: bool = False
    before_node_count: int = 0
    after_node_count: int = 0
    nodes_removed: int = 0
    before_bytes: int = 0
    after_bytes: int = 0
    bytes_reduced: int = 0
    byte_reduction_ratio: float = 0.0
    dropped_active_ids: tuple[str, ...] = ()
    added_active_ids: tuple[str, ...] = ()
    mutated_active_ids: tuple[str, ...] = ()
    cycle_ids: tuple[str, ...] = ()
    cycle_paths: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "audit_passed": self.audit_passed,
            "status": self.status,
            "before_active_digest": self.before_active_digest,
            "after_active_digest": self.after_active_digest,
            "digests_match": self.digests_match,
            "before_node_count": self.before_node_count,
            "after_node_count": self.after_node_count,
            "nodes_removed": self.nodes_removed,
            "before_bytes": self.before_bytes,
            "after_bytes": self.after_bytes,
            "bytes_reduced": self.bytes_reduced,
            "byte_reduction_ratio": self.byte_reduction_ratio,
            "dropped_active_ids": list(self.dropped_active_ids),
            "added_active_ids": list(self.added_active_ids),
            "mutated_active_ids": list(self.mutated_active_ids),
            "cycle_ids": list(self.cycle_ids),
            "cycle_paths": list(self.cycle_paths),
            "errors": list(self.errors),
            "created_at": self.created_at,
        }


def audit_tombstone_compaction(
    before_nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    after_nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    *,
    now: datetime | str | None = None,
    rail: bool = False,
) -> CompactionAuditReceipt:
    """Audit tombstone compaction for SHA-384 active-set fidelity and acyclicity.

    Fail-closed invariants:
    - Invalid ``now`` timestamp -> ``audit_passed=False``.
    - Empty or duplicate node IDs in either snapshot -> ``audit_passed=False``.
    - Any cycle in ``superseded_by`` edges (before or after) -> ``audit_passed=False``
      with exact ``cycle_ids`` and ``cycle_paths``.
    - Any dropped or added active node -> ``audit_passed=False`` with exact IDs.
    - Any mutated active-node payload (even with identical node count) ->
      ``audit_passed=False`` via ``SHA-384`` digest mismatch and ``mutated_active_ids``.
    """
    errors: set[str] = set()

    if now is None:
        now_dt = datetime.now(timezone.utc)
    else:
        parsed_now = _parse_utc_timestamp(now)
        if parsed_now is None:
            now_dt = datetime.now(timezone.utc)
            errors.add(f"invalid now timestamp: {now!r}")
        else:
            now_dt = parsed_now

    created_at = now_dt.isoformat()
    norm_before = _normalize_nodes(before_nodes)
    norm_after = _normalize_nodes(after_nodes)

    before_bytes = _serialized_graph_bytes(norm_before)
    after_bytes = _serialized_graph_bytes(norm_after)
    bytes_reduced = before_bytes - after_bytes
    byte_reduction_ratio = (bytes_reduced / before_bytes) if before_bytes > 0 else 0.0

    before_node_count = len(norm_before)
    after_node_count = len(norm_after)
    nodes_removed = before_node_count - after_node_count

    before_cycle_ids, before_cycle_paths = _detect_supersession_cycles(norm_before)
    after_cycle_ids, after_cycle_paths = _detect_supersession_cycles(norm_after)

    all_cycle_ids = tuple(sorted(set(before_cycle_ids) | set(after_cycle_ids)))
    all_cycle_paths = tuple(sorted(set(before_cycle_paths) | set(after_cycle_paths)))

    for path in before_cycle_paths:
        errors.add(f"before: cycle detected: {path}")
    for path in after_cycle_paths:
        errors.add(f"after: cycle detected: {path}")

    before_active = _partition_active_nodes(
        norm_before, label="before", now_dt=now_dt, errors=errors
    )
    after_active = _partition_active_nodes(
        norm_after, label="after", now_dt=now_dt, errors=errors
    )

    before_digest, before_per_node = _active_set_sha384(before_active)
    after_digest, after_per_node = _active_set_sha384(after_active)
    digests_match = before_digest == after_digest

    before_ids = set(before_per_node)
    after_ids = set(after_per_node)
    dropped_active_ids = tuple(sorted(before_ids - after_ids))
    added_active_ids = tuple(sorted(after_ids - before_ids))
    mutated_active_ids = tuple(
        sorted(
            node_id
            for node_id in (before_ids & after_ids)
            if before_per_node[node_id] != after_per_node[node_id]
        )
    )

    if dropped_active_ids:
        errors.add(f"active nodes dropped during compaction: {', '.join(dropped_active_ids)}")
    if added_active_ids:
        errors.add(f"unexpected active nodes added during compaction: {', '.join(added_active_ids)}")
    if mutated_active_ids:
        errors.add(
            f"active node payload mutated during compaction: {', '.join(mutated_active_ids)}"
        )
    if not digests_match:
        errors.add(
            f"active-set SHA-384 digest mismatch: before={before_digest} after={after_digest}"
        )

    audit_passed = (
        not errors
        and not all_cycle_ids
        and not dropped_active_ids
        and not added_active_ids
        and not mutated_active_ids
        and digests_match
    )
    status = "passed" if audit_passed else "failed"

    receipt = CompactionAuditReceipt(
        schema_version=TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION,
        audit_passed=audit_passed,
        status=status,
        before_active_digest=before_digest,
        after_active_digest=after_digest,
        digests_match=digests_match,
        before_node_count=before_node_count,
        after_node_count=after_node_count,
        nodes_removed=nodes_removed,
        before_bytes=before_bytes,
        after_bytes=after_bytes,
        bytes_reduced=bytes_reduced,
        byte_reduction_ratio=byte_reduction_ratio,
        dropped_active_ids=dropped_active_ids,
        added_active_ids=added_active_ids,
        mutated_active_ids=mutated_active_ids,
        cycle_ids=all_cycle_ids,
        cycle_paths=all_cycle_paths,
        errors=tuple(sorted(errors)),
        created_at=created_at,
    )
    _ = rail  # Reserved explicit rail flag (default False; fail-closed receipt returned).
    return receipt


__all__ = [
    "TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION",
    "CompactionAuditReceipt",
    "audit_tombstone_compaction",
]
