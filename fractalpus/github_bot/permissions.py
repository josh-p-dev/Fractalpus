"""Authorization and bot self-loop guards for `@fractalpus` GitHub PR commands.

Pure Python 3.10+ standard library. Zero external dependencies.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

DEFAULT_ALLOWED_ASSOCIATIONS: frozenset[str] = frozenset({
    "OWNER",
    "MEMBER",
    "COLLABORATOR",
})
PRIVILEGED_COMMANDS: frozenset[str] = frozenset({
    "fix",
})
DENIED_PRIVILEGED_ASSOCIATIONS: frozenset[str] = frozenset({
    "NONE",
    "FIRST_TIME_CONTRIBUTOR",
    "FIRST_TIMER",
    "CONTRIBUTOR",
})
BLOCKED_BOT_LOGINS: frozenset[str] = frozenset({
    "fractalpus-bot",
    "github-actions",
    "github-actions[bot]",
})


@dataclass(frozen=True)
class PermissionResult:
    """Structured authorization decision without leaking sensitive values."""

    authorized: bool
    reason: str
    author: str
    author_association: str


def _is_blocked_bot(author_lower: str, is_bot: bool) -> bool:
    if is_bot:
        return True
    if not author_lower:
        return False
    return author_lower.endswith("[bot]") or author_lower in BLOCKED_BOT_LOGINS


def check_permission(
    author: str,
    author_association: str,
    command: str,
    *,
    allowed_associations: Iterable[str] | None = None,
    allowed_actors: Iterable[str] | None = None,
    is_bot: bool = False,
) -> PermissionResult:
    """Evaluate whether an actor may execute the requested bot command."""
    author_clean = (author or "").strip()
    author_lower = author_clean.lower()
    assoc_upper = (author_association or "NONE").strip().upper() or "NONE"
    cmd_lower = (command or "").strip().lower()

    if _is_blocked_bot(author_lower, is_bot):
        return PermissionResult(
            authorized=False,
            reason="bot_self_loop_blocked",
            author=author_clean,
            author_association=assoc_upper,
        )

    if not author_clean:
        return PermissionResult(
            authorized=False,
            reason="missing_author",
            author="",
            author_association=assoc_upper,
        )

    if allowed_associations is None:
        effective_allowed = DEFAULT_ALLOWED_ASSOCIATIONS
    else:
        effective_allowed = frozenset(
            item.strip().upper()
            for item in allowed_associations
            if item and item.strip()
        )

    if cmd_lower in PRIVILEGED_COMMANDS and assoc_upper in DENIED_PRIVILEGED_ASSOCIATIONS:
        return PermissionResult(
            authorized=False,
            reason="privileged_command_denied_association",
            author=author_clean,
            author_association=assoc_upper,
        )

    if assoc_upper not in effective_allowed:
        return PermissionResult(
            authorized=False,
            reason=f"association_not_allowed:{assoc_upper}",
            author=author_clean,
            author_association=assoc_upper,
        )

    if allowed_actors is not None:
        actor_allowlist = frozenset(
            item.strip().lower()
            for item in allowed_actors
            if item and item.strip()
        )
        if actor_allowlist and author_lower not in actor_allowlist:
            return PermissionResult(
                authorized=False,
                reason="actor_not_allowlisted",
                author=author_clean,
                author_association=assoc_upper,
            )

    return PermissionResult(
        authorized=True,
        reason="authorized",
        author=author_clean,
        author_association=assoc_upper,
    )
