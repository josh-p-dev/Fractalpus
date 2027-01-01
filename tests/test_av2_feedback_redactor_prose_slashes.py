"""Regression tests for strict repo_slug prose-slash false positives (#8085)."""

from __future__ import annotations

import pytest

from fractalpus.feedback.redactor import redact_text, verify_redacted

ENGLISH_PROSE_SLASH_PHRASES: tuple[str, ...] = (
    "install/upgrade",
    "auto-compile/stage",
    "hygiene/upgrade",
    "atomic/shadow-safe",
    "overfit/no-cul",
    "replay/focus-isolation",
)

REAL_REPO_SLUGS: tuple[str, ...] = (
    "acme-corp/secret-app",
    "my-org/private-repo",
    "org-name/my.service",
    "corp123/hidden_svc",
    "internal-team/api-gateway",
    # Partial-overlap slugs with new prose tokens must still be redacted
    "my-org/stage",
    "acme-corp/auto-compile",
    "secret-org/atomic",
    "corp-x/replay",
    "private-co/shadow-safe",
)


@pytest.mark.parametrize("phrase", ENGLISH_PROSE_SLASH_PHRASES)
def test_strict_preserves_english_prose_slash_phrases(phrase: str) -> None:
    text = f"Notes on {phrase} behavior in the feedback draft."
    res = redact_text(text, tier="strict")
    assert phrase in res.redacted_text
    assert "[REDACTED_REPO]" not in res.redacted_text

    check = verify_redacted(text, tier="strict")
    assert check.passed is True
    assert check.findings == []


@pytest.mark.parametrize("slug", REAL_REPO_SLUGS)
def test_strict_redacts_real_and_partial_overlap_repo_slugs(slug: str) -> None:
    text = f"See repo: {slug} for details."

    unredacted = verify_redacted(text, tier="strict")
    assert unredacted.passed is False
    assert any(f.category == "repo_slug" for f in unredacted.findings)

    res = redact_text(text, tier="strict")
    assert slug not in res.redacted_text
    assert "[REDACTED_REPO]" in res.redacted_text

    after = verify_redacted(res.redacted_text, tier="strict")
    assert after.passed is True
    assert after.findings == []


def test_strict_redacts_explicit_repo_field_and_reference() -> None:
    text = (
        "Repo: acme-corp/private-service\n"
        "repo=secret-org/billing-v2\n"
    )
    res = redact_text(text, tier="strict")
    assert "acme-corp/private-service" not in res.redacted_text
    assert "secret-org/billing-v2" not in res.redacted_text
    assert res.redacted_text.count("[REDACTED_REPO]") == 2
    assert verify_redacted(res.redacted_text, tier="strict").passed is True


def test_paranoid_preserves_english_prose_slash_phrases() -> None:
    text = " ".join(ENGLISH_PROSE_SLASH_PHRASES)
    res = redact_text(text, tier="paranoid")
    assert res.redacted_text == text
    assert verify_redacted(text, tier="paranoid").passed is True
