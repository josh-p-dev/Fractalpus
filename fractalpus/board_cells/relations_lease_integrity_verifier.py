"""Board issue relations and lease-expiry integrity verifier for Fractalpus."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.board_cells.relations_and_leases import (
    VALID_RELATION_KINDS,
    parse_issue_relations,
)

CODE_ASYMMETRIC_PARENT_CHILD = "ASYMMETRIC_PARENT_CHILD"
CODE_MULTIPLE_PARENTS = "MULTIPLE_PARENTS"
CODE_ORPHAN_EDGE = "ORPHAN_EDGE"
CODE_SELF_RELATION = "SELF_RELATION"
CODE_STALE_LEASE_RECLAIMABLE = "STALE_LEASE_RECLAIMABLE"
CODE_CONCURRENT_LEASE_CONFLICT = "CONCURRENT_LEASE_CONFLICT"
CODE_INVALID_LEASE_TIMESTAMP = "INVALID_LEASE_TIMESTAMP"

RELEASED_LEASE_STATUSES: frozenset[str] = frozenset({
    "released",
    "closed",
    "cancelled",
    "canceled",
    "inactive",
    "revoked",
    "done",
    "completed",
    "expired_reclaimed",
})


@dataclass(frozen=True)
class RelationEdge:
    """Normalized directed relation edge between two board issues."""

    from_issue: int
    to_issue: int
    kind: str
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this relation edge to a JSON-compatible dictionary."""
        return {
            "from_issue": self.from_issue,
            "to_issue": self.to_issue,
            "kind": self.kind,
            "source": self.source,
        }


@dataclass(frozen=True)
class LeaseStatusRecord:
    """Classified status record for a single issue lease entry."""

    issue: int | None
    comment_id: int | None
    owner: str
    scope: str
    status: str
    raw_status: str = ""
    expires_at: str = ""
    reclaimable: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this lease status record to a JSON-compatible dictionary."""
        return {
            "issue": self.issue,
            "comment_id": self.comment_id,
            "owner": self.owner,
            "scope": self.scope,
            "status": self.status,
            "raw_status": self.raw_status,
            "expires_at": self.expires_at,
            "reclaimable": self.reclaimable,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class IntegrityViolation:
    """Single deterministic finding emitted by the relations/lease verifier."""

    code: str
    severity: str
    message: str
    issue: int | None = None
    related_issue: int | None = None
    kind: str = ""
    comment_id: int | None = None
    scope: str = ""
    owners: tuple[str, ...] = ()
    expires_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this violation to a JSON-compatible dictionary."""
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "issue": self.issue,
            "related_issue": self.related_issue,
            "kind": self.kind,
            "comment_id": self.comment_id,
            "scope": self.scope,
            "owners": list(self.owners),
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class LeaseIntegrityResult:
    """Result of evaluating lease expiry and concurrent lease conflicts."""

    records: tuple[LeaseStatusRecord, ...]
    reclaimable_leases: tuple[LeaseStatusRecord, ...]
    concurrent_conflicts: tuple[IntegrityViolation, ...]
    violations: tuple[IntegrityViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this lease audit result to a JSON-compatible dictionary."""
        return {
            "records": [r.to_dict() for r in self.records],
            "reclaimable_leases": [r.to_dict() for r in self.reclaimable_leases],
            "reclaimable_count": len(self.reclaimable_leases),
            "concurrent_conflicts": [c.to_dict() for c in self.concurrent_conflicts],
            "concurrent_conflict_count": len(self.concurrent_conflicts),
            "violations": [v.to_dict() for v in self.violations],
            "violation_count": len(self.violations),
        }


@dataclass(frozen=True)
class RelationsLeaseIntegrityReport:
    """Top-level JSON-serializable verdict for board relations and leases."""

    ok: bool
    violations: tuple[IntegrityViolation, ...]
    reclaimable_leases: tuple[LeaseStatusRecord, ...]
    concurrent_conflicts: tuple[IntegrityViolation, ...]
    checked_issues: int
    checked_relations: int
    checked_leases: int
    timestamp_utc: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this integrity report to a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "violations": [v.to_dict() for v in self.violations],
            "violation_count": len(self.violations),
            "reclaimable_leases": [r.to_dict() for r in self.reclaimable_leases],
            "reclaimable_count": len(self.reclaimable_leases),
            "concurrent_conflicts": [c.to_dict() for c in self.concurrent_conflicts],
            "concurrent_conflict_count": len(self.concurrent_conflicts),
            "checked_issues": self.checked_issues,
            "checked_relations": self.checked_relations,
            "checked_leases": self.checked_leases,
            "timestamp_utc": self.timestamp_utc,
            "summary": self.summary,
        }


def _coerce_issue_id(raw: Any) -> int | None:
    """Coerce an issue reference (int, '#123', '123', or mapping) to a positive int."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip().lstrip("#").strip()
        if cleaned.isdigit():
            val = int(cleaned)
            return val if val > 0 else None
        return None
    if isinstance(raw, Mapping):
        for key in ("number", "issue", "issue_id", "id"):
            val = _coerce_issue_id(raw.get(key))
            if val is not None:
                return val
    return None


def _coerce_optional_int(raw: Any) -> int | None:
    """Coerce an optional integer (rejecting booleans)."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
        return int(raw.strip())
    return None


def _normalize_now(now: datetime | None) -> datetime:
    """Normalize an optional reference timestamp to timezone-aware UTC."""
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into timezone-aware UTC, or return None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _extract_texts_for_relations(issue: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Collect (source_label, text) snippets from an issue's body and comments."""
    snippets: list[tuple[str, str]] = []
    body = issue.get("body")
    if isinstance(body, str) and body:
        snippets.append(("body", body))
    comments = issue.get("comments")
    if isinstance(comments, Sequence) and not isinstance(comments, (str, bytes)):
        for comment in comments:
            if isinstance(comment, str) and comment:
                snippets.append(("comment", comment))
            elif isinstance(comment, Mapping):
                cbody = comment.get("body")
                if isinstance(cbody, str) and cbody:
                    snippets.append(("comment", cbody))
    return snippets


def _extract_explicit_edges(
    relations: Sequence[Mapping[str, Any] | RelationEdge] | None,
) -> list[RelationEdge]:
    """Normalize externally supplied relation edge records."""
    if not relations:
        return []
    edges: list[RelationEdge] = []
    for entry in relations:
        if isinstance(entry, RelationEdge):
            edges.append(entry)
            continue
        if not isinstance(entry, Mapping):
            continue
        from_issue = None
        for key in ("from_issue", "from", "source", "src", "parent"):
            from_issue = _coerce_issue_id(entry.get(key))
            if from_issue is not None:
                break
        to_issue = None
        for key in ("to_issue", "to", "target", "dst", "child"):
            to_issue = _coerce_issue_id(entry.get(key))
            if to_issue is not None:
                break
        kind = str(entry.get("kind") or "").strip().lower()
        if from_issue is None or to_issue is None or not kind:
            continue
        edges.append(
            RelationEdge(
                from_issue=from_issue,
                to_issue=to_issue,
                kind=kind,
                source=str(entry.get("source_type") or "explicit"),
            )
        )
    return edges


def _collect_parent_child_maps(
    issues: Sequence[Mapping[str, Any]],
    relations: Sequence[Mapping[str, Any] | RelationEdge] | None = None,
) -> tuple[dict[int, set[int]], dict[int, set[int]]]:
    """Extract (parent_to_children, child_to_parents) from issues and relation edges."""
    parent_to_children: dict[int, set[int]] = defaultdict(set)
    child_to_parents: dict[int, set[int]] = defaultdict(set)

    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        issue_num = _coerce_issue_id(
            issue.get("number")
            if issue.get("number") is not None
            else issue.get("issue")
            if issue.get("issue") is not None
            else issue.get("issue_id")
            if issue.get("issue_id") is not None
            else issue.get("id")
        )
        if issue_num is None:
            continue

        for pkey in ("parent", "parent_issue"):
            parent_id = _coerce_issue_id(issue.get(pkey))
            if parent_id is not None:
                child_to_parents[issue_num].add(parent_id)

        for ckey in ("sub_issues", "children"):
            raw_children = issue.get(ckey)
            if isinstance(raw_children, Sequence) and not isinstance(raw_children, (str, bytes)):
                for child_item in raw_children:
                    child_id = _coerce_issue_id(child_item)
                    if child_id is not None:
                        parent_to_children[issue_num].add(child_id)

        for _src, text in _extract_texts_for_relations(issue):
            for parsed in parse_issue_relations(text):
                if parsed.get("kind") == "portfolio_child":
                    target_id = _coerce_issue_id(parsed.get("target"))
                    if target_id is not None:
                        parent_to_children[issue_num].add(target_id)

    for edge in _extract_explicit_edges(relations):
        if edge.kind == "portfolio_child":
            parent_to_children[edge.from_issue].add(edge.to_issue)

    return parent_to_children, child_to_parents


def _collect_all_edges(
    issues: Sequence[Mapping[str, Any]],
    relations: Sequence[Mapping[str, Any] | RelationEdge] | None = None,
) -> tuple[set[int], list[RelationEdge]]:
    """Return (known_issue_ids, deduplicated_edges) from issues and explicit relations."""
    known_ids: set[int] = set()
    edges: list[RelationEdge] = []
    seen: set[tuple[int, int, str]] = set()

    def _add_edge(from_id: int, to_id: int, kind: str, source: str) -> None:
        key = (from_id, to_id, kind)
        if key not in seen:
            seen.add(key)
            edges.append(RelationEdge(from_issue=from_id, to_issue=to_id, kind=kind, source=source))

    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        issue_num = _coerce_issue_id(
            issue.get("number")
            if issue.get("number") is not None
            else issue.get("issue")
            if issue.get("issue") is not None
            else issue.get("issue_id")
            if issue.get("issue_id") is not None
            else issue.get("id")
        )
        if issue_num is None:
            continue
        known_ids.add(issue_num)

        for pkey in ("parent", "parent_issue"):
            parent_id = _coerce_issue_id(issue.get(pkey))
            if parent_id is not None:
                _add_edge(parent_id, issue_num, "portfolio_child", pkey)

        for ckey in ("sub_issues", "children"):
            raw_children = issue.get(ckey)
            if isinstance(raw_children, Sequence) and not isinstance(raw_children, (str, bytes)):
                for child_item in raw_children:
                    child_id = _coerce_issue_id(child_item)
                    if child_id is not None:
                        _add_edge(issue_num, child_id, "portfolio_child", ckey)

        for src, text in _extract_texts_for_relations(issue):
            for parsed in parse_issue_relations(text):
                kind = str(parsed.get("kind") or "").strip().lower()
                target_id = _coerce_issue_id(parsed.get("target"))
                if kind in VALID_RELATION_KINDS and target_id is not None:
                    _add_edge(issue_num, target_id, kind, src)

    for edge in _extract_explicit_edges(relations):
        if edge.kind in VALID_RELATION_KINDS:
            _add_edge(edge.from_issue, edge.to_issue, edge.kind, edge.source)

    return known_ids, edges


def verify_parent_child_symmetry(
    issues: Sequence[Mapping[str, Any]],
    relations: Sequence[Mapping[str, Any] | RelationEdge] | None = None,
) -> list[IntegrityViolation]:
    """Detect asymmetric parent/child links and multiple conflicting parents."""
    parent_to_children, child_to_parents = _collect_parent_child_maps(issues, relations=relations)
    violations: list[IntegrityViolation] = []

    all_parents_for_child: dict[int, set[int]] = defaultdict(set)
    for parent_id, children in parent_to_children.items():
        for child_id in children:
            all_parents_for_child[child_id].add(parent_id)
    for child_id, parents in child_to_parents.items():
        all_parents_for_child[child_id].update(parents)

    for child_id in sorted(all_parents_for_child):
        parents = sorted(all_parents_for_child[child_id])
        if len(parents) > 1:
            parent_list = ", ".join(f"#{pid}" for pid in parents)
            violations.append(
                IntegrityViolation(
                    code=CODE_MULTIPLE_PARENTS,
                    severity="error",
                    message=f"Issue #{child_id} has multiple conflicting parents: {parent_list}.",
                    issue=child_id,
                    related_issue=parents[0],
                    kind="portfolio_child",
                )
            )

    for parent_id in sorted(parent_to_children):
        for child_id in sorted(parent_to_children[parent_id]):
            if parent_id not in child_to_parents.get(child_id, set()):
                violations.append(
                    IntegrityViolation(
                        code=CODE_ASYMMETRIC_PARENT_CHILD,
                        severity="error",
                        message=(
                            f"Parent #{parent_id} lists child #{child_id}, "
                            f"but #{child_id} does not reference #{parent_id} as parent."
                        ),
                        issue=parent_id,
                        related_issue=child_id,
                        kind="portfolio_child",
                    )
                )

    for child_id in sorted(child_to_parents):
        for parent_id in sorted(child_to_parents[child_id]):
            if child_id not in parent_to_children.get(parent_id, set()):
                violations.append(
                    IntegrityViolation(
                        code=CODE_ASYMMETRIC_PARENT_CHILD,
                        severity="error",
                        message=(
                            f"Child #{child_id} claims parent #{parent_id}, "
                            f"but #{parent_id} does not list #{child_id} as child."
                        ),
                        issue=child_id,
                        related_issue=parent_id,
                        kind="portfolio_child",
                    )
                )

    return violations


def verify_orphan_edges(
    issues: Sequence[Mapping[str, Any]],
    relations: Sequence[Mapping[str, Any] | RelationEdge] | None = None,
) -> list[IntegrityViolation]:
    """Detect orphan relation edges (missing source/target) and self-loops."""
    known_ids, edges = _collect_all_edges(issues, relations=relations)
    violations: list[IntegrityViolation] = []

    for edge in sorted(edges, key=lambda e: (e.from_issue, e.to_issue, e.kind)):
        if edge.from_issue == edge.to_issue:
            violations.append(
                IntegrityViolation(
                    code=CODE_SELF_RELATION,
                    severity="error",
                    message=(
                        f"Self-loop relation '{edge.kind}' detected on issue #{edge.from_issue}."
                    ),
                    issue=edge.from_issue,
                    related_issue=edge.to_issue,
                    kind=edge.kind,
                )
            )
            continue

        missing_src = edge.from_issue not in known_ids
        missing_dst = edge.to_issue not in known_ids
        if missing_src or missing_dst:
            if missing_src and missing_dst:
                detail = f"both source #{edge.from_issue} and target #{edge.to_issue} are missing"
            elif missing_src:
                detail = f"source #{edge.from_issue} is missing"
            else:
                detail = f"target #{edge.to_issue} is missing"
            violations.append(
                IntegrityViolation(
                    code=CODE_ORPHAN_EDGE,
                    severity="error",
                    message=(
                        f"Orphan '{edge.kind}' edge #{edge.from_issue} -> #{edge.to_issue}: {detail}."
                    ),
                    issue=edge.from_issue,
                    related_issue=edge.to_issue,
                    kind=edge.kind,
                )
            )

    return violations


def _unpack_lease_entry(entry: Mapping[str, Any]) -> tuple[int | None, int | None, Mapping[str, Any]]:
    """Unpack either a list_issue_lease_comments() entry or a raw lease dict."""
    if "payload" in entry and isinstance(entry.get("payload"), Mapping):
        payload = entry["payload"]
        issue = _coerce_issue_id(entry.get("issue"))
        if issue is None:
            issue = _coerce_issue_id(payload.get("issue"))
        comment_id = _coerce_optional_int(entry.get("comment_id"))
        if comment_id is None:
            comment_id = _coerce_optional_int(payload.get("comment_id"))
        return issue, comment_id, payload
    issue = _coerce_issue_id(entry.get("issue"))
    comment_id = _coerce_optional_int(entry.get("comment_id"))
    return issue, comment_id, entry


def verify_lease_expiry_and_conflicts(
    leases: Sequence[Mapping[str, Any]] | None,
    *,
    now: datetime | None = None,
) -> LeaseIntegrityResult:
    """Classify lease records and detect stale/reclaimable and concurrent conflicts."""
    now_utc = _normalize_now(now)
    records: list[LeaseStatusRecord] = []
    reclaimable: list[LeaseStatusRecord] = []
    stale_or_invalid_violations: list[IntegrityViolation] = []
    conflict_violations: list[IntegrityViolation] = []

    active_records: list[LeaseStatusRecord] = []

    for entry in leases or ():
        if not isinstance(entry, Mapping):
            continue
        issue, comment_id, payload = _unpack_lease_entry(entry)
        owner = str(payload.get("owner") or payload.get("holder") or "").strip()
        scope = str(payload.get("scope") or "").strip()
        raw_status = str(payload.get("status") or "").strip()
        norm_status = raw_status.lower()
        raw_expires = payload.get("expires_at")
        expires_str = raw_expires.strip() if isinstance(raw_expires, str) else (
            "" if raw_expires is None else str(raw_expires)
        )

        if norm_status in RELEASED_LEASE_STATUSES:
            records.append(
                LeaseStatusRecord(
                    issue=issue,
                    comment_id=comment_id,
                    owner=owner,
                    scope=scope,
                    status="released",
                    raw_status=raw_status,
                    expires_at=expires_str,
                    reclaimable=False,
                    reason=f"Lease marked '{norm_status}'.",
                )
            )
            continue

        has_expires = raw_expires is not None and (
            not isinstance(raw_expires, str) or bool(raw_expires.strip())
        )
        if has_expires:
            expires_dt = _parse_iso_utc(raw_expires)
            if expires_dt is None:
                msg = (
                    f"Lease on issue #{issue or '?'} (owner={owner or '<unknown>'}) "
                    f"has invalid expires_at timestamp {raw_expires!r}."
                )
                rec = LeaseStatusRecord(
                    issue=issue,
                    comment_id=comment_id,
                    owner=owner,
                    scope=scope,
                    status="invalid_timestamp",
                    raw_status=raw_status,
                    expires_at=expires_str,
                    reclaimable=False,
                    reason=msg,
                )
                records.append(rec)
                stale_or_invalid_violations.append(
                    IntegrityViolation(
                        code=CODE_INVALID_LEASE_TIMESTAMP,
                        severity="error",
                        message=msg,
                        issue=issue,
                        comment_id=comment_id,
                        scope=scope,
                        owners=(owner,) if owner else (),
                        expires_at=expires_str,
                    )
                )
                continue

            if expires_dt <= now_utc:
                msg = (
                    f"Stale lease on issue #{issue or '?'} (owner={owner or '<unknown>'}) "
                    f"expired at {expires_dt.isoformat()} and is eligible for reclamation."
                )
                rec = LeaseStatusRecord(
                    issue=issue,
                    comment_id=comment_id,
                    owner=owner,
                    scope=scope,
                    status="expired",
                    raw_status=raw_status,
                    expires_at=expires_dt.isoformat(),
                    reclaimable=True,
                    reason=msg,
                )
                records.append(rec)
                reclaimable.append(rec)
                stale_or_invalid_violations.append(
                    IntegrityViolation(
                        code=CODE_STALE_LEASE_RECLAIMABLE,
                        severity="warning",
                        message=msg,
                        issue=issue,
                        comment_id=comment_id,
                        scope=scope,
                        owners=(owner,) if owner else (),
                        expires_at=expires_dt.isoformat(),
                    )
                )
                continue

            rec = LeaseStatusRecord(
                issue=issue,
                comment_id=comment_id,
                owner=owner,
                scope=scope,
                status="active",
                raw_status=raw_status,
                expires_at=expires_dt.isoformat(),
                reclaimable=False,
                reason="Lease is active and unexpired.",
            )
            records.append(rec)
            active_records.append(rec)
        else:
            rec = LeaseStatusRecord(
                issue=issue,
                comment_id=comment_id,
                owner=owner,
                scope=scope,
                status="active",
                raw_status=raw_status,
                expires_at="",
                reclaimable=False,
                reason="Lease is active with no expiration timestamp.",
            )
            records.append(rec)
            active_records.append(rec)

    seen_conflict_keys: set[tuple[Any, ...]] = set()
    for i in range(len(active_records)):
        a = active_records[i]
        owner_a = a.owner.lower()
        scope_a = a.scope.lower()
        for j in range(i + 1, len(active_records)):
            b = active_records[j]
            owner_b = b.owner.lower()
            scope_b = b.scope.lower()
            if owner_a and owner_b and owner_a == owner_b:
                continue

            same_issue = a.issue is not None and b.issue is not None and a.issue == b.issue
            same_scope = bool(scope_a) and scope_a == scope_b
            if not (same_issue or same_scope):
                continue

            owners = tuple(sorted({o for o in (a.owner, b.owner) if o}))
            conflict_issue = a.issue if same_issue else (a.issue or b.issue)
            conflict_scope = a.scope if same_scope else (a.scope or b.scope)
            dedupe_key = (
                "issue" if same_issue else "scope",
                conflict_issue if same_issue else conflict_scope.lower(),
                owners,
            )
            if dedupe_key in seen_conflict_keys:
                continue
            seen_conflict_keys.add(dedupe_key)

            if same_issue and same_scope:
                target_desc = f"issue #{a.issue} and scope '{a.scope}'"
            elif same_issue:
                target_desc = f"issue #{a.issue}"
            else:
                target_desc = f"scope '{a.scope}'"
            owner_desc = ", ".join(owners) if owners else "<unknown>"
            conflict_violations.append(
                IntegrityViolation(
                    code=CODE_CONCURRENT_LEASE_CONFLICT,
                    severity="error",
                    message=(
                        f"Concurrent active lease conflict on {target_desc} "
                        f"between owners: {owner_desc}."
                    ),
                    issue=conflict_issue,
                    comment_id=a.comment_id if a.comment_id is not None else b.comment_id,
                    scope=conflict_scope,
                    owners=owners,
                )
            )

    all_violations = tuple(stale_or_invalid_violations + conflict_violations)
    return LeaseIntegrityResult(
        records=tuple(records),
        reclaimable_leases=tuple(reclaimable),
        concurrent_conflicts=tuple(conflict_violations),
        violations=all_violations,
    )


def verify_relations_and_leases_integrity(
    issues: Sequence[Mapping[str, Any]],
    *,
    relations: Sequence[Mapping[str, Any] | RelationEdge] | None = None,
    leases: Sequence[Mapping[str, Any]] | None = None,
    now: datetime | None = None,
) -> RelationsLeaseIntegrityReport:
    """Run parent/child symmetry, orphan edge, and lease-expiry/conflict checks."""
    now_utc = _normalize_now(now)
    _, edges = _collect_all_edges(issues, relations=relations)
    symmetry_violations = verify_parent_child_symmetry(issues, relations=relations)
    orphan_violations = verify_orphan_edges(issues, relations=relations)
    lease_result = verify_lease_expiry_and_conflicts(leases, now=now_utc)

    all_violations = tuple(
        symmetry_violations + orphan_violations + list(lease_result.violations)
    )
    ok = len(all_violations) == 0
    checked_issues = len([i for i in issues if isinstance(i, Mapping)])
    checked_relations = len(edges)
    checked_leases = len(lease_result.records)

    if ok:
        summary = (
            f"OK: {checked_issues} issues, {checked_relations} relations, "
            f"{checked_leases} leases verified with 0 violations."
        )
    else:
        summary = (
            f"FAILED: {len(all_violations)} violation(s) "
            f"({len(lease_result.reclaimable_leases)} reclaimable, "
            f"{len(lease_result.concurrent_conflicts)} concurrent conflict(s)) "
            f"across {checked_issues} issues, {checked_relations} relations, "
            f"{checked_leases} leases."
        )

    return RelationsLeaseIntegrityReport(
        ok=ok,
        violations=all_violations,
        reclaimable_leases=lease_result.reclaimable_leases,
        concurrent_conflicts=lease_result.concurrent_conflicts,
        checked_issues=checked_issues,
        checked_relations=checked_relations,
        checked_leases=checked_leases,
        timestamp_utc=now_utc.isoformat(),
        summary=summary,
    )
