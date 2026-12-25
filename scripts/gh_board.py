"""Portable Jira-grade GitHub Issues, Native Sub-Issues (Epics) & Projects v2 CLI for Fractalpus.

Zero hardcoded repository or project names! Resolves repository in order:
  1. `--repo owner/name`
  2. `config_loader` (`.ops/fractalpus.json` -> `github.repo`, or legacy `.ops/ORG_CONFIG.json`)
  3. `gh repo view --json nameWithOwner`

Capabilities:
  - `bootstrap` (alias: `bootstrap-labels`): Idempotently stamp standard Fractalpus Jira labels
    (`type:*`, `priority:*`, `level:*`, `status:*`, `harness:*`, plus configured `github.labels`
    and optional `github.area_labels`).
  - `create`: Create an Epic or Ticket, optionally attach native GitHub `issueType`, link to parent
    `--epic <num>` via GraphQL `addSubIssue`, and add to GitHub Project v2 if configured.
  - `link`: Wire existing child ticket `#M` as a native GitHub sub-issue of Epic `#N`.
  - `transition`: Atomically swap `status:*` labels (`ready` | `in-progress` | `in-review` |
    `blocked` | `blocked-decision` | `blocked-compute`), optionally post shift note.
  - `comment`: Post a receipt or status comment on an issue (`--body` or `--body-file`).
  - `close`: Strip stale `status:*` labels, post merged PR/SHA receipt comment, and close a finished issue.
  - `board`: Render a high-SNR JSON or Markdown roll-up of active Epics, child tickets, and Board gates.
  - `audit`: Detect board drift & orphans (stale in-progress, merged-PR unclosed issues, missing level
    labels, orphan L2 sub-issues, status conflicts) with exact remediation commands and `--strict` gate.
"""
from __future__ import annotations

import argparse
from collections import deque
import contextlib
import datetime as _dt
import fnmatch
from functools import lru_cache
import importlib.util
import io
import json
import pathlib
import re
import subprocess
import sys
from typing import Any
import warnings

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parent


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = _THIS_DIR / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


_load_sibling_module = _load_sibling_loader().load_sibling_module


def _load_local_module(mod_name: str, file_path: pathlib.Path) -> Any:
    """Load a module from an explicit file path without mutating sys.path."""
    return _load_sibling_module(file_path.stem, base_dir=file_path.parent, cache_name=mod_name)


config_loader = _load_local_module("config_loader", _THIS_DIR / "config_loader.py")
try:
    from fractalpus import roadmap_sync  # noqa: E402
except ImportError:
    roadmap_sync = _load_local_module(
        "fractalpus.roadmap_sync",
        _REPO_ROOT / "fractalpus" / "roadmap_sync.py",
    )

STANDARD_LABELS: tuple[tuple[str, str, str], ...] = (
    ("type:mega-epic", "3B0086", "Multi-wave portfolio Mega-Epic grouping child Epics and cross-epic relationships"),
    ("type:epic", "5319E7", "L1-owned multi-ticket Epic with native GitHub sub-issues"),
    ("type:decision", "FBCA04", "Board / human architectural or spend decision gate"),
    ("type:bug", "D73A4A", "Verified defect or broken seam with file:line receipt"),
    ("type:feature", "0E8A16", "New capability or architectural wiring"),
    ("type:hygiene", "BFD4F2", "Dead-code deletion, doc sync, or worktree/CI cleanup"),
    ("type:spike", "C5DEF5", "Time-boxed empirical investigation or A/B experiment"),
    ("priority:P0", "B60205", "Critical blocker"),
    ("priority:P1", "D93F0B", "High-leverage velocity or quality work"),
    ("priority:P2", "FBCA04", "Follow-up work after P0/P1 clear"),
    ("level:L0", "000000", "L0 Executive Coordinator / Board scope"),
    ("level:L1", "1D76DB", "L1 Mission Coordinator conversation (/swarm)"),
    ("level:L2", "0052CC", "L2 Scoped Execution / Investigation conversation (/swarm)"),
    ("level:L3", "0E8A16", "L3 Scoped Execution Conversation (Mode A)"),
    ("harness:gemini", "4285F4", "Executed or verified by Antigravity Gemini"),
    ("harness:astra", "10A37F", "Executed or red-teamed by OpenAI Codex GPT-6.3 Astra"),
    ("status:ready", "0E8A16", "Unblocked, scoped, and ready for swarm pickup"),
    ("status:in-progress", "1D76DB", "Actively claimed by a live shift"),
    ("status:in-review", "5319E7", "PR open and undergoing @skeptic / Astra audit"),
    ("status:blocked", "D93F0B", "Blocked on external dependency or decision"),
    ("status:blocked-decision", "E99695", "Awaiting explicit human / Board decision"),
    ("status:blocked-compute", "F9D0C4", "Awaiting external compute / GPU allocation"),
    ("good-first-swarm", "0e8a16", "Safe starter scope for external contributor swarms"),
)

CONTAINER_ISSUE_LABELS: frozenset[str] = frozenset({
    "type:epic",
    "type:mega-epic",
})


def is_container_issue(labels: Any) -> bool:
    """Return True if labels (iterable of str or GitHub label dicts) mark a container issue."""
    if not labels:
        return False
    for lb in labels:
        name = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(name, str) and name.strip().lower() in CONTAINER_ISSUE_LABELS:
            return True
    return False


VALID_STATUSES = frozenset({
    "ready",
    "in-progress",
    "in-review",
    "blocked",
    "blocked-decision",
    "blocked-compute",
    "blocked-gpu",
})


def _load_org_config(cwd: pathlib.Path | None = None) -> dict[str, Any]:
    return config_loader.load_config(cwd)


def run_gh(args: list[str], stdin_text: str | None = None) -> str:
    proc = subprocess.run(
        ["gh", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}})
    out = run_gh(["api", "graphql", "--input", "-"], stdin_text=payload)
    data = json.loads(out)
    if "errors" in data:
        msgs = "; ".join(str(e.get("message", "")) for e in data["errors"])
        raise RuntimeError(f"GraphQL error: {msgs}")
    return data


def resolve_repo(explicit: str = "", cwd: pathlib.Path | None = None) -> str:
    resolved = config_loader.resolve_github_repo(explicit=explicit, cwd=cwd)
    if resolved:
        return resolved
    data = json.loads(run_gh(["repo", "view", "--json", "nameWithOwner"]))
    return str(data["nameWithOwner"])


def compute_status_label_delta(
    existing_labels: list[str],
    target_status: str,
    *,
    issue_number: int | None = None,
) -> tuple[str, list[str]]:
    norm = target_status.strip().removeprefix("status:")
    if norm not in VALID_STATUSES:
        msg = f"Invalid status {target_status!r}; expected one of {sorted(VALID_STATUSES)}"
        if norm.lower() == "done":
            issue_ref = str(issue_number) if issue_number is not None else "<N>"
            msg = f"{msg}. To mark an issue complete, run: fractalpus board close --issue {issue_ref}"
        raise ValueError(msg)
    add_label = f"status:{norm}"
    remove_labels = [lb for lb in existing_labels if lb.startswith("status:") and lb != add_label]
    return add_label, remove_labels


def compute_close_label_removals(existing_labels: list[str]) -> list[str]:
    return [lb for lb in existing_labels if lb.startswith("status:")]


def build_add_subissue_mutation(
    parent_node_id: str,
    child_node_id: str,
    *,
    replace_parent: bool = False,
) -> dict[str, Any]:
    replace_literal = "true" if replace_parent else "false"
    return {
        "query": (
            "mutation($parentId: ID!, $childId: ID!) {"
            f" addSubIssue(input: {{issueId: $parentId, subIssueId: $childId, replaceParent: {replace_literal}}}) {{"
            " issue { number } subIssue { number } } }"
        ),
        "variables": {"parentId": parent_node_id, "childId": child_node_id},
    }


def cmd_bootstrap(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    gh_cfg = config_loader.resolve_github(cfg=_load_org_config())
    labels = list(STANDARD_LABELS)
    seen = {name.lower() for name, _, _ in labels}
    group_colors = {
        "status": "1D76DB",
        "level": "0052CC",
        "priority": "D93F0B",
        "type": "0E8A16",
    }
    for grp, items in (gh_cfg.get("labels") or {}).items():
        if not isinstance(items, list):
            continue
        color = group_colors.get(str(grp).lower(), "EDEDED")
        for item in items:
            name = str(item).strip()
            if name and name.lower() not in seen:
                labels.append((name, color, f"Configured {grp} label"))
                seen.add(name.lower())
    for item in gh_cfg.get("area_labels") or []:
        if isinstance(item, dict) and item.get("name"):
            name = str(item["name"]).strip()
            if name and name.lower() not in seen:
                labels.append((name, str(item.get("color") or "EDEDED"), str(item.get("description") or "")))
                seen.add(name.lower())
    for name, color, desc in labels:
        run_gh(["label", "create", name, "-R", repo, "--color", color, "--description", desc, "--force"])
    print(json.dumps({"repo": repo, "synced_labels": len(labels)}))
    return 0


def _get_issue_node(repo: str, num: int) -> dict[str, Any]:
    return json.loads(run_gh(["issue", "view", str(num), "-R", repo, "--json", "id,number,title,labels,url"]))


def _is_subissue_parent_conflict_error(message: str) -> bool:
    low = (message or "").lower()
    return "already has a parent" in low or "duplicate sub-issues" in low


def _fetch_child_parent_number(parent_node_id: str, child_node_id: str, *, gql=None) -> int | None:
    run_gql = gql or graphql
    query = (
        "query($parentId: ID!, $childId: ID!) {"
        " parentNode: node(id: $parentId) { ... on Issue { number } }"
        " childNode: node(id: $childId) { ... on Issue { parent { number } } }"
        " }"
    )
    try:
        data = run_gql(query, {"parentId": parent_node_id, "childId": child_node_id})
    except RuntimeError as exc:
        if _is_subissue_parent_conflict_error(str(exc)):
            return None
        raise
    if not isinstance(data, dict) or data.get("errors"):
        return None
    inner = data.get("data") or {}
    if not isinstance(inner, dict):
        return None
    node = inner.get("childNode") or inner.get("node")
    if not isinstance(node, dict):
        return None
    parent = node.get("parent")
    if not isinstance(parent, dict):
        return None
    return _parse_positive_int(parent.get("number"))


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
    run_gql = gql or graphql
    mut = build_add_subissue_mutation(parent_node_id, child_node_id, replace_parent=replace_parent)
    err_msg = ""
    try:
        resp = run_gql(mut["query"], mut["variables"])
    except RuntimeError as exc:
        err_msg = str(exc)
        if replace_parent or not _is_subissue_parent_conflict_error(err_msg):
            raise
    else:
        if isinstance(resp, dict) and resp.get("errors"):
            err_msg = "; ".join(str(e.get("message", "")) for e in resp["errors"])
            if replace_parent or not _is_subissue_parent_conflict_error(err_msg):
                raise RuntimeError(f"GraphQL error: {err_msg}")
        else:
            return {"linked": True, "already_linked": False}

    existing_parent = _fetch_child_parent_number(parent_node_id, child_node_id, gql=run_gql)
    if existing_parent is not None and existing_parent != int(epic_number):
        raise RuntimeError(
            f"Issue #{child_number} already belongs to parent #{existing_parent} "
            f"(requested #{epic_number}); pass --replace-parent to reparent."
        )
    return {"linked": True, "already_linked": True}


def cmd_link(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    parent = _get_issue_node(repo, args.epic)
    child = _get_issue_node(repo, args.issue)
    link_res = link_subissue(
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


def cmd_create(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    title = roadmap_sync.read_text_arg(
        (getattr(args, "title", None) or None),
        (getattr(args, "title_file", None) or None),
        label="title",
    ).strip()
    if not title:
        raise ValueError("Issue title cannot be empty.")
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    labels = [part.strip() for lb in (args.label or []) for part in lb.split(",") if part.strip()]
    if getattr(args, "dry_run", False):
        print(json.dumps({
            "dry_run": True,
            "action": "create",
            "repo": repo,
            "title": title,
            "labels": labels,
            "milestone": args.milestone or None,
            "epic": args.epic or None,
            "body_len": len(body),
        }))
        return 0
    cmd = ["issue", "create", "-R", repo, "--title", title, "--body-file", "-"]
    if args.milestone:
        cmd.extend(["--milestone", args.milestone])
    for label in labels:
        cmd.extend(["--label", label])
    url = run_gh(cmd, stdin_text=body)
    num = int(url.rstrip("/").split("/")[-1])
    info = _get_issue_node(repo, num)
    if args.epic:
        parent = _get_issue_node(repo, args.epic)
        link_subissue(
            parent["id"],
            info["id"],
            epic_number=args.epic,
            child_number=num,
            replace_parent=False,
        )
    print(json.dumps({"repo": repo, "number": num, "url": info["url"], "epic": args.epic or None}))
    return 0


PROJECT_V2_STATUS_MAP: dict[str, str] = {
    "ready": "Ready",
    "status:ready": "Ready",
    "in-progress": "In Progress",
    "in_progress": "In Progress",
    "in progress": "In Progress",
    "status:in-progress": "In Progress",
    "in-review": "In Review",
    "in_review": "In Review",
    "in review": "In Review",
    "status:in-review": "In Review",
    "done": "Done",
    "status:done": "Done",
    "blocked": "Blocked",
    "status:blocked": "Blocked",
}


def sync_issue_project_status(
    repo: str,
    issue_number: int,
    status_label: str,
    *,
    project_number: int | None = None,
    owner: str | None = None,
    runner=None,
) -> dict[str, Any]:
    """Best-effort sync of an issue's Project v2 Status single-select column."""
    cfg = _load_org_config()
    github_cfg = cfg.get("github") if isinstance(cfg, dict) else {}
    if not isinstance(github_cfg, dict):
        github_cfg = {}

    proj_num = project_number if project_number is not None else github_cfg.get("project_v2_number")
    if not proj_num:
        return {"ok": False, "skipped": True, "warning": "github.project_v2_number is not configured"}

    norm_key = str(status_label or "").strip().lower()
    target_option = PROJECT_V2_STATUS_MAP.get(norm_key)
    if not target_option:
        return {"ok": False, "warning": f"Unmapped status label for Project v2: {status_label!r}"}

    repo_owner, repo_name = _split_repo_owner_name(repo)
    resolved_owner = str(owner or github_cfg.get("project_v2_owner") or repo_owner).strip()
    run = runner or run_gh

    def _run_gql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if runner is None:
            return graphql(query, variables)
        cmd = ["api", "graphql", "-f", f"query={query}"]
        for k, v in variables.items():
            if isinstance(v, int):
                cmd.extend(["-F", f"{k}={v}"])
            elif v is not None:
                cmd.extend(["-f", f"{k}={v}"])
        raw = run(cmd)
        return json.loads(raw) if raw else {}

    try:
        lookup_query = (
            "query($owner: String!, $repoOwner: String!, $repoName: String!, $issueNumber: Int!, $projectNumber: Int!) {"
            " repository(owner: $repoOwner, name: $repoName) {"
            "  issue(number: $issueNumber) {"
            "   id"
            "   projectItems(first: 20) { nodes { id project { id number } } }"
            "  }"
            " }"
            " organization(login: $owner) {"
            "  projectV2(number: $projectNumber) {"
            "   id"
            "   field(name: \"Status\") {"
            "    ... on ProjectV2SingleSelectField { id options { id name } }"
            "   }"
            "  }"
            " }"
            "}"
        )
        resp = _run_gql(
            lookup_query,
            {
                "owner": resolved_owner,
                "repoOwner": repo_owner,
                "repoName": repo_name,
                "issueNumber": int(issue_number),
                "projectNumber": int(proj_num),
            },
        )
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict):
            return {"ok": False, "warning": "Empty GraphQL response for Project v2 lookup"}

        issue_node = ((data.get("repository") or {}).get("issue")) if isinstance(data.get("repository"), dict) else None
        if not isinstance(issue_node, dict) or not issue_node.get("id"):
            return {"ok": False, "warning": f"Issue #{issue_number} not found in {repo}"}

        proj_node = ((data.get("organization") or {}).get("projectV2")) if isinstance(data.get("organization"), dict) else None
        if not isinstance(proj_node, dict) or not proj_node.get("id"):
            return {"ok": False, "warning": f"Project v2 #{proj_num} not found for owner {resolved_owner}"}

        field_node = proj_node.get("field") or {}
        field_id = field_node.get("id")
        options = field_node.get("options") or []
        option_id = None
        for opt in options:
            if isinstance(opt, dict) and str(opt.get("name", "")).strip().lower() == target_option.lower():
                option_id = opt.get("id")
                break
        if not field_id or not option_id:
            return {"ok": False, "warning": f"Project v2 Status option {target_option!r} not found"}

        project_id = proj_node["id"]
        item_id = None
        for item in ((issue_node.get("projectItems") or {}).get("nodes") or []):
            if isinstance(item, dict) and ((item.get("project") or {}).get("id") == project_id):
                item_id = item.get("id")
                break

        if not item_id:
            add_mutation = (
                "mutation($projectId: ID!, $contentId: ID!) {"
                " addProjectV2ItemById(input: {projectId: $projectId, contentId: $contentId}) {"
                "  item { id }"
                " }"
                "}"
            )
            add_resp = _run_gql(add_mutation, {"projectId": project_id, "contentId": issue_node["id"]})
            item_id = (((add_resp.get("data") or {}).get("addProjectV2ItemById") or {}).get("item") or {}).get("id")
            if not item_id:
                return {"ok": False, "warning": f"Failed to add issue #{issue_number} to Project v2 #{proj_num}"}

        update_mutation = (
            "mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {"
            " updateProjectV2ItemFieldValue(input: {"
            "  projectId: $projectId, itemId: $itemId, fieldId: $fieldId, value: {singleSelectOptionId: $optionId}"
            " }) { projectV2Item { id } }"
            "}"
        )
        _run_gql(
            update_mutation,
            {"projectId": project_id, "itemId": item_id, "fieldId": field_id, "optionId": option_id},
        )
        return {
            "ok": True,
            "project_number": int(proj_num),
            "owner": resolved_owner,
            "status": target_option,
            "item_id": item_id,
        }
    except Exception as exc:
        return {"ok": False, "warning": str(exc)}


def transition_issue(
    repo: str,
    issue_number: int,
    status: str,
    *,
    comment: str | None = None,
    dry_run: bool = False,
    project_number: int | None = None,
    owner: str | None = None,
    runner=None,
) -> dict[str, Any]:
    """Idempotently transition an issue's status label and best-effort sync Project v2."""
    if dry_run:
        add_lb, rem_lbs = compute_status_label_delta([], status, issue_number=issue_number)
        return {
            "dry_run": True,
            "action": "transition",
            "repo": repo,
            "issue": issue_number,
            "added": add_lb,
            "removed": rem_lbs,
            "has_comment": bool(comment),
        }

    run = runner or run_gh
    if runner is None:
        info = _get_issue_node(repo, issue_number)
    else:
        raw_view = run(["issue", "view", str(issue_number), "-R", repo, "--json", "labels"])
        info = json.loads(raw_view) if raw_view else {}
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    add_lb, rem_lbs = compute_status_label_delta(cur_labels, status, issue_number=issue_number)
    edit_cmd = ["issue", "edit", str(issue_number), "-R", repo, "--add-label", add_lb]
    for rlb in rem_lbs:
        edit_cmd.extend(["--remove-label", rlb])
    run(edit_cmd)
    if comment:
        if runner is None:
            run_gh(["issue", "comment", str(issue_number), "-R", repo, "--body-file", "-"], stdin_text=comment)
        else:
            run(["issue", "comment", str(issue_number), "-R", repo, "--body", comment])

    result: dict[str, Any] = {"repo": repo, "issue": issue_number, "added": add_lb, "removed": rem_lbs}
    cfg = _load_org_config()
    github_cfg = cfg.get("github") if isinstance(cfg, dict) else {}
    configured_proj = github_cfg.get("project_v2_number") if isinstance(github_cfg, dict) else None
    if project_number is not None or configured_proj:
        result["project_v2_sync"] = sync_issue_project_status(
            repo,
            issue_number,
            add_lb,
            project_number=project_number,
            owner=owner,
            runner=runner,
        )
    return result


def cmd_transition(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    result = transition_issue(
        repo,
        args.issue,
        args.status,
        comment=args.comment,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    print(json.dumps(result))
    return 0


def cmd_comment(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    if not body.strip():
        raise ValueError("Comment body cannot be empty; pass --body or --body-file.")
    run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=body)
    print(json.dumps({"repo": repo, "issue": args.issue, "commented": True}))
    return 0


_CLOSE_PR_URL_RE = re.compile(r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+")
_CLOSE_PR_REF_RE = re.compile(r"\bPR\s*#\d+\b", re.IGNORECASE)
_CLOSE_SHA_PREFIX_RE = re.compile(r"\b(?:sha|commit)\s*[:=#]?\s*[0-9a-f]{7,40}\b", re.IGNORECASE)
_CLOSE_SHA_MIXED_RE = re.compile(
    r"\b(?=[0-9a-fA-F]{7,40}\b)(?=[0-9a-fA-F]*[0-9])(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{7,40}\b"
)
_CLOSE_KEYWORD_RE = re.compile(r"\b(pytest|self-test|verified|receipt|merged)\b", re.IGNORECASE)


def validate_close_evidence(comment: str, *, allow_no_evidence: bool = False) -> tuple[bool, str]:
    """Validate that a close comment contains a recognized evidence receipt."""
    if allow_no_evidence:
        return True, "bypassed"
    text = (comment or "").strip()
    if not text:
        return (
            False,
            "Close comment is empty; include a PR URL, PR #N, commit SHA, or verification receipt "
            "keyword (pytest/self-test/verified/receipt/merged), or pass --allow-no-evidence.",
        )
    if _CLOSE_PR_URL_RE.search(text):
        return True, "pr_url"
    if _CLOSE_PR_REF_RE.search(text):
        return True, "pr_ref"
    if _CLOSE_SHA_PREFIX_RE.search(text) or _CLOSE_SHA_MIXED_RE.search(text):
        return True, "commit_sha"
    if _CLOSE_KEYWORD_RE.search(text):
        return True, "verification_keyword"
    return (
        False,
        "Close comment lacks a recognized evidence receipt (PR URL, PR #N, 7-40 char commit SHA, "
        "or keyword: pytest/self-test/verified/receipt/merged). Pass --allow-no-evidence for meta/duplicate closes.",
    )


_MEGA_EPIC_CLOSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("adopted", re.compile(r"\bADOPTED\b", re.IGNORECASE)),
    ("measured_benefit", re.compile(r"\bMEASURED_BENEFIT\b", re.IGNORECASE)),
    ("strategic_outcome", re.compile(r"\bstrategic\s+outcome\b", re.IGNORECASE)),
    ("north_star", re.compile(r"\bnorth\s+star\b", re.IGNORECASE)),
    ("human_approved_comment", re.compile(r"\bhuman-approved\b", re.IGNORECASE)),
)
_MEGA_EPIC_NEGATED_RE = re.compile(
    r"\b(?:not|no|never|without|haven't|hasn't|isn't|aren't)\s+(?:yet\s+)?(?:been\s+)?"
    r"(?:adopted|measured[\s_-]+benefit|strategic[\s_-]+outcome|human[\s_-]+approved|north[\s_-]+star)\b",
    re.IGNORECASE,
)
_MEGA_EPIC_UNADOPTED_RE = re.compile(r"\bunadopted\b", re.IGNORECASE)


def _has_mega_epic_label(labels: Any) -> bool:
    if not labels:
        return False
    for lb in labels:
        name = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(name, str) and name.strip().lower() == "type:mega-epic":
            return True
    return False


def validate_mega_epic_close(
    labels: Any,
    comment: str,
    *,
    approve_mega_epic_close: bool = False,
) -> tuple[bool, str]:
    """Refuse closing a type:mega-epic without strategic-outcome evidence or explicit approval."""
    if not _has_mega_epic_label(labels):
        return True, "not_mega_epic"
    if approve_mega_epic_close:
        return True, "human_approved"
    text = (comment or "").strip().replace("\u2019", "'")
    sanitized = _MEGA_EPIC_UNADOPTED_RE.sub(" ", _MEGA_EPIC_NEGATED_RE.sub(" ", text))
    for kind, pattern in _MEGA_EPIC_CLOSE_PATTERNS:
        if pattern.search(sanitized):
            return True, kind
    return (
        False,
        "Cannot close type:mega-epic without strategic-outcome evidence in --comment "
        "(ADOPTED, MEASURED_BENEFIT, 'strategic outcome', 'north star', or 'human-approved'), "
        "or pass --approve-mega-epic-close.",
    )


def cmd_close(args: argparse.Namespace) -> int:
    ok, reason = validate_close_evidence(
        args.comment,
        allow_no_evidence=bool(getattr(args, "allow_no_evidence", False)),
    )
    if not ok:
        raise ValueError(reason)
    repo = resolve_repo(args.repo)
    info = _get_issue_node(repo, args.issue)
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    mega_ok, mega_reason = validate_mega_epic_close(
        cur_labels,
        args.comment,
        approve_mega_epic_close=bool(getattr(args, "approve_mega_epic_close", False)),
    )
    if not mega_ok:
        raise ValueError(mega_reason)
    rem_lbs = compute_close_label_removals(cur_labels)
    if rem_lbs:
        edit_cmd = ["issue", "edit", str(args.issue), "-R", repo]
        for rlb in rem_lbs:
            edit_cmd.extend(["--remove-label", rlb])
        run_gh(edit_cmd)
    if args.comment:
        run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=args.comment)
    run_gh(["issue", "close", str(args.issue), "-R", repo])
    print(json.dumps({"repo": repo, "issue": args.issue, "closed": True, "removed": rem_lbs}))
    return 0


VALID_RELATION_KINDS: frozenset[str] = frozenset({
    "depends_on",
    "blocks",
    "relates_to",
    "portfolio_child",
})
_RELATION_COMMENT_RE = re.compile(
    r"<!--\s*fractalpus:relation\s+kind=([a-z_]+)\s+target=#(\d+)\s*-->",
    re.IGNORECASE,
)


def format_relation_entry(kind: str, target_issue: int, note: str = "") -> str:
    """Format a machine-parseable HTML comment marker plus human-readable relation line."""
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in VALID_RELATION_KINDS:
        raise ValueError(f"Invalid relation kind {kind!r}; expected one of {sorted(VALID_RELATION_KINDS)}")
    if isinstance(target_issue, bool) or not isinstance(target_issue, int) or target_issue <= 0:
        raise ValueError(f"target_issue must be a positive int, got {target_issue!r}")
    marker = f"<!-- fractalpus:relation kind={norm_kind} target=#{target_issue} -->"
    clean_note = (note or "").strip()
    line = f"- **{norm_kind}**: #{target_issue}" + (f" — {clean_note}" if clean_note else "")
    return f"{marker}\n{line}"


def parse_issue_relations(text: str) -> list[dict[str, Any]]:
    """Parse deduplicated fractalpus relation markers from issue body/comments."""
    if not text:
        return []
    relations: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for match in _RELATION_COMMENT_RE.finditer(text):
        kind = match.group(1).strip().lower()
        target = int(match.group(2))
        if kind not in VALID_RELATION_KINDS or target <= 0:
            continue
        key = (kind, target)
        if key not in seen:
            seen.add(key)
            relations.append({"kind": kind, "target": target})
    return relations


def relate_issues(
    repo: str,
    from_issue: int,
    to_issue: int,
    kind: str,
    *,
    note: str = "",
    link_native: bool = False,
    runner=None,
    gql=None,
) -> dict[str, Any]:
    """Post a structured relation comment on from_issue and optionally link native sub-issue."""
    if isinstance(from_issue, bool) or not isinstance(from_issue, int) or from_issue <= 0:
        raise ValueError(f"from_issue must be a positive int, got {from_issue!r}")
    if isinstance(to_issue, bool) or not isinstance(to_issue, int) or to_issue <= 0:
        raise ValueError(f"to_issue must be a positive int, got {to_issue!r}")
    if from_issue == to_issue:
        raise ValueError(f"Cannot relate issue #{from_issue} to itself.")
    norm_kind = str(kind or "").strip().lower()
    entry = format_relation_entry(norm_kind, to_issue, note=note)
    run = runner or run_gh
    run(["issue", "comment", str(from_issue), "-R", repo, "--body-file", "-"], stdin_text=entry)
    native_linked = False
    if link_native and norm_kind == "portfolio_child":
        parent = json.loads(run(["issue", "view", str(from_issue), "-R", repo, "--json", "id,number,title,labels,url"]))
        child = json.loads(run(["issue", "view", str(to_issue), "-R", repo, "--json", "id,number,title,labels,url"]))
        link_subissue(
            parent["id"],
            child["id"],
            epic_number=from_issue,
            child_number=to_issue,
            replace_parent=False,
            gql=gql,
        )
        native_linked = True
    return {
        "repo": repo,
        "from": from_issue,
        "to": to_issue,
        "kind": norm_kind,
        "related": True,
        "native_linked": native_linked,
    }


_LEASE_COMMENT_RE = re.compile(
    r"<!--\s*fractalpus:lease\s+(\{[^\r\n]*?\})\s*-->"
)


def format_lease_comment(payload: dict[str, Any]) -> str:
    """Format a canonical single-line lease HTML marker plus human-readable summary line."""
    if not isinstance(payload, dict):
        raise ValueError(f"lease payload must be a dict, got {type(payload).__name__}")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    marker = f"<!-- fractalpus:lease {encoded} -->"
    parts: list[str] = []
    for key in ("owner", "holder", "branch", "scope", "status", "expires_at"):
        val = payload.get(key)
        if val not in (None, ""):
            parts.append(f"{key}=`{val}`")
    summary = "- **lease**: " + (", ".join(parts) if parts else "active")
    return f"{marker}\n{summary}"


def parse_lease_comments(text: str) -> list[dict[str, Any]]:
    """Extract valid JSON dict payloads from fractalpus lease comment markers."""
    if not text:
        return []
    leases: list[dict[str, Any]] = []
    for match in _LEASE_COMMENT_RE.finditer(text):
        try:
            data = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            leases.append(data)
    return leases


def _flatten_gh_pages(raw: str) -> list[dict[str, Any]]:
    """Decode a gh api --paginate --slurp (or flat list) JSON response into dict items."""
    if not raw or not raw.strip():
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in data:
        if isinstance(entry, list):
            for sub in entry:
                if isinstance(sub, dict):
                    items.append(sub)
        elif isinstance(entry, dict):
            items.append(entry)
    return items


def list_issue_lease_comments(repo: str, *, runner=None) -> list[dict[str, Any]]:
    """Fetch open issues and their comments via gh api, returning {issue, comment_id, payload}."""
    run = runner or run_gh
    issues_raw = run([
        "api",
        f"repos/{repo}/issues?state=open&per_page=100",
        "--paginate",
        "--slurp",
    ])
    results: list[dict[str, Any]] = []
    for issue in _flatten_gh_pages(issues_raw):
        if "pull_request" in issue:
            continue
        number = issue.get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            continue
        if "comments" in issue and issue.get("comments") == 0:
            continue
        comments_raw = run([
            "api",
            f"repos/{repo}/issues/{number}/comments?per_page=100",
            "--paginate",
            "--slurp",
        ])
        for comment in _flatten_gh_pages(comments_raw):
            comment_id = comment.get("id")
            if isinstance(comment_id, bool) or not isinstance(comment_id, int):
                continue
            for payload in parse_lease_comments(comment.get("body") or ""):
                results.append({
                    "issue": number,
                    "comment_id": comment_id,
                    "payload": payload,
                })
    return results


def create_issue_lease_comment(repo: str, issue: int, body: str, *, runner=None) -> int:
    """Create a lease comment on an issue via gh api POST and return its comment_id."""
    if isinstance(issue, bool) or not isinstance(issue, int) or issue <= 0:
        raise ValueError(f"issue must be a positive int, got {issue!r}")
    run = runner or run_gh
    payload = json.dumps({"body": body})
    out = run(
        ["api", f"repos/{repo}/issues/{issue}/comments", "-X", "POST", "--input", "-"],
        stdin_text=payload,
    )
    data = json.loads(out)
    return int(data["id"])


def update_issue_lease_comment(repo: str, comment_id: int, body: str, *, runner=None) -> int:
    """Update an existing lease comment via gh api PATCH and return its comment_id."""
    if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id <= 0:
        raise ValueError(f"comment_id must be a positive int, got {comment_id!r}")
    run = runner or run_gh
    payload = json.dumps({"body": body})
    out = run(
        ["api", f"repos/{repo}/issues/comments/{comment_id}", "-X", "PATCH", "--input", "-"],
        stdin_text=payload,
    )
    data = json.loads(out)
    return int(data.get("id", comment_id))


def delete_issue_lease_comment(repo: str, comment_id: int, *, runner=None) -> bool:
    """Delete a lease comment via gh api DELETE and return True."""
    if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id <= 0:
        raise ValueError(f"comment_id must be a positive int, got {comment_id!r}")
    run = runner or run_gh
    run(["api", f"repos/{repo}/issues/comments/{comment_id}", "-X", "DELETE"])
    return True


def cmd_relate(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    result = relate_issues(
        repo,
        args.from_issue,
        args.to_issue,
        args.kind,
        note=args.note,
        link_native=bool(args.link),
    )
    print(json.dumps(result))
    return 0


def is_first_class_feature_ticket(label_names: set[str]) -> bool:
    """Reject hygiene/docs/chore grunt work when counting peer-swarm feature lanes."""
    lowered = {lb.lower() for lb in label_names}
    if lowered & {"type:hygiene", "documentation", "chore", "good first issue"}:
        return False
    return bool(lowered & {"feature", "type:feature", "design", "enhancement"})


def evaluate_peer_swarm_lanes(
    issues: list[dict[str, Any]],
    peer_swarms: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    reports: list[dict[str, Any]] = []
    for peer in peer_swarms:
        if not isinstance(peer, dict) or not str(peer.get("owner_label") or "").strip():
            continue
        owner_lb = str(peer["owner_label"]).strip()
        min_req = int(peer.get("min_ready_feature_tickets") or 2)
        matched_lines: list[str] = []
        feature_count = 0
        for it in issues:
            lbs = {lb["name"] for lb in it.get("labels", []) if isinstance(lb, dict) and "name" in lb}
            if owner_lb not in lbs or is_container_issue(lbs):
                continue
            is_feat = is_first_class_feature_ticket(lbs)
            if is_feat:
                feature_count += 1
            tag = "feature" if is_feat else "non-feature"
            matched_lines.append(f"- #{it['number']} {it['title']} [`{tag}`]")
        reports.append({
            "name": str(peer.get("name") or owner_lb),
            "roles": list(peer.get("roles") or []),
            "owner_label": owner_lb,
            "relay_issue": peer.get("relay_issue"),
            "min_ready_feature_tickets": min_req,
            "feature_count": feature_count,
            "healthy": feature_count >= min_req,
            "lines": matched_lines,
        })
    return reports


def _normalize_plan_labels(raw_labels: Any) -> list[str]:
    if not raw_labels:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for lb in raw_labels:
        for part in str(lb).split(","):
            s = part.strip()
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
    return out


def collect_plan_labels(plan: dict[str, Any]) -> list[str]:
    """Collect every unique label referenced by a wave plan in deterministic sorted order."""
    dedup: dict[str, str] = {}

    def _add_entry(spec: Any) -> None:
        if not isinstance(spec, dict):
            return
        for lb in _normalize_plan_labels(spec.get("labels")):
            dedup.setdefault(lb.lower(), lb)
        status = str(spec.get("status") or "").strip()
        if status:
            st_lb = f"status:{status.removeprefix('status:')}"
            dedup.setdefault(st_lb.lower(), st_lb)

    for ep in plan.get("epics") or []:
        _add_entry(ep)
        if isinstance(ep, dict):
            for sub in ep.get("sub_issues") or []:
                _add_entry(sub)
    for it in plan.get("standalone_issues") or []:
        _add_entry(it)

    return sorted(dedup.values())


def _parse_paginated_json_list(raw: str) -> list[dict[str, Any]]:
    """Parse a JSON array or concatenated JSON arrays from `gh api --paginate`."""
    text = (raw or "").strip()
    if not text:
        return []
    decoder = json.JSONDecoder()
    idx = 0
    items: list[dict[str, Any]] = []
    while idx < len(text):
        while idx < len(text) and text[idx].isspace():
            idx += 1
        if idx >= len(text):
            break
        obj, next_idx = decoder.raw_decode(text, idx)
        if isinstance(obj, list):
            items.extend(x for x in obj if isinstance(x, dict))
        elif isinstance(obj, dict):
            items.append(obj)
        idx = next_idx
    return items


def ensure_plan_labels(
    repo: str,
    required_labels: list[str],
    *,
    auto_create: bool = True,
    runner=None,
) -> dict[str, Any]:
    """Verify (and optionally idempotently create) every label required by a wave plan."""
    run = runner or run_gh
    req = _normalize_plan_labels(required_labels)
    raw = run(["label", "list", "-R", repo, "--limit", "500", "--json", "name"])
    existing_items = json.loads(raw or "[]")
    if len(existing_items) >= 500:
        raw = run(["api", "--paginate", f"repos/{repo}/labels"])
        existing_items = _parse_paginated_json_list(raw)
    existing_names: set[str] = set()
    for item in existing_items:
        if isinstance(item, dict) and item.get("name"):
            existing_names.add(str(item["name"]).strip())
    existing_lower = {name.lower() for name in existing_names}

    missing = [lb for lb in req if lb.lower() not in existing_lower]
    if missing and not auto_create:
        raise ValueError(
            f"Missing required label(s) in {repo}: {', '.join(missing)}. "
            "Create them (or run `gh_board.py bootstrap`) before applying the plan, or omit --no-auto-create-labels."
        )

    std_meta = {name.lower(): (color, desc) for name, color, desc in STANDARD_LABELS}
    created: list[str] = []
    for lb in missing:
        color, desc = std_meta.get(lb.lower(), ("5319E7", "Fractalpus wave-plan label"))
        run(["label", "create", lb, "-R", repo, "--color", color, "--description", desc, "--force"])
        created.append(lb)

    return {
        "required": req,
        "created": created,
        "existing_count": len(existing_names),
    }


def normalize_owned_glob(pattern: str) -> str:
    """Convert backslashes to '/', strip leading './', collapse duplicate '/', reject absolute paths & '..'."""
    if not isinstance(pattern, str):
        raise ValueError(f"owned_glob must be a string, got {type(pattern).__name__}.")
    raw = pattern.strip()
    if not raw:
        raise ValueError("owned_glob pattern cannot be empty.")
    posix = raw.replace("\\", "/")
    if posix.startswith("/") or re.match(r"^[a-zA-Z]:(/|$)", posix):
        raise ValueError(
            f"owned_glob {pattern!r} must be a repo-relative glob "
            "(e.g. 'scripts/org_bus.py' or 'waves/...'), not an absolute path. "
            "Use output_dir for external artifact paths."
        )
    parts: list[str] = []
    for seg in posix.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"owned_glob {pattern!r} must not contain path traversal '..'.")
        parts.append(seg)
    if not parts:
        raise ValueError(f"owned_glob {pattern!r} normalized to an empty path.")
    return "/".join(parts)


def _is_glob_segment(seg: str) -> bool:
    return any(ch in seg for ch in "*?[]")


def _literal_extension(seg: str) -> str | None:
    dot = seg.rfind(".")
    if dot <= 0:
        return None
    ext = seg[dot + 1:]
    if not ext or _is_glob_segment(ext):
        return None
    return ext


def _literal_prefix(seg: str) -> str:
    for idx, ch in enumerate(seg):
        if ch in "*?[":
            return seg[:idx]
    return seg


def _expand_glob_segment_variants(segs: list[str]) -> list[tuple[str, ...]]:
    """Expand inline `**` segments into (multi-segment split, single-segment collapse) variants."""
    has_inline = any("**" in seg and seg != "**" for seg in segs)
    if not has_inline:
        return [tuple(segs)]

    multi: list[str] = []
    single: list[str] = []
    for seg in segs:
        if "**" in seg and seg != "**":
            parts = re.split(r"\*{2,}", seg)
            for idx, part in enumerate(parts):
                if idx > 0:
                    multi.append("**")
                if part:
                    prefix = "*" if idx > 0 else ""
                    suffix = "*" if idx < len(parts) - 1 else ""
                    multi.append(f"{prefix}{part}{suffix}")
            single.append(re.sub(r"\*{2,}", "*", seg))
        else:
            multi.append(seg)
            single.append(seg)

    multi_t = tuple(multi)
    single_t = tuple(single)
    return [multi_t] if multi_t == single_t else [multi_t, single_t]


def _segments_may_overlap(pa: str, pb: str) -> bool:
    ga, gb = _is_glob_segment(pa), _is_glob_segment(pb)
    if not ga and not gb:
        return pa == pb
    if ga and not gb:
        return fnmatch.fnmatchcase(pb, pa)
    if gb and not ga:
        return fnmatch.fnmatchcase(pa, pb)
    ea, eb = _literal_extension(pa), _literal_extension(pb)
    if ea is not None and eb is not None and ea != eb:
        return False
    pre_a, pre_b = _literal_prefix(pa), _literal_prefix(pb)
    if pre_a and pre_b and not (pre_a.startswith(pre_b) or pre_b.startswith(pre_a)):
        return False
    return True


def _strict_glob_segments_overlap(sa: tuple[str, ...], sb: tuple[str, ...]) -> bool:
    la, lb = len(sa), len(sb)

    @lru_cache(maxsize=None)
    def _dp(i: int, j: int) -> bool:
        if i == la and j == lb:
            return True
        if i < la and sa[i] == "**":
            return _dp(i + 1, j) or (j < lb and _dp(i, j + 1))
        if j < lb and sb[j] == "**":
            return _dp(i, j + 1) or (i < la and _dp(i + 1, j))
        if i == la or j == lb:
            return False
        if not _segments_may_overlap(sa[i], sb[j]):
            return False
        return _dp(i + 1, j + 1)

    return _dp(0, 0)


def _glob_segment_pair_overlaps(sa: tuple[str, ...], sb: tuple[str, ...]) -> bool:
    if _strict_glob_segments_overlap(sa, sb):
        return True
    # Directory-prefix overlap: allow one pattern to match a strict non-globstar prefix of the other.
    if sa[-1] != "**":
        for k in range(1, len(sb)):
            if sb[k - 1] != "**" and _segments_may_overlap(sa[-1], sb[k - 1]):
                if _strict_glob_segments_overlap(sa, sb[:k]):
                    return True
    if sb[-1] != "**":
        for k in range(1, len(sa)):
            if sa[k - 1] != "**" and _segments_may_overlap(sb[-1], sa[k - 1]):
                if _strict_glob_segments_overlap(sb, sa[:k]):
                    return True
    return False


def globs_may_overlap(pat_a: str, pat_b: str) -> bool:
    """Pure-stdlib conservative case-insensitive POSIX glob overlap detector."""
    a = normalize_owned_glob(pat_a).lower()
    b = normalize_owned_glob(pat_b).lower()
    if a == b:
        return True
    variants_a = _expand_glob_segment_variants(a.split("/"))
    variants_b = _expand_glob_segment_variants(b.split("/"))
    for sa in variants_a:
        for sb in variants_b:
            if _glob_segment_pair_overlaps(sa, sb):
                return True
    return False


def _is_read_only_entry(entry: dict[str, Any]) -> bool:
    """Return True when an epic or sub-issue is explicitly marked read-only."""
    return (
        entry.get("read_only") is True
        or str(entry.get("mode") or "").strip().lower() == "read_only"
    )


def _collect_epic_owned_globs(epic: dict[str, Any]) -> list[str]:
    globs: list[str] = []
    seen: set[str] = set()

    def _add(raw_list: Any) -> None:
        if not isinstance(raw_list, list):
            return
        for item in raw_list:
            if isinstance(item, str) and item.strip():
                norm = normalize_owned_glob(item)
                key = norm.lower()
                if key not in seen:
                    seen.add(key)
                    globs.append(norm)

    _add(epic.get("owned_globs"))
    for sub in epic.get("sub_issues") or []:
        if isinstance(sub, dict) and not _is_read_only_entry(sub):
            _add(sub.get("owned_globs"))
    return globs


def find_epic_glob_overlaps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect overlapping owned_globs across sibling epics (including their sub_issues)."""
    epics_info: list[tuple[str, str, list[str]]] = []
    for ep in plan.get("epics") or []:
        if not isinstance(ep, dict) or _is_read_only_entry(ep):
            continue
        key = str(ep.get("key") or "").strip() or "<unnamed>"
        title = str(ep.get("title") or "").strip()
        globs = _collect_epic_owned_globs(ep)
        if globs:
            epics_info.append((key, title, globs))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(epics_info)):
        key_a, title_a, globs_a = epics_info[i]
        for j in range(i + 1, len(epics_info)):
            key_b, title_b, globs_b = epics_info[j]
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb):
                        overlaps.append({
                            "epic_a": key_a,
                            "epic_a_title": title_a,
                            "glob_a": ga,
                            "epic_b": key_b,
                            "epic_b_title": title_b,
                            "glob_b": gb,
                        })
    return overlaps


def ensure_parent_epic_body(body: str, epic_number: int) -> str:
    """Ensure created sub-issue body declares `Parent Epic: #<N>` without duplicating existing refs."""
    text = body or ""
    if re.search(
        rf"(?i)(?:\b(?:epic|parent(?:\s+epic)?)\s*[:#-]?\s*#{epic_number}|\bpart\s+of\s+#{epic_number})\b",
        text,
    ):
        return text
    if not text.strip():
        return f"Parent Epic: #{epic_number}\n"
    return f"Parent Epic: #{epic_number}\n\n{text.lstrip()}"


def validate_wave_plan(plan: Any) -> list[str]:
    """Validate declarative wave plan structure before executing any GitHub mutations."""
    errs: list[str] = []
    if not isinstance(plan, dict):
        return ["plan root must be a JSON object"]

    seen_keys: set[str] = set()

    def _check_entry(item: Any, ctx: str) -> None:
        if not isinstance(item, dict):
            errs.append(f"{ctx}: must be a JSON object")
            return
        key = str(item.get("key") or "").strip()
        if not key:
            errs.append(f"{ctx}: missing non-empty 'key'")
        elif key in seen_keys:
            errs.append(f"{ctx}: duplicate key {key!r}")
        else:
            seen_keys.add(key)

        ex = item.get("existing_issue", 0)
        has_existing = False
        if ex not in (None, 0, ""):
            if isinstance(ex, bool) or not isinstance(ex, int) or ex < 1:
                errs.append(f"{ctx} ({key or '?'}): invalid existing_issue {ex!r}")
            else:
                has_existing = True
        if not has_existing and not str(item.get("title") or "").strip():
            errs.append(f"{ctx} ({key or '?'}): missing non-empty 'title'")

        status = str(item.get("status") or "").strip()
        if status:
            norm_st = status.removeprefix("status:")
            if norm_st not in VALID_STATUSES:
                errs.append(f"{ctx} ({key or '?'}): invalid status {status!r}")

        labels = item.get("labels")
        if labels is not None and (not isinstance(labels, list) or not all(isinstance(x, str) for x in labels)):
            errs.append(f"{ctx} ({key or '?'}): 'labels' must be a list of strings")

        owned_globs = item.get("owned_globs")
        if owned_globs is not None:
            if not isinstance(owned_globs, list):
                errs.append(f"{ctx} ({key or '?'}): 'owned_globs' must be a list of non-empty strings")
            else:
                for gidx, gval in enumerate(owned_globs):
                    if not isinstance(gval, str) or not gval.strip():
                        errs.append(f"{ctx} ({key or '?'}): 'owned_globs[{gidx}]' must be a non-empty string")
                    else:
                        try:
                            normalize_owned_glob(gval)
                        except ValueError as exc:
                            errs.append(f"{ctx} ({key or '?'}): invalid owned_globs[{gidx}] ({exc})")

    epics = plan.get("epics")
    if epics is not None:
        if not isinstance(epics, list):
            errs.append("'epics' must be a list")
        else:
            for idx, ep in enumerate(epics):
                _check_entry(ep, f"epics[{idx}]")
                if isinstance(ep, dict) and ep.get("sub_issues") is not None:
                    subs = ep.get("sub_issues")
                    if not isinstance(subs, list):
                        errs.append(f"epics[{idx}].sub_issues must be a list")
                    else:
                        for sidx, sub in enumerate(subs):
                            _check_entry(sub, f"epics[{idx}].sub_issues[{sidx}]")

    standalone = plan.get("standalone_issues")
    if standalone is not None:
        if not isinstance(standalone, list):
            errs.append("'standalone_issues' must be a list")
        else:
            for idx, it in enumerate(standalone):
                _check_entry(it, f"standalone_issues[{idx}]")

    return errs


def _format_epic_glob_overlap_error(overlaps: list[dict[str, Any]]) -> str:
    details = "; ".join(
        f"{ov['epic_a']} ({ov['epic_a_title'] or ov['epic_a']}): {ov['glob_a']}"
        f" <-> {ov['epic_b']} ({ov['epic_b_title'] or ov['epic_b']}): {ov['glob_b']}"
        for ov in overlaps
    )
    return f"Owned glob overlap detected between sibling epics: {details}"


def apply_wave_plan(
    plan: dict[str, Any],
    *,
    repo: str,
    dry_run: bool = False,
    auto_create_labels: bool = True,
    preflight_labels: bool | None = None,
    check_disjoint: bool = False,
    runner=None,
    gql=None,
) -> dict[str, Any]:
    """Declaratively create/reuse Epics, native Sub-Issues, labels & status transitions."""
    errs = validate_wave_plan(plan)
    if errs:
        raise ValueError("Invalid wave plan: " + "; ".join(errs))

    if check_disjoint:
        overlaps = find_epic_glob_overlaps(plan)
        if overlaps:
            raise ValueError(_format_epic_glob_overlap_error(overlaps))

    run = runner or run_gh
    run_gql = gql or graphql
    epics_spec = plan.get("epics") or []
    standalone_spec = plan.get("standalone_issues") or []
    required_labels = collect_plan_labels(plan)

    id_map: dict[str, int | None] = {}
    planned_ops: list[dict[str, Any]] = []
    epics_out: list[dict[str, Any]] = []
    standalone_out: list[dict[str, Any]] = []

    def _get_node(num: int) -> dict[str, Any]:
        return json.loads(run(["issue", "view", str(num), "-R", repo, "--json", "id,number,title,labels,url"]))

    def _create_or_reuse(spec: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ex = spec.get("existing_issue", 0)
        if isinstance(ex, int) and ex > 0:
            info = _get_node(ex)
            return ex, info
        title = str(spec["title"]).strip()
        body = str(spec.get("body") or "")
        labels = _normalize_plan_labels(spec.get("labels"))
        milestone = str(spec.get("milestone") or "").strip()
        cmd = ["issue", "create", "-R", repo, "--title", title, "--body-file", "-"]
        if milestone:
            cmd.extend(["--milestone", milestone])
        for lb in labels:
            cmd.extend(["--label", lb])
        url = run(cmd, stdin_text=body)
        num = int(url.rstrip("/").split("/")[-1])
        info = _get_node(num)
        return num, info

    def _maybe_transition(num: int, info: dict[str, Any], status_val: str) -> None:
        st = status_val.strip()
        if not st:
            return
        cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
        add_lb, rem_lbs = compute_status_label_delta(cur_labels, st)
        if add_lb in cur_labels and not rem_lbs:
            return
        edit_cmd = ["issue", "edit", str(num), "-R", repo, "--add-label", add_lb]
        for rlb in rem_lbs:
            edit_cmd.extend(["--remove-label", rlb])
        run(edit_cmd)

    if dry_run:
        for ep in epics_spec:
            ek = str(ep["key"]).strip()
            ex = ep.get("existing_issue", 0)
            id_map[ek] = ex if isinstance(ex, int) and ex > 0 else None
            planned_ops.append({
                "op": "reuse_epic" if id_map[ek] else "create_epic",
                "key": ek,
                "existing_issue": id_map[ek],
                "title": str(ep.get("title") or ""),
                "labels": _normalize_plan_labels(ep.get("labels")),
                "status": str(ep.get("status") or "").strip() or None,
            })
            subs_out: list[dict[str, Any]] = []
            for sub in ep.get("sub_issues") or []:
                sk = str(sub["key"]).strip()
                sex = sub.get("existing_issue", 0)
                id_map[sk] = sex if isinstance(sex, int) and sex > 0 else None
                planned_ops.append({
                    "op": "reuse_sub_issue" if id_map[sk] else "create_sub_issue",
                    "key": sk,
                    "epic_key": ek,
                    "existing_issue": id_map[sk],
                    "title": str(sub.get("title") or ""),
                    "labels": _normalize_plan_labels(sub.get("labels")),
                    "status": str(sub.get("status") or "").strip() or None,
                })
                planned_ops.append({"op": "link_sub_issue", "epic_key": ek, "issue_key": sk})
                subs_out.append({"key": sk, "number": id_map[sk], "linked": False})
            epics_out.append({"key": ek, "number": id_map[ek], "sub_issues": subs_out})
        for it in standalone_spec:
            ik = str(it["key"]).strip()
            iex = it.get("existing_issue", 0)
            id_map[ik] = iex if isinstance(iex, int) and iex > 0 else None
            planned_ops.append({
                "op": "reuse_issue" if id_map[ik] else "create_issue",
                "key": ik,
                "existing_issue": id_map[ik],
                "title": str(it.get("title") or ""),
                "labels": _normalize_plan_labels(it.get("labels")),
                "status": str(it.get("status") or "").strip() or None,
            })
            standalone_out.append({"key": ik, "number": id_map[ik]})
        return {
            "repo": repo,
            "dry_run": True,
            "required_labels": required_labels,
            "id_map": id_map,
            "planned_ops": planned_ops,
            "epics": epics_out,
            "standalone_issues": standalone_out,
        }

    do_preflight = (runner is None) if preflight_labels is None else bool(preflight_labels)
    if do_preflight:
        label_preflight = ensure_plan_labels(
            repo,
            required_labels,
            auto_create=auto_create_labels,
            runner=run,
        )
    else:
        label_preflight = {
            "required": required_labels,
            "created": [],
            "existing_count": None,
            "skipped": True,
        }

    for ep in epics_spec:
        ek = str(ep["key"]).strip()
        ep_num, ep_info = _create_or_reuse(ep)
        _maybe_transition(ep_num, ep_info, str(ep.get("status") or ""))
        id_map[ek] = ep_num
        subs_out = []
        for sub in ep.get("sub_issues") or []:
            sk = str(sub["key"]).strip()
            sub_spec = dict(sub)
            sub_ex = sub_spec.get("existing_issue", 0)
            if not (isinstance(sub_ex, int) and sub_ex > 0):
                sub_spec["body"] = ensure_parent_epic_body(str(sub_spec.get("body") or ""), ep_num)
            s_num, s_info = _create_or_reuse(sub_spec)
            link_res = link_subissue(
                ep_info["id"],
                s_info["id"],
                epic_number=ep_num,
                child_number=s_num,
                replace_parent=False,
                gql=run_gql,
            )
            _maybe_transition(s_num, s_info, str(sub.get("status") or ""))
            id_map[sk] = s_num
            sub_entry: dict[str, Any] = {"key": sk, "number": s_num, "linked": True}
            if link_res.get("already_linked"):
                sub_entry["already_linked"] = True
            subs_out.append(sub_entry)
        epics_out.append({"key": ek, "number": ep_num, "sub_issues": subs_out})

    for it in standalone_spec:
        ik = str(it["key"]).strip()
        i_num, i_info = _create_or_reuse(it)
        _maybe_transition(i_num, i_info, str(it.get("status") or ""))
        id_map[ik] = i_num
        standalone_out.append({"key": ik, "number": i_num})

    return {
        "repo": repo,
        "dry_run": False,
        "preflight_labels": label_preflight,
        "id_map": id_map,
        "epics": epics_out,
        "standalone_issues": standalone_out,
    }


def cmd_apply_plan(args: argparse.Namespace) -> int:
    if args.file == "-":
        if hasattr(sys.stdin, "reconfigure"):
            try:
                sys.stdin.reconfigure(encoding="utf-8-sig")
            except Exception:
                pass
        raw = sys.stdin.read().lstrip("\ufeff")
    else:
        raw = pathlib.Path(args.file).read_text(encoding="utf-8-sig")
    plan = json.loads(raw)
    if not isinstance(plan, dict):
        raise ValueError("Wave plan root must be a JSON object.")

    check_disjoint = bool(getattr(args, "check_disjoint", False))
    if check_disjoint:
        errs = validate_wave_plan(plan)
        if errs:
            raise ValueError("Invalid wave plan: " + "; ".join(errs))
        overlaps = find_epic_glob_overlaps(plan)
        if overlaps:
            print(_format_epic_glob_overlap_error(overlaps), file=sys.stderr)
            return 1

    explicit_repo = str(args.repo or plan.get("repo") or "").strip()
    if args.dry_run:
        repo = config_loader.resolve_github_repo(explicit=explicit_repo) or explicit_repo or "<unspecified>"
    else:
        repo = resolve_repo(explicit_repo)

    try:
        result = apply_wave_plan(
            plan,
            repo=repo,
            dry_run=bool(args.dry_run),
            auto_create_labels=not bool(getattr(args, "no_auto_create_labels", False)),
            preflight_labels=True,
            check_disjoint=check_disjoint,
        )
    except ValueError as exc:
        if check_disjoint and str(exc).startswith("Owned glob overlap detected"):
            print(str(exc), file=sys.stderr)
            return 1
        raise
    print(json.dumps(result, indent=2))
    return 0


def cmd_board(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    peer_cfg = config_loader.resolve_peer_swarms(cfg=_load_org_config())
    issues = [
        it
        for it in _parse_paginated_json_list(
            run_gh(["api", "--paginate", f"repos/{repo}/issues?state=open&per_page=100"])
        )
        if "pull_request" not in it
    ]
    peer_reports = evaluate_peer_swarm_lanes(issues, peer_cfg)
    epics, decisions, ready, active, blocked = [], [], [], [], []
    for it in issues:
        lbs = {lb["name"] for lb in it.get("labels", [])}
        ms = (it.get("milestone") or {}).get("title", "")
        owners = sorted(lb for lb in lbs if lb.startswith("owner:"))
        owner_badge = f" [{', '.join(owners)}]" if owners else ""
        line = f"- #{it['number']} {it['title']}{owner_badge}" + (f" (`{ms}`)" if ms else "")
        if is_container_issue(lbs):
            epics.append(line)
        elif "type:decision" in lbs or "status:blocked-decision" in lbs:
            decisions.append(line)
        elif "status:in-progress" in lbs or "status:in-review" in lbs:
            active.append(line)
        elif "status:blocked" in lbs or "status:blocked-compute" in lbs or "status:blocked-gpu" in lbs:
            blocked.append(line)
        else:
            ready.append(line)
    if getattr(args, "summary", False):
        summary_payload = {
            "repo": repo,
            "open": len(issues),
            "epics": len(epics),
            "decisions": len(decisions),
            "active": len(active),
            "ready": len(ready),
            "blocked": len(blocked),
        }
        if args.format == "json":
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
            return 0
        print(
            f"[gh_board] repo={repo} open={len(issues)} epics={len(epics)} "
            f"decisions={len(decisions)} active={len(active)} ready={len(ready)} blocked={len(blocked)}"
        )
        return 0
    if args.format == "json":
        print(json.dumps({"repo": repo, "open_count": len(issues), "peer_swarms": peer_reports, "issues": issues}, indent=2))
        return 0
    sections = [
        f"# GitHub Swarm Board — `{repo}` (`{len(issues)}` Open)",
    ]
    for pr in peer_reports:
        roles_str = ", ".join(pr["roles"]) if pr["roles"] else pr["owner_label"]
        hdr = (
            f"## Peer Swarm Lanes — {pr['name']} (`{roles_str}` · `{pr['owner_label']}` · "
            f"`{pr['feature_count']}/{pr['min_ready_feature_tickets']}` First-Class Feature Tickets)"
        )
        body_lines = list(pr["lines"]) or ["- *(none assigned — hogging risk!)*"]
        if not pr["healthy"]:
            relay_hint = f" and post menu on Relay Issue #{pr['relay_issue']}" if pr.get("relay_issue") else ""
            body_lines.insert(
                0,
                f"- **[ANTI-HOGGING GATE FAILED]** `{pr['name']}` has only `{pr['feature_count']}/{pr['min_ready_feature_tickets']}` "
                f"first-class feature tickets (`feature`/`type:feature`, zero hygiene/docs grunt work!). "
                f"Curate & label `{pr['owner_label']}` feature lanes{relay_hint} BEFORE spawning new local shifts!",
            )
        sections.append(hdr + "\n" + "\n".join(body_lines))
    sections.extend([
        f"## Active Epics (`{len(epics)}`)\n" + ("\n".join(epics) or "- *(none)*"),
        f"## Board / Human Decision Gates (`{len(decisions)}`)\n" + ("\n".join(decisions) or "- *(none)*"),
        f"## In Progress / In Review (`{len(active)}`)\n" + ("\n".join(active) or "- *(none)*"),
        f"## Ready Queue (`{len(ready)}`)\n" + ("\n".join(ready) or "- *(none)*"),
        f"## Blocked on GPU / Compute (`{len(blocked)}`)\n" + ("\n".join(blocked) or "- *(none)*"),
    ])
    print("\n\n".join(sections))
    return 0


SEVERITY_ORDER: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2}
FINDING_KINDS: tuple[str, ...] = (
    "merged_pr_unclosed_issue",
    "status_conflict",
    "stale_in_progress",
    "orphan_sub_issue",
    "missing_level_label",
)
MEGA_EPIC_FINDING_KINDS: tuple[str, ...] = (
    "mega_epic_orphan",
    "mega_epic_unlinked_epic",
    "mega_epic_starvation",
    "mega_epic_dormant_capability",
    "mega_epic_missing_sections",
    "mega_epic_label_mismatch",
    "mega_epic_relation_cycle",
    "mega_epic_close_readiness",
)
ALL_FINDING_KINDS: tuple[str, ...] = FINDING_KINDS + MEGA_EPIC_FINDING_KINDS
CAPABILITY_MATURITY_STAGES: tuple[str, ...] = (
    "PROPOSED",
    "IMPLEMENTED",
    "UNIT_VERIFIED",
    "INTEGRATION_VERIFIED",
    "LIVE_VERIFIED",
    "ADOPTED",
    "MEASURED_BENEFIT",
)
_DORMANT_MATURITY_STAGES: frozenset[str] = frozenset({
    "IMPLEMENTED",
    "UNIT_VERIFIED",
    "INTEGRATION_VERIFIED",
    "LIVE_VERIFIED",
})
_MATURITY_MARKER_RE = re.compile(
    r"<!--\s*fractalpus:maturity\s+stage=([A-Za-z_]+)\s*-->",
    re.IGNORECASE,
)
_MATURITY_TEXT_RE = re.compile(
    r"\bmaturity(?:\*\*)?\s*:\s*(?:\*\*)?`?([A-Za-z_]+)`?\b",
    re.IGNORECASE,
)
_MEGA_EPIC_OBJECTIVE_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*|[-*]\s*)?(?:\*\*)?(?:strategic\s+objective|north\s+star)\b"
    r"|<!--\s*fractalpus:(?:strategic[-_]objective|north[-_]star)\b",
    re.IGNORECASE,
)
_MEGA_EPIC_OUTCOME_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*|[-*]\s*)?(?:\*\*)?(?:adoption|outcome|success)(?:\s+criteria)?\b"
    r"|<!--\s*fractalpus:(?:adoption|outcome|success)\b",
    re.IGNORECASE,
)


def parse_maturity_stage(text: str) -> str | None:
    """Parse Maturity: <STAGE> or <!-- fractalpus:maturity stage=<STAGE> --> (case-insensitive)."""
    if not text:
        return None
    for regex in (_MATURITY_MARKER_RE, _MATURITY_TEXT_RE):
        for match in regex.finditer(text):
            stage = match.group(1).strip().upper()
            if stage in CAPABILITY_MATURITY_STAGES:
                return stage
    return None
_MEGA_EPIC_NON_CONTAINER_TYPES: frozenset[str] = frozenset({
    "type:feature",
    "type:bug",
    "type:hygiene",
    "type:spike",
})
_MEGA_EPIC_LEAF_LEVELS: frozenset[str] = frozenset({
    "level:l2",
    "level:l3",
})
_CYCLE_RELATION_KINDS: frozenset[str] = frozenset({
    "depends_on",
    "blocks",
    "portfolio_child",
})
_TERMINAL_CARD_STATUSES: frozenset[str] = frozenset({
    "retired",
    "completed",
    "done",
    "closed",
    "failed",
})
_CLOSING_CLAUSE_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s*:?\s+"
    r"((?:(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+)"
    r"(?:\s*(?:,|;|/|&|\band\b)\s*(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#\d+)*)"
)
_ISSUE_REF_NUM_RE = re.compile(r"#(\d+)\b")
_PARENT_EPIC_REF_RE = re.compile(
    r"(?i)(?:\b(?:epic|parent(?:\s+epic)?)\s*[:#-]?\s*#(\d+)|\bpart\s+of\s+#(\d+))\b"
)


def _label_names(issue: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for lb in issue.get("labels") or []:
        if isinstance(lb, dict) and lb.get("name"):
            val = str(lb["name"]).strip()
            if val:
                names.append(val)
        elif isinstance(lb, str) and lb.strip():
            names.append(lb.strip())
    return names


def _parse_positive_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    text = str(raw).strip().lstrip("#")
    if text.isdigit():
        val = int(text)
        return val if val > 0 else None
    return None


def _parse_iso_dt(raw: Any) -> _dt.datetime | None:
    if raw is None:
        return None
    if isinstance(raw, _dt.datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=_dt.timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_dt.timezone.utc)


def extract_closing_issue_refs(text: str) -> set[int]:
    """Extract issue numbers from closing keywords (Closes/Fixes/Resolves #N, multi-ref safe)."""
    if not text:
        return set()
    refs: set[int] = set()
    for match in _CLOSING_CLAUSE_RE.finditer(text):
        clause = match.group(1)
        for num_match in _ISSUE_REF_NUM_RE.finditer(clause):
            num = int(num_match.group(1))
            if num > 0:
                refs.add(num)
    return refs


def _pr_closing_refs(pr: dict[str, Any]) -> set[int]:
    refs = extract_closing_issue_refs(f"{pr.get('title') or ''}\n{pr.get('body') or ''}")
    for item in pr.get("closingIssuesReferences") or []:
        if isinstance(item, dict):
            num = _parse_positive_int(item.get("number"))
        else:
            num = _parse_positive_int(item)
        if num is not None:
            refs.add(num)
    return refs


def _pr_mentions_issue(pr: dict[str, Any], issue_num: int) -> bool:
    if issue_num in _pr_closing_refs(pr):
        return True
    title = str(pr.get("title") or "")
    return bool(re.search(rf"(?<!\w)#{issue_num}\b", title))


def _issue_has_parent_epic(issue: dict[str, Any]) -> bool:
    for key in ("parent_issue", "parent", "parentIssue"):
        val = issue.get(key)
        if isinstance(val, dict):
            if _parse_positive_int(val.get("number")) is not None:
                return True
        elif _parse_positive_int(val) is not None:
            return True
    combined = f"{issue.get('title') or ''}\n{issue.get('body') or ''}"
    return bool(_PARENT_EPIC_REF_RE.search(combined))


def load_ops_shift_cards(ops_dir: str | pathlib.Path) -> list[dict[str, Any]]:
    """Walk an ops directory for pcp_card.json shift cards, tolerating malformed or missing files."""
    root = pathlib.Path(ops_dir)
    if not root.exists() or not root.is_dir():
        return []
    cards: list[dict[str, Any]] = []
    for card_path in sorted(root.rglob("pcp_card.json")):
        try:
            raw = json.loads(card_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(raw, dict):
            continue
        retired_utc = str(raw.get("retired_utc") or "").strip()
        status = str(raw.get("status") or "").strip().lower()
        done_path = card_path.parent / "DONE.json"
        done_present = False
        done_status = ""
        if done_path.is_file():
            done_present = True
            try:
                done_raw = json.loads(done_path.read_text(encoding="utf-8-sig"))
                if isinstance(done_raw, dict):
                    done_status = str(done_raw.get("status") or "").strip().lower()
            except (OSError, ValueError, TypeError):
                pass
        if retired_utc and not status:
            status = "retired"
        elif not status and done_status:
            status = done_status
        elif not status and done_present:
            status = "completed"
        elif not status:
            status = "active"
        is_terminal = bool(retired_utc) or done_present or status in _TERMINAL_CARD_STATUSES
        cards.append({
            "path": str(card_path),
            "conversation_id": str(raw.get("conversation_id") or "").strip(),
            "slot": str(raw.get("slot") or "").strip(),
            "ticket_issue": _parse_positive_int(raw.get("ticket_issue")),
            "epic_issue": _parse_positive_int(raw.get("epic_issue")),
            "status": status,
            "retired_utc": retired_utc,
            "done_present": done_present,
            "is_terminal": is_terminal,
        })
    return cards


def _extract_issue_parent_number(issue: dict[str, Any]) -> int | None:
    for key in ("parent_issue", "parent", "parentIssue"):
        val = issue.get(key)
        if isinstance(val, dict):
            num = _parse_positive_int(val.get("number"))
            if num is not None:
                return num
        else:
            num = _parse_positive_int(val)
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
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in items:
        if isinstance(item, dict):
            num = _parse_positive_int(item.get("number"))
            state = str(item.get("state") or "").strip().upper()
        else:
            num = _parse_positive_int(item)
            state = ""
        if num is not None and num not in seen:
            seen.add(num)
            out.append({"number": num, "state": state})
    return out


def _collect_issue_relations(issue: dict[str, Any]) -> list[dict[str, Any]]:
    rels: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for item in parse_issue_relations(str(issue.get("body") or "")):
        key = (item["kind"], item["target"])
        if key not in seen:
            seen.add(key)
            rels.append(item)
    raw_comments = issue.get("comments")
    if isinstance(raw_comments, dict):
        comment_items = raw_comments.get("nodes") or []
    elif isinstance(raw_comments, list):
        comment_items = raw_comments
    else:
        comment_items = []
    for entry in comment_items:
        if isinstance(entry, dict):
            comment_text = str(entry.get("body") or "")
        elif isinstance(entry, str):
            comment_text = entry
        else:
            continue
        for item in parse_issue_relations(comment_text):
            key = (item["kind"], item["target"])
            if key not in seen:
                seen.add(key)
                rels.append(item)
    raw_rels = issue.get("relations")
    if isinstance(raw_rels, list):
        for item in raw_rels:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            target = _parse_positive_int(item.get("target") if "target" in item else item.get("to"))
            if kind in VALID_RELATION_KINDS and target is not None:
                key = (kind, target)
                if key not in seen:
                    seen.add(key)
                    rels.append({"kind": kind, "target": target})
    return rels


def _find_relation_cycles(
    edges: dict[int, list[int]],
    open_issue_nums: set[int],
) -> list[tuple[int, list[int]]]:
    """Find unique directed elementary cycles involving at least one open issue on the board."""
    canonical_cycles: dict[tuple[int, ...], list[int]] = {}
    all_nodes = sorted(set(edges.keys()) | {t for targets in edges.values() for t in targets})

    for start in all_nodes:
        stack: list[tuple[int, list[int], set[int]]] = [(start, [start], {start})]
        while stack:
            node, path, on_path = stack.pop()
            for nxt in sorted(edges.get(node, [])):
                if nxt < start:
                    continue
                if nxt == start:
                    if any(n in open_issue_nums for n in path):
                        canon = tuple(path)
                        if canon not in canonical_cycles:
                            canonical_cycles[canon] = [*path, start]
                elif nxt not in on_path:
                    stack.append((nxt, [*path, nxt], on_path | {nxt}))

    result = [(canon[0], full_path) for canon, full_path in sorted(canonical_cycles.items())]
    return result


def analyze_board_drift(
    issues: list[dict[str, Any]],
    *,
    open_prs: list[dict[str, Any]] | None = None,
    merged_prs: list[dict[str, Any]] | None = None,
    shift_cards: list[dict[str, Any]] | None = None,
    ops_dir_provided: bool = False,
    stale_hours: float = 24.0,
    now: _dt.datetime | None = None,
    repo: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    """Pure offline drift analysis across open issues, PRs, and optional ops shift cards."""
    if stale_hours < 0:
        raise ValueError(f"stale_hours must be >= 0, got {stale_hours!r}")
    ref_now = _parse_iso_dt(now) or _dt.datetime.now(_dt.timezone.utc)
    open_pr_list = [p for p in (open_prs or []) if isinstance(p, dict)]
    merged_pr_list = [p for p in (merged_prs or []) if isinstance(p, dict)]
    card_list = [c for c in (shift_cards or []) if isinstance(c, dict)]

    # Index merged PRs by closing issue references.
    merged_by_issue: dict[int, list[int]] = {}
    for pr in merged_pr_list:
        pr_num = _parse_positive_int(pr.get("number"))
        if pr_num is None:
            continue
        for ref_num in _pr_closing_refs(pr):
            merged_by_issue.setdefault(ref_num, [])
            if pr_num not in merged_by_issue[ref_num]:
                merged_by_issue[ref_num].append(pr_num)

    # Index shift cards by ticket_issue.
    cards_by_issue: dict[int, list[dict[str, Any]]] = {}
    for card in card_list:
        t_num = _parse_positive_int(card.get("ticket_issue"))
        if t_num is not None:
            cards_by_issue.setdefault(t_num, []).append(card)

    repo_flag = f" -R {repo}" if repo else ""
    findings: list[dict[str, Any]] = []
    open_issues_checked = 0

    # Pre-index all issues (open and closed) for mega-epic & relation cycle checks.
    issue_by_num: dict[int, dict[str, Any]] = {}
    state_by_num: dict[int, str] = {}
    open_issue_nums: set[int] = set()
    mega_epic_nums: set[int] = set()
    open_mega_epic_nums: set[int] = set()
    mega_children: dict[int, dict[int, str]] = {}
    relation_edges: dict[int, list[int]] = {}

    for issue in issues:
        if not isinstance(issue, dict):
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        issue_by_num[num] = issue
        state_by_num[num] = state
        lower_set = {lb.lower() for lb in _label_names(issue)}
        if state == "OPEN":
            open_issue_nums.add(num)
        if "type:mega-epic" in lower_set:
            mega_epic_nums.add(num)
            if state == "OPEN":
                open_mega_epic_nums.add(num)
            mega_children.setdefault(num, {})

    for num, issue in issue_by_num.items():
        rels = _collect_issue_relations(issue)
        for rel in rels:
            if rel["kind"] in _CYCLE_RELATION_KINDS:
                # Unified waits-on / depends-on edge direction:
                # A depends_on B -> A -> B; A blocks B -> B -> A; A portfolio_child B -> A -> B
                if rel["kind"] == "blocks":
                    src, dst = rel["target"], num
                else:
                    src, dst = num, rel["target"]
                targets = relation_edges.setdefault(src, [])
                if dst not in targets:
                    targets.append(dst)
            if num in mega_epic_nums and rel["kind"] == "portfolio_child":
                child_num = rel["target"]
                mega_children[num].setdefault(child_num, state_by_num.get(child_num, ""))
        if num in mega_epic_nums:
            for sub in _extract_issue_subissues(issue):
                child_num = sub["number"]
                child_state = sub["state"] or state_by_num.get(child_num, "")
                mega_children[num][child_num] = child_state
        parent_num = _extract_issue_parent_number(issue)
        if parent_num is not None and parent_num in mega_epic_nums:
            mega_children[parent_num][num] = state_by_num.get(num, "")

    children_of_any_mega: set[int] = set()
    for ch_map in mega_children.values():
        children_of_any_mega.update(ch_map.keys())

    for issue in issues:
        if not isinstance(issue, dict):
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        if state != "OPEN":
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is None:
            continue
        open_issues_checked += 1
        title = str(issue.get("title") or "").strip()
        labels = _label_names(issue)
        lower_labels = [lb.lower() for lb in labels]
        lower_set = set(lower_labels)
        is_epic = is_container_issue(lower_labels)
        is_mega_epic = "type:mega-epic" in lower_set
        is_regular_epic = "type:epic" in lower_set and not is_mega_epic

        # 1. status_conflict (P0)
        status_labels = sorted({lb for lb in lower_labels if lb.startswith("status:")})
        if len(status_labels) > 1:
            joined = ", ".join(status_labels)
            target = status_labels[0].removeprefix("status:")
            findings.append({
                "severity": "P0",
                "kind": "status_conflict",
                "issue_number": num,
                "title": title,
                "reason": f"Issue carries multiple status labels simultaneously: {joined}.",
                "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status {target}",
            })

        # 2. merged_pr_unclosed_issue (P0)
        merged_refs = sorted(merged_by_issue.get(num, []))
        if merged_refs:
            pr_list_str = ", ".join(f"#{p}" for p in merged_refs)
            findings.append({
                "severity": "P0",
                "kind": "merged_pr_unclosed_issue",
                "issue_number": num,
                "title": title,
                "reason": f"Issue remained open after merged PR closing ref(s): {pr_list_str}.",
                "remediation": f'gh issue close {num}{repo_flag} --comment "Closed by merged PR {pr_list_str}"',
            })

        # 3. stale_in_progress (P0 if linked shift card(s) retired/completed; else P1)
        if "status:in-progress" in lower_set:
            has_open_pr = any(_pr_mentions_issue(pr, num) for pr in open_pr_list)
            ts = _parse_iso_dt(issue.get("updatedAt")) or _parse_iso_dt(issue.get("createdAt"))
            age_hours = (ref_now - ts).total_seconds() / 3600.0 if ts is not None else None
            if ops_dir_provided:
                linked = cards_by_issue.get(num, [])
                if linked and all(bool(c.get("is_terminal")) for c in linked):
                    statuses = sorted({str(c.get("status") or "retired") for c in linked})
                    findings.append({
                        "severity": "P0",
                        "kind": "stale_in_progress",
                        "issue_number": num,
                        "title": title,
                        "reason": (
                            f"Issue is status:in-progress but linked shift card(s) are already "
                            f"terminal ({', '.join(statuses)})."
                        ),
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status {'in-review' if has_open_pr else 'ready'}",
                    })
                elif not linked:
                    findings.append({
                        "severity": "P1",
                        "kind": "stale_in_progress",
                        "issue_number": num,
                        "title": title,
                        "reason": "Issue is status:in-progress with no linked shift card found in --ops-dir.",
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status {'in-review' if has_open_pr else 'ready'}",
                    })
                elif not has_open_pr and age_hours is not None and age_hours > stale_hours:
                    findings.append({
                        "severity": "P1",
                        "kind": "stale_in_progress",
                        "issue_number": num,
                        "title": title,
                        "reason": (
                            f"Issue is status:in-progress with no open PR and last updated "
                            f"{age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                        ),
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status ready",
                    })
            elif not has_open_pr and age_hours is not None and age_hours > stale_hours:
                findings.append({
                    "severity": "P1",
                    "kind": "stale_in_progress",
                    "issue_number": num,
                    "title": title,
                    "reason": (
                        f"Issue is status:in-progress with no open PR and last updated "
                        f"{age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                    ),
                    "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status ready",
                })

        # 4. orphan_sub_issue (P1)
        if "level:l2" in lower_set and not is_epic and not _issue_has_parent_epic(issue):
            findings.append({
                "severity": "P1",
                "kind": "orphan_sub_issue",
                "issue_number": num,
                "title": title,
                "reason": "Issue is labeled level:L2 with no parent Epic metadata or Epic #N reference.",
                "remediation": f"fractalpus board link{repo_flag} --epic <EPIC_NUM> --issue {num}",
            })

        # 5. missing_level_label (P2)
        has_level = any(lb.startswith("level:l") for lb in lower_labels)
        if not is_epic and not has_level:
            findings.append({
                "severity": "P2",
                "kind": "missing_level_label",
                "issue_number": num,
                "title": title,
                "reason": "Open non-epic issue is missing a level:L* label.",
                "remediation": f"gh issue edit {num}{repo_flag} --add-label level:L2",
            })

        # 6. mega_epic_orphan / mega_epic_close_readiness / mega_epic_starvation (P1)
        updated_ts = _parse_iso_dt(issue.get("updatedAt"))
        updated_age_hours = (ref_now - updated_ts).total_seconds() / 3600.0 if updated_ts is not None else None
        if is_mega_epic:
            child_map = mega_children.get(num, {})
            if not child_map:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_orphan",
                    "issue_number": num,
                    "title": title,
                    "reason": "Open type:mega-epic has zero linked children (no subIssues, portfolio_child relation, or child parent link).",
                    "remediation": f"fractalpus board relate{repo_flag} --from {num} --to <EPIC_NUM> --kind portfolio_child --link",
                })
            else:
                child_states = [st or state_by_num.get(cnum, "") for cnum, st in child_map.items()]
                all_closed = bool(child_states) and all(st == "CLOSED" for st in child_states)
                if all_closed:
                    findings.append({
                        "severity": "P1",
                        "kind": "mega_epic_close_readiness",
                        "issue_number": num,
                        "title": title,
                        "reason": (
                            f"All {len(child_map)} linked child issue(s) are CLOSED; "
                            "Mega-Epic is ready to close with a portfolio rollup receipt."
                        ),
                        "remediation": f'fractalpus board close{repo_flag} --issue {num} --comment "Verified all {len(child_map)} child issues closed"',
                    })
                elif "status:in-review" in lower_set and any(st == "OPEN" for st in child_states):
                    open_children = sorted(cnum for cnum, st in child_map.items() if (st or state_by_num.get(cnum, "")) == "OPEN")
                    open_str = ", ".join(f"#{c}" for c in open_children)
                    findings.append({
                        "severity": "P1",
                        "kind": "mega_epic_close_readiness",
                        "issue_number": num,
                        "title": title,
                        "reason": f"Mega-Epic is labeled status:in-review while linked child issue(s) remain OPEN: {open_str}.",
                        "remediation": f"fractalpus board transition{repo_flag} --issue {num} --status in-progress",
                    })
                if not all_closed and updated_age_hours is not None and updated_age_hours > stale_hours:
                    has_active_child = False
                    for cnum in child_map:
                        child_obj = issue_by_num.get(cnum)
                        if not child_obj:
                            continue
                        child_lbs = {lb.lower() for lb in _label_names(child_obj)}
                        if "status:in-progress" in child_lbs or "status:in-review" in child_lbs:
                            has_active_child = True
                            break
                    if not has_active_child:
                        findings.append({
                            "severity": "P1",
                            "kind": "mega_epic_starvation",
                            "issue_number": num,
                            "title": title,
                            "reason": (
                                f"Open type:mega-epic has {len(child_map)} linked child(ren) with none "
                                f"status:in-progress/status:in-review and was last updated "
                                f"{updated_age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                            ),
                            "remediation": f"fractalpus board transition{repo_flag} --issue <CHILD_NUM> --status in-progress",
                        })

            body_text = str(issue.get("body") or "")
            missing_secs: list[str] = []
            if not _MEGA_EPIC_OBJECTIVE_RE.search(body_text):
                missing_secs.append("Strategic Objective / North Star")
            if not _MEGA_EPIC_OUTCOME_RE.search(body_text):
                missing_secs.append("Adoption / Outcome / Success criteria")
            if missing_secs:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_missing_sections",
                    "issue_number": num,
                    "title": title,
                    "reason": f"Open type:mega-epic is missing required North Star section(s): {', '.join(missing_secs)}.",
                    "remediation": f"gh issue edit {num}{repo_flag} --body-file <updated_body.md>",
                })

        # 6b. mega_epic_dormant_capability (P1)
        if (is_mega_epic or is_regular_epic) and updated_age_hours is not None and updated_age_hours > stale_hours:
            stage = parse_maturity_stage(str(issue.get("body") or ""))
            if stage in _DORMANT_MATURITY_STAGES:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_dormant_capability",
                    "issue_number": num,
                    "title": title,
                    "reason": (
                        f"Issue declares maturity stage {stage} (not yet ADOPTED/MEASURED_BENEFIT) "
                        f"and was last updated {updated_age_hours:.1f}h ago (> {stale_hours:g}h threshold)."
                    ),
                    "remediation": f"Update adoption plan or advance Maturity stage on #{num}.",
                })

        # 7. mega_epic_unlinked_epic (P1)
        if is_regular_epic and open_mega_epic_nums:
            parent_num = _extract_issue_parent_number(issue)
            has_mega_parent = (parent_num is not None and parent_num in mega_epic_nums) or (num in children_of_any_mega)
            if not has_mega_parent:
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_unlinked_epic",
                    "issue_number": num,
                    "title": title,
                    "reason": "Open type:epic is not linked to any parent type:mega-epic.",
                    "remediation": f"fractalpus board relate{repo_flag} --from <MEGA_EPIC_NUM> --to {num} --kind portfolio_child --link",
                })

        # 8. mega_epic_label_mismatch (P1)
        if is_mega_epic:
            bad_labels: list[str] = []
            if "type:epic" in lower_set:
                bad_labels.append("type:epic")
            bad_labels.extend(sorted(lower_set & _MEGA_EPIC_NON_CONTAINER_TYPES))
            bad_labels.extend(sorted(lower_set & _MEGA_EPIC_LEAF_LEVELS))
            if bad_labels:
                rem_flags = " ".join(f"--remove-label {lb}" for lb in bad_labels)
                findings.append({
                    "severity": "P1",
                    "kind": "mega_epic_label_mismatch",
                    "issue_number": num,
                    "title": title,
                    "reason": f"Open type:mega-epic carries conflicting label(s): {', '.join(bad_labels)}.",
                    "remediation": f"gh issue edit {num}{repo_flag} {rem_flags}",
                })

    # 9. mega_epic_relation_cycle (P0) — one finding per cycle anchored on min(cycle_nodes).
    for anchor, cycle_path in _find_relation_cycles(relation_edges, open_issue_nums):
        cycle_str = " -> ".join(f"#{n}" for n in cycle_path)
        anchor_title = str((issue_by_num.get(anchor) or {}).get("title") or "").strip()
        findings.append({
            "severity": "P0",
            "kind": "mega_epic_relation_cycle",
            "issue_number": anchor,
            "title": anchor_title,
            "reason": f"Directed relation cycle detected: {cycle_str}.",
            "remediation": f"Remove cyclic relation marker/link on #{anchor} ({cycle_str}).",
        })

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 99), f["kind"], f["issue_number"]))

    by_severity = {"P0": 0, "P1": 0, "P2": 0}
    by_kind = {kind: 0 for kind in ALL_FINDING_KINDS}
    for f in findings:
        sev = f["severity"]
        by_severity[sev] = by_severity.get(sev, 0) + 1
        by_kind[f["kind"]] = by_kind.get(f["kind"], 0) + 1

    strict_failed = bool(strict and by_severity["P0"] > 0)
    return {
        "repo": repo,
        "checked_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale_hours": float(stale_hours),
        "ops_dir_provided": bool(ops_dir_provided),
        "summary": {
            "open_issues_checked": open_issues_checked,
            "open_prs_checked": len(open_pr_list),
            "merged_prs_checked": len(merged_pr_list),
            "shift_cards_checked": len(card_list),
            "total_findings": len(findings),
            "by_severity": by_severity,
            "by_kind": by_kind,
        },
        "findings": findings,
        "strict_failed": strict_failed,
    }


def render_board_audit_markdown(report: dict[str, Any]) -> str:
    """Render a crisp Markdown drift-audit action report grouped by severity."""
    repo = str(report.get("repo") or "<unspecified>")
    summary = report.get("summary") or {}
    by_sev = summary.get("by_severity") or {}
    findings = list(report.get("findings") or [])
    lines = [
        f"# Board Drift Audit — `{repo}`",
        "",
        (
            f"Checked `{summary.get('open_issues_checked', 0)}` open issues, "
            f"`{summary.get('open_prs_checked', 0)}` open PRs, "
            f"`{summary.get('merged_prs_checked', 0)}` merged PRs, "
            f"`{summary.get('shift_cards_checked', 0)}` shift cards | "
            f"Findings: **{summary.get('total_findings', len(findings))}** "
            f"(P0: `{by_sev.get('P0', 0)}`, P1: `{by_sev.get('P1', 0)}`, P2: `{by_sev.get('P2', 0)}`)"
        ),
    ]
    if not findings:
        lines.extend(["", "No board drift detected."])
        return "\n".join(lines)

    for sev in ("P0", "P1", "P2"):
        group = [f for f in findings if f.get("severity") == sev]
        if not group:
            continue
        lines.extend(["", f"## {sev} ({len(group)})"])
        for f in group:
            lines.append(
                f"- **#{f['issue_number']} {f['title']}** (`{f['kind']}`): {f['reason']}\n"
                f"  - Fix: `{f['remediation']}`"
            )
    if report.get("strict_failed"):
        lines.extend(["", "**STRICT GATE FAILED:** One or more P0 findings require remediation."])
    return "\n".join(lines)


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
    nums = sorted({n for n in (_parse_positive_int(x) for x in issue_numbers) if n is not None})
    if not nums:
        return {}
    run = runner or run_gh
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
                parent_num = _parse_positive_int(parent_node.get("number"))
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
    nums = sorted({n for n in (_parse_positive_int(x) for x in issue_numbers) if n is not None})
    if not nums:
        return {}
    run = runner or run_gh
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
                snum = _parse_positive_int(sn.get("number"))
                if snum is None or snum in seen:
                    continue
                seen.add(snum)
                normalized.append({
                    "number": snum,
                    "state": str(sn.get("state") or "OPEN").strip().upper(),
                })
            if page_info.get("hasNextPage") and runner is None:
                try:
                    full_list = fetch_paginated_subissues(repo, n)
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
    has_open_mega_epic = any(
        isinstance(issue, dict)
        and str(issue.get("state") or "OPEN").strip().upper() == "OPEN"
        and _has_mega_epic_label(_label_names(issue))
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
        lower_set = {lb.lower() for lb in _label_names(issue)}
        num = _parse_positive_int(issue.get("number"))
        if "type:mega-epic" in lower_set:
            if num is not None and not issue.get("subIssues"):
                mega_nums.append(num)
            continue
        is_l2_leaf = "level:l2" in lower_set and not is_container_issue(lower_set)
        is_epic_for_mega = has_open_mega_epic and "type:epic" in lower_set
        if is_l2_leaf and not _issue_has_parent_epic(issue):
            pass
        elif is_epic_for_mega and _extract_issue_parent_number(issue) is None:
            pass
        else:
            continue
        if num is not None:
            candidate_nums.append(num)
    if not candidate_nums and not mega_nums:
        return issues
    parent_map = fetch_native_parent_links(repo, candidate_nums, runner=runner) if candidate_nums else {}
    subissues_map = fetch_native_subissues(repo, mega_nums, runner=runner) if mega_nums else {}
    if not parent_map and not subissues_map:
        return issues
    enriched: list[dict[str, Any]] = []
    for issue in issues:
        if isinstance(issue, dict):
            num = _parse_positive_int(issue.get("number"))
            copy = None
            if num is not None and num in parent_map and _extract_issue_parent_number(issue) is None:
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


VALID_CLOSING_KEYWORDS: tuple[str, ...] = ("Closes", "Fixes", "Resolves")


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
    owner, name = _split_repo_owner_name(repo)
    run_gql = gql or graphql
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
                parsed_root = _parse_positive_int(issue_node.get("number"))
                root_num = parsed_root if parsed_root is not None else int(issue_number)
                root_state = str(issue_node.get("state") or "OPEN").strip().upper() or "OPEN"
                root_title = str(issue_node.get("title") or "")
            conn = issue_node.get("subIssues")
            if not isinstance(conn, dict):
                break
            for node in conn.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                num = _parse_positive_int(node.get("number"))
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


def format_pr_closes_lines(
    root_issue: int,
    sub_issues: list[dict[str, Any]],
    *,
    include_closed: bool = False,
    keyword: str = "Closes",
    fmt: str = "text",
    repo: str = "",
) -> dict[str, Any]:
    """Format PR closing-keyword references for a root issue and its sub-issues."""
    if isinstance(root_issue, bool) or not isinstance(root_issue, int) or root_issue <= 0:
        raise ValueError(f"root_issue must be a positive integer, got {root_issue!r}")
    keyword_map = {kw.lower(): kw for kw in VALID_CLOSING_KEYWORDS}
    canonical_keyword = keyword_map.get(str(keyword or "").strip().lower())
    if canonical_keyword is None:
        raise ValueError(
            f"Invalid closing keyword {keyword!r}; expected one of {VALID_CLOSING_KEYWORDS}"
        )
    norm_fmt = str(fmt or "").strip().lower()
    if norm_fmt not in {"text", "markdown", "lines", "json"}:
        raise ValueError(
            f"Invalid format {fmt!r}; expected one of ('text', 'markdown', 'lines', 'json')"
        )

    root_num = int(root_issue)
    open_sub_issues: list[int] = []
    closed_sub_issues: list[int] = []
    seen: set[int] = {root_num}
    for entry in sub_issues or []:
        if not isinstance(entry, dict):
            continue
        num = _parse_positive_int(entry.get("number"))
        if num is None or num in seen:
            continue
        seen.add(num)
        state = str(entry.get("state") or "").strip().upper()
        if state == "CLOSED":
            closed_sub_issues.append(num)
        else:
            open_sub_issues.append(num)

    open_sub_issues.sort()
    closed_sub_issues.sort()
    if include_closed:
        included_children = sorted(open_sub_issues + closed_sub_issues)
        closed_sub_issues_skipped: list[int] = []
    else:
        included_children = list(open_sub_issues)
        closed_sub_issues_skipped = list(closed_sub_issues)

    all_issues = [root_num, *included_children]
    lines = [f"{canonical_keyword} #{n}" for n in all_issues]
    footer = ", ".join(lines)
    payload: dict[str, Any] = {
        "repo": repo,
        "issue": root_num,
        "issues": all_issues,
        "open_sub_issues": open_sub_issues,
        "closed_sub_issues_skipped": closed_sub_issues_skipped,
        "footer": footer,
        "lines": lines,
    }
    if norm_fmt == "text":
        rendered = footer
    elif norm_fmt in ("markdown", "lines"):
        rendered = "\n".join(lines)
    else:
        rendered = json.dumps(payload)

    return {
        **payload,
        "keyword": canonical_keyword,
        "format": norm_fmt,
        "rendered": rendered,
    }


def cmd_pr_closes(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    fmt = "json" if getattr(args, "json", False) else getattr(args, "format", "text")
    tree = fetch_issue_subissues(
        repo,
        args.issue,
        recursive=bool(getattr(args, "recursive", True)),
    )
    result = format_pr_closes_lines(
        args.issue,
        tree["sub_issues"],
        include_closed=bool(getattr(args, "include_closed", False)),
        keyword=getattr(args, "keyword", "Closes"),
        fmt=fmt,
        repo=repo,
    )
    print(result["rendered"])
    return 0


def _split_repo_owner_name(repo: str) -> tuple[str, str]:
    parts = [p.strip() for p in str(repo or "").split("/")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Expected repo in 'owner/name' format, got {repo!r}")
    return parts[0], parts[1]


def fetch_paginated_subissues(
    repo: str,
    issue_number: int,
    *,
    page_size: int = 100,
    max_pages: int = 20,
    gql=None,
) -> list[dict[str, Any]]:
    """Walk repository.issue(number).subIssues via GraphQL cursor pagination."""
    owner, name = _split_repo_owner_name(repo)
    run_gql = gql or graphql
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
            num = _parse_positive_int(node.get("number"))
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
    num = _parse_positive_int(node.get("number"))
    raw_labels = node.get("labels")
    label_items = raw_labels.get("nodes") or [] if isinstance(raw_labels, dict) else (raw_labels or [])
    labels: list[dict[str, str]] = []
    for lb in label_items:
        name = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(name, str) and name.strip():
            labels.append({"name": name.strip()})

    raw_parent = node.get("parent")
    parent_num = _parse_positive_int(raw_parent.get("number")) if isinstance(raw_parent, dict) else _parse_positive_int(raw_parent)
    parent: dict[str, int] | None = {"number": parent_num} if parent_num is not None else None

    raw_subs = node.get("subIssues")
    sub_issues: list[dict[str, Any]] = []
    if isinstance(raw_subs, dict):
        page_info = raw_subs.get("pageInfo") or {}
        if page_info.get("hasNextPage") and num is not None:
            sub_issues = fetch_paginated_subissues(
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
                snum = _parse_positive_int(sn.get("number"))
                if snum is None or snum in seen_subs:
                    continue
                seen_subs.add(snum)
                sub_issues.append({
                    "number": snum,
                    "state": str(sn.get("state") or "OPEN").strip().upper(),
                })
    elif isinstance(raw_subs, list):
        sub_issues = _extract_issue_subissues(node)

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
    owner, name = _split_repo_owner_name(repo)
    run_gql = gql or graphql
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
                _normalize_graphql_issue(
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


def _fetch_audit_data(
    repo: str,
    *,
    merged_limit: int = 100,
    use_cursor_pagination: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    def _list_issues() -> list[dict[str, Any]]:
        return json.loads(
            run_gh([
                "issue", "list", "-R", repo, "--state", "open", "--limit", "200",
                "--json", "number,title,body,labels,state,createdAt,updatedAt,url",
            ]) or "[]"
        )

    if use_cursor_pagination:
        try:
            issues = fetch_paginated_issues(repo)
        except Exception:
            issues = _enrich_native_parent_links(repo, _list_issues())
    else:
        issues = _list_issues()
        if len(issues) >= 200:
            try:
                issues = fetch_paginated_issues(repo)
            except Exception:
                issues = _enrich_native_parent_links(repo, issues)
        else:
            issues = _enrich_native_parent_links(repo, issues)
    open_prs = json.loads(
        run_gh([
            "pr", "list", "-R", repo, "--state", "open", "--limit", "100",
            "--json", "number,title,body,headRefName,url,closingIssuesReferences",
        ]) or "[]"
    )
    if len(open_prs) >= 100:
        open_prs = _parse_paginated_json_list(
            run_gh(["api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100"])
        )
    merged_prs = json.loads(
        run_gh([
            "pr", "list", "-R", repo, "--state", "merged", "--limit", str(merged_limit),
            "--json", "number,title,body,mergedAt,url,closingIssuesReferences",
        ]) or "[]"
    )
    return issues, open_prs, merged_prs


def cmd_audit(args: argparse.Namespace) -> int:
    if args.stale_hours < 0:
        raise ValueError(f"--stale-hours must be >= 0, got {args.stale_hours!r}")
    repo = resolve_repo(args.repo)
    issues, open_prs, merged_prs = _fetch_audit_data(repo)
    ops_dir = str(args.ops_dir or "").strip()
    ops_dir_provided = bool(ops_dir)
    shift_cards = load_ops_shift_cards(ops_dir) if ops_dir_provided else []
    report = analyze_board_drift(
        issues,
        open_prs=open_prs,
        merged_prs=merged_prs,
        shift_cards=shift_cards,
        ops_dir_provided=ops_dir_provided,
        stale_hours=float(args.stale_hours),
        repo=repo,
        strict=bool(args.strict),
    )
    if getattr(args, "summary", False):
        summary = report.get("summary") or {}
        by_sev = summary.get("by_severity") or {}
        summary_payload = {
            "repo": repo,
            "total": summary.get("total_findings", 0),
            "P0": by_sev.get("P0", 0),
            "P1": by_sev.get("P1", 0),
            "P2": by_sev.get("P2", 0),
            "strict_failed": bool(report.get("strict_failed", False)),
        }
        if args.json:
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
        else:
            print(
                f"[gh_board audit] repo={repo} total={summary_payload['total']} "
                f"P0={summary_payload['P0']} P1={summary_payload['P1']} P2={summary_payload['P2']} "
                f"strict_failed={summary_payload['strict_failed']}"
            )
        return 1 if report["strict_failed"] else 0
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_board_audit_markdown(report))
    return 1 if report["strict_failed"] else 0


def cmd_milestone(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    action = args.milestone_action
    if action == "list":
        result = roadmap_sync.list_milestones(repo, state=args.state)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            for ms in result:
                print(f"#{ms.get('number')} [{ms.get('state')}] {ms.get('title')}")
        return 0
    if action == "create":
        title = roadmap_sync.read_text_arg(
            (args.title if args.title is not None else None),
            (args.title_file if args.title_file is not None else None),
            label="title",
        ).strip()
        if not title:
            raise ValueError("Milestone title cannot be empty.")
        description = ""
        if args.description is not None or args.body_file is not None:
            description = roadmap_sync.read_text_arg(
                args.description,
                args.body_file,
                label="description",
            )
        result = roadmap_sync.create_milestone(
            repo,
            title=title,
            description=description,
            due_on=args.due_on or None,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Created milestone #{result.get('number')}: {result.get('title')}")
        return 0
    if action == "close":
        result = roadmap_sync.close_milestone(
            repo,
            number=args.number,
            title=args.title,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Closed milestone #{result.get('number')}: {result.get('title')}")
        return 0
    if action == "assign":
        result = roadmap_sync.assign_milestone(
            repo,
            issue_number=args.issue,
            number=args.number,
            title=args.title,
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            ms = result.get("milestone") or {}
            print(f"Assigned issue #{args.issue} to milestone #{ms.get('number')}: {ms.get('title')}")
        return 0
    raise ValueError(f"Unknown milestone action: {action!r}")


def cmd_project_sync(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    result = roadmap_sync.sync_project_v2(
        repo,
        project_number=args.project_number,
        owner=args.owner or None,
        dry_run=bool(args.dry_run),
    )
    if result.get("ok") is False:
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            err = result.get("error") or "Project sync failed."
            rem = result.get("remediation")
            msg = f"ERROR: {err}"
            if rem:
                msg += f"\nRemediation: {rem}"
            print(msg, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        mode = "DRY-RUN" if result.get("dry_run") else "SYNCED"
        print(
            f"{mode}: project #{result.get('project_number')} ({result.get('owner')}) — "
            f"planned_additions={len(result.get('planned_additions') or [])}, "
            f"planned_status_updates={len(result.get('planned_status_updates') or [])}"
        )
    return 0


def cmd_roadmap_export(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    result = roadmap_sync.export_roadmap(
        repo,
        out_path=args.out,
        check=bool(args.check),
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        if args.check:
            status = "IN SYNC" if result.get("in_sync") else f"DRIFT ({result.get('reason')})"
            print(f"{status}: {result.get('out_path')}")
        else:
            print(
                f"Exported roadmap to {result.get('out_path')} "
                f"({result.get('milestones')} milestones, {result.get('issues')} issues, "
                f"{result.get('bytes')} bytes)"
            )
    if args.check:
        return 0 if result.get("in_sync") else 1
    return 0


def _build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    if prog is not None:
        resolved_prog: str | None = prog
    else:
        raw_argv0 = (sys.argv[0] or "") if sys.argv else ""
        base_name = raw_argv0.strip().replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
        base_lower = base_name.lower()
        if (
            base_lower in ("fractalpus", "fractalpus.exe", "fractalpus_cli.py")
            or base_lower.startswith("fractalpus board")
        ):
            resolved_prog = "fractalpus board"
        else:
            resolved_prog = None
    ap = argparse.ArgumentParser(
        prog=resolved_prog,
        description="Fractalpus Jira-Grade GitHub Epic & Ticket CLI",
    )
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_boot = sub.add_parser(
        "bootstrap",
        aliases=["bootstrap-labels"],
        help="Idempotently stamp Jira-style labels on GitHub repo",
    )
    p_boot.add_argument("-R", "--repo", default="")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_create = sub.add_parser("create", help="Create Epic or Ticket and optionally link as native sub-issue")
    p_create.add_argument("-R", "--repo", default="")
    p_create.add_argument("--title", default="")
    p_create.add_argument("--title-file", default="")
    p_create.add_argument("--body", default="")
    p_create.add_argument("--body-file", default="")
    p_create.add_argument("--milestone", default="")
    p_create.add_argument("--label", action="append", default=[])
    p_create.add_argument("--epic", type=int, default=0, help="Parent Epic issue number to link via addSubIssue")
    p_create.add_argument("--dry-run", action="store_true", default=False, help="Preview planned create as single-line JSON without mutating GitHub")
    p_create.set_defaults(func=cmd_create)

    p_link = sub.add_parser("link", help="Link existing issue as native sub-issue of an Epic")
    p_link.add_argument("-R", "--repo", default="")
    p_link.add_argument("--epic", type=int, required=True)
    p_link.add_argument("--issue", type=int, required=True)
    p_link.add_argument(
        "--replace-parent",
        action="store_true",
        default=False,
        help="Re-parent the child issue if it already belongs to another parent issue",
    )
    p_link.set_defaults(func=cmd_link)

    p_tr = sub.add_parser("transition", help="Atomically transition status:* label and optional shift comment")
    p_tr.add_argument("-R", "--repo", default="")
    p_tr.add_argument("--issue", type=int, required=True)
    p_tr.add_argument("--status", required=True)
    p_tr.add_argument("--comment", default="")
    p_tr.add_argument("--dry-run", action="store_true", default=False, help="Preview planned transition as single-line JSON without mutating GitHub")
    p_tr.set_defaults(func=cmd_transition)

    p_cm = sub.add_parser("comment", help="Post a receipt or status comment on a GitHub issue")
    p_cm.add_argument("-R", "--repo", default="")
    p_cm.add_argument("--issue", type=int, required=True)
    p_cm.add_argument("--body", default="")
    p_cm.add_argument("--body-file", default="")
    p_cm.set_defaults(func=cmd_comment)

    p_cl = sub.add_parser("close", help="Strip status:* labels, post merged SHA receipt comment, and close issue")
    p_cl.add_argument("-R", "--repo", default="")
    p_cl.add_argument("--issue", type=int, required=True)
    p_cl.add_argument("--comment", required=True)
    p_cl.add_argument(
        "--allow-no-evidence",
        action="store_true",
        default=False,
        help="Allow closing without an evidence receipt (for meta or duplicate closes)",
    )
    p_cl.add_argument(
        "--approve-mega-epic-close",
        action="store_true",
        default=False,
        help="Explicitly approve closing a type:mega-epic even without strategic-outcome keywords",
    )
    p_cl.set_defaults(func=cmd_close)

    p_rel = sub.add_parser("relate", help="Record a cross-issue relation comment and optional native sub-issue link")
    p_rel.add_argument("-R", "--repo", default="")
    p_rel.add_argument("--from", dest="from_issue", type=int, required=True)
    p_rel.add_argument("--to", dest="to_issue", type=int, required=True)
    p_rel.add_argument("--kind", choices=sorted(VALID_RELATION_KINDS), required=True)
    p_rel.add_argument("--note", default="")
    p_rel.add_argument("--link", action="store_true", default=False, help="Also link native sub-issue when kind is portfolio_child")
    p_rel.set_defaults(func=cmd_relate)

    p_bd = sub.add_parser("board", help="Render high-SNR Epic/Decision/Queue summary")
    p_bd.add_argument("-R", "--repo", default="")
    p_bd.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_bd.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_bd.set_defaults(func=cmd_board)

    p_au = sub.add_parser("audit", help="Audit board drift & orphans with actionable remediation")
    p_au.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_au.add_argument("--ops-dir", default="", help="Optional ops directory containing pcp_card.json shift cards")
    p_au.add_argument("--stale-hours", type=int, default=24, help="Age threshold in hours for stale status:in-progress issues")
    p_au.add_argument("--json", action="store_true", help="Emit structured JSON report instead of Markdown")
    p_au.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_au.add_argument("--strict", action="store_true", help="Exit 1 when any P0/critical drift finding exists")
    p_au.set_defaults(func=cmd_audit)

    p_ap = sub.add_parser("apply-plan", help="Declaratively batch-create Epics, native Sub-Issues, labels, and status transitions")
    p_ap.add_argument("--file", required=True, help="Path to wave plan JSON file, or '-' for stdin (UTF-8-sig / BOM safe)")
    p_ap.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_ap.add_argument("--dry-run", action="store_true", help="Validate plan and print planned ops + placeholder id_map with zero gh mutations")
    p_ap.add_argument(
        "--no-auto-create-labels",
        action="store_true",
        help="Fail before creating any issue if any required plan label is missing instead of auto-creating it",
    )
    p_ap.add_argument(
        "--check-disjoint",
        action="store_true",
        help="Fail closed before creating any issue if sibling epics declare overlapping owned_globs",
    )
    p_ap.set_defaults(func=cmd_apply_plan)

    p_ms = sub.add_parser("milestone", help="Manage GitHub milestones (list, create, close, assign)")
    ms_sub = p_ms.add_subparsers(dest="milestone_action", required=True)

    p_ms_list = ms_sub.add_parser("list", help="List GitHub milestones")
    p_ms_list.add_argument("-R", "--repo", default="")
    p_ms_list.add_argument("--state", choices=["open", "closed", "all"], default="open")
    p_ms_list.add_argument("--json", action="store_true")
    p_ms_list.set_defaults(func=cmd_milestone)

    p_ms_create = ms_sub.add_parser("create", help="Create a GitHub milestone")
    p_ms_create.add_argument("-R", "--repo", default="")
    ms_create_title = p_ms_create.add_mutually_exclusive_group(required=True)
    ms_create_title.add_argument("--title", default=None)
    ms_create_title.add_argument("--title-file", default=None)
    ms_create_desc = p_ms_create.add_mutually_exclusive_group(required=False)
    ms_create_desc.add_argument("--description", default=None)
    ms_create_desc.add_argument("--body-file", default=None)
    p_ms_create.add_argument("--due-on", default="")
    p_ms_create.add_argument("--json", action="store_true")
    p_ms_create.set_defaults(func=cmd_milestone)

    p_ms_close = ms_sub.add_parser("close", help="Close a GitHub milestone")
    p_ms_close.add_argument("-R", "--repo", default="")
    ms_close_ref = p_ms_close.add_mutually_exclusive_group(required=True)
    ms_close_ref.add_argument("--number", type=int, default=None)
    ms_close_ref.add_argument("--title", default=None)
    p_ms_close.add_argument("--json", action="store_true")
    p_ms_close.set_defaults(func=cmd_milestone)

    p_ms_assign = ms_sub.add_parser("assign", help="Assign an issue to a GitHub milestone")
    p_ms_assign.add_argument("-R", "--repo", default="")
    p_ms_assign.add_argument("--issue", type=int, required=True)
    ms_assign_ref = p_ms_assign.add_mutually_exclusive_group(required=True)
    ms_assign_ref.add_argument("--number", type=int, default=None)
    ms_assign_ref.add_argument("--title", default=None)
    p_ms_assign.add_argument("--json", action="store_true")
    p_ms_assign.set_defaults(func=cmd_milestone)

    p_ps = sub.add_parser("project-sync", help="Synchronize milestones and issues into a GitHub Project v2")
    p_ps.add_argument("-R", "--repo", default="")
    p_ps.add_argument("--project-number", type=int, required=True)
    p_ps.add_argument("--owner", default="")
    p_ps.add_argument("--dry-run", action="store_true")
    p_ps.add_argument("--json", action="store_true")
    p_ps.set_defaults(func=cmd_project_sync)

    p_re = sub.add_parser("roadmap-export", help="Export deterministic Mermaid roadmap Markdown or check drift")
    p_re.add_argument("-R", "--repo", default="")
    p_re.add_argument("--out", default="docs/ROADMAP.md")
    p_re.add_argument("--check", action="store_true")
    p_re.add_argument("--json", action="store_true")
    p_re.set_defaults(func=cmd_roadmap_export)

    p_pc = sub.add_parser("pr-closes", help="Emit PR closing-keyword lines for an issue and its sub-issues")
    p_pc.add_argument("-R", "--repo", default="")
    p_pc.add_argument("--issue", type=int, required=True)
    p_pc.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    p_pc.add_argument("--json", action="store_true", help="Shorthand for --format json")
    p_pc.add_argument("--keyword", choices=list(VALID_CLOSING_KEYWORDS), default="Closes")
    p_pc.add_argument("--include-closed", action="store_true", default=False)
    p_pc.add_argument("--no-recursive", dest="recursive", action="store_false", default=True)
    p_pc.set_defaults(func=cmd_pr_closes)
    return ap


def _run_self_test() -> int:
    assert len(STANDARD_LABELS) >= 20
    std_by_name = {name: (color, desc) for name, color, desc in STANDARD_LABELS}
    assert "type:mega-epic" in std_by_name, "Missing type:mega-epic in STANDARD_LABELS"
    assert std_by_name["type:mega-epic"][0] == "3B0086" and std_by_name["type:mega-epic"][1].strip()
    assert "level:L3" in std_by_name, "Missing level:L3 in STANDARD_LABELS"
    assert std_by_name["level:L3"][0] == "0E8A16" and std_by_name["level:L3"][1].strip()
    add_lb, rem_lbs = compute_status_label_delta(["type:bug", "status:ready", "status:blocked-decision"], "in-progress")
    assert add_lb == "status:in-progress" and sorted(rem_lbs) == ["status:blocked-decision", "status:ready"]
    blk_lb, blk_rem = compute_status_label_delta(["status:in-progress"], "blocked")
    assert blk_lb == "status:blocked" and blk_rem == ["status:in-progress"]
    try:
        compute_status_label_delta([], "bogus-state")
        raise AssertionError("Expected ValueError on invalid status")
    except ValueError:
        pass
    mut = build_add_subissue_mutation("I_parent123", "I_child456")
    assert "addSubIssue" in mut["query"] and mut["variables"]["parentId"] == "I_parent123"
    assert "replaceParent: false" in mut["query"]
    mut_rep = build_add_subissue_mutation("I_parent123", "I_child456", replace_parent=True)
    assert "replaceParent: true" in mut_rep["query"]
    # Self-test parent-conflict handling: same parent is idempotent; mismatched parent raises.
    def _mock_gql_parent(existing_parent: int | None, *, raise_err: bool = False):
        def _fn(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
            if "addSubIssue" in query:
                if raise_err:
                    raise RuntimeError("GraphQL error: Sub issue already has a parent")
                return {"errors": [{"message": "Sub issue already has a parent"}]}
            if "node(id: $childId)" in query:
                assert variables == {"parentId": "I_parent10", "childId": "I_child456"}
                parent_val = {"number": existing_parent} if existing_parent is not None else None
                return {"data": {"childNode": {"parent": parent_val}}}
            raise AssertionError(f"Unexpected GraphQL query: {query}")
        return _fn

    same_res = link_subissue(
        "I_parent10", "I_child456", epic_number=10, child_number=20,
        gql=_mock_gql_parent(10, raise_err=True),
    )
    assert same_res == {"linked": True, "already_linked": True}, same_res
    same_dict_res = link_subissue(
        "I_parent10", "I_child456", epic_number=10, child_number=20,
        gql=_mock_gql_parent(10, raise_err=False),
    )
    assert same_dict_res == {"linked": True, "already_linked": True}, same_dict_res
    try:
        link_subissue(
            "I_parent10", "I_child456", epic_number=10, child_number=20,
            gql=_mock_gql_parent(99, raise_err=True),
        )
        raise AssertionError("Expected RuntimeError on mismatched existing parent")
    except RuntimeError as exc:
        msg = str(exc)
        assert "#20" in msg and "#99" in msg and "#10" in msg and "--replace-parent" in msg, msg
    unverified_res = link_subissue(
        "I_parent10", "I_child456", epic_number=10, child_number=20,
        gql=_mock_gql_parent(None, raise_err=False),
    )
    assert unverified_res == {"linked": True, "already_linked": True}, unverified_res
    # graphql() itself must NOT blindly swallow "already has a parent" errors.
    orig_run_gh = globals()["run_gh"]
    try:
        globals()["run_gh"] = lambda args, stdin_text=None: json.dumps({"errors": [{"message": "Sub issue already has a parent"}]})
        try:
            graphql("mutation { other { id } }")
            raise AssertionError("Expected graphql() to raise on 'already has a parent' error")
        except RuntimeError as exc:
            assert "already has a parent" in str(exc).lower()
    finally:
        globals()["run_gh"] = orig_run_gh
    assert is_container_issue(["type:epic"]) is True
    assert is_container_issue(["  TYPE:MEGA-EPIC "]) is True
    assert is_container_issue([{"name": "type:mega-epic"}, {"name": None}, None, 42]) is True
    assert is_container_issue(["type:feature", {"name": "status:ready"}]) is False
    assert is_container_issue([]) is False
    assert compute_close_label_removals(["feature", "status:in-review", "level:L2"]) == ["status:in-review"]
    assert compute_close_label_removals(["feature", "status:in-review", "level:L3"]) == ["status:in-review"]
    sample_issues = [
        {"number": 11, "title": "API Pagination", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]},
        {"number": 99, "title": "Typo cleanup", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:hygiene"}, {"name": "feature"}]},
    ]
    rep = evaluate_peer_swarm_lanes(sample_issues, [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2}])
    assert rep[0]["feature_count"] == 1 and rep[0]["healthy"] is False, rep
    sample_issues.append({"number": 42, "title": "Webhook Retries", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]})
    rep2 = evaluate_peer_swarm_lanes(sample_issues, [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2}])
    assert rep2[0]["feature_count"] == 2 and rep2[0]["healthy"] is True, rep2
    parser = _build_parser()
    assert parser.parse_args(["bootstrap-labels"]).func is cmd_bootstrap
    cm_args = parser.parse_args(["comment", "--issue", "12", "--body", "receipt"])
    assert cm_args.func is cmd_comment and cm_args.issue == 12 and cm_args.body == "receipt"
    ap_args = parser.parse_args(["apply-plan", "--file", "plan.json", "--no-auto-create-labels"])
    assert ap_args.func is cmd_apply_plan and ap_args.no_auto_create_labels is True
    sample_plan = {
        "epics": [
            {
                "key": "ep1",
                "title": "Epic",
                "labels": ["type:epic", "priority:P1"],
                "status": "in-progress",
                "sub_issues": [{"key": "s1", "title": "Sub", "labels": ["type:research"], "status": "ready"}],
            }
        ],
        "standalone_issues": [{"key": "i1", "title": "One", "labels": ["type:bug,level:L2,level:L3"]}],
    }
    req_lbs = collect_plan_labels(sample_plan)
    assert req_lbs == ["level:L2", "level:L3", "priority:P1", "status:in-progress", "status:ready", "type:bug", "type:epic", "type:research"], req_lbs
    created_calls: list[list[str]] = []

    def _mock_preflight(args: list[str], stdin_text: str | None = None) -> str:
        if args[:2] == ["label", "list"] or (args[:2] == ["api", "--paginate"] and args[-1].endswith("/labels")):
            return json.dumps([{"name": "type:epic"}, {"name": "status:ready"}])
        if args[:2] == ["label", "create"]:
            created_calls.append(args)
            return ""
        raise AssertionError(f"Unexpected call: {args}")

    pf = ensure_plan_labels("acme/demo", req_lbs, auto_create=True, runner=_mock_preflight)
    assert pf["existing_count"] == 2 and "type:research" in pf["created"] and "type:epic" not in pf["created"]
    assert any("--color" in c and "5319E7" in c for c in created_calls if c[2] == "type:research")
    try:
        ensure_plan_labels("acme/demo", req_lbs, auto_create=False, runner=_mock_preflight)
        raise AssertionError("Expected ValueError on missing labels with auto_create=False")
    except ValueError as exc:
        assert "type:research" in str(exc)

    # Self-test offline board drift audit (all 5 classes + Markdown/JSON + strict gate).
    au_args = parser.parse_args(["audit", "--repo", "acme/demo", "--stale-hours", "12", "--json", "--strict"])
    assert au_args.func is cmd_audit and au_args.stale_hours == 12 and au_args.json is True and au_args.strict is True
    assert extract_closing_issue_refs("Closes #10, fixes #11, and RESOLVES: acme/demo#12. See #99.") == {10, 11, 12}
    assert extract_closing_issue_refs("Part of Epic #102; unfixes #7; not fixing #8") == set()
    ref_now = _dt.datetime(2026, 12, 19, 12, 0, 0, tzinfo=_dt.timezone.utc)
    drift_issues = [
        {"number": 1, "title": "Merged unclosed", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "Epic #90"},
        {"number": 2, "title": "Conflict", "state": "OPEN", "labels": [{"name": "status:ready"}, {"name": "status:in-progress"}, {"name": "level:L2"}], "body": "Epic #90", "updatedAt": "2026-12-19T11:00:00Z"},
        {"number": 3, "title": "Stale retired", "state": "OPEN", "labels": [{"name": "status:in-progress"}, {"name": "level:L2"}], "body": "Epic #90", "updatedAt": "2026-12-19T11:00:00Z"},
        {"number": 4, "title": "Orphan L2", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": "No parent link"},
        {"number": 5, "title": "Missing level", "state": "OPEN", "labels": [{"name": "type:bug"}], "body": ""},
        {"number": 90, "title": "Wave Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "body": ""},
    ]
    drift_report = analyze_board_drift(
        drift_issues,
        open_prs=[],
        merged_prs=[{"number": 50, "title": "fix: ship #1", "body": "Closes #1"}],
        shift_cards=[{"ticket_issue": 2, "status": "active", "is_terminal": False}, {"ticket_issue": 3, "status": "retired", "is_terminal": True}],
        ops_dir_provided=True,
        stale_hours=24,
        now=ref_now,
        repo="acme/demo",
        strict=True,
    )
    found_kinds = {f["kind"] for f in drift_report["findings"]}
    expected_base_kinds = {
        "merged_pr_unclosed_issue",
        "status_conflict",
        "stale_in_progress",
        "orphan_sub_issue",
        "missing_level_label",
    }
    assert found_kinds == expected_base_kinds, found_kinds
    assert FINDING_KINDS == (
        "merged_pr_unclosed_issue",
        "status_conflict",
        "stale_in_progress",
        "orphan_sub_issue",
        "missing_level_label",
    ), FINDING_KINDS
    assert len(MEGA_EPIC_FINDING_KINDS) == 8, MEGA_EPIC_FINDING_KINDS
    assert ALL_FINDING_KINDS == FINDING_KINDS + MEGA_EPIC_FINDING_KINDS
    assert set(drift_report["summary"]["by_kind"].keys()) == set(ALL_FINDING_KINDS)
    assert drift_report["summary"]["by_severity"] == {"P0": 3, "P1": 1, "P2": 1}, drift_report["summary"]
    assert drift_report["strict_failed"] is True
    md = render_board_audit_markdown(drift_report)
    assert "## P0 (3)" in md and "gh issue close 1" in md and "fractalpus board transition" in md

    # Self-test Section 3: GraphQL cursor pagination for issues & subIssues.
    def _mock_gql_pages(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        after = (variables or {}).get("after")
        if "subIssues(first:" in query and "issue(number: $number)" in query:
            if after is None:
                return {"data": {"repository": {"issue": {"subIssues": {
                    "pageInfo": {"hasNextPage": True, "endCursor": "sc1"},
                    "nodes": [{"number": 101, "state": "CLOSED"}],
                }}}}}
            return {"data": {"repository": {"issue": {"subIssues": {
                "pageInfo": {"hasNextPage": False, "endCursor": None},
                "nodes": [{"number": 102, "state": "CLOSED"}],
            }}}}}
        if after is None:
            return {"data": {"repository": {"issues": {
                "pageInfo": {"hasNextPage": True, "endCursor": "ic1"},
                "nodes": [{
                    "number": 100, "title": "Mega", "body": "", "state": "OPEN",
                    "url": "https://github.com/acme/demo/issues/100",
                    "createdAt": "2026-12-01T00:00:00Z", "updatedAt": "2026-12-02T00:00:00Z",
                    "labels": {"nodes": [{"name": "type:mega-epic"}, {"name": "level:L0"}]},
                    "parent": None,
                    "subIssues": {"pageInfo": {"hasNextPage": True, "endCursor": "sc0"}, "nodes": [{"number": 101, "state": "CLOSED"}]},
                }],
            }}}}
        return {"data": {"repository": {"issues": {
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [{
                "number": 103, "title": "Child", "body": "", "state": "OPEN",
                "url": "https://github.com/acme/demo/issues/103",
                "createdAt": "2026-12-01T00:00:00Z", "updatedAt": "2026-12-02T00:00:00Z",
                "labels": {"nodes": [{"name": "type:epic"}, {"name": "level:L1"}]},
                "parent": {"number": 100},
                "subIssues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            }],
        }}}}

    paged_issues = fetch_paginated_issues("acme/demo", page_size=1, gql=_mock_gql_pages)
    assert [it["number"] for it in paged_issues] == [100, 103], paged_issues
    assert paged_issues[0]["subIssues"] == [{"number": 101, "state": "CLOSED"}, {"number": 102, "state": "CLOSED"}]
    assert paged_issues[1]["parent"] == {"number": 100}

    # Self-test Section 4: relate_issues & parser/formatter.
    rel_args = parser.parse_args(["relate", "--repo", "acme/demo", "--from", "10", "--to", "20", "--kind", "portfolio_child", "--link"])
    assert rel_args.func is cmd_relate and rel_args.from_issue == 10 and rel_args.to_issue == 20 and rel_args.link is True
    formatted_rel = format_relation_entry("depends_on", 42, note="blocker")
    assert "<!-- fractalpus:relation kind=depends_on target=#42 -->" in formatted_rel
    parsed_rels = parse_issue_relations(formatted_rel + "\n" + formatted_rel)
    assert parsed_rels == [{"kind": "depends_on", "target": 42}], parsed_rels
    rel_calls: list[list[str]] = []

    def _mock_rel_runner(args: list[str], stdin_text: str | None = None) -> str:
        rel_calls.append(args)
        if args[:2] == ["issue", "view"]:
            num = int(args[2])
            return json.dumps({"id": f"I_{num}", "number": num, "title": f"T{num}", "labels": [], "url": ""})
        return ""

    rel_res = relate_issues(
        "acme/demo", 10, 20, "portfolio_child", link_native=True,
        runner=_mock_rel_runner,
        gql=lambda q, v=None: {"data": {"addSubIssue": {"issue": {"number": 10}, "subIssue": {"number": 20}}}},
    )
    assert rel_res == {"repo": "acme/demo", "from": 10, "to": 20, "kind": "portfolio_child", "related": True, "native_linked": True}

    # Self-test Section 5: all 5 mega_epic_* audit checks.
    mega_issues = [
        {"number": 200, "title": "Orphan Mega", "state": "OPEN", "labels": [{"name": "type:mega-epic"}, {"name": "type:epic"}, {"name": "level:L2"}]},
        {"number": 201, "title": "Unlinked Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]},
        {
            "number": 202, "title": "Closed-Children Mega", "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "subIssues": [{"number": 203, "state": "CLOSED"}],
        },
        {
            "number": 204, "title": "Cycle A", "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": format_relation_entry("depends_on", 205),
            "parent": {"number": 206},
        },
        {
            "number": 205, "title": "Cycle B", "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}],
            "body": format_relation_entry("depends_on", 204),
            "parent": {"number": 206},
        },
        {
            "number": 206, "title": "In-Review Mega with Open Children", "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}, {"name": "status:in-review"}],
        },
    ]
    mega_report = analyze_board_drift(mega_issues, now=ref_now, repo="acme/demo", strict=True)
    mega_kinds = {f["kind"] for f in mega_report["findings"]}
    expected_mega_kinds = {
        "mega_epic_orphan",
        "mega_epic_unlinked_epic",
        "mega_epic_label_mismatch",
        "mega_epic_relation_cycle",
        "mega_epic_close_readiness",
    }
    assert expected_mega_kinds.issubset(mega_kinds), mega_kinds
    cyc_findings = [f for f in mega_report["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(cyc_findings) == 1 and cyc_findings[0]["severity"] == "P0" and cyc_findings[0]["issue_number"] == 204
    assert "#204 -> #205 -> #204" in cyc_findings[0]["reason"]
    assert mega_report["strict_failed"] is True

    # Self-test Section 6: validate_close_evidence & --allow-no-evidence.
    cl_args = parser.parse_args(["close", "--issue", "12", "--comment", "dup", "--allow-no-evidence", "--approve-mega-epic-close"])
    assert cl_args.func is cmd_close and cl_args.allow_no_evidence is True and cl_args.approve_mega_epic_close is True
    assert validate_close_evidence("Closed by https://github.com/acme/demo/pull/42")[0] is True
    assert validate_close_evidence("Closed by PR #42")[0] is True
    assert validate_close_evidence("Shipped in commit abc1234")[0] is True
    assert validate_close_evidence("Verified with pytest")[0] is True
    assert validate_close_evidence("Done!")[0] is False
    assert validate_close_evidence("Duplicate close", allow_no_evidence=True) == (True, "bypassed")

    # Self-test Section 7: maturity ladder, 3 new mega_epic_* checks, mega-epic close guard, 3-call compat.
    assert CAPABILITY_MATURITY_STAGES == (
        "PROPOSED",
        "IMPLEMENTED",
        "UNIT_VERIFIED",
        "INTEGRATION_VERIFIED",
        "LIVE_VERIFIED",
        "ADOPTED",
        "MEASURED_BENEFIT",
    )
    assert parse_maturity_stage("Maturity: implemented") == "IMPLEMENTED"
    assert parse_maturity_stage("<!-- fractalpus:maturity stage=live_verified -->") == "LIVE_VERIFIED"
    assert parse_maturity_stage("Maturity: bogus") is None
    assert parse_maturity_stage("") is None

    sec7_issues = [
        {
            "number": 300,
            "title": "Starved Dormant Missing-Sections Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "body": "Maturity: UNIT_VERIFIED\nJust notes, no sections.",
            "updatedAt": "2026-12-10T00:00:00Z",
            "subIssues": [{"number": 301, "state": "OPEN"}],
        },
        {
            "number": 301,
            "title": "Idle Child Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}, {"name": "status:ready"}],
            "body": "<!-- fractalpus:maturity stage=IMPLEMENTED -->",
            "updatedAt": "2026-12-10T00:00:00Z",
            "parent": {"number": 300},
        },
        {
            "number": 302,
            "title": "Healthy Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "body": "## Strategic Objective\nWin.\n## Success Criteria\nAdopted.\nMaturity: ADOPTED",
            "updatedAt": "2026-12-10T00:00:00Z",
            "subIssues": [{"number": 303, "state": "OPEN"}],
        },
        {
            "number": 303,
            "title": "Active Child Epic",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}, {"name": "status:in-progress"}],
            "body": "",
            "updatedAt": "2026-12-19T11:00:00Z",
            "parent": {"number": 302},
        },
        {
            "number": 304,
            "title": "Missing UpdatedAt Mega",
            "state": "OPEN",
            "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}],
            "body": "## North Star\nGrow.\n## Adoption\nMetrics.\nMaturity: IMPLEMENTED",
            "subIssues": [{"number": 305, "state": "OPEN"}],
        },
        {
            "number": 305,
            "title": "No-Timestamp Child",
            "state": "OPEN",
            "labels": [{"name": "type:epic"}, {"name": "level:L1"}, {"name": "status:ready"}],
            "body": "",
            "parent": {"number": 304},
        },
    ]
    sec7_report = analyze_board_drift(sec7_issues, stale_hours=24, now=ref_now, repo="acme/demo")
    sec7_findings = {(f["kind"], f["issue_number"]) for f in sec7_report["findings"]}
    assert ("mega_epic_starvation", 300) in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 300) in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 301) in sec7_findings, sec7_findings
    assert ("mega_epic_missing_sections", 300) in sec7_findings, sec7_findings
    assert ("mega_epic_starvation", 302) not in sec7_findings, sec7_findings
    assert ("mega_epic_missing_sections", 302) not in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 302) not in sec7_findings, sec7_findings
    assert ("mega_epic_starvation", 304) not in sec7_findings, sec7_findings
    assert ("mega_epic_dormant_capability", 304) not in sec7_findings, sec7_findings
    assert ("mega_epic_missing_sections", 304) not in sec7_findings, sec7_findings

    assert validate_mega_epic_close(["type:epic"], "Closed by PR #10") == (True, "not_mega_epic")
    assert validate_mega_epic_close([{"name": "type:mega-epic"}], "Closed by PR #10")[0] is False
    assert validate_mega_epic_close(["type:mega-epic"], "Closed by PR #10", approve_mega_epic_close=True) == (True, "human_approved")
    assert validate_mega_epic_close(["type:mega-epic"], "Verified ADOPTED in prod")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "MEASURED_BENEFIT confirmed")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "Strategic outcome met")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "North Star achieved")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "human-approved rollout")[0] is True
    assert validate_mega_epic_close(["type:mega-epic"], "PR #42 merged, but not adopted. No measured benefit.")[0] is False
    assert validate_mega_epic_close(["type:mega-epic"], "still unadopted")[0] is False
    assert validate_mega_epic_close(["type:mega-epic"], "PR #42 merged — ADOPTED and measured_benefit verified.")[0] is True

    # Self-test Section 8: Astra P1 fixes (comment relations, blocks/depends_on direction, epic parent enrichment, pagination truncation).
    assert _collect_issue_relations({"comments": [{"body": format_relation_entry("depends_on", 11)}]}) == [{"kind": "depends_on", "target": 11}]
    assert _collect_issue_relations({"comments": {"nodes": [{"body": format_relation_entry("blocks", 12)}]}}) == [{"kind": "blocks", "target": 12}]
    assert _collect_issue_relations({"comments": [format_relation_entry("relates_to", 13)]}) == [{"kind": "relates_to", "target": 13}]

    no_cyc_report = analyze_board_drift(
        [
            {"number": 10, "title": "Blocker", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "comments": [{"body": format_relation_entry("blocks", 20)}]},
            {"number": 20, "title": "Waiter", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "comments": {"nodes": [{"body": format_relation_entry("depends_on", 10)}]}},
        ],
        now=ref_now,
        repo="acme/demo",
    )
    assert not any(f["kind"] == "mega_epic_relation_cycle" for f in no_cyc_report["findings"]), no_cyc_report["findings"]

    real_cyc_report = analyze_board_drift(
        [
            {"number": 10, "title": "A", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "comments": [format_relation_entry("blocks", 20), format_relation_entry("depends_on", 20)]},
            {"number": 20, "title": "B", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}], "body": ""},
        ],
        now=ref_now,
        repo="acme/demo",
    )
    real_cyc_findings = [f for f in real_cyc_report["findings"] if f["kind"] == "mega_epic_relation_cycle"]
    assert len(real_cyc_findings) == 1 and real_cyc_findings[0]["severity"] == "P0", real_cyc_findings

    queried_nums: list[int] = []
    def _mock_parent_runner(args: list[str], stdin_text: str | None = None) -> str:
        payload = json.loads(stdin_text or "{}")
        q = str(payload.get("query") or "")
        if "parent" in q:
            for m in re.finditer(r"issue\(number:\s*(\d+)\)", q):
                queried_nums.append(int(m.group(1)))
        return json.dumps({"data": {"repository": {"i_401": {"parent": {"number": 400}}}}})
    enriched_epics = _enrich_native_parent_links(
        "acme/demo",
        [
            {"number": 400, "title": "Mega", "state": "OPEN", "labels": [{"name": "type:mega-epic"}, {"name": "level:L0"}]},
            {"number": 401, "title": "Child Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]},
        ],
        runner=_mock_parent_runner,
    )
    assert queried_nums == [401], queried_nums
    assert enriched_epics[1].get("parent") == {"number": 400}, enriched_epics[1]

    def _mock_trunc_gql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        return {
            "data": {
                "repository": {
                    "issues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "cur-1"},
                        "nodes": [
                            {
                                "number": 500, "title": "Paged", "body": "", "state": "OPEN",
                                "labels": {"nodes": [{"name": "type:epic"}]},
                                "comments": {"nodes": [None, {"body": format_relation_entry("depends_on", 501)}]},
                            }
                        ],
                    }
                }
            }
        }
    captured_err = io.StringIO()
    with warnings.catch_warnings(record=True) as caught_w, contextlib.redirect_stderr(captured_err):
        warnings.simplefilter("always")
        meta = fetch_paginated_issues("acme/demo", max_pages=1, return_meta=True, gql=_mock_trunc_gql)
    assert isinstance(meta, dict) and meta["truncated"] is True and meta["pages_fetched"] == 1 and meta["end_cursor"] == "cur-1"
    assert meta["issues"][0]["comments"] == [{"body": format_relation_entry("depends_on", 501)}]
    assert any(issubclass(w.category, RuntimeWarning) and "max_pages" in str(w.message) for w in caught_w)
    captured_err_text = captured_err.getvalue()
    assert "WARNING:" in captured_err_text and "max_pages=1" in captured_err_text, captured_err_text

    fetch_calls: list[list[str]] = []
    orig_run_gh_sec7 = globals()["run_gh"]
    try:
        def _mock_small_board(args: list[str], stdin_text: str | None = None) -> str:
            fetch_calls.append(args)
            if args[:2] == ["issue", "list"]:
                return json.dumps([{"number": 1, "title": "Small", "state": "OPEN", "labels": [{"name": "type:epic"}], "body": ""}])
            if args[:2] == ["api", "graphql"]:
                return json.dumps({
                    "data": {
                        "repository": {
                            "issues": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [{"number": 1, "title": "Small", "state": "OPEN", "labels": {"nodes": [{"name": "type:epic"}]}, "body": "", "comments": {"nodes": []}}],
                            }
                        }
                    }
                })
            return json.dumps([])
        globals()["run_gh"] = _mock_small_board
        got_issues, got_open_prs, got_merged_prs = _fetch_audit_data("acme/demo", use_cursor_pagination=False)
        assert len(fetch_calls) == 3, fetch_calls
        assert len(got_issues) == 1 and got_open_prs == [] and got_merged_prs == []
    finally:
        globals()["run_gh"] = orig_run_gh_sec7
    clean_report = analyze_board_drift(
        [{"number": 90, "title": "Wave Epic", "state": "OPEN", "labels": [{"name": "type:epic"}, {"name": "level:L1"}]}],
        now=ref_now,
        repo="acme/demo",
        strict=True,
    )
    assert clean_report["strict_failed"] is False and clean_report["summary"]["total_findings"] == 0
    assert "No board drift detected." in render_board_audit_markdown(clean_report)
    p1_only = analyze_board_drift(
        [{"number": 4, "title": "Orphan", "state": "OPEN", "labels": [{"name": "level:L2"}], "body": ""}],
        now=ref_now,
        repo="acme/demo",
        strict=True,
    )
    assert p1_only["strict_failed"] is False and p1_only["summary"]["by_severity"]["P1"] == 1

    # Self-test Section 9: pr-closes parser, fetch_issue_subissues, format_pr_closes_lines.
    pc_default = parser.parse_args(["pr-closes", "--issue", "100"])
    assert pc_default.func is cmd_pr_closes and pc_default.issue == 100
    assert pc_default.format == "text" and pc_default.json is False
    assert pc_default.keyword == "Closes" and pc_default.include_closed is False and pc_default.recursive is True
    pc_opts = parser.parse_args([
        "pr-closes", "-R", "acme/demo", "--issue", "100",
        "--json", "--keyword", "Fixes", "--include-closed", "--no-recursive",
    ])
    assert pc_opts.repo == "acme/demo" and pc_opts.json is True and pc_opts.keyword == "Fixes"
    assert pc_opts.include_closed is True and pc_opts.recursive is False

    def _mock_pr_closes_gql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        num = (variables or {}).get("number")
        after = (variables or {}).get("after")
        if num == 100:
            if after is None:
                return {"data": {"repository": {"issue": {
                    "number": 100, "state": "OPEN", "title": "Root Epic",
                    "subIssues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                        "nodes": [
                            {"number": 101, "state": "OPEN", "title": "Child A"},
                            {"number": 102, "state": "CLOSED", "title": "Child B"},
                        ],
                    },
                }}}}
            return {"data": {"repository": {"issue": {
                "number": 100, "state": "OPEN", "title": "Root Epic",
                "subIssues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"number": 103, "state": "open", "title": "Child C"},
                    ],
                },
            }}}}
        if num == 101:
            return {"data": {"repository": {"issue": {
                "number": 101, "state": "OPEN", "title": "Child A",
                "subIssues": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {"number": 103, "state": "OPEN", "title": "Diamond Child C"},
                        {"number": 104, "state": "OPEN", "title": "Grandchild D"},
                        {"number": 100, "state": "OPEN", "title": "Cycle to Root"},
                    ],
                },
            }}}}
        if num == 102:
            raise AssertionError("Should not recurse into CLOSED sub-issue #102")
        if num == 103:
            return {"data": {"repository": {"issue": None}}}
        if num == 104:
            return {"data": {"repository": {"issue": {
                "number": 104, "state": "OPEN", "title": "Grandchild D",
                "subIssues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            }}}}
        raise AssertionError(f"Unexpected issue number: {num}")

    tree_rec = fetch_issue_subissues("acme/demo", 100, recursive=True, gql=_mock_pr_closes_gql)
    assert tree_rec["repo"] == "acme/demo" and tree_rec["number"] == 100
    assert tree_rec["state"] == "OPEN" and tree_rec["title"] == "Root Epic"
    assert [s["number"] for s in tree_rec["sub_issues"]] == [101, 102, 103, 104], tree_rec
    tree_flat = fetch_issue_subissues("acme/demo", 100, recursive=False, gql=_mock_pr_closes_gql)
    assert [s["number"] for s in tree_flat["sub_issues"]] == [101, 102, 103], tree_flat
    try:
        fetch_issue_subissues("acme/demo", 999, gql=lambda q, v=None: {"data": {"repository": {"issue": None}}})
        raise AssertionError("Expected RuntimeError for missing root issue")
    except RuntimeError as exc:
        assert "#999" in str(exc) and "acme/demo" in str(exc)
    for bad_num in (0, -3, True):
        try:
            fetch_issue_subissues("acme/demo", bad_num, gql=_mock_pr_closes_gql)  # type: ignore[arg-type]
            raise AssertionError(f"Expected ValueError for bad issue_number {bad_num!r}")
        except ValueError:
            pass

    fmt_text = format_pr_closes_lines(
        100,
        [{"number": 104, "state": "OPEN"}, {"number": 102, "state": "closed"}, {"number": 101}, {"number": 100, "state": "OPEN"}, {"number": 104, "state": "OPEN"}, "bad", {"number": 0}],  # type: ignore[list-item]
        repo="acme/demo",
    )
    assert fmt_text["issues"] == [100, 101, 104]
    assert fmt_text["open_sub_issues"] == [101, 104]
    assert fmt_text["closed_sub_issues_skipped"] == [102]
    assert fmt_text["rendered"] == "Closes #100, Closes #101, Closes #104"
    fmt_md = format_pr_closes_lines(100, tree_rec["sub_issues"], include_closed=True, keyword="resolves", fmt="markdown", repo="acme/demo")
    assert fmt_md["keyword"] == "Resolves" and fmt_md["closed_sub_issues_skipped"] == []
    assert fmt_md["rendered"] == "Resolves #100\nResolves #101\nResolves #102\nResolves #103\nResolves #104"
    fmt_json = format_pr_closes_lines(100, tree_rec["sub_issues"], keyword="FIXES", fmt="json", repo="acme/demo")
    parsed_json = json.loads(fmt_json["rendered"])
    assert parsed_json["issues"] == [100, 101, 103, 104]
    assert parsed_json["closed_sub_issues_skipped"] == [102]
    assert parsed_json["lines"] == ["Fixes #100", "Fixes #101", "Fixes #103", "Fixes #104"]
    print("PASS: portable gh_board self-test verified (Jira label taxonomy including level:L3, bootstrap-labels alias, comment, atomic status transitions including blocked, close cleanup, native addSubIssue mutation, peer-swarm anti-hogging gate, apply-plan label pre-flight, offline board drift audit, pr-closes).")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
