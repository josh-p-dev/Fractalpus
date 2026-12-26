"""Paginated GraphQL issue and sub-issue fetchers for gh_board."""

from __future__ import annotations

from collections import deque
import sys
from typing import Any
import warnings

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
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
        raise ValueError(f"issue_number must be a positive integer, got {issue_number!r}")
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
    page_limit = max(0, int(max_pages))

    while queue:
        current_num = queue.popleft()
        is_root = current_num == root_num
        after: str | None = None
        for page_idx in range(page_limit):
            resp = run_gql(
                query,
                {
                    "owner": owner,
                    "name": name,
                    "number": int(current_num),
                    "after": after,
                },
            )
            repo_node = ((resp or {}).get("data") or {}).get("repository") if isinstance(resp, dict) else None
            issue_node = (repo_node or {}).get("issue") if isinstance(repo_node, dict) else None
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
            for node in conn.get("nodes") or []:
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
            page_info = conn.get("pageInfo") or {}
            if not isinstance(page_info, dict) or not page_info.get("hasNextPage"):
                break
            end_cursor = page_info.get("endCursor")
            if not end_cursor:
                break
            after = str(end_cursor)

    return {
        "repo": repo,
        "number": root_num,
        "state": root_state,
        "title": root_title,
        "sub_issues": sub_issues,
    }


def fetch_paginated_subissues(
    repo: str,
    issue_number: int,
    *,
    page_size: int = 100,
    max_pages: int = 20,
    gql=None,
) -> list[dict[str, Any]]:
    """Walk repository.issue(number).subIssues via GraphQL cursor pagination."""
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
    for _ in range(max(0, int(max_pages))):
        resp = run_gql(
            query,
            {
                "owner": owner,
                "name": name,
                "number": int(issue_number),
                "first": int(page_size),
                "after": after,
            },
        )
        repo_node = ((resp or {}).get("data") or {}).get("repository") if isinstance(resp, dict) else None
        issue_node = (repo_node or {}).get("issue") if isinstance(repo_node, dict) else None
        conn = (issue_node or {}).get("subIssues") if isinstance(issue_node, dict) else None
        if not isinstance(conn, dict):
            break
        for node in conn.get("nodes") or []:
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
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        end_cursor = page_info.get("endCursor")
        if not end_cursor:
            break
        after = str(end_cursor)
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
    limit = max(0, int(max_pages))
    state_list = [str(s).strip().upper() for s in states]
    for _ in range(limit):
        resp = run_gql(
            query,
            {
                "owner": owner,
                "name": name,
                "first": int(page_size),
                "after": after,
                "states": state_list,
            },
        )
        pages_fetched += 1
        repo_node = ((resp or {}).get("data") or {}).get("repository") if isinstance(resp, dict) else None
        conn = (repo_node or {}).get("issues") if isinstance(repo_node, dict) else None
        if not isinstance(conn, dict):
            break
        for node in conn.get("nodes") or []:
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
        page_info = conn.get("pageInfo") or {}
        raw_cursor = page_info.get("endCursor")
        end_cursor = str(raw_cursor) if raw_cursor else None
        if not page_info.get("hasNextPage"):
            break
        if not end_cursor:
            break
        if pages_fetched >= limit:
            truncated = True
            msg = (
                f"fetch_paginated_issues({repo}) truncated at max_pages={limit} with hasNextPage=True "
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
