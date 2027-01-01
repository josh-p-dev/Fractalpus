"""Autonomic GitHub Discussion intake sync and Bucket-A-redacted receipt commenter."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Sequence
from datetime import datetime, timezone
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

RECEIPT_MARKER_RE = re.compile(
    r"<!--\s*fractalpus:discussion-receipt\s+kind=([^\s>]+)\s+key=([^\s>]+)\s*-->"
)

_VALID_CLOSE_REASONS = frozenset({"RESOLVED", "OUTDATED", "DUPLICATE"})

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
      comments(first: 100) {
        nodes {
          id
          url
          body
          createdAt
          authorAssociation
          author {
            login
          }
        }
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

_DELETE_DISCUSSION_COMMENT_MUTATION = """
mutation($commentId: ID!) {
  deleteDiscussionComment(input: {id: $commentId}) {
    comment {
      id
    }
  }
}
""".strip()

_CLOSE_DISCUSSION_MUTATION = """
mutation($discussionId: ID!, $reason: DiscussionCloseReason!) {
  closeDiscussion(input: {discussionId: $discussionId, reason: $reason}) {
    discussion {
      id
      number
      closed
      stateReason
    }
  }
}
""".strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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


def format_receipt_marker(kind: str, key: str) -> str:
    """Format an HTML comment idempotency marker for a discussion receipt."""
    safe_kind = re.sub(r"[\s>]+", "_", str(kind).strip()) or "manual"
    safe_key = re.sub(r"[\s>]+", "_", str(key).strip()) or "unknown"
    return f"<!-- fractalpus:discussion-receipt kind={safe_kind} key={safe_key} -->"


def _extract_comment_nodes(discussion_node: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(discussion_node, dict):
        return []
    comments_obj = discussion_node.get("comments")
    if not isinstance(comments_obj, dict):
        return []
    nodes = comments_obj.get("nodes")
    if not isinstance(nodes, list):
        return []
    return [n for n in nodes if isinstance(n, dict)]


def _comment_author_identity(node: dict[str, Any]) -> tuple[str | None, str | None]:
    author = node.get("author")
    login = author.get("login") if isinstance(author, dict) else None
    assoc = node.get("authorAssociation")
    return (
        str(login) if isinstance(login, str) else None,
        str(assoc) if isinstance(assoc, str) else None,
    )


def _find_remote_duplicate_comment(
    comments: Sequence[dict[str, Any]],
    *,
    kind: str,
    state_key: str,
    dedup_key: str | None = None,
) -> dict[str, Any] | None:
    """Find an existing remote comment matching structured marker or legacy receipt text."""
    for node in comments:
        body = str(node.get("body") or "")
        for match in RECEIPT_MARKER_RE.finditer(body):
            m_kind, m_key = match.group(1), match.group(2)
            if m_kind == kind and m_key == state_key:
                return node
            if m_key == state_key:
                return node
            if dedup_key and m_kind == kind and m_key == dedup_key:
                return node
        if kind == "intake" and "Intake acknowledged." in body:
            return node
        if (
            kind == "closeout"
            and "Resolution Receipt" in body
            and (not dedup_key or dedup_key in body or state_key in body)
        ):
            return node
    return None


def fetch_owner_open_discussions(
    repo_slug: str | None = None,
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
    repo_slug: str | None = None,
    discussion_id: str | None = None,
    author_login: str | None = None,
    author_association: str | None = None,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Post an idempotent, Bucket-A-redacted comment to a sole-founder discussion."""
    from fractalpus.feedback.discussion_ingestor import _extract_discussion_fields

    root_path = Path(repo_root).expanduser()
    resolved_slug = _resolve_repo_slug(repo_slug, root_path)
    disc_num = int(discussion_number)
    if not resolved_slug:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_repo_slug",
            "discussion_number": disc_num,
        }

    resolved_id = (discussion_id or "").strip()
    resolved_login = author_login
    resolved_assoc = author_association
    fetched: dict[str, Any] | None = None

    need_fetch = (
        resolved_login is None
        or resolved_assoc is None
        or not dry_run
        or (not dry_run and not resolved_id)
    )
    if need_fetch:
        fetched = fetch_discussion_by_number(resolved_slug, disc_num, runner=runner)
        if fetched is None and (
            resolved_login is None or resolved_assoc is None or (not dry_run and not resolved_id)
        ):
            return {
                "ok": False,
                "skipped": True,
                "reason": "discussion_not_found",
                "discussion_number": disc_num,
            }
        if fetched is not None:
            fields = _extract_discussion_fields(fetched)
            if resolved_login is None:
                resolved_login = fields["author_login"]
            if resolved_assoc is None:
                resolved_assoc = fields["author_association"]
            if not resolved_id:
                resolved_id = fields["discussion_id"]

    # External-author community feedback Discussions are permitted to receive
    # automated replies, strictly gated by the fail-closed Bucket-A airlock below.
    sanitized_body = sanitize_discussion_comment_body(body)
    digest = hashlib.sha256(sanitized_body.encode("utf-8")).hexdigest()[:16]
    key_suffix = dedup_key if dedup_key else digest
    state_key = f"{disc_num}:{kind}:{key_suffix}"
    marker = format_receipt_marker(kind, state_key)
    if marker not in sanitized_body:
        sanitized_body = f"{sanitized_body}\n\n{marker}"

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

    remote_comments = _extract_comment_nodes(fetched)
    remote_dup = _find_remote_duplicate_comment(
        remote_comments,
        kind=kind,
        state_key=state_key,
        dedup_key=dedup_key,
    )
    if remote_dup is not None:
        entry = {
            "discussion_number": disc_num,
            "kind": kind,
            "dedup_key": state_key,
            "comment_id": str(remote_dup.get("id") or ""),
            "comment_url": str(remote_dup.get("url") or ""),
            "posted_utc": str(remote_dup.get("createdAt") or _utc_now_iso()),
            "remote_duplicate": True,
        }
        state["comments_posted"][state_key] = entry
        if not dry_run:
            save_sync_state(repo_root, state)
        return {
            "ok": True,
            "skipped": True,
            "reason": "remote_duplicate",
            "discussion_number": disc_num,
            "dedup_key": state_key,
            "comment_id": entry["comment_id"],
            "comment_url": entry["comment_url"],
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


def delete_discussion_comment(
    *,
    repo_root: str | Path,
    comment_id: str,
    repo_slug: str | None = None,
    author_login: str | None = None,
    author_association: str | None = None,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete a discussion comment strictly when authored by the sole-founder OWNER."""
    del repo_root, repo_slug
    cid = str(comment_id or "").strip()
    if not is_sole_founder_discussion(author_login, author_association):
        return {
            "ok": False,
            "skipped": True,
            "reason": "non_owner_rejected",
            "comment_id": cid,
        }
    if not cid:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_comment_id",
            "comment_id": "",
        }
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "skipped": False,
            "comment_id": cid,
        }
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_DELETE_DISCUSSION_COMMENT_MUTATION}",
        "-F",
        f"commentId={cid}",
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
            "comment_id": cid,
        }
    return {
        "ok": True,
        "dry_run": False,
        "skipped": False,
        "comment_id": cid,
    }


def deduplicate_discussion_comments(
    *,
    repo_root: str | Path,
    discussion_number: int,
    repo_slug: str | None = None,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Identify and delete duplicate sole-founder OWNER receipt comments on a discussion."""
    from fractalpus.feedback.discussion_ingestor import _extract_discussion_fields

    root_path = Path(repo_root).expanduser()
    resolved_slug = _resolve_repo_slug(repo_slug, root_path)
    disc_num = int(discussion_number)
    if not resolved_slug:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_repo_slug",
            "discussion_number": disc_num,
            "deleted": [],
            "kept": [],
        }

    fetched = fetch_discussion_by_number(resolved_slug, disc_num, runner=runner)
    if fetched is None:
        return {
            "ok": False,
            "skipped": True,
            "reason": "discussion_not_found",
            "discussion_number": disc_num,
            "deleted": [],
            "kept": [],
        }
    fields = _extract_discussion_fields(fetched)
    if not is_sole_founder_discussion(
        fields["author_login"],
        fields["author_association"],
    ):
        return {
            "ok": False,
            "skipped": True,
            "reason": "non_owner_rejected",
            "discussion_number": disc_num,
            "deleted": [],
            "kept": [],
        }

    comments = _extract_comment_nodes(fetched)
    seen_keys: set[str] = set()
    kept_ids: list[str] = []
    deleted_results: list[dict[str, Any]] = []

    for node in comments:
        cid = str(node.get("id") or "").strip()
        body = str(node.get("body") or "")
        login, assoc = _comment_author_identity(node)
        if not is_sole_founder_discussion(login, assoc):
            if cid:
                kept_ids.append(cid)
            continue

        dedup_sig: str | None = None
        marker_match = RECEIPT_MARKER_RE.search(body)
        if marker_match is not None:
            dedup_sig = f"marker:{marker_match.group(1)}:{marker_match.group(2)}"
        elif "Intake acknowledged." in body:
            dedup_sig = "legacy:intake"
        else:
            normalized = " ".join(body.split())
            if normalized:
                dedup_sig = f"body:{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:16]}"

        if dedup_sig is not None and dedup_sig in seen_keys:
            res = delete_discussion_comment(
                repo_root=repo_root,
                comment_id=cid,
                repo_slug=resolved_slug,
                author_login=login,
                author_association=assoc,
                runner=runner,
                dry_run=dry_run,
            )
            deleted_results.append(res)
        else:
            if dedup_sig is not None:
                seen_keys.add(dedup_sig)
            if cid:
                kept_ids.append(cid)

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "skipped": False,
        "discussion_number": disc_num,
        "repo_slug": resolved_slug,
        "kept": kept_ids,
        "deleted": deleted_results,
        "deleted_count": len(deleted_results),
    }


def close_discussion(
    *,
    repo_root: str | Path,
    discussion_number: int,
    reason: str = "RESOLVED",
    repo_slug: str | None = None,
    discussion_id: str | None = None,
    author_login: str | None = None,
    author_association: str | None = None,
    runner: Any = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Close a sole-founder GitHub Discussion via GraphQL (fail-closed)."""
    from fractalpus.feedback.discussion_ingestor import _extract_discussion_fields

    normalized_reason = str(reason or "RESOLVED").strip().upper()
    if normalized_reason not in _VALID_CLOSE_REASONS:
        return {
            "ok": False,
            "skipped": True,
            "reason": "invalid_close_reason",
            "discussion_number": int(discussion_number),
        }

    root_path = Path(repo_root).expanduser()
    resolved_slug = _resolve_repo_slug(repo_slug, root_path)
    disc_num = int(discussion_number)
    if not resolved_slug:
        return {
            "ok": False,
            "skipped": True,
            "reason": "missing_repo_slug",
            "discussion_number": disc_num,
        }

    resolved_id = (discussion_id or "").strip()
    resolved_login = author_login
    resolved_assoc = author_association
    already_closed = False

    if resolved_login is None or resolved_assoc is None or not resolved_id:
        fetched = fetch_discussion_by_number(resolved_slug, disc_num, runner=runner)
        if fetched is None:
            return {
                "ok": False,
                "skipped": True,
                "reason": "discussion_not_found",
                "discussion_number": disc_num,
            }
        already_closed = bool(fetched.get("closed", False))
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

    if already_closed:
        return {
            "ok": True,
            "skipped": True,
            "reason": "already_closed",
            "discussion_number": disc_num,
            "discussion_id": resolved_id,
        }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "skipped": False,
            "discussion_number": disc_num,
            "discussion_id": resolved_id,
            "close_reason": normalized_reason,
        }

    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_CLOSE_DISCUSSION_MUTATION}",
        "-F",
        f"discussionId={resolved_id}",
        "-F",
        f"reason={normalized_reason}",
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
            "discussion_id": resolved_id,
        }

    return {
        "ok": True,
        "dry_run": False,
        "skipped": False,
        "discussion_number": disc_num,
        "discussion_id": resolved_id,
        "close_reason": normalized_reason,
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
    repo_slug: str | None = None,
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
            "skipped": True,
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

    open_nums = {
        fields["discussion_number"]
        for fields in accepted
        if fields.get("discussion_number", 0) > 0
    }

    def _fetch_cached_states(candidate_numbers: list[int]) -> dict[int, dict[str, Any]]:
        states: dict[int, dict[str, Any]] = {}
        for disc_num in candidate_numbers:
            if disc_num in open_nums:
                states[disc_num] = {"closed": False, "state": "OPEN"}
                continue
            if not resolved_slug:
                continue
            node = fetch_discussion_by_number(resolved_slug, disc_num, runner=runner)
            if isinstance(node, dict):
                states[disc_num] = node
        return states

    from fractalpus.feedback.intake_dispatcher import reconcile_cached_discussions

    reconciliation = reconcile_cached_discussions(
        root_path,
        github_state_fetcher=_fetch_cached_states,
        dry_run=dry_run,
    )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "repo_slug": resolved_slug,
        "accepted_count": len(accepted),
        "rejected_non_owner": rejected_non_owner,
        "skipped_closed": skipped_closed,
        "comments": comment_results,
        "reconciliation": reconciliation,
    }


__all__ = [
    "DEFAULT_REPO_SLUG",
    "ORIGIN_DISCUSSION_RE",
    "RECEIPT_MARKER_RE",
    "SCHEMA_VERSION",
    "SYNC_STATE_RELPATH",
    "close_discussion",
    "deduplicate_discussion_comments",
    "delete_discussion_comment",
    "extract_origin_discussion_numbers",
    "fetch_discussion_by_number",
    "fetch_owner_open_discussions",
    "format_closeout_comment",
    "format_intake_comment",
    "format_receipt_marker",
    "is_sole_founder_discussion",
    "load_sync_state",
    "post_discussion_comment",
    "sanitize_discussion_comment_body",
    "save_sync_state",
    "sync_discussions",
]
