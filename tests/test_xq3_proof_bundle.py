"""Comprehensive behavioral tests for SmartScript Merkle proof bundles."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.proof_bundle import (
    PROOF_BUNDLE_SCHEMA_VERSION,
    SmartScriptProofBundle,
    build_proof_bundle,
    verify_proof_bundle,
    verify_proof_bundle_integrity,
)
from fractalpus.merkle_provenance.verifier import verify_smartscript_proof_bundle


def _sample_receipts() -> dict[str, dict[str, Any]]:
    return {
        "rcpt-c": {"action": "emit", "step": 3, "ok": True},
        "rcpt-a": {"action": "plan", "step": 1, "ok": True},
        "rcpt-b": {"action": "check", "step": 2, "ok": True},
    }


def _flip_hex(digest: str) -> str:
    replacement = "0" if digest[0] != "0" else "1"
    return replacement + digest[1:]


def _synthetic_host_path() -> str:
    return "C:" + "\\Us" + "ers\\alice\\secret.txt"


def test_valid_multi_receipt_roundtrip_and_verify() -> None:
    bundle = build_proof_bundle(_sample_receipts())

    assert bundle.schema_version == PROOF_BUNDLE_SCHEMA_VERSION
    assert bundle.receipt_ids == ("rcpt-a", "rcpt-b", "rcpt-c")
    assert bundle.tree_size == 3
    assert len(bundle.bundle_digest) == 64

    res = verify_proof_bundle(bundle)
    assert res.valid is True
    assert res.receipt_count == 3
    assert res.merkle_root == bundle.merkle_root
    assert res.bundle_digest == bundle.bundle_digest
    assert verify_proof_bundle_integrity(bundle) is True

    # Roundtrip via to_dict / from_dict
    as_dict = bundle.to_dict()
    restored_dict = SmartScriptProofBundle.from_dict(as_dict)
    assert restored_dict == bundle
    assert verify_proof_bundle(as_dict).valid is True
    assert verify_proof_bundle(restored_dict).valid is True
    assert verify_proof_bundle_integrity(as_dict) is True

    # Roundtrip via to_json / from_json
    as_json = bundle.to_json()
    restored_json = SmartScriptProofBundle.from_json(as_json)
    assert restored_json == bundle
    assert verify_proof_bundle(restored_json).valid is True
    assert verify_proof_bundle_integrity(json.loads(as_json)) is True


def test_single_receipt_bundle() -> None:
    bundle = build_proof_bundle({"only-1": {"kind": "solo", "value": 42}})

    assert bundle.receipt_ids == ("only-1",)
    assert bundle.tree_size == 1
    proof = bundle.inclusion_proofs["only-1"]
    assert proof.siblings == ()
    assert bundle.merkle_root == bundle.leaf_hashes["only-1"]
    assert verify_proof_bundle(bundle).valid is True
    assert verify_proof_bundle_integrity(bundle) is True


def test_payload_tamper_detected() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    data["receipts"]["rcpt-b"]["step"] = 999

    res = verify_proof_bundle(data)
    assert res.valid is False
    assert verify_proof_bundle_integrity(data) is False


def test_leaf_hash_tamper_detected() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    data["leaf_hashes"]["rcpt-a"] = _flip_hex(data["leaf_hashes"]["rcpt-a"])

    res = verify_proof_bundle(data)
    assert res.valid is False
    assert verify_proof_bundle_integrity(data) is False


def test_merkle_root_tamper_detected() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    data["merkle_root"] = _flip_hex(data["merkle_root"])

    res = verify_proof_bundle(data)
    assert res.valid is False
    assert verify_proof_bundle_integrity(data) is False


def test_sibling_proof_tamper_corrupted_digest() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    siblings = list(data["inclusion_proofs"]["rcpt-a"]["siblings"])
    assert siblings
    side, digest = siblings[0]
    siblings[0] = [side, _flip_hex(digest)]
    data["inclusion_proofs"]["rcpt-a"]["siblings"] = siblings

    res = verify_proof_bundle(data)
    assert res.valid is False


def test_sibling_proof_tamper_invalid_side() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    siblings = list(data["inclusion_proofs"]["rcpt-a"]["siblings"])
    assert siblings
    _, digest = siblings[0]
    siblings[0] = ["middle", digest]
    data["inclusion_proofs"]["rcpt-a"]["siblings"] = siblings

    res = verify_proof_bundle(data)
    assert res.valid is False


def test_sibling_proof_tamper_missing_sibling() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    data["inclusion_proofs"]["rcpt-a"]["siblings"] = []

    res = verify_proof_bundle(data)
    assert res.valid is False


def test_bundle_digest_tamper_detected() -> None:
    data = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    data["bundle_digest"] = _flip_hex(data["bundle_digest"])

    res = verify_proof_bundle(data)
    assert res.valid is False
    assert verify_proof_bundle_integrity(data) is False


def test_duplicate_and_unsorted_receipt_ids_rejected() -> None:
    base = build_proof_bundle(_sample_receipts()).to_dict()

    unsorted = copy.deepcopy(base)
    unsorted["receipt_ids"] = ["rcpt-c", "rcpt-a", "rcpt-b"]
    assert verify_proof_bundle(unsorted).valid is False

    duplicate = copy.deepcopy(base)
    duplicate["receipt_ids"] = ["rcpt-a", "rcpt-a", "rcpt-c"]
    assert verify_proof_bundle(duplicate).valid is False


def test_empty_and_malformed_bundles_rejected() -> None:
    with pytest.raises(ValueError):
        build_proof_bundle({})

    with pytest.raises(ValueError):
        build_proof_bundle({"   ": {"ok": True}})

    with pytest.raises(TypeError):
        build_proof_bundle({"rcpt-1": "not-a-mapping"})  # type: ignore[dict-item]

    assert verify_proof_bundle({}).valid is False
    assert verify_proof_bundle("not-a-mapping").valid is False  # type: ignore[arg-type]
    assert verify_proof_bundle(None).valid is False  # type: ignore[arg-type]

    missing_key = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    del missing_key["merkle_root"]
    assert verify_proof_bundle(missing_key).valid is False


def test_hard_privacy_rail_rejected_at_build_and_verify() -> None:
    leaked_path = _synthetic_host_path()

    with pytest.raises(ReceiptPrivacyError):
        build_proof_bundle({"rcpt-1": {"path": leaked_path}})

    with pytest.raises(ReceiptPrivacyError):
        build_proof_bundle({leaked_path: {"ok": True}})

    tampered = copy.deepcopy(build_proof_bundle(_sample_receipts()).to_dict())
    tampered["receipts"]["rcpt-a"]["note"] = leaked_path
    res = verify_proof_bundle(tampered)
    assert res.valid is False
    assert verify_proof_bundle_integrity(tampered) is False


def test_verify_smartscript_proof_bundle_integration() -> None:
    bundle = build_proof_bundle(_sample_receipts())

    ok = verify_smartscript_proof_bundle(bundle)
    assert ok.valid is True
    assert ok.details["receipt_count"] == 3
    assert ok.details["merkle_root"] == bundle.merkle_root
    assert ok.details["bundle_digest"] == bundle.bundle_digest

    tampered = copy.deepcopy(bundle.to_dict())
    tampered["receipts"]["rcpt-c"]["ok"] = False
    bad = verify_smartscript_proof_bundle(tampered)
    assert bad.valid is False
