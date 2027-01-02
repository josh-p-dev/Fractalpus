"""Causal-memory integrity and decay verifier for Fractalpus RSI.

Detects malformed entries, duplicate node IDs, dangling causal/supersedes edges,
cycles (while allowing shared ancestors in valid DAG diamonds), and stale/expired
entries relative to an injected or current UTC clock.

Pure Python 3.10+ stdlib implementation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ._io import read_jsonl_safe
from .causal_memory import (
    VALID_NODE_KINDS,
    BiTemporalCausalGraph,
    CausalLineageIntegrityError,
    CausalNode,
    format_utc,
    parse_utc,
)

__all__ = [
    "CausalMemoryIntegrityReport",
    "CycleFinding",
    "DanglingEdge",
    "IntegrityFinding",
    "MalformedEntry",
    "StaleEntry",
    "verify_causal_entries",
    "verify_causal_graph",
    "verify_causal_jsonl",
]


@dataclass(frozen=True)
class IntegrityFinding:
    code: str
    severity: str
    node_id: str | None
    message: str
    target_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "node_id": self.node_id,
            "message": self.message,
            "target_id": self.target_id,
        }


@dataclass(frozen=True)
class DanglingEdge:
    source_id: str
    target_id: str
    edge_kind: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "target_id": self.target_id,
            "edge_kind": self.edge_kind,
        }


@dataclass(frozen=True)
class CycleFinding:
    nodes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"nodes": list(self.nodes)}


@dataclass(frozen=True)
class StaleEntry:
    node_id: str
    reason: str
    reference_utc: str
    expired_at_utc: str
    ttl_days: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "reason": self.reason,
            "reference_utc": self.reference_utc,
            "expired_at_utc": self.expired_at_utc,
            "ttl_days": self.ttl_days,
        }


@dataclass(frozen=True)
class MalformedEntry:
    index: int
    node_id: str | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "node_id": self.node_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CausalMemoryIntegrityReport:
    passed: bool
    total_entries: int
    valid_entries: int
    reference_utc: str
    dangling_edges: tuple[DanglingEdge, ...]
    cycles: tuple[CycleFinding, ...]
    stale_entries: tuple[StaleEntry, ...]
    malformed_entries: tuple[MalformedEntry, ...]
    findings: tuple[IntegrityFinding, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "total_entries": self.total_entries,
            "valid_entries": self.valid_entries,
            "reference_utc": self.reference_utc,
            "dangling_edges": [item.to_dict() for item in self.dangling_edges],
            "cycles": [item.to_dict() for item in self.cycles],
            "stale_entries": [item.to_dict() for item in self.stale_entries],
            "malformed_entries": [item.to_dict() for item in self.malformed_entries],
            "findings": [item.to_dict() for item in self.findings],
        }

    def raise_for_errors(self, *, include_stale: bool = False) -> None:
        errors: list[str] = []
        for item in self.malformed_entries:
            errors.append(f"malformed[{item.index}]({item.node_id}): {item.reason}")
        for edge in self.dangling_edges:
            errors.append(
                f"dangling_edge({edge.edge_kind}): {edge.source_id} -> {edge.target_id}"
            )
        for cycle in self.cycles:
            errors.append(f"cycle: {' -> '.join(cycle.nodes)}")
        if include_stale:
            for stale in self.stale_entries:
                errors.append(
                    f"stale({stale.node_id}): {stale.reason} at {stale.expired_at_utc}"
                )
        if errors:
            raise CausalLineageIntegrityError("; ".join(errors))


@dataclass(frozen=True)
class _ParsedEntry:
    node_id: str
    valid_from: datetime | None
    valid_until: datetime | None
    expires_at: datetime | None
    ttl_days: int | None
    parent_ids: tuple[str, ...]
    supersedes_id: str | None


def _parse_optional_timestamp(
    value: Any,
    field_name: str,
) -> tuple[datetime | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, str) and not value.strip():
        return None, None
    try:
        return parse_utc(value), None
    except (TypeError, ValueError) as exc:
        return None, f"invalid {field_name}: {exc}"


def _parse_id_list(
    value: Any,
    field_name: str,
) -> tuple[tuple[str, ...], str | None]:
    if value is None:
        return (), None
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        return (), f"{field_name} must be a sequence of non-empty strings"
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            return (), f"{field_name} items must be strings, got {type(item).__name__}"
        cleaned = item.strip()
        if not cleaned:
            return (), f"{field_name} items must not be empty"
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return tuple(out), None


def _parse_optional_id(
    value: Any,
    field_name: str,
) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, f"{field_name} must be a string, got {type(value).__name__}"
    cleaned = value.strip()
    return (cleaned or None), None


def _canonicalize_cycle(path: list[str]) -> tuple[str, ...]:
    if len(path) == 1:
        return (path[0], path[0])
    min_idx = min(range(len(path)), key=lambda idx: path[idx])
    rotated = path[min_idx:] + path[:min_idx]
    return (*rotated, rotated[0])


def _detect_cycles(adjacency: Mapping[str, tuple[str, ...]]) -> list[CycleFinding]:
    # 0 = unvisited, 1 = visiting (on stack), 2 = done
    state: dict[str, int] = {nid: 0 for nid in sorted(adjacency)}
    stack: list[str] = []
    stack_pos: dict[str, int] = {}
    found: set[tuple[str, ...]] = set()

    def dfs(node_id: str) -> None:
        state[node_id] = 1
        stack_pos[node_id] = len(stack)
        stack.append(node_id)
        for neighbor in sorted(adjacency.get(node_id, ())):
            if neighbor not in state:
                continue
            nbr_state = state[neighbor]
            if nbr_state == 0:
                dfs(neighbor)
            elif nbr_state == 1:
                cycle_slice = stack[stack_pos[neighbor] :]
                found.add(_canonicalize_cycle(cycle_slice))
        stack.pop()
        stack_pos.pop(node_id, None)
        state[node_id] = 2

    for nid in sorted(adjacency):
        if state[nid] == 0:
            dfs(nid)

    return [CycleFinding(nodes=cycle) for cycle in sorted(found)]


def _parse_entry(
    raw: Any,
    index: int,
) -> tuple[_ParsedEntry | None, MalformedEntry | None]:
    if isinstance(raw, CausalNode):
        node_id = raw.node_id.strip()
        return (
            _ParsedEntry(
                node_id=node_id,
                valid_from=parse_utc(raw.valid_from_utc),
                valid_until=parse_utc(raw.valid_until_utc) if raw.valid_until_utc else None,
                expires_at=None,
                ttl_days=raw.ttl_days,
                parent_ids=tuple(raw.causal_parent_ids),
                supersedes_id=raw.supersedes_id,
            ),
            None,
        )

    if not isinstance(raw, Mapping):
        return None, MalformedEntry(
            index=index,
            node_id=None,
            reason=f"entry must be a Mapping or CausalNode, got {type(raw).__name__}",
        )

    raw_id = raw.get("node_id") if "node_id" in raw else raw.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None, MalformedEntry(
            index=index,
            node_id=None,
            reason="missing or empty node_id",
        )
    node_id = raw_id.strip()

    raw_kind = raw.get("kind")
    if not isinstance(raw_kind, str) or not raw_kind.strip():
        return None, MalformedEntry(
            index=index,
            node_id=node_id,
            reason="missing or empty kind",
        )
    kind = raw_kind.strip()
    if kind not in VALID_NODE_KINDS:
        return None, MalformedEntry(
            index=index,
            node_id=node_id,
            reason=f"invalid kind {kind!r}; expected one of {sorted(VALID_NODE_KINDS)}",
        )

    raw_valid_from = raw.get("valid_from_utc") if "valid_from_utc" in raw else raw.get("created_at")
    valid_from, err = _parse_optional_timestamp(raw_valid_from, "valid_from_utc")
    if err:
        return None, MalformedEntry(index=index, node_id=node_id, reason=err)

    valid_until, err = _parse_optional_timestamp(raw.get("valid_until_utc"), "valid_until_utc")
    if err:
        return None, MalformedEntry(index=index, node_id=node_id, reason=err)

    expires_at, err = _parse_optional_timestamp(raw.get("expires_at"), "expires_at")
    if err:
        return None, MalformedEntry(index=index, node_id=node_id, reason=err)

    if "recorded_utc" in raw and raw.get("recorded_utc") is not None:
        _, err = _parse_optional_timestamp(raw.get("recorded_utc"), "recorded_utc")
        if err:
            return None, MalformedEntry(index=index, node_id=node_id, reason=err)

    if valid_from is not None and valid_until is not None and valid_until < valid_from:
        return None, MalformedEntry(
            index=index,
            node_id=node_id,
            reason=(
                f"valid_until_utc ({format_utc(valid_until)}) must be >= "
                f"valid_from_utc ({format_utc(valid_from)})"
            ),
        )

    raw_ttl = raw.get("ttl_days")
    ttl_days: int | None = None
    if raw_ttl is not None:
        if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int):
            return None, MalformedEntry(
                index=index,
                node_id=node_id,
                reason=f"ttl_days must be an int, got {type(raw_ttl).__name__}",
            )
        if raw_ttl < 0:
            return None, MalformedEntry(
                index=index,
                node_id=node_id,
                reason=f"ttl_days must be >= 0, got {raw_ttl}",
            )
        ttl_days = raw_ttl

    raw_parents = (
        raw.get("causal_parent_ids")
        if "causal_parent_ids" in raw
        else raw.get("parent_ids")
    )
    parent_ids, err = _parse_id_list(raw_parents, "causal_parent_ids")
    if err:
        return None, MalformedEntry(index=index, node_id=node_id, reason=err)

    supersedes_id, err = _parse_optional_id(raw.get("supersedes_id"), "supersedes_id")
    if err:
        return None, MalformedEntry(index=index, node_id=node_id, reason=err)

    return (
        _ParsedEntry(
            node_id=node_id,
            valid_from=valid_from,
            valid_until=valid_until,
            expires_at=expires_at,
            ttl_days=ttl_days,
            parent_ids=parent_ids,
            supersedes_id=supersedes_id,
        ),
        None,
    )


def verify_causal_entries(
    entries: Iterable[CausalNode | Mapping[str, Any]],
    *,
    now: str | datetime | None = None,
    fail_on_stale: bool = True,
    known_ids: Iterable[str] | None = None,
) -> CausalMemoryIntegrityReport:
    """Verify structural integrity, graph acyclicity, edge resolution, and decay."""
    ref_dt = parse_utc(now) if now is not None else datetime.now(timezone.utc)
    ref_utc = format_utc(ref_dt)

    entry_list = list(entries)
    malformed: list[MalformedEntry] = []
    parsed_by_id: dict[str, _ParsedEntry] = {}

    for idx, raw in enumerate(entry_list):
        parsed, err = _parse_entry(raw, idx)
        if err is not None:
            malformed.append(err)
            continue
        assert parsed is not None
        if parsed.node_id in parsed_by_id:
            malformed.append(
                MalformedEntry(
                    index=idx,
                    node_id=parsed.node_id,
                    reason=f"duplicate node_id {parsed.node_id!r}",
                )
            )
            continue
        parsed_by_id[parsed.node_id] = parsed

    known: set[str] = set(parsed_by_id.keys())
    if known_ids is not None:
        known.update(str(nid).strip() for nid in known_ids if str(nid).strip())

    dangling_edges: list[DanglingEdge] = []
    adjacency: dict[str, tuple[str, ...]] = {}

    for nid in sorted(parsed_by_id):
        entry = parsed_by_id[nid]
        neighbors: list[str] = []
        for parent_id in entry.parent_ids:
            neighbors.append(parent_id)
            if parent_id not in known:
                dangling_edges.append(
                    DanglingEdge(
                        source_id=nid,
                        target_id=parent_id,
                        edge_kind="causal_parent",
                    )
                )
        if entry.supersedes_id is not None:
            neighbors.append(entry.supersedes_id)
            if entry.supersedes_id not in known:
                dangling_edges.append(
                    DanglingEdge(
                        source_id=nid,
                        target_id=entry.supersedes_id,
                        edge_kind="supersedes",
                    )
                )
        adjacency[nid] = tuple(neighbors)

    dangling_edges.sort(key=lambda e: (e.source_id, e.edge_kind, e.target_id))
    cycles = _detect_cycles(adjacency)

    stale_entries: list[StaleEntry] = []
    for nid in sorted(parsed_by_id):
        entry = parsed_by_id[nid]
        if entry.expires_at is not None and entry.expires_at <= ref_dt:
            stale_entries.append(
                StaleEntry(
                    node_id=nid,
                    reason="expires_at_elapsed",
                    reference_utc=ref_utc,
                    expired_at_utc=format_utc(entry.expires_at),
                    ttl_days=entry.ttl_days,
                )
            )
        elif entry.valid_until is not None and entry.valid_until <= ref_dt:
            stale_entries.append(
                StaleEntry(
                    node_id=nid,
                    reason="valid_until_elapsed",
                    reference_utc=ref_utc,
                    expired_at_utc=format_utc(entry.valid_until),
                    ttl_days=entry.ttl_days,
                )
            )
        elif (
            entry.ttl_days is not None
            and entry.ttl_days > 0
            and entry.valid_from is not None
        ):
            expiry_dt = entry.valid_from + timedelta(days=entry.ttl_days)
            if expiry_dt <= ref_dt:
                stale_entries.append(
                    StaleEntry(
                        node_id=nid,
                        reason="ttl_expired",
                        reference_utc=ref_utc,
                        expired_at_utc=format_utc(expiry_dt),
                        ttl_days=entry.ttl_days,
                    )
                )

    findings: list[IntegrityFinding] = []
    for item in malformed:
        findings.append(
            IntegrityFinding(
                code="malformed_entry",
                severity="error",
                node_id=item.node_id,
                message=item.reason,
            )
        )
    for edge in dangling_edges:
        findings.append(
            IntegrityFinding(
                code="dangling_edge",
                severity="error",
                node_id=edge.source_id,
                target_id=edge.target_id,
                message=f"dangling {edge.edge_kind} edge to {edge.target_id!r}",
            )
        )
    for cycle in cycles:
        findings.append(
            IntegrityFinding(
                code="cycle_detected",
                severity="error",
                node_id=cycle.nodes[0],
                message=f"cycle detected: {' -> '.join(cycle.nodes)}",
            )
        )
    stale_severity = "error" if fail_on_stale else "warning"
    for stale in stale_entries:
        findings.append(
            IntegrityFinding(
                code="stale_entry",
                severity=stale_severity,
                node_id=stale.node_id,
                message=f"{stale.reason} at {stale.expired_at_utc}",
            )
        )

    passed = (
        not malformed
        and not dangling_edges
        and not cycles
        and (not fail_on_stale or not stale_entries)
    )

    return CausalMemoryIntegrityReport(
        passed=passed,
        total_entries=len(entry_list),
        valid_entries=len(parsed_by_id),
        reference_utc=ref_utc,
        dangling_edges=tuple(dangling_edges),
        cycles=tuple(cycles),
        stale_entries=tuple(stale_entries),
        malformed_entries=tuple(malformed),
        findings=tuple(findings),
    )


def verify_causal_graph(
    graph: BiTemporalCausalGraph,
    *,
    now: str | datetime | None = None,
    fail_on_stale: bool = True,
    include_archive: bool = True,
) -> CausalMemoryIntegrityReport:
    """Verify all active nodes in a ``BiTemporalCausalGraph``."""
    known_ids = (
        {node.node_id for node in graph.archived_nodes()} if include_archive else None
    )
    return verify_causal_entries(
        graph.all_nodes(),
        now=now,
        fail_on_stale=fail_on_stale,
        known_ids=known_ids,
    )


def verify_causal_jsonl(
    path: Path | str,
    *,
    now: str | datetime | None = None,
    fail_on_stale: bool = True,
    known_ids: Iterable[str] | None = None,
) -> CausalMemoryIntegrityReport:
    """Load causal memory records from a JSONL file and verify them."""
    records = read_jsonl_safe(path)
    return verify_causal_entries(
        records,
        now=now,
        fail_on_stale=fail_on_stale,
        known_ids=known_ids,
    )
