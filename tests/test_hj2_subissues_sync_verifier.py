"""Tests for HJ-2 (#9284) Sub-Issues GraphQL Sync & Pagination Integrity Verifier."""

from __future__ import annotations

from fractalpus.board_cells.subissues import verify_subissues_sync
from fractalpus.board_cells.subissues_sync_verifier import (
    verify_subissues_connection,
    verify_subissues_pagination,
)


def test_clean_multipage_sync_with_require_id() -> None:
    pages = [
        {
            "totalCount": 3,
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
            "nodes": [
                {"id": "I_1", "number": 101},
                {"id": "I_2", "number": 102},
            ],
        },
        {
            "totalCount": 3,
            "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
            "nodes": [
                {"id": "I_3", "number": 103},
            ],
        },
    ]
    report = verify_subissues_pagination(pages, expected_total=3, require_id=True)
    assert report["ok"] is True
    assert report["pages_checked"] == 2
    assert report["unique_count"] == 3
    assert report["expected_count"] == 3
    assert report["cursor_loops"] == []
    assert report["dropped_subissues"] == []
    assert report["duplicate_links"] == []
    assert report["issues"] == []
    assert isinstance(report["checked_at"], str) and report["checked_at"]


def test_clean_wrapped_graphql_via_subissues_helper() -> None:
    wrapped = [
        {
            "data": {
                "repository": {
                    "issue": {
                        "subIssues": {
                            "totalCount": 2,
                            "pageInfo": {"hasNextPage": False, "endCursor": "end"},
                            "nodes": [
                                {"id": "N_1", "number": 11},
                                {"id": "N_2", "number": 12},
                            ],
                        }
                    }
                }
            }
        }
    ]
    report = verify_subissues_sync(wrapped, require_id=True)
    assert report["ok"] is True
    assert report["unique_count"] == 2
    assert report["expected_count"] == 2


def test_cursor_loop_repeated_end_cursor() -> None:
    pages = [
        {
            "pageInfo": {"hasNextPage": True, "endCursor": "dup-cursor"},
            "nodes": [{"number": 1}],
        },
        {
            "pageInfo": {"hasNextPage": True, "endCursor": "dup-cursor"},
            "nodes": [{"number": 2}],
        },
    ]
    report = verify_subissues_pagination(pages)
    assert report["ok"] is False
    assert any(item["reason"] == "repeated_end_cursor" for item in report["cursor_loops"])


def test_blank_cursor_with_has_next_page_true() -> None:
    pages = [
        {
            "pageInfo": {"hasNextPage": True, "endCursor": "   "},
            "nodes": [{"number": 1}],
        }
    ]
    report = verify_subissues_pagination(pages)
    assert report["ok"] is False
    assert any(item["reason"] == "missing_or_blank_cursor" for item in report["cursor_loops"])


def test_dropped_subissue_total_count_mismatch() -> None:
    conn = {
        "totalCount": 3,
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [{"number": 1}, {"number": 2}],
    }
    report = verify_subissues_connection(conn)
    assert report["ok"] is False
    assert any(item["reason"] == "total_count_mismatch" for item in report["dropped_subissues"])


def test_dropped_subissue_invalid_nodes_and_ids() -> None:
    pages = [
        {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                {"number": 0, "id": "I_1"},
                {"number": 2, "id": "  "},
                {"number": 3},
                "not-a-mapping",
            ],
        }
    ]
    report = verify_subissues_pagination(pages, require_id=True)
    reasons = {item["reason"] for item in report["dropped_subissues"]}
    assert report["ok"] is False
    assert "invalid_or_missing_number" in reasons
    assert "missing_or_blank_id" in reasons
    assert "non_mapping_node" in reasons


def test_duplicate_links_within_and_across_pages() -> None:
    pages = [
        {
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
            "nodes": [
                {"number": 10, "id": "ID_10"},
                {"number": 10, "id": "ID_10"},
            ],
        },
        {
            "pageInfo": {"hasNextPage": False, "endCursor": "c2"},
            "nodes": [
                {"number": 10, "id": "ID_10"},
            ],
        },
    ]
    report = verify_subissues_pagination(pages, require_id=True)
    assert report["ok"] is False
    within = [d for d in report["duplicate_links"] if d["scope"] == "within_page"]
    cross = [d for d in report["duplicate_links"] if d["scope"] == "cross_page"]
    assert {d["field"] for d in within} == {"number", "id"}
    assert {d["field"] for d in cross} == {"number", "id"}


def test_empty_subissues_list_is_ok() -> None:
    conn = {
        "totalCount": 0,
        "pageInfo": {"hasNextPage": False, "endCursor": None},
        "nodes": [],
    }
    report = verify_subissues_connection(conn)
    assert report["ok"] is True
    assert report["unique_count"] == 0
    assert report["expected_count"] == 0


def test_malformed_page_structures() -> None:
    pages = [
        "bad-page",
        {"unrelated": True},
        {"pageInfo": "not-a-dict", "nodes": "not-a-list", "totalCount": -1},
        {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [], "totalCount": 1},
        {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": [], "totalCount": 2},
    ]
    report = verify_subissues_pagination(pages)
    assert report["ok"] is False
    kinds = {item["kind"] for item in report["issues"]}
    assert "malformed_page" in kinds
    assert "invalid_page_info" in kinds
    assert "invalid_nodes" in kinds
    assert "invalid_total_count" in kinds
    assert "conflicting_total_count" in kinds
