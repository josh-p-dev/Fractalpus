"""Fail-open Stop / PostToolUse hook helper for Fractalpus comms auto-push.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

try:
    from hooks._hook_envelope import (
        HookEvent,
        emit_response,
        format_hook_response,
        parse_hook_event,
        read_stdin_json,
        resolve_ops_dir,
    )
except ImportError:
    _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
    if _env_spec is None or _env_spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
    _env_mod = importlib.util.module_from_spec(_env_spec)
    sys.modules.setdefault("hooks._hook_envelope", _env_mod)
    _env_spec.loader.exec_module(_env_mod)
    HookEvent = _env_mod.HookEvent
    emit_response = _env_mod.emit_response
    format_hook_response = _env_mod.format_hook_response
    parse_hook_event = _env_mod.parse_hook_event
    read_stdin_json = _env_mod.read_stdin_json
    resolve_ops_dir = _env_mod.resolve_ops_dir

__all__ = ["handle_event", "main"]


def handle_event(
    event: HookEvent | dict[str, Any],
    *,
    ops_dir: str | Path | None = None,
    transport: Any = None,
    push_heartbeat_alert_on_stop: bool = False,
) -> dict[str, Any]:
    """Dispatch a normalized hook event to `fractalpus.comms.auto_push`, strictly fail-open."""
    try:
        ev = event if isinstance(event, HookEvent) else parse_hook_event(event)
        resolved_ops_dir = (
            Path(ops_dir)
            if ops_dir is not None
            else resolve_ops_dir(ev.cwd or None)
        )
        from fractalpus.comms.auto_push import handle_auto_push_event

        result = handle_auto_push_event(
            ev,
            ops_dir=resolved_ops_dir,
            transport=transport,
            push_heartbeat_alert_on_stop=push_heartbeat_alert_on_stop,
        )
        if isinstance(result, dict):
            return result
        return {"ok": True, "triggered": bool(result), "actions": []}
    except Exception as exc:
        return {
            "ok": False,
            "triggered": False,
            "error": str(exc),
            "actions": [],
        }


def main() -> int:
    """Read a hook event from stdin, run auto-push fail-open, and emit an allow response."""
    raw = read_stdin_json(default={})
    ev = parse_hook_event(raw)
    handle_event(ev)
    response = format_hook_response(
        decision="allow",
        harness=ev.harness,
        event_type=ev.event_type,
    )
    emit_response(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
