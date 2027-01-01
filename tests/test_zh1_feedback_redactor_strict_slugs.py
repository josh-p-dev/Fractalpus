"""Unit tests for strict repo_slug prose-slash false-positive fixes (#7769)."""

from __future__ import annotations

import pytest

from fractalpus.feedback.redactor import redact_text, verify_redacted

NON_REPO_SLASH_PAIRS: tuple[str, ...] = (
    # Protocol / version pairs
    "HTTP/1.0",
    "HTTP/1.1",
    "HTTP/2",
    "HTTP/2.0",
    "HTTP/3",
    "TLS/1.2",
    "TLS/1.3",
    "SSL/3.0",
    # Numeric + unit pairs
    "10ms/50ms",
    "1s/5s",
    "100mb/200mb",
    "60fps/120fps",
    "2x/4x",
    "1080p/720p",
    # Date / year-month / quarter pairs
    "2026-12/2027-01",
    "2026-Q4/2027-Q1",
    "2026-12-01/2027-01-15",
    # Character encoding pairs
    "UTF-8/CP1252",
    "UTF-8/ASCII",
    "UTF-16/UTF-32",
    "ISO-8859-1/UTF-8",
    # OS / platform / arch pairs
    "win32/darwin",
    "linux/darwin",
    "win32/win64",
    "x86-64/arm64",
    "amd64/arm64",
    "macos/windows",
    # Prose / workflow hyphenated slash pairs
    "read-only/write",
    "in-progress/in-review",
    "dry-run/live",
    "opt-in/opt-out",
    "fail-open/fail-closed",
    "single-file/multi-file",
    "pre-pr/post-pr",
    # Non-slug tokens that must stay intact
    "ps5.1/pwsh",
    "tokens_saved/cost_usd",
    "last_seen/updated_at",
    "75%/85%",
)

REAL_PRIVATE_SLUGS: tuple[str, ...] = (
    "acme-corp/secret-app",
    "my-org/private-repo",
    "secret-co/billing-v2",
    "internal-team/api-gateway",
    "corp123/hidden_svc",
    "org-name/my.service",
    "jane-doe/private-notes",
    "acme/secret-app",
    "org1/private_repo",
    # Partial-overlap slugs (only one side matches a non-repo token set)
    "my-org/live",
    "acme-corp/read-only",
    "secret-org/win32",
    "corp-x/utf-8",
)


@pytest.mark.parametrize("token", NON_REPO_SLASH_PAIRS)
def test_strict_preserves_non_repo_slash_pairs(token: str) -> None:
    text = f"Observed {token} during normal operation."
    res = redact_text(text, tier="strict")
    assert token in res.redacted_text
    assert "[REDACTED_REPO]" not in res.redacted_text

    check = verify_redacted(text, tier="strict")
    assert check.passed is True
    assert check.findings == []


@pytest.mark.parametrize("slug", REAL_PRIVATE_SLUGS)
def test_strict_redacts_and_flags_private_and_partial_overlap_slugs(slug: str) -> None:
    text = f"Working in {slug} right now."

    unredacted = verify_redacted(text, tier="strict")
    assert unredacted.passed is False
    assert any(f.category == "repo_slug" for f in unredacted.findings)

    res = redact_text(text, tier="strict")
    assert slug not in res.redacted_text
    assert "[REDACTED_REPO]" in res.redacted_text

    after = verify_redacted(res.redacted_text, tier="strict")
    assert after.passed is True
    assert after.findings == []


def test_strict_preserves_public_fractalpus_slug() -> None:
    text = "Report filed against josh-p-dev/Fractalpus for tracking."
    res = redact_text(text, tier="strict")
    assert "josh-p-dev/Fractalpus" in res.redacted_text
    assert verify_redacted(text, tier="strict").passed is True


def test_paranoid_parity_on_slash_pairs_and_private_slugs() -> None:
    clean = "Bench: HTTP/1.1 10ms/50ms UTF-8/CP1252 win32/darwin dry-run/live in-progress/in-review"
    assert verify_redacted(clean, tier="paranoid").passed is True
    assert redact_text(clean, tier="paranoid").redacted_text == clean

    dirty = "Leak: acme-corp/read-only and secret-org/win32"
    assert verify_redacted(dirty, tier="paranoid").passed is False
    redacted = redact_text(dirty, tier="paranoid").redacted_text
    assert "acme-corp/read-only" not in redacted
    assert "secret-org/win32" not in redacted
    assert verify_redacted(redacted, tier="paranoid").passed is True
