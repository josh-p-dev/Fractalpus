"""Multi-repo living-issue dependency graph, wave planner, and cycle/blocker detector.

Pure Python 3.10+ standard library implementation using
:func:`fractalpus.fs_atomic.atomic_write_json` for atomic JSON export.
"""

from __future__ import annotations

import heapq
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.memory_cells.spec_code_drift_detector import (
    IssueSpecSnapshot,
    SpecDriftReport,
    detect_spec_to_code_drift,
)

SCHEMA_VERSION: str = "es1.cross_repo_issue_graph.v1"

_CLOSED_STATUSES: frozenset[str] = frozenset({"closed", "done", "merged", "resolved"})
_ISSUE_REF_RE = re.compile(
    r"(?:(?P<repo>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?))?#(?P<num>\d+)"
)
_EDGE_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?P<kind>blocks|depends_on|depends-on|blocked_by|blocked-by)\s*:\s*(?P<rest>.+?)\s*$",
    re.IGNORECASE,
)


class CrossRepoCycleError(ValueError):
    """Raised when the cross-repo issue dependency graph contains a cycle."""

    def __init__(self, cycle: Sequence[str], message: str | None = None) -> None:
        self.cycle: tuple[str, ...] = tuple(cycle)
        chain = " -> ".join(self.cycle)
        super().__init__(message or f"Cross-repo issue dependency cycle detected: {chain}")


def normalize_issue_ref(raw: str, *, default_repo: str = "") -> str:
    """Normalize an issue reference to ``owner/repo#N`` or ``repo#N``.

    Accepts ``owner/repo#N``, ``repo#N``, or ``#N`` (when ``default_repo`` is set).
    """
    text = str(raw).strip()
    match = _ISSUE_REF_RE.fullmatch(text)
    if not match:
        raise ValueError(f"Invalid cross-repo issue reference: {raw!r}")
    repo = match.group("repo") or default_repo.strip()
    num = int(match.group("num"))
    if not repo:
        raise ValueError(f"Issue reference {raw!r} requires a repo prefix or default_repo")
    return f"{repo}#{num}"


def _split_issue_ref(ref: str) -> tuple[str, int]:
    repo, num_str = ref.rsplit("#", 1)
    return repo, int(num_str)


def _extract_refs_from_text(text: str, *, default_repo: str = "") -> tuple[str, ...]:
    out: list[str] = []
    for match in _ISSUE_REF_RE.finditer(text):
        repo = match.group("repo") or default_repo.strip()
        if not repo:
            continue
        ref = f"{repo}#{int(match.group('num'))}"
        if ref not in out:
            out.append(ref)
    return tuple(out)


def parse_edge_lines(
    body: str,
    *,
    default_repo: str = "",
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Parse ``depends_on``/``blocked_by`` and ``blocks`` lines from markdown text.

    Returns ``(depends_on, blocks)`` tuples of normalized issue references.
    """
    depends_on: list[str] = []
    blocks: list[str] = []
    for line in body.splitlines():
        match = _EDGE_LINE_RE.match(line)
        if not match:
            continue
        kind = match.group("kind").lower().replace("-", "_")
        refs = _extract_refs_from_text(match.group("rest"), default_repo=default_repo)
        target = blocks if kind == "blocks" else depends_on
        for ref in refs:
            if ref not in target:
                target.append(ref)
    return tuple(depends_on), tuple(blocks)


@dataclass(frozen=True)
class CrossRepoIssueNode:
    """Normalized representation of a living issue in a multi-repo graph."""

    issue_ref: str
    repo: str
    number: int
    status: str = "open"
    title: str = ""
    depends_on: tuple[str, ...] = ()
    blocks: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_open(self) -> bool:
        return self.status.strip().lower() not in _CLOSED_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_ref": self.issue_ref,
            "repo": self.repo,
            "number": self.number,
            "status": self.status,
            "title": self.title,
            "depends_on": list(self.depends_on),
            "blocks": list(self.blocks),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrossRepoIssueNode:
        issue_ref = normalize_issue_ref(str(data["issue_ref"]))
        repo, num = _split_issue_ref(issue_ref)
        depends_on = tuple(str(x) for x in data.get("depends_on", ()))
        blocks = tuple(str(x) for x in data.get("blocks", ()))
        meta = data.get("metadata")
        return cls(
            issue_ref=issue_ref,
            repo=repo,
            number=num,
            status=str(data.get("status", "open")),
            title=str(data.get("title", "")),
            depends_on=depends_on,
            blocks=blocks,
            metadata=dict(meta) if isinstance(meta, Mapping) else {},
        )


@dataclass(frozen=True)
class CrossRepoGraphReport:
    """Resolved DAG report for multi-repo living issues."""

    nodes: dict[str, CrossRepoIssueNode]
    topological_order: tuple[str, ...]
    waves: tuple[tuple[str, ...], ...]
    unblocked_leaves: tuple[str, ...]
    blocked_by: dict[str, tuple[str, ...]]
    edges: tuple[tuple[str, str], ...]
    exported_at_utc: str
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "exported_at_utc": self.exported_at_utc,
            "nodes": {k: v.to_dict() for k, v in sorted(self.nodes.items())},
            "edges": [list(edge) for edge in self.edges],
            "topological_order": list(self.topological_order),
            "waves": [list(wave) for wave in self.waves],
            "unblocked_leaves": list(self.unblocked_leaves),
            "blocked_by": {k: list(v) for k, v in sorted(self.blocked_by.items())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrossRepoGraphReport:
        raw_nodes = data.get("nodes", {})
        nodes = {
            str(k): CrossRepoIssueNode.from_dict(v)
            for k, v in raw_nodes.items()
            if isinstance(v, Mapping)
        }
        edges = tuple((str(e[0]), str(e[1])) for e in data.get("edges", ()) if len(e) == 2)
        topo = tuple(str(x) for x in data.get("topological_order", ()))
        waves = tuple(tuple(str(x) for x in w) for w in data.get("waves", ()))
        leaves = tuple(str(x) for x in data.get("unblocked_leaves", ()))
        blocked_by = {
            str(k): tuple(str(x) for x in v)
            for k, v in data.get("blocked_by", {}).items()
        }
        return cls(
            nodes=nodes,
            topological_order=topo,
            waves=waves,
            unblocked_leaves=leaves,
            blocked_by=blocked_by,
            edges=edges,
            exported_at_utc=str(data.get("exported_at_utc", "")),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
        )


def _normalize_ref_list(raw: Any, *, default_repo: str = "") -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return list(_extract_refs_from_text(raw, default_repo=default_repo))
    out: list[str] = []
    if isinstance(raw, Sequence):
        for item in raw:
            ref = normalize_issue_ref(str(item), default_repo=default_repo)
            if ref not in out:
                out.append(ref)
    return out


def _coerce_node(
    raw: Mapping[str, Any] | CrossRepoIssueNode,
    *,
    default_repo: str = "",
) -> CrossRepoIssueNode:
    if isinstance(raw, CrossRepoIssueNode):
        return raw

    repo_hint = str(raw.get("repo") or default_repo or "").strip()
    if raw.get("issue_ref"):
        issue_ref = normalize_issue_ref(str(raw["issue_ref"]), default_repo=repo_hint)
    elif raw.get("id") and "#" in str(raw["id"]):
        issue_ref = normalize_issue_ref(str(raw["id"]), default_repo=repo_hint)
    else:
        num = raw.get("number")
        if num is None:
            raise ValueError("Issue record must include 'issue_ref' or ('repo', 'number')")
        issue_ref = normalize_issue_ref(f"{repo_hint}#{num}", default_repo=repo_hint)

    repo, number = _split_issue_ref(issue_ref)
    depends_on = _normalize_ref_list(raw.get("depends_on"), default_repo=repo)
    depends_on_extra = _normalize_ref_list(raw.get("blocked_by"), default_repo=repo)
    for ref in depends_on_extra:
        if ref not in depends_on:
            depends_on.append(ref)

    blocks = _normalize_ref_list(raw.get("blocks"), default_repo=repo)

    body = str(raw.get("body") or "")
    if body:
        body_deps, body_blocks = parse_edge_lines(body, default_repo=repo)
        for ref in body_deps:
            if ref not in depends_on:
                depends_on.append(ref)
        for ref in body_blocks:
            if ref not in blocks:
                blocks.append(ref)

    meta = raw.get("metadata")
    metadata_dict = dict(meta) if isinstance(meta, Mapping) else {}
    if body and "body" not in metadata_dict:
        metadata_dict["body"] = body
    return CrossRepoIssueNode(
        issue_ref=issue_ref,
        repo=repo,
        number=number,
        status=str(raw.get("status", "open")),
        title=str(raw.get("title", "")),
        depends_on=tuple(depends_on),
        blocks=tuple(blocks),
        metadata=metadata_dict,
    )


def _find_cycle_path(
    nodes: Sequence[str],
    adjacency: Mapping[str, Sequence[str]],
) -> tuple[str, ...] | None:
    """Return a deterministic closed cycle path ``(a, ..., a)`` if one exists."""
    # 0 = unvisited, 1 = visiting, 2 = visited
    color: dict[str, int] = {node: 0 for node in nodes}
    stack: list[str] = []
    pos: dict[str, int] = {}

    def _dfs(node: str) -> tuple[str, ...] | None:
        color[node] = 1
        pos[node] = len(stack)
        stack.append(node)
        for nxt in adjacency.get(node, ()):
            state = color.get(nxt, 0)
            if state == 1:
                idx = pos[nxt]
                return tuple(stack[idx:]) + (nxt,)
            if state == 0:
                found = _dfs(nxt)
                if found is not None:
                    return found
        stack.pop()
        pos.pop(node, None)
        color[node] = 2
        return None

    for start in sorted(nodes):
        if color[start] == 0:
            cycle = _dfs(start)
            if cycle is not None:
                return cycle
    return None


def build_cross_repo_issue_graph(
    issues: Sequence[Mapping[str, Any] | CrossRepoIssueNode],
    *,
    default_repo: str = "",
    now_utc: datetime | None = None,
) -> CrossRepoGraphReport:
    """Build a multi-repo issue DAG, detect cycles, and compute blockers/waves.

    Edges are directed ``(upstream, downstream)``: ``upstream`` blocks ``downstream``.
    Raises :class:`CrossRepoCycleError` with the exact cycle path if cyclic.
    """
    nodes: dict[str, CrossRepoIssueNode] = {}
    for raw in issues:
        node = _coerce_node(raw, default_repo=default_repo)
        nodes[node.issue_ref] = node

    # Collect directed edges: upstream -> downstream
    edge_set: set[tuple[str, str]] = set()
    for node in list(nodes.values()):
        for upstream in node.depends_on:
            edge_set.add((upstream, node.issue_ref))
            if upstream not in nodes:
                repo, num = _split_issue_ref(upstream)
                nodes[upstream] = CrossRepoIssueNode(
                    issue_ref=upstream,
                    repo=repo,
                    number=num,
                    status="open",
                )
        for downstream in node.blocks:
            edge_set.add((node.issue_ref, downstream))
            if downstream not in nodes:
                repo, num = _split_issue_ref(downstream)
                nodes[downstream] = CrossRepoIssueNode(
                    issue_ref=downstream,
                    repo=repo,
                    number=num,
                    status="open",
                )

    sorted_nodes = sorted(nodes.keys())
    adj: dict[str, list[str]] = {ref: [] for ref in sorted_nodes}
    rev_adj: dict[str, list[str]] = {ref: [] for ref in sorted_nodes}
    in_degree: dict[str, int] = {ref: 0 for ref in sorted_nodes}

    sorted_edges = tuple(sorted(edge_set))
    for upstream, downstream in sorted_edges:
        adj[upstream].append(downstream)
        rev_adj[downstream].append(upstream)
        in_degree[downstream] += 1

    cycle = _find_cycle_path(sorted_nodes, adj)
    if cycle is not None:
        raise CrossRepoCycleError(cycle)

    # Deterministic topological order (Kahn's algorithm with min-heap).
    heap = [ref for ref in sorted_nodes if in_degree[ref] == 0]
    heapq.heapify(heap)
    deg_work = dict(in_degree)
    topo: list[str] = []
    while heap:
        current = heapq.heappop(heap)
        topo.append(current)
        for nxt in adj[current]:
            deg_work[nxt] -= 1
            if deg_work[nxt] == 0:
                heapq.heappush(heap, nxt)

    # Deterministic execution waves.
    deg_wave = dict(in_degree)
    remaining = set(sorted_nodes)
    waves: list[tuple[str, ...]] = []
    while remaining:
        frontier = tuple(sorted(ref for ref in remaining if deg_wave[ref] == 0))
        waves.append(frontier)
        for ref in frontier:
            remaining.remove(ref)
            for nxt in adj[ref]:
                deg_wave[nxt] -= 1

    # Open upstream blockers per issue.
    blocked_by: dict[str, tuple[str, ...]] = {}
    unblocked_leaves: list[str] = []
    for ref in sorted_nodes:
        open_blockers = tuple(
            sorted(up for up in rev_adj[ref] if nodes[up].is_open)
        )
        blocked_by[ref] = open_blockers
        if nodes[ref].is_open and not open_blockers:
            unblocked_leaves.append(ref)

    timestamp = (now_utc or datetime.now(timezone.utc)).isoformat()
    return CrossRepoGraphReport(
        nodes=nodes,
        topological_order=tuple(topo),
        waves=tuple(waves),
        unblocked_leaves=tuple(unblocked_leaves),
        blocked_by=blocked_by,
        edges=sorted_edges,
        exported_at_utc=timestamp,
    )


def export_graph_json(report: CrossRepoGraphReport, path: Path | str) -> Path:
    """Atomically export a :class:`CrossRepoGraphReport` as JSON."""
    target = Path(path)
    atomic_write_json(target, report.to_dict())
    return target


def load_graph_json(path: Path | str) -> CrossRepoGraphReport:
    """Load a :class:`CrossRepoGraphReport` from JSON."""
    target = Path(path)
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise TypeError(f"Expected JSON object in {target}")
    return CrossRepoGraphReport.from_dict(data)


def audit_graph_spec_drift(
    graph_or_nodes: CrossRepoGraphReport | Mapping[str, CrossRepoIssueNode] | Sequence[CrossRepoIssueNode],
    repo_root_or_paths: Path | str | Collection[str],
    *,
    now_utc: datetime | None = None,
) -> dict[str, SpecDriftReport]:
    """Audit living-issue nodes in a graph for spec-to-code drift.

    Accepts a :class:`CrossRepoGraphReport`, a mapping of
    ``issue_ref -> CrossRepoIssueNode``, or a sequence of
    :class:`CrossRepoIssueNode` instances. Returns a dict mapping each
    ``issue_ref`` (sorted ascending) to its :class:`SpecDriftReport`.
    """
    if isinstance(graph_or_nodes, CrossRepoGraphReport):
        nodes_map: Mapping[str, CrossRepoIssueNode] = graph_or_nodes.nodes
    elif isinstance(graph_or_nodes, Mapping):
        nodes_map = graph_or_nodes
    else:
        nodes_map = {node.issue_ref: node for node in graph_or_nodes}

    reports: dict[str, SpecDriftReport] = {}
    for issue_ref in sorted(nodes_map.keys()):
        node = nodes_map[issue_ref]
        snapshot = IssueSpecSnapshot.from_body(
            node.number,
            str(node.metadata.get("body", "")),
            title=node.title,
            state=node.status,
            repo=node.repo,
        )
        reports[issue_ref] = detect_spec_to_code_drift(
            snapshot,
            repo_root_or_paths,
            now_utc=now_utc,
        )
    return reports


__all__ = [
    "SCHEMA_VERSION",
    "CrossRepoCycleError",
    "CrossRepoGraphReport",
    "CrossRepoIssueNode",
    "IssueSpecSnapshot",
    "SpecDriftReport",
    "audit_graph_spec_drift",
    "build_cross_repo_issue_graph",
    "detect_spec_to_code_drift",
    "export_graph_json",
    "load_graph_json",
    "normalize_issue_ref",
    "parse_edge_lines",
]
