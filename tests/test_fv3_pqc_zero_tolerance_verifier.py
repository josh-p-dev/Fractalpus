"""Behavioral & adversarial falsification tests for FV-3 / #9042 PQC zero-tolerance verifier."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from fractalpus.enterprise_cells.pqc_deprecation_auditor import (
    CryptoUsageRecord,
    verify_release_pqc_zero_tolerance,
)
from fractalpus.enterprise_cells.pqc_zero_tolerance_verifier import (
    PQC_ZERO_TOLERANCE_SCHEMA_VERSION,
    PQCReleasePosture,
    PQCSigningKeyRecord,
    PQCZeroToleranceReceipt,
    verify_pqc_zero_tolerance,
)

FIXED_NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
FRESH_ROTATED_AT = (FIXED_NOW - timedelta(days=5)).isoformat()
FUTURE_EXPIRES_AT = (FIXED_NOW + timedelta(days=85)).isoformat()


def _independent_sha384(receipt: PQCZeroToleranceReceipt) -> str:
    payload = receipt.to_dict()
    payload.pop("receipt_sha384", None)
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def test_clean_fips_204_205_sha384_posture_passes_with_canonical_sha384_receipt() -> None:
    posture = PQCReleasePosture(
        release_id="rel-2026-07-01",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id="key-mldsa87-primary",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
                rotated_at=FRESH_ROTATED_AT,
                expires_at=FUTURE_EXPIRES_AT,
            ),
            {
                "key_id": "key-slhdsa-archive",
                "algorithm": "SLH-DSA-SHA2-256s",
                "digest_algorithm": "SHA-384",
                "rotated_at": FRESH_ROTATED_AT,
                "expires_at": FUTURE_EXPIRES_AT,
            },
        ),
        crypto_records=(
            CryptoUsageRecord(
                component_id="envelope-signer",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
            ),
        ),
    )

    receipt = verify_pqc_zero_tolerance(
        posture,
        now=FIXED_NOW,
        max_key_age_seconds=30 * 86400,
    )

    assert isinstance(receipt, PQCZeroToleranceReceipt)
    assert receipt.schema_version == PQC_ZERO_TOLERANCE_SCHEMA_VERSION
    assert receipt.release_id == "rel-2026-07-01"
    assert receipt.zero_tolerance_passed is True
    assert receipt.checked_key_count == 2
    assert receipt.checked_record_count == 1
    assert receipt.offending_key_ids == ()
    assert receipt.offending_algorithms == ()
    assert receipt.violations == ()
    assert bytes.fromhex(receipt.receipt_sha384)
    assert len(bytes.fromhex(receipt.receipt_sha384)) == hashlib.sha384().digest_size
    assert receipt.receipt_sha384 == _independent_sha384(receipt)


@pytest.mark.parametrize(
    "deprecated_alg",
    [
        "Ed25519",
        "P-256",
        "ECDSA-P256",
        "RSA-2048",
        "RSA-8192",
        "SHA-1",
        "MD5",
    ],
)
def test_deprecated_signing_algorithms_fail_closed(deprecated_alg: str) -> None:
    bad_key_id = f"legacy-key-{deprecated_alg.lower()}"
    posture = PQCReleasePosture(
        release_id="rel-deprecated-alg",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id="good-mldsa-key",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
                rotated_at=FRESH_ROTATED_AT,
                expires_at=FUTURE_EXPIRES_AT,
            ),
            PQCSigningKeyRecord(
                key_id=bad_key_id,
                algorithm=deprecated_alg,
                digest_algorithm="SHA-384",
                rotated_at=FRESH_ROTATED_AT,
                expires_at=FUTURE_EXPIRES_AT,
            ),
        ),
    )

    receipt = verify_pqc_zero_tolerance(posture, now=FIXED_NOW)

    assert receipt.zero_tolerance_passed is False
    assert bad_key_id in receipt.offending_key_ids
    assert "good-mldsa-key" not in receipt.offending_key_ids
    assert deprecated_alg in receipt.offending_algorithms
    assert receipt.receipt_sha384 == _independent_sha384(receipt)
    assert any(
        v["target_id"] == bad_key_id and v["algorithm"] == deprecated_alg
        for v in receipt.violations
    )


@pytest.mark.parametrize("weak_digest", ["SHA-1", "SHA1", "MD5"])
def test_deprecated_digest_on_valid_mldsa87_key_fails_closed(weak_digest: str) -> None:
    bad_key_id = f"weak-digest-{weak_digest.lower()}"
    posture = PQCReleasePosture(
        release_id="rel-weak-digest",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id=bad_key_id,
                algorithm="ML-DSA-87",
                digest_algorithm=weak_digest,
                rotated_at=FRESH_ROTATED_AT,
                expires_at=FUTURE_EXPIRES_AT,
            ),
        ),
    )

    receipt = verify_pqc_zero_tolerance(posture, now=FIXED_NOW)

    assert receipt.zero_tolerance_passed is False
    assert bad_key_id in receipt.offending_key_ids
    assert weak_digest in receipt.offending_algorithms
    assert any(
        v["target_id"] == bad_key_id
        and v["field"] == "digest_algorithm"
        and "digest_deprecated" in v["reason"]
        for v in receipt.violations
    )


def test_unknown_algorithm_and_digest_fail_closed() -> None:
    posture = PQCReleasePosture(
        release_id="rel-unknown",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id="unknown-alg-key",
                algorithm="MYSTERY-SIG-9",
                digest_algorithm="CUSTOM-HASH-1",
                rotated_at=FRESH_ROTATED_AT,
                expires_at=FUTURE_EXPIRES_AT,
            ),
        ),
    )

    receipt = verify_pqc_zero_tolerance(posture, now=FIXED_NOW)

    assert receipt.zero_tolerance_passed is False
    assert "unknown-alg-key" in receipt.offending_key_ids
    assert "MYSTERY-SIG-9" in receipt.offending_algorithms
    assert "CUSTOM-HASH-1" in receipt.offending_algorithms
    reasons = {v["reason"] for v in receipt.violations}
    assert "algorithm_unapproved" in reasons
    assert "digest_unapproved" in reasons


def test_expired_signing_key_fails_closed() -> None:
    expired_at = (FIXED_NOW - timedelta(seconds=1)).isoformat()
    posture = PQCReleasePosture(
        release_id="rel-expired-key",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id="expired-mldsa-key",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
                rotated_at=(FIXED_NOW - timedelta(days=10)).isoformat(),
                expires_at=expired_at,
            ),
        ),
    )

    receipt = verify_pqc_zero_tolerance(posture, now=FIXED_NOW)

    assert receipt.zero_tolerance_passed is False
    assert "expired-mldsa-key" in receipt.offending_key_ids
    assert any(
        v["target_id"] == "expired-mldsa-key" and v["reason"] == "key_expired"
        for v in receipt.violations
    )


def test_overdue_rotation_policy_and_per_key_ceiling_fail_closed() -> None:
    stale_rotated_at = (FIXED_NOW - timedelta(days=40)).isoformat()
    posture = PQCReleasePosture(
        release_id="rel-overdue",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id="overdue-policy-key",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
                rotated_at=stale_rotated_at,
                expires_at=FUTURE_EXPIRES_AT,
            ),
            PQCSigningKeyRecord(
                key_id="overdue-per-key",
                algorithm="SLH-DSA",
                digest_algorithm="SHA-384",
                rotated_at=(FIXED_NOW - timedelta(days=10)).isoformat(),
                expires_at=FUTURE_EXPIRES_AT,
                max_rotation_age_seconds=7 * 86400,
            ),
        ),
    )

    receipt = verify_pqc_zero_tolerance(
        posture,
        now=FIXED_NOW,
        max_key_age_seconds=30 * 86400,
    )

    assert receipt.zero_tolerance_passed is False
    assert set(receipt.offending_key_ids) == {"overdue-policy-key", "overdue-per-key"}
    assert all(v["reason"] == "key_rotation_overdue" for v in receipt.violations)


@pytest.mark.parametrize(
    "bad_posture",
    [
        {"release_id": "rel-empty-keys", "signing_keys": []},
        {"release_id": "rel-bad-entry", "signing_keys": ["not-a-key-mapping"]},
        {
            "release_id": "rel-bad-timestamp",
            "signing_keys": [
                {
                    "key_id": "bad-ts-key",
                    "algorithm": "ML-DSA-87",
                    "digest_algorithm": "SHA-384",
                    "rotated_at": "not-a-real-timestamp",
                    "expires_at": FUTURE_EXPIRES_AT,
                }
            ],
        },
        "completely-malformed",
    ],
)
def test_empty_malformed_and_unparseable_postures_fail_closed(bad_posture: Any) -> None:
    receipt = verify_pqc_zero_tolerance(bad_posture, now=FIXED_NOW)

    assert receipt.zero_tolerance_passed is False
    assert len(receipt.violations) >= 1
    assert receipt.receipt_sha384 == _independent_sha384(receipt)


def test_deprecated_crypto_record_component_id_fails_closed() -> None:
    posture = PQCReleasePosture(
        release_id="rel-bad-crypto-record",
        signing_keys=(
            PQCSigningKeyRecord(
                key_id="good-key",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
                rotated_at=FRESH_ROTATED_AT,
                expires_at=FUTURE_EXPIRES_AT,
            ),
        ),
        crypto_records=(
            {
                "component_id": "legacy-bus-component",
                "algorithm": "Ed25519",
                "digest_algorithm": "SHA-384",
            },
        ),
    )

    receipt = verify_pqc_zero_tolerance(posture, now=FIXED_NOW)

    assert receipt.zero_tolerance_passed is False
    assert "legacy-bus-component" in receipt.offending_key_ids
    assert "Ed25519" in receipt.offending_algorithms


def test_wiring_through_pqc_deprecation_auditor_end_to_end() -> None:
    posture = {
        "release_id": "rel-wired-e2e",
        "signing_keys": [
            {
                "key_id": "wired-mldsa-key",
                "algorithm": "ML-DSA-87",
                "digest_algorithm": "SHA-384",
                "rotated_at": FRESH_ROTATED_AT,
                "expires_at": FUTURE_EXPIRES_AT,
            }
        ],
    }

    receipt = verify_release_pqc_zero_tolerance(
        posture,
        now=FIXED_NOW,
        max_key_age_seconds=30 * 86400,
    )

    assert isinstance(receipt, PQCZeroToleranceReceipt)
    assert receipt.zero_tolerance_passed is True
    assert receipt.release_id == "rel-wired-e2e"
    assert receipt.receipt_sha384 == _independent_sha384(receipt)
