"""Deprecated no-op shim for `wire_lexicon_guard` (strict mode retained for contract parity)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_SEND_TOOLS = frozenset({"send_message", "fractalpus__send_message", "org_bus__send_message"})
_FWP_PREFIXES = ("!FWP1@", "!FWP1T@", "!FWP3|")
_MSG_KEYS = ("Message", "message", "content", "text", "body")


def _extract_tool_and_text(payload: dict[str, Any]) -> tuple[str, str]:
    tc = payload.get("toolCall")
    if isinstance(tc, dict):
        name, args = str(tc.get("name") or ""), tc.get("args")
    elif "tool_name" in payload or "tool_input" in payload:
        name, args = str(payload.get("tool_name") or ""), payload.get("tool_input")
    else:
        name, args = str(payload.get("tool") or ""), payload.get("input")
    if not isinstance(args, dict):
        return name.strip().lower(), ""
    for key in _MSG_KEYS:
        val = args.get(key)
        if isinstance(val, str):
            return name.strip().lower(), val.strip()
    return name.strip().lower(), ""


def evaluate_hook_payload(
    payload: dict[str, Any],
    *,
    mode: str | None = None,
    audit_path: Path | None = None,
) -> dict[str, Any]:
    """Allow immediately in default/audit/0 modes; deny non-FWP send_message in strict mode."""
    eff = str(os.environ.get("FRACTALPUS_WIRE_ENFORCE", "audit") if mode is None else mode).strip().lower()
    if eff != "strict":
        return {"decision": "allow", "exit_code": 0, "mode": eff or "audit", "reason": "deprecated no-op shim"}
    tool_name, text = _extract_tool_and_text(payload)
    if tool_name in _SEND_TOOLS and not text.startswith(_FWP_PREFIXES):
        return {"decision": "deny", "exit_code": 0, "mode": "strict", "reason": "Non-FWP send_message denied in strict mode."}
    return {"decision": "allow", "exit_code": 0, "mode": "strict", "reason": "ok"}


def main() -> int:
    eff = os.environ.get("FRACTALPUS_WIRE_ENFORCE", "audit").strip().lower()
    if eff != "strict":
        return 0
    try:
        payload = json.loads(sys.stdin.read())
    except Exception as exc:
        sys.stdout.write(json.dumps({"decision": "deny", "reason": f"Malformed hook payload JSON in strict mode: {exc}"}) + "\n")
        return 0
    if not isinstance(payload, dict):
        sys.stdout.write(json.dumps({"decision": "deny", "reason": "Hook payload must be a JSON object in strict mode."}) + "\n")
        return 0
    res = evaluate_hook_payload(payload, mode="strict")
    if res["decision"] == "deny":
        sys.stdout.write(json.dumps({"decision": "deny", "reason": res["reason"]}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
