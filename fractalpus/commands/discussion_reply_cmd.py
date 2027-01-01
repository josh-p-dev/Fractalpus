"""Drop-in CLI command cell for ``fractalpus reply-discussion``.

Posts, updates in-place, or dry-runs idempotent airlocked replies to GitHub
Discussions using the exact marker format:

    <!-- fractalpus-auto-comment:v1 key=<num>:<kind> content_sha256=<sha> -->

When ``fractalpus.feedback.discussion_reply_guard`` (BZ-1) is available, this
command delegates directly to ``guarded_reply_discussion``. Otherwise, it runs
the same fail-closed ``enforce_github_airlock(..., repo_visibility="public")``
check, private-repo denylist gate, marker formatting, and idempotent
skip/edit/post logic locally.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.security.github_airlock_gate import (
    AirlockBlockedError,
    enforce_github_airlock,
)

DEFAULT_REPO_SLUG = "josh-p-dev/Fractalpus"
VALID_KINDS: tuple[str, ...] = ("intake", "tracking_plan", "closeout")
MARKER_PREFIX = "fractalpus-auto-comment:v1"
AUTO_COMMENT_MARKER_RE = re.compile(
    r"<!--\s*fractalpus-auto-comment:v1\s+key=([^\s>]+)\s+content_sha256=([0-9a-fA-F]{64})\s*-->"
)


class _FallbackAirlockError(RuntimeError):
    """Fail-closed airlock violation with zero-echo receipt."""

    def __init__(self, message: str, *, receipt: dict[str, Any]) -> None:
        super().__init__(message)
        self.receipt: dict[str, Any] = dict(receipt)


def _compute_content_sha256(body: str) -> str:
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()


def _format_marker(discussion_number: int, kind: str, content_sha256: str) -> str:
    return (
        f"<!-- {MARKER_PREFIX} key={int(discussion_number)}:{kind} "
        f"content_sha256={content_sha256} -->"
    )


def _build_marked_body(discussion_number: int, kind: str, body: str) -> tuple[str, str, str]:
    clean_body = body.strip()
    content_sha = _compute_content_sha256(clean_body)
    marker = _format_marker(discussion_number, kind, content_sha)
    marked = f"{marker}\n\n{clean_body}" if clean_body else marker
    return marked, marker, content_sha


def _extract_marker(body: str) -> tuple[str, str] | None:
    match = AUTO_COMMENT_MARKER_RE.search(body or "")
    if not match:
        return None
    return match.group(1), match.group(2).lower()


def _check_private_repo_denylist(
    text: str,
    denylist: tuple[str, ...] | list[str] | None,
) -> list[dict[str, Any]]:
    if not denylist:
        return []
    lowered = text.lower()
    hits: list[dict[str, Any]] = []
    for raw_entry in denylist:
        entry = str(raw_entry).strip().lower()
        if entry and entry in lowered:
            hits.append(
                {
                    "category": "private_repo_denylist",
                    "rule_id": "denylisted_repo_reference",
                    "count": 1,
                    "field_name": "body",
                }
            )
    return hits


def _load_guard_module() -> Any | None:
    try:
        from fractalpus.feedback import discussion_reply_guard

        return discussion_reply_guard
    except ImportError:
        return None


def _default_fetch_comments(repo: str, discussion_number: int) -> list[dict[str, Any]]:
    from fractalpus.feedback import discussion_sync

    discussion = discussion_sync._fetch_discussion(repo, discussion_number)
    if not discussion:
        return []
    nodes = (discussion.get("comments") or {}).get("nodes") or []
    return [dict(n) for n in nodes if isinstance(n, dict)]


def _default_post_comment(repo: str, discussion_number: int, body: str) -> dict[str, Any]:
    from fractalpus.feedback import discussion_sync

    discussion = discussion_sync._fetch_discussion(repo, discussion_number)
    if not discussion or not discussion.get("id"):
        raise RuntimeError(f"Discussion #{discussion_number} not found in {repo}")
    return dict(discussion_sync._post_discussion_comment(str(discussion["id"]), body))


def _default_edit_comment(repo: str, comment_id: str, body: str) -> dict[str, Any]:
    import subprocess

    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

    mutation = (
        "mutation($commentId: ID!, $body: String!) {"
        " updateDiscussionComment(input: {commentId: $commentId, body: $body}) {"
        " comment { id url } } }"
    )
    proc = subprocess.run(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={mutation}",
            "-f",
            f"commentId={comment_id}",
            "-f",
            f"body={body}",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to update discussion comment {comment_id} in {repo} (exit={proc.returncode})"
        )
    payload = json.loads(proc.stdout or "{}")
    comment = (
        ((payload.get("data") or {}).get("updateDiscussionComment") or {}).get("comment") or {}
    )
    return dict(comment)


def _fallback_guarded_reply(
    *,
    discussion_number: int,
    kind: str,
    body: str,
    repo: str,
    repo_root: Path | None = None,
    existing_comments: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
    private_repo_denylist: list[str] | tuple[str, ...] | None = None,
    post_fn: Callable[[str, int, str], dict[str, Any]] | None = None,
    edit_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    fetch_comments_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    key = f"{int(discussion_number)}:{kind}"
    marked_body, marker, content_sha = _build_marked_body(discussion_number, kind, body)

    # 1. Fail-closed public airlock (raises AirlockBlockedError with zero-echo receipt)
    try:
        airlock_receipt = enforce_github_airlock(
            {"body": marked_body},
            repo_visibility="public",
        )
    except AirlockBlockedError as exc:
        raise _FallbackAirlockError(str(exc), receipt=exc.receipt) from exc

    # 2. Private-repo denylist check (zero-echo)
    deny_hits = _check_private_repo_denylist(marked_body, private_repo_denylist)
    if deny_hits:
        receipt = {
            "clean": False,
            "repo_visibility": "public",
            "blocked": True,
            "source_blocked": False,
            "hits": deny_hits,
        }
        raise _FallbackAirlockError(
            "Public airlock blocked outbound GitHub body (rules=[private_repo_denylist:denylisted_repo_reference]).",
            receipt=receipt,
        )

    base: dict[str, Any] = {
        "ok": True,
        "repo": repo,
        "discussion_number": int(discussion_number),
        "kind": kind,
        "key": key,
        "marker": marker,
        "content_sha256": content_sha,
        "marked_body": marked_body,
        "airlock": airlock_receipt,
        "dry_run": bool(dry_run),
    }

    if dry_run:
        base["action"] = "dry_run"
        return base

    comments = (
        list(existing_comments)
        if existing_comments is not None
        else (fetch_comments_fn or _default_fetch_comments)(repo, int(discussion_number))
    )

    matched_comment: dict[str, Any] | None = None
    matched_sha: str | None = None
    for comment in comments:
        parsed = _extract_marker(str(comment.get("body", "")))
        if parsed and parsed[0] == key:
            matched_comment = comment
            matched_sha = parsed[1]
            break

    if matched_comment is not None and matched_sha == content_sha:
        base["action"] = "skipped_unchanged"
        base["comment_id"] = matched_comment.get("id")
        base["comment_url"] = matched_comment.get("url")
        return base

    if matched_comment is not None and matched_comment.get("id"):
        edited = (edit_fn or _default_edit_comment)(
            repo,
            str(matched_comment["id"]),
            marked_body,
        )
        base["action"] = "edited"
        base["comment_id"] = edited.get("id") or matched_comment.get("id")
        base["comment_url"] = edited.get("url") or matched_comment.get("url")
        return base

    posted = (post_fn or _default_post_comment)(repo, int(discussion_number), marked_body)
    base["action"] = "posted"
    base["comment_id"] = posted.get("id")
    base["comment_url"] = posted.get("url")
    return base


def _synthesize_body(
    *,
    discussion_number: int,
    kind: str,
    issues_csv: str | None,
    release_tag: str | None,
) -> str:
    parts: list[str] = [f"Automated `{kind}` update for Discussion #{int(discussion_number)}."]
    if issues_csv:
        issue_items = [s.strip().lstrip("#") for s in issues_csv.split(",") if s.strip()]
        if issue_items:
            refs = ", ".join(f"#{i}" for i in issue_items)
            parts.append(f"Tracked issues: {refs}.")
    if release_tag:
        parts.append(f"Release: `{release_tag.strip()}`.")
    return "\n\n".join(parts)


def _resolve_body(args: argparse.Namespace) -> str:
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_text(encoding="utf-8")
    if getattr(args, "body", None) is not None:
        return str(args.body)
    return _synthesize_body(
        discussion_number=int(args.discussion),
        kind=str(args.kind),
        issues_csv=getattr(args, "issues", None),
        release_tag=getattr(args, "release", None),
    )


def execute_reply_discussion(
    *,
    discussion_number: int,
    kind: str,
    body: str,
    repo: str = DEFAULT_REPO_SLUG,
    dry_run: bool = False,
    existing_comments: list[dict[str, Any]] | None = None,
    private_repo_denylist: list[str] | tuple[str, ...] | None = None,
    post_fn: Callable[[str, int, str], dict[str, Any]] | None = None,
    edit_fn: Callable[[str, str, str], dict[str, Any]] | None = None,
    fetch_comments_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Run guarded discussion reply using BZ-1 guard when installed, else local fail-closed fallback."""
    guard_mod = _load_guard_module()
    if guard_mod is not None and hasattr(guard_mod, "guarded_reply_discussion"):
        return dict(
            guard_mod.guarded_reply_discussion(
                discussion_number=int(discussion_number),
                kind=kind,
                body=body,
                repo=repo,
                existing_comments=existing_comments,
                dry_run=dry_run,
                private_repo_denylist=private_repo_denylist,
                post_fn=post_fn,
                edit_fn=edit_fn,
                fetch_comments_fn=fetch_comments_fn,
            )
        )
    return _fallback_guarded_reply(
        discussion_number=int(discussion_number),
        kind=kind,
        body=body,
        repo=repo,
        existing_comments=existing_comments,
        dry_run=dry_run,
        private_repo_denylist=private_repo_denylist,
        post_fn=post_fn,
        edit_fn=edit_fn,
        fetch_comments_fn=fetch_comments_fn,
    )


def _add_reply_discussion_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--discussion",
        type=int,
        required=True,
        help="GitHub Discussion number to reply to",
    )
    parser.add_argument(
        "--kind",
        choices=VALID_KINDS,
        required=True,
        help="Auto-comment kind (intake, tracking_plan, or closeout)",
    )
    parser.add_argument(
        "--body-file",
        default=None,
        help="Path to markdown file containing the reply body",
    )
    parser.add_argument(
        "--body",
        default=None,
        help="Inline markdown reply body text",
    )
    parser.add_argument(
        "--issues",
        default=None,
        help="Optional comma-separated issue numbers for synthesized summary",
    )
    parser.add_argument(
        "--release",
        default=None,
        help="Optional release tag (e.g. v5.21.52) for synthesized summary",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO_SLUG,
        help=f"GitHub repository slug (default: {DEFAULT_REPO_SLUG})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate airlock and emit marked payload without making any network calls",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON receipt",
    )
    parser.set_defaults(func=cmd_reply_discussion)
    return parser


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "reply-discussion",
        help="Post or update an idempotent, airlocked reply on a GitHub Discussion",
    )
    return _add_reply_discussion_arguments(parser)


def register_feedback_subparser(subparsers: Any) -> Any:
    """Register ``reply-discussion`` as a subparser under ``fractalpus feedback``."""
    return register_parser(subparsers)


def _emit_airlock_blocked(receipt: dict[str, Any], *, as_json: bool) -> int:
    zero_echo_payload = {
        "ok": False,
        "blocked": True,
        "error": "airlock_blocked",
        "receipt": {
            "clean": bool(receipt.get("clean", False)),
            "repo_visibility": str(receipt.get("repo_visibility", "public")),
            "blocked": True,
            "source_blocked": bool(receipt.get("source_blocked", False)),
            "hits": list(receipt.get("hits") or []),
        },
    }
    if as_json:
        print(json.dumps(zero_echo_payload, indent=2, sort_keys=True))
    else:
        hits = zero_echo_payload["receipt"]["hits"]
        rules = ", ".join(
            sorted({f"{h.get('category', 'unknown')}:{h.get('rule_id', 'unknown')}" for h in hits})
        )
        print(
            f"BLOCKED: public airlock rejected discussion reply (rules=[{rules}]).",
            file=sys.stderr,
        )
    return 2


def cmd_reply_discussion(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "as_json", False))
    try:
        body = _resolve_body(args)
    except OSError as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": f"body_file_error: {type(exc).__name__}"}))
        else:
            print(f"ERROR: could not read body file ({type(exc).__name__}).", file=sys.stderr)
        return 1

    guard_mod = _load_guard_module()
    guard_error_cls = getattr(guard_mod, "DiscussionReplyAirlockError", None) if guard_mod else None
    blocked_types: tuple[type[BaseException], ...] = (
        (AirlockBlockedError, _FallbackAirlockError, guard_error_cls)
        if isinstance(guard_error_cls, type)
        else (AirlockBlockedError, _FallbackAirlockError)
    )

    try:
        result = execute_reply_discussion(
            discussion_number=int(args.discussion),
            kind=str(args.kind),
            body=body,
            repo=str(getattr(args, "repo", DEFAULT_REPO_SLUG) or DEFAULT_REPO_SLUG),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
    except blocked_types as exc:
        receipt = getattr(exc, "receipt", {}) or {}
        return _emit_airlock_blocked(receipt, as_json=as_json)

    response = result.get("response")
    inner_failed = isinstance(response, dict) and response.get("ok") is False
    if inner_failed and result.get("ok") is not False:
        result = {**result, "ok": False}
    top_ok = result.get("ok") is not False

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(result.get("marked_body", ""))
    return 0 if top_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reply-discussion")
    _add_reply_discussion_arguments(parser)
    args = parser.parse_args(argv)
    return cmd_reply_discussion(args)


COMMAND_SPEC = CommandSpec(
    name="reply-discussion",
    help="Post or update an idempotent, airlocked reply on a GitHub Discussion",
    register_parser=register_parser,
    handler=cmd_reply_discussion,
    group="feedback",
)


__all__ = [
    "AUTO_COMMENT_MARKER_RE",
    "COMMAND_SPEC",
    "DEFAULT_REPO_SLUG",
    "VALID_KINDS",
    "cmd_reply_discussion",
    "execute_reply_discussion",
    "main",
    "register_feedback_subparser",
    "register_parser",
]


if __name__ == "__main__":
    raise SystemExit(main())
