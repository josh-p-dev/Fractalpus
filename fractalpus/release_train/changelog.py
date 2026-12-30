"""Structured and Markdown changelog generation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .behavioral_delta_gate import sanitize_release_notes_text
from .git_history import ParsedCommit

SECTION_ORDER: tuple[tuple[str, str], ...] = (
    ("feat", "Features"),
    ("fix", "Bug Fixes"),
    ("perf", "Performance"),
    ("refactor", "Refactors"),
    ("docs", "Documentation"),
    ("other", "Other"),
)
_KNOWN_TYPES = {key for key, _ in SECTION_ORDER if key != "other"}


def _format_commit_entry(commit: ParsedCommit, *, github_repo: str = "") -> dict[str, Any]:
    pr_url = ""
    if commit.pr_number is not None and github_repo:
        pr_url = f"https://github.com/{github_repo}/pull/{commit.pr_number}"
    return {
        "sha": commit.sha,
        "short_sha": commit.short_sha,
        "type": commit.commit_type,
        "scope": commit.scope,
        "description": commit.description,
        "subject": commit.subject,
        "breaking": commit.breaking,
        "pr_number": commit.pr_number,
        "pr_url": pr_url,
    }


def build_structured_changelog(
    commits: Sequence[ParsedCommit],
    *,
    version: str | None = None,
    previous_tag: str | None = None,
    github_repo: str = "",
) -> dict[str, Any]:
    """Group parsed commits into ordered sections for rendering or JSON output."""
    buckets: dict[str, list[dict[str, Any]]] = {key: [] for key, _ in SECTION_ORDER}
    breaking_changes: list[dict[str, Any]] = []

    for commit in commits:
        entry = _format_commit_entry(commit, github_repo=github_repo)
        bucket_key = commit.commit_type if commit.commit_type in _KNOWN_TYPES else "other"
        buckets[bucket_key].append(entry)
        if commit.breaking:
            breaking_changes.append(entry)

    sections: list[dict[str, Any]] = []
    for key, title in SECTION_ORDER:
        entries = buckets[key]
        if entries:
            sections.append(
                {
                    "key": key,
                    "title": title,
                    "entries": entries,
                }
            )

    return {
        "version": version,
        "previous_tag": previous_tag,
        "github_repo": github_repo,
        "total_commits": len(commits),
        "breaking_changes": breaking_changes,
        "sections": sections,
    }


def _render_entry_line(entry: dict[str, Any]) -> str:
    scope = str(entry.get("scope") or "").strip()
    desc = str(entry.get("description") or entry.get("subject") or "").strip()
    short_sha = str(entry.get("short_sha") or "").strip()
    pr_number = entry.get("pr_number")
    pr_url = str(entry.get("pr_url") or "").strip()

    prefix = f"**{scope}:** " if scope else ""
    parts = [f"- {prefix}{desc}"]
    if pr_number is not None and pr_url:
        parts.append(f"([#{pr_number}]({pr_url}))")
    elif pr_number is not None:
        parts.append(f"(#{pr_number})")
    if short_sha:
        parts.append(f"(`{short_sha}`)")
    return " ".join(parts)


def render_markdown_changelog(
    structured: dict[str, Any],
    *,
    verified_live_delta_markdown: str = "",
) -> str:
    """Render a structured changelog dictionary into sanitized Markdown."""
    version = structured.get("version") or "Unreleased"
    lines: list[str] = [f"## {version}", ""]

    breaking = structured.get("breaking_changes") or []
    if breaking:
        lines.append("### Breaking Changes")
        lines.append("")
        for entry in breaking:
            lines.append(_render_entry_line(entry))
        lines.append("")

    sections = structured.get("sections") or []
    if not sections:
        lines.append("_No unreleased commits._")
        lines.append("")
    else:
        for section in sections:
            title = section.get("title") or section.get("key") or "Other"
            entries = section.get("entries") or []
            if not entries:
                continue
            lines.append(f"### {title}")
            lines.append("")
            for entry in entries:
                lines.append(_render_entry_line(entry))
            lines.append("")

    rendered = sanitize_release_notes_text("\n".join(lines).rstrip() + "\n")
    delta_block = sanitize_release_notes_text(verified_live_delta_markdown or "").strip()
    if delta_block:
        return f"{rendered.rstrip()}\n\n{delta_block}\n"
    return rendered
