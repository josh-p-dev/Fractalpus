"""Layer 1 cell: wiring/CLI-only exemption tag parsing and active hook JSON discovery."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from .policy_constants_cell import (
    _CLI_ONLY_TAG_RE,
    _EXEMPT_FIELDS_RE,
    _EXEMPT_TAG_RE,
    _HOOK_PY_PATH_RE,
    _norm_path,
)


def parse_wiring_exemption(source: str, today: date) -> dict[str, Any] | None:
    """Parse ``# wiring-exempt: reason=<...> expiry=YYYY-MM-DD`` comment."""
    for lineno, line in enumerate(source.splitlines(), start=1):
        tag = _EXEMPT_TAG_RE.search(line)
        if not tag:
            continue
        body = tag.group(1).strip()
        match = _EXEMPT_FIELDS_RE.search(body)
        if not match:
            return {"status": "malformed", "line": lineno, "raw": body}
        reason = (match.group("reason") or match.group("reason2") or "").strip().strip('"').strip("'")
        expiry_str = (match.group("expiry") or match.group("expiry2") or "").strip()
        if not reason or reason in {"<...>", "TODO", "TBD"}:
            return {"status": "malformed", "line": lineno, "raw": body}
        try:
            expiry_date = date.fromisoformat(expiry_str)
        except ValueError:
            return {"status": "malformed", "line": lineno, "raw": body}
        if today > expiry_date:
            return {
                "status": "expired",
                "line": lineno,
                "reason": reason,
                "expiry": expiry_str,
                "today": today.isoformat(),
            }
        return {
            "status": "valid",
            "line": lineno,
            "reason": reason,
            "expiry": expiry_str,
        }
    return None


def parse_cli_only_exemption(source: str, today: date) -> dict[str, Any] | None:
    """Parse ``# cli-only-intentional: reason=<...> expiry=YYYY-MM-DD`` comment."""
    for lineno, line in enumerate(source.splitlines(), start=1):
        tag = _CLI_ONLY_TAG_RE.search(line)
        if not tag:
            continue
        body = tag.group(1).strip()
        match = _EXEMPT_FIELDS_RE.search(body)
        if not match:
            return {"status": "malformed", "line": lineno, "raw": body}
        reason = (match.group("reason") or match.group("reason2") or "").strip().strip('"').strip("'")
        expiry_str = (match.group("expiry") or match.group("expiry2") or "").strip()
        if not reason or reason in {"<...>", "TODO", "TBD"}:
            return {"status": "malformed", "line": lineno, "raw": body}
        try:
            expiry_date = date.fromisoformat(expiry_str)
        except ValueError:
            return {"status": "malformed", "line": lineno, "raw": body}
        if today > expiry_date:
            return {
                "status": "expired",
                "line": lineno,
                "reason": reason,
                "expiry": expiry_str,
                "today": today.isoformat(),
            }
        return {
            "status": "valid",
            "line": lineno,
            "reason": reason,
            "expiry": expiry_str,
        }
    return None


def parse_active_hooks_from_json(repo_root: Path) -> set[str]:
    """Dynamically parse active ``hooks/*.py`` entrypoints from ``hooks.json``."""
    hooks_json = repo_root / "hooks.json"
    if not hooks_json.is_file():
        return set()
    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()

    active: set[str] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("enabled") is False:
                return
            cmd = node.get("command")
            if isinstance(cmd, str):
                for m in _HOOK_PY_PATH_RE.finditer(cmd.replace("\\", "/")):
                    active.add(_norm_path(m.group(1)))
            for val in node.values():
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    if isinstance(data, dict):
        for group in data.values():
            _walk(group)
    return active
