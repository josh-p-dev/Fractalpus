"""Adversarial tests for HT-2 (#9379) CNSA 2.0 Airgap Zero-Egress PQC Verifier."""

from __future__ import annotations

import pytest

from fractalpus.security.airgap_egress_pqc_verifier import (
    ATTESTATION_ALGORITHM,
    verify_attestation_receipt,
    verify_zero_egress_proof,
)
from fractalpus.security.airgap_telemetry_wall import (
    DEFAULT_TELEMETRY_MODE,
    OPT_IN_CONSENTED_MODE,
)
from fractalpus.security.airgap_telemetry_wall import (
    verify_zero_egress_proof as wall_verify_zero_egress_proof,
)


def _synthetic_windows_path() -> str:
    return "C:" + "\\" + "U" + "sers" + "\\" + "alice" + "\\" + "secret.txt"


def test_local_only_sink_approved_with_valid_sha384_receipt() -> None:
    payload = {"events": 3, "status": "ok"}
    sink_meta = {"label": "local-audit-log"}
    receipt = verify_zero_egress_proof(
        payload,
        mode=DEFAULT_TELEMETRY_MODE,
        sink_type="local_file",
        sink_target="file:///tmp/airgap-telemetry.jsonl",
        sockets_opened=0,
        sink_metadata=sink_meta,
        attested_at_utc="2027-01-01T00:00:00+00:00",
    )
    assert receipt.allowed is True
    assert receipt.algorithm == ATTESTATION_ALGORITHM
    assert len(receipt.attestation_sha384) == 96
    assert receipt.sockets_opened == 0
    assert receipt.violations == []
    assert receipt.redaction_hits == []

    expected_meta = {
        "mode": DEFAULT_TELEMETRY_MODE,
        "sink_type": "local_file",
        "sink_target": "file:///tmp/airgap-telemetry.jsonl",
        "sockets_opened": 0,
        **sink_meta,
    }
    ok, reason = verify_attestation_receipt(
        receipt,
        expected_payload=payload,
        expected_sink_metadata=expected_meta,
    )
    assert ok is True
    assert reason == "attestation_verified"


def test_telemetry_wall_wrapper_delegates() -> None:
    receipt = wall_verify_zero_egress_proof(
        {"metric": 10},
        mode=DEFAULT_TELEMETRY_MODE,
        sink_type="none",
        sockets_opened=0,
    )
    assert receipt.allowed is True
    assert receipt.algorithm == "SHA-384"


@pytest.mark.parametrize(
    "bad_target",
    [
        "https://telemetry.example.com/ingest",
        "http://example.org/hook",
        "ws://stream.example.net/v1",
        "wss://stream.example.net/v1",
        "203.0.113.42",
        "https://127.0.0.1@evil.example/ingest",
        "http://localhost.evil.example/ingest",
        "http://127.0.0.1:8080/api?redirect=https://evil.example",
    ],
)
def test_external_and_sneaky_endpoints_fail_closed(bad_target: str) -> None:
    receipt = verify_zero_egress_proof(
        {"events": 1},
        mode=DEFAULT_TELEMETRY_MODE,
        sink_type="loopback",
        sink_target=bad_target,
        sockets_opened=0,
    )
    assert receipt.allowed is False
    assert receipt.violations
    ok, _ = verify_attestation_receipt(receipt)
    assert ok is True


def test_bypass_flags_and_mode_smuggling_fail_closed() -> None:
    r1 = verify_zero_egress_proof({"events": 1}, allow_external=True)
    assert r1.allowed is False
    assert "bypass_flag_rejected" in r1.violations

    r2 = verify_zero_egress_proof({"events": 1}, bypass_airgap=True)
    assert r2.allowed is False
    assert "bypass_flag_rejected" in r2.violations

    r3 = verify_zero_egress_proof({"events": 1}, mode=OPT_IN_CONSENTED_MODE)
    assert r3.allowed is False
    assert "opt_in_mode_not_airgap_local_only" in r3.violations

    r4 = verify_zero_egress_proof({"events": 1}, sockets_opened=1)
    assert r4.allowed is False
    assert "nonzero_sockets_opened_rejected" in r4.violations

    r5 = verify_zero_egress_proof(
        {"events": 1},
        sink_metadata={"bypass_airgap": True},
    )
    assert r5.allowed is False
    assert "metadata_bypass_flag_rejected:bypass_airgap" in r5.violations


def test_bucket_a_redaction_violation_fail_closed() -> None:
    receipt = verify_zero_egress_proof(
        {"path": _synthetic_windows_path(), "events": 2},
        mode=DEFAULT_TELEMETRY_MODE,
        sink_type="local_file",
        sockets_opened=0,
    )
    assert receipt.allowed is False
    assert "bucket_a_redaction_blocked" in receipt.violations
    assert receipt.redaction_hits


def test_tampered_receipt_and_mutated_sink_metadata_rejected() -> None:
    payload = {"events": 5}
    receipt = verify_zero_egress_proof(
        payload,
        mode=DEFAULT_TELEMETRY_MODE,
        sink_type="none",
        sockets_opened=0,
        attested_at_utc="2027-01-01T00:00:00+00:00",
    )
    tampered = receipt.to_dict()
    tampered["reason"] = "forged_approval"
    ok, reason = verify_attestation_receipt(tampered)
    assert ok is False
    assert reason == "attestation_digest_tampered"

    ok_meta, reason_meta = verify_attestation_receipt(
        receipt,
        expected_payload=payload,
        expected_sink_metadata={
            "mode": DEFAULT_TELEMETRY_MODE,
            "sink_type": "loopback",
            "sink_target": "https://evil.example",
            "sockets_opened": 0,
        },
    )
    assert ok_meta is False
    assert reason_meta == "sink_metadata_digest_mismatch"
