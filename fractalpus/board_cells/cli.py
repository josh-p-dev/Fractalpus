"""CLI parser and entrypoint for Fractalpus GitHub board management."""
from __future__ import annotations

import argparse
import contextvars
import dataclasses
import json
import pathlib
import re
import sys
from typing import Any

from . import _common
from ._common import _facade_attr
from .audit_and_pr import VALID_CLOSING_KEYWORDS, cmd_audit, cmd_enrich, cmd_pr_closes
from .drift_helpers import cmd_board
from .intake_guard import IntakeGuardError, guard_outgoing_payload
from .lifecycle import (
    cmd_bootstrap,
    cmd_comment,
    cmd_transition,
    validate_close_evidence,
)
from .lifecycle import cmd_close as _BASE_CMD_CLOSE
from .lifecycle import cmd_create as _BASE_CMD_CREATE
from .project_roadmap import cmd_milestone, cmd_project_sync, cmd_roadmap_export
from .relations_and_leases import VALID_RELATION_KINDS, cmd_relate
from .roadmap_track_layer import DEFAULT_CLOSED_LIMIT, cmd_replenish
from .subissues import cmd_link
from .wave_plan import cmd_apply_plan

try:
    from fractalpus.feedback import discussion_closeout_hook, discussion_sync
except ImportError:
    discussion_sync = None  # type: ignore[assignment]
    discussion_closeout_hook = None  # type: ignore[assignment]

__all__ = [
    "_build_parser",
    "cmd_close",
    "cmd_close_discussion",
    "cmd_comment_discussion",
    "cmd_create",
    "cmd_dedup_discussion",
    "cmd_plan_epic",
    "cmd_sync_discussions",
    "main",
]

_NO_DEDUP_ACTIVE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "fractalpus_board_cli_no_dedup", default=False
)


def _wrap_dedup_guard(fn: Any) -> Any:
    """Wrap a dedup guard so ``--no-dedup`` is scoped via ContextVar (concurrency-safe)."""
    if getattr(fn, "_fractalpus_contextvar_dedup_wrapper", False):
        return fn

    def _guarded_check_duplicate(*args: Any, **kwargs: Any) -> Any:
        if _NO_DEDUP_ACTIVE.get():
            return {"is_duplicate": False, "bypassed": True, "gear_used": "S0_skipped"}
        return fn(*args, **kwargs)

    _guarded_check_duplicate._fractalpus_contextvar_dedup_wrapper = True  # type: ignore[attr-defined]
    _guarded_check_duplicate.__wrapped__ = fn  # type: ignore[attr-defined]
    return _guarded_check_duplicate


def cmd_close(args: argparse.Namespace) -> int:
    """Close an issue, optionally auto-formatting a commit SHA receipt or running dry-run."""
    sha_val = str(getattr(args, "sha", "") or "").strip()
    if sha_val:
        if not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha_val):
            raise ValueError(f"Invalid commit SHA for --sha: {sha_val!r}")
        comment = str(getattr(args, "comment", "") or "")
        if not comment:
            args.comment = f"Closed with commit sha:{sha_val} (verified receipt)"
        elif sha_val.lower() not in comment.lower():
            args.comment = f"{comment}\n\nCommit: sha:{sha_val}"
    if getattr(args, "dry_run", False):
        validator = _facade_attr("validate_close_evidence", validate_close_evidence)
        ok, err = validator(
            str(getattr(args, "comment", "") or ""),
            allow_no_evidence=bool(getattr(args, "allow_no_evidence", False)),
        )
        if not ok:
            raise ValueError(str(err or "close evidence validation failed"))
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "action": "close",
                    "issue": args.issue,
                    "sha": sha_val or None,
                    "comment": str(getattr(args, "comment", "") or ""),
                }
            )
        )
        return 0
    return _BASE_CMD_CLOSE(args)


def cmd_create(args: argparse.Namespace) -> int:
    """Create issue honoring ``--force`` and ``--no-dedup`` in all import orders."""
    if getattr(args, "force", False):
        args.allow_duplicate = True
    if not getattr(args, "no_dedup", False):
        return _BASE_CMD_CREATE(args)
    import importlib

    _lifecycle = importlib.import_module("fractalpus.board_cells.lifecycle")
    if _lifecycle is not None and hasattr(_lifecycle, "check_duplicate_before_create"):
        _lifecycle.check_duplicate_before_create = _wrap_dedup_guard(
            _lifecycle.check_duplicate_before_create
        )
    facade_check = _facade_attr("check_duplicate_before_create", None)
    if callable(facade_check):
        wrapped = _wrap_dedup_guard(facade_check)
        for mod_name in ("fractalpus.gh_board", "scripts.gh_board", "gh_board"):
            mod = sys.modules.get(mod_name)
            if mod is not None and hasattr(mod, "check_duplicate_before_create"):
                setattr(mod, "check_duplicate_before_create", wrapped)
    token = _NO_DEDUP_ACTIVE.set(True)
    try:
        return _BASE_CMD_CREATE(args)
    finally:
        _NO_DEDUP_ACTIVE.reset(token)


def _scrub_mega_epic_plan(plan: Any, gh_portal: Any) -> Any:
    """Scrub secrets and local home paths across epic and sub-issue fields."""
    epic_title = getattr(plan, "epic_title", None)
    epic_body = getattr(plan, "epic_body", None)
    if isinstance(epic_title, str) and isinstance(epic_body, str):
        scrubbed_epic = gh_portal.scrub_issue_payload(epic_title, epic_body)
        clean_epic_title = scrubbed_epic.title
        clean_epic_body = scrubbed_epic.body
    else:
        clean_epic_title = (
            gh_portal.scrub_issue_payload(epic_title, "").title
            if isinstance(epic_title, str)
            else epic_title
        )
        clean_epic_body = (
            gh_portal.scrub_issue_payload("", epic_body).body
            if isinstance(epic_body, str)
            else epic_body
        )

    raw_subs = getattr(plan, "sub_issues", ()) or ()
    scrubbed_subs: list[Any] = []
    if isinstance(raw_subs, (list, tuple)):
        for sub in raw_subs:
            sub_title = getattr(sub, "title", None)
            sub_body = getattr(sub, "body", None)
            if isinstance(sub_title, str) and isinstance(sub_body, str):
                scrubbed_sub = gh_portal.scrub_issue_payload(sub_title, sub_body)
                clean_sub_title = scrubbed_sub.title
                clean_sub_body = scrubbed_sub.body
            else:
                clean_sub_title = (
                    gh_portal.scrub_issue_payload(sub_title, "").title
                    if isinstance(sub_title, str)
                    else sub_title
                )
                clean_sub_body = (
                    gh_portal.scrub_issue_payload("", sub_body).body
                    if isinstance(sub_body, str)
                    else sub_body
                )
            if dataclasses.is_dataclass(sub) and not isinstance(sub, type):
                scrubbed_subs.append(
                    dataclasses.replace(sub, title=clean_sub_title, body=clean_sub_body)
                )
            else:
                try:
                    sub.title = clean_sub_title
                    sub.body = clean_sub_body
                except Exception:
                    pass
                scrubbed_subs.append(sub)

    if dataclasses.is_dataclass(plan) and not isinstance(plan, type):
        replace_kwargs: dict[str, Any] = {
            "epic_title": clean_epic_title,
            "epic_body": clean_epic_body,
        }
        if isinstance(raw_subs, (list, tuple)):
            replace_kwargs["sub_issues"] = tuple(scrubbed_subs)
        return dataclasses.replace(plan, **replace_kwargs)

    try:
        plan.epic_title = clean_epic_title
        plan.epic_body = clean_epic_body
        if isinstance(raw_subs, (list, tuple)):
            plan.sub_issues = tuple(scrubbed_subs)
    except Exception:
        pass
    return plan


def cmd_plan_epic(args: argparse.Namespace) -> int:
    """Plan (and optionally mint) a Mega-Epic via ``fractalpus.board.gh_portal``."""
    from fractalpus.board import gh_portal

    prompt = getattr(args, "prompt", None)
    input_ref = getattr(args, "input", None)
    if prompt is not None:
        raw_intent = str(prompt)
    elif input_ref == "-":
        raw_intent = sys.stdin.read()
    elif input_ref:
        raw_intent = pathlib.Path(str(input_ref)).read_text(encoding="utf-8")
    else:
        raw_intent = ""

    if not raw_intent.strip():
        print(json.dumps({"ok": False, "error": "empty_intent"}))
        return 2

    try:
        guard_outgoing_payload(
            title="",
            body=raw_intent,
            action="plan-epic",
            block_on_violation=True,
        )
    except IntakeGuardError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "blocked_by": "intake_guard",
                    "violations": list(exc.violations),
                    "error": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2

    dry_run = bool(getattr(args, "dry_run", False))
    repo = (getattr(args, "repo", "") or "").strip()
    existing: list[Any] = []
    if repo and not dry_run:
        try:
            existing = gh_portal.gh_list_open_issues(repo)
        except Exception:
            existing = []

    plan = gh_portal.plan_mega_epic(raw_intent, existing_issues=existing)
    plan = _scrub_mega_epic_plan(plan, gh_portal)
    try:
        guard_outgoing_payload(
            title=str(getattr(plan, "epic_title", "") or ""),
            body=str(getattr(plan, "epic_body", "") or ""),
            action="plan-epic",
            block_on_violation=True,
        )
        for sub_issue in getattr(plan, "sub_issues", []) or []:
            guard_outgoing_payload(
                title=str(getattr(sub_issue, "title", "") or ""),
                body=str(getattr(sub_issue, "body", "") or ""),
                action="plan-epic",
                block_on_violation=True,
            )
    except IntakeGuardError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "blocked_by": "intake_guard",
                    "violations": list(exc.violations),
                    "error": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2
    errors = gh_portal.validate_mega_epic_plan(plan)
    if errors:
        clean_errors = [gh_portal.scrub_issue_payload(str(err), "").title for err in errors]
        print(json.dumps({"ok": False, "validation_errors": clean_errors}, indent=2, sort_keys=True))
        return 2

    if bool(getattr(args, "mint", False)) and not dry_run:
        bypass_atomicity = bool(
            getattr(args, "force", False) or getattr(args, "allow_non_atomic", False)
        )
        atomicity_blocked: list[dict[str, Any]] = []
        for idx, sub_issue in enumerate(getattr(plan, "sub_issues", []) or []):
            quality = gh_portal.score_atomicity_and_priority_jev(
                sub_issue.title,
                sub_issue.body,
                disjoint_files=getattr(sub_issue, "disjoint_files", None),
                dry_run=dry_run,
            )
            if quality.split_recommended:
                atomicity_blocked.append(
                    {
                        "index": idx,
                        "title": sub_issue.title,
                        "split_recommendation": quality.split_recommendation,
                    }
                )
        if atomicity_blocked and not bypass_atomicity:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "blocked_by": "atomicity_gate",
                        "atomicity_blocked": atomicity_blocked,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2

        effective_repo = (repo or "").strip()
        if not effective_repo:
            try:
                effective_repo = str(_common.resolve_repo("") or "").strip()
            except Exception as exc:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": "repo_resolution_failed",
                            "detail": gh_portal.scrub_issue_payload(str(exc), "").title,
                            "plan": plan.to_dict(),
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
                return 1
        if not effective_repo:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "repo_resolution_failed",
                        "detail": "could not resolve target GitHub repository; pass --repo owner/name",
                        "plan": plan.to_dict(),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        epic_res = gh_portal.gh_create_issue(
            plan.epic_title,
            plan.epic_body,
            labels=plan.labels,
            repo=effective_repo,
            dry_run=False,
        )
        epic_num = epic_res.get("number")
        if not (epic_res.get("ok") and isinstance(epic_num, int) and epic_num > 0):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "parent_epic_creation_failed",
                        "epic": epic_res,
                        "sub_issues": [],
                        "plan": plan.to_dict(),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1

        sub_results: list[dict[str, Any]] = []
        all_ok = True
        for sub_issue in getattr(plan, "sub_issues", []) or []:
            sub_res = gh_portal.gh_create_issue(
                sub_issue.title,
                sub_issue.body,
                labels=getattr(sub_issue, "labels", ()),
                repo=effective_repo or None,
                dry_run=False,
            )
            sub_num = sub_res.get("number")
            sub_valid = bool(sub_res.get("ok")) and isinstance(sub_num, int) and sub_num > 0
            if not sub_valid:
                all_ok = False
            link_res = None
            if sub_valid:
                link_res = gh_portal.gh_link_sub_issue(
                    epic_num,
                    sub_num,
                    repo=effective_repo or None,
                    dry_run=False,
                )
                if not link_res.get("ok"):
                    all_ok = False
            sub_results.append({
                "issue": sub_res,
                "link": link_res,
            })
        print(
            json.dumps(
                {
                    "ok": all_ok,
                    "epic": epic_res,
                    "sub_issues": sub_results,
                    "plan": plan.to_dict(),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0 if all_ok else 1

    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def cmd_sync_discussions(args: argparse.Namespace) -> int:
    """Sync GitHub Discussions into local queue and post intake comments."""
    if discussion_sync is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "skipped": True,
                    "reason": "discussion_sync_unavailable",
                }
            )
        )
        return 0
    repo_root = pathlib.Path(str(getattr(args, "repo_root", ".") or ".")).expanduser()
    repo_slug = (getattr(args, "repo", "") or "").strip() or None
    limit = int(getattr(args, "limit", 25))
    dry_run = bool(getattr(args, "dry_run", False))
    auto_comment_intake = not bool(getattr(args, "no_intake_comment", False))
    result = discussion_sync.sync_discussions(
        repo_root=repo_root,
        repo_slug=repo_slug,
        dry_run=dry_run,
        limit=limit,
        auto_comment_intake=auto_comment_intake,
    )
    print(json.dumps(result))
    return 0


def cmd_comment_discussion(args: argparse.Namespace) -> int:
    """Post a scrubbed, deduped comment on a GitHub Discussion."""
    body_file = (getattr(args, "body_file", "") or "").strip()
    body = (
        pathlib.Path(body_file).read_text(encoding="utf-8")
        if body_file
        else str(getattr(args, "body", "") or "")
    )
    if not body.strip():
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "empty_body",
                    "detail": "Comment body cannot be empty; pass --body or --body-file.",
                }
            )
        )
        return 2
    try:
        scrubbed = guard_outgoing_payload(
            body=body,
            action="comment-discussion",
            block_on_violation=True,
        )
    except IntakeGuardError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "blocked_by": "intake_guard",
                    "violations": list(exc.violations),
                    "error": str(exc),
                }
            )
        )
        return 2
    if discussion_sync is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "skipped": True,
                    "reason": "discussion_sync_unavailable",
                }
            )
        )
        return 0
    repo_root = pathlib.Path(str(getattr(args, "repo_root", ".") or ".")).expanduser()
    repo_slug = (getattr(args, "repo", "") or "").strip() or None
    result = discussion_sync.post_discussion_comment(
        repo_root=repo_root,
        discussion_number=int(args.discussion),
        body=scrubbed.body,
        kind=str(getattr(args, "kind", "manual") or "manual"),
        dedup_key=getattr(args, "dedup_key", None),
        repo_slug=repo_slug,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    print(json.dumps(result))
    return 0


def cmd_close_discussion(args: argparse.Namespace) -> int:
    """Post final All Items Shipped receipt and close a GitHub Discussion as RESOLVED."""
    if discussion_closeout_hook is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "skipped": True,
                    "reason": "discussion_closeout_hook_unavailable",
                }
            )
        )
        return 0
    repo_root = pathlib.Path(str(getattr(args, "repo_root", ".") or ".")).expanduser()
    repo_slug = (getattr(args, "repo", "") or "").strip() or None
    if not repo_slug and discussion_sync is not None:
        repo_slug = discussion_sync._resolve_repo_slug(None, repo_root)
    result = discussion_closeout_hook.handle_release_closeout_discussion(
        repo_root=repo_root,
        repo_slug=str(repo_slug or ""),
        discussion_number=int(args.discussion),
        release_tag=str(getattr(args, "release", "") or "").strip(),
        summary=str(getattr(args, "summary", "") or "").strip(),
        force=bool(getattr(args, "force", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    print(json.dumps(result))
    return 0


def cmd_dedup_discussion(args: argparse.Namespace) -> int:
    """Deduplicate duplicate bot comments on a GitHub Discussion."""
    if discussion_sync is None:
        print(
            json.dumps(
                {
                    "ok": False,
                    "skipped": True,
                    "reason": "discussion_sync_unavailable",
                }
            )
        )
        return 0
    helper = getattr(discussion_sync, "deduplicate_discussion_comments", None)
    if not callable(helper):
        print(
            json.dumps(
                {
                    "ok": False,
                    "skipped": True,
                    "reason": "helper_unavailable",
                }
            )
        )
        return 0
    repo_root = pathlib.Path(str(getattr(args, "repo_root", ".") or ".")).expanduser()
    repo_slug = (getattr(args, "repo", "") or "").strip() or None
    result = helper(
        repo_root=repo_root,
        discussion_number=int(args.discussion),
        repo_slug=repo_slug,
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    print(json.dumps(result))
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

    p_create = sub.add_parser(
        "create",
        aliases=["create-issue"],
        help="Create Epic or Ticket and optionally link as native sub-issue",
    )
    p_create.add_argument("-R", "--repo", default="")
    p_create.add_argument("--title", default="")
    p_create.add_argument("--title-file", default="")
    p_create.add_argument("--body", default="")
    p_create.add_argument("--body-file", default="")
    p_create.add_argument("--milestone", default="")
    p_create.add_argument("--label", action="append", default=[])
    p_create.add_argument(
        "--epic",
        "--parent",
        dest="epic",
        type=int,
        default=0,
        help="Parent Epic issue number to link via addSubIssue in one atomic command (alias: --parent)",
    )
    p_create.add_argument("--dry-run", action="store_true", default=False, help="Preview planned create as single-line JSON without mutating GitHub")
    p_create.add_argument("--no-dedup", action="store_true", default=False, help="Skip Gear-0/Gear-1 semantic deduplication")
    p_create.add_argument("--force", action="store_true", default=False, help="Bypass duplicate-issue block")
    p_create.add_argument("--allow-duplicate", action="store_true", default=False, help="Alias for --force to bypass duplicate-issue block")
    p_create.set_defaults(func=cmd_create)

    p_link = sub.add_parser("link", help="Link existing issue as native sub-issue of an Epic")
    p_link.add_argument("-R", "--repo", default="")
    p_link.add_argument(
        "--epic",
        "--parent",
        dest="epic",
        type=int,
        required=True,
        help="Parent Epic issue number (alias: --parent)",
    )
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
    p_cl.add_argument("--comment", default="")
    p_cl.add_argument(
        "--sha",
        default="",
        help="Optional commit SHA to auto-format closeout receipt comment",
    )
    p_cl.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview planned close as single-line JSON without mutating GitHub",
    )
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
    p_au.add_argument("--semantic", action="store_true", default=False, help="Enable batched S1 Jev semantic spec-quality evaluation")
    p_au.set_defaults(func=cmd_audit)

    p_en = sub.add_parser("enrich", help="Synthesize repo-grounded living spec for an issue via S2 + Bucket-A airlock")
    p_en.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_en.add_argument("--issue", type=int, required=True, help="Target GitHub issue number")
    p_en.add_argument("--dry-run", action="store_true", default=False, help="Preview enriched markdown with zero GitHub mutation")
    p_en.add_argument("--apply", action="store_true", default=False, help="Apply enriched markdown via gh issue edit")
    p_en.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output")
    p_en.set_defaults(func=cmd_enrich)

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

    p_pe = sub.add_parser(
        "plan-epic",
        help="Plan (and optionally mint) a schema-valid MegaEpicPlanV1",
    )
    p_pe.add_argument(
        "--prompt",
        default=None,
        help="Inline architectural proposal / intent text",
    )
    p_pe.add_argument(
        "--input",
        default=None,
        help="Path to intent file or '-' for stdin",
    )
    p_pe.add_argument(
        "-R",
        "--repo",
        default="",
        help="Optional owner/repo slug",
    )
    p_pe.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Produce schema-valid MegaEpicPlanV1 JSON with zero GitHub mutations",
    )
    p_pe.add_argument(
        "--mint",
        action="store_true",
        default=False,
        help="Mint the planned epic and link native sub-issues via gh_portal; ignored when --dry-run is set",
    )
    p_pe.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Bypass atomicity gate when minting",
    )
    p_pe.add_argument(
        "--allow-non-atomic",
        action="store_true",
        default=False,
        help="Bypass atomicity gate when minting",
    )
    p_pe.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit schema-valid MegaEpicPlanV1 JSON on stdout",
    )
    p_pe.set_defaults(func=cmd_plan_epic)

    p_rp = sub.add_parser(
        "replenish",
        help="Autonomous roadmap track-layer: compute runway, harvest signals, deduplicate, Bucket-A scrub, and plan/mint Epics & Sub-Issues",
    )
    p_rp.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_rp.add_argument(
        "--low-water-mark",
        type=int,
        default=None,
        help="Target ready-ticket runway floor (default: config board.low_water_mark or 15; zero hard ceiling)",
    )
    p_rp.add_argument(
        "--epic",
        type=int,
        default=0,
        help="Optional existing parent Epic issue number to link minted Sub-Issues under",
    )
    p_rp.add_argument(
        "--closed-limit",
        type=int,
        default=DEFAULT_CLOSED_LIMIT,
        help="Number of recently closed issues to include in strict deduplication",
    )
    p_rp.add_argument(
        "--signal",
        action="append",
        default=[],
        help="Optional signal source filter (repeatable: organ_wiring, reopen_radar, graveyard, architect, mission)",
    )
    p_rp.add_argument("--repo-root", default="", help="Optional repo root directory override")
    p_rp.add_argument("--ops-dir", default="", help="Optional .ops directory override")
    p_rp.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Emit runway metrics and Bucket-A-verified proposals with zero GitHub mutations",
    )
    p_rp.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Mint planned Epic/Sub-Issues and natively link Sub-Issues (ignored when --dry-run is set)",
    )
    p_rp.add_argument(
        "--fast",
        action="store_true",
        default=False,
        help="Fast mode (<5s): skip slow repo-wide scans and run fast local harvesters concurrently",
    )
    p_rp.add_argument(
        "--harvester-timeout",
        type=float,
        default=None,
        help="Per-harvester timeout in seconds (default: 3.0)",
    )
    p_rp.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output")
    p_rp.set_defaults(func=cmd_replenish)

    p_sd = sub.add_parser(
        "sync-discussions",
        help="Sync GitHub Discussions and post deduped intake comments",
    )
    p_sd.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_sd.add_argument("--repo-root", default=".", help="Repository root directory")
    p_sd.add_argument("--limit", type=int, default=25, help="Max discussions to fetch")
    p_sd.add_argument("--dry-run", action="store_true", default=False, help="Preview sync without mutating GitHub")
    p_sd.add_argument("--no-intake-comment", action="store_true", default=False, help="Skip posting intake comments")
    p_sd.add_argument("--json", action="store_true", default=False, help="Emit structured JSON output")
    p_sd.set_defaults(func=cmd_sync_discussions)

    p_cd = sub.add_parser(
        "comment-discussion",
        help="Post a scrubbed, deduped comment on a GitHub Discussion",
    )
    p_cd.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_cd.add_argument("--repo-root", default=".", help="Repository root directory")
    p_cd.add_argument("--discussion", type=int, required=True, help="GitHub Discussion number")
    p_cd.add_argument("--body", default="", help="Inline comment body")
    p_cd.add_argument("--body-file", default="", help="Path to comment body file")
    p_cd.add_argument("--kind", default="manual", help="Comment kind tag")
    p_cd.add_argument("--dedup-key", default=None, help="Optional idempotency dedup key")
    p_cd.add_argument("--dry-run", action="store_true", default=False, help="Preview comment without mutating GitHub")
    p_cd.set_defaults(func=cmd_comment_discussion)

    p_cld = sub.add_parser(
        "close-discussion",
        help="Post final All Items Shipped receipt and close a GitHub Discussion as RESOLVED",
    )
    p_cld.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_cld.add_argument("--repo-root", default=".", help="Repository root directory")
    p_cld.add_argument("--discussion", type=int, required=True, help="GitHub Discussion number")
    p_cld.add_argument("--release", required=True, help="Release tag (e.g. vX.Y.Z)")
    p_cld.add_argument("--summary", default="", help="Optional plain-English release summary")
    p_cld.add_argument("--force", action="store_true", default=False, help="Close even if linked issues check fails")
    p_cld.add_argument("--dry-run", action="store_true", default=False, help="Preview closeout without mutating GitHub")
    p_cld.set_defaults(func=cmd_close_discussion)

    p_dd = sub.add_parser(
        "dedup-discussion",
        help="Deduplicate duplicate bot comments on a GitHub Discussion",
    )
    p_dd.add_argument("-R", "--repo", default="", help="Override GitHub repo (owner/name)")
    p_dd.add_argument("--repo-root", default=".", help="Repository root directory")
    p_dd.add_argument("--discussion", type=int, required=True, help="GitHub Discussion number")
    p_dd.add_argument("--dry-run", action="store_true", default=False, help="Preview dedup without mutating GitHub")
    p_dd.set_defaults(func=cmd_dedup_discussion)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        runner = _facade_attr("_run_self_test", None)
        if runner is None:
            from .self_test import _run_self_test as runner
        return runner()
    func = getattr(args, "func", None)
    if not func:
        ap.print_help()
        return 2
    handler = (
        func
        if func
        in (
            cmd_close,
            cmd_create,
            cmd_plan_epic,
            cmd_sync_discussions,
            cmd_comment_discussion,
            cmd_close_discussion,
            cmd_dedup_discussion,
        )
        else _facade_attr(func.__name__, func)
    )
    rc = handler(args)
    emit_fn = getattr(_common, "emit_board_decision_receipt", None)
    if callable(emit_fn):
        cmd_name = str(getattr(args, "cmd", "") or "")
        producer_id = str(getattr(handler, "__module__", "") or "fractalpus.board_cells.cli")
        if producer_id == "fractalpus.board_cells.cli":
            producer_id = f"fractalpus.board_cells.{cmd_name or 'command'}"
        rc_int = int(rc) if rc is not None else 0
        ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
        is_crashed = (
            rc_int not in (0, 1)
            if cmd_name in {"audit", "apply-plan", "roadmap-export"}
            else rc_int != 0
        )
        emit_fn(
            producer_id=producer_id,
            consumer_id="fractalpus.board_cells.cli",
            activation_mechanism="fractalpus.board_cells.cli:main",
            provenance="dry_run" if bool(getattr(args, "dry_run", False)) else "live_execution",
            ops_dir=ops_dir_arg,
            event_type="invoked",
            behavioral_delta={
                "changed": False,
                "before": {"cmd": cmd_name, "dispatched": False},
                "after": {"cmd": cmd_name, "dispatched": True, "exit_code": rc_int},
                "receipt_id": f"board-cli:{cmd_name}:{rc_int}",
            },
            crashed=is_crashed,
        )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
