"""Behavioral & adversarial falsification tests for EM-2 / #8780 PQC rollover drift gate."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.depot.trust_chain_krl import (
    TrustChainPolicy,
    check_pqc_rollover_drift,
    check_trust_chain_and_krl,
)
from fractalpus.enterprise_cells import pqc_rollover_drift_gate as drift_mod
from fractalpus.enterprise_cells.pqc_rollover_drift_gate import (
    PQC_DRIFT_SCHEMA_VERSION,
    PqcRolloverPolicy,
    audit_pqc_rollover_drift,
)

FIXED_NOW = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

DEPRECATED_ALGS: tuple[str, ...] = (
    "ed25519",
    "p-256",
    "ecdsa-p256",
    "ecdsa_p256",
    "sha1",
    "sha-1",
    "md5",
    "rsa-1024",
    "rsa-2048",
)


def _compliant_manifest() -> dict[str, Any]:
    return {
        "schema_version": "cbom.v1",
        "key_id": "cnsa-root-2026",
        "signature_alg": "ML-DSA-87",
        "backup_alg": "SLH-DSA",
        "digest_alg": "SHA-384",
        "key_epoch": {
            "not_before": "2026-01-01T00:00:00Z",
            "not_after": "2027-01-01T00:00:00Z",
            "expires_at": "2027-01-01T00:00:00Z",
            "next_rotation_at": "2026-12-01T00:00:00Z",
        },
        "cbom": {
            "components": [
                {"name": "signer", "algorithm": "ML-DSA-87"},
                {"name": "hash", "algorithm": "SHA-384"},
                {"name": "archive-sig", "algorithm": "SLH-DSA"},
            ]
        },
    }


def test_cnsa2_compliant_manifest_passes() -> None:
    report = audit_pqc_rollover_drift(_compliant_manifest(), now=FIXED_NOW)

    assert report.passed is True
    assert report.drift_findings == []
    assert report.deprecated_hits == []
    assert report.expired_keys == []
    assert report.missing_required_pqc == []
    assert set(report.approved_primitives) == {"ml-dsa-87", "sha-384", "slh-dsa"}


@pytest.mark.parametrize("alg", DEPRECATED_ALGS)
def test_deprecated_classical_algorithms_fail_closed_direct_and_mixed_case(alg: str) -> None:
    variants = (alg, alg.upper(), alg.title())
    for variant in variants:
        manifest = _compliant_manifest()
        manifest["signature_alg"] = variant

        report = audit_pqc_rollover_drift(manifest, now=FIXED_NOW)

        assert report.passed is False, f"Expected fail-closed for {variant!r}"
        expected_prefix = f"deprecated_crypto:{alg}:"
        assert any(
            code.startswith(expected_prefix) for code in report.deprecated_hits
        ), f"Missing {expected_prefix} in {report.deprecated_hits}"
        assert any(code.startswith(expected_prefix) for code in report.drift_findings)


@pytest.mark.parametrize("alg", DEPRECATED_ALGS)
def test_deprecated_classical_algorithms_fail_closed_deeply_nested(alg: str) -> None:
    manifest = _compliant_manifest()
    manifest["cbom"]["components"].append(
        {
            "name": "nested-bundle",
            "layers": [
                ("ok-layer", {"alg": "ML-DSA-87"}),
                {
                    "fallback": {
                        "algorithms": {alg.upper()},
                    }
                },
            ],
        }
    )

    report = audit_pqc_rollover_drift(manifest, now=FIXED_NOW)

    assert report.passed is False
    expected_prefix = f"deprecated_crypto:{alg}:"
    assert any(code.startswith(expected_prefix) for code in report.deprecated_hits)
    assert any(
        code.startswith(expected_prefix) and "cbom.components" in code
        for code in report.drift_findings
    )


def test_key_rotation_epoch_failures_and_invalid_manifests() -> None:
    # Expired not_after
    m_not_after = _compliant_manifest()
    m_not_after["key_epochs"] = {
        "key-exp-na": {"not_before": "2025-01-01T00:00:00Z", "not_after": "2026-06-01T00:00:00Z"}
    }
    r_not_after = audit_pqc_rollover_drift(m_not_after, now=FIXED_NOW)
    assert r_not_after.passed is False
    assert "key_epoch_expired:key-exp-na" in r_not_after.drift_findings
    assert "key-exp-na" in r_not_after.expired_keys

    # Expired expires_at
    m_expires = _compliant_manifest()
    m_expires["key_epochs"] = {
        "key-exp-at": {"not_before": "2025-01-01T00:00:00Z", "expires_at": "2026-06-14T23:59:59Z"}
    }
    r_expires = audit_pqc_rollover_drift(m_expires, now=FIXED_NOW)
    assert r_expires.passed is False
    assert "key_epoch_expired:key-exp-at" in r_expires.drift_findings
    assert "key-exp-at" in r_expires.expired_keys

    # Overdue next_rotation_at
    m_overdue = _compliant_manifest()
    m_overdue["key_epochs"] = {
        "key-overdue": {
            "not_before": "2025-01-01T00:00:00Z",
            "next_rotation_at": "2026-06-10T00:00:00Z",
        }
    }
    r_overdue = audit_pqc_rollover_drift(m_overdue, now=FIXED_NOW)
    assert r_overdue.passed is False
    assert "key_epoch_overdue:key-overdue" in r_overdue.drift_findings
    assert "key-overdue" in r_overdue.expired_keys

    # Future not_before
    m_future = _compliant_manifest()
    m_future["key_epochs"] = {
        "key-future": {"not_before": "2026-07-01T00:00:00Z", "not_after": "2027-07-01T00:00:00Z"}
    }
    r_future = audit_pqc_rollover_drift(m_future, now=FIXED_NOW)
    assert r_future.passed is False
    assert "key_epoch_not_yet_valid:key-future" in r_future.drift_findings

    # Invalid / unparseable ISO timestamp
    m_invalid_ts = _compliant_manifest()
    m_invalid_ts["key_epochs"] = {"key-bad-ts": {"not_after": "not-a-timestamp"}}
    r_invalid_ts = audit_pqc_rollover_drift(m_invalid_ts, now=FIXED_NOW)
    assert r_invalid_ts.passed is False
    assert "key_epoch_invalid:key-bad-ts" in r_invalid_ts.drift_findings

    # Non-mapping manifests
    for bad_manifest in (["list-item"], "string-manifest", None):
        r_bad = audit_pqc_rollover_drift(bad_manifest, now=FIXED_NOW)
        assert r_bad.passed is False
        assert "manifest_invalid" in r_bad.drift_findings


def test_zero_false_positives_on_approved_modern_primitives() -> None:
    manifest = {
        "primitives": [
            "sha-384",
            "SHA-384",
            "ML-DSA-87",
            "SLH-DSA",
            "SLH-DSA-SHA2-256s",
            "SHA-512",
            "AES-256",
            "ML-KEM-1024",
        ],
        "key_id": "modern-key-01",
        "key_epoch": {
            "not_before": "2026-01-01T00:00:00Z",
            "not_after": "2027-01-01T00:00:00Z",
        },
    }

    report = audit_pqc_rollover_drift(manifest, now=FIXED_NOW)

    assert report.passed is True
    assert report.drift_findings == []
    assert report.deprecated_hits == []
    assert report.expired_keys == []


def test_trust_chain_krl_integration_and_backwards_compatibility() -> None:
    compliant_payload = _compliant_manifest()
    policy_enforced = TrustChainPolicy(enforce_pqc_drift_gate=True)

    # Enforced gate passes on compliant payload
    ok_res = check_trust_chain_and_krl(
        compliant_payload, policy=policy_enforced, now=FIXED_NOW
    )
    assert ok_res.ok is True
    assert ok_res.reason == "ok"
    assert ok_res.errors == ()

    # Enforced gate fails closed on deprecated crypto in payload
    bad_payload = _compliant_manifest()
    bad_payload["signature_alg"] = "ed25519"
    fail_crypto = check_trust_chain_and_krl(
        bad_payload, policy=policy_enforced, now=FIXED_NOW
    )
    assert fail_crypto.ok is False
    assert fail_crypto.reason == "pqc_drift_detected"
    assert len(fail_crypto.errors) > 0
    assert any(err.startswith("deprecated_crypto:ed25519:") for err in fail_crypto.errors)

    # Enforced gate fails closed on expired rotation epoch in pqc_manifest
    expired_manifest = _compliant_manifest()
    expired_manifest["key_epochs"] = {
        "krl-rot-9": {
            "not_before": "2025-01-01T00:00:00Z",
            "next_rotation_at": "2026-05-01T00:00:00Z",
        }
    }
    fail_epoch = check_trust_chain_and_krl(
        compliant_payload,
        pqc_manifest=expired_manifest,
        policy=policy_enforced,
        now=FIXED_NOW,
    )
    assert fail_epoch.ok is False
    assert fail_epoch.reason == "pqc_drift_detected"
    assert "key_epoch_overdue:krl-rot-9" in fail_epoch.errors

    # Default TrustChainPolicy() preserves backwards compatibility for ed25519
    compat_res = check_trust_chain_and_krl(
        {"key_id": "legacy-key", "signature_alg": "ed25519"},
        policy=TrustChainPolicy(),
        now=FIXED_NOW,
    )
    assert compat_res.ok is True
    assert compat_res.reason == "ok"

    # Exported helper check_pqc_rollover_drift matches audit_pqc_rollover_drift
    helper_report = check_pqc_rollover_drift(compliant_payload, now=FIXED_NOW)
    direct_report = audit_pqc_rollover_drift(compliant_payload, now=FIXED_NOW)
    assert helper_report.to_dict() == direct_report.to_dict()


def test_receipt_serialization_and_atomic_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt_file = tmp_path / "receipts" / "pqc_drift.json"
    calls: list[tuple[Path, dict[str, Any]]] = []
    real_atomic_write_json = drift_mod.atomic_write_json

    def _spy_atomic_write_json(path: Path, data: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append((Path(path), dict(data)))
        return real_atomic_write_json(path, data, *args, **kwargs)

    monkeypatch.setattr(drift_mod, "atomic_write_json", _spy_atomic_write_json)

    report = audit_pqc_rollover_drift(
        _compliant_manifest(),
        now=FIXED_NOW,
        receipt_path=receipt_file,
    )
    as_dict = report.to_dict()

    expected_keys = {
        "schema_version",
        "passed",
        "drift_findings",
        "deprecated_hits",
        "expired_keys",
        "missing_required_pqc",
        "approved_primitives",
        "checked_at",
        "summary",
        "receipt_sha256",
        "receipt_path",
    }
    assert expected_keys.issubset(as_dict.keys())
    assert as_dict["schema_version"] == PQC_DRIFT_SCHEMA_VERSION
    assert as_dict["receipt_path"] == str(receipt_file)
    assert isinstance(as_dict["receipt_sha256"], str) and len(as_dict["receipt_sha256"]) == 64

    assert len(calls) == 1
    assert calls[0][0] == receipt_file
    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted == as_dict


def test_require_approved_pqc_fails_closed_when_missing() -> None:
    incomplete_manifest = {
        "key_id": "partial-pqc",
        "signature_alg": "ML-DSA-87",
        "digest_alg": "SHA-384",
        "key_epoch": {
            "not_before": "2026-01-01T00:00:00Z",
            "not_after": "2027-01-01T00:00:00Z",
        },
    }
    policy = PqcRolloverPolicy(require_approved_pqc=True)

    report = audit_pqc_rollover_drift(incomplete_manifest, now=FIXED_NOW, policy=policy)

    assert report.passed is False
    assert "slh-dsa" in report.missing_required_pqc
    assert "missing_required_pqc:slh-dsa" in report.drift_findings
