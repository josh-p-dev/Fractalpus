"""Tests for FW-1 #9039 Live Multi-Repo Living-Issue Memory Sync Verifier."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from fractalpus.memory_cells.living_issue_sync_verifier import (
    SCHEMA_VERSION,
    LivingIssueSyncRecord,
    MultiRepoSyncReport,
    verify_living_issue_memory_sync,
)
from fractalpus.memory_cells.spec_code_drift_detector import (
    LivingIssueSyncRecord as ReexportedRecord,
)
from fractalpus.memory_cells.spec_code_drift_detector import (
    MultiRepoSyncReport as ReexportedReport,
)
from fractalpus.memory_cells.spec_code_drift_detector import (
    verify_living_issue_memory_sync as reexported_verify,
)
from fractalpus.memory_cells.spec_code_drift_detector import (
    verify_spec_and_memory_sync,
)

FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_empty_records_returns_synced_report() -> None:
    report = verify_living_issue_memory_sync([], now_utc=FIXED_NOW)
    assert report.synced is True
    assert report.checked_count == 0
    assert report.desynced_issue_ids == ()
    assert report.repos_checked == ()
    assert report.checked_at_utc == FIXED_NOW.isoformat()
    assert report.schema_version == SCHEMA_VERSION


def test_synchronized_multi_repo_closed_issues() -> None:
    records = [
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=100,
            state="closed",
            pr_sha="abc1234",
            decision_log=("Approved cross-repo epic closeout",),
            child_issue_ids=("org/beta#200",),
            title="Epic Alpha",
        ),
        LivingIssueSyncRecord(
            repo="org/beta",
            issue_number=200,
            state="closed",
            pr_sha="def5678901",
            decision_log="Shipped verifier cell",
            parent_issue_id="org/alpha#100",
            linked_issue_ids=("org/alpha#100",),
            title="Sub-issue Beta",
        ),
    ]

    report = verify_living_issue_memory_sync(records, now_utc=FIXED_NOW)

    assert report.synced is True
    assert report.checked_count == 2
    assert report.desynced_issue_ids == ()
    assert report.missing_pr_sha_ids == ()
    assert report.missing_decision_log_ids == ()
    assert report.broken_link_ids == ()
    assert report.stale_open_parent_ids == ()
    assert report.reasons == ()
    assert report.repos_checked == ("org/alpha", "org/beta")


@pytest.mark.parametrize("bad_sha", ["", "   ", "TBD", "abc12", "not-a-hex-sha"])
def test_closed_issue_missing_or_invalid_pr_sha_fails_closed(bad_sha: str) -> None:
    records = [
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=101,
            state="closed",
            pr_sha=bad_sha,
            decision_log="Done",
        )
    ]

    report = verify_living_issue_memory_sync(records, now_utc=FIXED_NOW)

    assert report.synced is False
    assert report.desynced_issue_ids == ("org/alpha#101",)
    assert report.missing_pr_sha_ids == ("org/alpha#101",)
    assert report.missing_decision_log_ids == ()
    assert any("pr_sha" in reason for reason in report.reasons)


@pytest.mark.parametrize("empty_log", ["", "   ", (), ("", "  ")])
def test_closed_issue_missing_decision_log_fails_closed(empty_log: str | tuple[str, ...]) -> None:
    records = [
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=102,
            state="merged",
            pr_sha="1234567",
            decision_log=empty_log,
        )
    ]

    report = verify_living_issue_memory_sync(records, now_utc=FIXED_NOW)

    assert report.synced is False
    assert report.desynced_issue_ids == ("org/alpha#102",)
    assert report.missing_decision_log_ids == ("org/alpha#102",)
    assert report.missing_pr_sha_ids == ()
    assert any("decision_log" in reason for reason in report.reasons)


def test_cross_repo_broken_links_fail_closed() -> None:
    records = [
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=1,
            state="open",
            parent_issue_id="org/missing#999",
        ),
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=2,
            state="open",
            child_issue_ids=("org/beta#888",),
        ),
        LivingIssueSyncRecord(
            repo="org/beta",
            issue_number=3,
            state="open",
            linked_issue_ids=("org/gamma#777",),
        ),
    ]

    report = verify_living_issue_memory_sync(records, now_utc=FIXED_NOW)

    assert report.synced is False
    assert report.desynced_issue_ids == ("org/alpha#1", "org/alpha#2", "org/beta#3")
    assert report.broken_link_ids == ("org/alpha#1", "org/alpha#2", "org/beta#3")


def test_closed_child_with_stale_open_parent_fails_closed() -> None:
    records = [
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=10,
            state="open",
            child_issue_ids=("org/alpha#11", "org/beta#21"),
        ),
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=11,
            state="closed",
            pr_sha="aaaa111",
            decision_log="Completed child 1",
            parent_issue_id="org/alpha#10",
        ),
        LivingIssueSyncRecord(
            repo="org/beta",
            issue_number=21,
            state="done",
            pr_sha="bbbb222",
            decision_log="Completed cross-repo child 2",
            parent_issue_id="org/alpha#10",
        ),
    ]

    report = verify_living_issue_memory_sync(records, now_utc=FIXED_NOW)

    assert report.synced is False
    assert report.stale_open_parent_ids == ("org/alpha#11", "org/beta#21")
    assert report.desynced_issue_ids == ("org/alpha#11", "org/beta#21")


def test_closed_parent_with_open_child_fails_closed() -> None:
    records = [
        LivingIssueSyncRecord(
            repo="org/alpha",
            issue_number=50,
            state="closed",
            pr_sha="cccc333",
            decision_log="Closed parent prematurely",
            child_issue_ids=("org/beta#51",),
        ),
        LivingIssueSyncRecord(
            repo="org/beta",
            issue_number=51,
            state="open",
            parent_issue_id="org/alpha#50",
        ),
    ]

    report = verify_living_issue_memory_sync(records, now_utc=FIXED_NOW)

    assert report.synced is False
    assert report.desynced_issue_ids == ("org/alpha#50",)
    assert any("open child" in reason for reason in report.reasons)


def test_record_and_report_serialization_round_trip() -> None:
    rec = LivingIssueSyncRecord(
        repo="org/alpha",
        issue_number=77,
        state="closed",
        pr_sha="deadbeef",
        decision_log=("Line 1", "Line 2"),
        parent_issue_id="org/alpha#1",
        child_issue_ids=("org/beta#2",),
        linked_issue_ids=("org/gamma#3",),
        title="Round trip",
    )
    assert LivingIssueSyncRecord.from_dict(rec.to_dict()) == rec

    report = MultiRepoSyncReport(
        synced=False,
        checked_count=1,
        desynced_issue_ids=("org/alpha#77",),
        missing_pr_sha_ids=(),
        missing_decision_log_ids=(),
        broken_link_ids=("org/alpha#77",),
        stale_open_parent_ids=(),
        reasons=("org/alpha#77: broken parent_issue_id link -> org/alpha#1",),
        repos_checked=("org/alpha",),
        checked_at_utc=FIXED_NOW.isoformat(),
    )
    assert MultiRepoSyncReport.from_dict(report.to_dict()) == report


def test_spec_code_drift_detector_reexport_integration() -> None:
    assert ReexportedRecord is LivingIssueSyncRecord
    assert ReexportedReport is MultiRepoSyncReport
    assert reexported_verify is verify_living_issue_memory_sync

    report = reexported_verify(
        [
            {
                "repo": "org/alpha",
                "issue_number": 900,
                "state": "closed",
                "pr_sha": "1234abcd",
                "decision_log": "Verified via drift detector re-export",
            }
        ],
        now_utc=FIXED_NOW,
    )
    assert report.synced is True
    assert report.checked_count == 1

    drift_reports, sync_report = verify_spec_and_memory_sync(
        [{"number": 900, "state": "closed", "body": ""}],
        [
            {
                "repo": "org/alpha",
                "issue_number": 900,
                "state": "closed",
                "pr_sha": "1234abcd",
                "decision_log": "Verified combined helper",
            }
        ],
        set(),
        now_utc=FIXED_NOW,
    )
    assert len(drift_reports) == 1
    assert sync_report.synced is True
