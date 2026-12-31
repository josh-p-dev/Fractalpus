# cli-only-intentional: reason=pre-existing release_train changelog helper invoked by release CLI and release_train tests (#6362) expiry=2027-03-31
"""Structured and Markdown changelog generation."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

from .behavioral_delta_gate import sanitize_release_notes_text
from .git_history import ParsedCommit

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp_|github_pat_)[A-Za-z0-9_]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}\b")),
)
_HOST_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_user_path", re.compile(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[^\\/\s]+")),
    ("macos_user_path", re.compile(r"/Users/[^/\s]+")),
    ("linux_home_path", re.compile(r"/home/[^/\s]+")),
)


def validate_public_text(text: str, *, field_name: str = "changelog") -> str:
    """Fail-closed Bucket-A hygiene check rejecting secrets and host path leaks."""
    if not isinstance(text, str):
        raise TypeError(f"{field_name} must be a string")
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise ValueError(f"Bucket-A violation in {field_name}: detected {label}")
    for label, pattern in _HOST_PATH_PATTERNS:
        if pattern.search(text):
            raise ValueError(f"Bucket-A violation in {field_name}: detected {label}")
    return text


def _reject_non_finite(value: Any, *, path: str = "$") -> None:
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        raise ValueError(f"Non-finite float not allowed at {path}")
    if isinstance(value, dict):
        for k, v in value.items():
            _reject_non_finite(v, path=f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_non_finite(item, path=f"{path}[{idx}]")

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
    if isinstance(commits, (str, bytes)) or not isinstance(commits, Sequence):
        raise TypeError("commits must be a non-string sequence")
    if version is not None and not isinstance(version, str):
        raise TypeError("version must be a string or None")
    if previous_tag is not None and not isinstance(previous_tag, str):
        raise TypeError("previous_tag must be a string or None")
    if not isinstance(github_repo, str):
        raise TypeError("github_repo must be a string")
    if version is not None:
        validate_public_text(version, field_name="version")
    if previous_tag is not None:
        validate_public_text(previous_tag, field_name="previous_tag")
    if github_repo:
        validate_public_text(github_repo, field_name="github_repo")

    buckets: dict[str, list[dict[str, Any]]] = {key: [] for key, _ in SECTION_ORDER}
    breaking_changes: list[dict[str, Any]] = []

    for commit in commits:
        entry = _format_commit_entry(commit, github_repo=github_repo)
        for field in ("sha", "short_sha", "type", "scope", "description", "subject", "pr_url"):
            val = entry.get(field)
            if isinstance(val, str) and val:
                validate_public_text(val, field_name=f"commit.{field}")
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
    if not isinstance(structured, dict):
        raise TypeError("structured changelog must be a dict")
    _reject_non_finite(structured)
    raw_version = structured.get("version")
    if raw_version is not None and not isinstance(raw_version, str):
        raise ValueError("structured changelog 'version' must be a string or None")
    version = raw_version or "Unreleased"
    lines: list[str] = [f"## {version}", ""]

    breaking = structured.get("breaking_changes") or []
    if not isinstance(breaking, list) or not all(isinstance(item, dict) for item in breaking):
        raise ValueError("structured changelog 'breaking_changes' must be a list of dicts")
    if breaking:
        lines.append("### Breaking Changes")
        lines.append("")
        for entry in breaking:
            lines.append(_render_entry_line(entry))
        lines.append("")

    sections = structured.get("sections") or []
    if not isinstance(sections, list) or not all(isinstance(item, dict) for item in sections):
        raise ValueError("structured changelog 'sections' must be a list of dicts")
    if not sections:
        lines.append("_No unreleased commits._")
        lines.append("")
    else:
        for section in sections:
            title = section.get("title") or section.get("key") or "Other"
            entries = section.get("entries") or []
            if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
                raise ValueError("section 'entries' must be a list of dicts")
            if not entries:
                continue
            lines.append(f"### {title}")
            lines.append("")
            for entry in entries:
                lines.append(_render_entry_line(entry))
            lines.append("")

    rendered = sanitize_release_notes_text("\n".join(lines).rstrip() + "\n")
    validate_public_text(rendered, field_name="rendered_changelog")
    delta_block = sanitize_release_notes_text(verified_live_delta_markdown or "").strip()
    if delta_block:
        validate_public_text(delta_block, field_name="verified_live_delta_markdown")
        return f"{rendered.rstrip()}\n\n{delta_block}\n"
    return rendered
