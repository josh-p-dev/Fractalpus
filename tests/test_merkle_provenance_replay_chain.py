"""Behavioral tests for Merkle-provenance ledger replay protection and chain verification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance.ledger import (
    GENESIS_HASH,
    LedgerEntry,
    MerkleFrontier,
    MerkleProvenanceLedger,
    canonical_json_bytes,
    compute_entry_hash,
    hash_leaf,
)
from fractalpus.merkle_provenance.verifier import (
    _verify_entry_line,
    verify_consistency_proof,
    verify_inclusion_proof,
    verify_ledger_file,
    verify_ledger_incremental,
    verify_slsa_bundle,
)


def _write_entries(path: Path, entries: list[dict]) -> None:
    lines = [canonical_json_bytes(item).decode("utf-8") + "\n" for item in entries]
    path.write_text("".join(lines), encoding="utf-8")


def _build_chain(tmp_path: Path, count: int = 3) -> tuple[MerkleProvenanceLedger, Path]:
    ledger_path = tmp_path / "provenance.jsonl"
    ledger = MerkleProvenanceLedger(ledger_path)
    for idx in range(count):
        ledger.record_tool_call(
            actor=f"agent-{idx}",
            tool_name="unit_tool",
            arguments_summary=f"step-{idx}",
            exit_code=0,
        )
    return ledger, ledger_path


def test_valid_chain_append_and_full_offline_verification(tmp_path: Path) -> None:
    ledger, ledger_path = _build_chain(tmp_path, count=4)

    audit = verify_ledger_file(ledger_path)
    assert audit.valid is True
    assert audit.entry_count == 4
    assert audit.merkle_root == ledger.merkle_root()

    proof = ledger.generate_inclusion_proof(2)
    assert verify_inclusion_proof(proof).valid is True

    consistency = ledger.generate_consistency_proof(2, 4)
    assert (
        verify_consistency_proof(
            consistency.old_root, consistency.new_root, consistency
        ).valid
        is True
    )

    inc_res, ckpt = verify_ledger_incremental(ledger_path)
    assert inc_res.valid is True
    assert ckpt is not None
    assert ckpt.tree_size == 4

    ledger.record_tool_call(
        actor="agent-4",
        tool_name="unit_tool",
        arguments_summary="step-4",
        exit_code=0,
    )
    inc_res2, ckpt2 = verify_ledger_incremental(ledger_path, ckpt)
    assert inc_res2.valid is True
    assert ckpt2 is not None
    assert ckpt2.tree_size == 5


def test_rejects_tampered_payload_and_digests(tmp_path: Path) -> None:
    _, ledger_path = _build_chain(tmp_path, count=3)
    raw_entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]

    # Tampered payload without updating leaf_hash
    tampered_payload = [dict(e) for e in raw_entries]
    tampered_payload[1]["payload"] = dict(tampered_payload[1]["payload"], exit_code=99)
    p1 = tmp_path / "tampered_payload.jsonl"
    _write_entries(p1, tampered_payload)
    res1 = verify_ledger_file(p1)
    assert res1.valid is False
    assert res1.failure_seq == 1
    assert "leaf_hash mismatch" in res1.reason

    # Tampered entry_hash
    tampered_entry_hash = [dict(e) for e in raw_entries]
    tampered_entry_hash[1]["entry_hash"] = "a" * 64
    p2 = tmp_path / "tampered_entry_hash.jsonl"
    _write_entries(p2, tampered_entry_hash)
    res2 = verify_ledger_file(p2)
    assert res2.valid is False
    assert res2.failure_seq == 1
    assert "entry_hash mismatch" in res2.reason

    # Tampered merkle_root
    tampered_root = [dict(e) for e in raw_entries]
    tampered_root[2]["merkle_root"] = "b" * 64
    p3 = tmp_path / "tampered_root.jsonl"
    _write_entries(p3, tampered_root)
    res3 = verify_ledger_file(p3)
    assert res3.valid is False
    assert res3.failure_seq == 2
    assert "merkle_root mismatch" in res3.reason


def test_rejects_broken_parent_hash_link(tmp_path: Path) -> None:
    _, ledger_path = _build_chain(tmp_path, count=3)
    raw_entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]

    broken = [dict(e) for e in raw_entries]
    broken[2]["prev_entry_hash"] = "c" * 64
    broken_path = tmp_path / "broken_parent.jsonl"
    _write_entries(broken_path, broken)

    res = verify_ledger_file(broken_path)
    assert res.valid is False
    assert res.failure_seq == 2
    assert "hash-chain break" in res.reason


def test_rejects_replayed_duplicate_sequence_id(tmp_path: Path) -> None:
    _, ledger_path = _build_chain(tmp_path, count=3)
    raw_entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]

    replayed = [raw_entries[0], raw_entries[1], raw_entries[1], raw_entries[2]]
    replayed_path = tmp_path / "replayed_seq.jsonl"
    _write_entries(replayed_path, replayed)

    res = verify_ledger_file(replayed_path)
    assert res.valid is False
    assert res.failure_seq == 2
    assert "non-monotonic seq" in res.reason
    assert "replayed/duplicate" in res.reason


def test_rejects_skipped_non_contiguous_sequence_id(tmp_path: Path) -> None:
    _, ledger_path = _build_chain(tmp_path, count=3)
    raw_entries = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]

    skipped = [raw_entries[0], raw_entries[2]]
    skipped_path = tmp_path / "skipped_seq.jsonl"
    _write_entries(skipped_path, skipped)

    res = verify_ledger_file(skipped_path)
    assert res.valid is False
    assert res.failure_seq == 1
    assert "non-monotonic seq" in res.reason
    assert "skipped/non-contiguous" in res.reason


def test_rejects_duplicate_entry_hash_in_verifier_and_slsa_bundle(tmp_path: Path) -> None:
    ledger, _ = _build_chain(tmp_path, count=2)
    entry0 = ledger.read_entries()[0]

    # Direct unit test of duplicate entry_hash guard in _verify_entry_line
    frontier = MerkleFrontier()
    raw_line = canonical_json_bytes(entry0.to_dict()) + b"\n"
    seen = {entry0.entry_hash}
    new_hash, new_root, err = _verify_entry_line(
        raw_line,
        expected_seq=0,
        prev_entry_hash=entry0.prev_entry_hash,
        frontier=frontier,
        seen_entry_hashes=seen,
    )
    assert new_hash is None
    assert new_root is None
    assert err is not None
    assert err.valid is False
    assert "duplicate entry_hash" in err.reason

    # SLSA bundle duplicate replay rejection
    bundle = ledger.export_slsa_bundle()
    dup_bundle = dict(bundle)
    dup_bundle["entries"] = [bundle["entries"][0], bundle["entries"][0]]
    dup_bundle["inclusion_proofs"] = [
        bundle["inclusion_proofs"][0],
        bundle["inclusion_proofs"][0],
    ]
    bundle_res = verify_slsa_bundle(dup_bundle)
    assert bundle_res.valid is False
    assert "duplicate seq" in bundle_res.reason


def test_rejects_bucket_a_path_leaks_and_missing_file_has_no_full_path(
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / "privacy.jsonl"
    ledger = MerkleProvenanceLedger(ledger_path)

    win_user_path = "C:" + "\\" + "Users" + "\\" + "alice_secret" + "\\" + "notes.txt"
    with pytest.raises(ReceiptPrivacyError):
        ledger.record_action(
            "custom",
            "agent-0",
            {"note": f"leaked {win_user_path}"},
        )

    unix_home_path = "/" + "home" + "/" + "bob_secret" + "/" + "file.txt"
    with pytest.raises(ReceiptPrivacyError):
        ledger.record_action(
            "custom",
            "agent-0",
            {"note": f"leaked {unix_home_path}"},
        )

    missing_dir = tmp_path / ("Users" + "_fake") / "alice_private"
    missing_file = missing_dir / "missing_ledger.jsonl"
    res = verify_ledger_file(missing_file)
    assert res.valid is False
    assert "missing_ledger.jsonl" in res.reason
    assert str(missing_dir) not in res.reason


def test_ledger_entry_from_dict_rejects_boolean_seq() -> None:
    core = {
        "seq": 0,
        "timestamp_utc": "2026-01-01T00:00:00Z",
        "action_type": "custom",
        "actor": "agent-0",
        "payload": {"ok": True},
        "prev_entry_hash": GENESIS_HASH,
    }
    leaf = hash_leaf(core)
    eh = compute_entry_hash(GENESIS_HASH, leaf)
    data = {
        **core,
        "seq": True,
        "leaf_hash": leaf,
        "entry_hash": eh,
        "merkle_root": leaf,
    }
    with pytest.raises(TypeError, match="seq must be an integer"):
        LedgerEntry.from_dict(data)
