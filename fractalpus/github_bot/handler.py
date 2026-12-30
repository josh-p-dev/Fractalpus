"""Event handler, GitHub Actions output writer, and PR comment poster for `fractalpus.github_bot`.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .formatter import format_response_markdown
from .hygiene import HygieneFinding, scan_and_redact
from .parser import BOT_MARKER, parse_command
from .permissions import check_permission


@dataclass(frozen=True)
class BotResult:
    """Structured outcome from handling a GitHub PR comment event."""

    triggered: bool
    command: str
    authorized: bool
    status: str  # "ok"|"ignored"|"denied"|"blocked"|"error"|"posted"
    hygiene_passed: bool
    response_markdown: str
    response_json: str
    details: dict[str, Any] = field(default_factory=dict)


def _serialize_hygiene_findings(findings: tuple[HygieneFinding, ...]) -> list[dict[str, Any]]:
    return [
        {
            "rule": item.rule,
            "kind": item.kind,
            "redacted_match": item.redacted_match,
            "message": item.message,
            "blocking": item.blocking,
        }
        for item in findings
    ]


def _make_result(
    *,
    triggered: bool,
    command: str,
    authorized: bool,
    status: str,
    hygiene_passed: bool,
    details: dict[str, Any],
) -> BotResult:
    payload: dict[str, Any] = {
        "triggered": triggered,
        "command": command,
        "authorized": authorized,
        "status": status,
        "hygiene_passed": hygiene_passed,
        "details": details,
    }
    markdown = format_response_markdown(payload)
    md_hygiene = scan_and_redact(markdown)
    if not md_hygiene.passed:
        hygiene_passed = False
        status = "blocked"
        existing = list(details.get("hygiene_findings") or [])
        existing.extend(_serialize_hygiene_findings(md_hygiene.findings))
        details = dict(details)
        details["hygiene_findings"] = existing
        details["reason"] = "output_hygiene_blocked"
        details["summary"] = "Response blocked by Bucket-A hygiene guard; sensitive content redacted."
        payload.update({
            "status": status,
            "hygiene_passed": hygiene_passed,
            "details": details,
        })
        markdown = scan_and_redact(format_response_markdown(payload)).sanitized_text
    elif md_hygiene.findings:
        markdown = md_hygiene.sanitized_text

    # Guarantee the self-loop marker remains at the footer.
    if not markdown.rstrip().endswith(BOT_MARKER):
        markdown = f"{markdown.rstrip()}\n{BOT_MARKER}"

    response_obj = {
        "triggered": triggered,
        "command": command,
        "authorized": authorized,
        "status": status,
        "hygiene_passed": hygiene_passed,
        "response_markdown": markdown,
        "details": details,
    }
    return BotResult(
        triggered=triggered,
        command=command,
        authorized=authorized,
        status=status,
        hygiene_passed=hygiene_passed,
        response_markdown=markdown,
        response_json=json.dumps(response_obj, sort_keys=True),
        details=details,
    )


def load_event_context(event_path: str | Path | None = None) -> dict[str, Any]:
    """Load and normalize a GitHub Actions event JSON payload."""
    raw_path = str(event_path).strip() if event_path is not None else os.environ.get("GITHUB_EVENT_PATH", "").strip()
    if not raw_path:
        return {}
    path = Path(raw_path)
    if not path.is_file():
        return {}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}

    comment = data.get("comment") if isinstance(data.get("comment"), dict) else {}
    issue = data.get("issue") if isinstance(data.get("issue"), dict) else {}
    pull_request = data.get("pull_request") if isinstance(data.get("pull_request"), dict) else {}
    repo_obj = data.get("repository") if isinstance(data.get("repository"), dict) else {}
    sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}

    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    if not user and isinstance(pull_request.get("user"), dict):
        user = pull_request["user"]
    if not user:
        user = sender

    pr_number: int | None = None
    if isinstance(pull_request.get("number"), int):
        pr_number = pull_request["number"]
    elif isinstance(issue.get("number"), int):
        pr_number = issue["number"]

    repo_name = ""
    if isinstance(repo_obj.get("full_name"), str):
        repo_name = repo_obj["full_name"]

    comment_body = ""
    if isinstance(comment.get("body"), str):
        comment_body = comment["body"]
    elif isinstance(pull_request.get("body"), str):
        comment_body = pull_request["body"]

    author = str(user.get("login") or "")
    author_type = str(user.get("type") or "")
    author_association = str(
        comment.get("author_association")
        or pull_request.get("author_association")
        or issue.get("author_association")
        or "NONE"
    )

    return {
        "comment_body": comment_body,
        "author": author,
        "author_association": author_association,
        "is_bot": author_type.lower() == "bot",
        "pr_number": pr_number,
        "repo": repo_name,
        "event_name": os.environ.get("GITHUB_EVENT_NAME", ""),
        "comment_id": comment.get("id"),
        "is_pull_request": bool(pull_request) or isinstance(issue.get("pull_request"), dict),
    }


def _build_command_plan(command: str, scope: str, dry_run: bool) -> tuple[str, list[dict[str, Any]]]:
    target = scope or "(repo)"
    prefix = "[dry-run] " if dry_run else ""
    if command == "review":
        return (
            f"{prefix}Prepared review checklist for `{target}`.",
            [
                {"text": f"Inspect diff and changed modules under `{target}`", "done": False},
                {"text": "Verify tests, typing, and public hygiene checks", "done": False},
                {"text": "Report actionable findings with severity", "done": False},
            ],
        )
    if command == "triage":
        return (
            f"{prefix}Prepared triage checklist for `{target}`.",
            [
                {"text": f"Classify scope and blast radius for `{target}`", "done": False},
                {"text": "Identify owner lane and verification gates", "done": False},
                {"text": "Recommend next action or PR split", "done": False},
            ],
        )
    return (
        f"{prefix}Prepared fix plan for `{target}`.",
        [
            {"text": f"Reproduce issue inside `{target}`", "done": False},
            {"text": "Apply minimal scoped patch on a feature branch", "done": False},
            {"text": "Run unit tests and hygiene gate before opening PR", "done": False},
        ],
    )


def post_pr_comment(
    *,
    repo: str,
    pr_number: int | str,
    body: str,
    token: str,
    api_base: str = "https://api.github.com",
    comment_id: int | str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Post or update a PR issue comment using stdlib `urllib.request`."""
    if not repo or "/" not in repo:
        raise ValueError("Invalid repository name; expected 'owner/repo'.")
    if not token:
        raise ValueError("Missing GitHub token for posting PR comment.")

    base = api_base.rstrip("/")
    if comment_id is not None:
        url = f"{base}/repos/{repo}/issues/comments/{comment_id}"
        method = "PATCH"
    else:
        url = f"{base}/repos/{repo}/issues/{pr_number}/comments"
        method = "POST"

    payload = json.dumps({"body": body}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "fractalpus-github-bot/1",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw else {"status_code": resp.status}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API error {exc.code}: {err_body[:300]}") from exc


def write_github_output(result: BotResult, output_path: str | Path) -> None:
    """Write all 7 action outputs safely using unique heredoc delimiters."""
    path = Path(output_path)
    entries: list[tuple[str, str]] = [
        ("triggered", "true" if result.triggered else "false"),
        ("command", result.command),
        ("authorized", "true" if result.authorized else "false"),
        ("status", result.status),
        ("hygiene-passed", "true" if result.hygiene_passed else "false"),
        ("response-markdown", result.response_markdown),
        ("response-json", result.response_json),
    ]
    lines: list[str] = []
    for key, value in entries:
        text = "" if value is None else str(value)
        if "\n" in text or "\r" in text:
            delimiter = f"EOF_{uuid.uuid4().hex}"
            while delimiter in text:
                delimiter = f"EOF_{uuid.uuid4().hex}"
            lines.append(f"{key}<<{delimiter}")
            lines.append(text)
            lines.append(delimiter)
        else:
            lines.append(f"{key}={text}")

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")


def handle_event(
    *,
    comment_body: str | None = None,
    author: str | None = None,
    author_association: str | None = None,
    pr_number: int | str | None = None,
    repo: str | None = None,
    command: str | None = None,
    allowed_associations: Iterable[str] | None = None,
    allowed_actors: Iterable[str] | None = None,
    dry_run: bool | None = None,
    post_comment: bool = False,
    github_token_env: str = "GITHUB_TOKEN",
    working_directory: str | Path | None = None,
    mode: str = "dry-run",
    event_path: str | Path | None = None,
    is_bot: bool | None = None,
) -> BotResult:
    """Process a GitHub PR comment event end-to-end with hygiene and auth gates."""
    ctx = load_event_context(event_path)

    eff_body = comment_body if comment_body is not None else str(ctx.get("comment_body") or "")
    eff_author = author if author is not None else str(ctx.get("author") or "")
    eff_assoc = author_association if author_association is not None else str(ctx.get("author_association") or "NONE")
    eff_is_bot = bool(is_bot) if is_bot is not None else bool(ctx.get("is_bot", False))
    eff_repo = repo if repo is not None else str(ctx.get("repo") or os.environ.get("GITHUB_REPOSITORY", ""))
    eff_pr = pr_number if pr_number is not None else ctx.get("pr_number")

    input_hygiene = scan_and_redact(eff_body)
    hygiene_findings: list[dict[str, Any]] = _serialize_hygiene_findings(input_hygiene.findings)
    safe_body = input_hygiene.sanitized_text

    # Parse directive (or use explicit command override)
    if command is not None and command.strip():
        cmd_clean = command.strip().lower()
        parsed_triggered = True
        parsed_args: dict[str, Any] = {"dry_run": bool(dry_run)}
        parsed_reason = "explicit_override"
        # Still reject self-loop markers on comment body if present.
        if BOT_MARKER in eff_body:
            parsed_triggered = False
            cmd_clean = ""
            parsed_reason = "self_loop_marker"
    else:
        parsed = parse_command(safe_body)
        parsed_triggered = parsed.triggered
        cmd_clean = parsed.command
        parsed_args = dict(parsed.args)
        parsed_reason = parsed.reason

    eff_dry_run = bool(dry_run) if dry_run is not None else bool(parsed_args.get("dry_run", False))
    raw_scope = str(parsed_args.get("scope") or "")
    scope_hygiene = scan_and_redact(raw_scope) if raw_scope else None
    if scope_hygiene is not None and scope_hygiene.findings:
        hygiene_findings.extend(_serialize_hygiene_findings(scope_hygiene.findings))
    safe_scope = scope_hygiene.sanitized_text if scope_hygiene is not None else ""

    hygiene_passed = input_hygiene.passed and (scope_hygiene.passed if scope_hygiene is not None else True)

    base_details: dict[str, Any] = {
        "author": eff_author or "unknown",
        "author_association": (eff_assoc or "NONE").upper(),
        "repo": eff_repo,
        "pr_number": eff_pr,
        "scope": safe_scope,
        "dry_run": eff_dry_run,
        "mode": "dry-run" if eff_dry_run else mode,
        "working_directory": str(working_directory) if working_directory is not None else "",
        "reason": parsed_reason,
        "hygiene_findings": hygiene_findings,
    }

    if not parsed_triggered:
        base_details["summary"] = f"Ignored comment ({parsed_reason})."
        return _make_result(
            triggered=False,
            command=cmd_clean,
            authorized=False,
            status="ignored" if hygiene_passed else "blocked",
            hygiene_passed=hygiene_passed,
            details=base_details,
        )

    perm = check_permission(
        eff_author,
        eff_assoc,
        cmd_clean,
        allowed_associations=allowed_associations,
        allowed_actors=allowed_actors,
        is_bot=eff_is_bot,
    )
    base_details["author"] = perm.author or "unknown"
    base_details["author_association"] = perm.author_association
    base_details["reason"] = perm.reason

    if not perm.authorized:
        base_details["summary"] = f"Permission denied for `{cmd_clean}` ({perm.reason})."
        return _make_result(
            triggered=True,
            command=cmd_clean,
            authorized=False,
            status="denied" if hygiene_passed else "blocked",
            hygiene_passed=hygiene_passed,
            details=base_details,
        )

    if not hygiene_passed:
        base_details["reason"] = "input_hygiene_blocked"
        base_details["summary"] = "Blocked by Bucket-A hygiene guard; sensitive input redacted."
        base_details["findings"] = hygiene_findings
        return _make_result(
            triggered=True,
            command=cmd_clean,
            authorized=True,
            status="blocked",
            hygiene_passed=False,
            details=base_details,
        )

    summary, checklist = _build_command_plan(cmd_clean, safe_scope, eff_dry_run)
    base_details["summary"] = summary
    base_details["checklist"] = checklist
    if hygiene_findings:
        base_details["findings"] = hygiene_findings

    result = _make_result(
        triggered=True,
        command=cmd_clean,
        authorized=True,
        status="ok",
        hygiene_passed=True,
        details=base_details,
    )

    if (
        post_comment
        and not eff_dry_run
        and result.hygiene_passed
        and result.authorized
        and eff_repo
        and eff_pr is not None
    ):
        token = os.environ.get(github_token_env, "").strip()
        if not token:
            err_details = dict(result.details)
            err_details["reason"] = f"missing_token_env:{github_token_env}"
            err_details["summary"] = f"Unable to post comment: environment variable `{github_token_env}` is not set."
            return _make_result(
                triggered=True,
                command=cmd_clean,
                authorized=True,
                status="error",
                hygiene_passed=result.hygiene_passed,
                details=err_details,
            )
        try:
            posted_resp = post_pr_comment(
                repo=eff_repo,
                pr_number=eff_pr,
                body=result.response_markdown,
                token=token,
            )
        except (urllib.error.URLError, OSError, ValueError, RuntimeError) as exc:
            err_details = dict(result.details)
            err_details["reason"] = "post_comment_failed"
            err_details["summary"] = f"Failed to post PR comment: {exc}"
            return _make_result(
                triggered=True,
                command=cmd_clean,
                authorized=True,
                status="error",
                hygiene_passed=result.hygiene_passed,
                details=err_details,
            )
        posted_details = dict(result.details)
        posted_details["reason"] = "comment_posted"
        posted_details["comment_url"] = posted_resp.get("html_url", "")
        return _make_result(
            triggered=True,
            command=cmd_clean,
            authorized=True,
            status="posted",
            hygiene_passed=result.hygiene_passed,
            details=posted_details,
        )

    return result
