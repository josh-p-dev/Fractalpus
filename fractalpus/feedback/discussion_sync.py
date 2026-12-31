"""Autonomic GitHub Discussion intake sync and Bucket-A-redacted receipt commenter."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fractalpus.feedback.redactor import redact_text, verify_redacted
from fractalpus.security.prompt_injection_firewall import (
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    TRUST_TIER_SOLE_FOUNDER,
    classify_author_trust,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
DEFAULT_REPO_SLUG = "josh-p-dev/Fractalpus"
SYNC_STATE_RELPATH = Path(".ops") / "discussion_sync_state.json"

ORIGIN_DISCUSSION_RE = re.compile(
    r"(?i)\b(?:origin[-_\s]+)?discussion\s*:\s*#(\d+)\b"
)

_LEAK_CHECKS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_path", re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:\\")),
    ("macos_home_path", re.compile(r"(?<![A-Za-z0-9_])/Users/[^\s\"'<>|,;()]+")),
    ("linux_home_path", re.compile(r"(?<![A-Za-z0-9_])/home/[^\s\"'<>|,;()]+")),
    ("secret_sk", re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}")),
    ("secret_ghp", re.compile(r"\bghp_[A-Za-z0-9_]{6,}")),
    ("secret_github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{6,}")),
    ("secret_aiza", re.compile(r"\bAIza[A-Za-z0-9_\-]{6,}")),
    ("secret_akia", re.compile(r"\bAKIA[A-Z0-9]{6,}")),
    ("secret_slack", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{6,}")),
    ("secret_private_key", re.compile(r"PRIVATE KEY")),
    ("secret_bearer", re.compile(r"(?i)\bBearer\s+(?!\[REDACTED)[A-Za-z0-9._\-~+/=]+")),
)

_DISCUSSION_BY_NUMBER_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    discussion(number: $number) {
      id
      number
      url
      title
      body
      closed
      authorAssociation
      author {
        login
      }
    }
  }
}
""".strip()

_ADD_DISCUSSION_COMMENT_MUTATION = """
mutation($discussionId: ID!, $body: String!) {
  addDiscussionComment(input: {discussionId: $discussionId, body: $body}) {
    comment {
      id
      url
    }
  }
}
""".strip()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


_GITHUB_REMOTE_RE = re.compile(
    r"(?:^git@github\.com:|github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def _split_repo_slug(repo_slug: str | None) -> tuple[str, str] | None:
    if not isinstance(repo_slug, str):
        return None
    parts = repo_slug.strip().split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    return parts[0], parts[1]


def _resolve_repo_slug(repo_slug: str | None, repo_root: Path) -> str:
    """Resolve ``owner/name`` from explicit arg, repo configs, or git origin remote."""
    if isinstance(repo_slug, str):
        stripped = repo_slug.strip()
        if _split_repo_slug(stripped) is not None:
            return stripped

    for rel in (Path(".ops") / "fractalpus.json", Path("fractalpus.config.json")):
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            continue
        if isinstance(data, dict):
            github_cfg = data.get("github")
            if isinstance(github_cfg, dict):
                candidate = github_cfg.get("repo")
                if isinstance(candidate, str) and _split_repo_slug(candidate) is not None:
                    return candidate.strip()

    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError:
        return ""
    if getattr(proc, "returncode", 1) == 0:
        remote_url = (getattr(proc, "stdout", "") or "").strip()
        match = _GITHUB_REMOTE_RE.search(remote_url)
        if match is not None:
            candidate = match.group(1).strip()
            if _split_repo_slug(candidate) is not None:
                return candidate

    return ""


def is_sole_founder_discussion(
    author_login: str | None,
    author_association: str | None,
) -> bool:
    """Return True strictly for exact sole-founder OWNER identity (fail-closed)."""
    if (
        not isinstance(author_login, str)
        or not isinstance(author_association, str)
        or author_login != SOLE_FOUNDER_LOGIN
        or author_association != SOLE_FOUNDER_ASSOCIATION
    ):
        return False
    return (
        classify_author_trust(author_login, author_association)
        == TRUST_TIER_SOLE_FOUNDER
    )


def extract_origin_discussion_numbers(text: str | None) -> list[int]:
    """Extract unique positive discussion numbers referenced in text."""
    if not isinstance(text, str) or not text:
        return []
    seen: set[int] = set()
    numbers: list[int] = []
    for match in ORIGIN_DISCUSSION_RE.finditer(text):
        value = int(match.group(1))
        if value > 0 and value not in seen:
            seen.add(value)
            numbers.append(value)
    return numbers


def sanitize_discussion_comment_body(body: str, *, tier: str = "standard") -> str:
    """Apply fail-closed Bucket-A redaction and verify no path/secret leaks remain."""
    redacted = redact_text(str(body), tier=tier).redacted_text
    verification = verify_redacted(redacted, tier=tier)
    if not verification.passed:
        categories = sorted({finding.category for finding in verification.findings})
        raise ValueError(
            f"Redaction verification failed (categories: {', '.join(categories)})"
        )
    leaked_rules = [
        name for name, pattern in _LEAK_CHECKS if pattern.search(redacted) is not None
    ]
    if leaked_rules:
        raise ValueError(
            f"Redaction safety check failed (rules: {', '.join(leaked_rules)})"
        )
    return redacted


def _default_sync_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "comments_posted": {},
        "synced_discussions": {},
        "updated_utc": "",
    }


def load_sync_state(repo_root: str | Path) -> dict[str, Any]:
    """Load persisted discussion sync state from ``.ops/discussion_sync_state.json``."""
    from fractalpus.feedback.discussion_ingestor import _read_json_dict

    state_path = Path(repo_root).expanduser() / SYNC_STATE_RELPATH
    raw = _read_json_dict(state_path)
    state = _default_sync_state()
    if isinstance(raw.get("comments_posted"), dict):
        state["comments_posted"] = dict(raw["comments_posted"])
    if isinstance(raw.get("synced_discussions"), dict):
        state["synced_discussions"] = dict(raw["synced_discussions"])
    if isinstance(raw.get("updated_utc"), str):
        state["updated_utc"] = raw["updated_utc"]
    return state


def save_sync_state(repo_root: str | Path, state: dict[str, Any]) -> Path:
    """Atomically persist discussion sync state to ``.ops/discussion_sync_state.json``."""
    from fractalpus.feedback.discussion_ingestor import _write_json_atomic

    state_path = Path(repo_root).expanduser() / SYNC_STATE_RELPATH
    payload = {
        "schema_version": SCHEMA_VERSION,
        "comments_posted": dict(state.get("comments_posted") or {}),
        "synced_discussions": dict(state.get("synced_discussions") or {}),
        "updated_utc": _utc_now_iso(),
    }
    _write_json_atomic(state_path, payload)
    return state_path


def fetch_discussion_by_number(
    repo_slug: str,
    discussion_number: int,
    *,
    runner: Any = None,
) -> dict[str, Any] | None:
    """Fetch a single GitHub Discussion node via ``gh api graphql``."""
    parsed = _split_repo_slug(repo_slug)
    if parsed is None or int(discussion_number) <= 0:
        return None
    owner, name = parsed
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_DISCUSSION_BY_NUMBER_QUERY}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"number={int(discussion_number)}",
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
        return None
    stdout = getattr(proc, "stdout", "") or ""
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    node = (
        payload.get("data", {})
        .get("repository", {})
        .get("discussion")
    )
    return node if isinstance(node, dict) else None


def fetch_owner_open_discussions(
    repo_slug: str | None = DEFAULT_REPO_SLUG,
    *,
    limit: int = 25,
    runner: Any = None,
) -> list[dict[str, Any]]:
    """Fetch open GitHub Discussions authored strictly by the sole-founder OWNER."""
    if _split_repo_slug(repo_slug) is None:
        return []
    assert isinstance(repo_slug, str)
    from fractalpus.feedback.discussion_ingestor import (
        _extract_discussion_fields,
        fetch_github_discussions,
    )

    nodes = fetch_github_discussions(repo_slug, limit=limit, runner=runner)
    result: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if bool(node.get("closed", False)):
            continue
        fields = _extract_discussion_fields(node)
        if is_sole_founder_discussion(
            fields["author_login"],
            fields["author_association"],
        ):
            result.append(node)
    return result


def post_discussion_comment(
    *,
    repo_root: str | Path,
    discussion_number: int,
    body: str,
    kind: str = "manual",
    dedup_key: str | None = None,
    repo_slug: str = DEFAULT_REPO_SLUG,
    discussion_id: str | None = None,
    author_login: str | None = None,
    author_association: str | None = None,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Post an idempotent, Bucket-A-redacted comment to a sole-founder discussion."""
    from fractalpus.feedback.discussion_ingestor import _extract_discussion_fields

    disc_num = int(discussion_number)
    resolved_id = (discussion_id or "").strip()
    resolved_login = author_login
    resolved_assoc = author_association

    if resolved_login is None or resolved_assoc is None or (not dry_run and not resolved_id):
        fetched = fetch_discussion_by_number(repo_slug, disc_num, runner=runner)
        if fetched is None:
            return {
                "ok": False,
                "skipped": True,
                "reason": "discussion_not_found",
                "discussion_number": disc_num,
            }
        fields = _extract_discussion_fields(fetched)
        if resolved_login is None:
            resolved_login = fields["author_login"]
        if resolved_assoc is None:
            resolved_assoc = fields["author_association"]
        if not resolved_id:
            resolved_id = fields["discussion_id"]

    if not is_sole_founder_discussion(resolved_login, resolved_assoc):
        return {
            "ok": False,
            "skipped": True,
            "reason": "non_owner_rejected",
            "discussion_number": disc_num,
        }

    sanitized_body = sanitize_discussion_comment_body(body)
    digest = hashlib.sha256(sanitized_body.encode("utf-8")).hexdigest()[:16]
    key_suffix = dedup_key if dedup_key else digest
    state_key = f"{disc_num}:{kind}:{key_suffix}"

    state = load_sync_state(repo_root)
    comments_posted = state["comments_posted"]
    if state_key in comments_posted:
        return {
            "ok": True,
            "skipped": True,
            "reason": "duplicate",
            "discussion_number": disc_num,
            "dedup_key": state_key,
            "entry": comments_posted[state_key],
        }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "skipped": False,
            "discussion_number": disc_num,
            "discussion_id": resolved_id,
            "dedup_key": state_key,
            "sanitized_body": sanitized_body,
        }

    if not resolved_id:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_discussion_id",
            "discussion_number": disc_num,
        }

    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_ADD_DISCUSSION_COMMENT_MUTATION}",
        "-F",
        f"discussionId={resolved_id}",
        "-f",
        f"body={sanitized_body}",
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
        return {
            "ok": False,
            "skipped": False,
            "reason": "graphql_error",
            "discussion_number": disc_num,
            "dedup_key": state_key,
        }

    comment_id = ""
    comment_url = ""
    stdout = getattr(proc, "stdout", "") or ""
    try:
        payload = json.loads(stdout)
        comment_obj = (
            payload.get("data", {})
            .get("addDiscussionComment", {})
            .get("comment", {})
        )
        if isinstance(comment_obj, dict):
            comment_id = str(comment_obj.get("id") or "")
            comment_url = str(comment_obj.get("url") or "")
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        pass

    entry = {
        "discussion_number": disc_num,
        "kind": kind,
        "dedup_key": state_key,
        "comment_id": comment_id,
        "comment_url": comment_url,
        "posted_utc": _utc_now_iso(),
    }
    state["comments_posted"][state_key] = entry
    save_sync_state(repo_root, state)

    return {
        "ok": True,
        "dry_run": False,
        "skipped": False,
        "discussion_number": disc_num,
        "dedup_key": state_key,
        "comment_id": comment_id,
        "comment_url": comment_url,
    }


def format_intake_comment(
    *,
    epic_number: int | None = None,
    issue_numbers: Sequence[int] = (),
    pr_numbers: Sequence[int] = (),
    summary: str = "",
) -> str:
    """Format a structured, Bucket-A-safe intake receipt comment."""
    lines: list[str] = ["Intake acknowledged."]
    if epic_number is not None:
        lines.append(f"- Epic: #{int(epic_number)}")
    if issue_numbers:
        refs = ", ".join(f"#{int(n)}" for n in issue_numbers)
        lines.append(f"- Issues: {refs}")
    if pr_numbers:
        refs = ", ".join(f"#{int(n)}" for n in pr_numbers)
        lines.append(f"- PRs: {refs}")
    if summary.strip():
        lines.append(f"- Summary: {summary.strip()}")
    return "\n".join(lines)


def format_closeout_comment(
    *,
    pr_numbers: Sequence[int] = (),
    merge_shas: Sequence[str] = (),
    release_tag: str = "",
    issue_number: int | None = None,
    follow_ups: Sequence[str] = (),
    summary: str = "",
) -> str:
    """Format a structured, Bucket-A-safe closeout receipt comment."""
    lines: list[str] = ["Closeout receipt."]
    if issue_number is not None:
        lines.append(f"- Issue: #{int(issue_number)}")
    if pr_numbers:
        refs = ", ".join(f"#{int(n)}" for n in pr_numbers)
        lines.append(f"- PRs: {refs}")
    if merge_shas:
        shas = ", ".join(str(sha).strip() for sha in merge_shas if str(sha).strip())
        if shas:
            lines.append(f"- Merge SHAs: {shas}")
    if release_tag.strip():
        lines.append(f"- Release: {release_tag.strip()}")
    if summary.strip():
        lines.append(f"- Summary: {summary.strip()}")
    if follow_ups:
        lines.append("- Follow-ups:")
        for item in follow_ups:
            cleaned = str(item).strip()
            if cleaned:
                lines.append(f"  - {cleaned}")
    return "\n".join(lines)


def sync_discussions(
    *,
    repo_root: str | Path,
    repo_slug: str | None = DEFAULT_REPO_SLUG,
    discussions: Sequence[dict[str, Any]] | None = None,
    fetcher: Any = None,
    runner: Any = None,
    dry_run: bool = False,
    limit: int = 25,
    auto_comment_intake: bool = True,
) -> dict[str, Any]:
    """Sync open sole-founder discussions and optionally post intake receipts."""
    from fractalpus.feedback.discussion_ingestor import _extract_discussion_fields

    root_path = Path(repo_root).expanduser()
    resolved_slug = _resolve_repo_slug(repo_slug, root_path)

    if discussions is None and fetcher is None and not resolved_slug:
        return {
            "ok": False,
            "dry_run": bool(dry_run),
            "repo_slug": "",
            "reason": "missing_repo_slug",
            "accepted_count": 0,
            "rejected_non_owner": 0,
            "skipped_closed": 0,
            "comments": [],
        }

    if discussions is not None:
        raw_items = list(discussions)
    elif fetcher is not None:
        raw_items = list(fetcher(resolved_slug, limit=limit) or ())
    else:
        raw_items = fetch_owner_open_discussions(resolved_slug, limit=limit, runner=runner)

    accepted: list[dict[str, Any]] = []
    rejected_non_owner = 0
    skipped_closed = 0
    comment_results: list[dict[str, Any]] = []

    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if bool(item.get("closed", False)):
            skipped_closed += 1
            continue
        fields = _extract_discussion_fields(item)
        if not is_sole_founder_discussion(
            fields["author_login"],
            fields["author_association"],
        ):
            rejected_non_owner += 1
            continue

        accepted.append(fields)
        if auto_comment_intake and fields["discussion_number"] > 0:
            body = format_intake_comment(
                summary=f"Discussion #{fields['discussion_number']} accepted into intake."
            )
            res = post_discussion_comment(
                repo_root=repo_root,
                discussion_number=fields["discussion_number"],
                body=body,
                kind="intake",
                dedup_key=f"intake:{fields['discussion_number']}",
                repo_slug=resolved_slug,
                discussion_id=fields["discussion_id"],
                author_login=fields["author_login"],
                author_association=fields["author_association"],
                runner=runner,
                dry_run=dry_run,
            )
            comment_results.append(res)

    if not dry_run:
        state = load_sync_state(repo_root)
        synced = state["synced_discussions"]
        now_iso = _utc_now_iso()
        for fields in accepted:
            disc_num = fields["discussion_number"]
            if disc_num > 0:
                synced[str(disc_num)] = {
                    "discussion_id": fields["discussion_id"],
                    "discussion_number": disc_num,
                    "synced_utc": now_iso,
                }
        save_sync_state(repo_root, state)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "repo_slug": resolved_slug,
        "accepted_count": len(accepted),
        "rejected_non_owner": rejected_non_owner,
        "skipped_closed": skipped_closed,
        "comments": comment_results,
    }


__all__ = [
    "DEFAULT_REPO_SLUG",
    "ORIGIN_DISCUSSION_RE",
    "SCHEMA_VERSION",
    "SYNC_STATE_RELPATH",
    "extract_origin_discussion_numbers",
    "fetch_discussion_by_number",
    "fetch_owner_open_discussions",
    "format_closeout_comment",
    "format_intake_comment",
    "is_sole_founder_discussion",
    "load_sync_state",
    "post_discussion_comment",
    "sanitize_discussion_comment_body",
    "save_sync_state",
    "sync_discussions",
]
