"""Fail-closed airlock and idempotent marker guard for GitHub Discussion replies.

Composes ``fractalpus.security.github_airlock_gate.enforce_github_airlock``
read-only with a case-insensitive private-downstream-repo denylist and a
deterministic HTML marker so automated replies skip identical content and edit
in place when updated.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.security.github_airlock_gate import (
    AirlockBlockedError,
    enforce_github_airlock,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

AUTO_COMMENT_MARKER_PREFIX = "<!-- fractalpus-auto-comment:v1 "
AUTO_COMMENT_MARKER_RE = re.compile(
    r"<!--\s*fractalpus-auto-comment:v1\s+"
    r"key=(?P<key>(?P<discussion_number>\d+):(?P<kind>[^\s>]+))\s+"
    r"content_sha256=(?P<content_sha256>[0-9a-fA-F]{64})\s*-->"
)

DEFAULT_PRIVATE_REPO_DENYLIST: tuple[str, ...] = (
    "private-downstream",
    "internal-ops",
)

_UPDATE_DISCUSSION_COMMENT_MUTATION = """
mutation($commentId: ID!, $body: String!) {
  updateDiscussionComment(input: {commentId: $commentId, body: $body}) {
    comment {
      id
      url
    }
  }
}
""".strip()


class DiscussionReplyAirlockError(RuntimeError):
    """Raised when an outbound GitHub Discussion reply fails airlock checks."""

    def __init__(self, message: str, *, receipt: dict[str, Any]) -> None:
        super().__init__(message)
        self.receipt = receipt


def _normalize_body(body: str) -> str:
    return body.replace("\r\n", "\n").replace("\r", "\n").strip()


def _strip_auto_comment_markers(body: str) -> str:
    lines = [
        line
        for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if not AUTO_COMMENT_MARKER_RE.fullmatch(line.strip())
    ]
    return _normalize_body("\n".join(lines))


def compute_content_sha256(body: str) -> str:
    """Return lowercase hex SHA-256 of normalized body excluding marker lines."""
    normalized = _strip_auto_comment_markers(body)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def build_auto_comment_marker(
    discussion_number: int,
    kind: str,
    content_sha256: str,
) -> str:
    """Build the canonical v1 idempotent HTML marker."""
    return (
        f"{AUTO_COMMENT_MARKER_PREFIX}"
        f"key={int(discussion_number)}:{kind.strip()} "
        f"content_sha256={content_sha256.strip().lower()} -->"
    )


def parse_auto_comment_marker(body: str) -> dict[str, str] | None:
    """Parse the first v1 auto-comment marker from ``body``, or return ``None``."""
    match = AUTO_COMMENT_MARKER_RE.search(body or "")
    if match is None:
        return None
    return {
        "key": match.group("key"),
        "content_sha256": match.group("content_sha256").lower(),
        "discussion_number": match.group("discussion_number"),
        "kind": match.group("kind"),
    }


def attach_auto_comment_marker(
    body: str,
    *,
    discussion_number: int,
    kind: str,
) -> tuple[str, str]:
    """Strip any existing marker, compute SHA-256, and append a fresh marker."""
    clean_body = _strip_auto_comment_markers(body)
    content_sha256 = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()
    marker = build_auto_comment_marker(discussion_number, kind, content_sha256)
    marked_body = f"{clean_body}\n\n{marker}" if clean_body else marker
    return marked_body, content_sha256


def _load_private_repo_denylist(
    private_repo_denylist: Sequence[str] | None = None,
    repo_root: str | Path | None = None,
) -> tuple[str, ...]:
    items: list[str] = list(DEFAULT_PRIVATE_REPO_DENYLIST)

    env_raw = os.environ.get("FRACTALPUS_PRIVATE_REPO_DENYLIST", "")
    if env_raw.strip():
        items.extend(part.strip() for part in env_raw.split(",") if part.strip())

    if repo_root is not None:
        cfg_path = Path(repo_root).expanduser() / ".ops" / "fractalpus.json"
        if cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(cfg, Mapping):
                    raw_list = cfg.get("private_repo_denylist")
                    if isinstance(raw_list, Sequence) and not isinstance(
                        raw_list, (str, bytes)
                    ):
                        items.extend(
                            str(entry).strip()
                            for entry in raw_list
                            if str(entry).strip()
                        )
            except (OSError, ValueError, TypeError):
                pass

    if private_repo_denylist is not None:
        items.extend(
            str(entry).strip()
            for entry in private_repo_denylist
            if str(entry).strip()
        )

    deduped: list[str] = []
    seen: set[str] = set()
    for entry in items:
        lowered = entry.lower()
        if lowered not in seen:
            seen.add(lowered)
            deduped.append(lowered)
    return tuple(deduped)


def validate_discussion_reply_airlock(
    body: str,
    *,
    repo_visibility: str = "public",
    private_repo_denylist: Sequence[str] | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Validate an outbound discussion reply against the public airlock.

    Composes ``enforce_github_airlock`` (fail-closed) and a case-insensitive
    private-downstream-repo denylist check. Raises ``DiscussionReplyAirlockError``
    with zero-echo redacted reasons on any violation.
    """
    hits: list[dict[str, Any]] = []
    base_receipt: dict[str, Any] = {
        "clean": True,
        "repo_visibility": repo_visibility,
        "blocked": False,
        "hits": [],
        "source_blocked": False,
    }
    try:
        base_receipt = enforce_github_airlock(
            {"body": body},
            repo_visibility=repo_visibility,
        )
    except AirlockBlockedError as exc:
        base_receipt = dict(exc.receipt) if isinstance(exc.receipt, Mapping) else base_receipt
        existing_hits = base_receipt.get("hits")
        if isinstance(existing_hits, list):
            hits.extend(h for h in existing_hits if isinstance(h, dict))

    denylist = _load_private_repo_denylist(
        private_repo_denylist=private_repo_denylist,
        repo_root=repo_root,
    )
    body_lower = (body or "").lower()
    denylist_match_count = sum(1 for token in denylist if token and token in body_lower)
    if denylist_match_count > 0:
        hits.append(
            {
                "category": "private_repo_denylist",
                "rule_id": "denylisted_private_repo_reference",
                "count": denylist_match_count,
                "field_name": "body",
            }
        )

    if hits:
        receipt: dict[str, Any] = {
            "clean": False,
            "repo_visibility": base_receipt.get("repo_visibility", repo_visibility),
            "blocked": True,
            "hits": hits,
            "source_blocked": bool(base_receipt.get("source_blocked", False)),
        }
        rule_summary = ", ".join(
            sorted(
                {
                    f"{h.get('category', 'unknown')}:{h.get('rule_id', 'unknown')}"
                    for h in hits
                }
            )
        )
        raise DiscussionReplyAirlockError(
            f"Discussion reply airlock blocked outbound comment "
            f"(visibility={receipt['repo_visibility']}, rules=[{rule_summary}]).",
            receipt=receipt,
        )

    return base_receipt


def decide_idempotent_reply_action(
    existing_comments: Sequence[Mapping[str, Any]],
    *,
    discussion_number: int,
    kind: str,
    content_sha256: str,
) -> dict[str, Any]:
    """Decide whether to skip, edit, or create a guarded discussion comment."""
    target_key = f"{int(discussion_number)}:{kind.strip()}"
    target_sha = content_sha256.strip().lower()

    for comment in existing_comments:
        if not isinstance(comment, Mapping):
            continue
        parsed = parse_auto_comment_marker(str(comment.get("body") or ""))
        if parsed is None or parsed["key"] != target_key:
            continue
        raw_id = comment.get("id")
        comment_id = str(raw_id) if raw_id is not None else None
        if parsed["content_sha256"] == target_sha:
            return {
                "action": "skip",
                "comment_id": comment_id,
                "key": target_key,
                "content_sha256": target_sha,
            }
        return {
            "action": "edit",
            "comment_id": comment_id,
            "key": target_key,
            "content_sha256": target_sha,
        }

    return {
        "action": "create",
        "comment_id": None,
        "key": target_key,
        "content_sha256": target_sha,
    }


def _default_edit_comment(*, comment_id: str, body: str, repo: str | None = None) -> dict[str, Any]:
    del repo
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_UPDATE_DISCUSSION_COMMENT_MUTATION}",
        "-F",
        f"commentId={comment_id}",
        "-F",
        f"body={body}",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"updateDiscussionComment failed (exit={proc.returncode})")
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return {"ok": True, "comment_id": comment_id}
    return {"ok": True, "comment_id": comment_id, "data": data}


def guarded_reply_discussion(
    *,
    discussion_number: int,
    kind: str,
    body: str,
    repo: str | None = None,
    repo_root: str | Path | None = None,
    existing_comments: Sequence[Mapping[str, Any]] | None = None,
    dry_run: bool = False,
    private_repo_denylist: Sequence[str] | None = None,
    post_fn: Callable[..., Any] | None = None,
    edit_fn: Callable[..., Any] | None = None,
    fetch_comments_fn: Callable[..., Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Airlock-check and idempotently reply to a GitHub Discussion.

    Validates airlock FIRST (fail-closed, zero outbound calls on violation).
    """
    receipt = validate_discussion_reply_airlock(
        body,
        repo_visibility="public",
        private_repo_denylist=private_repo_denylist,
        repo_root=repo_root,
    )
    marked_body, content_sha256 = attach_auto_comment_marker(
        body,
        discussion_number=discussion_number,
        kind=kind,
    )

    comments: Sequence[Mapping[str, Any]]
    if existing_comments is not None:
        comments = existing_comments
    elif fetch_comments_fn is not None and not dry_run:
        comments = fetch_comments_fn(discussion_number=discussion_number, repo=repo)
    else:
        comments = ()

    decision = decide_idempotent_reply_action(
        comments,
        discussion_number=discussion_number,
        kind=kind,
        content_sha256=content_sha256,
    )

    result: dict[str, Any] = {
        "ok": True,
        "action": decision["action"],
        "comment_id": decision["comment_id"],
        "key": decision["key"],
        "content_sha256": content_sha256,
        "dry_run": dry_run,
        "airlock_receipt": receipt,
        "marked_body": marked_body,
    }

    if dry_run or decision["action"] == "skip":
        return result

    if decision["action"] == "edit":
        if edit_fn is not None:
            result["response"] = edit_fn(
                comment_id=decision["comment_id"],
                body=marked_body,
                repo=repo,
            )
        else:
            if not decision["comment_id"]:
                raise RuntimeError("Cannot edit discussion comment without comment_id")
            result["response"] = _default_edit_comment(
                comment_id=decision["comment_id"],
                body=marked_body,
                repo=repo,
            )
        if isinstance(result.get("response"), Mapping) and result["response"].get("ok") is False:
            result["ok"] = False
        return result

    if post_fn is not None:
        result["response"] = post_fn(
            discussion_number=discussion_number,
            body=marked_body,
            repo=repo,
        )
    else:
        from fractalpus.feedback import discussion_sync

        result["response"] = discussion_sync.post_discussion_comment(
            repo_root=repo_root or Path.cwd(),
            discussion_number=discussion_number,
            body=marked_body,
            kind=kind,
            repo_slug=repo,
            dry_run=False,
        )
    if isinstance(result.get("response"), Mapping) and result["response"].get("ok") is False:
        result["ok"] = False
    return result


__all__ = [
    "AUTO_COMMENT_MARKER_PREFIX",
    "AUTO_COMMENT_MARKER_RE",
    "DEFAULT_PRIVATE_REPO_DENYLIST",
    "DiscussionReplyAirlockError",
    "attach_auto_comment_marker",
    "build_auto_comment_marker",
    "compute_content_sha256",
    "decide_idempotent_reply_action",
    "guarded_reply_discussion",
    "parse_auto_comment_marker",
    "validate_discussion_reply_airlock",
]
