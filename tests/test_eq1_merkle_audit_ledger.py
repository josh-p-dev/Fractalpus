"""Behavioral and adversarial tests for the SHA-384 Merkle audit ledger."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merkle_provenance.merkle_audit_ledger import (
    DIGEST_ALG,
    DIGEST_HEX_LEN,
    EMPTY_TREE_ROOT,
    GENESIS_CHAIN_HASH,
    INTERNAL_DOMAIN_PREFIX,
    LEAF_DOMAIN_PREFIX,
    AuditInclusionProof,
    AuditLedgerEntry,
    MerkleAuditLedger,
    canonical_event_bytes,
    hash_audit_leaf,
    hash_audit_node,
    verify_inclusion_proof,
)
from fractalpus.merkle_provenance.verifier import (
    verify_sha384_audit_inclusion,
    verify_sha384_audit_ledger_file,
)

_LOWER_HEX = frozenset("0123456789abcdef")


def _is_sha384_lower_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == DIGEST_HEX_LEN
        and all(ch in _LOWER_HEX for ch in value)
    )


def _flip_hex_char(digest: str, pos: int = 0) -> str:
    """Return a copy of lowercase hex *digest* with exactly one character changed."""
    ch = digest[pos]
    replacement = "0" if ch != "0" else "1"
    return digest[:pos] + replacement + digest[pos + 1 :]


def _make_event(idx: int) -> dict[str, Any]:
    return {
        "actor": f"agent-{idx % 7}",
        "action": "policy_decision",
        "seq": idx,
        "decision": "allow" if idx % 2 == 0 else "review",
        "payload": {"tag": f"evt-{idx:04d}"},
    }


def test_empty_ledger_root_and_proof_error() -> None:
    ledger = MerkleAuditLedger()
    root = ledger.root_hash()
    assert len(ledger) == 0
    assert root == EMPTY_TREE_ROOT
    assert _is_sha384_lower_hex(root)
    assert root == hashlib.sha384(b"").hexdigest()
    assert _is_sha384_lower_hex(GENESIS_CHAIN_HASH)
    assert ledger.verify_chain() is True

    with pytest.raises(IndexError):
        ledger.generate_inclusion_proof(0)


def test_single_leaf_tree_root_and_proof() -> None:
    event = {"action": "bootstrap", "actor": "system", "seq": 0}
    ledger = MerkleAuditLedger()
    entry = ledger.append_event(event, timestamp_utc="2027-01-01T00:00:00+00:00")

    expected_leaf = hash_audit_leaf(event)
    assert entry.index == 0
    assert entry.prev_chain_hash == GENESIS_CHAIN_HASH
    assert entry.leaf_hash == expected_leaf
    assert ledger.root_hash() == expected_leaf
    assert _is_sha384_lower_hex(ledger.root_hash())

    proof = ledger.generate_inclusion_proof(0)
    assert proof.index == 0
    assert proof.tree_size == 1
    assert proof.leaf_hash == expected_leaf
    assert proof.merkle_root == expected_leaf
    assert proof.siblings == ()
    assert len(proof) == 0
    assert proof.digest_alg == DIGEST_ALG

    assert verify_inclusion_proof(event, proof, ledger.root_hash()) is True
    assert MerkleAuditLedger.verify_inclusion_proof(event, proof, ledger.root_hash()) is True
    assert ledger.verify_chain() is True


def test_bulk_1000_events_and_log_proof_lengths(tmp_path: Path) -> None:
    ledger_path = tmp_path / "bulk_audit.jsonl"
    ledger = MerkleAuditLedger(ledger_path)
    events = [_make_event(i) for i in range(1000)]

    for evt in events:
        ledger.append_event(evt, timestamp_utc="2027-01-01T00:00:00+00:00", persist=False)

    assert len(ledger) == len(events)
    assert not ledger_path.exists()

    saved_path = ledger.save()
    assert saved_path == ledger_path
    assert ledger_path.exists()

    root = ledger.root_hash()
    assert _is_sha384_lower_hex(root)
    assert ledger.verify_chain() is True

    for idx in (0, 1, 255, 511, 512, 777, 999):
        proof = ledger.generate_inclusion_proof(idx)
        assert len(proof.siblings) <= 10
        assert proof.tree_size == len(events)
        assert proof.index == idx
        assert verify_inclusion_proof(events[idx], proof, root) is True
        assert verify_inclusion_proof(events[idx], proof.to_dict(), root) is True


@pytest.mark.parametrize("tree_size", [2, 3, 4, 5, 7, 8, 9, 15, 16, 17])
def test_odd_and_even_tree_sizes_all_indices_verify(tree_size: int) -> None:
    ledger = MerkleAuditLedger()
    events = [_make_event(i) for i in range(tree_size)]
    for evt in events:
        ledger.append_event(evt, timestamp_utc="2027-01-01T00:00:00+00:00", persist=False)

    root = ledger.root_hash()
    assert _is_sha384_lower_hex(root)
    assert ledger.verify_chain() is True

    for idx, evt in enumerate(events):
        proof = ledger.generate_inclusion_proof(idx)
        assert verify_inclusion_proof(evt, proof, root) is True
        roundtrip_proof = AuditInclusionProof.from_dict(proof.to_dict())
        assert verify_inclusion_proof(evt, roundtrip_proof, root) is True


def test_domain_separation_leaf_vs_internal_node() -> None:
    left_hex = hashlib.sha384(b"left-leaf-material").hexdigest()
    right_hex = hashlib.sha384(b"right-leaf-material").hexdigest()

    # Raw byte collision check: same payload bytes hashed with 0x00 vs 0x01 prefix.
    raw_concat = bytes.fromhex(left_hex) + bytes.fromhex(right_hex)
    leaf_domain_digest = hashlib.sha384(LEAF_DOMAIN_PREFIX + raw_concat).hexdigest()
    node_domain_digest = hash_audit_node(left_hex, right_hex)
    expected_node_digest = hashlib.sha384(INTERNAL_DOMAIN_PREFIX + raw_concat).hexdigest()

    assert LEAF_DOMAIN_PREFIX == b"\x00"
    assert INTERNAL_DOMAIN_PREFIX == b"\x01"
    assert node_domain_digest == expected_node_digest
    assert leaf_domain_digest != node_domain_digest

    # Also verify hash_audit_leaf uses 0x00 prefix over canonical event JSON bytes.
    event = {"b": 2, "a": 1}
    raw_event = canonical_event_bytes(event)
    assert raw_event == b'{"a":1,"b":2}'
    assert hash_audit_leaf(event) == hashlib.sha384(b"\x00" + raw_event).hexdigest()
    assert hash_audit_leaf(event) != hashlib.sha384(b"\x01" + raw_event).hexdigest()


def test_adversarial_falsification_fails_closed() -> None:
    ledger = MerkleAuditLedger()
    events = [_make_event(i) for i in range(9)]
    for evt in events:
        ledger.append_event(evt, timestamp_utc="2027-01-01T00:00:00+00:00", persist=False)

    root = ledger.root_hash()
    target_idx = 5
    event = events[target_idx]
    proof = ledger.generate_inclusion_proof(target_idx)
    assert verify_inclusion_proof(event, proof, root) is True

    # 1. 1-char tamper in event payload
    tampered_event = dict(event)
    tampered_event["decision"] = "allow" if event["decision"] == "review" else "review"
    assert verify_inclusion_proof(tampered_event, proof, root) is False

    # 2. 1-char tamper in any sibling hash
    assert len(proof.siblings) > 0
    for sib_idx in range(len(proof.siblings)):
        side, sib_hash = proof.siblings[sib_idx]
        bad_siblings = list(proof.siblings)
        bad_siblings[sib_idx] = (side, _flip_hex_char(sib_hash, pos=sib_idx % DIGEST_HEX_LEN))
        bad_proof = replace(proof, siblings=tuple(bad_siblings))
        assert verify_inclusion_proof(event, bad_proof, root) is False

    # 3. 1-char tamper in root hash
    tampered_root = _flip_hex_char(root, pos=0)
    assert verify_inclusion_proof(event, proof, tampered_root) is False
    tampered_meta_proof = replace(proof, merkle_root=tampered_root)
    assert verify_inclusion_proof(event, tampered_meta_proof, tampered_root) is False

    # 4. Flipped sibling side (left <-> right)
    for sib_idx in range(len(proof.siblings)):
        side, sib_hash = proof.siblings[sib_idx]
        flipped_side = "left" if side == "right" else "right"
        flipped_siblings = list(proof.siblings)
        flipped_siblings[sib_idx] = (flipped_side, sib_hash)
        flipped_proof = replace(proof, siblings=tuple(flipped_siblings))
        assert verify_inclusion_proof(event, flipped_proof, root) is False

    # 5. Out-of-bounds index, negative index, bool index
    assert verify_inclusion_proof(event, replace(proof, index=proof.tree_size), root) is False
    assert verify_inclusion_proof(event, replace(proof, index=-1), root) is False
    assert verify_inclusion_proof(event, replace(proof, index=True), root) is False
    assert verify_inclusion_proof(event, replace(proof, tree_size=True), root) is False

    # 6. Non-hex root
    assert verify_inclusion_proof(event, proof, "z" * DIGEST_HEX_LEN) is False
    assert verify_inclusion_proof(event, proof, root.upper()) is False
    assert verify_inclusion_proof(event, proof, root[:-1]) is False

    # 7. Empty siblings for tree_size > 1
    assert verify_inclusion_proof(event, replace(proof, siblings=()), root) is False

    # 8. Non-empty siblings for tree_size == 1
    single_ledger = MerkleAuditLedger()
    single_evt = {"seq": 0, "action": "solo"}
    single_ledger.append_event(single_evt, timestamp_utc="2027-01-01T00:00:00+00:00")
    single_root = single_ledger.root_hash()
    single_proof = single_ledger.generate_inclusion_proof(0)
    non_empty_single = replace(single_proof, siblings=(("right", _flip_hex_char(single_root)),))
    assert verify_inclusion_proof(single_evt, non_empty_single, single_root) is False

    # 9. Malformed dict proofs
    malformed_dicts: list[Any] = [
        {},
        {"digest_alg": "sha256", "index": 0, "tree_size": 1, "leaf_hash": single_root, "merkle_root": single_root, "siblings": []},
        {"digest_alg": DIGEST_ALG, "index": 0, "tree_size": 1, "leaf_hash": single_root, "merkle_root": single_root, "siblings": "not-a-list"},
        {"digest_alg": DIGEST_ALG, "index": 0, "tree_size": 2, "leaf_hash": single_root, "merkle_root": single_root, "siblings": [["up", single_root]]},
        {"digest_alg": DIGEST_ALG, "index": 0, "tree_size": 2, "leaf_hash": single_root, "merkle_root": single_root, "siblings": [["right"]]},
        "not-a-mapping",
    ]
    for bad in malformed_dicts:
        assert verify_inclusion_proof(single_evt, bad, single_root) is False


def test_persistence_reload_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    ledger_path = tmp_path / "audit_ledger.jsonl"
    ledger = MerkleAuditLedger(ledger_path)
    events = [_make_event(i) for i in range(12)]
    for evt in events:
        ledger.append_event(evt, timestamp_utc="2027-01-01T00:00:00+00:00", persist=False)

    ledger.save()
    raw_bytes = ledger_path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")

    reloaded = MerkleAuditLedger.load(ledger_path)
    assert len(reloaded) == len(ledger) == 12
    assert reloaded.root_hash() == ledger.root_hash()
    assert reloaded.verify_chain() is True

    for idx, evt in enumerate(events):
        proof = reloaded.generate_inclusion_proof(idx)
        assert verify_inclusion_proof(evt, proof, reloaded.root_hash()) is True

    # Ensure entry dict roundtrip works cleanly
    first_entry = reloaded.entries[0]
    assert AuditLedgerEntry.from_dict(first_entry.to_dict()) == first_entry

    # Tamper 1 byte inside the serialized event payload of line 3
    lines = raw_bytes.decode("utf-8").splitlines(keepends=True)
    record = json.loads(lines[2])
    record["event"]["decision"] = (
        "allow" if record["event"]["decision"] == "review" else "review"
    )
    lines[2] = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    tampered_path = tmp_path / "tampered_audit_ledger.jsonl"
    tampered_path.write_bytes("".join(lines).encode("utf-8"))

    with pytest.raises(ValueError):
        MerkleAuditLedger.load(tampered_path)
    tampered_audit = verify_sha384_audit_ledger_file(tampered_path)
    assert tampered_audit.valid is False

    # Inject a UTF-8 BOM at start of an otherwise valid file
    bom_path = tmp_path / "bom_audit_ledger.jsonl"
    bom_path.write_bytes(b"\xef\xbb\xbf" + raw_bytes)
    with pytest.raises(ValueError, match="BOM"):
        MerkleAuditLedger.load(bom_path)
    bom_audit = verify_sha384_audit_ledger_file(bom_path)
    assert bom_audit.valid is False


def test_verifier_live_entrypoints(tmp_path: Path) -> None:
    ledger_path = tmp_path / "live_audit.jsonl"
    ledger = MerkleAuditLedger(ledger_path)
    events = [_make_event(i) for i in range(6)]
    for evt in events:
        ledger.append_event(evt, timestamp_utc="2027-01-01T00:00:00+00:00", persist=False)
    ledger.save()

    root = ledger.root_hash()
    proof = ledger.generate_inclusion_proof(4)

    # verify_sha384_audit_inclusion: valid object and dict proof
    ok_res = verify_sha384_audit_inclusion(events[4], proof, root)
    assert ok_res.valid is True
    assert ok_res.details["digest_alg"] == DIGEST_ALG
    assert ok_res.details["merkle_root"] == root
    assert ok_res.details["proof_length"] == len(proof.siblings)

    ok_dict_res = verify_sha384_audit_inclusion(events[4], proof.to_dict(), root)
    assert ok_dict_res.valid is True

    # verify_sha384_audit_inclusion: tampered fails closed
    bad_evt = dict(events[4])
    bad_evt["actor"] = "agent-tampered"
    bad_res = verify_sha384_audit_inclusion(bad_evt, proof, root)
    assert bad_res.valid is False

    bad_root_res = verify_sha384_audit_inclusion(events[4], proof, _flip_hex_char(root))
    assert bad_root_res.valid is False

    # verify_sha384_audit_ledger_file: intact -> valid=True
    intact_file_res = verify_sha384_audit_ledger_file(ledger_path)
    assert intact_file_res.valid is True
    assert intact_file_res.entry_count == 6
    assert intact_file_res.merkle_root == root
    assert intact_file_res.details["digest_alg"] == DIGEST_ALG

    # verify_sha384_audit_ledger_file: tampered -> valid=False
    raw = ledger_path.read_bytes()
    tampered_bytes = raw.replace(b"policy_decision", b"policy_decisioN", 1)
    assert tampered_bytes != raw
    tampered_path = tmp_path / "live_audit_tampered.jsonl"
    tampered_path.write_bytes(tampered_bytes)
    tampered_file_res = verify_sha384_audit_ledger_file(tampered_path)
    assert tampered_file_res.valid is False

    # verify_sha384_audit_ledger_file: missing file -> valid=False
    missing_path = tmp_path / "does_not_exist.jsonl"
    missing_res = verify_sha384_audit_ledger_file(missing_path)
    assert missing_res.valid is False
    assert missing_res.entry_count == 0
    assert missing_res.merkle_root == EMPTY_TREE_ROOT
