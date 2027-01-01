"""Offline tamper-evident Merkle compliance audit bundle verifier tests (EA-3 #8692)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merkle_provenance.audit_bundle_exporter import (
    COMPLIANCE_BUNDLE_SCHEMA_VERSION,
    COMPLIANCE_BUNDLE_TYPE,
    ComplianceBundleVerificationResult,
    export_compliance_bundle,
    verify_compliance_audit_bundle,
)
from fractalpus.merkle_provenance.ledger import (
    _inclusion_siblings,
    compute_merkle_root,
    hash_leaf,
)


def _sample_events() -> list[dict[str, Any]]:
    return [
        {
            "event_id": "evt-1",
            "category": "policy_decision",
            "action": "allow_export",
            "timestamp_utc": "2027-01-01T00:00:01Z",
        },
        {
            "event_id": "evt-2",
            "category": "upgrade_receipt",
            "action": "verify_checksum",
            "timestamp_utc": "2027-01-01T00:00:02Z",
        },
        {
            "event_id": "evt-3",
            "category": "wave_closeout",
            "action": "record_hash",
            "timestamp_utc": "2027-01-01T00:00:03Z",
        },
    ]


def _recompute_bundle_merkle(bundle: dict[str, Any]) -> dict[str, Any]:
    """Recompute leaf_hashes, merkle_root, and leaf_proofs for a mutated bundle."""
    alg = str(bundle["digest_alg"])
    leaf_hashes = [hash_leaf(evt, digest_alg=alg) for evt in bundle["events"]]
    merkle_root = compute_merkle_root(leaf_hashes, digest_alg=alg)
    tree_size = len(leaf_hashes)
    leaf_proofs = [
        {
            "seq": seq,
            "tree_size": tree_size,
            "leaf_hash": leaf_hashes[seq],
            "siblings": [
                [side, digest] for side, digest in _inclusion_siblings(seq, leaf_hashes, digest_alg=alg)
            ],
            "merkle_root": merkle_root,
            "digest_alg": alg,
        }
        for seq in range(tree_size)
    ]
    bundle["leaf_hashes"] = leaf_hashes
    bundle["merkle_root"] = merkle_root
    bundle["leaf_proofs"] = leaf_proofs
    return bundle


@pytest.mark.parametrize("digest_alg", ["sha384", "sha512"])
def test_valid_exported_bundle_file_and_mapping(tmp_path: Path, digest_alg: str) -> None:
    bundle_file = tmp_path / f"compliance_{digest_alg}.jsonld"
    exported = export_compliance_bundle(
        _sample_events(),
        digest_alg=digest_alg,
        output_path=bundle_file,
        exported_utc="2027-01-01T00:00:03Z",
    )

    for target in (bundle_file, exported):
        result = verify_compliance_audit_bundle(target)
        assert isinstance(result, ComplianceBundleVerificationResult)
        assert result.valid is True
        assert result.root_matched is True
        assert result.pii_clean is True
        assert result.reason == "ok"
        assert result.schema_version == COMPLIANCE_BUNDLE_SCHEMA_VERSION
        assert result.digest_alg == digest_alg
        assert result.merkle_root == exported["merkle_root"]
        assert result.recomputed_merkle_root == result.merkle_root
        assert result.event_count == 3


def test_tampered_leaf_payload_fails_closed_with_index() -> None:
    bundle = copy.deepcopy(
        export_compliance_bundle(
            _sample_events(),
            digest_alg="sha384",
            exported_utc="2027-01-01T00:00:03Z",
        )
    )
    bundle["events"][1]["action"] = "verify_checksux"

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is True
    assert result.reason == "merkle_root_mismatch"
    assert result.details.get("tampered_leaf_index") == 1
    assert result.recomputed_merkle_root is not None
    assert result.recomputed_merkle_root != result.merkle_root


def test_tampered_merkle_root_header_fails_closed() -> None:
    bundle = copy.deepcopy(
        export_compliance_bundle(
            _sample_events(),
            digest_alg="sha384",
            exported_utc="2027-01-01T00:00:03Z",
        )
    )
    orig_root = bundle["merkle_root"]
    flipped = "0" if orig_root[0] != "0" else "1"
    bundle["merkle_root"] = flipped + orig_root[1:]

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is True
    assert result.reason == "merkle_root_mismatch"
    assert result.recomputed_merkle_root == orig_root


def test_corrupt_json_file_fails_closed(tmp_path: Path) -> None:
    bundle_file = tmp_path / "corrupt.jsonld"
    export_compliance_bundle(
        _sample_events(),
        digest_alg="sha384",
        output_path=bundle_file,
        exported_utc="2027-01-01T00:00:03Z",
    )
    raw = bytearray(bundle_file.read_bytes())
    raw[0] = ord("X")
    bundle_file.write_bytes(bytes(raw))

    result = verify_compliance_audit_bundle(bundle_file)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is False


@pytest.mark.parametrize(
    "poison_value",
    [
        "sk" + "-" + "proj-" + ("a" * 32),
        "C:" + "\\Us" + "ers\\" + "alice\\secret.txt",
        "/Us" + "ers/" + "alice/secret.txt",
    ],
)
def test_privacy_rail_violation_fails_even_with_recomputed_merkle_root(
    poison_value: str,
) -> None:
    bundle = copy.deepcopy(
        export_compliance_bundle(
            _sample_events(),
            digest_alg="sha384",
            exported_utc="2027-01-01T00:00:03Z",
        )
    )
    bundle["events"][0]["note"] = poison_value
    _recompute_bundle_merkle(bundle)

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is False
    assert result.reason == "privacy_rail_violation"


@pytest.mark.parametrize("bad_version", ["9.9", None])
def test_schema_version_mismatch_fails_closed(bad_version: str | None) -> None:
    bundle = copy.deepcopy(
        export_compliance_bundle(
            _sample_events(),
            digest_alg="sha384",
            exported_utc="2027-01-01T00:00:03Z",
        )
    )
    if bad_version is None:
        bundle.pop("schema_version", None)
    else:
        bundle["schema_version"] = bad_version

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False
    assert result.reason == "schema_version_mismatch"
    assert result.details["expected"] == COMPLIANCE_BUNDLE_SCHEMA_VERSION
    assert result.details["actual"] == bad_version


def test_bundle_type_mismatch_fails_closed() -> None:
    bundle = copy.deepcopy(
        export_compliance_bundle(
            _sample_events(),
            digest_alg="sha384",
            exported_utc="2027-01-01T00:00:03Z",
        )
    )
    bundle["@type"] = "OtherBundle"

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False
    assert result.reason == "bundle_type_mismatch"
    assert result.details["expected"] == COMPLIANCE_BUNDLE_TYPE
    assert result.details["actual"] == "OtherBundle"


def test_non_monotonic_timestamps_fail_closed() -> None:
    events = _sample_events()
    events[2]["timestamp_utc"] = "2027-01-01T00:00:00Z"
    bundle = export_compliance_bundle(
        events,
        digest_alg="sha384",
        exported_utc="2027-01-01T00:00:03Z",
    )

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is True
    assert result.reason == "non_monotonic_timestamp"


def test_missing_file_path_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.jsonld"
    result = verify_compliance_audit_bundle(missing)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is False


@pytest.mark.parametrize("weak_alg", ["md5", "sha1"])
def test_weak_digest_algorithm_fails_closed(weak_alg: str) -> None:
    bundle = copy.deepcopy(
        export_compliance_bundle(
            _sample_events(),
            digest_alg="sha384",
            exported_utc="2027-01-01T00:00:03Z",
        )
    )
    bundle["digest_alg"] = weak_alg

    result = verify_compliance_audit_bundle(bundle)
    assert result.valid is False
    assert result.root_matched is False


def test_non_object_json_file_fails_closed(tmp_path: Path) -> None:
    bad_file = tmp_path / "array.json"
    bad_file.write_text(json.dumps([1, 2, 3]), encoding="utf-8")

    result = verify_compliance_audit_bundle(bad_file)
    assert result.valid is False
    assert result.root_matched is False
    assert result.pii_clean is False
