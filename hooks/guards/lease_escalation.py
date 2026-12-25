"""Active ops-lease teardown authorization and denial escalation helpers."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import GuardContext, register_guard
from ._context import _extract_caller_id, _load_script_module
from ._responses import _allow_response, _deny_response
from ._shell import _normalize_line_continuations, _split_segments
from ._state import _atomic_write_json


_SAFE_TEARDOWN_SEGMENT_RE = re.compile(
    r"^\s*(?:vastai\s+(?:stop|show)\b|scp\b)",
    re.IGNORECASE,
)


_SAFE_TEARDOWN_FORBIDDEN_RE = re.compile(r"(?:>>?|\$\(|`)")


def _is_safe_teardown_cmd(cmd_text: str) -> bool:
    """Return True iff every non-empty shell segment is an authorized safe-teardown command.

    Allowed safe-teardown commands: ``vastai stop ...``, ``vastai show ...``, ``scp ...``.
    Rejects chained destructive/non-teardown commands, redirections, and command substitutions.
    """
    if not cmd_text or not cmd_text.strip():
        return False
    if _SAFE_TEARDOWN_FORBIDDEN_RE.search(cmd_text):
        return False
    segments = [seg.strip() for seg in _split_segments(cmd_text) if seg.strip()]
    if not segments:
        return False
    return all(_SAFE_TEARDOWN_SEGMENT_RE.match(seg) for seg in segments)


def _find_active_ops_leases(ws_root: Path | None) -> tuple[list[dict[str, Any]], str]:
    """Return ``(active_leases, error_msg)`` under ``<ws_root>/.ops/leases/*.json``."""
    if ws_root is None:
        return [], ""
    try:
        if not (ws_root / ".ops" / "leases").is_dir():
            return [], ""
    except OSError:
        return [], ""
    try:
        ops_lease = _load_script_module("ops_lease")
        return list(ops_lease.find_active_leases(ws_root)), ""
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"


def _lease_entitled_for_teardown(
    lease: dict[str, Any],
    *,
    caller_cid: str,
    cmd_text: str,
) -> bool:
    """Require explicit shell lease entitlement and owner/target matching for teardown."""
    if lease.get("lease_shell") is not True:
        return False
    owner_cid = str(lease.get("owner_cid") or "").strip()
    if owner_cid and caller_cid and owner_cid != caller_cid:
        # Allow if target_box explicitly matches the command target.
        target_box = str(lease.get("target_box") or "").strip()
        target_id = target_box.rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        if not target_id or target_id.lower() == "local" or target_id not in cmd_text:
            return False
    return True


def _record_lease_escalation(
    ws_root: Path | None,
    payload: dict[str, Any],
    *,
    level: str,
    reason: str,
    active_leases: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Append a structured parent auto-escalation event; returns ``(event, error_msg)``."""
    if ws_root is None or not active_leases:
        return None, ""
    cid = _extract_caller_id(payload)
    event: dict[str, Any] = {
        "event": "lease_hard_block_escalation",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "conversation_id": cid,
        "level": level,
        "reason": reason,
        "active_lease_ids": [str(item.get("lease_id") or "") for item in active_leases],
        "target_boxes": [str(item.get("target_box") or "") for item in active_leases],
        "owner_cids": [str(item.get("owner_cid") or "") for item in active_leases],
    }
    esc_path = ws_root / ".ops" / "leases" / "escalations.jsonl"
    try:
        esc_path.parent.mkdir(parents=True, exist_ok=True)
        with esc_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return event, ""


def _deny_with_lease_escalation(
    reason: str,
    harness: str,
    *,
    ws_root: Path | None,
    payload: dict[str, Any],
    level: str,
    active_leases: list[dict[str, Any]],
    lease_error: str = "",
) -> dict[str, Any]:
    """Return a deny response, truthfully reporting lease discovery or escalation status."""
    if lease_error:
        reason = f"{reason}\n[LEASE DISCOVERY ERROR] Failed to inspect active leases: {lease_error}"
    if active_leases:
        event, esc_err = _record_lease_escalation(
            ws_root,
            payload,
            level=level,
            reason=reason,
            active_leases=active_leases,
        )
        ids = ", ".join(str(item.get("lease_id") or "?") for item in active_leases)
        if event is not None:
            reason = (
                f"{reason}\n[LEASE AUTO-ESCALATION] Active lease(s) detected ({ids}); "
                "parent escalation recorded in .ops/leases/escalations.jsonl."
            )
        else:
            reason = (
                f"{reason}\n[LEASE AUTO-ESCALATION FAILED] Active lease(s) detected ({ids}); "
                f"failed to persist escalation to .ops/leases/escalations.jsonl: {esc_err}"
            )
    return _deny_response(reason, harness)


@register_guard(priority=20, phases=("PreToolUse",))
def check_ops_lease_teardown(ctx: GuardContext) -> dict[str, Any] | None:
    ctx.active_leases, ctx.lease_error = _find_active_ops_leases(ctx.ws_root)
    ctx.caller_cid = _extract_caller_id(ctx.payload)
    if ctx.is_cmd and ctx.active_leases and _is_safe_teardown_cmd(ctx.cmd_text):
        fresh_leases, fresh_err = _find_active_ops_leases(ctx.ws_root)
        ctx.active_leases, ctx.lease_error = fresh_leases, fresh_err
        if not fresh_err and any(
            _lease_entitled_for_teardown(lease, caller_cid=ctx.caller_cid, cmd_text=ctx.cmd_text)
            for lease in fresh_leases
        ):
            return _allow_response(ctx.harness)
    return None
