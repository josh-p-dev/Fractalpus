"""Automatic progress/fix comment hooks and RESOLVED auto-close for GitHub Discussions.

Orchestrates clean Tracking Plan comments on ``board create``, plain-English
Bug Fixed / Feature Shipped comments on ``board close``, and final
All Items Shipped receipts + ``RESOLVED`` auto-close once 100% of linked
issues/epics are closed and a release tag is shipped.

Cross-lane contract: calls optional UV-1 helpers on
``fractalpus.feedback.discussion_sync`` (``close_discussion``,
``deduplicate_discussion_comments``, ``delete_discussion_comment``) strictly via
``getattr`` so this module works cleanly in any merge order.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.feedback import (
    discussion_reply_guard,
    discussion_sync,
    intake_dispatcher,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_UNAVAILABLE_HELPER_RESULT: dict[str, Any] = {
    "ok": False,
    "skipped": True,
    "reason": "helper_unavailable",
}


def _call_optional_sync_helper(name: str, **kwargs: Any) -> dict[str, Any]:
    helper = getattr(discussion_sync, name, None)
    if not callable(helper):
        return dict(_UNAVAILABLE_HELPER_RESULT)
    return helper(**kwargs)


def format_tracking_plan_comment(
    *,
    discussion_number: int,
    epic_number: int | None = None,
    issue_numbers: Sequence[int] = (),
    title: str = "",
    summary: str = "",
) -> str:
    """Format one clean, human-readable Tracking Plan markdown comment."""
    lines = [
        f"### Tracking Plan (Discussion #{int(discussion_number)})",
        "",
    ]
    if title.strip():
        lines.append(f"**Title:** {title.strip()}")
    if epic_number:
        lines.append(f"- **Epic:** #{int(epic_number)}")
    cleaned_issues = list(dict.fromkeys(int(n) for n in issue_numbers if int(n) > 0))
    if cleaned_issues:
        issue_refs = ", ".join(f"#{n}" for n in cleaned_issues)
        lines.append(f"- **Tracked issue(s):** {issue_refs}")
    if summary.strip():
        lines.extend(["", summary.strip()])
    lines.extend([
        "",
        "Progress updates and a final shipped receipt will be posted here as linked items close and release.",
    ])
    return "\n".join(lines).strip()


def format_shipped_comment(
    *,
    discussion_number: int,
    issue_number: int | None = None,
    pr_numbers: Sequence[int] = (),
    merge_shas: Sequence[str] = (),
    release_tag: str = "",
    summary: str = "",
    is_final: bool = False,
) -> str:
    """Format a plain-English Bug Fixed / Feature Shipped (or final All Items Shipped) comment."""
    heading = (
        f"### All Items Shipped (Discussion #{int(discussion_number)})"
        if is_final
        else f"### Bug Fixed / Feature Shipped (Discussion #{int(discussion_number)})"
    )
    lines = [heading, ""]
    if is_final:
        lines.append("All linked issues for this discussion are now closed and shipped.")
        lines.append("")
    if issue_number:
        lines.append(f"- **Issue:** #{int(issue_number)}")
    cleaned_prs = list(dict.fromkeys(int(p) for p in pr_numbers if int(p) > 0))
    if cleaned_prs:
        pr_refs = ", ".join(f"#{p}" for p in cleaned_prs)
        lines.append(f"- **PR(s):** {pr_refs}")
    cleaned_shas = list(dict.fromkeys(str(s).strip() for s in merge_shas if str(s).strip()))
    if cleaned_shas:
        sha_refs = ", ".join(f"`{s}`" for s in cleaned_shas)
        lines.append(f"- **Merge SHA(s):** {sha_refs}")
    if release_tag.strip():
        lines.append(f"- **Release:** `{release_tag.strip()}`")
    if summary.strip():
        lines.extend(["", summary.strip()])
    if is_final:
        lines.extend(["", "Marking this discussion as **RESOLVED**."])
    return "\n".join(lines).strip()


def find_linked_issues_for_discussion(
    repo_slug: str,
    discussion_number: int,
    *,
    runner: Any = None,
) -> list[dict[str, Any]]:
    """List issues referencing ``Origin-Discussion: #<N>`` in their body."""
    disc_num = int(discussion_number)
    if not str(repo_slug or "").strip() or disc_num <= 0:
        return []
    cmd = [
        "gh",
        "issue",
        "list",
        "-R",
        str(repo_slug).strip(),
        "--state",
        "all",
        "--search",
        f"Discussion #{disc_num}",
        "--json",
        "number,state,title,body,labels",
        "--limit",
        "100",
    ]
    run_fn = runner if runner is not None else subprocess.run
    proc = run_fn(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if getattr(proc, "returncode", 1) != 0:
        return []
    stdout = getattr(proc, "stdout", "") or ""
    try:
        items = json.loads(stdout)
    except (json.JSONDecodeError, ValueError, TypeError):
        return []
    if not isinstance(items, list):
        return []
    linked: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        body = str(item.get("body") or "")
        refs = discussion_sync.extract_origin_discussion_numbers(body)
        if disc_num in refs:
            linked.append(item)
    return linked


def are_all_linked_issues_closed(issues: Sequence[dict[str, Any]]) -> tuple[bool, list[int]]:
    """Return ``(all_closed, open_issue_numbers)``; empty list fails closed."""
    if not issues:
        return False, []
    open_nums: list[int] = []
    for item in issues:
        if not isinstance(item, dict):
            continue
        state = str(item.get("state") or "").strip().upper()
        if state != "CLOSED":
            num = item.get("number")
            if isinstance(num, int):
                open_nums.append(num)
    return (len(open_nums) == 0), open_nums


def _post_guarded_discussion_comment(
    *,
    repo_root: str | Path,
    discussion_number: int,
    body: str,
    kind: str,
    dedup_key: str,
    repo_slug: str,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    def _post_fn(*, discussion_number: int, body: str, repo: str | None = None) -> dict[str, Any]:
        return discussion_sync.post_discussion_comment(
            repo_root=repo_root,
            discussion_number=discussion_number,
            body=body,
            kind=kind,
            dedup_key=dedup_key,
            repo_slug=repo or repo_slug,
            runner=runner,
            dry_run=dry_run,
        )

    return discussion_reply_guard.guarded_reply_discussion(
        discussion_number=discussion_number,
        kind=kind,
        body=body,
        repo=repo_slug,
        repo_root=repo_root,
        dry_run=dry_run,
        post_fn=_post_fn,
    )


def handle_board_create_discussion_hook(
    *,
    repo_root: str | Path,
    repo_slug: str,
    discussion_numbers: Sequence[int],
    issue_number: int,
    epic_number: int | None = None,
    title: str = "",
    summary: str = "",
    runner: Any = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Post one deduped Tracking Plan comment per referenced discussion."""
    results: list[dict[str, Any]] = []
    dedup_key = f"epic-{int(epic_number)}" if epic_number else f"issue-{int(issue_number)}"
    for dnum in dict.fromkeys(int(d) for d in discussion_numbers if int(d) > 0):
        body = format_tracking_plan_comment(
            discussion_number=dnum,
            epic_number=epic_number,
            issue_numbers=[int(issue_number)],
            title=title,
            summary=summary,
        )
        try:
            res = _post_guarded_discussion_comment(
                repo_root=repo_root,
                discussion_number=dnum,
                body=body,
                kind="tracking_plan",
                dedup_key=dedup_key,
                repo_slug=repo_slug,
                runner=runner,
                dry_run=dry_run,
            )
            results.append(res)
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            results.append({"ok": False, "discussion_number": dnum, "error": str(exc)})
    return results


def handle_board_close_discussion_hook(
    *,
    repo_root: str | Path,
    repo_slug: str,
    discussion_numbers: Sequence[int],
    issue_number: int,
    pr_numbers: Sequence[int] = (),
    merge_shas: Sequence[str] = (),
    release_tag: str = "",
    summary: str = "",
    require_release: bool = True,
    runner: Any = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Post shipped comment and auto-close discussion as RESOLVED when all linked items close."""
    results: list[dict[str, Any]] = []
    norm_tag = str(release_tag or "").strip()
    for dnum in dict.fromkeys(int(d) for d in discussion_numbers if int(d) > 0):
        try:
            shipped_body = format_shipped_comment(
                discussion_number=dnum,
                issue_number=int(issue_number),
                pr_numbers=pr_numbers,
                merge_shas=merge_shas,
                release_tag=norm_tag,
                summary=summary,
                is_final=False,
            )
            comment_res = _post_guarded_discussion_comment(
                repo_root=repo_root,
                discussion_number=dnum,
                body=shipped_body,
                kind="closeout",
                dedup_key=f"close-{int(issue_number)}",
                repo_slug=repo_slug,
                runner=runner,
                dry_run=dry_run,
            )
            entry: dict[str, Any] = dict(comment_res)
            linked = find_linked_issues_for_discussion(repo_slug, dnum, runner=runner)
            all_closed, open_nums = are_all_linked_issues_closed(linked)
            entry["linked_issues_count"] = len(linked)
            entry["open_linked_issues"] = open_nums
            release_satisfied = bool(norm_tag) or (not require_release)
            if all_closed and release_satisfied:
                final_body = format_shipped_comment(
                    discussion_number=dnum,
                    issue_number=int(issue_number),
                    pr_numbers=pr_numbers,
                    merge_shas=merge_shas,
                    release_tag=norm_tag,
                    summary=summary,
                    is_final=True,
                )
                final_res = _post_guarded_discussion_comment(
                    repo_root=repo_root,
                    discussion_number=dnum,
                    body=final_body,
                    kind="final_closeout",
                    dedup_key=f"all-shipped-{dnum}-{norm_tag or 'closed'}",
                    repo_slug=repo_slug,
                    runner=runner,
                    dry_run=dry_run,
                )
                close_res = _call_optional_sync_helper(
                    "close_discussion",
                    repo_root=repo_root,
                    discussion_number=dnum,
                    reason="RESOLVED",
                    repo_slug=repo_slug,
                    runner=runner,
                    dry_run=dry_run,
                )
                entry["final_receipt"] = final_res
                entry["close_discussion"] = close_res
                entry["auto_closed"] = bool(close_res.get("ok"))
                if entry["auto_closed"]:
                    entry["cache_pruned"] = intake_dispatcher.prune_resolved_from_cache(
                        repo_root=repo_root,
                        discussion_numbers=[dnum],
                        reason="RESOLVED",
                        dry_run=dry_run,
                    )
            else:
                entry["auto_closed"] = False
            results.append(entry)
        except (OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            results.append({"ok": False, "discussion_number": dnum, "error": str(exc)})
    return results


def handle_release_closeout_discussion(
    *,
    repo_root: str | Path,
    repo_slug: str,
    discussion_number: int,
    release_tag: str,
    summary: str = "",
    pr_numbers: Sequence[int] = (),
    merge_shas: Sequence[str] = (),
    force: bool = False,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Post final All Items Shipped receipt for a release and close the discussion as RESOLVED."""
    disc_num = int(discussion_number)
    norm_tag = str(release_tag or "").strip()
    linked = find_linked_issues_for_discussion(repo_slug, disc_num, runner=runner)
    all_closed, open_nums = are_all_linked_issues_closed(linked)
    if not all_closed and not force:
        return {
            "ok": False,
            "skipped": True,
            "reason": "open_linked_issues" if open_nums else "no_linked_issues_found",
            "discussion_number": disc_num,
            "release_tag": norm_tag,
            "open_linked_issues": open_nums,
            "auto_closed": False,
        }
    final_body = format_shipped_comment(
        discussion_number=disc_num,
        pr_numbers=pr_numbers,
        merge_shas=merge_shas,
        release_tag=norm_tag,
        summary=summary,
        is_final=True,
    )
    final_res = _post_guarded_discussion_comment(
        repo_root=repo_root,
        discussion_number=disc_num,
        body=final_body,
        kind="final_closeout",
        dedup_key=f"all-shipped-{disc_num}-{norm_tag or 'closed'}",
        repo_slug=repo_slug,
        runner=runner,
        dry_run=dry_run,
    )
    close_res = _call_optional_sync_helper(
        "close_discussion",
        repo_root=repo_root,
        discussion_number=disc_num,
        reason="RESOLVED",
        repo_slug=repo_slug,
        runner=runner,
        dry_run=dry_run,
    )
    auto_closed = bool(close_res.get("ok"))
    cache_pruned: dict[str, Any] | None = None
    if auto_closed:
        cache_pruned = intake_dispatcher.prune_resolved_from_cache(
            repo_root=repo_root,
            discussion_numbers=[disc_num],
            reason="RESOLVED",
            dry_run=dry_run,
        )
    return {
        "ok": bool(final_res.get("ok")) or auto_closed,
        "discussion_number": disc_num,
        "release_tag": norm_tag,
        "linked_issues_count": len(linked),
        "open_linked_issues": open_nums,
        "forced": bool(force),
        "final_receipt": final_res,
        "close_discussion": close_res,
        "auto_closed": auto_closed,
        "cache_pruned": cache_pruned,
    }


__all__ = [
    "are_all_linked_issues_closed",
    "find_linked_issues_for_discussion",
    "format_shipped_comment",
    "format_tracking_plan_comment",
    "handle_board_close_discussion_hook",
    "handle_board_create_discussion_hook",
    "handle_release_closeout_discussion",
]
