"""Behavioral & adversarial falsification tests for FH-1 / #8945 PQC key lifecycle auditor."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.enterprise_cells import pqc_key_lifecycle_auditor as auditor_mod
from fractalpus.enterprise_cells.pqc_key_lifecycle_auditor import (
    PQC_KEY_LIFECYCLE_SCHEMA_VERSION,
    PQCKeyRecord,
    audit_pqc_key_lifecycle,
)
from fractalpus.enterprise_cells.pqc_rollover_drift_gate import (
    audit_pqc_key_schedule,
    audit_pqc_rollover_drift,
)

FIXED_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_healthy_pqc_keys_outside_warning_window() -> None:
    records = [
        PQCKeyRecord(
            key_id="mldsa-primary-01",
            algorithm="ML-DSA-87",
            digest_algorithm="SHA-384",
            created_at="2026-01-01T00:00:00Z",
            expires_at="2027-01-01T00:00:00Z",
            next_rotation_at="2026-12-01T00:00:00Z",
            warning_lead_days=14,
            role="signing",
        ),
        {
            "key_id": "slhdsa-archive-01",
            "algorithm": "SLH-DSA",
            "digest_algorithm": "SHA-512",
            "not_after": "2027-06-01T00:00:00Z",
        },
        {
            "key_id": "slhdsa-fips205-01",
            "algorithm": "SLH-DSA-SHA2-256s",
            "digest_algorithm": "SHA-384",
            "created_at": "2026-06-01T00:00:00Z",
            "rotation_cadence_days": 90,
            "warning_lead_days": 14,
        },
    ]

    report = audit_pqc_key_lifecycle(records, now=FIXED_NOW)

    assert report.compliant is True
    assert report.healthy_keys == ["mldsa-primary-01", "slhdsa-archive-01", "slhdsa-fips205-01"]
    assert report.rotation_due_keys == []
    assert report.expired_keys == []
    assert report.rejected_keys == []
    assert report.key_statuses == {
        "mldsa-primary-01": "healthy",
        "slhdsa-archive-01": "healthy",
        "slhdsa-fips205-01": "healthy",
    }
    assert report.findings == []


def test_rotation_due_keys_inside_warning_window_remain_compliant() -> None:
    records = [
        PQCKeyRecord(
            key_id="mldsa-due-soon",
            algorithm="ML-DSA-87",
            digest_algorithm="SHA-384",
            expires_at="2026-06-25T12:00:00Z",
            warning_lead_days=14,
        ),
        PQCKeyRecord(
            key_id="slhdsa-next-rot-soon",
            algorithm="SLH-DSA",
            digest_algorithm="SHA-384",
            next_rotation_at="2026-06-20T00:00:00Z",
            warning_lead_days=10,
        ),
    ]

    report = audit_pqc_key_lifecycle(records, now=FIXED_NOW)

    assert report.compliant is True
    assert report.rotation_due_keys == ["mldsa-due-soon", "slhdsa-next-rot-soon"]
    assert report.expired_keys == []
    assert report.rejected_keys == []
    assert report.key_statuses["mldsa-due-soon"] == "rotation_due"
    assert report.key_statuses["slhdsa-next-rot-soon"] == "rotation_due"
    assert "key_rotation_due:mldsa-due-soon" in report.findings
    assert "key_rotation_due:slhdsa-next-rot-soon" in report.findings


def test_expired_keys_via_expires_next_rotation_and_cadence_fallback() -> None:
    records = [
        {
            "key_id": "exp-by-date",
            "algorithm": "ML-DSA-87",
            "digest_algorithm": "SHA-384",
            "expires_at": "2026-06-14T23:59:59Z",
        },
        {
            "key_id": "exp-by-next-rot",
            "algorithm": "SLH-DSA",
            "digest_algorithm": "SHA-384",
            "next_rotation_at": "2026-06-10T00:00:00Z",
        },
        {
            "key_id": "exp-by-cadence",
            "algorithm": "ML-DSA-87",
            "digest_algorithm": "SHA-384",
            "last_rotated_at": "2026-01-01T00:00:00Z",
            "rotation_cadence_days": 90,
        },
    ]

    report = audit_pqc_key_lifecycle(records, now=FIXED_NOW)

    assert report.compliant is False
    assert report.expired_keys == ["exp-by-date", "exp-by-next-rot", "exp-by-cadence"]
    assert all(report.key_statuses[k] == "expired" for k in report.expired_keys)
    assert "key_expired:exp-by-date" in report.findings
    assert "key_expired:exp-by-next-rot" in report.findings
    assert "key_expired:exp-by-cadence" in report.findings


@pytest.mark.parametrize("bad_alg", ["ed25519", "rsa-2048", "p-256", "sha-1", "md5"])
def test_deprecated_classical_signing_algorithm_rejected(bad_alg: str) -> None:
    key_id = f"bad-sig-{bad_alg}"
    report = audit_pqc_key_lifecycle(
        [
            {
                "key_id": key_id,
                "algorithm": bad_alg,
                "digest_algorithm": "SHA-384",
                "expires_at": "2027-01-01T00:00:00Z",
            }
        ],
        now=FIXED_NOW,
    )

    assert report.compliant is False
    assert report.rejected_keys == [key_id]
    assert any(f"key_algorithm_deprecated:{key_id}:" in f for f in report.findings)


@pytest.mark.parametrize("bad_digest", ["sha-1", "sha1", "md5"])
def test_weak_digest_algorithm_rejected(bad_digest: str) -> None:
    key_id = f"bad-dig-{bad_digest}"
    report = audit_pqc_key_lifecycle(
        [
            {
                "key_id": key_id,
                "algorithm": "ML-DSA-87",
                "digest_algorithm": bad_digest,
                "expires_at": "2027-01-01T00:00:00Z",
            }
        ],
        now=FIXED_NOW,
    )

    assert report.compliant is False
    assert report.rejected_keys == [key_id]
    assert any(f"key_digest_deprecated:{key_id}:" in f for f in report.findings)


def test_malformed_records_and_invalid_timestamps_fail_closed() -> None:
    records: list[Any] = [
        "not-a-mapping",
        {"key_id": "missing-alg"},
        {
            "key_id": "bad-ts-key",
            "algorithm": "ML-DSA-87",
            "digest_algorithm": "SHA-384",
            "expires_at": "not-a-timestamp",
        },
        {
            "key_id": "neg-cadence",
            "algorithm": "ML-DSA-87",
            "digest_algorithm": "SHA-384",
            "rotation_cadence_days": -1,
        },
    ]

    report = audit_pqc_key_lifecycle(records, now=FIXED_NOW)

    assert report.compliant is False
    assert "record[0]" in report.rejected_keys
    assert "missing-alg" in report.rejected_keys
    assert "bad-ts-key" in report.rejected_keys
    assert "neg-cadence" in report.rejected_keys


def test_rollover_drift_gate_integration_with_pqc_keys() -> None:
    base_manifest: dict[str, Any] = {
        "schema_version": "cbom.v1",
        "signature_alg": "ML-DSA-87",
        "digest_alg": "SHA-384",
    }

    # Healthy
    m_healthy = dict(base_manifest)
    m_healthy["pqc_keys"] = [
        {
            "key_id": "gate-healthy-1",
            "algorithm": "ML-DSA-87",
            "digest_algorithm": "SHA-384",
            "expires_at": "2027-01-01T00:00:00Z",
        }
    ]
    r_healthy = audit_pqc_rollover_drift(m_healthy, now=FIXED_NOW)
    assert r_healthy.passed is True
    assert r_healthy.expired_keys == []

    # Rotation due
    m_due = dict(base_manifest)
    m_due["pqc_keys"] = [
        {
            "key_id": "gate-due-1",
            "algorithm": "SLH-DSA",
            "digest_algorithm": "SHA-384",
            "expires_at": "2026-06-22T00:00:00Z",
            "warning_lead_days": 14,
        }
    ]
    r_due = audit_pqc_rollover_drift(m_due, now=FIXED_NOW)
    assert "key_rotation_due:gate-due-1" in r_due.drift_findings

    # Expired
    m_exp = dict(base_manifest)
    m_exp["pqc_keys"] = [
        {
            "key_id": "gate-exp-1",
            "algorithm": "ML-DSA-87",
            "digest_algorithm": "SHA-384",
            "expires_at": "2026-06-01T00:00:00Z",
        }
    ]
    r_exp = audit_pqc_rollover_drift(m_exp, now=FIXED_NOW)
    assert r_exp.passed is False
    assert "gate-exp-1" in r_exp.expired_keys
    assert "key_expired:gate-exp-1" in r_exp.drift_findings

    # Weak classical
    m_weak = dict(base_manifest)
    m_weak["pqc_keys"] = [
        {
            "key_id": "gate-weak-1",
            "algorithm": "ed25519",
            "digest_algorithm": "SHA-384",
            "expires_at": "2027-01-01T00:00:00Z",
        }
    ]
    r_weak = audit_pqc_rollover_drift(m_weak, now=FIXED_NOW)
    assert r_weak.passed is False
    assert any("gate-weak-1" in f for f in r_weak.drift_findings)

    # Helper parity
    helper_report = audit_pqc_key_schedule(m_healthy["pqc_keys"], now=FIXED_NOW)
    direct_report = audit_pqc_key_lifecycle(m_healthy["pqc_keys"], now=FIXED_NOW)
    assert helper_report.to_dict() == direct_report.to_dict()


def test_receipt_serialization_and_atomic_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt_file = tmp_path / "receipts" / "key_lifecycle.json"
    calls: list[tuple[Path, dict[str, Any]]] = []
    real_atomic_write_json = auditor_mod.atomic_write_json

    def _spy_atomic_write_json(path: Path, data: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append((Path(path), dict(data)))
        return real_atomic_write_json(path, data, *args, **kwargs)

    monkeypatch.setattr(auditor_mod, "atomic_write_json", _spy_atomic_write_json)

    report = audit_pqc_key_lifecycle(
        [
            PQCKeyRecord(
                key_id="persist-key-1",
                algorithm="ML-DSA-87",
                digest_algorithm="SHA-384",
                expires_at="2027-01-01T00:00:00Z",
            )
        ],
        now=FIXED_NOW,
        receipt_path=receipt_file,
    )
    as_dict = report.to_dict()

    assert as_dict["schema_version"] == PQC_KEY_LIFECYCLE_SCHEMA_VERSION
    assert as_dict["receipt_path"] == str(receipt_file)
    assert isinstance(as_dict["receipt_sha256"], str) and len(as_dict["receipt_sha256"]) == 64
    assert len(calls) == 1
    assert calls[0][0] == receipt_file
    assert receipt_file.is_file()
    assert json.loads(receipt_file.read_text(encoding="utf-8")) == as_dict
