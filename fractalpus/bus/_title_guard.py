"""Sidebar conversation title sanitization and formatting guard."""
from __future__ import annotations

import os
import pathlib
import re
from typing import Any

_HEADING_RE = re.compile(r"^#{1,6}\s+")
_RAW_MARKDOWN_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|>\s+)")
_WHITESPACE_RE = re.compile(r"\s+")
_LEADING_TAGS_RE = re.compile(r"^((?:\[L[0-3]\](?:\[[^\]]+\])?\s*)+)", re.IGNORECASE)
_DUP_PREFIX_RE = re.compile(
    r"^(\[L[0-3]\](?:\[[^\]]+\])?)\s+\1(?=\s|$)",
    re.IGNORECASE,
)
_SLOT_PREFIX_LEAK_RE = re.compile(
    r"^(?:slot=[a-z0-9_-]+|(?:v\d+_)?l[0-3]_[a-z0-9_]+)\s*(?::|\u2014|\u2013|\||-)\s+(.+)$",
    re.IGNORECASE,
)
_RAW_SLOT_SLUG_RE = re.compile(r"^(?:v\d+_)?l[0-3]_[a-z0-9_]+$")
_ACRONYM_TOKEN_RE = re.compile(r"^(?:ux|ui|cli|api|pr|ci|gh|l[0-3])(?:\d+)?$", re.IGNORECASE)


def _collapse_duplicate_prefixes(text: str) -> str:
    """Collapse repeated leading [L#] or [L#][role] prefixes."""
    out = text
    while True:
        updated = _DUP_PREFIX_RE.sub(r"\1", out)
        if updated == out:
            break
        out = updated
    return out


def _humanize_slot_slug(slug: str) -> str:
    """Convert an internal slot slug like v570_l1_ux_onboarding_5573 into a readable title."""
    core = re.sub(r"^v\d+_", "", slug)
    core = re.sub(r"^l[0-3]_", "", core)
    issue_num = ""
    m_issue = re.search(r"_(\d{3,5})$", core)
    if m_issue:
        issue_num = m_issue.group(1)
        core = core[: m_issue.start()]
    words: list[str] = []
    for tok in core.split("_"):
        if not tok:
            continue
        if _ACRONYM_TOKEN_RE.match(tok):
            words.append(tok.upper())
        else:
            words.append(tok.capitalize())
    human = " ".join(words).strip()
    if issue_num:
        return f"{human} (#{issue_num})" if human else f"(#{issue_num})"
    return human or slug


def _clean_slot_noise(text: str) -> str:
    """Collapse duplicate [L#] prefixes and strip or humanize leaked internal slot slugs."""
    if not text:
        return text
    out = _collapse_duplicate_prefixes(text)
    prefix = ""
    body = out
    m_tags = _LEADING_TAGS_RE.match(out)
    if m_tags:
        prefix = m_tags.group(1).strip()
        body = out[m_tags.end() :].strip()

    if body:
        m_leak = _SLOT_PREFIX_LEAK_RE.match(body)
        if m_leak:
            body = m_leak.group(1).strip()
        elif _RAW_SLOT_SLUG_RE.match(body):
            body = _humanize_slot_slug(body)

    if prefix and body:
        return f"{prefix} {body}"
    return prefix or body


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
    event_detail: dict[str, Any] = {"action": action, **(detail or {})}
    if not effective and not crash:
        event_detail["outcome"] = "noop"
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=event_detail,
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

    cleaned = _clean_slot_noise(cleaned)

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
