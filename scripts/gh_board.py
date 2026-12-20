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
import datetime as _dt
import fnmatch
from functools import lru_cache
import json
import pathlib
import re
import subprocess
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

import config_loader  # noqa: E402

STANDARD_LABELS: tuple[tuple[str, str, str], ...] = (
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


def compute_status_label_delta(existing_labels: list[str], target_status: str) -> tuple[str, list[str]]:
    norm = target_status.strip().removeprefix("status:")
    if norm not in VALID_STATUSES:
        raise ValueError(f"Invalid status {target_status!r}; expected one of {sorted(VALID_STATUSES)}")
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
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    cmd = ["issue", "create", "-R", repo, "--title", args.title, "--body-file", "-"]
    if args.milestone:
        cmd.extend(["--milestone", args.milestone])
    for lb in args.label or []:
        for part in lb.split(","):
            if part.strip():
                cmd.extend(["--label", part.strip()])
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


def cmd_transition(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    info = _get_issue_node(repo, args.issue)
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    add_lb, rem_lbs = compute_status_label_delta(cur_labels, args.status)
    edit_cmd = ["issue", "edit", str(args.issue), "-R", repo, "--add-label", add_lb]
    for rlb in rem_lbs:
        edit_cmd.extend(["--remove-label", rlb])
    run_gh(edit_cmd)
    if args.comment:
        run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=args.comment)
    print(json.dumps({"repo": repo, "issue": args.issue, "added": add_lb, "removed": rem_lbs}))
    return 0


def cmd_comment(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    if not body.strip():
        raise ValueError("Comment body cannot be empty; pass --body or --body-file.")
    run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=body)
    print(json.dumps({"repo": repo, "issue": args.issue, "commented": True}))
    return 0


def cmd_close(args: argparse.Namespace) -> int:
    repo = resolve_repo(args.repo)
    info = _get_issue_node(repo, args.issue)
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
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
            if owner_lb not in lbs or "type:epic" in lbs:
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
    existing_items = json.loads(raw) if raw else []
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
        raise ValueError(f"owned_glob {pattern!r} must be relative (absolute paths are not allowed).")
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
        if isinstance(sub, dict):
            _add(sub.get("owned_globs"))
    return globs


def find_epic_glob_overlaps(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect overlapping owned_globs across sibling epics (including their sub_issues)."""
    epics_info: list[tuple[str, str, list[str]]] = []
    for ep in plan.get("epics") or []:
        if not isinstance(ep, dict):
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
    issues = json.loads(
        run_gh([
            "issue", "list", "-R", repo, "--state", "open", "--limit", "100",
            "--json", "number,title,labels,milestone,url",
        ])
    )
    peer_reports = evaluate_peer_swarm_lanes(issues, peer_cfg)
    if args.format == "json":
        print(json.dumps({"repo": repo, "open_count": len(issues), "peer_swarms": peer_reports, "issues": issues}, indent=2))
        return 0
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
        is_epic = "type:epic" in lower_set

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

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f["severity"], 99), f["kind"], f["issue_number"]))

    by_severity = {"P0": 0, "P1": 0, "P2": 0}
    by_kind = {kind: 0 for kind in FINDING_KINDS}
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


def _enrich_native_parent_links(
    repo: str,
    issues: list[dict[str, Any]],
    *,
    runner=None,
) -> list[dict[str, Any]]:
    """Attach native GitHub parent numbers only for open non-epic level:L2 issues missing body refs."""
    candidate_nums: list[int] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        state = str(issue.get("state") or "OPEN").strip().upper()
        if state != "OPEN":
            continue
        lower_set = {lb.lower() for lb in _label_names(issue)}
        if "level:l2" not in lower_set or "type:epic" in lower_set:
            continue
        if _issue_has_parent_epic(issue):
            continue
        num = _parse_positive_int(issue.get("number"))
        if num is not None:
            candidate_nums.append(num)
    if not candidate_nums:
        return issues
    parent_map = fetch_native_parent_links(repo, candidate_nums, runner=runner)
    if not parent_map:
        return issues
    enriched: list[dict[str, Any]] = []
    for issue in issues:
        if isinstance(issue, dict):
            num = _parse_positive_int(issue.get("number"))
            if num is not None and num in parent_map and not _issue_has_parent_epic(issue):
                copy = dict(issue)
                copy["parent"] = {"number": parent_map[num]}
                enriched.append(copy)
                continue
        enriched.append(issue)
    return enriched


def _fetch_audit_data(
    repo: str,
    *,
    merged_limit: int = 100,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    issues = json.loads(
        run_gh([
            "issue", "list", "-R", repo, "--state", "open", "--limit", "200",
            "--json", "number,title,body,labels,state,createdAt,updatedAt,url",
        ]) or "[]"
    )
    issues = _enrich_native_parent_links(repo, issues)
    open_prs = json.loads(
        run_gh([
            "pr", "list", "-R", repo, "--state", "open", "--limit", "100",
            "--json", "number,title,body,headRefName,url,closingIssuesReferences",
        ]) or "[]"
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
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(render_board_audit_markdown(report))
    return 1 if report["strict_failed"] else 0


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Fractalpus Jira-Grade GitHub Epic & Ticket CLI")
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_boot = sub.add_parser(
        "bootstrap",
        aliases=["bootstrap-labels"],
        help="Idempotently stamp Jira-style labels on GitHub repo",
    )
    p_boot.add_argument("--repo", default="")
    p_boot.set_defaults(func=cmd_bootstrap)

    p_create = sub.add_parser("create", help="Create Epic or Ticket and optionally link as native sub-issue")
    p_create.add_argument("--repo", default="")
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--body", default="")
    p_create.add_argument("--body-file", default="")
    p_create.add_argument("--milestone", default="")
    p_create.add_argument("--label", action="append", default=[])
    p_create.add_argument("--epic", type=int, default=0, help="Parent Epic issue number to link via addSubIssue")
    p_create.set_defaults(func=cmd_create)

    p_link = sub.add_parser("link", help="Link existing issue as native sub-issue of an Epic")
    p_link.add_argument("--repo", default="")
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
    p_tr.add_argument("--repo", default="")
    p_tr.add_argument("--issue", type=int, required=True)
    p_tr.add_argument("--status", required=True)
    p_tr.add_argument("--comment", default="")
    p_tr.set_defaults(func=cmd_transition)

    p_cm = sub.add_parser("comment", help="Post a receipt or status comment on a GitHub issue")
    p_cm.add_argument("--repo", default="")
    p_cm.add_argument("--issue", type=int, required=True)
    p_cm.add_argument("--body", default="")
    p_cm.add_argument("--body-file", default="")
    p_cm.set_defaults(func=cmd_comment)

    p_cl = sub.add_parser("close", help="Strip status:* labels, post merged SHA receipt comment, and close issue")
    p_cl.add_argument("--repo", default="")
    p_cl.add_argument("--issue", type=int, required=True)
    p_cl.add_argument("--comment", required=True)
    p_cl.set_defaults(func=cmd_close)

    p_bd = sub.add_parser("board", help="Render high-SNR Epic/Decision/Queue summary")
    p_bd.add_argument("--repo", default="")
    p_bd.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p_bd.set_defaults(func=cmd_board)

    p_au = sub.add_parser("audit", help="Audit board drift & orphans with actionable remediation")
    p_au.add_argument("--repo", default="", help="Override GitHub repo (owner/name)")
    p_au.add_argument("--ops-dir", default="", help="Optional ops directory containing pcp_card.json shift cards")
    p_au.add_argument("--stale-hours", type=int, default=24, help="Age threshold in hours for stale status:in-progress issues")
    p_au.add_argument("--json", action="store_true", help="Emit structured JSON report instead of Markdown")
    p_au.add_argument("--strict", action="store_true", help="Exit 1 when any P0/critical drift finding exists")
    p_au.set_defaults(func=cmd_audit)

    p_ap = sub.add_parser("apply-plan", help="Declaratively batch-create Epics, native Sub-Issues, labels, and status transitions")
    p_ap.add_argument("--file", required=True, help="Path to wave plan JSON file, or '-' for stdin (UTF-8-sig / BOM safe)")
    p_ap.add_argument("--repo", default="", help="Override GitHub repo (owner/name)")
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
    return ap


def _run_self_test() -> int:
    assert len(STANDARD_LABELS) >= 20
    std_by_name = {name: (color, desc) for name, color, desc in STANDARD_LABELS}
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
        if args[:2] == ["label", "list"]:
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
    assert found_kinds == set(FINDING_KINDS), found_kinds
    assert drift_report["summary"]["by_severity"] == {"P0": 3, "P1": 1, "P2": 1}, drift_report["summary"]
    assert drift_report["strict_failed"] is True
    md = render_board_audit_markdown(drift_report)
    assert "## P0 (3)" in md and "gh issue close 1" in md and "fractalpus board transition" in md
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
    print("PASS: portable gh_board self-test verified (Jira label taxonomy including level:L3, bootstrap-labels alias, comment, atomic status transitions including blocked, close cleanup, native addSubIssue mutation, peer-swarm anti-hogging gate, apply-plan label pre-flight, offline board drift audit).")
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
