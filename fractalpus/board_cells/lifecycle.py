"""Issue lifecycle commands and helpers for gh_board."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
from typing import Any

from ._common import (
    CONTAINER_ISSUE_LABELS, STANDARD_LABELS, VALID_STATUSES, _facade_attr,
    _load_org_config, _split_repo_owner_name, config_loader, graphql,
    resolve_repo, roadmap_sync, run_gh,
)
from .duplicate_scope_detector import (
    IssueScopeDescriptor,
    ScopeCollisionReport,
    detect_duplicate_scopes,
)
from .intake_guard import (
    check_duplicate_before_create,
    guard_outgoing_payload,
)
from .spec_quality_guard import (
    enrich_issue_spec_s2,
    evaluate_living_memory_s0,
    evaluate_spec_quality_jev,
)
from .subissues import _get_issue_node, link_subissue

try:
    from fractalpus.feedback import discussion_closeout_hook, discussion_sync
except ImportError:
    discussion_sync = None  # type: ignore[assignment]
    discussion_closeout_hook = None  # type: ignore[assignment]


class GitHubSecondaryRateLimitError(RuntimeError):
    """Raised when ``gh issue create`` returns empty output or an HTTP 403 rate-limit response."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 403,
        retry_after_seconds: int = 60,
        raw_output: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        self.raw_output = raw_output


_SECONDARY_RATE_LIMIT_RE = re.compile(
    r"(?:http\s*403|403\s+forbidden|secondary\s+rate\s+limit|abuse\s+detection|exceeded\s+a\s+secondary|api\s+rate\s+limit\s+exceeded)",
    re.IGNORECASE,
)


def _parse_created_issue_number(raw_output: Any, *, repo: str = "") -> int:
    """Parse the created issue number from ``gh issue create`` stdout or raise structured HTTP 403 guidance."""
    text = str(raw_output if raw_output is not None else "").strip()
    repo_label = f" for {repo}" if repo else ""
    if not text:
        raise GitHubSecondaryRateLimitError(
            f"gh issue create returned empty stdout{repo_label} (likely GitHub HTTP 403 secondary "
            "content-creation rate limit). Back off for at least 60s with exponential retry before retrying.",
            status_code=403,
            retry_after_seconds=60,
            raw_output="",
        )
    if _SECONDARY_RATE_LIMIT_RE.search(text):
        raise GitHubSecondaryRateLimitError(
            f"gh issue create hit GitHub HTTP 403 secondary rate limit{repo_label}: {text[:240]}. "
            "Back off for at least 60s (honoring Retry-After if present) before retrying.",
            status_code=403,
            retry_after_seconds=60,
            raw_output=text,
        )
    tail = text.rstrip("/").split("/")[-1]
    if not tail.isdigit():
        raise GitHubSecondaryRateLimitError(
            f"gh issue create returned non-URL output without an issue number{repo_label}: {text[:240]}. "
            "Check for GitHub HTTP 403 secondary rate limiting and back off before retrying.",
            status_code=403,
            retry_after_seconds=60,
            raw_output=text,
        )
    return int(tail)


def is_container_issue(labels: Any) -> bool:
    """Return True if labels (iterable of str or GitHub label dicts) mark a container issue."""
    if not labels:
        return False
    for lb in labels:
        name = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(name, str) and name.strip().lower() in CONTAINER_ISSUE_LABELS:
            return True
    return False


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


def _emit_lifecycle_decision_effect(
    *,
    action: str,
    effective: bool,
    outcome: str | None = None,
    crash: bool = False,
    receipt_id: str = "",
    detail: dict[str, Any] | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.board_cells.lifecycle"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    event_detail: dict[str, Any] = {"action": action, **(detail or {})}
    if outcome:
        event_detail["outcome"] = outcome
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": "fractalpus.board_cells.cli",
        "activation_mechanism": f"fractalpus.board_cells.lifecycle:{action}",
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crash else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "receipt_id": str(receipt_id or action),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"board:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=event_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _normalize_cache_issue_number(issue_number: int | str) -> str:
    """Normalize a positive issue number string, rejecting bools, non-digits, and <= 0."""
    if isinstance(issue_number, bool):
        return ""
    raw = str(issue_number).strip().lstrip("#")
    if not raw or not raw.isdigit():
        return ""
    parsed = int(raw)
    if parsed <= 0:
        return ""
    return str(parsed)


def _invalidate_living_cache_dir(cache_dir: pathlib.Path, issue_num: str) -> list[pathlib.Path]:
    """Remove JSON cache files in ``cache_dir`` matching exact numeric token ``issue_num``."""
    if not issue_num or not cache_dir.is_dir():
        return []
    token_re = re.compile(rf"(?<!\d){re.escape(issue_num)}(?!\d)")
    removed: list[pathlib.Path] = []
    for path in cache_dir.glob(f"*{issue_num}*.json"):
        if not path.is_file() or not token_re.search(path.stem):
            continue
        try:
            path.unlink(missing_ok=True)
            removed.append(path)
        except OSError:
            continue
    return removed


def invalidate_living_cache_for_issue(
    repo_root: pathlib.Path | str,
    issue_number: int | str,
) -> list[pathlib.Path]:
    """Invalidate ``.ops/github_living_cache/*<issue>*.json`` using exact numeric token boundaries."""
    issue_num = _normalize_cache_issue_number(issue_number)
    if not issue_num:
        return []
    cache_dir = pathlib.Path(repo_root) / ".ops" / "github_living_cache"
    return _invalidate_living_cache_dir(cache_dir, issue_num)


def _invalidate_living_cache_after_mutation(issue_number: int | str) -> list[pathlib.Path]:
    """Best-effort cache invalidation after a GitHub issue mutation."""
    issue_num = _normalize_cache_issue_number(issue_number)
    if not issue_num:
        return []
    removed = invalidate_living_cache_for_issue(pathlib.Path.cwd(), issue_num)
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        env_cache_dir = pathlib.Path(env_ops) / "github_living_cache"
        seen = {p.resolve() for p in removed if p.exists()}
        cwd_cache = (pathlib.Path.cwd() / ".ops" / "github_living_cache").resolve()
        if env_cache_dir.resolve() != cwd_cache:
            for path in _invalidate_living_cache_dir(env_cache_dir, issue_num):
                if path not in removed and path.resolve() not in seen:
                    removed.append(path)
    return removed


def compute_close_label_removals(existing_labels: list[str]) -> list[str]:
    return [lb for lb in existing_labels if lb.startswith("status:")]


def cmd_bootstrap(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _cfg_loader = _facade_attr("config_loader", config_loader)
    _load_cfg = _facade_attr("_load_org_config", _load_org_config)
    _run_gh = _facade_attr("run_gh", run_gh)

    repo = _resolve_repo(args.repo)
    gh_cfg = _cfg_loader.resolve_github(cfg=_load_cfg())
    labels = list(STANDARD_LABELS)
    seen = {name.lower() for name, _, _ in labels}
    group_colors = {"status": "1D76DB", "level": "0052CC", "priority": "D93F0B", "type": "0E8A16"}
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
        _run_gh(["label", "create", name, "-R", repo, "--color", color, "--description", desc, "--force"])
    print(json.dumps({"repo": repo, "synced_labels": len(labels)}))
    return 0


def check_cross_repo_scope_collisions(
    title: str,
    *,
    repo: str,
    owned_paths: tuple[str, ...] | list[str] = (),
    peer_scopes: tuple[IssueScopeDescriptor | dict[str, Any], ...] | list[IssueScopeDescriptor | dict[str, Any]] = (),
    title_similarity_threshold: float = 0.60,
    include_closed: bool = False,
    body: str = "",
    labels: tuple[str, ...] | list[str] = (),
) -> ScopeCollisionReport:
    """Evaluate a candidate issue scope against peer scopes for duplicates or path collisions."""
    candidate = IssueScopeDescriptor(
        repo=repo,
        issue_number=0,
        title=title,
        owned_paths=tuple(owned_paths),
        labels=tuple(labels),
        state="open",
        body=body,
    )
    return detect_duplicate_scopes(
        (candidate, *peer_scopes),
        title_similarity_threshold=title_similarity_threshold,
        include_closed=include_closed,
    )


def cmd_create(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _roadmap_sync = _facade_attr("roadmap_sync", roadmap_sync)
    _run_gh = _facade_attr("run_gh", run_gh)
    _get_node = _facade_attr("_get_issue_node", _get_issue_node)
    _link_subissue = _facade_attr("link_subissue", link_subissue)
    _guard_payload = _facade_attr("guard_outgoing_payload", guard_outgoing_payload)
    _check_dup = _facade_attr("check_duplicate_before_create", check_duplicate_before_create)

    repo = _resolve_repo(args.repo)
    title = _roadmap_sync.read_text_arg(
        (getattr(args, "title", None) or None),
        (getattr(args, "title_file", None) or None),
        label="title",
    ).strip()
    if not title:
        raise ValueError("Issue title cannot be empty.")
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    scrubbed = _guard_payload(title=title, body=body, action="create", block_on_violation=True)
    title, body = scrubbed.title, scrubbed.body
    labels = [part.strip() for lb in (args.label or []) for part in lb.split(",") if part.strip()]
    is_hotfix = bool(getattr(args, "hotfix", False))
    hotfix_reason = str(getattr(args, "reason", "") or "").strip()
    auto_enrich = bool(getattr(args, "auto_enrich", False))
    spec_quality_receipt: dict[str, Any] | None = None
    if is_hotfix:
        if not hotfix_reason:
            raise ValueError("--hotfix requires a non-empty --reason for auditability.")
        if "needs:post-incident-enrichment" not in labels:
            labels.append("needs:post-incident-enrichment")
        spec_quality_receipt = {
            "passed": True,
            "hotfix": True,
            "reason": hotfix_reason,
            "label_added": "needs:post-incident-enrichment",
            "gear_used": "hotfix_escape_valve",
        }
    elif auto_enrich:
        enriched = enrich_issue_spec_s2(title, body, repo_root=pathlib.Path.cwd(), labels=labels)
        body = enriched["body"]
        spec_quality_receipt = enriched
    elif getattr(args, "enforce_spec_quality", False):
        spec_quality_receipt = evaluate_spec_quality_jev(
            title, body, repo_root=pathlib.Path.cwd(), labels=labels
        )
        if not spec_quality_receipt["passed"]:
            reasons = ", ".join(spec_quality_receipt["reasons"])
            raise ValueError(
                f"Spec quality gate rejected issue create ({reasons}). "
                "Add repo path + before/after delta, pass --auto-enrich, or use --hotfix --reason \"...\"."
            )
    owned_paths = tuple(getattr(args, "owned_paths", None) or ())
    peer_scopes = tuple(getattr(args, "peer_scopes", None) or ())
    scope_collision_report: ScopeCollisionReport | None = None
    if owned_paths or peer_scopes:
        scope_collision_report = check_cross_repo_scope_collisions(
            title,
            repo=repo,
            owned_paths=owned_paths,
            peer_scopes=peer_scopes,
            body=body,
            labels=labels,
        )
    if getattr(args, "dry_run", False):
        out: dict[str, Any] = {
            "dry_run": True, "action": "create", "repo": repo, "title": title,
            "labels": labels, "milestone": args.milestone or None,
            "epic": args.epic or None, "body_len": len(body),
            "gear0_guard": "pass",
        }
        if spec_quality_receipt is not None:
            out["spec_quality"] = spec_quality_receipt
        if scope_collision_report is not None:
            out["scope_collision_report"] = scope_collision_report.to_dict()
        print(json.dumps(out))
        return 0
    allow_dup = bool(getattr(args, "allow_duplicate", False))
    if scope_collision_report is not None and scope_collision_report.has_collisions and not allow_dup:
        details = "; ".join(c.evidence for c in scope_collision_report.collisions)
        raise ValueError(
            f"Cross-repo duplicate/scope collision detected: {details}. "
            "Resolve overlapping scope or pass --allow-duplicate."
        )
    _check_dup(
        title,
        body,
        repo=repo,
        run_gh_fn=_run_gh,
        allow_duplicate=allow_dup,
    )
    cmd = ["issue", "create", "-R", repo, "--title", title, "--body-file", "-"]
    if args.milestone:
        cmd.extend(["--milestone", args.milestone])
    for label in labels:
        cmd.extend(["--label", label])
    url = _run_gh(cmd, stdin_text=body)
    num = _parse_created_issue_number(url, repo=repo)
    info = _get_node(repo, num)
    if args.epic:
        parent = _get_node(repo, args.epic)
        _link_subissue(
            parent["id"],
            info["id"],
            epic_number=args.epic,
            child_number=num,
            replace_parent=False,
        )
    result: dict[str, Any] = {
        "repo": repo,
        "number": num,
        "url": info["url"],
        "epic": args.epic or None,
    }
    if discussion_sync is not None and discussion_closeout_hook is not None:
        try:
            disc_nums = discussion_sync.extract_origin_discussion_numbers(body)
            if disc_nums:
                result["discussion_sync"] = discussion_closeout_hook.handle_board_create_discussion_hook(
                    repo_root=pathlib.Path.cwd(),
                    repo_slug=repo,
                    discussion_numbers=disc_nums,
                    issue_number=num,
                    epic_number=args.epic or None,
                    title=title,
                )
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            result["discussion_sync"] = [{"ok": False, "error": str(exc)}]
    print(json.dumps(result))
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
    _load_cfg = _facade_attr("_load_org_config", _load_org_config)
    _split_repo = _facade_attr("_split_repo_owner_name", _split_repo_owner_name)
    _run_gh = _facade_attr("run_gh", run_gh)
    _graphql = _facade_attr("graphql", graphql)

    cfg = _load_cfg()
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

    repo_owner, repo_name = _split_repo(repo)
    resolved_owner = str(owner or github_cfg.get("project_v2_owner") or repo_owner).strip()
    run = runner or _run_gh

    def _run_gql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if runner is None:
            return _graphql(query, variables)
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
            "ok": True, "project_number": int(proj_num), "owner": resolved_owner,
            "status": target_option, "item_id": item_id,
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
    _compute_delta = _facade_attr("compute_status_label_delta", compute_status_label_delta)
    _run_gh = _facade_attr("run_gh", run_gh)
    _get_node = _facade_attr("_get_issue_node", _get_issue_node)
    _load_cfg = _facade_attr("_load_org_config", _load_org_config)
    _sync_proj = _facade_attr("sync_issue_project_status", sync_issue_project_status)
    _guard_payload = _facade_attr("guard_outgoing_payload", guard_outgoing_payload)

    if comment:
        comment = _guard_payload(body=comment, action="transition", block_on_violation=True).body

    if dry_run:
        add_lb, rem_lbs = _compute_delta([], status, issue_number=issue_number)
        return {
            "dry_run": True, "action": "transition", "repo": repo,
            "issue": issue_number, "added": add_lb, "removed": rem_lbs,
            "has_comment": bool(comment),
        }

    run = runner or _run_gh
    if runner is None:
        info = _get_node(repo, issue_number)
    else:
        raw_view = run(["issue", "view", str(issue_number), "-R", repo, "--json", "labels"])
        info = json.loads(raw_view) if raw_view else {}
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    add_lb, rem_lbs = _compute_delta(cur_labels, status, issue_number=issue_number)
    is_noop = (add_lb in cur_labels) and not rem_lbs and not comment
    edit_cmd = ["issue", "edit", str(issue_number), "-R", repo, "--add-label", add_lb]
    for rlb in rem_lbs:
        edit_cmd.extend(["--remove-label", rlb])
    run(edit_cmd)
    if comment:
        if runner is None:
            _run_gh(["issue", "comment", str(issue_number), "-R", repo, "--body-file", "-"], stdin_text=comment)
        else:
            run(["issue", "comment", str(issue_number), "-R", repo, "--body", comment])

    _invalidate_living_cache_after_mutation(issue_number)

    _emit_lifecycle_decision_effect(
        action="transition_issue",
        effective=(not is_noop),
        outcome="noop" if is_noop else None,
        receipt_id=f"board:transition:{issue_number}:{add_lb}",
        detail={
            "issue": issue_number,
            "added": add_lb,
            "removed": rem_lbs,
            "has_comment": bool(comment),
        },
    )

    result: dict[str, Any] = {"repo": repo, "issue": issue_number, "added": add_lb, "removed": rem_lbs}
    cfg = _load_cfg()
    github_cfg = cfg.get("github") if isinstance(cfg, dict) else {}
    configured_proj = github_cfg.get("project_v2_number") if isinstance(github_cfg, dict) else None
    if project_number is not None or configured_proj:
        result["project_v2_sync"] = _sync_proj(
            repo,
            issue_number,
            add_lb,
            project_number=project_number,
            owner=owner,
            runner=runner,
        )
    return result


def cmd_transition(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _transition = _facade_attr("transition_issue", transition_issue)
    repo = _resolve_repo(args.repo)
    result = _transition(
        repo,
        args.issue,
        args.status,
        comment=args.comment,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    print(json.dumps(result))
    return 0


def cmd_comment(args: argparse.Namespace) -> int:
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _run_gh = _facade_attr("run_gh", run_gh)
    _guard_payload = _facade_attr("guard_outgoing_payload", guard_outgoing_payload)
    repo = _resolve_repo(args.repo)
    body = pathlib.Path(args.body_file).read_text(encoding="utf-8") if args.body_file else (args.body or "")
    if not body.strip():
        raise ValueError("Comment body cannot be empty; pass --body or --body-file.")
    body = _guard_payload(body=body, action="comment", block_on_violation=True).body
    _run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=body)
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
        _emit_lifecycle_decision_effect(
            action="validate_close_evidence",
            effective=False,
            outcome="noop",
            receipt_id="board:close_evidence:bypassed",
            detail={"reason": "bypassed"},
        )
        return True, "bypassed"
    text = (comment or "").strip()
    if not text:
        _emit_lifecycle_decision_effect(
            action="validate_close_evidence",
            effective=False,
            crash=True,
            receipt_id="board:close_evidence:empty",
            detail={"reason": "empty"},
        )
        return (
            False,
            "Close comment is empty; include a PR URL, PR #N, commit SHA, or verification receipt "
            "keyword (pytest/self-test/verified/receipt/merged), or pass --allow-no-evidence.",
        )
    if _CLOSE_PR_URL_RE.search(text):
        _emit_lifecycle_decision_effect(
            action="validate_close_evidence",
            effective=False,
            outcome="noop",
            receipt_id="board:close_evidence:pr_url",
            detail={"reason": "pr_url"},
        )
        return True, "pr_url"
    if _CLOSE_PR_REF_RE.search(text):
        _emit_lifecycle_decision_effect(
            action="validate_close_evidence",
            effective=False,
            outcome="noop",
            receipt_id="board:close_evidence:pr_ref",
            detail={"reason": "pr_ref"},
        )
        return True, "pr_ref"
    if _CLOSE_SHA_PREFIX_RE.search(text) or _CLOSE_SHA_MIXED_RE.search(text):
        _emit_lifecycle_decision_effect(
            action="validate_close_evidence",
            effective=False,
            outcome="noop",
            receipt_id="board:close_evidence:commit_sha",
            detail={"reason": "commit_sha"},
        )
        return True, "commit_sha"
    if _CLOSE_KEYWORD_RE.search(text):
        _emit_lifecycle_decision_effect(
            action="validate_close_evidence",
            effective=False,
            outcome="noop",
            receipt_id="board:close_evidence:verification_keyword",
            detail={"reason": "verification_keyword"},
        )
        return True, "verification_keyword"
    _emit_lifecycle_decision_effect(
        action="validate_close_evidence",
        effective=False,
        crash=True,
        receipt_id="board:close_evidence:missing",
        detail={"reason": "missing_evidence"},
    )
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
        _emit_lifecycle_decision_effect(
            action="validate_mega_epic_close",
            effective=False,
            outcome="noop",
            receipt_id="board:mega_epic:not_mega_epic",
            detail={"reason": "not_mega_epic"},
        )
        return True, "not_mega_epic"
    if approve_mega_epic_close:
        _emit_lifecycle_decision_effect(
            action="validate_mega_epic_close",
            effective=False,
            outcome="noop",
            receipt_id="board:mega_epic:human_approved",
            detail={"reason": "human_approved"},
        )
        return True, "human_approved"
    text = (comment or "").strip().replace("\u2019", "'")
    sanitized = _MEGA_EPIC_UNADOPTED_RE.sub(" ", _MEGA_EPIC_NEGATED_RE.sub(" ", text))
    for kind, pattern in _MEGA_EPIC_CLOSE_PATTERNS:
        if pattern.search(sanitized):
            _emit_lifecycle_decision_effect(
                action="validate_mega_epic_close",
                effective=False,
                outcome="noop",
                receipt_id=f"board:mega_epic:{kind}",
                detail={"reason": kind},
            )
            return True, kind
    _emit_lifecycle_decision_effect(
        action="validate_mega_epic_close",
        effective=False,
        crash=True,
        receipt_id="board:mega_epic:missing_outcome",
        detail={"reason": "missing_strategic_outcome"},
    )
    return (
        False,
        "Cannot close type:mega-epic without strategic-outcome evidence in --comment "
        "(ADOPTED, MEASURED_BENEFIT, 'strategic outcome', 'north star', or 'human-approved'), "
        "or pass --approve-mega-epic-close.",
    )


def cmd_close(args: argparse.Namespace) -> int:
    _validate_evidence = _facade_attr("validate_close_evidence", validate_close_evidence)
    _resolve_repo = _facade_attr("resolve_repo", resolve_repo)
    _get_node = _facade_attr("_get_issue_node", _get_issue_node)
    _validate_mega = _facade_attr("validate_mega_epic_close", validate_mega_epic_close)
    _compute_removals = _facade_attr("compute_close_label_removals", compute_close_label_removals)
    _run_gh = _facade_attr("run_gh", run_gh)
    _guard_payload = _facade_attr("guard_outgoing_payload", guard_outgoing_payload)

    ok, reason = _validate_evidence(
        args.comment,
        allow_no_evidence=bool(getattr(args, "allow_no_evidence", False)),
    )
    if not ok:
        raise ValueError(reason)
    if args.comment:
        _guard_payload(body=args.comment, action="close", block_on_violation=True)
    repo = _resolve_repo(args.repo)
    info = _get_node(repo, args.issue)
    cur_labels = [lb["name"] for lb in info.get("labels", []) if isinstance(lb, dict) and "name" in lb]
    mega_ok, mega_reason = _validate_mega(
        cur_labels,
        args.comment,
        approve_mega_epic_close=bool(getattr(args, "approve_mega_epic_close", False)),
    )
    if not mega_ok:
        raise ValueError(mega_reason)
    rem_lbs = _compute_removals(cur_labels)
    if rem_lbs:
        edit_cmd = ["issue", "edit", str(args.issue), "-R", repo]
        for rlb in rem_lbs:
            edit_cmd.extend(["--remove-label", rlb])
        _run_gh(edit_cmd)
    if args.comment:
        _run_gh(["issue", "comment", str(args.issue), "-R", repo, "--body-file", "-"], stdin_text=args.comment)
    _run_gh(["issue", "close", str(args.issue), "-R", repo])
    _invalidate_living_cache_after_mutation(args.issue)
    result: dict[str, Any] = {
        "repo": repo,
        "issue": args.issue,
        "closed": True,
        "removed": rem_lbs,
    }
    if args.comment:
        result["living_memory_check"] = evaluate_living_memory_s0(args.comment)
    if discussion_sync is not None and discussion_closeout_hook is not None:
        try:
            combined_text = "\n".join(
                part for part in (str(info.get("body") or ""), str(args.comment or "")) if part
            )
            disc_nums = discussion_sync.extract_origin_discussion_numbers(combined_text)
            if disc_nums:
                pr_nums = [int(m) for m in re.findall(r"\bPR\s*#(\d+)\b", str(args.comment or ""), re.IGNORECASE)]
                if not pr_nums:
                    pr_nums = [int(m) for m in re.findall(r"/pull/(\d+)\b", str(args.comment or ""))]
                shas = _CLOSE_SHA_MIXED_RE.findall(str(args.comment or ""))
                tag_match = re.search(r"\b(v\d+\.\d+\.\d+)\b", str(args.comment or ""))
                release_tag = tag_match.group(1) if tag_match else ""
                result["discussion_sync"] = discussion_closeout_hook.handle_board_close_discussion_hook(
                    repo_root=pathlib.Path.cwd(),
                    repo_slug=repo,
                    discussion_numbers=disc_nums,
                    issue_number=args.issue,
                    pr_numbers=tuple(dict.fromkeys(pr_nums)),
                    merge_shas=tuple(dict.fromkeys(shas)),
                    release_tag=release_tag,
                    summary=str(args.comment or "").strip(),
                )
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            result["discussion_sync"] = [{"ok": False, "error": str(exc)}]
    try:
        from .roadmap_track_layer import check_and_emit_runway_alert

        alert = check_and_emit_runway_alert(repo, run_gh_fn=_run_gh)
        if alert is not None:
            result["board_low_runway"] = alert
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        result.setdefault("board_low_runway", None)
    print(json.dumps(result))
    return 0
