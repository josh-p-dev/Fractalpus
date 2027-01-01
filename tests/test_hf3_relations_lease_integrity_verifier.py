"""Behavioral tests for HF-3 board relations and lease-expiry integrity verifier."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.board_cells import relations_and_leases
from fractalpus.board_cells.relations_and_leases import format_relation_entry
from fractalpus.board_cells.relations_lease_integrity_verifier import (
    CODE_ASYMMETRIC_PARENT_CHILD,
    CODE_CONCURRENT_LEASE_CONFLICT,
    CODE_INVALID_LEASE_TIMESTAMP,
    CODE_MULTIPLE_PARENTS,
    CODE_ORPHAN_EDGE,
    CODE_SELF_RELATION,
    CODE_STALE_LEASE_RECLAIMABLE,
    verify_lease_expiry_and_conflicts,
    verify_orphan_edges,
    verify_parent_child_symmetry,
    verify_relations_and_leases_integrity,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFIER_PATH = (
    REPO_ROOT / "fractalpus" / "board_cells" / "relations_lease_integrity_verifier.py"
)
RELATIONS_PATH = REPO_ROOT / "fractalpus" / "board_cells" / "relations_and_leases.py"
FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_symmetric_parent_child_relations_pass() -> None:
    issues = [
        {
            "number": 100,
            "title": "Epic",
            "sub_issues": [101, 102],
            "body": format_relation_entry("portfolio_child", 101),
        },
        {"number": 101, "title": "Child 1", "parent": 100},
        {"number": 102, "title": "Child 2", "parent_issue": 100},
    ]
    report = verify_relations_and_leases_integrity(issues, now=FIXED_NOW)
    assert report.ok is True
    assert report.violations == ()
    assert report.checked_issues == 3
    assert report.checked_relations == 2
    assert report.checked_leases == 0


def test_asymmetric_parent_and_child_edges_detected() -> None:
    issues = [
        {"number": 10, "title": "Parent A", "sub_issues": [11]},
        {"number": 11, "title": "Child without parent field"},
        {"number": 12, "title": "Parent B", "children": []},
        {"number": 13, "title": "Child claiming Parent B", "parent": 12},
    ]
    violations = verify_parent_child_symmetry(issues)
    codes = [v.code for v in violations]
    assert codes == [CODE_ASYMMETRIC_PARENT_CHILD, CODE_ASYMMETRIC_PARENT_CHILD]
    assert any(v.issue == 10 and v.related_issue == 11 for v in violations)
    assert any(v.issue == 13 and v.related_issue == 12 for v in violations)


def test_asymmetric_portfolio_child_from_parsed_body() -> None:
    issues = [
        {
            "number": 50,
            "title": "Portfolio Epic",
            "body": format_relation_entry("portfolio_child", 51),
        },
        {"number": 51, "title": "Sub Epic"},
    ]
    violations = verify_parent_child_symmetry(issues)
    assert len(violations) == 1
    assert violations[0].code == CODE_ASYMMETRIC_PARENT_CHILD
    assert violations[0].issue == 50
    assert violations[0].related_issue == 51


def test_multiple_conflicting_parents_detected() -> None:
    issues = [
        {"number": 20, "title": "Epic A", "sub_issues": [22]},
        {"number": 21, "title": "Epic B", "sub_issues": [22]},
        {"number": 22, "title": "Disputed Child", "parent": 20, "parent_issue": 21},
    ]
    violations = verify_parent_child_symmetry(issues)
    multi = [v for v in violations if v.code == CODE_MULTIPLE_PARENTS]
    assert len(multi) == 1
    assert multi[0].issue == 22
    assert "#20" in multi[0].message
    assert "#21" in multi[0].message


def test_orphan_edges_across_all_relation_kinds() -> None:
    issues = [
        {
            "number": 1,
            "title": "Issue 1",
            "body": "\n".join([
                format_relation_entry("depends_on", 999),
                format_relation_entry("blocks", 888),
            ]),
            "comments": [
                {"body": format_relation_entry("relates_to", 777)},
            ],
        },
        {"number": 2, "title": "Issue 2"},
    ]
    explicit_relations = [
        {"from_issue": 666, "to_issue": 2, "kind": "portfolio_child"},
        {"from_issue": 555, "to_issue": 444, "kind": "depends_on"},
    ]
    violations = verify_orphan_edges(issues, relations=explicit_relations)
    assert len(violations) >= 5
    assert all(v.code == CODE_ORPHAN_EDGE for v in violations)
    kinds = {v.kind for v in violations}
    assert kinds == {"depends_on", "blocks", "relates_to", "portfolio_child"}
    assert any("target #999 is missing" in v.message for v in violations)
    assert any("target #888 is missing" in v.message for v in violations)
    assert any("target #777 is missing" in v.message for v in violations)
    assert any("source #666 is missing" in v.message for v in violations)
    assert any("both source #555 and target #444 are missing" in v.message for v in violations)


def test_self_loop_relation_detected() -> None:
    issues = [
        {
            "number": 42,
            "title": "Self loop",
            "body": format_relation_entry("depends_on", 42),
        }
    ]
    violations = verify_orphan_edges(issues)
    assert len(violations) == 1
    assert violations[0].code == CODE_SELF_RELATION
    assert violations[0].issue == 42
    assert violations[0].related_issue == 42
    assert violations[0].kind == "depends_on"


def test_active_valid_leases_not_flagged() -> None:
    leases = [
        {
            "issue": 10,
            "comment_id": 1001,
            "payload": {
                "owner": "agent-a",
                "scope": "board/a",
                "status": "active",
                "expires_at": "2027-01-01T14:00:00Z",
            },
        },
        {
            "issue": 11,
            "comment_id": 1002,
            "owner": "agent-b",
            "scope": "board/b",
            "status": "active",
            "expires_at": "2027-01-01T15:00:00+00:00",
        },
    ]
    result = verify_lease_expiry_and_conflicts(leases, now=FIXED_NOW)
    assert result.violations == ()
    assert result.reclaimable_leases == ()
    assert result.concurrent_conflicts == ()
    assert all(r.status == "active" for r in result.records)


def test_expired_stale_leases_flagged_reclaimable() -> None:
    leases = [
        {
            "issue": 10,
            "comment_id": 2001,
            "payload": {
                "holder": "stale-worker",
                "scope": "board/stale",
                "status": "active",
                "expires_at": "2027-01-01T11:59:59Z",
            },
        },
        {
            "issue": 11,
            "comment_id": 2002,
            "owner": "exact-boundary",
            "expires_at": "2027-01-01T12:00:00+00:00",
        },
    ]
    result = verify_lease_expiry_and_conflicts(leases, now=FIXED_NOW)
    assert len(result.reclaimable_leases) == 2
    assert len(result.violations) == 2
    assert all(v.code == CODE_STALE_LEASE_RECLAIMABLE for v in result.violations)
    assert all(r.reclaimable is True and r.status == "expired" for r in result.reclaimable_leases)


def test_released_expired_lease_does_not_conflict_with_active() -> None:
    leases = [
        {
            "issue": 10,
            "comment_id": 3001,
            "payload": {
                "owner": "old-agent",
                "scope": "shared/scope",
                "status": "released",
                "expires_at": "2026-12-31T00:00:00Z",
            },
        },
        {
            "issue": 10,
            "comment_id": 3002,
            "payload": {
                "owner": "new-agent",
                "scope": "shared/scope",
                "status": "active",
                "expires_at": "2027-01-02T00:00:00Z",
            },
        },
    ]
    result = verify_lease_expiry_and_conflicts(leases, now=FIXED_NOW)
    assert result.violations == ()
    assert result.reclaimable_leases == ()
    assert result.concurrent_conflicts == ()
    statuses = [r.status for r in result.records]
    assert statuses == ["released", "active"]


def test_concurrent_active_lease_conflicts_by_issue_and_scope() -> None:
    leases = [
        {
            "issue": 20,
            "comment_id": 4001,
            "payload": {
                "owner": "agent-a",
                "scope": "lane/one",
                "status": "active",
                "expires_at": "2027-01-01T18:00:00Z",
            },
        },
        {
            "issue": 20,
            "comment_id": 4002,
            "payload": {
                "holder": "agent-b",
                "scope": "lane/two",
                "status": "active",
                "expires_at": "2027-01-01T18:00:00Z",
            },
        },
        {
            "issue": 30,
            "comment_id": 4003,
            "owner": "agent-c",
            "scope": "shared/mod",
            "expires_at": "2027-01-01T18:00:00Z",
        },
        {
            "issue": 31,
            "comment_id": 4004,
            "owner": "agent-d",
            "scope": "shared/mod",
            "expires_at": "2027-01-01T18:00:00Z",
        },
    ]
    result = verify_lease_expiry_and_conflicts(leases, now=FIXED_NOW)
    assert len(result.concurrent_conflicts) == 2
    assert all(c.code == CODE_CONCURRENT_LEASE_CONFLICT for c in result.concurrent_conflicts)
    assert any(c.issue == 20 and c.owners == ("agent-a", "agent-b") for c in result.concurrent_conflicts)
    assert any(c.scope == "shared/mod" and c.owners == ("agent-c", "agent-d") for c in result.concurrent_conflicts)


def test_same_owner_overlapping_leases_do_not_conflict() -> None:
    leases = [
        {
            "issue": 40,
            "comment_id": 5001,
            "payload": {
                "owner": "Agent-Alpha",
                "scope": "same/scope",
                "status": "active",
                "expires_at": "2027-01-01T18:00:00Z",
            },
        },
        {
            "issue": 40,
            "comment_id": 5002,
            "payload": {
                "holder": "agent-alpha",
                "scope": "same/scope",
                "status": "active",
                "expires_at": "2027-01-01T19:00:00Z",
            },
        },
    ]
    result = verify_lease_expiry_and_conflicts(leases, now=FIXED_NOW)
    assert result.violations == ()
    assert result.concurrent_conflicts == ()


def test_invalid_lease_timestamp_detected() -> None:
    leases = [
        {
            "issue": 50,
            "comment_id": 6001,
            "payload": {
                "owner": "agent-x",
                "status": "active",
                "expires_at": "not-a-timestamp",
            },
        }
    ]
    result = verify_lease_expiry_and_conflicts(leases, now=FIXED_NOW)
    assert len(result.violations) == 1
    assert result.violations[0].code == CODE_INVALID_LEASE_TIMESTAMP
    assert result.records[0].status == "invalid_timestamp"


def test_integration_hook_and_json_roundtrip() -> None:
    issues = [
        {"number": 200, "title": "Epic", "sub_issues": [201]},
        {"number": 201, "title": "Task", "parent": 200},
    ]
    leases = [
        {
            "issue": 201,
            "comment_id": 7001,
            "payload": {
                "owner": "worker-1",
                "scope": "hf3",
                "status": "active",
                "expires_at": "2027-01-01T13:00:00Z",
            },
        }
    ]
    report = relations_and_leases.verify_board_relations_and_leases(
        issues,
        leases=leases,
        now=FIXED_NOW,
    )
    assert report.ok is True
    payload = report.to_dict()
    roundtripped = json.loads(json.dumps(payload))
    for key in (
        "ok",
        "violations",
        "violation_count",
        "reclaimable_leases",
        "reclaimable_count",
        "concurrent_conflicts",
        "concurrent_conflict_count",
        "checked_issues",
        "checked_relations",
        "checked_leases",
        "timestamp_utc",
        "summary",
    ):
        assert key in roundtripped
    assert roundtripped["ok"] is True
    assert roundtripped["violation_count"] == 0


def test_no_python311_datetime_utc_alias_in_sources() -> None:
    for path in (VERIFIER_PATH, RELATIONS_PATH):
        source = path.read_text(encoding="utf-8")
        assert "from datetime import UTC" not in source
        assert "datetime.UTC" not in source
