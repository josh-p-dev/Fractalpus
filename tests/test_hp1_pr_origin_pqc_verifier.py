"""Tests for PR-origin provenance & fork-boundary SHA-384 verifier (HP-1 #9346)."""

from __future__ import annotations

import pytest

from fractalpus.security.pr_origin_gate import (
    DEFAULT_BASE_REPO_FULL_NAME,
    SOLE_FOUNDER_ASSOCIATION,
    SOLE_FOUNDER_LOGIN,
    evaluate_pr_origin_pqc_provenance,
)
from fractalpus.security.pr_origin_pqc_verifier import (
    ATTESTATION_ALGORITHM,
    REASON_BROKEN_PARENT_CHAIN,
    REASON_INVALID_COMMIT_SHA,
    REASON_MISSING_ORIGIN_METADATA,
    REASON_PROVENANCE_VERIFIED,
    REASON_SHA_MISMATCH_AFTER_APPROVAL,
    REASON_SPOOFED_BRANCH_PREFIX,
    REASON_UNSIGNED_COMMIT_CHAIN,
    REASON_UNVERIFIED_FORK_ORIGIN,
    PROriginProvenanceInput,
    compute_parent_chain_digest,
    verify_pr_origin_pqc_receipt,
    verify_pr_origin_provenance,
)

_VALID_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
_OTHER_SHA = "f8e7d6c5b4a39281706f5e4d3c2b1a0987654321"
_PARENTS = ("1111111111111111111111111111111111111111",)


def _trusted_input(**overrides: object) -> PROriginProvenanceInput:
    kwargs: dict[str, object] = {
        "pr_number": 9346,
        "head_sha": _VALID_SHA,
        "head_ref": "feat/hp1-9346-pr-origin-pqc-verifier",
        "base_ref": "refs/heads/main",
        "author_login": SOLE_FOUNDER_LOGIN,
        "author_association": SOLE_FOUNDER_ASSOCIATION,
        "is_cross_repository": False,
        "head_repo_full_name": DEFAULT_BASE_REPO_FULL_NAME,
        "base_repo_full_name": DEFAULT_BASE_REPO_FULL_NAME,
        "commit_chain_verified": True,
        "commit_signature_verified": True,
        "parent_shas": _PARENTS,
        "expected_parent_chain_digest": compute_parent_chain_digest(_PARENTS),
        "approved_head_sha": _VALID_SHA,
        "verified_at_utc": "2027-01-01T16:50:00Z",
    }
    kwargs.update(overrides)
    return PROriginProvenanceInput(**kwargs)  # type: ignore[arg-type]


def test_trusted_same_repo_founder_pr_emits_valid_sha384_receipt() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input())
    assert receipt.allowed is True
    assert receipt.reason == REASON_PROVENANCE_VERIFIED
    assert receipt.origin_gate_allowed is True
    assert receipt.attestation_algorithm == ATTESTATION_ALGORITHM
    assert len(receipt.attestation_digest) == 96
    assert verify_pr_origin_pqc_receipt(receipt) is True
    assert verify_pr_origin_pqc_receipt(receipt.to_dict()) is True
    assert (
        verify_pr_origin_pqc_receipt(receipt, expected_digest=receipt.attestation_digest) is True
    )


def test_live_integration_via_pr_origin_gate() -> None:
    receipt = evaluate_pr_origin_pqc_provenance(_trusted_input())
    assert receipt.allowed is True
    assert receipt.reason == REASON_PROVENANCE_VERIFIED
    assert verify_pr_origin_pqc_receipt(receipt) is True


@pytest.mark.parametrize(
    "overrides",
    [
        {"is_cross_repository": True},
        {"head_repo_full_name": "external-user/Fractalpus"},
    ],
)
def test_rejects_unverified_fork_origin(overrides: dict[str, object]) -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(**overrides))
    assert receipt.allowed is False
    assert receipt.reason == REASON_UNVERIFIED_FORK_ORIGIN
    assert verify_pr_origin_pqc_receipt(receipt) is True


def test_rejects_missing_origin_metadata() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(is_cross_repository=None))
    assert receipt.allowed is False
    assert receipt.reason == REASON_MISSING_ORIGIN_METADATA


@pytest.mark.parametrize(
    "bad_ref",
    [
        "",
        "feat/../escape",
        "feat/null\x00byte",
        "feat\\backslash",
    ],
)
def test_rejects_spoofed_or_malformed_branch_prefix(bad_ref: str) -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(head_ref=bad_ref))
    assert receipt.allowed is False
    assert receipt.reason == REASON_SPOOFED_BRANCH_PREFIX


def test_rejects_invalid_commit_sha() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(head_sha="not-a-sha", approved_head_sha=None))
    assert receipt.allowed is False
    assert receipt.reason == REASON_INVALID_COMMIT_SHA


def test_rejects_unsigned_commit_chain() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(commit_signature_verified=False))
    assert receipt.allowed is False
    assert receipt.reason == REASON_UNSIGNED_COMMIT_CHAIN


def test_rejects_broken_parent_chain_digest() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(expected_parent_chain_digest="0" * 96))
    assert receipt.allowed is False
    assert receipt.reason == REASON_BROKEN_PARENT_CHAIN


def test_rejects_sha_mismatch_after_approval() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input(approved_head_sha=_OTHER_SHA))
    assert receipt.allowed is False
    assert receipt.reason == REASON_SHA_MISMATCH_AFTER_APPROVAL


def test_tampered_sha384_receipt_fails_constant_time_verification() -> None:
    receipt = verify_pr_origin_provenance(_trusted_input())
    tampered = receipt.to_dict()
    tampered["reason"] = "tampered_reason"
    assert verify_pr_origin_pqc_receipt(tampered) is False
    assert verify_pr_origin_pqc_receipt(receipt, expected_digest="a" * 96) is False
