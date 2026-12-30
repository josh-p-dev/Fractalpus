"""Event handler, GitHub Actions output writer, and PR comment poster for `fractalpus.github_bot`.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .formatter import format_response_markdown
from .hygiene import HygieneFinding, sanitize_value, scan_and_redact
from .parser import BOT_MARKER, parse_command
from .permissions import check_permission


class EventDeduplicator:
    """Thread-safe in-memory deduplicator for GitHub webhook/event delivery IDs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen: set[str] = set()

    def check_and_mark(self, event_id: str) -> bool:
        """Return True if `event_id` was already seen; otherwise record it and return False."""
        key = event_id.strip() if isinstance(event_id, str) else ""
        if not key:
            return False
        with self._lock:
            if key in self._seen:
                return True
            self._seen.add(key)
            return False

    def contains(self, event_id: str) -> bool:
        """Return True if `event_id` has already been recorded."""
        key = event_id.strip() if isinstance(event_id, str) else ""
        if not key:
            return False
        with self._lock:
            return key in self._seen

    def clear(self) -> None:
        """Remove all recorded event IDs."""
        with self._lock:
            self._seen.clear()

    def size(self) -> int:
        """Return the number of recorded event IDs."""
        with self._lock:
            return len(self._seen)


_DEFAULT_DEDUPLICATOR = EventDeduplicator()


def reset_event_deduplicator() -> None:
    """Clear the module-level default event deduplicator."""
    _DEFAULT_DEDUPLICATOR.clear()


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
    sanitized_details, details_findings = sanitize_value(details)
    safe_details: dict[str, Any] = dict(sanitized_details) if isinstance(sanitized_details, dict) else {}
    if details_findings:
        existing_findings = list(safe_details.get("hygiene_findings") or [])
        existing_findings.extend(_serialize_hygiene_findings(details_findings))
        safe_details["hygiene_findings"] = existing_findings
        if any(item.blocking for item in details_findings):
            hygiene_passed = False
            if status != "error":
                status = "blocked"

    payload: dict[str, Any] = {
        "triggered": triggered,
        "command": command,
        "authorized": authorized,
        "status": status,
        "hygiene_passed": hygiene_passed,
        "details": safe_details,
    }
    markdown = format_response_markdown(payload)
    md_hygiene = scan_and_redact(markdown)
    if not md_hygiene.passed:
        hygiene_passed = False
        if status != "error":
            status = "blocked"
        existing = list(safe_details.get("hygiene_findings") or [])
        existing.extend(_serialize_hygiene_findings(md_hygiene.findings))
        safe_details = dict(safe_details)
        safe_details["hygiene_findings"] = existing
        safe_details["reason"] = "output_hygiene_blocked"
        safe_details["summary"] = "Response blocked by Bucket-A hygiene guard; sensitive content redacted."
        payload.update({
            "status": status,
            "hygiene_passed": hygiene_passed,
            "details": safe_details,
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
        "details": safe_details,
    }
    return BotResult(
        triggered=triggered,
        command=command,
        authorized=authorized,
        status=status,
        hygiene_passed=hygiene_passed,
        response_markdown=markdown,
        response_json=json.dumps(response_obj, sort_keys=True),
        details=safe_details,
    )


def _extract_event_id_from_payload(payload: Any) -> str:
    """Extract a delivery/event ID from a GitHub event payload dict if present."""
    if not isinstance(payload, dict):
        return ""
    for key in ("delivery_id", "event_id", "x_github_delivery"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    headers = payload.get("headers")
    if isinstance(headers, dict):
        for h_key, h_val in headers.items():
            if (
                isinstance(h_key, str)
                and h_key.lower() == "x-github-delivery"
                and isinstance(h_val, str)
                and h_val.strip()
            ):
                return h_val.strip()
    return ""


def _validate_event_payload(payload: Any) -> tuple[bool, str]:
    """Validate the structural shape of a GitHub event payload."""
    if not isinstance(payload, dict):
        return False, "Event payload must be a JSON object."
    for field_name in ("comment", "issue", "pull_request", "repository", "sender"):
        if field_name in payload and payload[field_name] is not None and not isinstance(payload[field_name], dict):
            return False, f"Event payload field `{field_name}` must be an object or null."
    comment = payload.get("comment")
    if isinstance(comment, dict) and "body" in comment:
        body = comment["body"]
        if body is not None and not isinstance(body, str):
            return False, "Event payload field `comment.body` must be a string or null."
    return True, ""


def _normalize_event_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize a validated GitHub event payload dict into handler context."""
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
        "event_id": _extract_event_id_from_payload(data),
    }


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

    return _normalize_event_data(data)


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

    safe_body = scan_and_redact(body).sanitized_text
    payload = json.dumps({"body": safe_body}).encode("utf-8")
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
        err_body = scan_and_redact(exc.read().decode("utf-8", errors="replace")).sanitized_text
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


def _malformed_payload_result(summary: str) -> BotResult:
    return _make_result(
        triggered=False,
        command="",
        authorized=False,
        status="error",
        hygiene_passed=True,
        details={
            "reason": "malformed_payload",
            "summary": summary,
        },
    )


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
    event_id: str | None = None,
    event_payload: Any = None,
    deduplicator: EventDeduplicator | None = None,
) -> BotResult:
    """Process a GitHub PR comment event end-to-end with hygiene and auth gates."""
    for field_name, value in (
        ("comment_body", comment_body),
        ("author", author),
        ("author_association", author_association),
        ("repo", repo),
        ("command", command),
        ("event_id", event_id),
    ):
        if value is not None and not isinstance(value, str):
            return _malformed_payload_result(f"Invalid `{field_name}`: expected string or null.")

    ctx: dict[str, Any] = {}
    if event_payload is not None:
        valid, err_msg = _validate_event_payload(event_payload)
        if not valid:
            return _malformed_payload_result(err_msg)
        if event_payload == {} and comment_body is None and command is None:
            return _malformed_payload_result("Empty event payload with no comment or command.")
        ctx = _normalize_event_data(event_payload)
    elif event_path is not None and str(event_path).strip():
        path = Path(str(event_path).strip())
        if not path.is_file():
            return _malformed_payload_result("Event payload file is missing or unreadable.")
        try:
            raw_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return _malformed_payload_result("Event payload file contains invalid JSON or could not be read.")
        valid, err_msg = _validate_event_payload(raw_data)
        if not valid:
            return _malformed_payload_result(err_msg)
        ctx = _normalize_event_data(raw_data)
    else:
        ctx = load_event_context(event_path)

    eff_event_id = (
        (event_id.strip() if isinstance(event_id, str) and event_id.strip() else "")
        or _extract_event_id_from_payload(event_payload)
        or str(ctx.get("event_id") or "").strip()
    )
    if eff_event_id:
        active_dedup = deduplicator if deduplicator is not None else _DEFAULT_DEDUPLICATOR
        if active_dedup.check_and_mark(eff_event_id):
            return _make_result(
                triggered=False,
                command="",
                authorized=False,
                status="ignored",
                hygiene_passed=True,
                details={
                    "reason": "duplicate_event",
                    "event_id": eff_event_id,
                    "duplicate": True,
                    "summary": f"Ignored duplicate event `{eff_event_id}`.",
                },
            )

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
        "working_directory": scan_and_redact(str(working_directory)).sanitized_text if working_directory is not None else "",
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
