"""Sidebar conversation title sanitization and formatting guard."""
from __future__ import annotations

import re

_HEADING_RE = re.compile(r"^#{1,6}\s+")
_RAW_MARKDOWN_RE = re.compile(r"^(?:#{1,6}\s+|[-*+]\s+|>\s+)")
_WHITESPACE_RE = re.compile(r"\s+")


def is_raw_markdown_title(title: str) -> bool:
    """Return True if title is empty/whitespace or starts with markdown heading/bullet/blockquote markers."""
    stripped = str(title or "").strip()
    if not stripped:
        return True
    return bool(_RAW_MARKDOWN_RE.match(stripped))


def sanitize_conversation_title(title: str, *, allow_empty: bool = False) -> str:
    """Normalize whitespace and strip leading markdown headings and surrounding backticks/bold markers."""
    cleaned = _WHITESPACE_RE.sub(" ", str(title or "")).strip()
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

    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("Conversation title must not be empty")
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
    if reject_raw_markdown and is_raw_markdown_title(title):
        raise ValueError(f"Raw markdown or empty conversation title is not allowed: {title!r}")

    cleaned = sanitize_conversation_title(title, allow_empty=allow_empty)
    if not cleaned:
        return ""

    if not prepend_level or cleaned.startswith("[L"):
        return cleaned

    norm_level = str(level or "").strip().upper()
    norm_role = str(role or "").strip().lower()

    if norm_level and norm_role:
        return f"[{norm_level}][{norm_role}] {cleaned}"
    if norm_level:
        return f"[{norm_level}] {cleaned}"
    return cleaned


__all__ = [
    "format_sidebar_title",
    "is_raw_markdown_title",
    "sanitize_conversation_title",
]
