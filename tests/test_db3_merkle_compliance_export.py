"""Behavioral and adversarial tests for DB-3 #8464 Merkle compliance exporter & verifier."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from fractalpus.merkle_provenance.audit_bundle_exporter import (
    COMPLIANCE_BUNDLE_SCHEMA_VERSION,
    COMPLIANCE_BUNDLE_TYPE,
    export_compliance_bundle,
)
from fractalpus.merkle_provenance.verifier import verify_compliance_bundle


def _sample_inputs() -> dict[str, list[dict[str, object]]]:
    return {
        "policy_decisions": [
            {
                "timestamp_utc": "2027-01-01T00:00:01Z",
                "decision": "allow",
                "policy_id": "pol-cc6-access",
            }
        ],
        "upgrade_receipts": [
            {
                "timestamp_utc": "2027-01-01T00:00:02Z",
                "version": "v5.22.0",
                "status": "verified",
            }
        ],
        "wave_closeout_hashes": [
            {
                "timestamp_utc": "2027-01-01T00:00:03Z",
                "wave": "DB-3",
                "closeout_hash": "a" * 96,
            }
        ],
    }


@pytest.mark.parametrize(("alg", "expected_len"), [("sha384", 96), ("sha512", 128)])
def test_export_and_verify_compliance_bundle_roundtrip(
    tmp_path: Path, alg: str, expected_len: int
) -> None:
    out_file = tmp_path / f"compliance_{alg}.jsonld"
    inputs = _sample_inputs()
    bundle = export_compliance_bundle(
        policy_decisions=inputs["policy_decisions"],
        upgrade_receipts=inputs["upgrade_receipts"],
        wave_closeout_hashes=inputs["wave_closeout_hashes"],
        digest_alg=alg,
        output_path=out_file,
        exported_utc="2027-01-01T00:00:04Z",
    )

    assert bundle["@type"] == COMPLIANCE_BUNDLE_TYPE
    assert bundle["schema_version"] == COMPLIANCE_BUNDLE_SCHEMA_VERSION
    assert bundle["digest_alg"] == alg
    assert "@context" in bundle
    assert len(bundle["merkle_root"]) == expected_len
    assert len(bundle["events"]) == 3
    assert len(bundle["leaf_hashes"]) == 3
    assert len(bundle["leaf_proofs"]) == 3

    mappings = bundle["control_mappings"]
    for key in ("SOC2:CC6", "SOC2:CC7", "SOC2:CC8", "ISO27001:A.8"):
        assert key in mappings

    assert out_file.is_file()
    res_mem = verify_compliance_bundle(bundle)
    res_file = verify_compliance_bundle(out_file)
    assert res_mem.valid is True
    assert res_file.valid is True
    assert res_mem.details["digest_alg"] == alg


def test_single_char_mutation_identifies_tampered_leaf_index() -> None:
    inputs = _sample_inputs()
    bundle = export_compliance_bundle(
        policy_decisions=inputs["policy_decisions"],
        upgrade_receipts=inputs["upgrade_receipts"],
        wave_closeout_hashes=inputs["wave_closeout_hashes"],
        exported_utc="2027-01-01T00:00:04Z",
    )

    tampered = copy.deepcopy(bundle)
    tampered["events"][1]["status"] = "verifieX"

    res = verify_compliance_bundle(tampered)
    assert res.valid is False
    assert res.reason == "merkle_root_mismatch"
    assert res.details["tampered_leaf_index"] == 1
    assert 1 in res.details["tampered_indices"]


def test_adversarial_pre_hash_redaction_keeps_bundle_clean_and_verifiable() -> None:
    fake_secret = "s" + "k-" + "proj-" + "AbCdEf1234567890XyZ"
    fake_win_path = "C:" + "\\Us" + "ers\\" + "alice\\" + "secret.txt"
    fake_posix_path = "/ho" + "me/" + "bob/" + "keys.pem"

    bundle = export_compliance_bundle(
        events=[
            {
                "timestamp_utc": "2027-01-01T00:01:00Z",
                "note": f"token={fake_secret} win={fake_win_path} posix={fake_posix_path}",
                "nested": {"path": fake_win_path, "items": [fake_secret]},
            }
        ],
        exported_utc="2027-01-01T00:01:01Z",
    )

    serialized = json.dumps(bundle)
    assert fake_secret not in serialized
    assert fake_win_path not in serialized
    assert fake_posix_path not in serialized
    assert "[REDACTED]" in serialized

    res = verify_compliance_bundle(bundle)
    assert res.valid is True


def test_non_monotonic_timestamps_fail_closed() -> None:
    bundle = export_compliance_bundle(
        events=[
            {"timestamp_utc": "2027-01-01T00:05:00Z", "note": "later"},
            {"timestamp_utc": "2027-01-01T00:04:00Z", "note": "earlier"},
        ],
        exported_utc="2027-01-01T00:06:00Z",
    )

    res = verify_compliance_bundle(bundle)
    assert res.valid is False
    assert res.reason == "non_monotonic_timestamp"


def test_injected_secret_or_local_path_fails_closed() -> None:
    bundle = export_compliance_bundle(
        events=[{"timestamp_utc": "2027-01-01T00:00:01Z", "note": "clean"}],
        exported_utc="2027-01-01T00:00:02Z",
    )

    fake_token = "gh" + "p_" + "1234567890abcdefghij1234"
    poisoned = copy.deepcopy(bundle)
    poisoned["events"][0]["note"] = f"leak={fake_token}"

    res = verify_compliance_bundle(poisoned)
    assert res.valid is False
    assert res.reason == "privacy_rail_violation"


def test_weak_digest_algorithm_rejected_fail_closed() -> None:
    with pytest.raises(ValueError, match="weak|deprecated|Unsupported"):
        export_compliance_bundle(
            events=[{"timestamp_utc": "2027-01-01T00:00:01Z", "note": "x"}],
            digest_alg="md5",
        )

    bundle = export_compliance_bundle(
        events=[{"timestamp_utc": "2027-01-01T00:00:01Z", "note": "x"}],
        exported_utc="2027-01-01T00:00:02Z",
    )
    bundle["digest_alg"] = "sha1"
    res = verify_compliance_bundle(bundle)
    assert res.valid is False
