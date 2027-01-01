"""Read-only GraphQL subIssues pagination and sync integrity verifier."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_positive_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _is_non_negative_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _unwrap_subissues_connection(page: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str | None]:
    """Unwrap either a direct subIssues connection dict or a GraphQL-wrapped response."""
    if "nodes" in page or "pageInfo" in page:
        return page, None
    data = page.get("data")
    if isinstance(data, Mapping):
        repo = data.get("repository")
        if isinstance(repo, Mapping):
            issue = repo.get("issue")
            if isinstance(issue, Mapping):
                sub_issues = issue.get("subIssues")
                if isinstance(sub_issues, Mapping):
                    return sub_issues, None
                return None, "missing_subissues_connection"
            return None, "missing_issue_field"
        return None, "missing_repository_field"
    return None, "missing_connection_fields"


def verify_subissues_pagination(
    pages: Sequence[Any],
    *,
    expected_total: int | None = None,
    require_id: bool = False,
) -> dict[str, Any]:
    """Verify integrity of paginated GraphQL ``subIssues`` responses.

    Detects cursor loops, dropped sub-issues, duplicate links (within-page and
    cross-page), and malformed page structures.
    """
    cursor_loops: list[dict[str, Any]] = []
    dropped_subissues: list[dict[str, Any]] = []
    duplicate_links: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    if expected_total is not None and not _is_non_negative_int(expected_total):
        issues.append(
            {
                "kind": "invalid_expected_total",
                "value": expected_total,
                "message": "expected_total must be a non-negative integer",
            }
        )
        expected_total_clean: int | None = None
    else:
        expected_total_clean = expected_total

    if isinstance(pages, (str, bytes)) or not isinstance(pages, Sequence):
        issues.append(
            {
                "kind": "invalid_pages_container",
                "message": "pages must be a sequence of mapping objects",
            }
        )
        return {
            "ok": False,
            "cursor_loops": cursor_loops,
            "dropped_subissues": dropped_subissues,
            "duplicate_links": duplicate_links,
            "pages_checked": 0,
            "unique_count": 0,
            "expected_count": expected_total_clean,
            "issues": issues,
            "checked_at": _utc_now_iso(),
        }

    seen_cursors: set[str] = set()
    seen_numbers: dict[int, int] = {}
    seen_ids: dict[str, int] = {}
    reported_total: int | None = None
    pages_checked = 0

    for page_index, raw_page in enumerate(pages):
        pages_checked += 1
        if not isinstance(raw_page, Mapping):
            issues.append(
                {
                    "kind": "malformed_page",
                    "page_index": page_index,
                    "message": "page must be a mapping object",
                }
            )
            continue

        conn, unwrap_err = _unwrap_subissues_connection(raw_page)
        if conn is None:
            issues.append(
                {
                    "kind": "malformed_page",
                    "page_index": page_index,
                    "reason": unwrap_err,
                    "message": f"page missing valid subIssues connection ({unwrap_err})",
                }
            )
            continue

        if "totalCount" in conn and conn["totalCount"] is not None:
            tc = conn["totalCount"]
            if not _is_non_negative_int(tc):
                issues.append(
                    {
                        "kind": "invalid_total_count",
                        "page_index": page_index,
                        "value": tc,
                        "message": "totalCount must be a non-negative integer",
                    }
                )
            elif reported_total is None:
                reported_total = tc
            elif reported_total != tc:
                issues.append(
                    {
                        "kind": "conflicting_total_count",
                        "page_index": page_index,
                        "previous": reported_total,
                        "current": tc,
                        "message": "totalCount changed across pages",
                    }
                )

        page_info = conn.get("pageInfo")
        if page_info is not None:
            if not isinstance(page_info, Mapping):
                issues.append(
                    {
                        "kind": "invalid_page_info",
                        "page_index": page_index,
                        "message": "pageInfo must be a mapping object",
                    }
                )
            else:
                has_next = page_info.get("hasNextPage", False)
                end_cursor = page_info.get("endCursor")
                if not isinstance(has_next, bool):
                    issues.append(
                        {
                            "kind": "invalid_page_info",
                            "page_index": page_index,
                            "message": "pageInfo.hasNextPage must be a boolean",
                        }
                    )
                    has_next = False
                if has_next:
                    if not isinstance(end_cursor, str) or not end_cursor.strip():
                        loop_entry = {
                            "page_index": page_index,
                            "reason": "missing_or_blank_cursor",
                            "endCursor": end_cursor,
                        }
                        cursor_loops.append(loop_entry)
                        issues.append({"kind": "cursor_loop", **loop_entry})
                    else:
                        cursor = end_cursor.strip()
                        if cursor in seen_cursors:
                            loop_entry = {
                                "page_index": page_index,
                                "reason": "repeated_end_cursor",
                                "endCursor": cursor,
                            }
                            cursor_loops.append(loop_entry)
                            issues.append({"kind": "cursor_loop", **loop_entry})
                        else:
                            seen_cursors.add(cursor)
                elif isinstance(end_cursor, str) and end_cursor.strip():
                    seen_cursors.add(end_cursor.strip())

        nodes = conn.get("nodes")
        if not isinstance(nodes, list):
            issues.append(
                {
                    "kind": "invalid_nodes",
                    "page_index": page_index,
                    "message": "nodes must be a list",
                }
            )
            continue

        page_numbers: set[int] = set()
        page_ids: set[str] = set()

        for node_index, node in enumerate(nodes):
            if not isinstance(node, Mapping):
                drop_entry = {
                    "page_index": page_index,
                    "node_index": node_index,
                    "reason": "non_mapping_node",
                }
                dropped_subissues.append(drop_entry)
                issues.append({"kind": "dropped_subissue", **drop_entry})
                continue

            raw_num = node.get("number")
            valid_num = _is_positive_int(raw_num)
            if not valid_num:
                drop_entry = {
                    "page_index": page_index,
                    "node_index": node_index,
                    "reason": "invalid_or_missing_number",
                    "number": raw_num,
                }
                dropped_subissues.append(drop_entry)
                issues.append({"kind": "dropped_subissue", **drop_entry})
            else:
                num = int(raw_num)
                if num in page_numbers:
                    dup_entry = {
                        "page_index": page_index,
                        "node_index": node_index,
                        "field": "number",
                        "value": num,
                        "scope": "within_page",
                    }
                    duplicate_links.append(dup_entry)
                    issues.append({"kind": "duplicate_link", **dup_entry})
                elif num in seen_numbers:
                    dup_entry = {
                        "page_index": page_index,
                        "node_index": node_index,
                        "field": "number",
                        "value": num,
                        "scope": "cross_page",
                        "first_page_index": seen_numbers[num],
                    }
                    duplicate_links.append(dup_entry)
                    issues.append({"kind": "duplicate_link", **dup_entry})
                else:
                    seen_numbers[num] = page_index
                page_numbers.add(num)

            id_present = "id" in node
            if id_present or require_id:
                raw_id = node.get("id")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    drop_entry = {
                        "page_index": page_index,
                        "node_index": node_index,
                        "reason": "missing_or_blank_id",
                        "id": raw_id,
                    }
                    dropped_subissues.append(drop_entry)
                    issues.append({"kind": "dropped_subissue", **drop_entry})
                else:
                    node_id = raw_id.strip()
                    if node_id in page_ids:
                        dup_entry = {
                            "page_index": page_index,
                            "node_index": node_index,
                            "field": "id",
                            "value": node_id,
                            "scope": "within_page",
                        }
                        duplicate_links.append(dup_entry)
                        issues.append({"kind": "duplicate_link", **dup_entry})
                    elif node_id in seen_ids:
                        dup_entry = {
                            "page_index": page_index,
                            "node_index": node_index,
                            "field": "id",
                            "value": node_id,
                            "scope": "cross_page",
                            "first_page_index": seen_ids[node_id],
                        }
                        duplicate_links.append(dup_entry)
                        issues.append({"kind": "duplicate_link", **dup_entry})
                    else:
                        seen_ids[node_id] = page_index
                    page_ids.add(node_id)

    unique_count = len(seen_numbers)
    expected_count = expected_total_clean if expected_total_clean is not None else reported_total
    if expected_count is not None and unique_count != expected_count:
        drop_entry = {
            "reason": "total_count_mismatch",
            "expected": expected_count,
            "actual": unique_count,
            "missing_count": max(0, expected_count - unique_count),
        }
        dropped_subissues.append(drop_entry)
        issues.append({"kind": "dropped_subissue", **drop_entry})

    ok = not (cursor_loops or dropped_subissues or duplicate_links or issues)
    return {
        "ok": ok,
        "cursor_loops": cursor_loops,
        "dropped_subissues": dropped_subissues,
        "duplicate_links": duplicate_links,
        "pages_checked": pages_checked,
        "unique_count": unique_count,
        "expected_count": expected_count,
        "issues": issues,
        "checked_at": _utc_now_iso(),
    }


def verify_subissues_connection(
    connection: Mapping[str, Any],
    *,
    expected_total: int | None = None,
    require_id: bool = False,
) -> dict[str, Any]:
    """Verify integrity of a single GraphQL ``subIssues`` connection or wrapped response."""
    return verify_subissues_pagination(
        [connection],
        expected_total=expected_total,
        require_id=require_id,
    )
