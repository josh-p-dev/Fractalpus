"""Canonical Antigravity auto-invocable slash-command formatting & parsing (SSOT).

Antigravity auto-invokes slash commands when formatted as markdown links with a
semicolon separator and no leading slash inside the brackets or target::

    [<cmd>](slashCommand;<cmd>)

Examples::

    [fractalpus](slashCommand;fractalpus)
    [goal](slashCommand;goal)
    [swarm](slashCommand;swarm)
    [recover-intent](slashCommand;recover-intent)

All emitters MUST produce this canonical format, while all parsers MUST remain
100% backward-compatible with legacy ``/<cmd>`` inputs.
"""
from __future__ import annotations

import re
from collections.abc import Iterable

_CMD_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_NATIVE_LINK_FULL_RE = re.compile(
    r"^\[(?P<label>[A-Za-z0-9][A-Za-z0-9_-]*)\]\(slashCommand;(?P<target>[A-Za-z0-9][A-Za-z0-9_-]*)\)$"
)
_LEADING_NATIVE_RE = re.compile(
    r"^[ \t]*\[(?P<label>[A-Za-z0-9][A-Za-z0-9_-]*)\]\(slashCommand;(?P<target>[A-Za-z0-9][A-Za-z0-9_-]*)\)(?:[ \t]+(?P<rest>.*)|[ \t]*)$"
)
_LEADING_LEGACY_RE = re.compile(
    r"^[ \t]*/(?P<cmd>[A-Za-z0-9][A-Za-z0-9_-]*)(?:[ \t]+(?P<rest>.*)|[ \t]*)$"
)

# Protected spans that must never be rewritten by rewrite_invocable_slash_commands:
# 1. Fenced code blocks (``` or ~~~)
# 2. Inline code spans (`...`)
# 3. Already-formatted native slash command links ([cmd](slashCommand;cmd))
# 4. URLs (scheme://...)
_PROTECTED_SPAN_RE = re.compile(
    r"(?P<fence>^[ \t]*(?:```+|~~~+)[^\n]*\n.*?\n[ \t]*(?:```+|~~~+)[ \t]*(?:\n|$))"
    r"|(?P<inline>`[^`\n]+`)"
    r"|(?P<native>\[[A-Za-z0-9][A-Za-z0-9_-]*\]\(slashCommand;[A-Za-z0-9][A-Za-z0-9_-]*\))"
    r"|(?P<url>[A-Za-z][A-Za-z0-9+.-]*://[^\s<>()\[\]\"']+)",
    re.MULTILINE | re.DOTALL,
)

# Bare /cmd token at start-of-line or preceded by whitespace, NOT followed by
# path separators (/), file-extension dots (.ext), or identifier chars.
_BARE_SLASH_CMD_RE = re.compile(
    r"(?P<prefix>^|[ \t\r\n])/(?P<cmd>[A-Za-z0-9][A-Za-z0-9_-]*)(?=$|[\s,;:!?)\]}]|(?:\.(?![A-Za-z0-9_-])))"
)


def _extract_clean_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        raise ValueError("Slash command name must not be empty.")
    native_m = _NATIVE_LINK_FULL_RE.match(raw)
    if native_m is not None:
        return native_m.group("target")
    clean = raw.removeprefix("/")
    if not _CMD_NAME_RE.match(clean):
        raise ValueError(f"Invalid slash command name: {name!r}")
    return clean


def format_slash_command(name: str) -> str:
    """Format a slash command name into canonical ``[<cmd>](slashCommand;<cmd>)`` syntax.

    Idempotent: accepts ``"goal"``, ``"/goal"``, or ``"[goal](slashCommand;goal)"``.
    Raises ``ValueError`` if the normalized name is empty or invalid.
    """
    clean = _extract_clean_name(name)
    return f"[{clean}](slashCommand;{clean})"


def parse_leading_slash_command(line: str) -> tuple[str, str]:
    """Parse a leading slash command on ``line`` (native or legacy ``/cmd``).

    Ignores leading horizontal whitespace. Returns ``(cmd_name, remainder)``
    where ``cmd_name`` is lowercase without a leading ``/`` and ``remainder``
    is the rest of the line stripped of leading horizontal whitespace, or
    ``("", line)`` if no leading slash command is present.
    """
    raw = str(line or "")
    native_m = _LEADING_NATIVE_RE.match(raw)
    if native_m is not None:
        cmd = native_m.group("target").lower()
        rest = (native_m.group("rest") or "").lstrip(" \t")
        return cmd, rest
    legacy_m = _LEADING_LEGACY_RE.match(raw)
    if legacy_m is not None:
        cmd = legacy_m.group("cmd").lower()
        rest = (legacy_m.group("rest") or "").lstrip(" \t")
        return cmd, rest
    return "", raw


def rewrite_invocable_slash_commands(
    text: str,
    commands: Iterable[str] | None = None,
) -> str:
    """Safely rewrite bare ``/cmd`` invocations in ``text`` to ``[cmd](slashCommand;cmd)``.

    If ``commands`` is provided, only those command names (normalized without
    leading ``/``) are rewritten. Strictly ignores URLs, POSIX/relative file
    paths, fenced code blocks, inline code spans, and already-formatted
    ``[cmd](slashCommand;cmd)`` links.
    """
    raw = str(text or "")
    if not raw or "/" not in raw:
        return raw

    allowed_map: dict[str, str] | None = None
    if commands is not None:
        allowed_map = {}
        for item in commands:
            clean = _extract_clean_name(item)
            allowed_map[clean.lower()] = clean
        if not allowed_map:
            return raw

    def _rewrite_segment(segment: str) -> str:
        if "/" not in segment:
            return segment

        def _replace_match(m: re.Match[str]) -> str:
            prefix = m.group("prefix")
            cmd = m.group("cmd")
            if allowed_map is not None:
                canonical = allowed_map.get(cmd.lower())
                if canonical is None:
                    return m.group(0)
                return f"{prefix}{format_slash_command(canonical)}"
            return f"{prefix}{format_slash_command(cmd)}"

        return _BARE_SLASH_CMD_RE.sub(_replace_match, segment)

    out: list[str] = []
    last_idx = 0
    for match in _PROTECTED_SPAN_RE.finditer(raw):
        start, end = match.span()
        if start > last_idx:
            out.append(_rewrite_segment(raw[last_idx:start]))
        out.append(match.group(0))
        last_idx = end
    if last_idx < len(raw):
        out.append(_rewrite_segment(raw[last_idx:]))
    return "".join(out)


def ensure_leading_slash_command(text: str, command: str) -> str:
    """Ensure ``text`` begins with ``[<command>](slashCommand;<command>)`` on line 1.

    Deduplicates if ``command`` is already present on line 1 in either legacy
    (``/cmd``) or native (``[cmd](slashCommand;cmd)``) form, preserving any
    line-1 arguments and the remainder of the text.
    """
    clean_cmd = _extract_clean_name(command)
    formatted = format_slash_command(clean_cmd)
    raw = str(text or "")
    stripped = raw.lstrip()
    if not stripped:
        return formatted

    nl_idx = stripped.find("\n")
    first_line = stripped if nl_idx == -1 else stripped[:nl_idx].rstrip("\r")
    rest = "" if nl_idx == -1 else stripped[nl_idx + 1 :]

    existing_cmd, existing_args = parse_leading_slash_command(first_line)
    if existing_cmd == clean_cmd.lower():
        line_1 = f"{formatted} {existing_args}" if existing_args else formatted
        if nl_idx == -1:
            return line_1
        return f"{line_1}\n{rest}"

    return f"{formatted}\n\n{stripped}"
