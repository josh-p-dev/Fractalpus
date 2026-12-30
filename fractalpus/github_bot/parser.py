"""Directive parser for `@fractalpus` GitHub PR comment commands.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any

BOT_MARKER = "<!-- fractalpus-bot:v1 -->"
SUPPORTED_COMMANDS: tuple[str, ...] = ("review", "triage", "fix")

_FENCED_CODE_BLOCK_RE = re.compile(
    r"(?P<fence>`{3,}|~{3,})[^\n]*\n.*?\n(?P=fence)[ \t]*(?=\n|$)",
    re.DOTALL,
)
_UNCLOSED_FENCE_RE = re.compile(
    r"(?:^|\n)(?:`{3,}|~{3,})[^\n]*\n.*$",
    re.DOTALL,
)
_INLINE_CODE_RE = re.compile(r"(`+)([^`\n]+?)\1")
_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_.+-])@fractalpus(?:\s+([A-Za-z0-9_-]+)(.*))?(?=$)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedCommand:
    """Result of parsing a GitHub comment body for a `@fractalpus` directive."""

    triggered: bool
    command: str
    args: dict[str, Any] = field(default_factory=dict)
    raw_line: str = ""
    reason: str = "no_mention"


def _strip_code_spans(text: str) -> str:
    """Remove fenced code blocks and inline code spans while keeping line breaks."""
    cleaned = _FENCED_CODE_BLOCK_RE.sub(
        lambda m: "\n" * m.group(0).count("\n"),
        text,
    )
    cleaned = _UNCLOSED_FENCE_RE.sub("", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    return cleaned


def _parse_flags(arg_tail: str) -> dict[str, Any]:
    """Parse optional flags (`--scope <path>`, `--scope=<path>`, `--dry-run`)."""
    args: dict[str, Any] = {"dry_run": False}
    tail = (arg_tail or "").strip()
    if not tail:
        return args

    try:
        tokens = shlex.split(tail, posix=True)
    except ValueError:
        tokens = tail.split()

    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--dry-run":
            args["dry_run"] = True
            idx += 1
        elif tok == "--scope":
            if idx + 1 < len(tokens):
                args["scope"] = tokens[idx + 1]
                idx += 2
            else:
                idx += 1
        elif tok.startswith("--scope="):
            args["scope"] = tok.split("=", 1)[1]
            idx += 1
        else:
            idx += 1
    return args


def parse_command(text: str) -> ParsedCommand:
    """Parse the first valid `@fractalpus <command>` directive outside code blocks."""
    raw = text or ""
    if BOT_MARKER in raw:
        return ParsedCommand(
            triggered=False,
            command="",
            args={},
            raw_line="",
            reason="self_loop_marker",
        )

    cleaned = _strip_code_spans(raw)
    first_unsupported: ParsedCommand | None = None

    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _MENTION_RE.search(stripped)
        if not match:
            continue

        raw_cmd = (match.group(1) or "").strip().lower()
        tail = match.group(2) or ""
        if raw_cmd in SUPPORTED_COMMANDS:
            return ParsedCommand(
                triggered=True,
                command=raw_cmd,
                args=_parse_flags(tail),
                raw_line=stripped,
                reason="parsed",
            )

        if first_unsupported is None:
            first_unsupported = ParsedCommand(
                triggered=False,
                command=raw_cmd,
                args={},
                raw_line=stripped,
                reason="unsupported_command",
            )

    if first_unsupported is not None:
        return first_unsupported

    return ParsedCommand(
        triggered=False,
        command="",
        args={},
        raw_line="",
        reason="no_mention",
    )
