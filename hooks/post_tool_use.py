"""Antigravity PostToolUse hook for synchronous DONE.json wake-up notifications.

Reads the PostToolUse JSON payload from stdin (fail-open: always exits 0 on
malformed payloads, non-matching tools, missing files, or notifier errors).

When a file-edit tool (`write_file`, `edit_file`, `write_to_file`,
`replace_file_content`, `multi_replace_file_content`) targets a file whose
basename is `DONE.json` (case-insensitive), this hook:
  1. Loads `DONE.json` from disk.
  2. Resolves `parent_conversation_id` from `DONE.json` (or sibling `pcp_card.json`).
  3. Synchronously calls `org_bus.send_conversation_message()` with a `[DONE]` payload.

Also exposes a clean optional dispatch point (`_dispatch_optional_tool_output_filter`)
so `hooks/tool_output_spooled_filter.py` (K2) can plug in without merge conflicts.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Callable

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

_EDIT_TOOL_NAMES: frozenset[str] = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
})

_PATH_ARG_KEYS: tuple[str, ...] = (
    "Path",
    "TargetFile",
    "path",
    "file_path",
    "target_file",
    "filePath",
)


def _extract_tool_name(payload: dict[str, Any]) -> str:
    raw = payload.get("tool_name") or payload.get("tool") or ""
    return str(raw).strip()


def _extract_tool_input(payload: dict[str, Any]) -> dict[str, Any]:
    for key in ("tool_input", "input", "parameters", "args"):
        val = payload.get(key)
        if isinstance(val, dict):
            return val
    return {}


def _extract_target_path(tool_input: dict[str, Any]) -> str:
    for key in _PATH_ARG_KEYS:
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def resolve_parent_conversation_id(done_path: Path, done_data: dict[str, Any]) -> str:
    """Resolve `parent_conversation_id` from DONE.json or sibling pcp_card.json."""
    for key in ("parent_conversation_id", "parent_cid"):
        val = str(done_data.get(key) or "").strip()
        if val:
            return val

    card_path = done_path.parent / "pcp_card.json"
    if card_path.is_file():
        card_data = _read_json_file(card_path)
        if card_data:
            for key in ("parent_conversation_id", "parent_cid"):
                val = str(card_data.get(key) or "").strip()
                if val:
                    return val

    return ""


def build_done_message(done_path: Path, done_data: dict[str, Any]) -> str:
    """Format a compact `[DONE]` wake-up notification for the parent conversation."""
    slot = str(done_data.get("slot") or "").strip() or done_path.parent.name
    cid = str(done_data.get("conversation_id") or "").strip() or "unknown"
    level = str(done_data.get("level") or "").strip() or "unknown"
    role = str(done_data.get("role") or "").strip() or "unknown"
    status = str(done_data.get("status") or "").strip() or "completed"
    deliverable = str(done_data.get("deliverable_path") or "").strip()
    parts = [
        f"[DONE] slot={slot} level={level} role={role} status={status}",
        f"conversation_id={cid}",
        f"done_path={done_path}",
    ]
    if deliverable:
        parts.append(f"deliverable_path={deliverable}")
    return " | ".join(parts)


def _default_notify(parent_cid: str, message: str) -> dict[str, Any]:
    import org_bus  # noqa: PLC0415

    return org_bus.send_conversation_message(parent_cid, message)


def _dispatch_optional_tool_output_filter(payload: dict[str, Any]) -> None:
    """Optional K2 dispatch hook for `hooks/tool_output_spooled_filter.py`.

    No-op unless the module is present and exposes `handle_post_tool_use(payload)`.
    """
    filter_path = Path(__file__).resolve().parent / "tool_output_spooled_filter.py"
    if not filter_path.is_file():
        return
    try:
        hooks_dir = str(filter_path.parent)
        if hooks_dir not in sys.path:
            sys.path.insert(0, hooks_dir)
        import tool_output_spooled_filter  # type: ignore[import-not-found]  # noqa: PLC0415

        handler = getattr(tool_output_spooled_filter, "handle_post_tool_use", None)
        if callable(handler):
            handler(payload)
    except Exception as exc:  # noqa: BLE001
        print(f"[post_tool_use] optional tool_output_spooled_filter error: {exc}", file=sys.stderr)


def handle_post_tool_use(
    payload: dict[str, Any],
    *,
    notify_fn: Callable[[str, str], Any] | None = None,
) -> bool:
    """Process a parsed PostToolUse payload.

    Returns True if a `[DONE]` notification was dispatched, False otherwise.
    """
    if not isinstance(payload, dict):
        return False

    tool_name = _extract_tool_name(payload)
    if tool_name.lower() in _EDIT_TOOL_NAMES:
        tool_input = _extract_tool_input(payload)
        target_str = _extract_target_path(tool_input)
        if target_str:
            target_path = Path(target_str)
            if target_path.name.lower() == "done.json" and target_path.is_file():
                done_data = _read_json_file(target_path)
                if done_data is not None:
                    parent_cid = resolve_parent_conversation_id(target_path, done_data)
                    if parent_cid:
                        message = build_done_message(target_path, done_data)
                        sender = notify_fn or _default_notify
                        try:
                            sender(parent_cid, message)
                            return True
                        except Exception as exc:  # noqa: BLE001
                            print(
                                f"[post_tool_use] failed to notify parent {parent_cid}: {exc}",
                                file=sys.stderr,
                            )
                            return False

    _dispatch_optional_tool_output_filter(payload)
    return False


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        handle_post_tool_use(payload)
    except Exception:  # noqa: BLE001
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
