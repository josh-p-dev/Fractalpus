"""Native GitHub sub-issue linking and parent/child enrichment for gh_board."""

from __future__ import annotations

import argparse
import json
from typing import Any

from ._common import _facade_attr, graphql, resolve_repo, run_gh


def _resolve(name: str, default: Any = None) -> Any:
    """Resolve a symbol from the gh_board facade first, then default, then sibling cells."""
    fn = _facade_attr(name, None)
    if fn is not None:
        return fn
    if default is not None:
        return default
    from . import resolve_symbol

    return resolve_symbol(name)


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _require_repo(repo: Any) -> str:
    if not isinstance(repo, str):
        raise ValueError("repo must be a non-empty 'owner/name' string")
    parts = [p.strip() for p in repo.strip().split("/")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError("repo must be a non-empty 'owner/name' string")
    return f"{parts[0]}/{parts[1]}"


def build_add_subissue_mutation(
    parent_node_id: str,
    child_node_id: str,
    *,
    replace_parent: bool = False,
) -> dict[str, Any]:
    parent_id = _require_non_empty_str(parent_node_id, "parent_node_id")
    child_id = _require_non_empty_str(child_node_id, "child_node_id")
    if parent_id == child_id:
        raise ValueError("parent_node_id and child_node_id must not be equal (self-linking is not allowed)")
    replace_literal = "true" if replace_parent else "false"
    return {
        "query": (
            "mutation($parentId: ID!, $childId: ID!) {"
            f" addSubIssue(input: {{issueId: $parentId, subIssueId: $childId, replaceParent: {replace_literal}}}) {{"
            " issue { number } subIssue { number } } }"
        ),
        "variables": {"parentId": parent_id, "childId": child_id},
    }


def _get_issue_node(repo: str, num: int) -> dict[str, Any]:
    clean_repo = _require_repo(repo)
    clean_num = _require_positive_int(num, "num")
    run_gh_fn = _facade_attr("run_gh", run_gh)
    parsed = json.loads(run_gh_fn(["issue", "view", str(clean_num), "-R", clean_repo, "--json", "id,number,title,labels,url"]))
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object for issue #{clean_num} in {clean_repo}")
    node_id = parsed.get("id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise ValueError(f"Issue #{clean_num} in {clean_repo} is missing a non-empty string 'id'")
    number = parsed.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise ValueError(f"Issue #{clean_num} in {clean_repo} is missing a positive integer 'number'")
    return parsed


def _is_subissue_parent_conflict_error(message: str) -> bool:
    low = (message or "").lower()
    return "already has a parent" in low or "duplicate sub-issues" in low


def _fetch_child_parent_info(
    parent_node_id: str,
    child_node_id: str,
    *,
    gql=None,
) -> tuple[int | None, str | None]:
    run_gql = gql or _facade_attr("graphql", graphql)
    query = (
        "query($parentId: ID!, $childId: ID!) {"
        " parentNode: node(id: $parentId) { ... on Issue { id number } }"
        " childNode: node(id: $childId) { ... on Issue { parent { id number } } }"
        " }"
    )
    try:
        data = run_gql(query, {"parentId": parent_node_id, "childId": child_node_id})
    except RuntimeError as exc:
        if _facade_attr("_is_subissue_parent_conflict_error", _is_subissue_parent_conflict_error)(str(exc)):
            return (None, None)
        raise
    if not isinstance(data, dict) or data.get("errors"):
        return (None, None)
    inner = data.get("data") or {}
    if not isinstance(inner, dict):
        return (None, None)
    node = inner.get("childNode") or inner.get("node")
    if not isinstance(node, dict):
        return (None, None)
    parent = node.get("parent")
    if not isinstance(parent, dict):
        return (None, None)
    parent_number = _resolve("_parse_positive_int")(parent.get("number"))
    raw_parent_id = parent.get("id")
    parent_id = str(raw_parent_id).strip() if isinstance(raw_parent_id, str) and raw_parent_id.strip() else None
    return (parent_number, parent_id)


def _fetch_child_parent_number(parent_node_id: str, child_node_id: str, *, gql=None) -> int | None:
    parent_number, _parent_id = _fetch_child_parent_info(
        parent_node_id,
        child_node_id,
        gql=gql,
    )
    return parent_number


def link_subissue(
    parent_node_id: str,
    child_node_id: str,
    *,
    epic_number: int,
    child_number: int,
    replace_parent: bool = False,
    gql=None,
) -> dict[str, Any]:
    """Link child to parent via addSubIssue, verifying parentage on conflict errors."""
    parent_id = _require_non_empty_str(parent_node_id, "parent_node_id")
    child_id = _require_non_empty_str(child_node_id, "child_node_id")
    if parent_id == child_id:
        raise ValueError("parent_node_id and child_node_id must not be equal (self-linking is not allowed)")
    clean_epic = _require_positive_int(epic_number, "epic_number")
    clean_child = _require_positive_int(child_number, "child_number")
    if clean_epic == clean_child:
        raise ValueError("epic_number and child_number must not be equal (self-linking is not allowed)")
    run_gql = gql or _facade_attr("graphql", graphql)
    mut = _facade_attr("build_add_subissue_mutation", build_add_subissue_mutation)(
        parent_id,
        child_id,
        replace_parent=replace_parent,
    )
    is_conflict = _facade_attr("_is_subissue_parent_conflict_error", _is_subissue_parent_conflict_error)
    err_msg = ""
    try:
        resp = run_gql(mut["query"], mut["variables"])
    except RuntimeError as exc:
        err_msg = str(exc)
        if replace_parent or not is_conflict(err_msg):
            raise
    else:
        if isinstance(resp, dict) and resp.get("errors"):
            err_msg = "; ".join(
                str(e.get("message", "")) if isinstance(e, dict) else str(e)
                for e in resp["errors"]
            )
            if replace_parent or not is_conflict(err_msg):
                raise RuntimeError(f"GraphQL error: {err_msg}")
        else:
            return {"linked": True, "already_linked": False}

    fetch_info = _facade_attr("_fetch_child_parent_info", None)
    if fetch_info is not None:
        existing_parent_number, existing_parent_id = fetch_info(
            parent_id,
            child_id,
            gql=run_gql,
        )
    else:
        facade_fetch_num = _facade_attr("_fetch_child_parent_number", None)
        if facade_fetch_num is not None and facade_fetch_num is not _fetch_child_parent_number:
            existing_parent_number = facade_fetch_num(
                parent_id,
                child_id,
                gql=run_gql,
            )
            existing_parent_id = None
        else:
            existing_parent_number, existing_parent_id = _fetch_child_parent_info(
                parent_id,
                child_id,
                gql=run_gql,
            )

    if existing_parent_id is not None and existing_parent_id != parent_id:
        raise RuntimeError(
            f"Issue #{clean_child} already belongs to parent node {existing_parent_id} "
            f"(requested parent node {parent_id}, #{clean_epic}); "
            "pass --replace-parent to reparent."
        )
    if existing_parent_number is not None and existing_parent_number != clean_epic:
        raise RuntimeError(
            f"Issue #{clean_child} already belongs to parent #{existing_parent_number} "
            f"(requested #{clean_epic}); pass --replace-parent to reparent."
        )
    return {"linked": True, "already_linked": True}


def cmd_link(args: argparse.Namespace) -> int:
    repo = _facade_attr("resolve_repo", resolve_repo)(args.repo)
    get_node = _facade_attr("_get_issue_node", _get_issue_node)
    parent = get_node(repo, args.epic)
    child = get_node(repo, args.issue)
    link_res = _facade_attr("link_subissue", link_subissue)(
        parent["id"],
        child["id"],
        epic_number=args.epic,
        child_number=args.issue,
        replace_parent=bool(getattr(args, "replace_parent", False)),
    )
    payload: dict[str, Any] = {
        "repo": repo,
        "epic": args.epic,
        "sub_issue": args.issue,
        "linked": True,
    }
    if link_res.get("already_linked"):
        payload["already_linked"] = True
    print(json.dumps(payload))
    return 0


def _extract_issue_parent_number(issue: dict[str, Any]) -> int | None:
    parse_pos = _resolve("_parse_positive_int")
    for key in ("parent_issue", "parent", "parentIssue"):
        val = issue.get(key)
        if isinstance(val, dict):
            num = parse_pos(val.get("number"))
            if num is not None:
                return num
        else:
            num = parse_pos(val)
            if num is not None:
                return num
    return None


def _extract_issue_subissues(issue: dict[str, Any]) -> list[dict[str, Any]]:
    raw = issue.get("subIssues")
    if isinstance(raw, dict):
        items = raw.get("nodes") or []
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    parse_pos = _resolve("_parse_positive_int")
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in items:
        if isinstance(item, dict):
            num = parse_pos(item.get("number"))
            state = str(item.get("state") or "").strip().upper()
        else:
            num = parse_pos(item)
            state = ""
        if num is not None and num not in seen:
            seen.add(num)
            out.append({"number": num, "state": state})
    return out


def fetch_native_parent_links(
    repo: str,
    issue_numbers: list[int],
    *,
    runner=None,
) -> dict[int, int]:
    """Batch-resolve GitHub native sub-issue parent links via GraphQL with graceful fallback."""
    parts = [p.strip() for p in str(repo or "").split("/")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return {}
    owner, name = parts
    parse_pos = _resolve("_parse_positive_int")
    nums = sorted({n for n in (parse_pos(x) for x in issue_numbers) if n is not None})
    if not nums:
        return {}
    run = runner or _facade_attr("run_gh", run_gh)
    parents: dict[int, int] = {}
    for start in range(0, len(nums), 50):
        chunk = nums[start:start + 50]
        fields = " ".join(f"i_{n}: issue(number: {n}) {{ parent {{ number }} }}" for n in chunk)
        query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
        payload = json.dumps({"query": query, "variables": {"owner": owner, "name": name}})
        try:
            raw = run(["api", "graphql", "--input", "-"], stdin_text=payload)
            data = json.loads(raw) if raw else {}
        except Exception:
            # Fail soft when offline, on older gh, or with mock runners that only stub list commands.
            continue
        repo_node = (data.get("data") or {}).get("repository") if isinstance(data, dict) else None
        if not isinstance(repo_node, dict):
            continue
        for n in chunk:
            node = repo_node.get(f"i_{n}")
            if not isinstance(node, dict):
                continue
            parent_node = node.get("parent")
            if isinstance(parent_node, dict):
                parent_num = parse_pos(parent_node.get("number"))
                if parent_num is not None:
                    parents[n] = parent_num
    return parents


def fetch_native_subissues(
    repo: str,
    issue_numbers: list[int],
    *,
    runner=None,
) -> dict[int, list[dict[str, Any]]]:
    """Batch-resolve GitHub native sub-issues via GraphQL with graceful fallback."""
    parts = [p.strip() for p in str(repo or "").split("/")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return {}
    owner, name = parts
    parse_pos = _resolve("_parse_positive_int")
    nums = sorted({n for n in (parse_pos(x) for x in issue_numbers) if n is not None})
    if not nums:
        return {}
    run = runner or _facade_attr("run_gh", run_gh)
    subissues_by_issue: dict[int, list[dict[str, Any]]] = {}
    for start in range(0, len(nums), 50):
        chunk = nums[start:start + 50]
        fields = " ".join(
            f"i_{n}: issue(number: {n}) {{ subIssues(first: 100) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ number state }} }} }}"
            for n in chunk
        )
        query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
        payload = json.dumps({"query": query, "variables": {"owner": owner, "name": name}})
        try:
            raw = run(["api", "graphql", "--input", "-"], stdin_text=payload)
            data = json.loads(raw) if raw else {}
        except Exception:
            # Fail soft when offline, on older gh, or with mock runners that only stub list commands.
            continue
        repo_node = (data.get("data") or {}).get("repository") if isinstance(data, dict) else None
        if not isinstance(repo_node, dict):
            continue
        for n in chunk:
            node = repo_node.get(f"i_{n}")
            if not isinstance(node, dict):
                continue
            conn = node.get("subIssues")
            if not isinstance(conn, dict):
                continue
            page_info = conn.get("pageInfo") if isinstance(conn.get("pageInfo"), dict) else {}
            raw_nodes = conn.get("nodes") if isinstance(conn.get("nodes"), list) else []
            normalized: list[dict[str, Any]] = []
            seen: set[int] = set()
            for sn in raw_nodes:
                if not isinstance(sn, dict):
                    continue
                snum = parse_pos(sn.get("number"))
                if snum is None or snum in seen:
                    continue
                seen.add(snum)
                normalized.append({
                    "number": snum,
                    "state": str(sn.get("state") or "OPEN").strip().upper(),
                })
            if page_info.get("hasNextPage") and runner is None:
                try:
                    full_list = _resolve("fetch_paginated_subissues")(repo, n)
                    if full_list:
                        normalized = full_list
                except Exception:
                    pass
            if normalized:
                subissues_by_issue[n] = normalized
    return subissues_by_issue


def _enrich_native_parent_links(
    repo: str,
    issues: list[dict[str, Any]],
    *,
    runner=None,
) -> list[dict[str, Any]]:
    """Attach native GitHub parent numbers for open L2 leaves/epics and subIssues for open mega-epics."""
    label_names_fn = _resolve("_label_names")
    has_mega_fn = _resolve("_has_mega_epic_label")
    is_container_fn = _resolve("is_container_issue")
    has_parent_epic_fn = _resolve("_issue_has_parent_epic")
    parse_pos = _resolve("_parse_positive_int")
    extract_parent_fn = _facade_attr("_extract_issue_parent_number", _extract_issue_parent_number)

    has_open_mega_epic = any(
        isinstance(issue, dict)
        and str(issue.get("state") or "OPEN").strip().upper() == "OPEN"
        and has_mega_fn(label_names_fn(issue))
        for issue in issues
    )
    candidate_nums: list[int] = []
    mega_nums: list[int] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        if state != "OPEN":
            continue
        lower_set = {lb.lower() for lb in label_names_fn(issue)}
        num = parse_pos(issue.get("number"))
        if "type:mega-epic" in lower_set:
            if num is not None and not issue.get("subIssues"):
                mega_nums.append(num)
            continue
        is_l2_leaf = "level:l2" in lower_set and not is_container_fn(lower_set)
        is_epic_for_mega = has_open_mega_epic and "type:epic" in lower_set
        if is_l2_leaf and not has_parent_epic_fn(issue):
            pass
        elif is_epic_for_mega and extract_parent_fn(issue) is None:
            pass
        else:
            continue
        if num is not None:
            candidate_nums.append(num)
    if not candidate_nums and not mega_nums:
        return issues
    fetch_parents = _facade_attr("fetch_native_parent_links", fetch_native_parent_links)
    fetch_subs = _facade_attr("fetch_native_subissues", fetch_native_subissues)
    parent_map = fetch_parents(repo, candidate_nums, runner=runner) if candidate_nums else {}
    subissues_map = fetch_subs(repo, mega_nums, runner=runner) if mega_nums else {}
    if not parent_map and not subissues_map:
        return issues
    enriched: list[dict[str, Any]] = []
    for issue in issues:
        if isinstance(issue, dict):
            num = parse_pos(issue.get("number"))
            copy = None
            if num is not None and num in parent_map and extract_parent_fn(issue) is None:
                copy = dict(issue)
                copy["parent"] = {"number": parent_map[num]}
            if num is not None and num in subissues_map and not issue.get("subIssues"):
                if copy is None:
                    copy = dict(issue)
                copy["subIssues"] = subissues_map[num]
            if copy is not None:
                enriched.append(copy)
                continue
        enriched.append(issue)
    return enriched


def verify_subissues_sync(
    pages: Any,
    *,
    expected_total: int | None = None,
    require_id: bool = False,
) -> dict[str, Any]:
    """Read-only helper delegating paginated subIssues verification to subissues_sync_verifier."""
    from .subissues_sync_verifier import verify_subissues_pagination

    return verify_subissues_pagination(
        pages,
        expected_total=expected_total,
        require_id=require_id,
    )
