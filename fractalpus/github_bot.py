"""Interactive @fractalpus GitHub PR Bot parser and fail-closed security guard."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from fractalpus.oss_shield import VERDICT_ALLOW, evaluate_verdict, scan_text

TRUSTED_ASSOCIATIONS: frozenset[str] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
UNTRUSTED_ASSOCIATIONS: frozenset[str] = frozenset(
    {"CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "NONE"}
)
VALID_COMMANDS: frozenset[str] = frozenset({"review", "audit", "status", "smartscript"})

_SMARTSCRIPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_COMMAND_MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_])@fractalpus(?:\s+(.*))?$",
    re.IGNORECASE,
)
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")


__all__ = [
    "TRUSTED_ASSOCIATIONS",
    "UNTRUSTED_ASSOCIATIONS",
    "VALID_COMMANDS",
    "BotDecision",
    "classify_trust_tier",
    "parse_pr_comment",
    "validate_smartscript_id",
]


@dataclass(frozen=True)
class BotDecision:
    """Structured decision produced by parsing a GitHub PR comment."""

    allowed: bool
    action: str
    command: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    trust_tier: str = "untrusted"
    shield_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "command": self.command,
            "args": dict(self.args),
            "reason": self.reason,
            "trust_tier": self.trust_tier,
            "shield_result": (
                dict(self.shield_result) if self.shield_result is not None else None
            ),
        }


def classify_trust_tier(author_association: str, *, is_fork: bool = False) -> str:
    """Classify a PR comment author as 'trusted' or 'untrusted'.

    Only OWNER, MEMBER, and COLLABORATOR are trusted. Fork PRs remain
    subject to the same maintainer-association requirement and return
    'untrusted' for all non-maintainer associations.
    """
    normalized = str(author_association or "").strip().upper()
    if normalized in TRUSTED_ASSOCIATIONS:
        return "trusted"
    if is_fork:
        return "untrusted"
    return "untrusted"


def validate_smartscript_id(smartscript_id: str) -> str:
    """Validate and return a safe smartscript identifier.

    Accepts alphanumeric identifiers containing '.', '_', '-', or '/' up to
    128 characters, starting with an alphanumeric character. Rejects path
    traversal ('..'), repeated slashes ('//'), leading/trailing '/', leading
    '.', whitespace, and shell metacharacters.
    """
    if not isinstance(smartscript_id, str) or not smartscript_id:
        raise ValueError("Smartscript ID must be a non-empty string.")
    if smartscript_id.startswith("/") or smartscript_id.endswith("/"):
        raise ValueError("Smartscript ID must not start or end with '/'.")
    if smartscript_id.startswith("."):
        raise ValueError("Smartscript ID must not start with '.'.")
    if ".." in smartscript_id:
        raise ValueError("Smartscript ID must not contain '..'.")
    if "//" in smartscript_id:
        raise ValueError("Smartscript ID must not contain '//'.")
    if not _SMARTSCRIPT_ID_RE.fullmatch(smartscript_id):
        raise ValueError(
            "Smartscript ID contains invalid characters or exceeds 128 characters."
        )
    return smartscript_id


def _strip_fenced_code_blocks(text: str) -> str:
    """Strip Markdown fenced code blocks (backtick or tilde fences)."""
    kept_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in text.splitlines():
        if fence_char is None:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                marker = m.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            kept_lines.append(line)
        else:
            stripped = line.lstrip(" ")
            if (
                len(line) - len(stripped) <= 3
                and stripped.startswith(fence_char * fence_len)
                and stripped.rstrip() == fence_char * len(stripped.rstrip())
            ):
                fence_char = None
                fence_len = 0

    return "\n".join(kept_lines)


def _find_command_mention(text: str) -> re.Match[str] | None:
    """Find the first @fractalpus command mention line outside fenced blocks."""
    for line in text.splitlines():
        m = _COMMAND_MENTION_RE.search(line)
        if m:
            rest = m.group(1)
            # Ensure @fractalpus is not a prefix of another handle like @fractalpus-bot
            end_of_mention = m.start() + len("@fractalpus")
            if end_of_mention < len(line) and not line[end_of_mention].isspace():
                continue
            if rest is not None or end_of_mention == len(line):
                return m
    return None


def parse_pr_comment(
    body: str,
    *,
    author_association: str = "NONE",
    is_fork: bool = False,
) -> BotDecision:
    """Parse and security-gate an @fractalpus GitHub PR comment.

    Mandatory fail-closed pipeline:
    1. Run OSS Shield (scan_text + evaluate_verdict) on the raw comment body.
    2. Strip fenced code blocks and search for an @fractalpus command mention.
    3. Gate execution on trusted author association (and fork context).
    4. Strictly parse subcommands and validate arguments.
    """
    trust_tier = classify_trust_tier(author_association, is_fork=is_fork)

    if not isinstance(body, str):
        return BotDecision(
            allowed=False,
            action="reject",
            reason="Comment body must be a string.",
            trust_tier=trust_tier,
        )

    # 1. Fail-closed OSS Shield scan on the full raw comment body.
    findings = scan_text(body, source="github_pr_comment")
    verdict = evaluate_verdict(findings, [])
    shield_dict = verdict.to_dict()
    if verdict.verdict != VERDICT_ALLOW:
        return BotDecision(
            allowed=False,
            action="reject",
            reason=f"Blocked by OSS Shield: {verdict.summary}",
            trust_tier=trust_tier,
            shield_result=shield_dict,
        )

    # 2. Strip fenced code blocks and locate an @fractalpus command mention.
    cleaned = _strip_fenced_code_blocks(body)
    match = _find_command_mention(cleaned)
    if match is None:
        return BotDecision(
            allowed=True,
            action="ignore",
            reason="No @fractalpus command found.",
            trust_tier=trust_tier,
            shield_result=shield_dict,
        )

    # 3. Author-association and fork trust gating.
    if trust_tier != "trusted":
        assoc_label = str(author_association or "NONE").strip().upper() or "NONE"
        fork_note = " on fork PR" if is_fork else ""
        return BotDecision(
            allowed=False,
            action="reject",
            reason=(
                f"Rejected: author association '{assoc_label}' is not trusted"
                f"{fork_note}."
            ),
            trust_tier=trust_tier,
            shield_result=shield_dict,
        )

    # 4. Strict subcommand and argument parsing.
    raw_tail = (match.group(1) or "").strip()
    if not raw_tail:
        return BotDecision(
            allowed=False,
            action="reject",
            reason="Missing command after @fractalpus.",
            trust_tier=trust_tier,
            shield_result=shield_dict,
        )

    tokens = raw_tail.split()
    command = tokens[0].lower()
    extra_args = tokens[1:]

    if command in {"review", "audit", "status"}:
        if extra_args:
            return BotDecision(
                allowed=False,
                action="reject",
                reason=f"Command '{command}' does not accept extra arguments.",
                trust_tier=trust_tier,
                shield_result=shield_dict,
            )
        return BotDecision(
            allowed=True,
            action=command,
            command=command,
            reason=f"Authorized @fractalpus {command} command.",
            trust_tier=trust_tier,
            shield_result=shield_dict,
        )

    if command == "smartscript":
        if len(extra_args) != 1:
            return BotDecision(
                allowed=False,
                action="reject",
                reason="Command 'smartscript' requires exactly one smartscript ID argument.",
                trust_tier=trust_tier,
                shield_result=shield_dict,
            )
        try:
            clean_id = validate_smartscript_id(extra_args[0])
        except ValueError as exc:
            return BotDecision(
                allowed=False,
                action="reject",
                reason=f"Invalid smartscript ID: {exc}",
                trust_tier=trust_tier,
                shield_result=shield_dict,
            )
        return BotDecision(
            allowed=True,
            action="smartscript",
            command="smartscript",
            args={"smartscript_id": clean_id},
            reason=f"Authorized @fractalpus smartscript command for '{clean_id}'.",
            trust_tier=trust_tier,
            shield_result=shield_dict,
        )

    return BotDecision(
        allowed=False,
        action="reject",
        reason=f"Unknown command '{command}'. Valid commands: {', '.join(sorted(VALID_COMMANDS))}.",
        trust_tier=trust_tier,
        shield_result=shield_dict,
    )
