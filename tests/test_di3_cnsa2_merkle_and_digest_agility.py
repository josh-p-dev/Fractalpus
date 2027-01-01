"""DI-3 CNSA 2.0 SHA-384/SHA-512 Digest Agility & Merkle Provenance tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.merkle_provenance.ledger import (
    CNSA2_EMPTY_TREE_ROOT,
    CNSA2_GENESIS_HASH,
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    ConsistencyProof,
    InclusionProof,
    LedgerEntry,
    MerkleProvenanceLedger,
    ReleaseMerkleBundle,
    build_release_merkle_tree,
)
from fractalpus.merkle_provenance.proof_bundle import (
    SmartScriptProofBundle,
    build_proof_bundle,
    verify_proof_bundle,
)
from fractalpus.merkle_provenance.verifier import (
    verify_consistency_proof,
    verify_inclusion_proof,
    verify_ledger_file,
    verify_release_merkle_bundle,
)
from fractalpus.security.cnsa2_digest import (
    DEFAULT_DIGEST_ALG,
    generate_dual_checksums,
    hash_bytes,
    is_valid_digest_hex,
    verify_digest,
    verify_dual_checksums,
)


class TestCnsa2DigestPrimitives:
    def test_default_is_sha384_96_hex(self) -> None:
        assert DEFAULT_DIGEST_ALG == "sha384"
        digest = hash_bytes(b"fractalpus-di3")
        assert is_valid_digest_hex(digest, "sha384")
        res = verify_digest(b"fractalpus-di3", digest)
        assert res.ok is True
        assert res.alg == "sha384"
        assert res.legacy_digest is False

    def test_sha512_128_hex(self) -> None:
        digest = hash_bytes(b"fractalpus-di3", alg="sha512")
        assert is_valid_digest_hex(digest, "sha512")
        res = verify_digest(b"fractalpus-di3", digest, alg="sha512")
        assert res.ok is True
        assert res.alg == "sha512"
        assert res.legacy_digest is False

    def test_legacy_sha256_64_hex(self) -> None:
        digest = hash_bytes(b"fractalpus-di3", alg="sha256")
        assert is_valid_digest_hex(digest, "sha256")
        res = verify_digest(b"fractalpus-di3", digest, alg="sha256")
        assert res.ok is True
        assert res.alg == "sha256"
        assert res.legacy_digest is True

    @pytest.mark.parametrize("bad_alg", ["md5", "sha1", "sha-1", "unknown_alg"])
    def test_weak_or_unknown_algorithms_fail_closed(self, bad_alg: str) -> None:
        with pytest.raises(ValueError):
            hash_bytes(b"payload", alg=bad_alg)
        res = verify_digest(b"payload", "0" * 64, alg=bad_alg)
        assert res.ok is False


class TestDualChecksums:
    def test_roundtrip_and_tamper_detection(self, tmp_path: Path) -> None:
        art = tmp_path / "release.bin"
        art.write_bytes(b"release-artifact-bytes-v1")
        manifest = generate_dual_checksums([art], output_dir=tmp_path, base_dir=tmp_path)
        assert is_valid_digest_hex(manifest.sha384["release.bin"], "sha384")
        assert is_valid_digest_hex(manifest.sha256["release.bin"], "sha256")

        ok_res = verify_dual_checksums(tmp_path)
        assert ok_res.ok is True
        assert ok_res.verified_files == ("release.bin",)

        # 1-byte tamper in artifact fails closed
        art.write_bytes(b"release-artifact-bytes-v2")
        tamper_art = verify_dual_checksums(tmp_path)
        assert tamper_art.ok is False

        # Restore artifact, 1-byte tamper in SHA384SUMS.txt fails closed
        art.write_bytes(b"release-artifact-bytes-v1")
        sums_path = tmp_path / "SHA384SUMS.txt"
        original_text = sums_path.read_text(encoding="utf-8")
        flipped = ("0" if original_text[0] != "0" else "1") + original_text[1:]
        sums_path.write_text(flipped, encoding="utf-8")
        tamper_sums = verify_dual_checksums(tmp_path)
        assert tamper_sums.ok is False


class TestMerkleProvenanceCnsa2Defaults:
    def test_constants_preserved_and_cnsa2_added(self) -> None:
        assert is_valid_digest_hex(GENESIS_HASH, "sha256")
        assert is_valid_digest_hex(EMPTY_TREE_ROOT, "sha256")
        assert is_valid_digest_hex(CNSA2_GENESIS_HASH, "sha384")
        assert is_valid_digest_hex(CNSA2_EMPTY_TREE_ROOT, "sha384")

    def test_new_ledger_defaults_to_sha384(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "ledger.jsonl"
        ledger = MerkleProvenanceLedger(ledger_path)
        e0 = ledger.record_action("tool_call", "agent-a", {"tool": "echo"})
        e1 = ledger.record_action("tool_call", "agent-a", {"tool": "ls"})
        assert e0.digest_alg == "sha384"
        assert is_valid_digest_hex(e0.prev_entry_hash, "sha384")
        assert e0.prev_entry_hash == CNSA2_GENESIS_HASH
        assert is_valid_digest_hex(e0.leaf_hash, "sha384")
        assert is_valid_digest_hex(e0.entry_hash, "sha384")
        assert is_valid_digest_hex(e1.merkle_root, "sha384")

        audit = verify_ledger_file(ledger_path)
        assert audit.valid is True
        assert audit.entry_count == 2
        assert audit.details["digest_alg"] == "sha384"
        assert audit.details["legacy_digest"] is False

        inc = ledger.generate_inclusion_proof(1)
        assert inc.digest_alg == "sha384"
        inc_res = verify_inclusion_proof(inc)
        assert inc_res.valid is True
        assert inc_res.details["legacy_digest"] is False

        cons = ledger.generate_consistency_proof(1, 2)
        assert cons.digest_alg == "sha384"
        cons_res = verify_consistency_proof(e0.merkle_root, e1.merkle_root, cons)
        assert cons_res.valid is True
        assert cons_res.details["legacy_digest"] is False

    def test_release_merkle_tree_defaults_to_sha384(self) -> None:
        bundle = build_release_merkle_tree(
            {"alpha": {"status": "ok"}, "beta": {"status": "ok"}}
        )
        assert bundle.digest_alg == "sha384"
        assert is_valid_digest_hex(bundle.merkle_root, "sha384")
        res = verify_release_merkle_bundle(bundle)
        assert res.valid is True
        assert res.details["digest_alg"] == "sha384"
        assert res.details["legacy_digest"] is False

    def test_proof_bundle_defaults_to_sha384(self) -> None:
        bundle = build_proof_bundle(
            {"r1": {"status": "ok"}, "r2": {"status": "pass"}}
        )
        assert bundle.digest_alg == "sha384"
        assert is_valid_digest_hex(bundle.merkle_root, "sha384")
        assert is_valid_digest_hex(bundle.bundle_digest, "sha384")
        res = verify_proof_bundle(bundle)
        assert res.valid is True
        assert res.details["digest_alg"] == "sha384"
        assert res.details["legacy_digest"] is False

    def test_tamper_leaf_and_proof_fail_closed(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "tamper.jsonl"
        ledger = MerkleProvenanceLedger(ledger_path)
        ledger.record_action("tool_call", "agent-a", {"step": 1})
        ledger.record_action("tool_call", "agent-a", {"step": 2})

        inc = ledger.generate_inclusion_proof(0)
        flipped_leaf = ("0" if inc.leaf_hash[0] != "0" else "1") + inc.leaf_hash[1:]
        bad_inc = InclusionProof(
            seq=inc.seq,
            tree_size=inc.tree_size,
            leaf_hash=flipped_leaf,
            merkle_root=inc.merkle_root,
            siblings=inc.siblings,
            digest_alg=inc.digest_alg,
        )
        assert verify_inclusion_proof(bad_inc).valid is False

        raw = ledger_path.read_text(encoding="utf-8")
        ledger_path.write_text(raw.replace('"step":1', '"step":9'), encoding="utf-8")
        assert verify_ledger_file(ledger_path).valid is False


class TestHistoricalSha256BackwardsCompat:
    def test_explicit_sha256_ledger_verifies_with_legacy_flag(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "legacy.jsonl"
        ledger = MerkleProvenanceLedger(ledger_path, digest_alg="sha256")
        e0 = ledger.record_action("tool_call", "agent-legacy", {"n": 0})
        e1 = ledger.record_action("tool_call", "agent-legacy", {"n": 1})
        assert e0.digest_alg == "sha256"
        assert is_valid_digest_hex(e0.merkle_root, "sha256")

        audit = verify_ledger_file(ledger_path)
        assert audit.valid is True
        assert audit.details["digest_alg"] == "sha256"
        assert audit.details["legacy_digest"] is True

        # Appending with a default-constructed ledger preserves existing sha256
        ledger_reopen = MerkleProvenanceLedger(ledger_path)
        e2 = ledger_reopen.record_action("tool_call", "agent-legacy", {"n": 2})
        assert e2.digest_alg == "sha256"
        assert is_valid_digest_hex(e2.merkle_root, "sha256")
        assert verify_ledger_file(ledger_path).valid is True

        cons = ledger_reopen.generate_consistency_proof(1, 2)
        cons_res = verify_consistency_proof(e0.merkle_root, e1.merkle_root, cons)
        assert cons_res.valid is True
        assert cons_res.details["legacy_digest"] is True

    def test_omitted_digest_alg_in_serialized_sha256_objects(self, tmp_path: Path) -> None:
        ledger_path = tmp_path / "legacy_omitted.jsonl"
        ledger = MerkleProvenanceLedger(ledger_path, digest_alg="sha256")
        e0 = ledger.record_action("tool_call", "agent-legacy", {"k": "v"})

        # Strip digest_alg to simulate historical JSONL line
        d = e0.to_dict()
        d.pop("digest_alg", None)
        ledger_path.write_text(json.dumps(d) + "\n", encoding="utf-8")

        parsed_entry = LedgerEntry.from_dict(d)
        assert parsed_entry.digest_alg == "sha256"
        audit = verify_ledger_file(ledger_path)
        assert audit.valid is True
        assert audit.details["digest_alg"] == "sha256"
        assert audit.details["legacy_digest"] is True

        rel = build_release_merkle_tree({"item": {"k": "v"}}, digest_alg="sha256")
        rel_dict = rel.to_dict()
        rel_dict.pop("digest_alg", None)
        parsed_rel = ReleaseMerkleBundle.from_dict(rel_dict)
        assert parsed_rel.digest_alg == "sha256"
        rel_res = verify_release_merkle_bundle(rel_dict)
        assert rel_res.valid is True
        assert rel_res.details["legacy_digest"] is True

        pb = build_proof_bundle({"r1": {"k": "v"}}, digest_alg="sha256")
        pb_dict = pb.to_dict()
        pb_dict.pop("digest_alg", None)
        parsed_pb = SmartScriptProofBundle.from_dict(pb_dict)
        assert parsed_pb.digest_alg == "sha256"
        pb_res = verify_proof_bundle(parsed_pb)
        assert pb_res.valid is True
        assert pb_res.details["digest_alg"] == "sha256"
        assert pb_res.details["legacy_digest"] is True

        cons = ledger.generate_consistency_proof(0, 1)
        cons_dict = cons.to_dict()
        cons_dict.pop("digest_alg", None)
        parsed_cons = ConsistencyProof.from_dict(cons_dict)
        assert parsed_cons.digest_alg == "sha256"
