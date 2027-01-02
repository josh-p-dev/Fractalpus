"""Compact daily-driver SmartScript pre-dispatch defaults for sniper launch briefs.

Provides role-scoped, idempotent SmartScript command injection for sniper briefs
without modifying hook rails or ``single_prepare.py``.
"""

from __future__ import annotations

DEFAULT_SMARTSCRIPT_HEADER = "## Daily-Driver SmartScripts"

DAILY_DRIVER_SMARTSCRIPTS: dict[str, tuple[str, ...]] = {
    "builder": ("pre-pr-verify",),
    "chief_of_staff": ("merge-closeout", "ci-unblock", "release-verify-upgrade"),
    "architect": ("issue-and-link",),
}

_FALLBACK_SMARTSCRIPTS: tuple[str, ...] = ("pre-pr-verify",)


def resolve_daily_driver_smartscripts(role: str | None = None) -> tuple[str, ...]:
    """Return the canonical daily-driver SmartScript IDs for ``role``."""
    norm = str(role or "builder").strip().lower().replace("-", "_")
    return DAILY_DRIVER_SMARTSCRIPTS.get(norm, _FALLBACK_SMARTSCRIPTS)


def build_sniper_smartscript_defaults(role: str | None = "builder") -> str:
    """Build a concise Markdown block of daily-driver SmartScript defaults."""
    skills = resolve_daily_driver_smartscripts(role)
    cmds = ", ".join(f"`fractalpus smartscripts run {skill}`" for skill in skills)
    return (
        f"{DEFAULT_SMARTSCRIPT_HEADER}\n"
        f"- Default (`--input K=V` as needed): {cmds}. "
        "Fall back to raw shell commands only on tool error."
    )


def inject_sniper_smartscript_defaults(brief: str, *, role: str | None = "builder") -> str:
    """Idempotently inject daily-driver SmartScript defaults into a sniper brief.

    Preserves a leading slash command (e.g. ``/goal ...``) on line 1 when present.
    """
    text = brief or ""
    skills = resolve_daily_driver_smartscripts(role)
    if DEFAULT_SMARTSCRIPT_HEADER in text or all(
        f"fractalpus smartscripts run {skill}" in text for skill in skills
    ):
        return text

    block = build_sniper_smartscript_defaults(role)
    if not text.strip():
        return block

    lines = text.splitlines(keepends=True)
    if lines and lines[0].lstrip().startswith("/") and not lines[0].startswith("//"):
        first = lines[0]
        rest = "".join(lines[1:]).lstrip("\r\n")
        prefix = first if first.endswith("\n") else first + "\n"
        return f"{prefix}\n{block}\n\n{rest}" if rest else f"{prefix}\n{block}\n"

    return f"{block}\n\n{text.lstrip()}"
