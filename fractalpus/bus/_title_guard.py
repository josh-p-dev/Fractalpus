"""Sidebar conversation title sanitization and formatting guard."""
from __future__ import annotations

import os
import pathlib
import re
from typing import Any

_HEADING_RE = re.compile(r"^#{1,6}\s+")
_RAW_MARKDOWN_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|>\s+)")
_WHITESPACE_RE = re.compile(r"\s+")


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash: bool = False,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.title_guard"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crash else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def is_raw_markdown_title(title: str) -> bool:
    """Return True if title is empty/whitespace or starts with markdown heading/bullet/blockquote markers."""
    stripped = str(title or "").strip()
    if not stripped:
        return True
    return bool(_RAW_MARKDOWN_RE.match(stripped))


def sanitize_conversation_title(title: str, *, allow_empty: bool = False) -> str:
    """Normalize whitespace and strip leading markdown headings and surrounding backticks/bold markers."""
    raw_input = str(title or "")
    cleaned = _WHITESPACE_RE.sub(" ", raw_input).strip()
    cleaned = _HEADING_RE.sub("", cleaned).strip()

    # Strip surrounding markdown bold (**...**) and backticks (`...`) repeatedly if nested
    changed = True
    while changed and cleaned:
        changed = False
        if len(cleaned) >= 4 and cleaned.startswith("**") and cleaned.endswith("**"):
            cleaned = cleaned[2:-2].strip()
            changed = True
        elif len(cleaned) >= 2 and cleaned.startswith("`") and cleaned.endswith("`"):
            cleaned = cleaned[1:-1].strip()
            changed = True

    if not cleaned and not allow_empty:
        _emit_bus_decision_effect(
            action="sanitize_conversation_title",
            consumer_id="fractalpus.bus.conversation_title_consumer",
            activation_mechanism="fractalpus.bus._title_guard:sanitize_conversation_title",
            before=raw_input,
            after="rejected:empty",
            receipt_id="title:sanitize:empty",
            effective=False,
            crash=True,
        )
        raise ValueError("Conversation title must not be empty")
    _emit_bus_decision_effect(
        action="sanitize_conversation_title",
        consumer_id="fractalpus.bus.conversation_title_consumer",
        activation_mechanism="fractalpus.bus._title_guard:sanitize_conversation_title",
        before=raw_input,
        after=cleaned,
        receipt_id=f"title:sanitize:{len(cleaned)}",
        effective=(cleaned != raw_input),
    )
    return cleaned


def format_sidebar_title(
    title: str,
    *,
    level: str = "",
    role: str = "",
    slot: str = "",
    allow_empty: bool = False,
    reject_raw_markdown: bool = False,
    prepend_level: bool = True,
) -> str:
    """Format a sidebar conversation title with optional [LEVEL][role] prefix."""
    del slot  # reserved for callers passing slot context
    raw_input = str(title or "")
    if reject_raw_markdown and is_raw_markdown_title(title):
        _emit_bus_decision_effect(
            action="format_sidebar_title",
            consumer_id="fractalpus.bus.sidebar_title_consumer",
            activation_mechanism="fractalpus.bus._title_guard:format_sidebar_title",
            before=raw_input,
            after="rejected:raw_markdown",
            receipt_id="title:format:rejected",
            effective=False,
            crash=True,
        )
        raise ValueError(f"Raw markdown or empty conversation title is not allowed: {title!r}")

    cleaned = sanitize_conversation_title(title, allow_empty=allow_empty)
    norm_level = str(level or "").strip().upper()
    norm_role = str(role or "").strip().lower()

    if not cleaned:
        formatted = ""
    elif not prepend_level or cleaned.startswith("[L"):
        formatted = cleaned
    elif norm_level and norm_role:
        formatted = f"[{norm_level}][{norm_role}] {cleaned}"
    elif norm_level:
        formatted = f"[{norm_level}] {cleaned}"
    else:
        formatted = cleaned

    _emit_bus_decision_effect(
        action="format_sidebar_title",
        consumer_id="fractalpus.bus.sidebar_title_consumer",
        activation_mechanism="fractalpus.bus._title_guard:format_sidebar_title",
        before=raw_input,
        after=formatted,
        receipt_id=f"title:format:{norm_level or 'none'}:{len(formatted)}",
        effective=(formatted != raw_input),
    )
    return formatted


__all__ = [
    "format_sidebar_title",
    "is_raw_markdown_title",
    "sanitize_conversation_title",
]
