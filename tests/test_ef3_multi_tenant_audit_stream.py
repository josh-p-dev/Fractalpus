"""Behavioral tests for EF-3 multi-tenant tamper-evident SHA-384 audit stream & SIEM export."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.audit_bundle_exporter import (
    SIEM_MANIFEST_FILENAME,
    export_multi_tenant_siem_bundle,
)
from fractalpus.merkle_provenance.multi_tenant_audit_stream import (
    DIGEST_ALG_SHA384,
    GENESIS_SHA384,
    MultiTenantAuditStream,
    resolve_tenant_stream_path,
    validate_tenant_id,
)
from fractalpus.security.cnsa2_digest import is_valid_digest_hex


def _synthetic_secret() -> str:
    return "s" + "k-proj-" + ("Z" * 24)


def _synthetic_local_path() -> str:
    return "C:\\" + "Us" + "ers\\" + "bob_example\\private.txt"


def test_isolated_verifiable_sha384_chains_per_tenant(tmp_path: Path) -> None:
    stream = MultiTenantAuditStream(tmp_path)

    a0 = stream.append(
        "tenant_alpha",
        "policy.allow",
        {"action": "deploy", "env": "prod"},
        timestamp_utc="2027-01-01T00:00:00Z",
    )
    b0 = stream.append(
        "tenant_beta",
        "policy.deny",
        {"action": "delete", "env": "staging"},
        timestamp_utc="2027-01-01T00:00:01Z",
    )
    a1 = stream.append(
        "tenant_alpha",
        "artifact.push",
        {"artifact": "wheel", "ok": True},
        timestamp_utc="2027-01-01T00:00:02Z",
    )

    assert a0.seq == 0
    assert b0.seq == 0
    assert a1.seq == 1
    assert a0.prev_sha384 == GENESIS_SHA384
    assert b0.prev_sha384 == GENESIS_SHA384
    assert a1.prev_sha384 == a0.entry_sha384
    assert a0.digest_alg == DIGEST_ALG_SHA384
    assert is_valid_digest_hex(a0.entry_sha384, DIGEST_ALG_SHA384)
    assert is_valid_digest_hex(b0.entry_sha384, DIGEST_ALG_SHA384)
    assert a0.entry_sha384 != b0.entry_sha384

    verdict_alpha = stream.verify_tenant_stream("tenant_alpha")
    verdict_beta = stream.verify_tenant_stream("tenant_beta")
    assert verdict_alpha.valid is True
    assert verdict_beta.valid is True
    assert verdict_alpha.record_count == 2
    assert verdict_beta.record_count == 1
    assert verdict_alpha.chain_tip_sha384 == a1.entry_sha384
    assert verdict_beta.chain_tip_sha384 == b0.entry_sha384
    assert verdict_alpha.merkle_root != verdict_beta.merkle_root

    alpha_records = stream.read_tenant_records("tenant_alpha")
    beta_records = stream.read_tenant_records("tenant_beta")
    assert all(r.tenant_id == "tenant_alpha" for r in alpha_records)
    assert all(r.tenant_id == "tenant_beta" for r in beta_records)
    assert [r.event_type for r in alpha_records] == ["policy.allow", "artifact.push"]
    assert [r.event_type for r in beta_records] == ["policy.deny"]


def test_fail_closed_privacy_blocking_before_append(tmp_path: Path) -> None:
    stream = MultiTenantAuditStream(tmp_path)
    alpha_path = resolve_tenant_stream_path(tmp_path, "tenant_alpha")

    with pytest.raises(ReceiptPrivacyError):
        stream.append("tenant_alpha", "note", {"secret_value": _synthetic_secret()})
    assert not alpha_path.exists()

    with pytest.raises(ReceiptPrivacyError):
        stream.append("tenant_alpha", "note", {"local_file": _synthetic_local_path()})
    assert not alpha_path.exists()

    # Valid append creates the stream; subsequent tainted append leaves it untouched.
    stream.append(
        "tenant_alpha",
        "safe.event",
        {"status": "ok"},
        timestamp_utc="2027-01-01T00:00:00Z",
    )
    before_bytes = alpha_path.read_bytes()

    with pytest.raises(ReceiptPrivacyError):
        stream.append("tenant_alpha", "bad.event", {"note": _synthetic_secret()})

    assert alpha_path.read_bytes() == before_bytes
    verdict = stream.verify_tenant_stream("tenant_alpha")
    assert verdict.valid is True
    assert verdict.record_count == 1


def test_one_byte_tamper_detection_payload_and_hash(tmp_path: Path) -> None:
    stream = MultiTenantAuditStream(tmp_path)
    stream.append(
        "tenant_alpha",
        "deploy",
        {"version": "1.0.0"},
        timestamp_utc="2027-01-01T00:00:00Z",
    )
    stream.append(
        "tenant_beta",
        "deploy",
        {"version": "2.0.0"},
        timestamp_utc="2027-01-01T00:00:01Z",
    )

    alpha_path = resolve_tenant_stream_path(tmp_path, "tenant_alpha")
    original_alpha = alpha_path.read_text(encoding="utf-8")
    tampered_payload = original_alpha.replace("1.0.0", "1.0.1", 1)
    assert tampered_payload != original_alpha
    alpha_path.write_text(tampered_payload, encoding="utf-8")

    verdict_alpha = stream.verify_tenant_stream("tenant_alpha")
    assert verdict_alpha.valid is False
    assert verdict_alpha.failed_seq == 0
    # Unrelated tenant remains unaffected.
    assert stream.verify_tenant_stream("tenant_beta").valid is True

    # Tamper a single hex char in tenant_beta's entry_sha384.
    beta_path = resolve_tenant_stream_path(tmp_path, "tenant_beta")
    beta_obj = json.loads(beta_path.read_text(encoding="utf-8").strip())
    first_char = beta_obj["entry_sha384"][0]
    replacement = "0" if first_char != "0" else "1"
    beta_obj["entry_sha384"] = replacement + beta_obj["entry_sha384"][1:]
    beta_path.write_text(json.dumps(beta_obj) + "\n", encoding="utf-8")

    verdict_beta = stream.verify_tenant_stream("tenant_beta")
    assert verdict_beta.valid is False
    assert verdict_beta.reason == "entry_sha384_mismatch"


def test_cross_tenant_line_injection_rejected(tmp_path: Path) -> None:
    stream = MultiTenantAuditStream(tmp_path)
    stream.append(
        "tenant_alpha",
        "event.alpha",
        {"ok": True},
        timestamp_utc="2027-01-01T00:00:00Z",
    )
    stream.append(
        "tenant_beta",
        "event.beta",
        {"ok": True},
        timestamp_utc="2027-01-01T00:00:01Z",
    )

    alpha_path = resolve_tenant_stream_path(tmp_path, "tenant_alpha")
    beta_path = resolve_tenant_stream_path(tmp_path, "tenant_beta")
    injected_line = beta_path.read_text(encoding="utf-8").splitlines()[0]
    alpha_path.write_text(
        alpha_path.read_text(encoding="utf-8") + injected_line + "\n",
        encoding="utf-8",
    )

    verdict_alpha = stream.verify_tenant_stream("tenant_alpha")
    assert verdict_alpha.valid is False
    assert verdict_alpha.reason == "tenant_id_mismatch"
    assert verdict_alpha.failed_seq == 1


@pytest.mark.parametrize(
    "bad_tenant_id",
    [
        "",
        "../evil",
        "a/b",
        "a\\b",
        ".hidden",
        "bad\x00id",
        "has space",
        "tenant..alpha",
    ],
)
def test_invalid_tenant_id_and_traversal_rejected(tmp_path: Path, bad_tenant_id: str) -> None:
    stream = MultiTenantAuditStream(tmp_path)

    with pytest.raises(ValueError):
        validate_tenant_id(bad_tenant_id)
    with pytest.raises(ValueError):
        resolve_tenant_stream_path(tmp_path, bad_tenant_id)
    with pytest.raises(ValueError):
        stream.append(bad_tenant_id, "evt", {"k": "v"})

    verdict = stream.verify_tenant_stream(bad_tenant_id)
    assert verdict.valid is False
    assert verdict.reason.startswith("invalid_tenant_id:")


def test_siem_bundle_export_isolated_and_fail_closed(tmp_path: Path) -> None:
    stream = MultiTenantAuditStream(tmp_path / "streams")
    stream.append(
        "tenant_alpha",
        "auth.login",
        {"method": "sso"},
        timestamp_utc="2027-01-01T00:00:00Z",
    )
    stream.append(
        "tenant_beta",
        "job.finish",
        {"duration_ms": 42},
        timestamp_utc="2027-01-01T00:00:01Z",
    )

    export_dir = tmp_path / "siem_out"
    manifest = export_multi_tenant_siem_bundle(
        stream,
        ["tenant_alpha", "tenant_beta"],
        export_dir,
    )

    assert manifest["digest_alg"] == DIGEST_ALG_SHA384
    assert manifest["tenant_count"] == 2
    assert (export_dir / SIEM_MANIFEST_FILENAME).is_file()

    alpha_siem = export_dir / manifest["tenants"]["tenant_alpha"]["siem_file"]
    beta_siem = export_dir / manifest["tenants"]["tenant_beta"]["siem_file"]
    alpha_events = [json.loads(line) for line in alpha_siem.read_text(encoding="utf-8").splitlines()]
    beta_events = [json.loads(line) for line in beta_siem.read_text(encoding="utf-8").splitlines()]

    assert len(alpha_events) == 1
    assert len(beta_events) == 1
    assert alpha_events[0]["tenant"]["id"] == "tenant_alpha"
    assert beta_events[0]["tenant"]["id"] == "tenant_beta"
    assert alpha_events[0]["hash"]["algorithm"] == DIGEST_ALG_SHA384

    # Tamper tenant_beta and confirm fail-closed export writes nothing to fail_dir.
    beta_path = resolve_tenant_stream_path(tmp_path / "streams", "tenant_beta")
    beta_path.write_text(
        beta_path.read_text(encoding="utf-8").replace("42", "99", 1),
        encoding="utf-8",
    )
    fail_dir = tmp_path / "siem_fail"
    with pytest.raises(ValueError, match="failed verification"):
        export_multi_tenant_siem_bundle(
            stream,
            ["tenant_alpha", "tenant_beta"],
            fail_dir,
        )
    assert not fail_dir.exists()
