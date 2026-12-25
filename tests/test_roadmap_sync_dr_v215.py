"""Unit tests for DR-V215 GitHub board roadmap sync fixes (F-2, F-10).

Covers:
  1. Personal-user GraphQL partial errors in ``sync_project_v2``.
  2. Multi-page cursor pagination for Project v2 ``items``, ``fields``, and ``gh issue list --paginate``.
  3. Idempotent Project v2 item upserts keyed by ``(issue_number, project_v2_id)`` / ``(content_id, project_v2_id)``.
"""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus import roadmap_sync  # noqa: E402

SAMPLE_REPO = "alice/demo"


# ---------------------------------------------------------------------------
# 1. Personal-user GraphQL partial errors
# ---------------------------------------------------------------------------


def test_sync_project_v2_personal_user_ignores_org_resolution_partial_error() -> None:
    """When user.projectV2 succeeds and organization(login:) errors, sync succeeds."""
    mutations: list[str] = []
    issues = [
        {"id": "I_1", "number": 1, "title": "Epic 1", "state": "OPEN", "labels": [{"name": "type:epic"}]},
        {"id": "I_2", "number": 2, "title": "Epic 2", "state": "OPEN", "labels": [{"name": "type:epic"}]},
    ]

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["api", "graphql"]:
            if stdin_text and "addProjectV2ItemById" in stdin_text:
                mutations.append(stdin_text)
                return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_2"}}}})
            return json.dumps(
                {
                    "data": {
                        "user": {
                            "projectV2": {
                                "id": "PVT_USER_1",
                                "title": "Personal Roadmap",
                                "fields": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                                "items": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [{"id": "PVTI_1", "content": {"id": "I_1", "number": 1}}],
                                },
                            }
                        },
                        "organization": None,
                    },
                    "errors": [
                        {
                            "type": "NOT_FOUND",
                            "path": ["organization"],
                            "message": "Could not resolve to an Organization with the login of 'alice'.",
                        }
                    ],
                }
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=False, runner=runner)
    assert res["ok"] is True
    assert res["existing_count"] == 1
    assert len(mutations) == 1
    assert "I_2" in mutations[0]


def test_sync_project_v2_both_user_and_org_missing_fails() -> None:
    """When both user and organization fail to resolve, sync_project_v2 fails."""

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps([])
        if args[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {"user": None, "organization": None},
                    "errors": [
                        {"message": "Could not resolve to a User with the login of 'nobody'."},
                        {"message": "Could not resolve to an Organization with the login of 'nobody'."},
                    ],
                }
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2("nobody/demo", project_number=99, dry_run=False, runner=runner)
    assert res["ok"] is False
    assert "Could not resolve" in res["error"]


def test_sync_project_v2_scope_error_returns_scope_result_even_with_partial_data() -> None:
    """Scope errors must return _scope_error_result even if partial data is present."""

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps([])
        if args[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "user": {
                            "projectV2": {
                                "id": "PVT_1",
                                "title": "Partial",
                                "fields": {"nodes": []},
                                "items": {"nodes": []},
                            }
                        },
                        "organization": None,
                    },
                    "errors": [
                        {
                            "type": "INSUFFICIENT_SCOPES",
                            "message": "Your token has not been granted the required scopes: read:project",
                        }
                    ],
                }
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=False, runner=runner)
    assert res["ok"] is False
    assert res["missing_scope"] == "project"
    assert res["remediation"] == "gh auth refresh -s project"


# ---------------------------------------------------------------------------
# 2. Multi-page cursor pagination
# ---------------------------------------------------------------------------


def test_sync_project_v2_paginates_items_over_100() -> None:
    """sync_project_v2 follows items.pageInfo.endCursor across multiple pages (>100 items)."""
    item_page_1 = [{"id": f"PVTI_{i}", "content": {"id": f"I_{i}", "number": i}} for i in range(1, 101)]
    item_page_2 = [{"id": f"PVTI_{i}", "content": {"id": f"I_{i}", "number": i}} for i in range(101, 106)]
    issues = [
        {"id": f"I_{i}", "number": i, "title": f"Issue {i}", "state": "OPEN", "labels": []}
        for i in range(1, 107)
    ]
    mutations: list[str] = []
    seen_cursors: list[str | None] = []

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["api", "graphql"] and stdin_text:
            payload = json.loads(stdin_text)
            if "addProjectV2ItemById" in payload["query"]:
                mutations.append(stdin_text)
                return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_106"}}}})
            variables = payload.get("variables", {})
            if "projectId" in variables:
                cursor = variables.get("itemsCursor")
                seen_cursors.append(cursor)
                return json.dumps(
                    {
                        "data": {
                            "node": {
                                "items": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": item_page_2,
                                }
                            }
                        }
                    }
                )
            return json.dumps(
                {
                    "data": {
                        "organization": {
                            "projectV2": {
                                "id": "PVT_1",
                                "title": "Large Board",
                                "fields": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                                "items": {
                                    "pageInfo": {"hasNextPage": True, "endCursor": "CURSOR_ITEMS_2"},
                                    "nodes": item_page_1,
                                },
                            }
                        },
                        "user": None,
                    }
                }
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=False, runner=runner)
    assert res["ok"] is True
    assert res["existing_count"] == 105
    assert seen_cursors == ["CURSOR_ITEMS_2"]
    assert len(mutations) == 1
    assert "I_106" in mutations[0]


def test_sync_project_v2_paginates_fields_over_20() -> None:
    """sync_project_v2 follows fields.pageInfo.endCursor across multiple pages (>20 fields)."""
    fields_page_1 = [{"id": f"F_{i}", "name": f"Field {i}", "options": []} for i in range(1, 21)]
    fields_page_2 = [
        {
            "id": "F_STATUS",
            "name": "Status",
            "options": [{"id": "OPT_IN_PROGRESS", "name": "In Progress"}],
        }
    ]
    issues = [
        {
            "id": "I_1",
            "number": 1,
            "title": "Issue 1",
            "state": "OPEN",
            "labels": [{"name": "status:In Progress"}],
        }
    ]
    field_updates: list[str] = []
    seen_cursors: list[str | None] = []

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["api", "graphql"] and stdin_text:
            payload = json.loads(stdin_text)
            if "addProjectV2ItemById" in payload["query"]:
                return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": "PVTI_1"}}}})
            if "updateProjectV2ItemFieldValue" in payload["query"]:
                field_updates.append(stdin_text)
                return json.dumps({"data": {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "PVTI_1"}}}})
            variables = payload.get("variables", {})
            if "projectId" in variables:
                cursor = variables.get("fieldsCursor")
                seen_cursors.append(cursor)
                return json.dumps(
                    {
                        "data": {
                            "node": {
                                "fields": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": fields_page_2,
                                }
                            }
                        }
                    }
                )
            return json.dumps(
                {
                    "data": {
                        "organization": {
                            "projectV2": {
                                "id": "PVT_1",
                                "title": "Many Fields Board",
                                "fields": {
                                    "pageInfo": {"hasNextPage": True, "endCursor": "CURSOR_FIELDS_2"},
                                    "nodes": fields_page_1,
                                },
                                "items": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": [],
                                },
                            }
                        },
                        "user": None,
                    }
                }
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=False, runner=runner)
    assert res["ok"] is True
    assert seen_cursors == ["CURSOR_FIELDS_2"]


def test_gh_issue_list_uses_paginate_for_over_200_issues() -> None:
    """sync_project_v2 passes --paginate to gh issue list and processes >200 issues."""
    issues_205 = [
        {"id": f"I_{i}", "number": i, "title": f"Issue {i}", "state": "OPEN", "labels": []}
        for i in range(1, 206)
    ]
    issue_list_args: list[list[str]] = []

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            issue_list_args.append(args)
            return json.dumps(issues_205)
        if args[:2] == ["api", "graphql"]:
            return json.dumps(
                {
                    "data": {
                        "organization": {
                            "projectV2": {
                                "id": "PVT_1",
                                "title": "Board",
                                "fields": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                                "items": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                            }
                        },
                        "user": None,
                    }
                }
            )
        return json.dumps({})

    res = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=True, runner=runner)
    assert res["ok"] is True
    assert len(issue_list_args) == 1
    assert "--paginate" in issue_list_args[0]
    assert "--limit" not in issue_list_args[0]
    assert len(res["planned_additions"]) >= 1


# ---------------------------------------------------------------------------
# 3. Idempotent Project v2 item upserts
# ---------------------------------------------------------------------------


def test_sync_project_v2_idempotent_rerun_does_not_duplicate_items() -> None:
    """Re-running sync_project_v2 when items exist for (issue_number, project_v2_id) / (content_id, project_v2_id) skips addProjectV2ItemById."""
    project_items: list[dict[str, Any]] = []
    add_mutations: list[str] = []
    issues = [
        {"id": "I_10", "number": 10, "title": "Issue 10", "state": "OPEN", "labels": []},
        {"id": "I_11", "number": 11, "title": "Issue 11", "state": "OPEN", "labels": []},
    ]

    def runner(args: list[str], stdin_text: str | None = None) -> str:
        if "milestones" in " ".join(args):
            return json.dumps([])
        if args[:2] == ["issue", "list"]:
            return json.dumps(issues)
        if args[:2] == ["api", "graphql"] and stdin_text:
            payload = json.loads(stdin_text)
            if "addProjectV2ItemById" in payload["query"]:
                content_id = payload["variables"]["contentId"]
                add_mutations.append(content_id)
                num = int(content_id.split("_")[1])
                new_id = f"PVTI_{num}"
                project_items.append({"id": new_id, "content": {"id": content_id, "number": num}})
                return json.dumps({"data": {"addProjectV2ItemById": {"item": {"id": new_id}}}})
            return json.dumps(
                {
                    "data": {
                        "organization": {
                            "projectV2": {
                                "id": "PVT_1",
                                "title": "Idempotent Board",
                                "fields": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
                                "items": {
                                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                                    "nodes": list(project_items),
                                },
                            }
                        },
                        "user": None,
                    }
                }
            )
        return json.dumps({})

    res1 = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=False, runner=runner)
    assert res1["ok"] is True
    count_before = len(add_mutations)
    assert count_before >= 1

    res2 = roadmap_sync.sync_project_v2(SAMPLE_REPO, project_number=1, dry_run=False, runner=runner)
    assert res2["ok"] is True
    assert res2["existing_count"] == count_before
    assert len(add_mutations) == count_before  # No new addProjectV2ItemById mutations on re-run
