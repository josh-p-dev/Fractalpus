"""Cross-wave Epic/Sub-Issue roadmap drift and stale-claim reconciliation verifier.

Pure Python 3.10+ stdlib module that matches ``status:in-progress`` issues
against open/merged PRs and active shift leases to detect:

- ``active_ok``: leased issue with an active/open PR
- ``ready_to_close``: issue with a merged PR
- ``stale_reclaim``: unleased or expired-lease ``in-progress`` issue with no active PR
- ``duplicate_ownership``: multiple active owners claiming the same issue
- ``orphaned_claim``: active lease referencing a closed or missing issue
"""
from __future__ import annotations

import datetime as _dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.board_cells.drift_helpers import (
    _label_names,
    _parse_iso_dt,
    _parse_positive_int,
    _pr_closing_refs,
    _pr_mentions_issue,
)

VALID_CLASSIFICATIONS: frozenset[str] = frozenset({
    "active_ok",
    "ready_to_close",
    "stale_reclaim",
    "orphaned_claim",
    "duplicate_ownership",
})

_HEALTHY_CLASSIFICATIONS: frozenset[str] = frozenset({"active_ok"})


@dataclass
class RoadmapClaimRecord:
    """Single reconciled claim record for an issue or orphaned lease."""

    issue_number: int
    classification: str
    owners: list[str] = field(default_factory=list)
    pr_numbers: list[int] = field(default_factory=list)
    reason: str = ""
    recommended_action: str = ""

    def __post_init__(self) -> None:
        if self.classification not in VALID_CLASSIFICATIONS:
            raise ValueError(
                f"Invalid classification {self.classification!r}; "
                f"expected one of {sorted(VALID_CLASSIFICATIONS)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_number": int(self.issue_number),
            "classification": self.classification,
            "owners": list(self.owners),
            "pr_numbers": [int(n) for n in self.pr_numbers],
            "reason": self.reason,
            "recommended_action": self.recommended_action,
        }


@dataclass
class ClaimReconciliationReport:
    """Aggregate reconciliation report across issues, PRs, and shift leases."""

    ok: bool
    records: list[RoadmapClaimRecord]
    active_ok_ids: list[int]
    ready_to_close_ids: list[int]
    stale_reclaim_ids: list[int]
    orphaned_claim_ids: list[int]
    duplicate_ownership_ids: list[int]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "records": [r.to_dict() for r in self.records],
            "active_ok_ids": [int(n) for n in self.active_ok_ids],
            "ready_to_close_ids": [int(n) for n in self.ready_to_close_ids],
            "stale_reclaim_ids": [int(n) for n in self.stale_reclaim_ids],
            "orphaned_claim_ids": [int(n) for n in self.orphaned_claim_ids],
            "duplicate_ownership_ids": [int(n) for n in self.duplicate_ownership_ids],
            "generated_at": self.generated_at,
        }


def _extract_lease_issue_number(lease: Mapping[str, Any]) -> int | None:
    for key in ("issue_number", "ticket_issue", "issue"):
        val = _parse_positive_int(lease.get(key))
        if val is not None:
            return val
    return None


def _extract_lease_owner(lease: Mapping[str, Any]) -> str:
    for key in ("owner", "slot", "conversation_id", "agent_id", "holder"):
        raw = str(lease.get(key) or "").strip()
        if raw:
            return raw
    return ""


def _is_lease_active(lease: Mapping[str, Any], ref_now: _dt.datetime) -> bool:
    if lease.get("is_terminal") or lease.get("released") or lease.get("expired"):
        return False
    status = str(lease.get("status") or "").strip().lower()
    if status in {"released", "expired", "retired", "completed", "closed", "done", "cancelled"}:
        return False
    expires_raw = lease.get("expires_at") or lease.get("lease_expires_at") or lease.get("expires_utc")
    if expires_raw is not None:
        expires_dt = _parse_iso_dt(expires_raw)
        if expires_dt is not None and expires_dt <= ref_now:
            return False
    return True


def _is_pr_merged(pr: Mapping[str, Any]) -> bool:
    state = str(pr.get("state") or "").strip().upper()
    if state == "MERGED":
        return True
    return bool(pr.get("merged") or pr.get("mergedAt") or pr.get("merged_at"))


def _is_pr_open(pr: Mapping[str, Any]) -> bool:
    if _is_pr_merged(pr):
        return False
    state = str(pr.get("state") or "OPEN").strip().upper()
    return state == "OPEN"


def reconcile_roadmap_claims(
    issues: Sequence[Mapping[str, Any]],
    *,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
    merged_prs: Sequence[Mapping[str, Any]] | None = None,
    leases: Sequence[Mapping[str, Any]] | None = None,
    stale_hours: float = 24.0,
    now: _dt.datetime | str | None = None,
) -> ClaimReconciliationReport:
    """Reconcile ``status:in-progress`` issues against PRs and active shift leases."""
    if stale_hours < 0:
        raise ValueError(f"stale_hours must be >= 0, got {stale_hours!r}")

    if isinstance(now, _dt.datetime):
        ref_now = now if now.tzinfo is not None else now.replace(tzinfo=_dt.timezone.utc)
    else:
        ref_now = _parse_iso_dt(now) or _dt.datetime.now(_dt.timezone.utc)
    generated_at = ref_now.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    issue_by_num: dict[int, Mapping[str, Any]] = {}
    state_by_num: dict[int, str] = {}
    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        issue_by_num[num] = issue
        state_by_num[num] = str(issue.get("state") or "OPEN").strip().upper()

    open_pr_list: list[dict[str, Any]] = []
    merged_pr_list: list[dict[str, Any]] = []
    for pr in open_prs or ():
        if not isinstance(pr, Mapping):
            continue
        pr_dict = dict(pr)
        if _is_pr_merged(pr_dict):
            merged_pr_list.append(pr_dict)
        elif _is_pr_open(pr_dict):
            open_pr_list.append(pr_dict)
    for pr in merged_prs or ():
        if not isinstance(pr, Mapping):
            continue
        merged_pr_list.append(dict(pr))

    open_prs_by_issue: dict[int, set[int]] = {}
    for pr in open_pr_list:
        pr_num = _parse_positive_int(pr.get("number"))
        if pr_num is None:
            continue
        for ref_num in _pr_closing_refs(pr):
            open_prs_by_issue.setdefault(ref_num, set()).add(pr_num)

    merged_prs_by_issue: dict[int, set[int]] = {}
    for pr in merged_pr_list:
        pr_num = _parse_positive_int(pr.get("number"))
        if pr_num is None:
            continue
        for ref_num in _pr_closing_refs(pr):
            merged_prs_by_issue.setdefault(ref_num, set()).add(pr_num)

    active_owners_by_issue: dict[int, set[str]] = {}
    expired_owners_by_issue: dict[int, set[str]] = {}
    for lease in leases or ():
        if not isinstance(lease, Mapping):
            continue
        issue_num = _extract_lease_issue_number(lease)
        if issue_num is None:
            continue
        owner = _extract_lease_owner(lease)
        if _is_lease_active(lease, ref_now):
            bucket = active_owners_by_issue.setdefault(issue_num, set())
            if owner:
                bucket.add(owner)
        else:
            bucket = expired_owners_by_issue.setdefault(issue_num, set())
            if owner:
                bucket.add(owner)

    records: list[RoadmapClaimRecord] = []
    handled_issues: set[int] = set()

    # 1. Check active leases pointing to missing or closed issues (orphaned_claim).
    for issue_num in sorted(active_owners_by_issue):
        state = state_by_num.get(issue_num)
        if state is None or state == "CLOSED":
            owners = sorted(active_owners_by_issue[issue_num])
            missing_or_closed = "missing" if state is None else "closed"
            records.append(
                RoadmapClaimRecord(
                    issue_number=issue_num,
                    classification="orphaned_claim",
                    owners=owners,
                    pr_numbers=sorted(merged_prs_by_issue.get(issue_num, set())),
                    reason=f"Active lease references {missing_or_closed} issue #{issue_num}.",
                    recommended_action=f"Release orphaned lease(s) for issue #{issue_num}.",
                )
            )
            handled_issues.add(issue_num)

    # 2. Check open issues (prioritizing status:in-progress or issues with PR/lease activity).
    for issue_num in sorted(issue_by_num):
        if issue_num in handled_issues:
            continue
        issue = issue_by_num[issue_num]
        if state_by_num.get(issue_num) != "OPEN":
            continue
        lower_labels = {lb.lower() for lb in _label_names(dict(issue))}
        in_progress = "status:in-progress" in lower_labels

        active_owners = sorted(active_owners_by_issue.get(issue_num, set()))
        expired_owners = sorted(expired_owners_by_issue.get(issue_num, set()))

        open_pr_nums = set(open_prs_by_issue.get(issue_num, set()))
        for pr in open_pr_list:
            pr_num = _parse_positive_int(pr.get("number"))
            if pr_num is not None and _pr_mentions_issue(pr, issue_num):
                open_pr_nums.add(pr_num)

        merged_pr_nums = set(merged_prs_by_issue.get(issue_num, set()))
        for pr in merged_pr_list:
            pr_num = _parse_positive_int(pr.get("number"))
            if pr_num is not None and _pr_mentions_issue(pr, issue_num):
                merged_pr_nums.add(pr_num)

        if not (in_progress or active_owners or merged_pr_nums):
            continue

        # Multiple active owners claiming the same issue.
        if len(active_owners) > 1:
            records.append(
                RoadmapClaimRecord(
                    issue_number=issue_num,
                    classification="duplicate_ownership",
                    owners=active_owners,
                    pr_numbers=sorted(open_pr_nums | merged_pr_nums),
                    reason=(
                        f"Multiple active owners ({', '.join(active_owners)}) "
                        f"claim issue #{issue_num}."
                    ),
                    recommended_action=(
                        f"Deduplicate active leases for issue #{issue_num} to a single owner."
                    ),
                )
            )
            continue

        # Merged PR on an open issue -> ready_to_close.
        if merged_pr_nums:
            sorted_merged = sorted(merged_pr_nums)
            pr_str = ", ".join(f"#{n}" for n in sorted_merged)
            records.append(
                RoadmapClaimRecord(
                    issue_number=issue_num,
                    classification="ready_to_close",
                    owners=active_owners or expired_owners,
                    pr_numbers=sorted_merged,
                    reason=f"Issue #{issue_num} has merged PR(s) {pr_str} but remains open.",
                    recommended_action=f"Close issue #{issue_num} with receipt for {pr_str}.",
                )
            )
            continue

        # Leased issue with an active/open PR -> active_ok.
        if active_owners and open_pr_nums:
            sorted_open = sorted(open_pr_nums)
            pr_str = ", ".join(f"#{n}" for n in sorted_open)
            records.append(
                RoadmapClaimRecord(
                    issue_number=issue_num,
                    classification="active_ok",
                    owners=active_owners,
                    pr_numbers=sorted_open,
                    reason=(
                        f"Issue #{issue_num} is actively leased by {active_owners[0]} "
                        f"with open PR(s) {pr_str}."
                    ),
                    recommended_action="Continue normal review/merge flow.",
                )
            )
            continue

        # Unleased or expired-lease stale in-progress issue with no active PR -> stale_reclaim.
        if in_progress and not open_pr_nums:
            ts = _parse_iso_dt(issue.get("updatedAt")) or _parse_iso_dt(issue.get("createdAt"))
            age_hours = (ref_now - ts).total_seconds() / 3600.0 if ts is not None else None
            has_no_active_lease = len(active_owners) == 0
            is_stale_age = age_hours is None or age_hours >= stale_hours
            if has_no_active_lease and (expired_owners or is_stale_age):
                if expired_owners:
                    reason = (
                        f"Issue #{issue_num} is status:in-progress with expired lease(s) "
                        f"({', '.join(expired_owners)}) and no active PR."
                    )
                else:
                    age_note = f"{age_hours:.1f}h" if age_hours is not None else "unknown age"
                    reason = (
                        f"Issue #{issue_num} is status:in-progress with no active lease "
                        f"and no open PR ({age_note})."
                    )
                records.append(
                    RoadmapClaimRecord(
                        issue_number=issue_num,
                        classification="stale_reclaim",
                        owners=expired_owners,
                        pr_numbers=[],
                        reason=reason,
                        recommended_action=(
                            f"Reclaim issue #{issue_num} back to status:ready."
                        ),
                    )
                )

    records.sort(key=lambda r: (r.classification, r.issue_number))

    active_ok_ids = sorted(r.issue_number for r in records if r.classification == "active_ok")
    ready_to_close_ids = sorted(
        r.issue_number for r in records if r.classification == "ready_to_close"
    )
    stale_reclaim_ids = sorted(
        r.issue_number for r in records if r.classification == "stale_reclaim"
    )
    orphaned_claim_ids = sorted(
        r.issue_number for r in records if r.classification == "orphaned_claim"
    )
    duplicate_ownership_ids = sorted(
        r.issue_number for r in records if r.classification == "duplicate_ownership"
    )

    ok = all(r.classification in _HEALTHY_CLASSIFICATIONS for r in records)
    return ClaimReconciliationReport(
        ok=ok,
        records=records,
        active_ok_ids=active_ok_ids,
        ready_to_close_ids=ready_to_close_ids,
        stale_reclaim_ids=stale_reclaim_ids,
        orphaned_claim_ids=orphaned_claim_ids,
        duplicate_ownership_ids=duplicate_ownership_ids,
        generated_at=generated_at,
    )
