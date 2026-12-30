"""Command-line entry point for `python -m fractalpus.github_bot`.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

from .handler import handle_event, write_github_output

_HANDLED_EXIT_ZERO_STATUSES: frozenset[str] = frozenset({
    "ok",
    "ignored",
    "denied",
    "blocked",
    "posted",
})


def _parse_csv(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return items if items else None


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.github_bot",
        description="Handle `@fractalpus` GitHub PR comment directives with auth and hygiene guards.",
    )
    parser.add_argument("--event-path", default=None, help="Path to GitHub event JSON payload.")
    parser.add_argument("--comment-body", default=None, help="Override comment body text.")
    parser.add_argument("--author", default=None, help="Override comment author login.")
    parser.add_argument("--author-association", default=None, help="Override GitHub author_association.")
    parser.add_argument("--pr-number", default=None, help="Override PR/issue number.")
    parser.add_argument("--repo", default=None, help="Override repository ('owner/repo').")
    parser.add_argument("--command", default=None, help="Override parsed command (review|triage|fix).")
    parser.add_argument("--allowed-associations", default=None, help="Comma-separated allowed associations.")
    parser.add_argument("--allowed-actors", default=None, help="Comma-separated allowlisted actor logins.")
    parser.add_argument("--dry-run", action="store_true", default=None, help="Enable dry-run mode.")
    parser.add_argument("--post-comment", action="store_true", default=None, help="Post comment to PR via GitHub API.")
    parser.add_argument("--github-token-env", default="GITHUB_TOKEN", help="Env var holding GitHub API token.")
    parser.add_argument("--working-directory", default=None, help="Working directory context.")
    parser.add_argument("--mode", default="dry-run", help="Execution mode label.")
    parser.add_argument("--github-output", default=None, help="Path to GITHUB_OUTPUT file.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    event_path = args.event_path if args.event_path is not None else os.environ.get("GITHUB_EVENT_PATH")
    comment_body = args.comment_body if args.comment_body is not None else os.environ.get("FRACTALPUS_COMMENT_BODY")
    author = args.author if args.author is not None else os.environ.get("FRACTALPUS_AUTHOR")
    author_assoc = (
        args.author_association
        if args.author_association is not None
        else os.environ.get("FRACTALPUS_AUTHOR_ASSOCIATION")
    )
    pr_number = args.pr_number if args.pr_number is not None else os.environ.get("FRACTALPUS_PR_NUMBER")
    repo = (
        args.repo
        if args.repo is not None
        else (os.environ.get("FRACTALPUS_REPO") or os.environ.get("GITHUB_REPOSITORY"))
    )
    command = args.command if args.command is not None else os.environ.get("FRACTALPUS_COMMAND")
    allowed_associations = _parse_csv(
        args.allowed_associations
        if args.allowed_associations is not None
        else os.environ.get("FRACTALPUS_ALLOWED_ASSOCIATIONS")
    )
    allowed_actors = _parse_csv(
        args.allowed_actors
        if args.allowed_actors is not None
        else os.environ.get("FRACTALPUS_ALLOWED_ACTORS")
    )
    dry_run = (
        True
        if args.dry_run
        else (_parse_bool(os.environ.get("FRACTALPUS_DRY_RUN")) if "FRACTALPUS_DRY_RUN" in os.environ else None)
    )
    post_comment = (
        True
        if args.post_comment
        else _parse_bool(os.environ.get("FRACTALPUS_POST_COMMENT"), default=False)
    )
    working_directory = (
        args.working_directory
        if args.working_directory is not None
        else os.environ.get("FRACTALPUS_WORKING_DIRECTORY")
    )
    github_output = (
        args.github_output
        if args.github_output is not None
        else os.environ.get("GITHUB_OUTPUT")
    )

    try:
        result = handle_event(
            comment_body=comment_body,
            author=author,
            author_association=author_assoc,
            pr_number=pr_number,
            repo=repo,
            command=command,
            allowed_associations=allowed_associations,
            allowed_actors=allowed_actors,
            dry_run=dry_run,
            post_comment=post_comment,
            github_token_env=args.github_token_env,
            working_directory=working_directory,
            mode=args.mode,
            event_path=event_path,
        )
        if github_output:
            write_github_output(result, github_output)
        sys.stdout.write(result.response_json + "\n")
        return 0 if result.status in _HANDLED_EXIT_ZERO_STATUSES else 1
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        sys.stderr.write(f"fractalpus.github_bot error: {exc}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
