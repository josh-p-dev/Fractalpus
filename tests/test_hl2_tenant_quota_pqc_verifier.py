"""Adversarial tests for CNSA 2.0 SHA-384 tenant quota isolation verifier."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.security.tenant_quota_guardrails import (
    TenantQuotaGuardrails,
    TenantQuotaPolicy,
)
from fractalpus.security.tenant_quota_pqc_verifier import (
    ATTESTATION_SCHEMA_VERSION,
    DIGEST_ALGORITHM,
    TenantQuotaAttestationError,
    assert_tenant_isolation,
    build_isolation_receipt,
    verify_isolation_receipt,
    verify_tenant_isolation,
)


def _fixed_now() -> datetime:
    return datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _make_guardrails(tmp_path: Path) -> TenantQuotaGuardrails:
    ledger = tmp_path / "quota_ledger.json"
    return TenantQuotaGuardrails(
        ledger_path=ledger,
        policies=(
            TenantQuotaPolicy(
                tenant_id="tenant-noisy",
                daily_usd_limit=5.0,
                monthly_usd_limit=10.0,
            ),
            TenantQuotaPolicy(
                tenant_id="tenant-alpha",
                daily_usd_limit=50.0,
                monthly_usd_limit=200.0,
            ),
            TenantQuotaPolicy(
                tenant_id="tenant-beta",
                daily_usd_limit=30.0,
                monthly_usd_limit=120.0,
            ),
            TenantQuotaPolicy(
                tenant_id="tenant-gated",
                daily_usd_limit=100.0,
                monthly_usd_limit=500.0,
                requires_explicit_approval=True,
            ),
        ),
    )


def test_daily_exhaustion_isolates_noisy_tenant_and_preserves_siblings(
    tmp_path: Path,
) -> None:
    guardrails = _make_guardrails(tmp_path)
    now = _fixed_now()
    guardrails.record_spend("tenant-noisy", 4.0, now=now)
    guardrails.record_spend("tenant-alpha", 1.5, now=now)

    attestation = assert_tenant_isolation(
        guardrails,
        noisy_tenant_id="tenant-noisy",
        sibling_tenant_ids=("tenant-alpha", "tenant-beta"),
        probe_noisy_usd=2.0,
        probe_sibling_usd=5.0,
        now=now,
    )

    assert attestation.isolated is True
    assert attestation.noisy_tenant_blocked is True
    assert attestation.siblings_uninterrupted is True
    assert attestation.zero_cross_tenant_bleed is True
    assert attestation.anomalies == ()
    assert attestation.digest_algorithm == DIGEST_ALGORITHM
    assert attestation.schema_version == ATTESTATION_SCHEMA_VERSION
    assert len(attestation.digest_sha384) == 96

    assert guardrails.get_spend("tenant-noisy", now=now)["daily_usd"] == 4.0
    assert guardrails.get_spend("tenant-alpha", now=now)["daily_usd"] == 1.5
    assert guardrails.get_spend("tenant-beta", now=now)["daily_usd"] == 0.0


def test_approval_gate_blocks_noisy_tenant_without_bleed(tmp_path: Path) -> None:
    guardrails = _make_guardrails(tmp_path)
    now = _fixed_now()

    attestation = assert_tenant_isolation(
        guardrails,
        noisy_tenant_id="tenant-gated",
        sibling_tenant_ids=("tenant-alpha",),
        probe_noisy_usd=10.0,
        probe_sibling_usd=10.0,
        approved=False,
        now=now,
    )

    assert attestation.isolated is True
    assert attestation.noisy_tenant_blocked is True
    assert attestation.zero_cross_tenant_bleed is True


def test_receipt_generation_is_deterministic() -> None:
    now = _fixed_now()
    kwargs = {
        "tenant_id": "tenant-noisy",
        "sibling_tenant_ids": ("tenant-beta", "tenant-alpha"),
        "noisy_tenant_blocked": True,
        "siblings_uninterrupted": True,
        "zero_cross_tenant_bleed": True,
        "anomalies": (),
        "tenant_snapshots": {
            "tenant-noisy": {"daily_before_usd": 4.0, "daily_after_usd": 4.0},
            "tenant-alpha": {"daily_before_usd": 1.0, "daily_after_usd": 1.0},
        },
        "now": now,
    }
    first = build_isolation_receipt(**kwargs)
    second = build_isolation_receipt(**kwargs)
    assert first == second
    assert first["digest_sha384"] == second["digest_sha384"]
    verified = verify_isolation_receipt(first, expected_tenant_id="tenant-noisy")
    assert verified == first


def test_verify_rejects_tampered_digest_and_tenant_scope() -> None:
    receipt = build_isolation_receipt(
        tenant_id="tenant-noisy",
        sibling_tenant_ids=("tenant-alpha",),
        noisy_tenant_blocked=True,
        siblings_uninterrupted=True,
        zero_cross_tenant_bleed=True,
        anomalies=(),
        tenant_snapshots={},
        now=_fixed_now(),
    )

    tampered_digest = dict(receipt)
    tampered_digest["digest_sha384"] = "0" * 96
    with pytest.raises(TenantQuotaAttestationError) as exc_info:
        verify_isolation_receipt(tampered_digest)
    assert exc_info.value.error_code == "digest_mismatch"

    tampered_payload = dict(receipt)
    tampered_payload["zero_cross_tenant_bleed"] = False
    with pytest.raises(TenantQuotaAttestationError) as exc_info2:
        verify_isolation_receipt(tampered_payload)
    assert exc_info2.value.error_code == "digest_mismatch"

    with pytest.raises(TenantQuotaAttestationError) as exc_info3:
        verify_isolation_receipt(receipt, expected_tenant_id="tenant-alpha")
    assert exc_info3.value.error_code == "tenant_scope_mismatch"


def test_verify_fails_closed_when_noisy_tenant_not_blocked(tmp_path: Path) -> None:
    guardrails = _make_guardrails(tmp_path)
    now = _fixed_now()

    attestation = verify_tenant_isolation(
        guardrails,
        noisy_tenant_id="tenant-noisy",
        sibling_tenant_ids=("tenant-alpha",),
        probe_noisy_usd=1.0,
        probe_sibling_usd=1.0,
        now=now,
    )
    assert attestation.isolated is False
    assert attestation.noisy_tenant_blocked is False
    assert "noisy_tenant_not_blocked:tenant-noisy" in attestation.anomalies

    with pytest.raises(TenantQuotaAttestationError) as exc_info:
        verify_isolation_receipt(attestation.to_dict(), require_isolated=True)
    assert exc_info.value.error_code == "isolation_violation"


def test_bucket_a_host_paths_are_sanitized_in_receipts() -> None:
    synthetic_path = "C:" + "\\" + "Users" + "\\" + "alice" + "\\" + "secret.json"
    receipt = build_isolation_receipt(
        tenant_id="tenant-noisy",
        sibling_tenant_ids=("tenant-alpha",),
        noisy_tenant_blocked=True,
        siblings_uninterrupted=True,
        zero_cross_tenant_bleed=False,
        anomalies=(f"leak:{synthetic_path}",),
        tenant_snapshots={},
        now=_fixed_now(),
    )
    assert synthetic_path not in receipt["anomalies"][0]
    assert "<redacted-path>" in receipt["anomalies"][0]
    verified = verify_isolation_receipt(receipt, require_isolated=False)
    assert verified["digest_sha384"] == receipt["digest_sha384"]
