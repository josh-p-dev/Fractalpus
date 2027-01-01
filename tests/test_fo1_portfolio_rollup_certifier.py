"""Behavioral unit tests for portfolio rollup certification."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from fractalpus.board_cells.portfolio_rollup_certifier import (
    VALID_ROLLUP_STATUSES,
    EpicRollupStatus,
    MegaEpicCertificationReceipt,
    SubIssueStatus,
    certify_mega_epic_rollup,
    normalize_sub_issue,
    rollup_epic_status,
)
from fractalpus.board_cells.wave_disjointness_verifier import (
    DisjointnessAuditReport,
    WaveGlobClaim,
    audit_and_certify_mega_epic_rollup,
)


def _assert_valid_iso_utc(timestamp_utc: str) -> None:
    assert isinstance(timestamp_utc, str)
    assert timestamp_utc.endswith(("+00:00", "Z"))
    parsed = datetime.fromisoformat(timestamp_utc.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timezone.utc.utcoffset(parsed)


def _closed_sub_issue(
    issue_id: str,
    *,
    pr_ref: str = "PR#123",
    title: str = "Completed task",
) -> dict[str, object]:
    return {
        "issue_id": issue_id,
        "title": title,
        "state": "closed",
        "status_label": "status:closed",
        "pr_ref": pr_ref,
        "merged": True,
    }


def test_full_closed_with_verified_pr_refs_certifies() -> None:
    epics = [
        {
            "epic_id": "EPIC-1",
            "title": "Alpha epic",
            "state": "closed",
            "sub_issues": [
                _closed_sub_issue("ISS-1", pr_ref="PR#101"),
                _closed_sub_issue("ISS-2", pr_ref="PR#102"),
            ],
        },
        {
            "epic_id": "EPIC-2",
            "title": "Beta epic",
            "state": "closed",
            "sub_issues": [
                {
                    "issue_id": "ISS-3",
                    "title": "Gamma task",
                    "state": "closed",
                    "pr_url": "https://github.com/org/repo/pull/103",
                    "merge_sha": "abc123def456",
                }
            ],
        },
    ]

    receipt = certify_mega_epic_rollup("MEGA-1", epics, title="Portfolio Rollup")

    assert isinstance(receipt, MegaEpicCertificationReceipt)
    assert receipt.certified is True
    assert receipt.completion_ratio == 1.0
    assert receipt.status == "certified"
    assert receipt.status in VALID_ROLLUP_STATUSES
    assert receipt.epic_count == 2
    assert receipt.closed_epic_count == 2
    assert receipt.total_sub_issues == 3
    assert receipt.closed_sub_issues == 3
    assert receipt.open_sub_issues == 0
    assert receipt.blocking_issue_ids == ()
    assert receipt.open_issue_ids == ()
    assert receipt.missing_pr_issue_ids == ()
    assert receipt.disjointness_ok is None
    assert receipt.disjointness_conflict_count == 0
    _assert_valid_iso_utc(receipt.timestamp_utc)


def test_open_sub_issue_blocks_certification_with_exact_id_and_ratio() -> None:
    epics = [
        {
            "epic_id": "EPIC-10",
            "title": "Partial epic",
            "state": "open",
            "sub_issues": [
                _closed_sub_issue("ISS-10", pr_ref="PR#10"),
                _closed_sub_issue("ISS-11", pr_ref="PR#11"),
                _closed_sub_issue("ISS-12", pr_ref="PR#12"),
                {"issue_id": "ISS-13", "title": "Still open", "state": "open"},
            ],
        }
    ]

    receipt = certify_mega_epic_rollup("MEGA-2", epics)

    assert receipt.certified is False
    assert receipt.completion_ratio == 0.75
    assert receipt.open_sub_issues == 1
    assert receipt.closed_sub_issues == 3
    assert receipt.total_sub_issues == 4
    assert "ISS-13" in receipt.open_issue_ids
    assert "ISS-13" in receipt.blocking_issue_ids
    assert receipt.missing_pr_issue_ids == ()


def test_closed_sub_issue_missing_pr_receipt_blocks_certification() -> None:
    epic = {
        "epic_id": "EPIC-20",
        "title": "Missing receipt epic",
        "state": "closed",
        "sub_issues": [
            _closed_sub_issue("ISS-20", pr_ref="PR#20"),
            {"issue_id": "ISS-21", "title": "Closed without PR", "state": "closed"},
        ],
    }

    epic_status = rollup_epic_status(epic)
    assert isinstance(epic_status, EpicRollupStatus)
    assert epic_status.certified is False
    assert epic_status.status == "closed"
    assert epic_status.open_count == 0
    assert epic_status.closed_count == 2
    assert epic_status.completion_ratio == 1.0
    assert epic_status.missing_pr_issue_ids == ("ISS-21",)
    assert "ISS-21" in epic_status.blocking_issue_ids

    receipt = certify_mega_epic_rollup("MEGA-3", [epic_status])
    assert receipt.certified is False
    assert receipt.status == "closed"
    assert receipt.missing_pr_issue_ids == ("ISS-21",)
    assert "ISS-21" in receipt.blocking_issue_ids


def test_closed_epic_with_open_sub_issue_fails_closed() -> None:
    epic = {
        "epic_id": "EPIC-30",
        "title": "Prematurely closed epic",
        "state": "closed",
        "sub_issues": [
            _closed_sub_issue("ISS-30", pr_ref="PR#30"),
            {"issue_id": "ISS-31", "title": "Unfinished child", "state": "open"},
        ],
    }

    epic_status = rollup_epic_status(epic)
    assert epic_status.certified is False
    assert epic_status.status != "certified"
    assert "ISS-31" in epic_status.open_issue_ids
    assert "ISS-31" in epic_status.blocking_issue_ids
    assert epic_status.completion_ratio == 0.5

    receipt = certify_mega_epic_rollup("MEGA-4", [epic])
    assert receipt.certified is False
    assert "ISS-31" in receipt.blocking_issue_ids


def test_status_progression_across_lifecycle() -> None:
    open_epic = rollup_epic_status(
        {
            "epic_id": "E-OPEN",
            "state": "open",
            "sub_issues": [{"issue_id": "S-1", "state": "open"}],
        }
    )
    assert open_epic.status == "open"
    assert open_epic.certified is False

    in_progress_epic = rollup_epic_status(
        {
            "epic_id": "E-PROG",
            "state": "open",
            "sub_issues": [
                {
                    "issue_id": "S-2",
                    "state": "open",
                    "status_label": "status:in-progress",
                }
            ],
        }
    )
    assert in_progress_epic.status == "in-progress"
    assert in_progress_epic.certified is False

    in_review_epic = rollup_epic_status(
        {
            "epic_id": "E-REV",
            "state": "open",
            "sub_issues": [
                {
                    "issue_id": "S-3",
                    "state": "open",
                    "status_label": "status:in-review",
                    "pr_number": 42,
                }
            ],
        }
    )
    assert in_review_epic.status == "in-review"
    assert in_review_epic.certified is False

    closed_unverified_epic = rollup_epic_status(
        {
            "epic_id": "E-CLOSED",
            "state": "closed",
            "sub_issues": [{"issue_id": "S-4", "state": "closed"}],
        }
    )
    assert closed_unverified_epic.status == "closed"
    assert closed_unverified_epic.certified is False

    certified_epic = rollup_epic_status(
        {
            "epic_id": "E-CERT",
            "state": "closed",
            "sub_issues": [_closed_sub_issue("S-5", pr_ref="PR#55")],
        }
    )
    assert certified_epic.status == "certified"
    assert certified_epic.certified is True


def test_empty_epics_and_empty_sub_issues_fail_closed() -> None:
    empty_mega = certify_mega_epic_rollup("MEGA-EMPTY", [])
    assert empty_mega.certified is False
    assert empty_mega.completion_ratio == 0.0
    assert empty_mega.epic_count == 0
    assert empty_mega.total_sub_issues == 0

    empty_epic = rollup_epic_status(
        {"epic_id": "EPIC-EMPTY", "state": "closed", "sub_issues": []}
    )
    assert empty_epic.certified is False
    assert empty_epic.completion_ratio == 0.0
    assert empty_epic.total_count == 0
    assert "EPIC-EMPTY" in empty_epic.blocking_issue_ids

    mega_with_empty_epic = certify_mega_epic_rollup("MEGA-EMPTY-SUB", [empty_epic])
    assert mega_with_empty_epic.certified is False
    assert mega_with_empty_epic.completion_ratio == 0.0
    assert "EPIC-EMPTY" in mega_with_empty_epic.blocking_issue_ids


def test_audit_and_certify_integration_disjoint_vs_overlapping() -> None:
    epics = [
        {
            "epic_id": "EPIC-INT",
            "title": "Integration epic",
            "state": "closed",
            "sub_issues": [
                _closed_sub_issue("ISS-INT-1", pr_ref="PR#201"),
                _closed_sub_issue("ISS-INT-2", pr_ref="PR#202"),
            ],
        }
    ]
    disjoint_claims = [
        WaveGlobClaim(
            issue_id="ISS-INT-1",
            owned_globs=("fractalpus/board_cells/portfolio_rollup_certifier.py",),
            wave_id="wave-1",
            epic_id="EPIC-INT",
        ),
        WaveGlobClaim(
            issue_id="ISS-INT-2",
            owned_globs=("tests/test_fo1_portfolio_rollup_certifier.py",),
            wave_id="wave-1",
            epic_id="EPIC-INT",
        ),
    ]

    report_ok, receipt_ok = audit_and_certify_mega_epic_rollup(
        "MEGA-INT",
        epics,
        disjoint_claims,
        title="Disjoint rollup",
    )
    assert isinstance(report_ok, DisjointnessAuditReport)
    assert report_ok.disjoint is True
    assert receipt_ok.disjointness_ok is True
    assert receipt_ok.disjointness_conflict_count == 0
    assert receipt_ok.certified is True
    assert receipt_ok.status == "certified"

    overlapping_claims = [
        WaveGlobClaim(
            issue_id="ISS-INT-1",
            owned_globs=("fractalpus/board_cells/*.py",),
            wave_id="wave-1",
            epic_id="EPIC-INT",
        ),
        WaveGlobClaim(
            issue_id="ISS-INT-2",
            owned_globs=("fractalpus/board_cells/portfolio_rollup_certifier.py",),
            wave_id="wave-1",
            epic_id="EPIC-INT",
        ),
    ]

    report_bad, receipt_bad = audit_and_certify_mega_epic_rollup(
        "MEGA-INT",
        epics,
        overlapping_claims,
        title="Overlapping rollup",
    )
    assert report_bad.disjoint is False
    assert receipt_bad.disjointness_ok is False
    assert receipt_bad.disjointness_conflict_count >= 1
    assert receipt_bad.certified is False


def test_to_dict_json_serialization_and_timestamp() -> None:
    receipt = certify_mega_epic_rollup(
        "MEGA-JSON",
        [
            {
                "epic_id": "EPIC-JSON",
                "title": "JSON epic",
                "state": "closed",
                "sub_issues": [_closed_sub_issue("ISS-JSON-1", pr_ref="PR#301")],
            }
        ],
        title="JSON receipt",
    )
    payload = receipt.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)

    expected_keys = {
        "mega_epic_id",
        "title",
        "status",
        "certified",
        "completion_ratio",
        "epic_count",
        "closed_epic_count",
        "total_sub_issues",
        "closed_sub_issues",
        "open_sub_issues",
        "epics",
        "blocking_issue_ids",
        "open_issue_ids",
        "missing_pr_issue_ids",
        "disjointness_ok",
        "disjointness_conflict_count",
        "reasons",
        "timestamp_utc",
    }
    assert expected_keys.issubset(decoded)
    assert decoded["mega_epic_id"] == "MEGA-JSON"
    assert decoded["certified"] is True
    assert decoded["completion_ratio"] == 1.0
    _assert_valid_iso_utc(decoded["timestamp_utc"])


def test_normalize_sub_issue_accepts_github_style_mapping() -> None:
    github_issue = {
        "number": 8984,
        "title": "Portfolio rollup certifier",
        "state": "CLOSED",
        "labels": [{"name": "area:board"}, {"name": "status:in-review"}],
        "pr_url": "https://github.com/org/repo/pull/9001",
        "merge_sha": "deadbeef1234",
    }

    normalized = normalize_sub_issue(github_issue)
    assert isinstance(normalized, SubIssueStatus)
    assert normalized.issue_id == "8984"
    assert normalized.closed is True
    assert normalized.has_pr_receipt is True
    assert "in-review" in normalized.status_label.lower()
    assert normalized.pr_url == "https://github.com/org/repo/pull/9001"
    assert normalized.merge_sha == "deadbeef1234"

    # Idempotent when passed an existing SubIssueStatus instance
    assert normalize_sub_issue(normalized) == normalized
