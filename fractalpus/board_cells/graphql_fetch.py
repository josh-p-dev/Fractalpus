"""Paginated GraphQL issue and sub-issue fetchers for gh_board."""

from __future__ import annotations

import sys
import warnings
from collections import deque
from typing import Any

from ._common import _facade_attr, _split_repo_owner_name, graphql


def _resolve(name: str, default: Any = None) -> Any:
    """Resolve a symbol from the gh_board facade first, then default, then sibling cells."""
    fn = _facade_attr(name, None)
    if fn is not None:
        return fn
    if default is not None:
        return default
    from . import resolve_symbol

    return resolve_symbol(name)


def _require_positive_int_arg(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _validate_graphql_response(resp: Any, context: str) -> dict[str, Any]:
    if not isinstance(resp, dict):
        raise TypeError(
            f"GraphQL response for {context} must be a dict, got {type(resp).__name__}"
        )
    errors = resp.get("errors")
    if errors:
        raise RuntimeError(f"GraphQL errors for {context}: {errors!r}")
    return resp


def _extract_conn_nodes(conn: dict[str, Any], context: str) -> list[Any]:
    raw_nodes = conn.get("nodes")
    if raw_nodes is None:
        return []
    if not isinstance(raw_nodes, list):
        raise TypeError(
            f"GraphQL nodes for {context} must be a list, got {type(raw_nodes).__name__}"
        )
    return raw_nodes


def _extract_page_info(conn: dict[str, Any], context: str) -> tuple[bool, str | None]:
    raw_page_info = conn.get("pageInfo")
    if raw_page_info is None:
        return False, None
    if not isinstance(raw_page_info, dict):
        raise TypeError(
            f"GraphQL pageInfo for {context} must be a dict, got {type(raw_page_info).__name__}"
        )
    has_next = bool(raw_page_info.get("hasNextPage"))
    raw_cursor = raw_page_info.get("endCursor")
    end_cursor = str(raw_cursor).strip() if isinstance(raw_cursor, str) else ""
    if has_next and not end_cursor:
        raise RuntimeError(
            f"GraphQL pagination for {context} reported hasNextPage=True with missing/blank endCursor"
        )
    return has_next, (end_cursor or None)


def fetch_issue_subissues(
    repo: str,
    issue_number: int,
    *,
    recursive: bool = True,
    gql=None,
    max_pages: int = 20,
) -> dict[str, Any]:
    """Fetch an issue and its native sub-issues via paginated GraphQL queries.

    When ``recursive=True`` (default), traverses nested OPEN sub-issues via BFS
    with cycle and diamond-DAG guards. When ``recursive=False``, returns only
    direct sub-issues of ``issue_number`` (still fully paginated).
    """
    _require_positive_int_arg(issue_number, "issue_number")
    page_limit = _require_positive_int_arg(max_pages, "max_pages")
    owner, name = _facade_attr("_split_repo_owner_name", _split_repo_owner_name)(repo)
    run_gql = gql or _facade_attr("graphql", graphql)
    parse_pos = _resolve("_parse_positive_int")
    query = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      number
      state
      title
      subIssues(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { number state title }
      }
    }
  }
}
""".strip()

    root_num = int(issue_number)
    root_state = "OPEN"
    root_title = ""
    sub_issues: list[dict[str, Any]] = []
    visited: set[int] = {root_num}
    seen_subissues: set[int] = {root_num}
    queue: deque[int] = deque([root_num])
    truncated = False

    while queue:
        current_num = queue.popleft()
        is_root = current_num == root_num
        after: str | None = None
        ctx = f"fetch_issue_subissues({repo}#{current_num})"
        for page_idx in range(page_limit):
            resp = _validate_graphql_response(
                run_gql(
                    query,
                    {
                        "owner": owner,
                        "name": name,
                        "number": int(current_num),
                        "after": after,
                    },
                ),
                ctx,
            )
            data_node = resp.get("data")
            repo_node = data_node.get("repository") if isinstance(data_node, dict) else None
            issue_node = repo_node.get("issue") if isinstance(repo_node, dict) else None
            if not isinstance(issue_node, dict):
                if is_root and page_idx == 0:
                    raise RuntimeError(f"Issue #{issue_number} not found in {repo}")
                break
            if is_root and page_idx == 0:
                parsed_root = parse_pos(issue_node.get("number"))
                root_num = parsed_root if parsed_root is not None else int(issue_number)
                root_state = str(issue_node.get("state") or "OPEN").strip().upper() or "OPEN"
                root_title = str(issue_node.get("title") or "")
            conn = issue_node.get("subIssues")
            if not isinstance(conn, dict):
                break
            for node in _extract_conn_nodes(conn, ctx):
                if not isinstance(node, dict):
                    continue
                num = parse_pos(node.get("number"))
                if num is None:
                    continue
                state_str = str(node.get("state") or "OPEN").strip().upper() or "OPEN"
                title_str = str(node.get("title") or "")
                if num not in seen_subissues:
                    seen_subissues.add(num)
                    sub_issues.append({
                        "number": num,
                        "state": state_str,
                        "title": title_str,
                    })
                if recursive and state_str != "CLOSED" and num not in visited:
                    visited.add(num)
                    queue.append(num)
            has_next, end_cursor = _extract_page_info(conn, ctx)
            if not has_next:
                break
            if page_idx + 1 >= page_limit:
                truncated = True
                msg = (
                    f"{ctx} truncated at max_pages={page_limit} with hasNextPage=True "
                    f"(fetched {len(sub_issues)} sub-issues, end_cursor={end_cursor!r})."
                )
                warnings.warn(msg, RuntimeWarning, stacklevel=2)
                print(f"WARNING: {msg}", file=sys.stderr)
                break
            after = end_cursor

    result: dict[str, Any] = {
        "repo": repo,
        "number": root_num,
        "state": root_state,
        "title": root_title,
        "sub_issues": sub_issues,
    }
    if truncated:
        result["truncated"] = True
    return result


def fetch_paginated_subissues(
    repo: str,
    issue_number: int,
    *,
    page_size: int = 100,
    max_pages: int = 20,
    gql=None,
) -> list[dict[str, Any]]:
    """Walk repository.issue(number).subIssues via GraphQL cursor pagination."""
    _require_positive_int_arg(issue_number, "issue_number")
    page_limit = _require_positive_int_arg(max_pages, "max_pages")
    owner, name = _facade_attr("_split_repo_owner_name", _split_repo_owner_name)(repo)
    run_gql = gql or _facade_attr("graphql", graphql)
    parse_pos = _resolve("_parse_positive_int")
    query = (
        "query($owner: String!, $name: String!, $number: Int!, $first: Int!, $after: String) {"
        " repository(owner: $owner, name: $name) {"
        "  issue(number: $number) {"
        "   subIssues(first: $first, after: $after) {"
        "    pageInfo { hasNextPage endCursor }"
        "    nodes { number state }"
        "   }"
        "  }"
        " }"
        "}"
    )
    results: list[dict[str, Any]] = []
    seen: set[int] = set()
    after: str | None = None
    ctx = f"fetch_paginated_subissues({repo}#{issue_number})"
    for page_idx in range(page_limit):
        resp = _validate_graphql_response(
            run_gql(
                query,
                {
                    "owner": owner,
                    "name": name,
                    "number": int(issue_number),
                    "first": int(page_size),
                    "after": after,
                },
            ),
            ctx,
        )
        data_node = resp.get("data")
        repo_node = data_node.get("repository") if isinstance(data_node, dict) else None
        issue_node = repo_node.get("issue") if isinstance(repo_node, dict) else None
        conn = issue_node.get("subIssues") if isinstance(issue_node, dict) else None
        if not isinstance(conn, dict):
            break
        for node in _extract_conn_nodes(conn, ctx):
            if not isinstance(node, dict):
                continue
            num = parse_pos(node.get("number"))
            if num is None or num in seen:
                continue
            seen.add(num)
            results.append({
                "number": num,
                "state": str(node.get("state") or "OPEN").strip().upper(),
            })
        has_next, end_cursor = _extract_page_info(conn, ctx)
        if not has_next:
            break
        if page_idx + 1 >= page_limit:
            msg = (
                f"{ctx} truncated at max_pages={page_limit} with hasNextPage=True "
                f"(fetched {len(results)} sub-issues, end_cursor={end_cursor!r})."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            print(f"WARNING: {msg}", file=sys.stderr)
            break
        after = end_cursor
    return results


def _normalize_graphql_issue(
    node: dict[str, Any],
    repo: str,
    *,
    page_size: int = 100,
    max_pages: int = 20,
    gql=None,
) -> dict[str, Any]:
    parse_pos = _resolve("_parse_positive_int")
    num = parse_pos(node.get("number"))
    raw_labels = node.get("labels")
    label_items = raw_labels.get("nodes") or [] if isinstance(raw_labels, dict) else (raw_labels or [])
    labels: list[dict[str, str]] = []
    for lb in label_items:
        name = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(name, str) and name.strip():
            labels.append({"name": name.strip()})

    raw_parent = node.get("parent")
    parent_num = parse_pos(raw_parent.get("number")) if isinstance(raw_parent, dict) else parse_pos(raw_parent)
    parent: dict[str, int] | None = {"number": parent_num} if parent_num is not None else None

    raw_subs = node.get("subIssues")
    sub_issues: list[dict[str, Any]] = []
    if isinstance(raw_subs, dict):
        page_info = raw_subs.get("pageInfo") or {}
        if page_info.get("hasNextPage") and num is not None:
            sub_issues = _facade_attr("fetch_paginated_subissues", fetch_paginated_subissues)(
                repo,
                num,
                page_size=page_size,
                max_pages=max_pages,
                gql=gql,
            )
        else:
            seen_subs: set[int] = set()
            for sn in raw_subs.get("nodes") or []:
                if not isinstance(sn, dict):
                    continue
                snum = parse_pos(sn.get("number"))
                if snum is None or snum in seen_subs:
                    continue
                seen_subs.add(snum)
                sub_issues.append({
                    "number": snum,
                    "state": str(sn.get("state") or "OPEN").strip().upper(),
                })
    elif isinstance(raw_subs, list):
        sub_issues = _resolve("_extract_issue_subissues")(node)

    raw_comments = node.get("comments")
    comment_nodes = (
        raw_comments.get("nodes") or []
        if isinstance(raw_comments, dict)
        else (raw_comments if isinstance(raw_comments, list) else [])
    )
    comments = [
        {"body": str(c.get("body") or "")}
        for c in comment_nodes
        if isinstance(c, dict)
    ]

    return {
        "number": num,
        "title": str(node.get("title") or ""),
        "body": str(node.get("body") or ""),
        "state": str(node.get("state") or "OPEN").strip().upper(),
        "url": str(node.get("url") or ""),
        "createdAt": str(node.get("createdAt") or ""),
        "updatedAt": str(node.get("updatedAt") or ""),
        "labels": labels,
        "parent": parent,
        "subIssues": sub_issues,
        "comments": comments,
    }


def fetch_paginated_issues(
    repo: str,
    *,
    states: tuple[str, ...] = ("OPEN",),
    page_size: int = 100,
    max_pages: int = 20,
    return_meta: bool = False,
    gql=None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Walk repository.issues via GraphQL cursor pagination and normalize each node."""
    owner, name = _facade_attr("_split_repo_owner_name", _split_repo_owner_name)(repo)
    run_gql = gql or _facade_attr("graphql", graphql)
    normalize_fn = _facade_attr("_normalize_graphql_issue", _normalize_graphql_issue)
    query = (
        "query($owner: String!, $name: String!, $first: Int!, $after: String, $states: [IssueState!]) {"
        " repository(owner: $owner, name: $name) {"
        "  issues(first: $first, after: $after, states: $states) {"
        "   pageInfo { hasNextPage endCursor }"
        "   nodes {"
        "    number title body state url createdAt updatedAt"
        "    labels(first: 100) { nodes { name } }"
        "    parent { number }"
        "    subIssues(first: 100) { pageInfo { hasNextPage endCursor } nodes { number state } }"
        "    comments(last: 50) { nodes { body } }"
        "   }"
        "  }"
        " }"
        "}"
    )
    results: list[dict[str, Any]] = []
    after: str | None = None
    end_cursor: str | None = None
    pages_fetched = 0
    truncated = False
    limit = _require_positive_int_arg(max_pages, "max_pages")
    state_list = [str(s).strip().upper() for s in states]
    ctx = f"fetch_paginated_issues({repo})"
    for _ in range(limit):
        resp = _validate_graphql_response(
            run_gql(
                query,
                {
                    "owner": owner,
                    "name": name,
                    "first": int(page_size),
                    "after": after,
                    "states": state_list,
                },
            ),
            ctx,
        )
        pages_fetched += 1
        data_node = resp.get("data")
        repo_node = data_node.get("repository") if isinstance(data_node, dict) else None
        conn = repo_node.get("issues") if isinstance(repo_node, dict) else None
        if not isinstance(conn, dict):
            break
        for node in _extract_conn_nodes(conn, ctx):
            if not isinstance(node, dict):
                continue
            results.append(
                normalize_fn(
                    node,
                    repo,
                    page_size=page_size,
                    max_pages=max_pages,
                    gql=run_gql,
                )
            )
        has_next, end_cursor = _extract_page_info(conn, ctx)
        if not has_next:
            break
        if pages_fetched >= limit:
            truncated = True
            msg = (
                f"{ctx} truncated at max_pages={limit} with hasNextPage=True "
                f"(fetched {len(results)} issues, end_cursor={end_cursor!r})."
            )
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
            print(f"WARNING: {msg}", file=sys.stderr)
            break
        after = end_cursor
    if return_meta:
        return {
            "issues": results,
            "truncated": truncated,
            "pages_fetched": pages_fetched,
            "end_cursor": end_cursor,
        }
    return results


def verify_fetch_backpressure(
    events: list[dict[str, Any]],
    *,
    policy: dict[str, Any] | None = None,
    jitter_tolerance: float = 0.05,
) -> dict[str, Any]:
    """Read-only helper delegating GraphQL retry/backpressure checks to the verifier."""
    from .graphql_fetch_backpressure_verifier import verify_graphql_fetch_backpressure

    return verify_graphql_fetch_backpressure(
        events,
        policy=policy,
        jitter_tolerance=jitter_tolerance,
    )
