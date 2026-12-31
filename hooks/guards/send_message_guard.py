"""PreToolUse guard blocking `send_message` to archived or retired child conversations."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._responses import _deny_response

_ARCHIVED_STATUSES = frozenset({"retired", "archived"})

_SEND_MESSAGE_ARCHIVED_REASON = (
    "Blocked send_message: recipient is archived or retired — spawn a fresh child "
    "instead of messaging a closed conversation."
)


def _get_recipient_cid(args: dict[str, Any]) -> str:
    """Extract recipient conversation ID from `send_message` args (case-insensitive)."""
    if not isinstance(args, dict):
        return ""
    for name in ("Recipient", "recipient", "conversation_id", "conversationId", "to"):
        if name in args and isinstance(args[name], str):
            val = args[name].strip()
            if val:
                return val
    lowered = {"recipient", "conversation_id", "conversationid", "to"}
    for key, val in args.items():
        if isinstance(key, str) and key.lower() in lowered and isinstance(val, str):
            s = val.strip()
            if s:
                return s
    return ""


def _is_entry_archived_or_retired(entry: dict[str, Any]) -> bool:
    """Return True if a registry/shift-card dict marks the conversation archived or retired."""
    if entry.get("archived") is True:
        return True
    if entry.get("retired") is True:
        return True
    status = str(entry.get("status") or "").strip().lower()
    if status in _ARCHIVED_STATUSES:
        return True
    retired_at = str(entry.get("retired_at") or entry.get("retired_utc") or "").strip()
    return bool(retired_at)


def _entry_matches_cid(entry: dict[str, Any], recipient: str) -> bool:
    """Return True if a dict entry corresponds to `recipient`."""
    for key in ("conversation_id", "conversationId", "cid", "id"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip() == recipient:
            return True
    return False


def _load_json_safe(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _check_json_obj_for_recipient(obj: Any, recipient: str) -> bool | None:
    """Return True if archived/retired, False if explicitly active, None if not found."""
    if isinstance(obj, dict):
        if _entry_matches_cid(obj, recipient):
            return _is_entry_archived_or_retired(obj)
        # Check dict keyed directly by conversation ID (e.g. registry["<cid>"] = {...})
        direct = obj.get(recipient)
        if isinstance(direct, dict):
            return _is_entry_archived_or_retired(direct)
        for key in ("conversations", "shifts", "entries", "nodes", "cards"):
            nested = obj.get(key)
            if nested is not None:
                found = _check_json_obj_for_recipient(nested, recipient)
                if found is not None:
                    return found
        return None
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict) and _entry_matches_cid(item, recipient):
                return _is_entry_archived_or_retired(item)
        return None
    return None


def _candidate_ops_dirs(ctx: GuardContext) -> list[Path]:
    dirs: list[Path] = []
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        dirs.append(Path(env_ops))
    if ctx.ws_root is not None:
        dirs.append(Path(ctx.ws_root) / ".ops")
    cwd_val = ctx.payload.get("cwd") if isinstance(ctx.payload, dict) else None
    if isinstance(cwd_val, str) and cwd_val.strip():
        cand = Path(cwd_val.strip()) / ".ops"
        if cand not in dirs:
            dirs.append(cand)
    return dirs


def _is_recipient_archived_or_retired(ctx: GuardContext, recipient: str) -> bool:
    """Inspect shift cards / bus registries under `.ops/` for archived/retired recipient state."""
    if not recipient:
        return False
    seen_files: set[Path] = set()
    for ops_dir in _candidate_ops_dirs(ctx):
        if not ops_dir.is_dir():
            continue
        direct_candidates = (
            ops_dir / "org_bus" / "registry.json",
            ops_dir / "org_bus" / "directory.json",
            ops_dir / "org_bus" / "shifts" / f"{recipient}.json",
            ops_dir / "org_bus" / "conversations" / f"{recipient}.json",
            ops_dir / "shifts" / f"{recipient}.json",
            ops_dir / "registry.json",
        )
        for path in direct_candidates:
            if path in seen_files or not path.is_file():
                continue
            seen_files.add(path)
            data = _load_json_safe(path)
            if data is None:
                continue
            res = _check_json_obj_for_recipient(data, recipient)
            if res is True:
                return True
            if res is False:
                return False
        # Scan shift card directories for files named by slot rather than cid.
        for scan_dir in (ops_dir / "org_bus" / "shifts", ops_dir / "shifts"):
            if not scan_dir.is_dir():
                continue
            for path in scan_dir.glob("*.json"):
                if path in seen_files or not path.is_file():
                    continue
                seen_files.add(path)
                data = _load_json_safe(path)
                if data is None:
                    continue
                res = _check_json_obj_for_recipient(data, recipient)
                if res is True:
                    return True
                if res is False:
                    return False
    return False


@register_guard(priority=15, phases=("PreToolUse",))
def check_send_message_archived(ctx: GuardContext) -> dict[str, Any] | None:
    if str(ctx.tool_name or "").strip().lower() != "send_message":
        return None
    recipient = _get_recipient_cid(ctx.args)
    if not recipient:
        return None
    if _is_recipient_archived_or_retired(ctx, recipient):
        return _deny_response(_SEND_MESSAGE_ARCHIVED_REASON, ctx.harness)
    return None
