"""GitHub Discussions feedback ingestor with S0 prompt-injection firewall."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.security.prompt_injection_firewall import (
    DEFAULT_MAX_SUMMARY_CHARS,
    TRUST_TIER_SOLE_FOUNDER,
    TRUST_TIER_UNTRUSTED,
    classify_author_trust,
    inspect_and_sanitize,
    sanitize_external_text,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
DEFAULT_REPO_SLUG = "josh-p-dev/Fractalpus"

_GRAPHQL_QUERY = """
query($owner: String!, $name: String!, $limit: Int!) {
  repository(owner: $owner, name: $name) {
    discussions(first: $limit, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        id
        number
        url
        title
        body
        closed
        createdAt
        updatedAt
        authorAssociation
        author {
          login
        }
        category {
          name
        }
      }
    }
  }
}
""".strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_title_key(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip().lower())


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_cursor(cursor_path: Path) -> dict[str, Any]:
    raw = _read_json_dict(cursor_path)
    seen_ids = [str(item) for item in raw.get("seen_ids", []) if item is not None]
    seen_numbers = [
        int(item)
        for item in raw.get("seen_numbers", [])
        if isinstance(item, int) and not isinstance(item, bool)
    ]
    last_updated_at = raw.get("last_updated_at")
    return {
        "schema_version": SCHEMA_VERSION,
        "seen_ids": seen_ids,
        "seen_numbers": seen_numbers,
        "last_updated_at": str(last_updated_at) if last_updated_at else "",
        "updated_utc": str(raw.get("updated_utc") or ""),
    }


def _extract_scar_titles(obj: Any, titles: set[str]) -> None:
    if isinstance(obj, dict):
        for key in ("title", "summary", "signature", "id", "scar_id"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                norm = _normalize_title_key(val)
                if norm:
                    titles.add(norm)
        for key in ("scars", "items", "active_scars", "triaged", "entries"):
            nested = obj.get(key)
            if isinstance(nested, (list, dict)):
                _extract_scar_titles(nested, titles)
    elif isinstance(obj, list):
        for item in obj:
            _extract_scar_titles(item, titles)


def _load_active_scar_keys(repo_root: Path) -> set[str]:
    ops_dir = repo_root / ".ops"
    keys: set[str] = set()
    candidates: list[Path] = []
    if ops_dir.is_dir():
        candidates.extend(sorted(ops_dir.glob("scars*.json")))
        triaged = ops_dir / "rsi" / "scars_triaged_latest.json"
        if triaged.is_file():
            candidates.append(triaged)
    for path in candidates:
        data = _read_json_dict(path)
        if data:
            _extract_scar_titles(data, keys)
    return keys


def fetch_github_discussions(
    repo_slug: str = DEFAULT_REPO_SLUG,
    *,
    limit: int = 25,
    runner: Any = None,
) -> list[dict[str, Any]]:
    """Poll GitHub Discussions via ``gh api graphql``."""
    parts = repo_slug.strip().split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return []
    owner, name = parts
    cmd = [
        "gh",
        "api",
        "graphql",
        "-f",
        f"query={_GRAPHQL_QUERY}",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"limit={max(1, int(limit))}",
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
        payload = json.loads(stdout)
    except (json.JSONDecodeError, ValueError, TypeError):
        return []
    if not isinstance(payload, dict):
        return []
    nodes = (
        payload.get("data", {})
        .get("repository", {})
        .get("discussions", {})
        .get("nodes", [])
    )
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, dict)]


def _extract_discussion_fields(item: dict[str, Any]) -> dict[str, Any]:
    author_obj = item.get("author")
    if isinstance(author_obj, dict):
        author_login = str(author_obj.get("login") or "").strip()
    else:
        author_login = str(item.get("author_login") or "").strip()
    author_association = str(item.get("authorAssociation") or item.get("author_association") or "").strip()
    category_obj = item.get("category")
    if isinstance(category_obj, dict):
        category = str(category_obj.get("name") or "").strip()
    else:
        category = str(category_obj or "").strip()
    raw_number = item.get("number", item.get("discussion_number"))
    try:
        number = int(raw_number) if raw_number is not None else 0
    except (TypeError, ValueError):
        number = 0
    return {
        "discussion_id": str(item.get("id") or item.get("discussion_id") or "").strip(),
        "discussion_number": number,
        "url": str(item.get("url") or "").strip(),
        "category": category,
        "created_at": str(item.get("createdAt") or item.get("created_at") or "").strip(),
        "updated_at": str(item.get("updatedAt") or item.get("updated_at") or "").strip(),
        "author_login": author_login,
        "author_association": author_association,
        "title": str(item.get("title") or ""),
        "body": str(item.get("body") or ""),
    }


def _build_card(fields: dict[str, Any]) -> dict[str, Any]:
    author_login = fields["author_login"]
    author_association = fields["author_association"]
    trust_tier = classify_author_trust(author_login, author_association)
    is_founder = trust_tier == TRUST_TIER_SOLE_FOUNDER

    sanitized_title, title_detections, _ = sanitize_external_text(
        fields["title"],
        max_chars=DEFAULT_MAX_SUMMARY_CHARS,
    )
    body_result = inspect_and_sanitize(
        fields["body"],
        author_login=author_login,
        author_association=author_association,
        max_chars=DEFAULT_MAX_SUMMARY_CHARS,
    )
    detections = [d.to_dict() for d in title_detections] + [
        d.to_dict() for d in body_result.detections
    ]

    card: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "discussion_id": fields["discussion_id"],
        "discussion_number": fields["discussion_number"],
        "url": fields["url"],
        "category": fields["category"],
        "created_at": fields["created_at"],
        "updated_at": fields["updated_at"],
        "author_login": author_login,
        "author_association": author_association,
        "trust_tier": TRUST_TIER_SOLE_FOUNDER if is_founder else TRUST_TIER_UNTRUSTED,
        "requires_founder_approval": not is_founder,
        "approved_by_founder": is_founder,
        "auto_dispatch_blocked": not is_founder,
        "raw_body_discarded": not is_founder,
        "sanitized_title": sanitized_title,
        "sanitized_summary": body_result.sanitized_text,
        "firewall_detections": detections,
    }
    if is_founder:
        card["full_title"] = fields["title"]
        card["full_body"] = fields["body"]
    return card


def ingest_discussions(
    *,
    repo_root: str | Path,
    repo_slug: str | None = None,
    fetcher: Callable[..., list[dict[str, Any]]] | None = None,
    open_issue_titles: Sequence[str] | None = None,
    dry_run: bool = False,
    max_items: int = 25,
    sync_intake_receipts: bool = True,
    comment_runner: Any = None,
    dispatch_alerts: bool = True,
) -> dict[str, Any]:
    """Ingest GitHub Discussions into quarantine or sole-founder intake cards."""
    from fractalpus.feedback.discussion_sync import _resolve_repo_slug

    root = Path(repo_root).expanduser()
    resolved_slug = _resolve_repo_slug(repo_slug, root)
    feedback_dir = root / ".ops" / "feedback"
    cursor_path = feedback_dir / "intake_cursor.json"
    quarantine_dir = feedback_dir / "quarantine"
    intake_dir = feedback_dir / "intake"

    if not resolved_slug and fetcher is None:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_github_remote",
            "dry_run": bool(dry_run),
            "repo_slug": "",
            "fetched": 0,
            "ingested_count": 0,
            "quarantined_count": 0,
            "deduped_count": 0,
            "skipped_closed": 0,
            "ingested": [],
            "quarantined": [],
            "cursor_path": str(cursor_path),
            "intake_receipts": [],
        }

    effective_slug = resolved_slug or (repo_slug or "")
    cursor = _load_cursor(cursor_path)
    seen_ids: set[str] = set(cursor["seen_ids"])
    seen_numbers: set[int] = set(cursor["seen_numbers"])
    last_updated_at: str = cursor["last_updated_at"]

    issue_title_keys = {
        _normalize_title_key(title)
        for title in (open_issue_titles or ())
        if _normalize_title_key(title)
    }
    scar_keys = _load_active_scar_keys(root)

    fetch_fn = fetcher if fetcher is not None else fetch_github_discussions
    items = list(fetch_fn(effective_slug, limit=max_items) or ())

    quarantined: list[dict[str, Any]] = []
    ingested: list[dict[str, Any]] = []
    deduped = 0
    skipped_closed = 0

    for raw_item in items:
        if not isinstance(raw_item, dict):
            continue
        if bool(raw_item.get("closed", False)):
            skipped_closed += 1
            continue
        fields = _extract_discussion_fields(raw_item)
        disc_id = fields["discussion_id"]
        disc_num = fields["discussion_number"]
        title_key = _normalize_title_key(fields["title"])

        if (
            (disc_id and disc_id in seen_ids)
            or (disc_num > 0 and disc_num in seen_numbers)
            or (title_key and title_key in issue_title_keys)
            or (title_key and title_key in scar_keys)
        ):
            deduped += 1
            continue

        card = _build_card(fields)
        target_dir = (
            intake_dir
            if card["trust_tier"] == TRUST_TIER_SOLE_FOUNDER
            else quarantine_dir
        )
        card_path = target_dir / f"discussion_{disc_num}.json"

        if not dry_run:
            _write_json_atomic(card_path, card)

        if card["trust_tier"] == TRUST_TIER_SOLE_FOUNDER:
            ingested.append(card)
        else:
            quarantined.append(card)

        if disc_id:
            seen_ids.add(disc_id)
        if disc_num > 0:
            seen_numbers.add(disc_num)
        updated_at = fields["updated_at"]
        if updated_at and updated_at > last_updated_at:
            last_updated_at = updated_at

    if not dry_run:
        new_cursor = {
            "schema_version": SCHEMA_VERSION,
            "seen_ids": sorted(seen_ids),
            "seen_numbers": sorted(seen_numbers),
            "last_updated_at": last_updated_at,
            "updated_utc": _utc_now_iso(),
        }
        _write_json_atomic(cursor_path, new_cursor)

    receipt_results: list[dict[str, Any]] = []
    if sync_intake_receipts and not dry_run and ingested:
        from fractalpus.feedback.discussion_reply_guard import (
            guarded_reply_discussion,
        )
        from fractalpus.feedback.discussion_sync import (
            format_intake_comment,
            post_discussion_comment,
        )

        for card in ingested:
            disc_num = int(card.get("discussion_number") or 0)
            if disc_num <= 0:
                continue
            body = format_intake_comment(
                summary=f"Discussion #{disc_num} accepted into intake."
            )

            def _post_intake(
                *,
                discussion_number: int,
                body: str,
                repo: str | None = None,
                _card: dict[str, Any] = card,
            ) -> dict[str, Any]:
                return post_discussion_comment(
                    repo_root=root,
                    discussion_number=discussion_number,
                    body=body,
                    kind="intake",
                    dedup_key=f"intake:{discussion_number}",
                    repo_slug=repo or effective_slug,
                    discussion_id=str(_card.get("discussion_id") or ""),
                    author_login=str(_card.get("author_login") or ""),
                    author_association=str(_card.get("author_association") or ""),
                    runner=comment_runner,
                    dry_run=dry_run,
                )

            receipt_results.append(
                guarded_reply_discussion(
                    discussion_number=disc_num,
                    kind="intake",
                    body=body,
                    repo=effective_slug,
                    repo_root=root,
                    dry_run=dry_run,
                    post_fn=_post_intake,
                )
            )

    dispatch_result: dict[str, Any] = {}
    if dispatch_alerts and not dry_run and ingested:
        try:
            from fractalpus.feedback.intake_dispatcher import (
                dispatch_untriaged_intake_alerts,
            )

            dispatch_result = dispatch_untriaged_intake_alerts(root)
        except Exception as exc:  # noqa: BLE001
            dispatch_result = {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "repo_slug": effective_slug,
        "fetched": len(items),
        "ingested_count": len(ingested),
        "quarantined_count": len(quarantined),
        "deduped_count": deduped,
        "skipped_closed": skipped_closed,
        "ingested": ingested,
        "quarantined": quarantined,
        "cursor_path": str(cursor_path),
        "intake_receipts": receipt_results,
        "dispatch_alerts": dispatch_result,
    }


__all__ = [
    "DEFAULT_REPO_SLUG",
    "SCHEMA_VERSION",
    "fetch_github_discussions",
    "ingest_discussions",
]
