"""Behavioral edge-case tests for fail-closed Merkle provenance ledger & verifier."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merkle_provenance.ledger import (
    CNSA2_GENESIS_HASH,
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    ChainCheckpoint,
    ConsistencyProof,
    InclusionProof,
    LedgerEntry,
    compute_entry_hash,
    hash_leaf,
)
from fractalpus.merkle_provenance.verifier import (
    verify_consistency_proof,
    verify_inclusion_proof,
    verify_ledger_file,
)


def _make_entry(
    *,
    seq: int = 0,
    prev_entry_hash: str = CNSA2_GENESIS_HASH,
    action_type: str = "tool_call",
    actor: str = "test-actor",
    payload: dict[str, Any] | None = None,
) -> LedgerEntry:
    core = {
        "seq": seq,
        "timestamp_utc": "2026-12-31T00:00:00Z",
        "action_type": action_type,
        "actor": actor,
        "payload": payload if payload is not None else {"ok": True},
        "prev_entry_hash": prev_entry_hash,
    }
    leaf_h = hash_leaf(core)
    entry_h = compute_entry_hash(prev_entry_hash, leaf_h)
    return LedgerEntry(
        seq=seq,
        timestamp_utc=core["timestamp_utc"],
        action_type=action_type,
        actor=actor,
        payload=core["payload"],
        prev_entry_hash=prev_entry_hash,
        leaf_hash=leaf_h,
        entry_hash=entry_h,
        merkle_root=leaf_h,
    )


def _write_jsonl(path: Path, entries: list[dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(e, sort_keys=True) + "\n" for e in entries),
        encoding="utf-8",
    )


class TestLedgerEntryFromDict:
    def test_valid_roundtrip(self) -> None:
        entry = _make_entry()
        restored = LedgerEntry.from_dict(entry.to_dict())
        assert restored == entry

    @pytest.mark.parametrize("bad_input", [None, [], "str", 123])
    def test_rejects_non_mapping(self, bad_input: Any) -> None:
        with pytest.raises((TypeError, ValueError)):
            LedgerEntry.from_dict(bad_input)

    @pytest.mark.parametrize("bad_seq", [True, False, -1, "0", 1.5, None])
    def test_rejects_invalid_seq(self, bad_seq: Any) -> None:
        data = _make_entry().to_dict()
        data["seq"] = bad_seq
        with pytest.raises((TypeError, ValueError)):
            LedgerEntry.from_dict(data)

    @pytest.mark.parametrize("field", ["timestamp_utc", "action_type", "actor"])
    @pytest.mark.parametrize("bad_val", [123, None, [], {}])
    def test_rejects_non_str_metadata(self, field: str, bad_val: Any) -> None:
        data = _make_entry().to_dict()
        data[field] = bad_val
        with pytest.raises((TypeError, ValueError)):
            LedgerEntry.from_dict(data)

    def test_rejects_non_mapping_payload(self) -> None:
        data = _make_entry().to_dict()
        data["payload"] = [("k", "v")]
        with pytest.raises((TypeError, ValueError)):
            LedgerEntry.from_dict(data)

    @pytest.mark.parametrize(
        "field", ["prev_entry_hash", "leaf_hash", "entry_hash", "merkle_root"]
    )
    @pytest.mark.parametrize("bad_digest", ["", "abc", "g" * 64, "0" * 63, "0" * 65, 123])
    def test_rejects_invalid_digests(self, field: str, bad_digest: Any) -> None:
        data = _make_entry().to_dict()
        data[field] = bad_digest
        with pytest.raises((TypeError, ValueError)):
            LedgerEntry.from_dict(data)


class TestProofAndCheckpointFromDict:
    def test_inclusion_proof_rejects_malformed(self) -> None:
        entry = _make_entry()
        valid = {
            "seq": 0,
            "tree_size": 1,
            "leaf_hash": entry.leaf_hash,
            "merkle_root": entry.leaf_hash,
            "siblings": [],
        }
        assert InclusionProof.from_dict(valid).seq == 0

        for bad in (None, [], "bad"):
            with pytest.raises((TypeError, ValueError)):
                InclusionProof.from_dict(bad)  # type: ignore[arg-type]

        for bad_int in (True, False, -1, "0", 1.0):
            d = dict(valid, seq=bad_int)
            with pytest.raises((TypeError, ValueError)):
                InclusionProof.from_dict(d)

        for bad_siblings in ("not-a-list", [["left"]], [["up", "0" * 64]], [["left", "xyz"]]):
            d = dict(valid, siblings=bad_siblings)
            with pytest.raises((TypeError, ValueError)):
                InclusionProof.from_dict(d)

    def test_consistency_proof_rejects_malformed(self) -> None:
        valid = {
            "old_size": 0,
            "new_size": 0,
            "old_root": EMPTY_TREE_ROOT,
            "new_root": EMPTY_TREE_ROOT,
            "proof_hashes": [],
        }
        assert ConsistencyProof.from_dict(valid).old_size == 0

        for bad_int in (True, False, -1, "0"):
            d = dict(valid, old_size=bad_int)
            with pytest.raises((TypeError, ValueError)):
                ConsistencyProof.from_dict(d)

        for bad_hashes in ("0" * 64, ["short"], ["z" * 64]):
            d = dict(valid, proof_hashes=bad_hashes)
            with pytest.raises((TypeError, ValueError)):
                ConsistencyProof.from_dict(d)

    def test_checkpoint_rejects_malformed(self) -> None:
        valid = {
            "tree_size": 0,
            "merkle_root": EMPTY_TREE_ROOT,
            "last_entry_hash": GENESIS_HASH,
            "byte_offset": 0,
        }
        assert ChainCheckpoint.from_dict(valid).byte_offset == 0

        for bad_int in (True, False, -1, "10"):
            with pytest.raises((TypeError, ValueError)):
                ChainCheckpoint.from_dict(dict(valid, byte_offset=bad_int))
        with pytest.raises((TypeError, ValueError)):
            ChainCheckpoint.from_dict(dict(valid, merkle_root="not-hex"))


class TestVerifierEdgeCases:
    def test_verify_inclusion_proof_rejects_bool_and_malformed_siblings(self) -> None:
        entry = _make_entry()
        p_bool = InclusionProof(
            seq=False,
            tree_size=True,
            leaf_hash=entry.leaf_hash,
            merkle_root=entry.leaf_hash,
            siblings=(),
        )
        assert not verify_inclusion_proof(p_bool).valid

        p_bad_siblings = InclusionProof(
            seq=0,
            tree_size=2,
            leaf_hash=entry.leaf_hash,
            merkle_root=entry.leaf_hash,
            siblings=(("left",),),  # type: ignore[arg-type]
        )
        assert not verify_inclusion_proof(p_bad_siblings).valid

    def test_verify_consistency_proof_rejects_bool_and_non_seq(self) -> None:
        p_bool = ConsistencyProof(
            old_size=False,
            new_size=True,
            old_root=EMPTY_TREE_ROOT,
            new_root=EMPTY_TREE_ROOT,
            proof_hashes=(),
        )
        assert not verify_consistency_proof(
            EMPTY_TREE_ROOT, EMPTY_TREE_ROOT, p_bool
        ).valid

        p_str_hashes = ConsistencyProof(
            old_size=1,
            new_size=2,
            old_root=EMPTY_TREE_ROOT,
            new_root=EMPTY_TREE_ROOT,
            proof_hashes="0" * 64,  # type: ignore[arg-type]
        )
        assert not verify_consistency_proof(
            EMPTY_TREE_ROOT, EMPTY_TREE_ROOT, p_str_hashes
        ).valid

    def test_ledger_file_rejects_corrupt_records(self, tmp_path: Path) -> None:
        # Invalid UTF-8
        bad_utf8 = tmp_path / "utf8.jsonl"
        bad_utf8.write_bytes(b"\xff\xfe\n")
        res = verify_ledger_file(bad_utf8)
        assert not res.valid
        assert "utf-8" in res.reason.lower()

        # Missing trailing newline
        no_nl = tmp_path / "nonl.jsonl"
        no_nl.write_text(json.dumps(_make_entry().to_dict()), encoding="utf-8")
        res = verify_ledger_file(no_nl)
        assert not res.valid
        assert "newline" in res.reason.lower()

        # Non-dict JSON
        non_dict = tmp_path / "list.jsonl"
        non_dict.write_text("[1, 2, 3]\n", encoding="utf-8")
        res = verify_ledger_file(non_dict)
        assert not res.valid
        assert "object" in res.reason.lower()

    def test_ledger_file_rejects_chain_break_and_non_monotonic_seq(
        self, tmp_path: Path
    ) -> None:
        e0 = _make_entry(seq=0)
        # Non-monotonic seq (skipped 1 -> 2)
        e2 = _make_entry(seq=2, prev_entry_hash=e0.entry_hash)
        skipped = tmp_path / "skipped.jsonl"
        _write_jsonl(skipped, [e0.to_dict(), e2.to_dict()])
        res = verify_ledger_file(skipped)
        assert not res.valid
        assert "non-monotonic" in res.reason.lower()

        # Broken parent hash
        e1_bad_parent = _make_entry(seq=1, prev_entry_hash="a" * 64)
        broken = tmp_path / "broken.jsonl"
        _write_jsonl(broken, [e0.to_dict(), e1_bad_parent.to_dict()])
        res = verify_ledger_file(broken)
        assert not res.valid
        assert "chain break" in res.reason.lower()
