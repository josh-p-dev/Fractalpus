"""Edge-case behavioral tests for board_cells.graphql_fetch and drift_helpers."""
from __future__ import annotations

import json
import pathlib

import pytest

from fractalpus.board_cells import drift_helpers, graphql_fetch


def test_fetch_paginated_issues_rejects_graphql_errors() -> None:
    def fake_gql(query: str, variables: dict) -> dict:
        return {"errors": [{"message": "rate limited"}]}

    with pytest.raises(RuntimeError, match="GraphQL errors"):
        graphql_fetch.fetch_paginated_issues("org/repo", gql=fake_gql)


def test_fetch_paginated_issues_rejects_non_dict_response() -> None:
    with pytest.raises(TypeError, match="must be a dict"):
        graphql_fetch.fetch_paginated_issues("org/repo", gql=lambda q, v: ["bad"])


def test_fetch_paginated_issues_rejects_non_list_nodes() -> None:
    def fake_gql(query: str, variables: dict) -> dict:
        return {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": {"bad": 1},
                    }
                }
            }
        }

    with pytest.raises(TypeError, match="nodes.*must be a list"):
        graphql_fetch.fetch_paginated_issues("org/repo", gql=fake_gql)


def test_fetch_paginated_issues_rejects_missing_cursor_when_has_next() -> None:
    def fake_gql(query: str, variables: dict) -> dict:
        return {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "   "},
                        "nodes": [],
                    }
                }
            }
        }

    with pytest.raises(RuntimeError, match="missing/blank endCursor"):
        graphql_fetch.fetch_paginated_issues("org/repo", gql=fake_gql)


@pytest.mark.parametrize("bad_max_pages", [0, -1, False, True])
def test_fetch_functions_reject_invalid_max_pages(bad_max_pages) -> None:
    with pytest.raises(ValueError, match="max_pages"):
        graphql_fetch.fetch_paginated_issues("org/repo", max_pages=bad_max_pages, gql=lambda q, v: {})
    with pytest.raises(ValueError, match="max_pages"):
        graphql_fetch.fetch_paginated_subissues("org/repo", 1, max_pages=bad_max_pages, gql=lambda q, v: {})
    with pytest.raises(ValueError, match="max_pages"):
        graphql_fetch.fetch_issue_subissues("org/repo", 1, max_pages=bad_max_pages, gql=lambda q, v: {})


def test_fetch_issue_subissues_marks_truncated_when_max_pages_hit() -> None:
    def fake_gql(query: str, variables: dict) -> dict:
        return {
            "data": {
                "repository": {
                    "issue": {
                        "number": 10,
                        "state": "OPEN",
                        "title": "Epic",
                        "subIssues": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "cur-1"},
                            "nodes": [{"number": 11, "state": "OPEN", "title": "Child"}],
                        },
                    }
                }
            }
        }

    with pytest.warns(RuntimeWarning, match="truncated at max_pages=1"):
        res = graphql_fetch.fetch_issue_subissues("org/repo", 10, max_pages=1, recursive=False, gql=fake_gql)
    assert res["truncated"] is True
    assert [s["number"] for s in res["sub_issues"]] == [11]


def test_load_ops_shift_cards_does_not_treat_malformed_done_json_as_completed(tmp_path: pathlib.Path) -> None:
    slot_dir = tmp_path / "slot-1"
    slot_dir.mkdir()
    (slot_dir / "pcp_card.json").write_text(
        json.dumps({"conversation_id": "cid-1", "slot": "slot-1", "ticket_issue": 42}),
        encoding="utf-8",
    )
    (slot_dir / "DONE.json").write_text("{not valid json", encoding="utf-8")

    cards = drift_helpers.load_ops_shift_cards(tmp_path)
    assert len(cards) == 1
    card = cards[0]
    assert card["done_present"] is True
    assert card["done_malformed"] is True
    assert card["is_terminal"] is False
    assert card["status"] == "active"


def test_load_ops_shift_cards_accepts_valid_done_json_as_terminal(tmp_path: pathlib.Path) -> None:
    slot_dir = tmp_path / "slot-2"
    slot_dir.mkdir()
    (slot_dir / "pcp_card.json").write_text(
        json.dumps({"conversation_id": "cid-2", "slot": "slot-2", "ticket_issue": 43}),
        encoding="utf-8",
    )
    (slot_dir / "DONE.json").write_text(json.dumps({"status": "completed"}), encoding="utf-8")

    cards = drift_helpers.load_ops_shift_cards(tmp_path)
    assert len(cards) == 1
    card = cards[0]
    assert card["done_present"] is True
    assert card["done_malformed"] is False
    assert card["is_terminal"] is True
    assert card["status"] == "completed"
