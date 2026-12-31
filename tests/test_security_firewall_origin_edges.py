"""Edge-case fail-closed tests for prompt_injection_firewall and pr_origin_gate."""

from __future__ import annotations

import pytest

from fractalpus.security.pr_origin_gate import (
    REASON_ALLOWED_SOLE_FOUNDER,
    REASON_BLOCKED_UNTRUSTED,
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    _is_valid_sha,
    evaluate_pr_origin_gate,
)
from fractalpus.security.prompt_injection_firewall import (
    TRUST_TIER_UNTRUSTED,
    inspect_and_sanitize,
    sanitize_external_text,
)

VALID_SHA = "0123456789abcdef0123456789abcdef01234567"
REPO = "josh-p-dev/Fractalpus"


class _SpoofStr(str):
    pass


class _SpoofInt(int):
    pass


class _SpoofObj:
    def __str__(self) -> str:
        return REPO


def _founder_pr(**overrides: object) -> dict[str, object]:
    pr: dict[str, object] = {
        "number": 101,
        "head_sha": VALID_SHA,
        "author_login": SOLE_FOUNDER_LOGIN,
        "author_association": SOLE_FOUNDER_ASSOCIATION,
        "is_cross_repository": False,
        "head_repo_full_name": REPO,
        "base_repo_full_name": REPO,
    }
    pr.update(overrides)
    return pr


@pytest.mark.parametrize("bad_text", [None, 123, ["a"], {"a": 1}, b"bytes"])
def test_sanitize_external_text_non_str_returns_empty(bad_text: object) -> None:
    cleaned, detections, truncated = sanitize_external_text(bad_text)  # type: ignore[arg-type]
    assert cleaned == ""
    assert detections == []
    assert truncated is False


def test_sanitize_external_text_int_subclass_max_chars_fails_closed() -> None:
    cleaned, _detections, truncated = sanitize_external_text(
        "hello world",
        max_chars=_SpoofInt(5),
    )
    assert cleaned == ""
    assert truncated is True


def test_inspect_and_sanitize_null_bytes_and_empty_inputs() -> None:
    res = inspect_and_sanitize(
        "\x00\x01\x02",
        author_login=None,
        author_association=None,
    )
    assert res.sanitized_text == ""
    assert res.trust_tier == TRUST_TIER_UNTRUSTED
    assert res.is_sole_founder is False
    assert any(d.rule_id == "control_chars" for d in res.detections)


def test_pr_origin_gate_rejects_null_byte_and_control_in_repo_names() -> None:
    for bad_repo in (f"{REPO}\x00", f"{REPO}\n", f"\x07{REPO}"):
        decision = evaluate_pr_origin_gate(_founder_pr(head_repo_full_name=bad_repo))
        assert decision.allowed is False
        assert decision.reason == REASON_BLOCKED_UNTRUSTED


def test_pr_origin_gate_rejects_spoofed_repo_object_and_str_subclass() -> None:
    assert evaluate_pr_origin_gate(_founder_pr(head_repo_full_name=_SpoofObj())).allowed is False
    assert evaluate_pr_origin_gate(_founder_pr(head_repo_full_name=_SpoofStr(REPO))).allowed is False
    assert _is_valid_sha(_SpoofStr(VALID_SHA)) is False
    assert _is_valid_sha(VALID_SHA) is True

    # Valid sole-founder PR remains allowed.
    ok = evaluate_pr_origin_gate(_founder_pr())
    assert ok.allowed is True
    assert ok.reason == REASON_ALLOWED_SOLE_FOUNDER
