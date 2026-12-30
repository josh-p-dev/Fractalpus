"""Fast-path S0 PreInvocation reflex cell for SmartScripts.

Provides:
- Drop-in discovery metadata (CELL_NAME, CELL_PRIORITY, handle_pre_invocation)
- Zero-cost, <10ms autonomic SmartScript composition suggestions
- Atomic draining of pending SmartScript pre-invocation notices
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

CELL_NAME = "smartscript_reflex"
CELL_PRIORITY = 50

__all__ = [
    "CELL_NAME",
    "CELL_PRIORITY",
    "drain_pending_notices",
    "handle_pre_invocation",
]

_PROMPT_KEYS: tuple[str, ...] = (
    "prompt",
    "userPrompt",
    "user_prompt",
    "message",
    "query",
    "input",
)

_REPO_ROOT_KEYS: tuple[str, ...] = (
    "repo_root",
    "cwd",
    "workspace",
    "workspaceRoot",
)

_NOTICE_REL_PATH = Path(".ops") / "smartscripts" / "pending_pre_invocation_notices.json"


def _extract_text_from_content(content: Any) -> str:
    """Extract plain text from a message content string or block list."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                text = item.strip()
                if text:
                    parts.append(text)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if isinstance(text, str) and text.strip():
                    parts.append(text.strip())
        return "\n".join(parts).strip()
    return ""


def _extract_prompt(payload: dict[str, Any]) -> str:
    """Extract the user prompt from common PreInvocation payload fields."""
    for key in _PROMPT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    messages = payload.get("messages")
    if isinstance(messages, list):
        for entry in reversed(messages):
            if not isinstance(entry, dict):
                continue
            if entry.get("role") != "user":
                continue
            text = _extract_text_from_content(entry.get("content"))
            if text:
                return text

    return ""


def _resolve_repo_root(payload: dict[str, Any]) -> Path:
    """Resolve repo_root from payload fields, falling back to Path.cwd()."""
    for key in _REPO_ROOT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return Path(value.strip())
        if isinstance(value, Path):
            return value
    return Path.cwd()


def _format_notice(entry: Any) -> str:
    """Normalize a single notice entry (str or dict) to a concise string."""
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        for key in ("message", "text", "summary"):
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def drain_pending_notices(repo_root: Path) -> list[str]:
    """Atomically drain pending SmartScript notices for *repo_root*.

    Reads and removes ``<repo_root>/.ops/smartscripts/pending_pre_invocation_notices.json``
    using an atomic rename-then-read-then-unlink so notices are never re-emitted.
    Fail-open on missing file, corrupted JSON, or OSError.
    """
    try:
        root = Path(repo_root)
        notice_path = root / _NOTICE_REL_PATH
        if not notice_path.exists():
            return []

        draining_path = notice_path.with_name(
            f".{notice_path.name}.draining.{os.getpid()}.{uuid.uuid4().hex}"
        )
        try:
            os.replace(notice_path, draining_path)
        except OSError:
            return []

        try:
            raw_text = draining_path.read_text(encoding="utf-8")
        finally:
            try:
                draining_path.unlink(missing_ok=True)
            except OSError:
                pass

        try:
            data = json.loads(raw_text)
        except (ValueError, TypeError):
            return []

        if isinstance(data, dict):
            raw_items = data.get("notices")
            if not isinstance(raw_items, list):
                return []
        elif isinstance(data, list):
            raw_items = data
        else:
            return []

        notices: list[str] = []
        for item in raw_items:
            text = _format_notice(item)
            if text:
                notices.append(text)
        return notices
    except Exception:  # noqa: BLE001
        return []


def _format_suggestion_step(suggestion: dict[str, Any]) -> str:
    """Format a composition suggestion dict into a concise actionable step."""
    summary = str(suggestion.get("summary") or "").strip()
    command = str(suggestion.get("command") or "").strip()
    if summary and command:
        return f"{summary} | Run: `{command}`"
    if summary:
        return summary
    if command:
        return f"Suggested SmartScript: `{command}`"
    pack_ids = suggestion.get("pack_ids")
    if isinstance(pack_ids, list) and pack_ids:
        chain = " -> ".join(str(p).strip() for p in pack_ids if str(p).strip())
        if chain:
            return f"Suggested SmartScript chain: {chain}"
    return ""


def handle_pre_invocation(payload: dict[str, Any]) -> dict[str, Any]:
    """Handle a PreInvocation hook event on the S0 fast path (fail-open)."""
    try:
        if not isinstance(payload, dict):
            return {}

        repo_root = _resolve_repo_root(payload)
        prompt = _extract_prompt(payload)

        inject_steps: list[str] = []

        if prompt:
            try:
                from fractalpus.smartscripts.autonomic_compose_hook import (
                    suggest_composition,
                )

                suggestion = suggest_composition(prompt, repo_root=repo_root)
                if isinstance(suggestion, dict) and suggestion:
                    step = _format_suggestion_step(suggestion)
                    if step:
                        inject_steps.append(step)
            except Exception:  # noqa: BLE001, S110
                pass

        notices = drain_pending_notices(repo_root)
        inject_steps.extend(notices)

        if not inject_steps:
            return {}

        return {
            "injectSteps": inject_steps,
            "additionalContext": "\n".join(inject_steps),
        }
    except Exception:  # noqa: BLE001
        return {}
