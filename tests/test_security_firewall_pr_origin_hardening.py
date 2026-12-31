"""Hardening tests for prompt_injection_firewall and pr_origin_gate (CS-1 #6254)."""

from __future__ import annotations

from datetime import datetime

import pytest

from fractalpus.security.pr_origin_gate import (
    REASON_ALLOWED_FOUNDER_APPROVAL,
    REASON_ALLOWED_SOLE_FOUNDER,
    REASON_BLOCKED_SHA_MISMATCH,
    REASON_BLOCKED_UNTRUSTED,
    _safe_int,
    evaluate_pr_origin_gate,
)
from fractalpus.security.prompt_injection_firewall import (
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    TRUST_TIER_SOLE_FOUNDER,
    TRUST_TIER_UNTRUSTED,
    classify_author_trust,
    is_sole_founder,
    sanitize_external_text,
)

VALID_SHA = "0123456789abcdef0123456789abcdef01234567"
REPO = "josh-p-dev/Fractalpus"


class _SpoofStr(str):
    pass


class _SpoofInt(int):
    pass


def _valid_founder_pr(**overrides: object) -> dict[str, object]:
    pr: dict[str, object] = {
        "number": 42,
        "head_sha": VALID_SHA,
        "author_login": SOLE_FOUNDER_LOGIN,
        "author_association": SOLE_FOUNDER_ASSOCIATION,
        "is_cross_repository": False,
        "head_repo_full_name": REPO,
        "base_repo_full_name": REPO,
    }
    pr.update(overrides)
    return pr


def test_str_subclass_spoofing_rejected() -> None:
    assert classify_author_trust(_SpoofStr(SOLE_FOUNDER_LOGIN), SOLE_FOUNDER_ASSOCIATION) == (
        TRUST_TIER_UNTRUSTED
    )
    assert classify_author_trust(SOLE_FOUNDER_LOGIN, _SpoofStr(SOLE_FOUNDER_ASSOCIATION)) == (
        TRUST_TIER_UNTRUSTED
    )
    assert is_sole_founder(_SpoofStr(SOLE_FOUNDER_LOGIN), _SpoofStr(SOLE_FOUNDER_ASSOCIATION)) is (
        False
    )
    assert classify_author_trust(SOLE_FOUNDER_LOGIN, SOLE_FOUNDER_ASSOCIATION) == (
        TRUST_TIER_SOLE_FOUNDER
    )
    assert is_sole_founder(SOLE_FOUNDER_LOGIN, SOLE_FOUNDER_ASSOCIATION) is True


@pytest.mark.parametrize(
    ("login", "assoc"),
    [
        (" josh-p-dev ", "OWNER"),
        ("josh-p-dev", " OWNER\n"),
        ("Josh-P-Dev", "OWNER"),
        ("josh-p-dev", "owner"),
        (None, "OWNER"),
        ("josh-p-dev", None),
        (123, "OWNER"),
        ("josh-p-dev", ["OWNER"]),
    ],
)
def test_whitespace_casing_none_nonstr_fail_closed(login: object, assoc: object) -> None:
    assert classify_author_trust(login, assoc) == TRUST_TIER_UNTRUSTED  # type: ignore[arg-type]
    assert is_sole_founder(login, assoc) is False  # type: ignore[arg-type]

    decision = evaluate_pr_origin_gate(
        _valid_founder_pr(author_login=login, author_association=assoc)
    )
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED


def test_control_chars_stripped_and_detected() -> None:
    raw = "hello\x00world\x07!\x1b[31m\x7f"
    cleaned, detections, truncated = sanitize_external_text(raw)
    assert truncated is False
    for ch in ("\x00", "\x07", "\x1b", "\x7f"):
        assert ch not in cleaned
    assert any(
        d.category == "invisible_unicode" and d.rule_id == "control_chars" and d.count > 0
        for d in detections
    )


@pytest.mark.parametrize("bad_max", [True, False, -5, "10", 3.5, None])
def test_max_chars_bool_negative_nonstr_safe(bad_max: object) -> None:
    cleaned, _detections, truncated = sanitize_external_text(
        "some text",
        max_chars=bad_max,  # type: ignore[arg-type]
    )
    assert cleaned == ""
    assert truncated is True


def test_missing_head_repo_full_name_fails_closed() -> None:
    decision = evaluate_pr_origin_gate(_valid_founder_pr(head_repo_full_name=""))
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED

    ok = evaluate_pr_origin_gate(_valid_founder_pr())
    assert ok.allowed is True
    assert ok.reason == REASON_ALLOWED_SOLE_FOUNDER


@pytest.mark.parametrize(
    "padded_sha",
    [f" {VALID_SHA}", f"{VALID_SHA} ", f"{VALID_SHA}\n"],
)
def test_padded_head_sha_fails_closed(padded_sha: str) -> None:
    decision = evaluate_pr_origin_gate(_valid_founder_pr(head_sha=padded_sha))
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED


def test_padded_receipt_and_review_fields_fail_closed() -> None:
    external_pr = _valid_founder_pr(
        author_login="external-user",
        author_association="CONTRIBUTOR",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
    )

    bad_receipts = [
        {
            "pr_number": 42,
            "head_sha": VALID_SHA,
            "approver_login": " josh-p-dev ",
            "approver_association": "OWNER",
            "approved": True,
        },
        {
            "pr_number": 42,
            "head_sha": VALID_SHA,
            "approver_login": "josh-p-dev",
            "approver_association": " OWNER\n",
            "approved": True,
        },
        {
            "pr_number": 42,
            "head_sha": f" {VALID_SHA} ",
            "approver_login": "josh-p-dev",
            "approver_association": "OWNER",
            "approved": True,
        },
        {
            "pr_number": 42,
            "head_sha": VALID_SHA,
            "approver_login": "josh-p-dev",
            "approver_association": "OWNER",
            "state": " APPROVED ",
        },
    ]
    for receipt in bad_receipts:
        decision = evaluate_pr_origin_gate(external_pr, approval_receipt=receipt)
        assert decision.allowed is False
        assert decision.reason in (REASON_BLOCKED_UNTRUSTED, REASON_BLOCKED_SHA_MISMATCH)

    bad_review_pr = _valid_founder_pr(
        author_login="external-user",
        author_association="CONTRIBUTOR",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
        reviews=[
            {
                "author": {"login": " josh-p-dev"},
                "authorAssociation": "OWNER",
                "state": "APPROVED",
                "commit": {"oid": VALID_SHA},
            }
        ],
    )
    assert evaluate_pr_origin_gate(bad_review_pr).allowed is False


def test_non_ascii_digits_and_int_subclass_rejected() -> None:
    assert _safe_int("\u0664\u0662") == 0  # Arabic-Indic "42"
    assert _safe_int(_SpoofInt(42)) == 0
    assert _safe_int(True) == 0
    assert _safe_int("42") == 42
    assert _safe_int(42) == 42

    decision = evaluate_pr_origin_gate(
        _valid_founder_pr(number="\u0664\u0662", author_login="external", is_cross_repository=True),
        approval_receipt={
            "pr_number": 42,
            "head_sha": VALID_SHA,
            "approver_login": SOLE_FOUNDER_LOGIN,
            "approver_association": SOLE_FOUNDER_ASSOCIATION,
            "approved": True,
        },
    )
    assert decision.allowed is False
    assert decision.pr_number == 0


def test_naive_now_utc_handled_safely_in_expiration_check() -> None:
    external_pr = _valid_founder_pr(
        author_login="external-user",
        author_association="CONTRIBUTOR",
        is_cross_repository=True,
        head_repo_full_name="external-user/Fractalpus",
    )
    receipt = {
        "pr_number": 42,
        "head_sha": VALID_SHA,
        "approver_login": SOLE_FOUNDER_LOGIN,
        "approver_association": SOLE_FOUNDER_ASSOCIATION,
        "approved": True,
        "expires_at_utc": "2026-06-01T00:00:00Z",
    }

    before = evaluate_pr_origin_gate(
        external_pr,
        approval_receipt=receipt,
        now_utc=datetime(2026, 5, 31, 23, 59, 59),
    )
    assert before.allowed is True
    assert before.reason == REASON_ALLOWED_FOUNDER_APPROVAL

    after = evaluate_pr_origin_gate(
        external_pr,
        approval_receipt=receipt,
        now_utc=datetime(2026, 6, 1, 0, 0, 1),
    )
    assert after.allowed is False
    assert after.reason == REASON_BLOCKED_UNTRUSTED


@pytest.mark.parametrize("bad_pr", [None, "not-a-dict", [], 123])
def test_non_dict_pr_metadata_fails_closed(bad_pr: object) -> None:
    decision = evaluate_pr_origin_gate(bad_pr)  # type: ignore[arg-type]
    assert decision.allowed is False
    assert decision.reason == REASON_BLOCKED_UNTRUSTED
