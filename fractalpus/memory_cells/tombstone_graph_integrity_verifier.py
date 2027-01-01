"""Living-memory tombstone garbage collector & active-graph integrity verifier (GP-2 #9162).

Verifies active-graph integrity over living-memory supersession nodes before
pruning expired, unreferenced tombstones:
- Fails closed (``graph_valid=False``, ``pruned_count=0``) on empty/duplicate
  node IDs, supersession cycles, invalid retention/clock inputs, or any active
  node with a dangling pointer (``superseded_by`` or ``active_references``).
- Preserves any tombstone still referenced by an active node even if expired.
- Prunes only tombstones that are both expired relative to ``now`` and
  ``retention_seconds`` AND completely unreferenced by any active node.
- Emits deterministic sorted tuples for all ID fields and ``pruned_count``.

Pure Python 3.10+ stdlib only. Zero concurrency caps.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.supersession_tombstone_reconciler import (
    MemorySupersessionNode,
    reconcile_memory_supersessions,
)
from fractalpus.memory_cells.tombstone_compaction_auditor import (
    CompactionAuditReceipt,
    audit_tombstone_compaction,
)

TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION: str = "gp2.tombstone_graph_integrity_verifier.v1"

_TOMBSTONE_STATUSES: frozenset[str] = frozenset(
    {"tombstone", "tombstoned", "superseded", "archived", "deleted"}
)


def _normalize_id(raw: Any) -> str:
    return str(raw or "").strip()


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


def _node_timestamp(node: MemorySupersessionNode) -> datetime | None:
    """Extract and parse a node's timestamp with UTC normalization."""
    parsed = _parse_utc_timestamp(node.timestamp)
    if parsed is not None:
        return parsed
    for key in ("tombstoned_at", "timestamp", "updated_at"):
        candidate = node.metadata.get(key)
        if candidate:
            parsed = _parse_utc_timestamp(candidate)
            if parsed is not None:
                return parsed
    return None


@dataclass(frozen=True)
class TombstoneGCReceipt:
    """Deterministic receipt emitted by ``verify_and_gc_tombstone_graph``."""

    schema_version: str = TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION
    graph_valid: bool = False
    status: str = "invalid"
    retained_active_ids: tuple[str, ...] = ()
    retained_tombstone_ids: tuple[str, ...] = ()
    pruned_ids: tuple[str, ...] = ()
    pruned_count: int = 0
    dangling_active_pointers: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "graph_valid": self.graph_valid,
            "status": self.status,
            "retained_active_ids": list(self.retained_active_ids),
            "retained_tombstone_ids": list(self.retained_tombstone_ids),
            "pruned_ids": list(self.pruned_ids),
            "pruned_count": self.pruned_count,
            "dangling_active_pointers": list(self.dangling_active_pointers),
            "errors": list(self.errors),
            "created_at": self.created_at,
        }


def verify_and_gc_tombstone_graph(
    nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    *,
    retention_seconds: float | None = None,
    now: datetime | str | None = None,
    active_references: Mapping[str, Iterable[str]] | None = None,
) -> TombstoneGCReceipt:
    """Verify active-graph integrity and safely GC expired, unreferenced tombstones.

    Fail-closed invariants:
    - Invalid ``now`` timestamp or negative/non-finite ``retention_seconds`` ->
      ``graph_valid=False``, ``pruned_count=0``.
    - Empty/duplicate node IDs, cycles, or dangling ``superseded_by`` pointers ->
      ``graph_valid=False``, ``pruned_count=0``.
    - Any dangling entry in ``active_references`` from an active (non-tombstone)
      source -> ``graph_valid=False``, ``pruned_count=0``.
    - Any tombstone still referenced by an active node (via ``superseded_by`` or
      ``active_references``) is preserved even when expired.
    - When ``retention_seconds`` is provided and graph integrity passes, only
      tombstones with a valid UTC-normalized timestamp at least
      ``retention_seconds`` old AND unreferenced by active nodes are pruned.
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

    if retention_seconds is not None and (
        not math.isfinite(retention_seconds) or retention_seconds < 0
    ):
        errors.add(f"invalid retention_seconds: {retention_seconds!r}")

    normalized: list[MemorySupersessionNode] = [
        item if isinstance(item, MemorySupersessionNode) else MemorySupersessionNode.from_dict(item)
        for item in nodes
    ]

    if errors:
        return TombstoneGCReceipt(
            schema_version=TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION,
            graph_valid=False,
            status="invalid",
            retained_active_ids=(),
            retained_tombstone_ids=(),
            pruned_ids=(),
            pruned_count=0,
            dangling_active_pointers=(),
            errors=tuple(sorted(errors)),
            created_at=created_at,
        )

    recon = reconcile_memory_supersessions(normalized, now_utc=now_dt)

    node_by_id: dict[str, MemorySupersessionNode] = {}
    for node in normalized:
        if node.id and node.id not in node_by_id:
            node_by_id[node.id] = node

    dangling_active_pointers: set[str] = set()
    if recon.dangling_targets:
        missing_set = set(recon.dangling_targets)
        for node in normalized:
            if node.id and node.superseded_by in missing_set:
                dangling_active_pointers.add(f"{node.id}->{node.superseded_by}")

    if not recon.reconciled:
        errors.update(recon.errors)
        return TombstoneGCReceipt(
            schema_version=TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION,
            graph_valid=False,
            status="invalid",
            retained_active_ids=(),
            retained_tombstone_ids=(),
            pruned_ids=(),
            pruned_count=0,
            dangling_active_pointers=tuple(sorted(dangling_active_pointers)),
            errors=tuple(sorted(errors)),
            created_at=created_at,
        )

    tombstone_ids: set[str] = set(recon.tombstoned_ids)
    for node_id, node in node_by_id.items():
        if node.status.lower() in _TOMBSTONE_STATUSES:
            tombstone_ids.add(node_id)

    active_ids: set[str] = {node_id for node_id in node_by_id if node_id not in tombstone_ids}

    referenced_by_active: set[str] = set()
    for node_id in active_ids:
        target = node_by_id[node_id].superseded_by
        if target is None:
            continue
        if target not in node_by_id:
            dangling_active_pointers.add(f"{node_id}->{target}")
            errors.add(f"{node_id}: dangling active superseded_by pointer -> {target}")
        else:
            referenced_by_active.add(target)

    if active_references:
        for raw_src, raw_targets in active_references.items():
            src_id = _normalize_id(raw_src)
            if not src_id or src_id in tombstone_ids:
                continue
            for raw_target in raw_targets:
                target_id = _normalize_id(raw_target)
                if not target_id:
                    continue
                if target_id not in node_by_id:
                    dangling_active_pointers.add(f"{src_id}->{target_id}")
                    errors.add(f"{src_id}: dangling active reference -> {target_id}")
                else:
                    referenced_by_active.add(target_id)

    if errors or dangling_active_pointers:
        return TombstoneGCReceipt(
            schema_version=TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION,
            graph_valid=False,
            status="invalid",
            retained_active_ids=tuple(sorted(active_ids)),
            retained_tombstone_ids=tuple(sorted(tombstone_ids)),
            pruned_ids=(),
            pruned_count=0,
            dangling_active_pointers=tuple(sorted(dangling_active_pointers)),
            errors=tuple(sorted(errors)),
            created_at=created_at,
        )

    pruned_ids: set[str] = set()
    retained_tombstone_ids: set[str] = set()

    for node_id in sorted(tombstone_ids):
        if node_id in referenced_by_active:
            retained_tombstone_ids.add(node_id)
            continue
        if retention_seconds is None:
            retained_tombstone_ids.add(node_id)
            continue
        ts_dt = _node_timestamp(node_by_id[node_id])
        if ts_dt is None:
            retained_tombstone_ids.add(node_id)
            continue
        age_seconds = (now_dt - ts_dt).total_seconds()
        if age_seconds >= retention_seconds:
            pruned_ids.add(node_id)
        else:
            retained_tombstone_ids.add(node_id)

    sorted_pruned = tuple(sorted(pruned_ids))
    status = "pruned" if sorted_pruned else "ok"

    return TombstoneGCReceipt(
        schema_version=TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION,
        graph_valid=True,
        status=status,
        retained_active_ids=tuple(sorted(active_ids)),
        retained_tombstone_ids=tuple(sorted(retained_tombstone_ids)),
        pruned_ids=sorted_pruned,
        pruned_count=len(sorted_pruned),
        dangling_active_pointers=(),
        errors=(),
        created_at=created_at,
    )


def verify_gc_and_audit_compaction(
    nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    *,
    retention_seconds: float | None = None,
    now: datetime | str | None = None,
    active_references: Mapping[str, Iterable[str]] | None = None,
    rail: bool = False,
) -> tuple[TombstoneGCReceipt, CompactionAuditReceipt]:
    """Run tombstone GC verification and audit lossless compaction via SHA-384 (GT-2 #9198)."""
    gc_receipt = verify_and_gc_tombstone_graph(
        nodes,
        retention_seconds=retention_seconds,
        now=now,
        active_references=active_references,
    )
    normalized = [
        item if isinstance(item, MemorySupersessionNode) else MemorySupersessionNode.from_dict(item)
        for item in nodes
    ]
    if gc_receipt.graph_valid and gc_receipt.pruned_ids:
        pruned_set = set(gc_receipt.pruned_ids)
        compacted = [node for node in normalized if node.id not in pruned_set]
    else:
        compacted = list(normalized)
    audit_receipt = audit_tombstone_compaction(normalized, compacted, now=now, rail=rail)
    return gc_receipt, audit_receipt


__all__ = [
    "TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION",
    "CompactionAuditReceipt",
    "TombstoneGCReceipt",
    "audit_tombstone_compaction",
    "verify_and_gc_tombstone_graph",
    "verify_gc_and_audit_compaction",
]
