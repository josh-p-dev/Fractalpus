"""Tests for cross-wave roadmap claim reconciliation (HB-3)."""
from __future__ import annotations

import datetime as _dt

import pytest

from fractalpus.board_cells.drift_analysis import reconcile_board_roadmap_claims
from fractalpus.board_cells.roadmap_claim_reconciler import (
    ClaimReconciliationReport,
    RoadmapClaimRecord,
    reconcile_roadmap_claims,
)

NOW = _dt.datetime(2027, 1, 1, 12, 0, 0, tzinfo=_dt.timezone.utc)
FUTURE_EXPIRY = "2027-01-02T12:00:00Z"
PAST_EXPIRY = "2026-12-31T00:00:00Z"
STALE_TS = "2026-12-30T00:00:00Z"
FRESH_TS = "2027-01-01T11:30:00Z"


def _issue(
    number: int,
    *,
    state: str = "OPEN",
    labels: list[str] | None = None,
    updated_at: str = STALE_TS,
    title: str = "",
) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "title": title or f"Issue #{number}",
        "labels": [{"name": lb} for lb in (labels or [])],
        "updatedAt": updated_at,
    }


def _pr(
    number: int,
    *,
    state: str = "OPEN",
    body: str = "",
    title: str = "",
) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "title": title or f"PR #{number}",
        "body": body,
    }


def test_active_ok_leased_issue_with_open_pr() -> None:
    issues = [_issue(101, labels=["status:in-progress"], updated_at=FRESH_TS)]
    open_prs = [_pr(201, state="OPEN", body="Closes #101")]
    leases = [{"issue_number": 101, "owner": "agent-alpha", "expires_at": FUTURE_EXPIRY}]

    report = reconcile_roadmap_claims(
        issues,
        open_prs=open_prs,
        leases=leases,
        now=NOW,
    )

    assert isinstance(report, ClaimReconciliationReport)
    assert report.ok is True
    assert report.active_ok_ids == [101]
    assert report.ready_to_close_ids == []
    assert report.stale_reclaim_ids == []
    assert report.orphaned_claim_ids == []
    assert report.duplicate_ownership_ids == []
    assert len(report.records) == 1
    rec = report.records[0]
    assert rec.classification == "active_ok"
    assert rec.owners == ["agent-alpha"]
    assert rec.pr_numbers == [201]


def test_ready_to_close_issue_with_merged_pr() -> None:
    issues = [_issue(102, labels=["status:in-progress"], updated_at=FRESH_TS)]
    merged_prs = [_pr(202, state="MERGED", body="Fixes #102")]
    leases = [{"issue_number": 102, "owner": "agent-beta", "expires_at": FUTURE_EXPIRY}]

    report = reconcile_roadmap_claims(
        issues,
        merged_prs=merged_prs,
        leases=leases,
        now=NOW,
    )

    assert report.ok is False
    assert report.ready_to_close_ids == [102]
    assert report.active_ok_ids == []
    rec = report.records[0]
    assert rec.classification == "ready_to_close"
    assert rec.issue_number == 102
    assert rec.pr_numbers == [202]
    assert rec.owners == ["agent-beta"]


def test_stale_reclaim_unleased_and_expired_lease() -> None:
    issues = [
        _issue(103, labels=["status:in-progress"], updated_at=STALE_TS),
        _issue(104, labels=["status:in-progress"], updated_at=FRESH_TS),
        _issue(105, labels=["status:in-progress"], updated_at=FRESH_TS),
    ]
    leases = [
        {"issue_number": 104, "owner": "agent-old", "expires_at": PAST_EXPIRY},
    ]

    report = reconcile_roadmap_claims(
        issues,
        leases=leases,
        stale_hours=24.0,
        now=NOW,
    )

    assert report.ok is False
    assert report.stale_reclaim_ids == [103, 104]
    by_id = {r.issue_number: r for r in report.records}
    assert 105 not in by_id
    assert by_id[103].classification == "stale_reclaim"
    assert by_id[103].owners == []
    assert by_id[104].classification == "stale_reclaim"
    assert by_id[104].owners == ["agent-old"]


def test_duplicate_ownership_multiple_active_owners() -> None:
    issues = [_issue(106, labels=["status:in-progress"], updated_at=FRESH_TS)]
    open_prs = [_pr(206, state="OPEN", body="Closes #106")]
    leases = [
        {"issue_number": 106, "owner": "agent-one", "expires_at": FUTURE_EXPIRY},
        {"issue_number": 106, "owner": "agent-two", "expires_at": FUTURE_EXPIRY},
    ]

    report = reconcile_roadmap_claims(
        issues,
        open_prs=open_prs,
        leases=leases,
        now=NOW,
    )

    assert report.ok is False
    assert report.duplicate_ownership_ids == [106]
    rec = report.records[0]
    assert rec.classification == "duplicate_ownership"
    assert rec.owners == ["agent-one", "agent-two"]
    assert rec.pr_numbers == [206]


def test_orphaned_claim_closed_and_missing_issue() -> None:
    issues = [_issue(107, state="CLOSED", labels=["status:done"])]
    leases = [
        {"issue_number": 107, "owner": "agent-closed", "expires_at": FUTURE_EXPIRY},
        {"issue_number": 999, "owner": "agent-missing", "expires_at": FUTURE_EXPIRY},
    ]

    report = reconcile_roadmap_claims(
        issues,
        leases=leases,
        now=NOW,
    )

    assert report.ok is False
    assert report.orphaned_claim_ids == [107, 999]
    by_id = {r.issue_number: r for r in report.records}
    assert by_id[107].classification == "orphaned_claim"
    assert "closed" in by_id[107].reason
    assert by_id[999].classification == "orphaned_claim"
    assert "missing" in by_id[999].reason


def test_drift_analysis_wrapper_reconcile_board_roadmap_claims() -> None:
    issues = [
        _issue(301, labels=["status:in-progress"], updated_at=FRESH_TS),
        _issue(302, labels=["status:in-progress"], updated_at=STALE_TS),
    ]
    open_prs = [_pr(401, state="OPEN", body="Closes #301")]
    leases = [{"issue_number": 301, "owner": "agent-wrap", "expires_at": FUTURE_EXPIRY}]

    payload = reconcile_board_roadmap_claims(
        issues,
        open_prs=open_prs,
        leases=leases,
        now=NOW,
    )

    assert isinstance(payload, dict)
    assert payload["ok"] is False
    assert payload["active_ok_ids"] == [301]
    assert payload["stale_reclaim_ids"] == [302]
    assert payload["generated_at"] == "2027-01-01T12:00:00Z"


def test_validation_errors() -> None:
    with pytest.raises(ValueError, match="Invalid classification"):
        RoadmapClaimRecord(issue_number=1, classification="unknown_state")

    with pytest.raises(ValueError, match="stale_hours must be >= 0"):
        reconcile_roadmap_claims([], stale_hours=-1.0, now=NOW)
