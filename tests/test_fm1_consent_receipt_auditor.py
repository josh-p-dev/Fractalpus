"""Behavioral tests for FM-1 #8970 consent receipt auditor."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fractalpus.merkle_provenance.consent_receipt_auditor import (
    CONSENT_AUDIT_FAILED,
    ConsentReceipt,
    ConsentReceiptAuditor,
    audit_consent_receipt,
    audit_multi_repo_receipts,
)
from fractalpus.merkle_provenance.merkle_audit_ledger import MerkleAuditLedger

_PACK_SHA256 = hashlib.sha256(b"fm1-artifact-pack-v1").hexdigest()
_ALT_SHA256 = hashlib.sha256(b"fm1-artifact-pack-v2").hexdigest()
_ARTIFACT_SHA384 = hashlib.sha384(b"fm1-artifact-pack-v1").hexdigest()
_ALT_SHA384 = hashlib.sha384(b"fm1-artifact-pack-v2").hexdigest()

_ISSUED_AT = "2027-01-01T10:00:00Z"
_EXPIRES_AT = "2027-01-02T10:00:00Z"
_NOW_VALID = "2027-01-01T12:00:00+00:00"
_NOW_EXPIRED = "2027-01-02T10:00:00+00:00"


def _make_receipt(
    *,
    repo: str = "org/repo-alpha",
    action: str = "deploy_pack",
    actor: str = "release-bot",
    standing_authority_scope: str = "org:deploy:prod",
    issued_at: str = _ISSUED_AT,
    expires_at: str = _EXPIRES_AT,
    revoked: bool = False,
    pack_sha256: str | None = _PACK_SHA256,
    sha384: str | None = _ARTIFACT_SHA384,
) -> ConsentReceipt:
    return ConsentReceipt(
        repo=repo,
        action=action,
        actor=actor,
        standing_authority_scope=standing_authority_scope,
        issued_at=issued_at,
        expires_at=expires_at,
        revoked=revoked,
        pack_sha256=pack_sha256,
        sha384=sha384,
    )


def test_valid_receipt_with_both_digests_and_individual_digests() -> None:
    ledger = MerkleAuditLedger()
    both = _make_receipt()
    only_256 = _make_receipt(repo="org/repo-256", sha384=None)
    only_384 = _make_receipt(repo="org/repo-384", pack_sha256=None)

    ledger.append_event(both.to_dict())
    ledger.append_event(only_256.to_dict())
    ledger.append_event(only_384.to_dict())
    root = ledger.root_hash()

    res_both = audit_consent_receipt(
        both,
        ledger.generate_inclusion_proof(0),
        root,
        expected_pack_sha256=_PACK_SHA256,
        expected_sha384=_ARTIFACT_SHA384,
        now_utc=_NOW_VALID,
    )
    assert res_both.verified is True
    assert res_both.error_code is None
    assert res_both.reason is None
    assert res_both.merkle_root == root
    assert res_both.pack_sha256 == _PACK_SHA256
    assert res_both.sha384 == _ARTIFACT_SHA384

    res_256 = audit_consent_receipt(
        only_256,
        ledger.generate_inclusion_proof(1),
        root,
        expected_pack_sha256=_PACK_SHA256,
        now_utc=_NOW_VALID,
    )
    assert res_256.verified is True
    assert res_256.error_code is None

    res_384 = audit_consent_receipt(
        only_384,
        ledger.generate_inclusion_proof(2),
        root,
        expected_sha384=_ARTIFACT_SHA384,
        now_utc=_NOW_VALID,
    )
    assert res_384.verified is True
    assert res_384.error_code is None


def test_mismatched_digests_fail_closed() -> None:
    ledger = MerkleAuditLedger()
    receipt = _make_receipt()
    ledger.append_event(receipt.to_dict())
    proof = ledger.generate_inclusion_proof(0)
    root = ledger.root_hash()

    bad_256 = audit_consent_receipt(
        receipt,
        proof,
        root,
        expected_pack_sha256=_ALT_SHA256,
        now_utc=_NOW_VALID,
    )
    assert bad_256.verified is False
    assert bad_256.error_code == CONSENT_AUDIT_FAILED

    bad_384 = audit_consent_receipt(
        receipt,
        proof,
        root,
        expected_sha384=_ALT_SHA384,
        now_utc=_NOW_VALID,
    )
    assert bad_384.verified is False
    assert bad_384.error_code == CONSENT_AUDIT_FAILED


def test_plaintext_yes_missing_or_malformed_digest_fails_closed() -> None:
    auditor = ConsentReceiptAuditor()
    ledger = MerkleAuditLedger()
    receipt = _make_receipt()
    ledger.append_event(receipt.to_dict())
    proof = ledger.generate_inclusion_proof(0)
    root = ledger.root_hash()

    yes_res = auditor.audit_receipt("yes", proof, root, now_utc=_NOW_VALID)
    assert yes_res.verified is False
    assert yes_res.error_code == CONSENT_AUDIT_FAILED

    no_digest = _make_receipt(pack_sha256=None, sha384=None)
    ledger_missing = MerkleAuditLedger()
    ledger_missing.append_event(no_digest.to_dict())
    res_missing = auditor.audit_receipt(
        no_digest,
        ledger_missing.generate_inclusion_proof(0),
        ledger_missing.root_hash(),
        now_utc=_NOW_VALID,
    )
    assert res_missing.verified is False
    assert res_missing.error_code == CONSENT_AUDIT_FAILED

    bad_hex = _make_receipt(pack_sha256="not-a-sha256", sha384=None)
    ledger_bad = MerkleAuditLedger()
    ledger_bad.append_event(bad_hex.to_dict())
    res_bad = auditor.audit_receipt(
        bad_hex,
        ledger_bad.generate_inclusion_proof(0),
        ledger_bad.root_hash(),
        now_utc=_NOW_VALID,
    )
    assert res_bad.verified is False
    assert res_bad.error_code == CONSENT_AUDIT_FAILED


def test_expired_inverted_and_naive_timestamps_fail_closed() -> None:
    ledger = MerkleAuditLedger()
    valid_receipt = _make_receipt()
    inverted_receipt = _make_receipt(
        issued_at="2027-01-02T10:00:00Z",
        expires_at="2027-01-01T10:00:00Z",
    )
    naive_receipt = _make_receipt(
        issued_at="2027-01-01T10:00:00",
        expires_at="2027-01-02T10:00:00",
    )
    ledger.append_event(valid_receipt.to_dict())
    ledger.append_event(inverted_receipt.to_dict())
    ledger.append_event(naive_receipt.to_dict())
    root = ledger.root_hash()

    expired = audit_consent_receipt(
        valid_receipt,
        ledger.generate_inclusion_proof(0),
        root,
        now_utc=_NOW_EXPIRED,
    )
    assert expired.verified is False
    assert expired.error_code == CONSENT_AUDIT_FAILED

    inverted = audit_consent_receipt(
        inverted_receipt,
        ledger.generate_inclusion_proof(1),
        root,
        now_utc=_NOW_VALID,
    )
    assert inverted.verified is False
    assert inverted.error_code == CONSENT_AUDIT_FAILED

    naive = audit_consent_receipt(
        naive_receipt,
        ledger.generate_inclusion_proof(2),
        root,
        now_utc=_NOW_VALID,
    )
    assert naive.verified is False
    assert naive.error_code == CONSENT_AUDIT_FAILED


def test_revoked_and_non_bool_revoked_fail_closed() -> None:
    revoked_receipt = _make_receipt(revoked=True)
    non_bool_payload = _make_receipt().to_dict()
    non_bool_payload["revoked"] = "false"

    ledger = MerkleAuditLedger()
    ledger.append_event(revoked_receipt.to_dict())
    ledger.append_event(non_bool_payload)
    root = ledger.root_hash()

    res_revoked = audit_consent_receipt(
        revoked_receipt,
        ledger.generate_inclusion_proof(0),
        root,
        now_utc=_NOW_VALID,
    )
    assert res_revoked.verified is False
    assert res_revoked.error_code == CONSENT_AUDIT_FAILED

    res_non_bool = audit_consent_receipt(
        non_bool_payload,
        ledger.generate_inclusion_proof(1),
        root,
        now_utc=_NOW_VALID,
    )
    assert res_non_bool.verified is False
    assert res_non_bool.error_code == CONSENT_AUDIT_FAILED


def test_tampered_proof_and_wrong_root_fail_closed() -> None:
    ledger = MerkleAuditLedger()
    receipt = _make_receipt()
    other = _make_receipt(repo="org/repo-beta")
    ledger.append_event(receipt.to_dict())
    ledger.append_event(other.to_dict())
    proof = ledger.generate_inclusion_proof(0)
    wrong_root = "a" * 96

    res_wrong_root = audit_consent_receipt(
        receipt, proof, wrong_root, now_utc=_NOW_VALID
    )
    assert res_wrong_root.verified is False
    assert res_wrong_root.error_code == CONSENT_AUDIT_FAILED

    tampered = receipt.to_dict()
    tampered["actor"] = "attacker"
    res_tampered = audit_consent_receipt(
        tampered, proof, ledger.root_hash(), now_utc=_NOW_VALID
    )
    assert res_tampered.verified is False
    assert res_tampered.error_code == CONSENT_AUDIT_FAILED


def test_multi_repo_audit_shared_and_per_repo_roots() -> None:
    shared_ledger = MerkleAuditLedger()
    r1 = _make_receipt(repo="org/repo-one")
    r2 = _make_receipt(repo="org/repo-two")
    r3_revoked = _make_receipt(repo="org/repo-three", revoked=True)
    shared_ledger.append_event(r1.to_dict())
    shared_ledger.append_event(r2.to_dict())
    shared_ledger.append_event(r3_revoked.to_dict())
    shared_root = shared_ledger.root_hash()

    report_ok = audit_multi_repo_receipts(
        [
            (r1, shared_ledger.generate_inclusion_proof(0)),
            (r2, shared_ledger.generate_inclusion_proof(1)),
        ],
        root_hash=shared_root,
        now_utc=_NOW_VALID,
    )
    assert report_ok.verified is True
    assert report_ok.error_code is None
    assert report_ok.total_count == 2
    assert report_ok.verified_count == 2
    assert report_ok.failed_count == 0
    assert report_ok.repos == ("org/repo-one", "org/repo-two")

    report_fail = audit_multi_repo_receipts(
        [
            (r1, shared_ledger.generate_inclusion_proof(0)),
            (r3_revoked, shared_ledger.generate_inclusion_proof(2)),
        ],
        root_hash=shared_root,
        now_utc=_NOW_VALID,
    )
    assert report_fail.verified is False
    assert report_fail.error_code == CONSENT_AUDIT_FAILED
    assert report_fail.verified_count == 1
    assert report_fail.failed_count == 1

    # Per-repo ledger roots
    l_alpha = MerkleAuditLedger()
    l_beta = MerkleAuditLedger()
    l_alpha.append_event(r1.to_dict())
    l_beta.append_event(r2.to_dict())
    report_per_repo = audit_multi_repo_receipts(
        [
            {
                "receipt": r1,
                "proof": l_alpha.generate_inclusion_proof(0),
                "expected_pack_sha256": _PACK_SHA256,
            },
            {
                "receipt": r2,
                "proof": l_beta.generate_inclusion_proof(0),
                "expected_sha384": _ARTIFACT_SHA384,
            },
        ],
        ledger_roots={
            "org/repo-one": l_alpha.root_hash(),
            "org/repo-two": l_beta.root_hash(),
        },
        now_utc=_NOW_VALID,
    )
    assert report_per_repo.verified is True
    assert report_per_repo.total_count == 2

    empty_report = audit_multi_repo_receipts([], root_hash=shared_root, now_utc=_NOW_VALID)
    assert empty_report.verified is False
    assert empty_report.error_code == CONSENT_AUDIT_FAILED


def test_ledger_persist_reload_and_wiring(tmp_path: Path) -> None:
    ledger_file = tmp_path / "consent-audit.jsonl"
    ledger = MerkleAuditLedger(ledger_file)
    r1 = _make_receipt(repo="org/repo-a")
    r2 = _make_receipt(repo="org/repo-b")
    ledger.append_event(r1.to_dict())
    ledger.append_event(r2.to_dict())

    reloaded = MerkleAuditLedger.load(ledger_file)
    assert reloaded.verify_chain() is True
    proof_0 = reloaded.generate_inclusion_proof(0)
    proof_1 = reloaded.generate_inclusion_proof(1)

    single = reloaded.audit_consent_receipt(
        r1,
        proof_0,
        expected_pack_sha256=_PACK_SHA256,
        expected_sha384=_ARTIFACT_SHA384,
        now_utc=_NOW_VALID,
    )
    assert single.verified is True
    assert single.merkle_root == reloaded.root_hash()

    multi = reloaded.audit_multi_repo_consent_receipts(
        [(r1, proof_0), (r2, proof_1)],
        now_utc=_NOW_VALID,
    )
    assert multi.verified is True
    assert multi.repos == ("org/repo-a", "org/repo-b")
