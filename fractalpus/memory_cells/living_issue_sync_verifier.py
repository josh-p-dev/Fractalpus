"""Live multi-repo living-issue memory sync verifier (FW-1 #9039).

Verifies synchronization invariants across one or more repositories for
living GitHub issues:
- Closed issues must carry a valid hex commit ``pr_sha`` (length >= 7).
- Closed issues must carry a non-empty ``decision_log``.
- Cross-repo ``parent_issue_id``, ``child_issue_ids``, and ``linked_issue_ids``
  must resolve to known records in the checked set (no broken links).
- A closed child must not point to a still-open parent (stale open parent).
- A closed parent must not have a still-open child.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.memory_cells.supersession_tombstone_reconciler import (
    MemorySupersessionNode,
    TombstoneReconciliationReceipt,
    reconcile_memory_supersessions,
)

SCHEMA_VERSION: str = "fw1.living_issue_sync_verifier.v1"
CLOSED_STATES: frozenset[str] = frozenset({"closed", "done", "merged", "resolved"})

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _normalize_id(raw: Any) -> str:
    return str(raw or "").strip()


def _normalize_id_tuple(values: Any) -> tuple[str, ...]:
    if not values:
        return ()
    if isinstance(values, (str, bytes)):
        items = [str(values)]
    elif isinstance(values, Collection):
        items = [str(item) for item in values]
    else:
        return ()
    cleaned = {_normalize_id(item) for item in items if _normalize_id(item)}
    return tuple(sorted(cleaned))


def _normalize_decision_log(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, (str, bytes)):
        stripped = str(value).strip()
        return (stripped,) if stripped else ()
    if isinstance(value, Collection):
        entries = [str(item).strip() for item in value if str(item).strip()]
        return tuple(entries)
    return ()


def _is_valid_pr_sha(raw: str) -> bool:
    cleaned = raw.strip()
    if not cleaned:
        return False
    return bool(_HEX_SHA_RE.match(cleaned))


@dataclass(frozen=True)
class LivingIssueSyncRecord:
    """Normalized sync state for a single living issue."""

    repo: str
    issue_number: int
    state: str = "open"
    pr_sha: str = ""
    decision_log: str | tuple[str, ...] = ()
    parent_issue_id: str = ""
    child_issue_ids: tuple[str, ...] = ()
    linked_issue_ids: tuple[str, ...] = ()
    title: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "repo", str(self.repo or "").strip())
        object.__setattr__(self, "issue_number", int(self.issue_number))
        object.__setattr__(self, "state", str(self.state or "open").strip() or "open")
        object.__setattr__(self, "pr_sha", str(self.pr_sha or "").strip())
        object.__setattr__(self, "decision_log", _normalize_decision_log(self.decision_log))
        object.__setattr__(self, "parent_issue_id", _normalize_id(self.parent_issue_id))
        object.__setattr__(self, "child_issue_ids", _normalize_id_tuple(self.child_issue_ids))
        object.__setattr__(self, "linked_issue_ids", _normalize_id_tuple(self.linked_issue_ids))
        object.__setattr__(self, "title", str(self.title or ""))

    @property
    def issue_id(self) -> str:
        if self.repo:
            return f"{self.repo}#{self.issue_number}"
        return f"#{self.issue_number}"

    @property
    def is_closed(self) -> bool:
        return self.state.strip().lower() in CLOSED_STATES

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "issue_number": self.issue_number,
            "state": self.state,
            "pr_sha": self.pr_sha,
            "decision_log": list(self.decision_log),
            "parent_issue_id": self.parent_issue_id,
            "child_issue_ids": list(self.child_issue_ids),
            "linked_issue_ids": list(self.linked_issue_ids),
            "title": self.title,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LivingIssueSyncRecord:
        raw_state = data.get("state")
        if raw_state is None or str(raw_state).strip() == "":
            raw_state = data.get("status", "open")
        return cls(
            repo=str(data.get("repo", "") or ""),
            issue_number=int(data.get("issue_number", data.get("number", 0)) or 0),
            state=str(raw_state or "open"),
            pr_sha=str(data.get("pr_sha", "") or ""),
            decision_log=_normalize_decision_log(data.get("decision_log")),
            parent_issue_id=str(data.get("parent_issue_id", "") or ""),
            child_issue_ids=_normalize_id_tuple(data.get("child_issue_ids")),
            linked_issue_ids=_normalize_id_tuple(data.get("linked_issue_ids")),
            title=str(data.get("title", "") or ""),
        )


@dataclass(frozen=True)
class MultiRepoSyncReport:
    """Result of verifying multi-repo living-issue memory synchronization."""

    synced: bool
    checked_count: int
    desynced_issue_ids: tuple[str, ...] = ()
    missing_pr_sha_ids: tuple[str, ...] = ()
    missing_decision_log_ids: tuple[str, ...] = ()
    broken_link_ids: tuple[str, ...] = ()
    stale_open_parent_ids: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    repos_checked: tuple[str, ...] = ()
    checked_at_utc: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "synced": self.synced,
            "checked_count": self.checked_count,
            "desynced_issue_ids": list(self.desynced_issue_ids),
            "missing_pr_sha_ids": list(self.missing_pr_sha_ids),
            "missing_decision_log_ids": list(self.missing_decision_log_ids),
            "broken_link_ids": list(self.broken_link_ids),
            "stale_open_parent_ids": list(self.stale_open_parent_ids),
            "reasons": list(self.reasons),
            "repos_checked": list(self.repos_checked),
            "checked_at_utc": self.checked_at_utc,
            "schema_version": self.schema_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> MultiRepoSyncReport:
        return cls(
            synced=bool(data.get("synced", False)),
            checked_count=int(data.get("checked_count", 0) or 0),
            desynced_issue_ids=_normalize_id_tuple(data.get("desynced_issue_ids")),
            missing_pr_sha_ids=_normalize_id_tuple(data.get("missing_pr_sha_ids")),
            missing_decision_log_ids=_normalize_id_tuple(data.get("missing_decision_log_ids")),
            broken_link_ids=_normalize_id_tuple(data.get("broken_link_ids")),
            stale_open_parent_ids=_normalize_id_tuple(data.get("stale_open_parent_ids")),
            reasons=tuple(str(r) for r in data.get("reasons", ()) if str(r).strip()),
            repos_checked=_normalize_id_tuple(data.get("repos_checked")),
            checked_at_utc=str(data.get("checked_at_utc", "") or ""),
            schema_version=str(data.get("schema_version", SCHEMA_VERSION) or SCHEMA_VERSION),
        )


def verify_living_issue_supersessions(
    nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
) -> TombstoneReconciliationReceipt:
    """Reconcile living-issue supersession chains and tombstones."""
    return reconcile_memory_supersessions(nodes, now_utc=now_utc)


def verify_living_issue_memory_sync(
    records: Sequence[LivingIssueSyncRecord | Mapping[str, Any]],
    *,
    now_utc: datetime | None = None,
    supersession_nodes: Sequence[MemorySupersessionNode | Mapping[str, Any]] | None = None,
) -> MultiRepoSyncReport:
    """Verify closed-issue PR SHA, decision log, and cross-repo link consistency.

    Fail-closed: returns ``synced=False`` with deterministic sorted,
    deduplicated issue IDs and reason diagnostics whenever any check fails.
    """
    effective_now = now_utc or datetime.now(timezone.utc)
    checked_at_utc = effective_now.isoformat()
    normalized: list[LivingIssueSyncRecord] = [
        item if isinstance(item, LivingIssueSyncRecord) else LivingIssueSyncRecord.from_dict(item)
        for item in records
    ]
    reasons: list[str] = []
    supersession_ok = True
    if supersession_nodes is not None:
        ss_receipt = reconcile_memory_supersessions(supersession_nodes, now_utc=effective_now)
        if not ss_receipt.reconciled:
            supersession_ok = False
            reasons.extend(f"supersession: {err}" for err in ss_receipt.errors)

    if not normalized:
        return MultiRepoSyncReport(
            synced=supersession_ok,
            checked_count=0,
            reasons=tuple(sorted(reasons)),
            checked_at_utc=checked_at_utc,
            schema_version=SCHEMA_VERSION,
        )

    index: dict[str, LivingIssueSyncRecord] = {rec.issue_id: rec for rec in normalized}
    repos_checked = tuple(sorted({rec.repo for rec in normalized if rec.repo}))

    desynced: set[str] = set()
    missing_pr_sha: set[str] = set()
    missing_decision_log: set[str] = set()
    broken_links: set[str] = set()
    stale_open_parents: set[str] = set()

    for rec in normalized:
        iid = rec.issue_id

        if rec.is_closed:
            if not _is_valid_pr_sha(rec.pr_sha):
                missing_pr_sha.add(iid)
                desynced.add(iid)
                reasons.append(f"{iid}: closed issue missing or invalid pr_sha ({rec.pr_sha!r})")
            if not rec.decision_log:
                missing_decision_log.add(iid)
                desynced.add(iid)
                reasons.append(f"{iid}: closed issue missing or empty decision_log")

        if rec.parent_issue_id:
            parent = index.get(rec.parent_issue_id)
            if parent is None:
                broken_links.add(iid)
                desynced.add(iid)
                reasons.append(f"{iid}: broken parent_issue_id link -> {rec.parent_issue_id}")
            elif rec.is_closed and not parent.is_closed:
                stale_open_parents.add(iid)
                desynced.add(iid)
                reasons.append(
                    f"{iid}: closed child references open parent {parent.issue_id}"
                )

        for child_id in rec.child_issue_ids:
            child = index.get(child_id)
            if child is None:
                broken_links.add(iid)
                desynced.add(iid)
                reasons.append(f"{iid}: broken child_issue_id link -> {child_id}")
            elif rec.is_closed and not child.is_closed:
                desynced.add(iid)
                reasons.append(
                    f"{iid}: closed parent references open child {child.issue_id}"
                )

        for linked_id in rec.linked_issue_ids:
            if linked_id not in index:
                broken_links.add(iid)
                desynced.add(iid)
                reasons.append(f"{iid}: broken linked_issue_id link -> {linked_id}")

    synced = (not desynced) and supersession_ok
    return MultiRepoSyncReport(
        synced=synced,
        checked_count=len(normalized),
        desynced_issue_ids=tuple(sorted(desynced)),
        missing_pr_sha_ids=tuple(sorted(missing_pr_sha)),
        missing_decision_log_ids=tuple(sorted(missing_decision_log)),
        broken_link_ids=tuple(sorted(broken_links)),
        stale_open_parent_ids=tuple(sorted(stale_open_parents)),
        reasons=tuple(sorted(reasons)),
        repos_checked=repos_checked,
        checked_at_utc=checked_at_utc,
        schema_version=SCHEMA_VERSION,
    )


__all__ = [
    "CLOSED_STATES",
    "SCHEMA_VERSION",
    "LivingIssueSyncRecord",
    "MemorySupersessionNode",
    "MultiRepoSyncReport",
    "TombstoneReconciliationReceipt",
    "verify_living_issue_memory_sync",
    "verify_living_issue_supersessions",
]
