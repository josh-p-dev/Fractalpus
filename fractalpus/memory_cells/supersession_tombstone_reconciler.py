"""Cross-repo living-memory supersession & tombstone reconciler (GE-2 #9090).

Traces multi-hop ``superseded_by`` chains across living-memory nodes:
- Resolves multi-hop chains (e.g. ``A -> B -> C``) to canonical active heads,
  tombstoning superseded nodes (``A``, ``B``) and keeping heads (``C``) active.
- Detects cycles (``A -> B -> A``, self-cycles ``A -> A``) and fails closed
  with exact offending node IDs.
- Detects dangling ``superseded_by`` references pointing to missing node IDs
  and fails closed with exact missing target IDs.
- Detects duplicate or empty node IDs and fails closed.

Pure Python 3.10+ stdlib only. Zero concurrency caps.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.memory_cells.tombstone_graph_integrity_verifier import (
        TombstoneGCReceipt,
    )

SCHEMA_VERSION: str = "ge2.supersession_tombstone_reconciler.v1"


def _normalize_id(raw: Any) -> str:
    return str(raw or "").strip()


def _normalize_optional_id(raw: Any) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def _normalize_id_tuple(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, (str, bytes)):
        cleaned = _normalize_id(values)
        return (cleaned,) if cleaned else ()
    return tuple(sorted({_normalize_id(item) for item in values if _normalize_id(item)}))


def _normalize_metadata(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    return {}


@dataclass(frozen=True)
class MemorySupersessionNode:
    """Single living-memory node participating in a supersession graph."""

    id: str
    superseded_by: str | None = None
    repo: str = ""
    scope: str = ""
    status: str = "active"
    timestamp: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _normalize_id(self.id))
        object.__setattr__(self, "superseded_by", _normalize_optional_id(self.superseded_by))
        object.__setattr__(self, "repo", str(self.repo or "").strip())
        object.__setattr__(self, "scope", str(self.scope or "").strip())
        object.__setattr__(self, "status", str(self.status or "active").strip() or "active")
        object.__setattr__(self, "timestamp", str(self.timestamp or "").strip())
        object.__setattr__(self, "metadata", _normalize_metadata(self.metadata))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "superseded_by": self.superseded_by,
            "repo": self.repo,
            "scope": self.scope,
            "status": self.status,
            "timestamp": self.timestamp,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MemorySupersessionNode:
        raw_id = data.get("id", data.get("node_id", ""))
        raw_meta = data.get("metadata")
        if raw_meta is None and isinstance(data.get("payload"), Mapping):
            raw_meta = data.get("payload")
        return cls(
            id=_normalize_id(raw_id),
            superseded_by=_normalize_optional_id(data.get("superseded_by")),
            repo=str(data.get("repo", "") or ""),
            scope=str(data.get("scope", "") or ""),
            status=str(data.get("status", "active") or "active"),
            timestamp=str(data.get("timestamp", "") or ""),
            metadata=_normalize_metadata(raw_meta),
        )


@dataclass(frozen=True)
class TombstoneReconciliationReceipt:
    """Deterministic receipt emitted by ``reconcile_memory_supersessions``."""

    reconciled: bool
    active_ids: tuple[str, ...] = ()
    tombstoned_ids: tuple[str, ...] = ()
    canonical_targets: dict[str, str] = field(default_factory=dict)
    cycle_ids: tuple[str, ...] = ()
    dangling_targets: tuple[str, ...] = ()
    duplicate_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()
    created_at: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "reconciled": self.reconciled,
            "active_ids": list(self.active_ids),
            "tombstoned_ids": list(self.tombstoned_ids),
            "canonical_targets": dict(self.canonical_targets),
            "cycle_ids": list(self.cycle_ids),
            "dangling_targets": list(self.dangling_targets),
            "duplicate_ids": list(self.duplicate_ids),
            "errors": list(self.errors),
            "created_at": self.created_at,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TombstoneReconciliationReceipt:
        raw_targets = data.get("canonical_targets")
        targets = (
            {str(k): str(v) for k, v in sorted(raw_targets.items())}
            if isinstance(raw_targets, Mapping)
            else {}
        )
        return cls(
            reconciled=bool(data.get("reconciled", False)),
            active_ids=_normalize_id_tuple(data.get("active_ids")),
            tombstoned_ids=_normalize_id_tuple(data.get("tombstoned_ids")),
            canonical_targets=targets,
            cycle_ids=_normalize_id_tuple(data.get("cycle_ids")),
            dangling_targets=_normalize_id_tuple(data.get("dangling_targets")),
            duplicate_ids=_normalize_id_tuple(data.get("duplicate_ids")),
            errors=tuple(str(err) for err in data.get("errors", ()) if str(err).strip()),
            created_at=str(data.get("created_at", "") or ""),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION) or SCHEMA_VERSION),
        )


def reconcile_memory_supersessions(
    nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
) -> TombstoneReconciliationReceipt:
    """Reconcile multi-hop ``superseded_by`` chains into tombstones and active heads.

    Fail-closed invariants:
    - Empty node IDs -> ``reconciled=False``.
    - Duplicate node IDs -> ``reconciled=False`` with ``duplicate_ids`` populated.
    - Cycles (including self-cycles ``A -> A``) -> ``reconciled=False`` with
      exact offending cycle member IDs in ``cycle_ids``.
    - Dangling ``superseded_by`` targets -> ``reconciled=False`` with exact
      missing target IDs in ``dangling_targets``.
    - On valid chains ``A -> B -> C``, tombstones ``A`` and ``B``, leaves ``C``
      active, and populates ``canonical_targets`` (mapping each resolved node ID
      to its canonical active head, e.g. ``{"A": "C", "B": "C", "C": "C"}``).
    """
    created_at = (now_utc or datetime.now(timezone.utc)).isoformat()
    if not nodes:
        return TombstoneReconciliationReceipt(
            reconciled=True,
            created_at=created_at,
            schema_version=SCHEMA_VERSION,
        )

    normalized: list[MemorySupersessionNode] = [
        item if isinstance(item, MemorySupersessionNode) else MemorySupersessionNode.from_dict(item)
        for item in nodes
    ]

    index: dict[str, MemorySupersessionNode] = {}
    duplicate_ids: set[str] = set()
    errors: set[str] = set()

    for node in normalized:
        if not node.id:
            errors.add("empty node id encountered in supersession graph")
            continue
        if node.id in index:
            duplicate_ids.add(node.id)
            errors.add(f"{node.id}: duplicate node id in supersession graph")
            continue
        index[node.id] = node

    resolved: dict[str, str] = {}
    unresolved_bad: set[str] = set()
    cycle_ids: set[str] = set()
    dangling_targets: set[str] = set()

    for start_id in sorted(index):
        if start_id in resolved or start_id in unresolved_bad:
            continue

        path: list[str] = []
        path_index: dict[str, int] = {}
        current_id = start_id

        while True:
            if current_id in resolved:
                head = resolved[current_id]
                for visited_id in path:
                    resolved[visited_id] = head
                break

            if current_id in unresolved_bad:
                unresolved_bad.update(path)
                break

            if current_id in path_index:
                cycle_slice = path[path_index[current_id] :]
                cycle_ids.update(cycle_slice)
                cycle_desc = " -> ".join([*cycle_slice, current_id])
                errors.add(f"cycle detected: {cycle_desc}")
                unresolved_bad.update(path)
                break

            node = index.get(current_id)
            if node is None:
                dangling_targets.add(current_id)
                source_id = path[-1] if path else start_id
                errors.add(f"{source_id}: dangling superseded_by target -> {current_id}")
                unresolved_bad.update(path)
                break

            path_index[current_id] = len(path)
            path.append(current_id)

            nxt = node.superseded_by
            if nxt is None:
                for visited_id in path:
                    resolved[visited_id] = current_id
                break

            current_id = nxt

    active_ids = sorted(node_id for node_id, head in resolved.items() if node_id == head)
    tombstoned_ids = sorted(node_id for node_id, head in resolved.items() if node_id != head)
    canonical_targets = {node_id: resolved[node_id] for node_id in sorted(resolved)}

    reconciled = not (errors or cycle_ids or dangling_targets or duplicate_ids)
    return TombstoneReconciliationReceipt(
        reconciled=reconciled,
        active_ids=tuple(active_ids),
        tombstoned_ids=tuple(tombstoned_ids),
        canonical_targets=canonical_targets,
        cycle_ids=tuple(sorted(cycle_ids)),
        dangling_targets=tuple(sorted(dangling_targets)),
        duplicate_ids=tuple(sorted(duplicate_ids)),
        errors=tuple(sorted(errors)),
        created_at=created_at,
        schema_version=SCHEMA_VERSION,
    )


def reconcile_and_gc_memory_tombstones(
    nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    *,
    retention_seconds: float | None = None,
    now_utc: datetime | str | None = None,
    active_references: Mapping[str, Iterable[str]] | None = None,
) -> tuple[TombstoneReconciliationReceipt, TombstoneGCReceipt]:
    """Reconcile supersession chains and run active-graph tombstone GC (GP-2 #9162)."""
    from fractalpus.memory_cells.tombstone_graph_integrity_verifier import (
        verify_and_gc_tombstone_graph,
    )

    now_dt = now_utc if isinstance(now_utc, datetime) else None
    recon_receipt = reconcile_memory_supersessions(nodes, now_utc=now_dt)
    gc_receipt = verify_and_gc_tombstone_graph(
        nodes,
        retention_seconds=retention_seconds,
        now=now_utc,
        active_references=active_references,
    )
    return recon_receipt, gc_receipt


__all__ = [
    "SCHEMA_VERSION",
    "MemorySupersessionNode",
    "TombstoneReconciliationReceipt",
    "reconcile_and_gc_memory_tombstones",
    "reconcile_memory_supersessions",
]
