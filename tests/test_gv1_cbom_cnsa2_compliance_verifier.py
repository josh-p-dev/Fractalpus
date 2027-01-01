"""Tests for GV-1 PQC CNSA 2.0 CBOM compliance verifier."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from fractalpus.security.cbom_cnsa2_compliance_verifier import (
    POLICY_CNSA2_BANNED_ONLY,
    POLICY_CNSA2_ZERO_TOLERANCE,
    compute_sha384_digest,
    verify_cbom_cnsa2_compliance,
    verify_repository_cbom_cnsa2,
)
from fractalpus.security.cbom_scanner import (
    STATUS_CNSA2_APPROVED,
    STATUS_DEPRECATED_BLOCKED,
    STATUS_TRANSITIONAL,
    Finding,
)


def _make_finding(
    primitive: str,
    *,
    status: str = STATUS_CNSA2_APPROVED,
    category: str = "hash",
    file: str = "src/crypto.py",
    line: int = 10,
    language: str = "python",
) -> Finding:
    return Finding(
        file=file,
        line=line,
        language=language,
        primitive=primitive,
        category=category,
        status=status,
    )


def test_approves_clean_cnsa2_inventory_and_emits_deterministic_sha384() -> None:
    findings = [
        _make_finding("SLH-DSA", category="signature", line=1),
        _make_finding("ML-DSA-87", category="signature", line=2),
        _make_finding("ML-KEM-1024", category="kem", line=3),
        _make_finding("SHA-384", category="hash", line=4),
        _make_finding("SHA-512", category="hash", line=5),
        _make_finding("AES-256", category="symmetric", line=6),
    ]
    report = {"schema_version": "1.0", "findings": [f.to_dict() for f in findings]}

    receipt_a = verify_cbom_cnsa2_compliance(report)
    receipt_b = verify_cbom_cnsa2_compliance(list(reversed(findings)))

    assert receipt_a.compliant is True
    assert receipt_a.policy == POLICY_CNSA2_ZERO_TOLERANCE
    assert receipt_a.total_findings == 6
    assert receipt_a.approved_count == 6
    assert receipt_a.banned_count == 0
    assert receipt_a.non_approved_count == 0
    assert receipt_a.malformed_count == 0
    assert receipt_a.violations == ()
    sha384_hex_len = hashlib.sha384().digest_size * 2
    assert len(receipt_a.attestation_sha384) == sha384_hex_len
    assert len(receipt_a.inventory_sha384) == sha384_hex_len
    assert all(ch in "0123456789abcdef" for ch in receipt_a.attestation_sha384)
    assert all(ch in "0123456789abcdef" for ch in receipt_a.inventory_sha384)
    assert receipt_a.approved_primitives == (
        "AES-256",
        "ML-DSA-87",
        "ML-KEM-1024",
        "SHA-384",
        "SHA-512",
        "SLH-DSA",
    )
    # Verify receipt body digest matches stored attestation_sha384
    payload = receipt_a.to_dict()
    stored_digest = payload.pop("attestation_sha384")
    assert stored_digest == compute_sha384_digest(payload)
    assert receipt_b.compliant is True
    assert receipt_b.total_findings == 6


@pytest.mark.parametrize(
    "primitive",
    [
        "MD5",
        "SHA-1",
        "RSA-2048",
        "ECDSA-P256",
        "P-256",
        "SECP256R1",
        "prime256v1",
        "DSA",
        "DH-group-22",
        "DH-group-23",
        "DH-group-24",
        "BN254",
        "BLS12-381",
        "ec_pairing",
        "Ed25519",
    ],
)
def test_rejects_banned_legacy_primitives_fail_closed(primitive: str) -> None:
    report = {
        "findings": [
            _make_finding("SHA-384", line=1).to_dict(),
            _make_finding(
                primitive,
                status=STATUS_DEPRECATED_BLOCKED,
                category="legacy",
                line=2,
            ).to_dict(),
        ]
    }
    receipt = verify_cbom_cnsa2_compliance(report)
    assert receipt.compliant is False
    assert receipt.banned_count == 1
    assert any(v.code == "banned_legacy_primitive" for v in receipt.violations)


def test_zero_tolerance_rejects_transitional_but_banned_only_allows() -> None:
    findings = [
        _make_finding("SHA-384", line=1).to_dict(),
        _make_finding("SHA-256", status=STATUS_TRANSITIONAL, line=2).to_dict(),
    ]
    strict_receipt = verify_cbom_cnsa2_compliance(findings, zero_tolerance=True)
    assert strict_receipt.compliant is False
    assert strict_receipt.non_approved_count == 1
    assert any(v.code == "non_cnsa2_primitive" for v in strict_receipt.violations)

    relaxed_receipt = verify_cbom_cnsa2_compliance(findings, zero_tolerance=False)
    assert relaxed_receipt.compliant is True
    assert relaxed_receipt.policy == POLICY_CNSA2_BANNED_ONLY
    assert relaxed_receipt.banned_count == 0


@pytest.mark.parametrize(
    "bad_inventory",
    [
        None,
        "not-a-cbom",
        123,
        {},
        {"findings": "not-a-list"},
        {"findings": []},
        [],
    ],
)
def test_fails_closed_on_empty_or_invalid_inventory(bad_inventory: object) -> None:
    receipt = verify_cbom_cnsa2_compliance(bad_inventory)
    assert receipt.compliant is False
    assert len(receipt.violations) == 1
    assert len(receipt.attestation_sha384) == hashlib.sha384().digest_size * 2
    assert all(ch in "0123456789abcdef" for ch in receipt.attestation_sha384)


def test_fails_closed_on_malformed_finding_entries() -> None:
    inventory = {
        "findings": [
            "bad-entry",
            {"file": "a.py", "line": 1},
            {
                "file": "a.py",
                "line": True,
                "language": "python",
                "primitive": "SHA-384",
                "category": "hash",
                "status": STATUS_CNSA2_APPROVED,
            },
            {
                "file": "a.py",
                "line": 2,
                "language": "python",
                "primitive": "   ",
                "category": "hash",
                "status": STATUS_CNSA2_APPROVED,
            },
        ]
    }
    receipt = verify_cbom_cnsa2_compliance(inventory)
    assert receipt.compliant is False
    assert receipt.malformed_count == 4
    assert all(v.code == "malformed_finding" for v in receipt.violations)


def test_verify_repository_cbom_cnsa2_integration(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.py"
    clean_file.write_text(
        'import hashlib\ndigest = hashlib.sha384(b"ok").hexdigest()\n',
        encoding="utf-8",
    )
    clean_receipt = verify_repository_cbom_cnsa2(tmp_path)
    assert clean_receipt.compliant is True
    assert clean_receipt.approved_primitives == ("SHA-384",)

    legacy_file = tmp_path / "legacy.py"
    legacy_file.write_text(
        'import hashlib\ndigest = hashlib.md5(b"bad").hexdigest()\n',
        encoding="utf-8",
    )
    legacy_receipt = verify_repository_cbom_cnsa2(tmp_path)
    assert legacy_receipt.compliant is False
    assert legacy_receipt.banned_count >= 1
