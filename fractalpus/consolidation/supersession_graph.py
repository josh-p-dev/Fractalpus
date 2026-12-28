"""Reason+Expiry Supersession DAG & Belief Lineage Store (#3270 / SWC-02).

Persists an append-only JSONL directed acyclic graph of belief supersessions:
``belief_id -> superseded_by`` with mandatory explicit ``reason``, valid
timezone-aware ISO-8601 ``expiry_utc``, and optional ``evidence_digest``.

Invariants (fail-closed):
- Any edge missing a non-empty ``reason`` or valid timezone-aware ISO-8601
  ``expiry_utc`` is rejected before touching disk.
- Any edge introducing a direct (self-loop) or transitive cycle is rejected
  before appending.
- Corrupt or invariant-violating lines encountered while loading an existing
  JSONL store are quarantined with line number and error reason instead of
  crashing readers or silently entering the DAG.
- ``resolve_active_belief(belief_id, now_utc=...)`` follows only non-expired
  edges transitively, so expired supersessions automatically reactivate the
  prior belief.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
from typing import Any

SCHEMA_VERSION = "BeliefSupersessionEdgeV1"
DEFAULT_DAG_RELPATH = Path(".ops") / "belief_supersession_dag.jsonl"


class SupersessionValidationError(ValueError):
    """Raised when a supersession edge fails fail-closed validation."""


class SupersessionCycleError(SupersessionValidationError):
    """Raised when a supersession edge would introduce a cycle in the DAG."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_utc_iso(dt: datetime) -> str:
    """Format a timezone-aware datetime as canonical UTC ISO-8601 (``Z`` suffix)."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise SupersessionValidationError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso8601_utc(value: str | datetime, *, field_name: str = "expiry_utc") -> datetime:
    """Parse and validate a timezone-aware ISO-8601 timestamp into UTC.

    Rejects empty strings, date-only strings, naive datetimes without a
    timezone designator (``Z`` or ``±HH:MM``), and malformed values.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise SupersessionValidationError(
                f"{field_name} must include a timezone offset (UTC 'Z' or +/-HH:MM)"
            )
        return value.astimezone(timezone.utc)

    raw = str(value if value is not None else "").strip()
    if not raw:
        raise SupersessionValidationError(f"{field_name} is required and must be valid ISO-8601")

    if "T" not in raw and "t" not in raw and " " not in raw:
        raise SupersessionValidationError(
            f"{field_name} must be a full ISO-8601 timestamp with time and timezone, got {raw!r}"
        )

    normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SupersessionValidationError(
            f"{field_name} is not a valid ISO-8601 timestamp: {raw!r}"
        ) from exc

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SupersessionValidationError(
            f"{field_name} must include a timezone offset (UTC 'Z' or +/-HH:MM), got {raw!r}"
        )
    return parsed.astimezone(timezone.utc)


def _require_non_empty(value: Any, field_name: str) -> str:
    text = str(value if value is not None else "").strip()
    if not text:
        raise SupersessionValidationError(f"{field_name} must be a non-empty string")
    return text


def _normalize_now(now_utc: str | datetime | None) -> datetime:
    if now_utc is None:
        return _utc_now()
    return parse_iso8601_utc(now_utc, field_name="now_utc")


@dataclass(frozen=True)
class SupersessionEdge:
    """Single validated edge in the belief supersession DAG."""

    belief_id: str
    superseded_by: str
    reason: str
    expiry_utc: str
    evidence_digest: str = ""
    recorded_at_utc: str = ""
    schema_version: str = SCHEMA_VERSION

    @property
    def expiry_dt(self) -> datetime:
        return parse_iso8601_utc(self.expiry_utc, field_name="expiry_utc")

    def is_expired(self, now_utc: str | datetime | None = None) -> bool:
        now_dt = _normalize_now(now_utc)
        return self.expiry_dt <= now_dt

    def is_active(self, now_utc: str | datetime | None = None) -> bool:
        return not self.is_expired(now_utc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "belief_id": self.belief_id,
            "superseded_by": self.superseded_by,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "evidence_digest": self.evidence_digest,
            "recorded_at_utc": self.recorded_at_utc,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SupersessionEdge:
        if not isinstance(data, dict):
            raise SupersessionValidationError("Edge record must be a JSON object")
        belief_id = _require_non_empty(data.get("belief_id"), "belief_id")
        superseded_by = _require_non_empty(data.get("superseded_by"), "superseded_by")
        if belief_id == superseded_by:
            raise SupersessionCycleError(
                f"Self-loop supersession rejected: {belief_id!r} cannot supersede itself"
            )
        reason = _require_non_empty(data.get("reason"), "reason")
        expiry_dt = parse_iso8601_utc(data.get("expiry_utc", ""), field_name="expiry_utc")
        evidence_digest = str(data.get("evidence_digest") or "").strip()
        recorded_raw = str(data.get("recorded_at_utc") or "").strip()
        if recorded_raw:
            recorded_at_utc = format_utc_iso(
                parse_iso8601_utc(recorded_raw, field_name="recorded_at_utc")
            )
        else:
            recorded_at_utc = ""
        schema_version = str(data.get("schema_version") or SCHEMA_VERSION).strip() or SCHEMA_VERSION
        return cls(
            belief_id=belief_id,
            superseded_by=superseded_by,
            reason=reason,
            expiry_utc=format_utc_iso(expiry_dt),
            evidence_digest=evidence_digest,
            recorded_at_utc=recorded_at_utc,
            schema_version=schema_version,
        )


@dataclass(frozen=True)
class QuarantinedLine:
    """Record of a corrupt or invalid JSONL line quarantined during load."""

    line_number: int
    raw: str
    error: str
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_number": self.line_number,
            "raw": self.raw,
            "error": self.error,
            "digest": self.digest,
        }


@dataclass(frozen=True)
class GraphLoadResult:
    """Snapshot produced when reading the append-only JSONL DAG store."""

    edges: tuple[SupersessionEdge, ...]
    quarantined: tuple[QuarantinedLine, ...]


@dataclass(frozen=True)
class ResolutionResult:
    """Detailed result of resolving a belief ID through active DAG edges."""

    query_belief_id: str
    active_belief_id: str
    chain: tuple[str, ...]
    active_edges_followed: tuple[SupersessionEdge, ...]
    expired_edges_encountered: tuple[SupersessionEdge, ...]
    evaluated_at_utc: str

    @property
    def superseded(self) -> bool:
        return self.active_belief_id != self.query_belief_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_belief_id": self.query_belief_id,
            "active_belief_id": self.active_belief_id,
            "superseded": self.superseded,
            "chain": list(self.chain),
            "active_edges_followed": [e.to_dict() for e in self.active_edges_followed],
            "expired_edges_encountered": [e.to_dict() for e in self.expired_edges_encountered],
            "evaluated_at_utc": self.evaluated_at_utc,
        }


def _has_path(adjacency: dict[str, list[str]], start: str, target: str) -> bool:
    """Return True if ``target`` is reachable from ``start`` in ``adjacency``."""
    if start == target:
        return True
    visited: set[str] = {start}
    queue: deque[str] = deque([start])
    while queue:
        node = queue.popleft()
        for nxt in adjacency.get(node, ()):
            if nxt == target:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _line_digest(line_number: int, raw: str) -> str:
    payload = f"{line_number}:{raw}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


class BeliefSupersessionGraph:
    """Append-only Reason+Expiry belief supersession DAG store."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        quarantine_path: Path | str | None = None,
    ) -> None:
        self.path = Path(path) if path is not None else DEFAULT_DAG_RELPATH
        if quarantine_path is not None:
            self.quarantine_path = Path(quarantine_path)
        else:
            self.quarantine_path = self.path.with_name(f"{self.path.stem}.quarantine.jsonl")
        self._lock = threading.Lock()

    def load(self) -> GraphLoadResult:
        """Load all valid DAG edges and quarantine any corrupt/invalid/cyclic lines."""
        if not self.path.is_file():
            return GraphLoadResult(edges=(), quarantined=())

        edges: list[SupersessionEdge] = []
        quarantined: list[QuarantinedLine] = []
        adjacency: dict[str, list[str]] = {}

        content = self.path.read_text(encoding="utf-8", errors="replace")
        for line_number, raw_line in enumerate(content.splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
                edge = SupersessionEdge.from_dict(parsed)
                if _has_path(adjacency, edge.superseded_by, edge.belief_id):
                    raise SupersessionCycleError(
                        f"Cycle detected in persisted DAG: {edge.belief_id!r} -> {edge.superseded_by!r}"
                    )
            except (json.JSONDecodeError, SupersessionValidationError, TypeError, ValueError) as exc:
                quarantined.append(
                    QuarantinedLine(
                        line_number=line_number,
                        raw=stripped,
                        error=f"{type(exc).__name__}: {exc}",
                        digest=_line_digest(line_number, stripped),
                    )
                )
                continue

            edges.append(edge)
            adjacency.setdefault(edge.belief_id, []).append(edge.superseded_by)

        return GraphLoadResult(edges=tuple(edges), quarantined=tuple(quarantined))

    def quarantine_corrupt(self) -> list[QuarantinedLine]:
        """Persist any corrupt/invalid lines to the quarantine sidecar JSONL idempotently."""
        with self._lock:
            result = self.load()
            if not result.quarantined:
                return []

            existing_digests: set[str] = set()
            if self.quarantine_path.is_file():
                for line in self.quarantine_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                        if isinstance(obj, dict) and obj.get("digest"):
                            existing_digests.add(str(obj["digest"]))
                    except (json.JSONDecodeError, ValueError):
                        continue

            new_items = [q for q in result.quarantined if q.digest not in existing_digests]
            if new_items:
                self.quarantine_path.parent.mkdir(parents=True, exist_ok=True)
                with self.quarantine_path.open("a", encoding="utf-8") as fh:
                    for item in new_items:
                        fh.write(json.dumps(item.to_dict(), sort_keys=True, separators=(",", ":")) + "\n")
                    fh.flush()
            return list(result.quarantined)

    def add_edge(
        self,
        belief_id: str,
        superseded_by: str,
        *,
        reason: str,
        expiry_utc: str | datetime,
        evidence_digest: str = "",
        recorded_at_utc: str | datetime | None = None,
    ) -> SupersessionEdge:
        """Validate and append a new supersession edge fail-closed."""
        clean_belief_id = _require_non_empty(belief_id, "belief_id")
        clean_superseded_by = _require_non_empty(superseded_by, "superseded_by")
        clean_reason = _require_non_empty(reason, "reason")
        expiry_dt = parse_iso8601_utc(expiry_utc, field_name="expiry_utc")
        recorded_dt = _normalize_now(recorded_at_utc)

        if clean_belief_id == clean_superseded_by:
            raise SupersessionCycleError(
                f"Self-loop supersession rejected: {clean_belief_id!r} cannot supersede itself"
            )

        edge = SupersessionEdge(
            belief_id=clean_belief_id,
            superseded_by=clean_superseded_by,
            reason=clean_reason,
            expiry_utc=format_utc_iso(expiry_dt),
            evidence_digest=str(evidence_digest or "").strip(),
            recorded_at_utc=format_utc_iso(recorded_dt),
        )

        with self._lock:
            loaded = self.load()
            adjacency: dict[str, list[str]] = {}
            for existing in loaded.edges:
                adjacency.setdefault(existing.belief_id, []).append(existing.superseded_by)

            if _has_path(adjacency, edge.superseded_by, edge.belief_id):
                raise SupersessionCycleError(
                    f"Cycle detected: adding {edge.belief_id!r} -> {edge.superseded_by!r} would create a cycle"
                )

            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(edge.to_dict(), sort_keys=True, separators=(",", ":"))
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(serialized + "\n")
                fh.flush()

        return edge

    def resolve_detail(
        self,
        belief_id: str,
        *,
        now_utc: str | datetime | None = None,
    ) -> ResolutionResult:
        """Resolve ``belief_id`` transitively across active (non-expired) edges."""
        query_id = _require_non_empty(belief_id, "belief_id")
        now_dt = _normalize_now(now_utc)
        loaded = self.load()

        outgoing: dict[str, list[SupersessionEdge]] = {}
        for edge in loaded.edges:
            outgoing.setdefault(edge.belief_id, []).append(edge)

        current = query_id
        chain: list[str] = [current]
        followed: list[SupersessionEdge] = []
        expired_seen: list[SupersessionEdge] = []
        visited: set[str] = {current}

        while True:
            candidates = outgoing.get(current, ())
            if not candidates:
                break

            active_candidates: list[SupersessionEdge] = []
            for cand in candidates:
                if cand.expiry_dt <= now_dt:
                    expired_seen.append(cand)
                else:
                    active_candidates.append(cand)

            if not active_candidates:
                break

            # Most recently appended active edge wins when multiple exist.
            chosen = active_candidates[-1]
            if chosen.superseded_by in visited:
                break
            followed.append(chosen)
            current = chosen.superseded_by
            visited.add(current)
            chain.append(current)

        return ResolutionResult(
            query_belief_id=query_id,
            active_belief_id=current,
            chain=tuple(chain),
            active_edges_followed=tuple(followed),
            expired_edges_encountered=tuple(expired_seen),
            evaluated_at_utc=format_utc_iso(now_dt),
        )

    def resolve_active_belief(
        self,
        belief_id: str,
        *,
        now_utc: str | datetime | None = None,
    ) -> str:
        """Return the active belief ID reached by following non-expired edges."""
        return self.resolve_detail(belief_id, now_utc=now_utc).active_belief_id

    def get_lineage(
        self,
        belief_id: str,
        *,
        now_utc: str | datetime | None = None,
    ) -> dict[str, Any]:
        """Return ancestors, descendants, active resolution, and annotated edges."""
        query_id = _require_non_empty(belief_id, "belief_id")
        now_dt = _normalize_now(now_utc)
        loaded = self.load()

        outgoing: dict[str, list[SupersessionEdge]] = {}
        incoming: dict[str, list[SupersessionEdge]] = {}
        for edge in loaded.edges:
            outgoing.setdefault(edge.belief_id, []).append(edge)
            incoming.setdefault(edge.superseded_by, []).append(edge)

        ancestors: list[str] = []
        seen_anc: set[str] = {query_id}
        q_in: deque[str] = deque([query_id])
        while q_in:
            node = q_in.popleft()
            for edge in incoming.get(node, ()):
                if edge.belief_id not in seen_anc:
                    seen_anc.add(edge.belief_id)
                    ancestors.append(edge.belief_id)
                    q_in.append(edge.belief_id)

        descendants: list[str] = []
        seen_desc: set[str] = {query_id}
        q_out: deque[str] = deque([query_id])
        while q_out:
            node = q_out.popleft()
            for edge in outgoing.get(node, ()):
                if edge.superseded_by not in seen_desc:
                    seen_desc.add(edge.superseded_by)
                    descendants.append(edge.superseded_by)
                    q_out.append(edge.superseded_by)

        related_nodes = seen_anc | seen_desc
        related_edges: list[dict[str, Any]] = []
        for edge in loaded.edges:
            if edge.belief_id in related_nodes and edge.superseded_by in related_nodes:
                item = edge.to_dict()
                expired = edge.expiry_dt <= now_dt
                item["expired"] = expired
                item["active"] = not expired
                related_edges.append(item)

        resolution = self.resolve_detail(query_id, now_utc=now_dt)
        return {
            "belief_id": query_id,
            "active_belief_id": resolution.active_belief_id,
            "superseded": resolution.superseded,
            "chain": list(resolution.chain),
            "ancestors": ancestors,
            "descendants": descendants,
            "edges": related_edges,
            "quarantined_count": len(loaded.quarantined),
            "evaluated_at_utc": format_utc_iso(now_dt),
        }

    def status(self, *, now_utc: str | datetime | None = None) -> dict[str, Any]:
        """Return DAG store health, edge counts, and quarantine summary."""
        now_dt = _normalize_now(now_utc)
        loaded = self.load()
        active_count = 0
        expired_count = 0
        nodes: set[str] = set()
        for edge in loaded.edges:
            nodes.add(edge.belief_id)
            nodes.add(edge.superseded_by)
            if edge.expiry_dt <= now_dt:
                expired_count += 1
            else:
                active_count += 1

        return {
            "schema_version": SCHEMA_VERSION,
            "path": str(self.path),
            "quarantine_path": str(self.quarantine_path),
            "exists": self.path.is_file(),
            "total_valid_edges": len(loaded.edges),
            "active_edges": active_count,
            "expired_edges": expired_count,
            "unique_beliefs": len(nodes),
            "quarantined_count": len(loaded.quarantined),
            "quarantined": [q.to_dict() for q in loaded.quarantined],
            "evaluated_at_utc": format_utc_iso(now_dt),
        }


def record_supersession(
    belief_id: str,
    superseded_by: str,
    *,
    reason: str,
    expiry_utc: str | datetime,
    evidence_digest: str = "",
    dag_path: Path | str | None = None,
) -> SupersessionEdge:
    """Append a validated Reason+Expiry supersession edge to the DAG store."""
    return BeliefSupersessionGraph(dag_path).add_edge(
        belief_id,
        superseded_by,
        reason=reason,
        expiry_utc=expiry_utc,
        evidence_digest=evidence_digest,
    )


def resolve_active_belief(
    belief_id: str,
    *,
    dag_path: Path | str | None = None,
    now_utc: str | datetime | None = None,
) -> str:
    """Resolve ``belief_id`` transitively to its currently active belief ID."""
    return BeliefSupersessionGraph(dag_path).resolve_active_belief(belief_id, now_utc=now_utc)


__all__ = [
    "BeliefSupersessionGraph",
    "DEFAULT_DAG_RELPATH",
    "GraphLoadResult",
    "QuarantinedLine",
    "ResolutionResult",
    "SCHEMA_VERSION",
    "SupersessionCycleError",
    "SupersessionEdge",
    "SupersessionValidationError",
    "format_utc_iso",
    "parse_iso8601_utc",
    "record_supersession",
    "resolve_active_belief",
]
