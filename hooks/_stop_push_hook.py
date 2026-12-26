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
        redact_secret_text,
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
    redact_secret_text = _env_mod.redact_secret_text
    resolve_ops_dir = _env_mod.resolve_ops_dir

__all__ = ["handle_event", "handle_post_tool_or_stop", "main"]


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
        raw_ops_dir: Any = ops_dir
        if raw_ops_dir is None:
            if isinstance(event, dict) and event.get("ops_dir") is not None:
                raw_ops_dir = event.get("ops_dir")
            elif isinstance(ev.raw, dict) and ev.raw.get("ops_dir") is not None:
                raw_ops_dir = ev.raw.get("ops_dir")
        if isinstance(raw_ops_dir, Path):
            resolved_ops_dir = raw_ops_dir
        elif raw_ops_dir is not None and str(raw_ops_dir).strip():
            resolved_ops_dir = Path(str(raw_ops_dir).strip())
        else:
            resolved_ops_dir = resolve_ops_dir(ev.cwd or None)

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
        redacted = redact_secret_text(str(exc)).replace("\r", " ").replace("\n", " ")
        return {
            "ok": False,
            "triggered": False,
            "error": redacted,
            "actions": [],
        }


handle_post_tool_or_stop = handle_event


def _log_stderr(exc: BaseException) -> None:
    try:
        redacted = redact_secret_text(str(exc)).replace("\r", " ").replace("\n", " ")
        sys.stderr.write(f"[stop_push_hook] {type(exc).__name__}: {redacted}\n")
        sys.stderr.flush()
    except Exception:
        pass


def main() -> int:
    """Read a hook event from stdin, run auto-push fail-open, and emit an allow response."""
    harness: Any = "generic"
    event_type: Any = "PostToolUse"
    try:
        raw = read_stdin_json(default={})
        ev = parse_hook_event(raw)
        harness = ev.harness
        event_type = ev.event_type
        handle_event(ev)
    except Exception as exc:
        _log_stderr(exc)
    try:
        response = format_hook_response(
            decision="allow",
            harness=harness,
            event_type=event_type,
        )
        emit_response(response)
    except Exception as exc:
        _log_stderr(exc)
        try:
            sys.stdout.write('{"decision": "allow"}\n')
            sys.stdout.flush()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
