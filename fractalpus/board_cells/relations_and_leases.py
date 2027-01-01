"""Issue relations, lease comments, and peer-swarm lane evaluation for gh_board."""
from __future__ import annotations

import argparse
import json
import re
from typing import Any

from ._common import _facade_attr
from ._common import _flatten_gh_pages as _default_flatten_gh_pages
from ._common import resolve_repo as _default_resolve_repo
from ._common import run_gh as _default_run_gh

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


def _require_non_empty_str(val: Any, name: str) -> str:
    """Validate that val is a non-empty string after stripping whitespace."""
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{name} must be a non-empty string, got {val!r}")
    return val.strip()


def _require_positive_int(val: Any, name: str) -> int:
    """Validate that val is a positive int (rejecting bool, non-int, and <= 0)."""
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError(f"{name} must be a positive int, got {val!r}")
    return val


def format_relation_entry(kind: str, target_issue: int, note: str = "") -> str:
    """Format a machine-parseable HTML comment marker plus human-readable relation line."""
    norm_kind = str(kind or "").strip().lower()
    if norm_kind not in VALID_RELATION_KINDS:
        raise ValueError(f"Invalid relation kind {kind!r}; expected one of {sorted(VALID_RELATION_KINDS)}")
    _require_positive_int(target_issue, "target_issue")
    marker = f"<!-- fractalpus:relation kind={norm_kind} target=#{target_issue} -->"
    clean_note = (note or "").strip()
    line = f"- **{norm_kind}**: #{target_issue}" + (f" — {clean_note}" if clean_note else "")
    return f"{marker}\n{line}"


def parse_issue_relations(text: str, *, strict: bool = False) -> list[dict[str, Any]]:
    """Parse deduplicated fractalpus relation markers from issue body/comments."""
    if not text:
        return []
    relations: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for match in _RELATION_COMMENT_RE.finditer(text):
        kind = match.group(1).strip().lower()
        target = int(match.group(2))
        if kind not in VALID_RELATION_KINDS:
            if strict:
                raise ValueError(
                    f"Unknown relation kind {kind!r}; expected one of {sorted(VALID_RELATION_KINDS)}"
                )
            continue
        if target <= 0:
            if strict:
                raise ValueError(f"Relation target must be a positive int, got {target!r}")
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
    repo = _require_non_empty_str(repo, "repo")
    _require_positive_int(from_issue, "from_issue")
    _require_positive_int(to_issue, "to_issue")
    if from_issue == to_issue:
        raise ValueError(f"Cannot relate issue #{from_issue} to itself.")
    norm_kind = str(kind or "").strip().lower()
    entry = format_relation_entry(norm_kind, to_issue, note=note)
    run = runner or _facade_attr("run_gh", _default_run_gh)
    run(["issue", "comment", str(from_issue), "-R", repo, "--body-file", "-"], stdin_text=entry)
    native_linked = False
    if link_native and norm_kind == "portfolio_child":
        from .subissues import link_subissue as _default_link_subissue

        parent = json.loads(run(["issue", "view", str(from_issue), "-R", repo, "--json", "id,number,title,labels,url"]))
        child = json.loads(run(["issue", "view", str(to_issue), "-R", repo, "--json", "id,number,title,labels,url"]))
        if not isinstance(parent, dict):
            raise ValueError(f"Expected dict for parent issue #{from_issue}, got {type(parent).__name__}")
        if not isinstance(child, dict):
            raise ValueError(f"Expected dict for child issue #{to_issue}, got {type(child).__name__}")
        parent_id = _require_non_empty_str(parent.get("id"), f"parent issue #{from_issue} id")
        child_id = _require_non_empty_str(child.get("id"), f"child issue #{to_issue} id")
        _facade_attr("link_subissue", _default_link_subissue)(
            parent_id,
            child_id,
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
    r"<!--\s*fractalpus:lease\s+([^\r\n]*?)\s*-->"
)


def format_lease_comment(payload: dict[str, Any]) -> str:
    """Format a canonical single-line lease HTML marker plus human-readable summary line."""
    if not isinstance(payload, dict):
        raise ValueError(f"lease payload must be a dict, got {type(payload).__name__}")  # noqa: TRY004
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    marker = f"<!-- fractalpus:lease {encoded} -->"
    parts: list[str] = []
    for key in ("owner", "holder", "branch", "scope", "status", "expires_at"):
        val = payload.get(key)
        if val not in (None, ""):
            parts.append(f"{key}=`{val}`")
    summary = "- **lease**: " + (", ".join(parts) if parts else "active")
    return f"{marker}\n{summary}"


def parse_lease_comments(text: str, *, strict: bool = False) -> list[dict[str, Any]]:
    """Extract valid JSON dict payloads from fractalpus lease comment markers."""
    if not text:
        return []
    leases: list[dict[str, Any]] = []
    for match in _LEASE_COMMENT_RE.finditer(text):
        try:
            data = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError) as exc:
            if strict:
                raise ValueError(f"Malformed lease comment JSON: {exc}") from exc
            continue
        if not isinstance(data, dict):
            if strict:
                raise ValueError(f"Lease comment payload must be a dict, got {type(data).__name__}")
            continue
        leases.append(data)
    return leases


def list_issue_lease_comments(repo: str, *, runner=None) -> list[dict[str, Any]]:
    """Fetch open issues and their comments via gh api, returning {issue, comment_id, payload}."""
    repo = _require_non_empty_str(repo, "repo")
    run = runner or _facade_attr("run_gh", _default_run_gh)
    flatten_pages = _facade_attr("_flatten_gh_pages", _default_flatten_gh_pages)
    issues_raw = run([
        "api",
        f"repos/{repo}/issues?state=open&per_page=100",
        "--paginate",
        "--slurp",
    ])
    results: list[dict[str, Any]] = []
    for issue in flatten_pages(issues_raw):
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
        for comment in flatten_pages(comments_raw):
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
    repo = _require_non_empty_str(repo, "repo")
    _require_positive_int(issue, "issue")
    _require_non_empty_str(body, "body")
    run = runner or _facade_attr("run_gh", _default_run_gh)
    payload = json.dumps({"body": body})
    out = run(
        ["api", f"repos/{repo}/issues/{issue}/comments", "-X", "POST", "--input", "-"],
        stdin_text=payload,
    )
    data = json.loads(out)
    if not isinstance(data, dict):
        raise ValueError(f"Expected dict response when creating lease comment, got {type(data).__name__}")  # noqa: TRY004
    return _require_positive_int(data.get("id"), "created comment id")


def update_issue_lease_comment(repo: str, comment_id: int, body: str, *, runner=None) -> int:
    """Update an existing lease comment via gh api PATCH and return its comment_id."""
    repo = _require_non_empty_str(repo, "repo")
    _require_positive_int(comment_id, "comment_id")
    _require_non_empty_str(body, "body")
    run = runner or _facade_attr("run_gh", _default_run_gh)
    payload = json.dumps({"body": body})
    out = run(
        ["api", f"repos/{repo}/issues/comments/{comment_id}", "-X", "PATCH", "--input", "-"],
        stdin_text=payload,
    )
    data = json.loads(out)
    return int(data.get("id", comment_id))


def delete_issue_lease_comment(repo: str, comment_id: int, *, runner=None) -> bool:
    """Delete a lease comment via gh api DELETE and return True."""
    repo = _require_non_empty_str(repo, "repo")
    _require_positive_int(comment_id, "comment_id")
    run = runner or _facade_attr("run_gh", _default_run_gh)
    run(["api", f"repos/{repo}/issues/comments/{comment_id}", "-X", "DELETE"])
    return True


def cmd_relate(args: argparse.Namespace) -> int:
    repo = _facade_attr("resolve_repo", _default_resolve_repo)(args.repo)
    result = _facade_attr("relate_issues", relate_issues)(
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
    from .lifecycle import is_container_issue as _default_is_container_issue

    check_container = _facade_attr("is_container_issue", _default_is_container_issue)
    reports: list[dict[str, Any]] = []
    for peer in peer_swarms:
        if not isinstance(peer, dict) or not str(peer.get("owner_label") or "").strip():
            continue
        owner_lb = str(peer["owner_label"]).strip()
        raw_min_req = peer.get("min_ready_feature_tickets")
        if raw_min_req is None:
            min_req = 2
        elif isinstance(raw_min_req, bool) or not isinstance(raw_min_req, int) or raw_min_req < 0:
            raise ValueError(
                f"min_ready_feature_tickets must be a non-negative int, got {raw_min_req!r}"
            )
        else:
            min_req = raw_min_req
        matched_lines: list[str] = []
        feature_count = 0
        for it in issues:
            lbs = {lb["name"] for lb in it.get("labels", []) if isinstance(lb, dict) and "name" in lb}
            if owner_lb not in lbs or check_container(lbs):
                continue
            if "number" not in it or "title" not in it:
                raise ValueError(
                    f"Matched issue for owner_label {owner_lb!r} is missing required 'number' or 'title': {it!r}"
                )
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


def verify_board_relations_and_leases(
    issues: list[dict[str, Any]],
    *,
    relations: list[dict[str, Any]] | None = None,
    leases: list[dict[str, Any]] | None = None,
    now=None,
) -> Any:
    """Delegate board relation and lease integrity checks without circular imports."""
    from .relations_lease_integrity_verifier import (
        verify_relations_and_leases_integrity,
    )

    return verify_relations_and_leases_integrity(
        issues,
        relations=relations,
        leases=leases,
        now=now,
    )
