"""Behavioral tests for P48.2 Merkle provenance receipt chain."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.merkle_provenance.ledger import (
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    VALID_ACTION_TYPES,
    ChainCheckpoint,
    InclusionProof,
    MerkleProvenanceLedger,
    canonical_json_bytes,
    hash_leaf,
)
from fractalpus.merkle_provenance.verifier import (
    verify_consistency_proof,
    verify_inclusion_proof,
    verify_ledger_file,
    verify_ledger_incremental,
)


def _flip_hex_nibble(hex_str: str, index: int = 0) -> str:
    chars = list(hex_str)
    orig = chars[index].lower()
    chars[index] = "0" if orig != "0" else "1"
    return "".join(chars)


def _setup_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MerkleProvenanceLedger:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path / ".ops"))
    return MerkleProvenanceLedger(tmp_path / "provenance.jsonl")


class TestCanonicalSerializationAndMerkleRoot:
    def test_key_order_invariance_nested_dicts(self) -> None:
        obj_a = {
            "z": 1,
            "a": {"beta": [1, 2, {"y": True, "x": False}], "alpha": "ok"},
            "m": "value",
        }
        obj_b = {
            "m": "value",
            "a": {"alpha": "ok", "beta": [1, 2, {"x": False, "y": True}]},
            "z": 1,
        }
        assert canonical_json_bytes(obj_a) == canonical_json_bytes(obj_b)
        assert hash_leaf(obj_a) == hash_leaf(obj_b)

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_floats_raise_value_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_value: float
    ) -> None:
        with pytest.raises(ValueError):
            canonical_json_bytes({"score": bad_value})

        ledger = _setup_ledger(tmp_path, monkeypatch)
        with pytest.raises(ValueError):
            ledger.record_action("custom", "tester", {"score": bad_value})


class TestTypedRecordersAndProofs:
    def test_typed_recorders_and_action_types(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert "pr_gate_receipt" in VALID_ACTION_TYPES
        assert "s0_cutover_proof" in VALID_ACTION_TYPES
        assert "release_train_artifact" in VALID_ACTION_TYPES

        ledger = _setup_ledger(tmp_path, monkeypatch)

        e0 = ledger.record_pr_gate_receipt(
            "ci-bot",
            pr_number=42,
            head_sha="a" * 40,
            gate_name="unit-tests",
            passed=True,
            checks=[{"name": "pytest", "status": "ok"}],
            metadata={"attempt": 1},
        )
        assert e0.action_type == "pr_gate_receipt"
        assert e0.payload["passed"] is True
        assert e0.payload["pr_number"] == 42
        assert e0.payload["checks"] == [{"name": "pytest", "status": "ok"}]
        assert e0.payload["metadata"] == {"attempt": 1}

        e1 = ledger.record_pr_gate_receipt(
            "ci-bot",
            pr_number=43,
            head_sha="b" * 40,
            gate_name="lint",
            passed=False,
        )
        assert e1.action_type == "pr_gate_receipt"
        assert e1.payload["passed"] is False

        e2 = ledger.record_s0_cutover_proof(
            "release-bot",
            cutover_id="s0-2026-12-30",
            binary_sha256="c" * 64,
            status="verified",
            contract_version="2.0",
            metadata={"region": "local"},
        )
        assert e2.action_type == "s0_cutover_proof"
        assert e2.payload["contract_version"] == "2.0"
        assert e2.payload["metadata"] == {"region": "local"}

        e3 = ledger.record_release_train_artifact(
            "release-bot",
            release_tag="v1.2.3",
            artifact_name="fractalpus.whl",
            artifact_sha256="d" * 64,
            pr_numbers=[41, 42, 43],
            metadata={"channel": "stable"},
        )
        assert e3.action_type == "release_train_artifact"
        assert e3.payload["pr_numbers"] == [41, 42, 43]
        assert e3.payload["metadata"] == {"channel": "stable"}

        # Inclusion proofs for every entry
        for seq in range(4):
            inc = ledger.generate_inclusion_proof(seq)
            res = verify_inclusion_proof(inc)
            assert res.valid is True, res.reason

        # Consistency proof from 2 -> 4
        cons = ledger.generate_consistency_proof(2, 4)
        res_cons = verify_consistency_proof(cons.old_root, cons.new_root, cons)
        assert res_cons.valid is True, res_cons.reason

        # verify_ledger_file without and with expected_checkpoint
        cp = ledger.snapshot_checkpoint()
        audit_plain = verify_ledger_file(ledger.path)
        assert audit_plain.valid is True
        assert audit_plain.entry_count == 4
        assert audit_plain.merkle_root == cp.merkle_root

        audit_cp = verify_ledger_file(ledger.path, expected_checkpoint=cp)
        assert audit_cp.valid is True

        # verify_ledger_incremental
        inc_audit, inc_cp = verify_ledger_incremental(ledger.path, None)
        assert inc_audit.valid is True
        assert inc_cp == cp


class TestSingleBitTamperRejection:
    def _populate(self, ledger: MerkleProvenanceLedger, count: int = 4) -> None:
        for i in range(count):
            ledger.record_action("custom", "tester", {"idx": i, "msg": f"entry-{i}"})

    def test_tamper_leaf_payload(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        self._populate(ledger)

        lines = ledger.path.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[1])
        obj["payload"]["msg"] = "entry-1-tampered"
        lines[1] = json.dumps(obj)
        ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = verify_ledger_file(ledger.path)
        assert res.valid is False
        assert res.failure_seq == 1

    def test_tamper_leaf_hash(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        self._populate(ledger)

        lines = ledger.path.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[1])
        obj["leaf_hash"] = _flip_hex_nibble(obj["leaf_hash"])
        lines[1] = json.dumps(obj)
        ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = verify_ledger_file(ledger.path)
        assert res.valid is False
        assert res.failure_seq == 1

    def test_tamper_entry_hash(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        self._populate(ledger)

        lines = ledger.path.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[1])
        obj["entry_hash"] = _flip_hex_nibble(obj["entry_hash"])
        lines[1] = json.dumps(obj)
        ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = verify_ledger_file(ledger.path)
        assert res.valid is False
        assert res.failure_seq == 1

    def test_tamper_intermediate_merkle_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        self._populate(ledger)

        lines = ledger.path.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[1])
        obj["merkle_root"] = _flip_hex_nibble(obj["merkle_root"])
        lines[1] = json.dumps(obj)
        ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = verify_ledger_file(ledger.path)
        assert res.valid is False
        assert res.failure_seq == 1

    def test_tamper_final_merkle_root(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        self._populate(ledger)

        lines = ledger.path.read_text(encoding="utf-8").splitlines()
        obj = json.loads(lines[-1])
        obj["merkle_root"] = _flip_hex_nibble(obj["merkle_root"])
        lines[-1] = json.dumps(obj)
        ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = verify_ledger_file(ledger.path)
        assert res.valid is False
        assert res.failure_seq == 3

    def test_tamper_inclusion_proof(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        self._populate(ledger)
        proof = ledger.generate_inclusion_proof(1)

        bad_leaf = InclusionProof(
            seq=proof.seq,
            tree_size=proof.tree_size,
            leaf_hash=_flip_hex_nibble(proof.leaf_hash),
            merkle_root=proof.merkle_root,
            siblings=proof.siblings,
        )
        assert verify_inclusion_proof(bad_leaf).valid is False

        bad_root = InclusionProof(
            seq=proof.seq,
            tree_size=proof.tree_size,
            leaf_hash=proof.leaf_hash,
            merkle_root=_flip_hex_nibble(proof.merkle_root),
            siblings=proof.siblings,
        )
        assert verify_inclusion_proof(bad_root).valid is False

        side, sib_hash = proof.siblings[0]
        bad_sibs = ((side, _flip_hex_nibble(sib_hash)),) + proof.siblings[1:]
        bad_siblings = InclusionProof(
            seq=proof.seq,
            tree_size=proof.tree_size,
            leaf_hash=proof.leaf_hash,
            merkle_root=proof.merkle_root,
            siblings=bad_sibs,
        )
        assert verify_inclusion_proof(bad_siblings).valid is False

        empty_siblings = InclusionProof(
            seq=proof.seq,
            tree_size=proof.tree_size,
            leaf_hash=proof.leaf_hash,
            merkle_root=proof.merkle_root,
            siblings=(),
        )
        assert verify_inclusion_proof(empty_siblings).valid is False


class TestCorruptionAndTruncationDetection:
    def test_truncated_trailing_json_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        ledger.record_action("custom", "tester", {"idx": 0})
        cp = ledger.snapshot_checkpoint()
        ledger.record_action("custom", "tester", {"idx": 1})

        raw = ledger.path.read_bytes()
        ledger.path.write_bytes(raw[:-10])

        res_full = verify_ledger_file(ledger.path)
        assert res_full.valid is False
        assert res_full.failure_seq == 1

        res_inc, out_cp = verify_ledger_incremental(ledger.path, cp)
        assert res_inc.valid is False
        assert out_cp is None

    def test_deleted_tail_entries_vs_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        for i in range(4):
            ledger.record_action("custom", "tester", {"idx": i})
        cp = ledger.snapshot_checkpoint()

        lines = ledger.path.read_text(encoding="utf-8").splitlines()
        ledger.path.write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")

        res_full = verify_ledger_file(ledger.path, expected_checkpoint=cp)
        assert res_full.valid is False

        res_inc, out_cp = verify_ledger_incremental(ledger.path, cp)
        assert res_inc.valid is False
        assert out_cp is None

    def test_history_rewrite_detected_with_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)
        for i in range(3):
            ledger.record_action("custom", "tester", {"idx": i})
        cp = ledger.snapshot_checkpoint()

        # Rebuild a completely valid ledger with different content of the same length
        alt_ledger = MerkleProvenanceLedger(tmp_path / "alt.jsonl")
        for i in range(3):
            alt_ledger.record_action("custom", "tester", {"idx": i, "rewritten": True})

        res = verify_ledger_file(alt_ledger.path, expected_checkpoint=cp)
        assert res.valid is False


class TestIncrementalVerificationWaves:
    def test_multi_wave_append_and_checkpoint_roundtrip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ledger = _setup_ledger(tmp_path, monkeypatch)

        # Empty checkpoint round-trip check
        empty_cp = ChainCheckpoint(
            tree_size=0,
            merkle_root=EMPTY_TREE_ROOT,
            last_entry_hash=GENESIS_HASH,
            byte_offset=0,
        )
        assert ChainCheckpoint.from_dict(empty_cp.to_dict()) == empty_cp

        # Wave 1
        ledger.record_pr_gate_receipt("ci", 1, "a" * 40, "gate-1", True)
        ledger.record_pr_gate_receipt("ci", 2, "b" * 40, "gate-2", True)
        res1, cp1 = verify_ledger_incremental(ledger.path, None)
        assert res1.valid is True
        assert cp1 is not None
        assert cp1.tree_size == 2
        assert ChainCheckpoint.from_dict(cp1.to_dict()) == cp1

        # Unchanged re-check
        res1_again, cp1_again = verify_ledger_incremental(ledger.path, cp1)
        assert res1_again.valid is True
        assert cp1_again == cp1

        # Wave 2
        ledger.record_s0_cutover_proof("rel", "cut-1", "c" * 64, "verified")
        res2, cp2 = verify_ledger_incremental(ledger.path, cp1)
        assert res2.valid is True
        assert cp2 is not None
        assert cp2.tree_size == 3
        assert cp2.merkle_root != cp1.merkle_root
        assert cp2.last_entry_hash != cp1.last_entry_hash
        assert cp2.byte_offset > cp1.byte_offset

        # Wave 3
        ledger.record_release_train_artifact("rel", "v1.0.0", "pkg.whl", "d" * 64, pr_numbers=[1, 2])
        ledger.record_action("custom", "ops", {"wave": 3})
        res3, cp3 = verify_ledger_incremental(ledger.path, cp2)
        assert res3.valid is True
        assert cp3 is not None
        assert cp3.tree_size == 5
        assert cp3 == ledger.snapshot_checkpoint()
