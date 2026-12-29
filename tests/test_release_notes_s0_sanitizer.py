"""Regression tests for System-0 release notes sanitizer (#3939)."""
from __future__ import annotations

from pathlib import Path

from scripts.check_public_hygiene import (
    check_release_notes_text,
    scan_release_notes_text,
    scan_repo,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent


def test_bare_mentions_fail_closed() -> None:
    text = (
        "## [5.4.3] - 2026-12-28\n"
        "- Escalated to @l0 and @cos-2-drain for review.\n"
        "- Parent (@l0) verified the slice.\n"
        "@l0 at start of line.\n"
    )
    violations = check_release_notes_text(text, source="release_notes.md")
    assert len(violations) == 4
    assert all("release_notes_bare_mention" in v for v in violations)
    assert any("@l0" in v for v in violations)
    assert any("@cos-2-drain" in v for v in violations)


def test_raw_control_characters_fail_closed() -> None:
    text = (
        "## [5.4.3] - 2026-12-28\n"
        "- Broken escape \x0berify/slice and \x0cast-retire.\n"
        "- Embedded NUL \x00 inside `code\x0bspan`.\n"
    )
    findings = scan_release_notes_text("release_notes.md", text)
    rules = [f["rule"] for f in findings]
    matches = [f["match"] for f in findings]
    assert rules == ["release_notes_control_char"] * 4
    assert matches == ["0x0b", "0x0c", "0x00", "0x0b"]
    # Allowed whitespace (\n, \r, \t) must not trigger
    assert check_release_notes_text("Line 1\tindented\r\nLine 2\n") == []


def test_code_spans_fences_emails_and_git_refs_pass_cleanly() -> None:
    text = (
        "## [5.4.4] - 2026-12-28\n"
        "- Coordinated with `@l0`, ``@cos-2-drain``, and `(@skeptic)` safely.\n"
        "- Contact user@example.com or first.last+tag@sub.example.org.\n"
        "- Pinned Smartscript-Depot.git@v0.1.0 and "
        "git+https://github.com/josh-p-dev/Smartscript-Depot.git@v0.2.3 and pkg@1.2.3.\n"
        "```markdown\n"
        "@l0 inside fenced code block is allowed\n"
        "```\n"
        "~~~\n"
        "@cos-2-drain inside tilde fence is allowed\n"
        "~~~\n"
    )
    assert check_release_notes_text(text, source="release_notes.md") == []


def test_repo_changelog_passes_sanitizer_and_scoped_hygiene() -> None:
    changelog_path = _REPO_ROOT / "CHANGELOG.md"
    assert changelog_path.is_file()
    text = changelog_path.read_text(encoding="utf-8")
    assert check_release_notes_text(text, source="CHANGELOG.md") == []

    report = scan_repo(_REPO_ROOT, files=["CHANGELOG.md"])
    assert report["ok"] is True, report["findings"]
