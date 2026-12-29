"""Persistent `/btw` inbox and pending-decisions aggregator for Fractalpus.

Pure Python 3.10+ standard library only. Stores entries as UTF-8 JSONL under
`.ops/btw_inbox.jsonl` with a module-level threading lock and atomic
temp-file rewrites so concurrent callers and Windows file locks never corrupt
the inbox.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "ack_btw_note",
    "add_btw_note",
    "clear_btw_notes",
    "collect_pending_decisions",
    "drain_pending_btw_notes",
    "format_btw_checkpoint_banner",
    "format_decisions_inbox",
    "list_btw_notes",
    "resolve_btw_note",
    "resolve_inbox_path",
]

_INBOX_LOCK = threading.Lock()
_PAUSE_STATUSES = {"pending", "paused", "awaiting_human", "waiting_human"}
_BLOCKED_SHIFT_STATUSES = {"blocked", "needs_human", "waiting_human", "paused"}
_RESOLVED_STATUSES = {"resolved", "acked", "done", "closed", "cancelled", "canceled", "approved", "rejected"}


def _utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string ending in 'Z'."""
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def resolve_inbox_path(
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
) -> Path:
    """Resolve the path to the `/btw` JSONL inbox file."""
    if inbox_path is not None:
        return Path(inbox_path).resolve()
    return Path(repo_root).resolve() / ".ops" / "btw_inbox.jsonl"


def _read_records_unlocked(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _append_record_unlocked(path: Path, record: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _write_records_atomic_unlocked(path: Path, records: Sequence[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".btw_inbox.",
            suffix=".tmp",
            delete=False,
            newline="\n",
        ) as handle:
            tmp_path = handle.name
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def add_btw_note(
    note: str,
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
    target: str | None = None,
    priority: str = "normal",
    needs_reply: bool | None = None,
) -> dict[str, Any]:
    """Append a new pending `/btw` note to the inbox and return its record."""
    if not isinstance(note, str) or not note.strip():
        raise ValueError("note must be a non-empty string")

    cleaned_note = note.strip()
    normalized_priority = (priority or "").strip().lower() or "normal"
    if needs_reply is None:
        inferred_needs_reply = normalized_priority == "high" or "?" in cleaned_note
    else:
        inferred_needs_reply = bool(needs_reply)

    record: dict[str, Any] = {
        "id": f"btw-{uuid.uuid4().hex[:8]}",
        "note": cleaned_note,
        "created_at": _utc_now_iso(),
        "status": "pending",
        "target": target.strip() if isinstance(target, str) and target.strip() else None,
        "priority": normalized_priority,
        "needs_reply": inferred_needs_reply,
        "reply": None,
        "resolved_at": None,
        "resolves_id": None,
    }

    path = resolve_inbox_path(repo_root=repo_root, inbox_path=inbox_path)
    with _INBOX_LOCK:
        _append_record_unlocked(path, record)
    return dict(record)


def list_btw_notes(
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
    status: str | None = None,
    include_all: bool = False,
    target: str | None = None,
) -> list[dict[str, Any]]:
    """List `/btw` notes filtered by status and optional target."""
    path = resolve_inbox_path(repo_root=repo_root, inbox_path=inbox_path)
    with _INBOX_LOCK:
        records = _read_records_unlocked(path)

    status_filter = status.strip().lower() if isinstance(status, str) and status.strip() else None
    result: list[dict[str, Any]] = []
    for record in records:
        rec_status = str(record.get("status", "")).strip().lower()
        if status_filter is not None:
            if rec_status != status_filter:
                continue
        elif not include_all and rec_status != "pending":
            continue

        if target is not None and record.get("target") != target:
            continue
        result.append(dict(record))
    return result


def ack_btw_note(
    note_id: str,
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Mark a note as `acked` with an `acked_at` timestamp; return it or None."""
    target_id = note_id.strip() if isinstance(note_id, str) else ""
    if not target_id:
        return None

    path = resolve_inbox_path(repo_root=repo_root, inbox_path=inbox_path)
    with _INBOX_LOCK:
        records = _read_records_unlocked(path)
        updated: dict[str, Any] | None = None
        for record in records:
            if record.get("id") == target_id:
                record["status"] = "acked"
                record["acked_at"] = _utc_now_iso()
                updated = dict(record)
                break
        if updated is not None:
            _write_records_atomic_unlocked(path, records)
    return updated


def resolve_btw_note(
    decision_id: str,
    reply: str,
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve an existing `/btw` note or record a resolution for an external decision ID."""
    if not isinstance(decision_id, str) or not decision_id.strip():
        raise ValueError("decision_id must be a non-empty string")
    if not isinstance(reply, str) or not reply.strip():
        raise ValueError("reply must be a non-empty string")

    cleaned_id = decision_id.strip()
    cleaned_reply = reply.strip()
    now = _utc_now_iso()

    path = resolve_inbox_path(repo_root=repo_root, inbox_path=inbox_path)
    with _INBOX_LOCK:
        records = _read_records_unlocked(path)
        for record in records:
            if record.get("id") == cleaned_id:
                record["status"] = "resolved"
                record["reply"] = cleaned_reply
                record["resolved_at"] = now
                record["resolves_id"] = cleaned_id
                _write_records_atomic_unlocked(path, records)
                return dict(record)

        resolution_record: dict[str, Any] = {
            "id": f"btw-{uuid.uuid4().hex[:8]}",
            "note": f"Resolved decision {cleaned_id}",
            "created_at": now,
            "status": "resolved",
            "target": None,
            "priority": "normal",
            "needs_reply": False,
            "reply": cleaned_reply,
            "resolved_at": now,
            "resolves_id": cleaned_id,
        }
        _append_record_unlocked(path, resolution_record)
        return dict(resolution_record)


def clear_btw_notes(
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
    include_all: bool = False,
) -> int:
    """Clear acked/resolved notes (or all notes when `include_all=True`)."""
    path = resolve_inbox_path(repo_root=repo_root, inbox_path=inbox_path)
    with _INBOX_LOCK:
        records = _read_records_unlocked(path)
        if not records:
            return 0
        if include_all:
            removed = len(records)
            kept: list[dict[str, Any]] = []
        else:
            kept = [
                r
                for r in records
                if str(r.get("status", "")).strip().lower() not in {"acked", "resolved"}
            ]
            removed = len(records) - len(kept)

        if removed > 0:
            _write_records_atomic_unlocked(path, kept)
    return removed


def drain_pending_btw_notes(
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
    target: str | None = None,
    mark_acked: bool = True,
) -> list[dict[str, Any]]:
    """Return pending notes (optionally filtered by target), optionally marking them acked."""
    path = resolve_inbox_path(repo_root=repo_root, inbox_path=inbox_path)
    with _INBOX_LOCK:
        records = _read_records_unlocked(path)
        drained: list[dict[str, Any]] = []
        now = _utc_now_iso()
        dirty = False
        for record in records:
            if str(record.get("status", "")).strip().lower() != "pending":
                continue
            if target is not None and record.get("target") != target:
                continue
            if mark_acked:
                record["status"] = "acked"
                record["acked_at"] = now
                dirty = True
            drained.append(dict(record))
        if dirty:
            _write_records_atomic_unlocked(path, records)
    return drained


def format_btw_checkpoint_banner(notes: Sequence[Mapping[str, Any]]) -> str:
    """Format pending `/btw` notes as a concise plain-text checkpoint banner."""
    if not notes:
        return ""
    lines = [f"[BTW INBOX] {len(notes)} pending note(s):"]
    for item in notes:
        note_id = str(item.get("id", "unknown"))
        priority = str(item.get("priority", "normal")).strip().lower() or "normal"
        target = item.get("target")
        target_part = f" -> {target}" if target else ""
        text = str(item.get("note", "")).strip()
        lines.append(f"- [{note_id}] ({priority}){target_part}: {text}")
    return "\n".join(lines)


def _read_json_file(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl_file(path: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return items
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            items.append(obj)
    return items


def _extract_list_items(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("pauses", "items", "decisions"):
            val = data.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
    return []


def _make_decision(
    decision_id: str,
    source: str,
    title: str,
    detail: str,
    priority: str = "normal",
    created_at: str | None = None,
) -> dict[str, Any]:
    return {
        "id": decision_id,
        "source": source,
        "title": title,
        "detail": detail,
        "priority": (priority or "normal").strip().lower() or "normal",
        "created_at": created_at,
        "resolve_command": f'fractalpus btw resolve {decision_id} --reply "..."',
    }


def collect_pending_decisions(
    *,
    repo_root: str | Path = ".",
    inbox_path: str | Path | None = None,
) -> dict[str, Any]:
    """Collect real pending human decisions from live workspace files."""
    root = Path(repo_root).resolve()
    ops_dir = root / ".ops"
    resolved_inbox = resolve_inbox_path(repo_root=root, inbox_path=inbox_path)

    with _INBOX_LOCK:
        btw_records = _read_records_unlocked(resolved_inbox)

    resolved_ids: set[str] = set()
    for rec in btw_records:
        if str(rec.get("status", "")).strip().lower() == "resolved":
            if rec.get("id"):
                resolved_ids.add(str(rec["id"]))
            if rec.get("resolves_id"):
                resolved_ids.add(str(rec["resolves_id"]))

    decisions: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    pending_btw_count = 0

    def _add(item: dict[str, Any], *, is_btw: bool = False) -> None:
        nonlocal pending_btw_count
        did = item["id"]
        if did in resolved_ids or did in seen_ids:
            return
        seen_ids.add(did)
        decisions.append(item)
        if is_btw:
            pending_btw_count += 1

    # 1. Pending /btw notes requiring reply.
    for rec in btw_records:
        rec_id = str(rec.get("id", "")).strip()
        if not rec_id:
            continue
        if str(rec.get("status", "")).strip().lower() != "pending":
            continue
        if rec.get("needs_reply") is not True:
            continue
        note_text = str(rec.get("note", "")).strip()
        _add(
            _make_decision(
                decision_id=rec_id,
                source="btw_inbox",
                title=note_text[:80] or f"/btw note {rec_id}",
                detail=note_text,
                priority=str(rec.get("priority", "normal")),
                created_at=rec.get("created_at"),
            ),
            is_btw=True,
        )

    # 2. Tier-B Ghost Hands pauses.
    pause_files = [
        ops_dir / "ghost_hands_pauses.jsonl",
        ops_dir / "cul_pauses.json",
        ops_dir / "tier_b_pauses.json",
    ]
    for pfile in pause_files:
        if not pfile.is_file():
            continue
        if pfile.suffix == ".jsonl":
            entries = _read_jsonl_file(pfile)
        else:
            entries = _extract_list_items(_read_json_file(pfile))
        for idx, entry in enumerate(entries):
            raw_status = entry.get("status")
            status_norm = str(raw_status).strip().lower() if raw_status is not None else ""
            if status_norm and status_norm not in _PAUSE_STATUSES:
                continue
            raw_id = entry.get("id") or entry.get("pause_id") or f"{pfile.stem}-{idx + 1}"
            decision_id = str(raw_id)
            if not decision_id.startswith("gh_pause:"):
                decision_id = f"gh_pause:{decision_id}"
            title = str(entry.get("title") or entry.get("reason") or entry.get("action") or decision_id)
            detail = str(entry.get("detail") or entry.get("description") or entry.get("reason") or "")
            _add(
                _make_decision(
                    decision_id=decision_id,
                    source="ghost_hands_pauses",
                    title=title,
                    detail=detail,
                    priority=str(entry.get("priority", "high")),
                    created_at=entry.get("created_at") or entry.get("timestamp"),
                )
            )

    # 3. Blocked / human-waiting shift handoffs.
    shifts_dir = ops_dir / "shifts"
    if shifts_dir.is_dir():
        for handoff_file in sorted(shifts_dir.glob("*/SHIFT_HANDOFF.json")):
            data = _read_json_file(handoff_file)
            if not isinstance(data, dict):
                continue
            shift_name = handoff_file.parent.name
            raw_status = str(data.get("status", "")).strip().lower()
            nested = data.get("pending_decisions") or data.get("human_decisions")
            if isinstance(nested, list) and nested:
                for idx, entry in enumerate(nested):
                    if isinstance(entry, dict):
                        eid = str(entry.get("id") or f"{shift_name}:{idx + 1}")
                        decision_id = eid if eid.startswith("shift:") else f"shift:{eid}"
                        title = str(entry.get("title") or entry.get("question") or f"Shift {shift_name} decision")
                        detail = str(entry.get("detail") or entry.get("description") or "")
                        priority = str(entry.get("priority", "high"))
                        created_at = entry.get("created_at") or data.get("updated_at")
                    else:
                        decision_id = f"shift:{shift_name}:{idx + 1}"
                        title = str(entry)
                        detail = ""
                        priority = "high"
                        created_at = data.get("updated_at")
                    _add(
                        _make_decision(
                            decision_id=decision_id,
                            source="shift_handoffs",
                            title=title,
                            detail=detail,
                            priority=priority,
                            created_at=created_at,
                        )
                    )
            elif raw_status in _BLOCKED_SHIFT_STATUSES:
                decision_id = f"shift:{shift_name}"
                title = str(data.get("summary") or f"Shift {shift_name} is {raw_status}")
                detail = str(data.get("blocker") or data.get("reason") or "")
                _add(
                    _make_decision(
                        decision_id=decision_id,
                        source="shift_handoffs",
                        title=title,
                        detail=detail,
                        priority=str(data.get("priority", "high")),
                        created_at=data.get("updated_at") or data.get("created_at"),
                    )
                )

    # 4. Urgent inbox JSON items.
    urgent_dir = ops_dir / "urgent_inbox"
    if urgent_dir.is_dir():
        for ufile in sorted(urgent_dir.glob("*.json")):
            data = _read_json_file(ufile)
            if not isinstance(data, dict):
                continue
            status_norm = str(data.get("status", "")).strip().lower()
            if status_norm in _RESOLVED_STATUSES:
                continue
            raw_id = data.get("id") or ufile.stem
            decision_id = str(raw_id)
            if not decision_id.startswith("urgent:"):
                decision_id = f"urgent:{decision_id}"
            title = str(data.get("title") or data.get("subject") or ufile.stem)
            detail = str(data.get("detail") or data.get("message") or data.get("body") or "")
            _add(
                _make_decision(
                    decision_id=decision_id,
                    source="urgent_inbox",
                    title=title,
                    detail=detail,
                    priority=str(data.get("priority", "high")),
                    created_at=data.get("created_at") or data.get("timestamp"),
                )
            )

    count = len(decisions)
    if count == 0:
        headline = "0 Decisions Waiting on You"
    elif count == 1:
        headline = "1 Decision Waiting on You"
    else:
        headline = f"{count} Decisions Waiting on You"

    return {
        "count": count,
        "headline": headline,
        "pending_btw_count": pending_btw_count,
        "decisions": decisions,
        "sources_checked": [
            "btw_inbox",
            "ghost_hands_pauses",
            "shift_handoffs",
            "urgent_inbox",
        ],
    }


def format_decisions_inbox(payload: Mapping[str, Any]) -> str:
    """Format a `collect_pending_decisions()` payload for human display."""
    headline = str(payload.get("headline", "0 Decisions Waiting on You"))
    decisions = payload.get("decisions") or []
    if not decisions:
        return f"{headline}\nNo pending decisions."

    lines = [headline]
    for item in decisions:
        did = str(item.get("id", "unknown"))
        source = str(item.get("source", "unknown"))
        priority = str(item.get("priority", "normal"))
        title = str(item.get("title", "")).strip()
        resolve_cmd = str(item.get("resolve_command", f'fractalpus btw resolve {did} --reply "..."'))
        lines.append(f"- [{did}] ({source}, {priority}) {title}")
        lines.append(f"  Resolve: {resolve_cmd}")
    return "\n".join(lines)
