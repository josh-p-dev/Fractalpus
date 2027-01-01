"""Behavioral & adversarial falsification tests for FN-1 / #8983 PQC deprecation auditor."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.enterprise_cells import pqc_deprecation_auditor as dep_mod
from fractalpus.enterprise_cells.pqc_deprecation_auditor import (
    PQC_DEPRECATION_SCHEMA_VERSION,
    CryptoUsageRecord,
    PQCDeprecationAuditReport,
    PQCDeprecationViolation,
    audit_pqc_algorithm_deprecation,
    persist_deprecation_audit_receipt,
)
from fractalpus.enterprise_cells.pqc_key_lifecycle_auditor import (
    PQCKeyRecord,
    audit_key_records_deprecation,
)

FIXED_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_schema_version_and_approved_pqc_records_pass() -> None:
    assert PQC_DEPRECATION_SCHEMA_VERSION == "fractalpus.pqc.deprecation_audit.v1"

    records = [
        CryptoUsageRecord(
            component_id="signer-primary",
            algorithm="ML-DSA-87",
            digest_algorithm="SHA-384",
            repo="fractalpus",
            file_path="fractalpus/signing/primary.py",
            usage_context="artifact_signing",
        ),
        CryptoUsageRecord.from_mapping(
            {
                "component_id": "signer-archive",
                "algorithm": "SLH-DSA",
                "digest_algorithm": "SHA-512",
                "repo": "fractalpus",
                "file_path": "fractalpus/signing/archive.py",
                "usage_context": "long_term_archive",
            }
        ),
        {
            "component_id": "signer-fips205-256s",
            "algorithm": "SLH-DSA-SHA2-256s",
            "digest_algorithm": "SHA-512",
        },
        {
            "component_id": "signer-fips205-128f",
            "algorithm": "SLH-DSA-SHA2-128f",
            "digest_algorithm": "SHA-384",
        },
    ]

    report = audit_pqc_algorithm_deprecation(records, now=FIXED_NOW)

    assert isinstance(report, PQCDeprecationAuditReport)
    assert report.schema_version == PQC_DEPRECATION_SCHEMA_VERSION
    assert report.compliant is True
    assert report.checked_count == 4
    assert list(report.compliant_components) == [
        "signer-primary",
        "signer-archive",
        "signer-fips205-256s",
        "signer-fips205-128f",
    ]
    assert tuple(report.violations) == ()
    assert bytes.fromhex(report.receipt_sha256)
    assert report.receipt_path is None

    payload = report.to_dict()
    assert payload["schema_version"] == PQC_DEPRECATION_SCHEMA_VERSION
    assert payload["compliant"] is True
    assert payload["checked_count"] == 4
    assert payload["violations"] == []


@pytest.mark.parametrize(
    "deprecated_algo",
    [
        "Ed25519",
        "P-256",
        "ECDSA-P256",
        "RSA-1024",
        "RSA-2048",
        "RSA-3072",
        "RSA-4096",
        "SHA-1",
        "MD5",
    ],
)
def test_deprecated_signing_algorithms_fail_closed_with_pqc_guidance(deprecated_algo: str) -> None:
    component_id = f"legacy-signer-{deprecated_algo.lower()}"
    records = [
        CryptoUsageRecord(
            component_id="approved-control",
            algorithm="ML-DSA-87",
            digest_algorithm="SHA-384",
        ),
        CryptoUsageRecord(
            component_id=component_id,
            algorithm=deprecated_algo,
            digest_algorithm="SHA-384",
            repo="fractalpus",
            file_path="legacy/signer.py",
        ),
    ]

    report = audit_pqc_algorithm_deprecation(records, now=FIXED_NOW)

    assert report.compliant is False
    assert report.checked_count == 2
    assert list(report.compliant_components) == ["approved-control"]
    assert len(report.violations) == 1

    violation = report.violations[0]
    assert isinstance(violation, PQCDeprecationViolation)
    assert violation.component_id == component_id
    assert violation.algorithm == deprecated_algo
    assert violation.severity == "error"
    assert violation.field == "algorithm"
    assert "ML-DSA-87" in violation.recommended_replacement or "SLH-DSA" in violation.recommended_replacement

    v_dict = violation.to_dict()
    assert v_dict["component_id"] == component_id
    assert v_dict["algorithm"] == deprecated_algo
    assert v_dict["recommended_replacement"] == violation.recommended_replacement


@pytest.mark.parametrize("weak_digest", ["SHA-1", "SHA1", "MD5"])
def test_weak_digest_algorithms_fail_closed_with_sha384_or_sha512_guidance(weak_digest: str) -> None:
    component_id = f"weak-digest-{weak_digest.lower()}"
    records = [
        CryptoUsageRecord(
            component_id=component_id,
            algorithm="ML-DSA-87",
            digest_algorithm=weak_digest,
        )
    ]

    report = audit_pqc_algorithm_deprecation(records, now=FIXED_NOW, require_digest=True)

    assert report.compliant is False
    assert report.checked_count == 1
    assert list(report.compliant_components) == []
    assert len(report.violations) == 1

    violation = report.violations[0]
    assert violation.component_id == component_id
    assert violation.severity == "error"
    assert violation.field == "digest_algorithm"
    assert "SHA-384" in violation.recommended_replacement or "SHA-512" in violation.recommended_replacement


def test_unknown_algorithms_and_malformed_records_fail_closed() -> None:
    records: list[Any] = [
        CryptoUsageRecord(
            component_id="unknown-signer",
            algorithm="QUANTUM-MYSTERY-99",
            digest_algorithm="SHA-384",
        ),
        CryptoUsageRecord(
            component_id="unknown-digest",
            algorithm="ML-DSA-87",
            digest_algorithm="ROT13-HASH",
        ),
        {
            "component_id": "missing-algorithm",
            "digest_algorithm": "SHA-384",
        },
        "not-a-record",
    ]

    report = audit_pqc_algorithm_deprecation(records, now=FIXED_NOW, require_digest=True)

    assert report.compliant is False
    assert report.checked_count == 4
    assert list(report.compliant_components) == []
    assert len(report.violations) >= 4
    violating_ids = {v.component_id for v in report.violations}
    assert "unknown-signer" in violating_ids
    assert "unknown-digest" in violating_ids
    assert "missing-algorithm" in violating_ids


def test_from_mapping_rejects_missing_required_fields() -> None:
    with pytest.raises(ValueError):
        CryptoUsageRecord.from_mapping({"algorithm": "ML-DSA-87"})

    with pytest.raises(ValueError):
        CryptoUsageRecord.from_mapping({"component_id": "comp-1"})


def test_wiring_through_pqc_key_lifecycle_auditor_compliant_and_noncompliant() -> None:
    compliant_keys = [
        PQCKeyRecord(
            key_id="mldsa-lifecycle-ok",
            algorithm="ML-DSA-87",
            digest_algorithm="SHA-384",
            expires_at="2027-01-01T00:00:00Z",
        ),
        {
            "key_id": "slhdsa-lifecycle-ok",
            "algorithm": "SLH-DSA-SHA2-256s",
            "digest_algorithm": "SHA-512",
            "expires_at": "2027-06-01T00:00:00Z",
        },
    ]

    ok_report = audit_key_records_deprecation(compliant_keys, now=FIXED_NOW)
    assert ok_report.compliant is True
    assert tuple(ok_report.violations) == ()
    assert ok_report.checked_count == 2
    assert set(ok_report.compliant_components) == {"mldsa-lifecycle-ok", "slhdsa-lifecycle-ok"}

    mixed_keys = [
        PQCKeyRecord(
            key_id="mldsa-keep",
            algorithm="ML-DSA-87",
            digest_algorithm="SHA-384",
        ),
        PQCKeyRecord(
            key_id="legacy-rsa-key",
            algorithm="RSA-2048",
            digest_algorithm="SHA-384",
        ),
        {
            "key_id": "weak-digest-key",
            "algorithm": "SLH-DSA",
            "digest_algorithm": "SHA-1",
        },
    ]

    bad_report = audit_key_records_deprecation(mixed_keys, now=FIXED_NOW)
    assert bad_report.compliant is False
    assert list(bad_report.compliant_components) == ["mldsa-keep"]
    violating_ids = {v.component_id for v in bad_report.violations}
    assert violating_ids == {"legacy-rsa-key", "weak-digest-key"}


def test_persist_deprecation_audit_receipt_uses_atomic_write_json_utf8_no_bom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, dict[str, Any]]] = []
    real_atomic_write_json = dep_mod.atomic_write_json

    def spy_atomic_write_json(path: Path, payload: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        calls.append((Path(path), payload))
        return real_atomic_write_json(path, payload, *args, **kwargs)

    monkeypatch.setattr(dep_mod, "atomic_write_json", spy_atomic_write_json)

    receipt_path = tmp_path / "pqc_deprecation_receipt.json"
    report = audit_pqc_algorithm_deprecation(
        [
            CryptoUsageRecord(
                component_id="signer-01",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
            )
        ],
        now=FIXED_NOW,
    )

    written_path = persist_deprecation_audit_receipt(report, receipt_path)

    assert written_path == receipt_path
    assert len(calls) == 1
    assert calls[0][0] == receipt_path
    assert calls[0][1]["schema_version"] == PQC_DEPRECATION_SCHEMA_VERSION
    assert calls[0][1]["compliant"] is True

    raw_bytes = receipt_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw_bytes.decode("utf-8"))
    assert parsed["schema_version"] == PQC_DEPRECATION_SCHEMA_VERSION
    assert parsed["receipt_sha256"] == report.receipt_sha256
