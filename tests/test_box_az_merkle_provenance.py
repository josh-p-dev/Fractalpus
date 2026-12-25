"""Tests for Zero-Trust Cryptographic Action-Provenance Merkle Ledger (SLSA-for-Agents)."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID, HOSTED_JEV_PRICING_BASIS
from fractalpus.jev_receipts import ReceiptPrivacyError
from fractalpus.merkle_provenance import (
    ConsistencyProof,
    InclusionProof,
    MerkleProvenanceLedger,
    SLSA_PREDICATE_TYPE,
    hash_leaf_bytes,
    hash_node_bytes,
    verify_checkpoint_signature,
    verify_consistency_proof,
    verify_inclusion_proof,
    verify_ledger_file,
    verify_slsa_bundle,
)


def _populate_lifecycle_ledger(ledger: MerkleProvenanceLedger) -> None:
    ledger.record_tool_call(
        "L2:builder:cid-1",
        "edit_file",
        "updated ledger.py",
        exit_code=0,
        duration_ms=42.5,
    )
    ledger.record_jev_receipt(
        "L2:builder:cid-1",
        "jev-call-001",
        input_tokens=1000,
        output_tokens=200,
        cache_hit=False,
        status="ok",
    )
    ledger.record_git_commit(
        "L2:builder:cid-1",
        "a" * 40,
        "feat/boxaz-2132-merkle-provenance",
        summary="feat(merkle-provenance): add ledger",
        files_changed=["fractalpus/merkle_provenance/ledger.py"],
    )
    ledger.record_test_verdict(
        "L3:verifier:cid-2",
        "tests/test_box_az_merkle_provenance.py",
        True,
        passed_count=12,
        failed_count=0,
        duration_ms=180.0,
    )
    ledger.record_pr_merge(
        "L1:cos:cid-0",
        2132,
        "b" * 40,
        branch="feat/boxaz-2132-merkle-provenance",
        issue_number=2132,
    )


def test_full_agent_lifecycle_and_ssot_jev_receipt(tmp_path: Path) -> None:
    ledger_path = tmp_path / "provenance.jsonl"
    ledger = MerkleProvenanceLedger(ledger_path)
    _populate_lifecycle_ledger(ledger)

    audit = verify_ledger_file(ledger_path)
    assert audit.valid is True
    assert audit.entry_count == 5
    assert audit.failure_seq is None

    entries = ledger.read_entries()
    jev_entry = entries[1]
    assert jev_entry.action_type == "jev_receipt"
    assert jev_entry.payload["model"] == HOSTED_JEV_MODEL_ID
    assert jev_entry.payload["pricing_basis"] == HOSTED_JEV_PRICING_BASIS
    assert jev_entry.payload["estimated_cost_usd"] is not None

    bundle = ledger.export_slsa_bundle()
    assert bundle["predicate_type"] == SLSA_PREDICATE_TYPE
    assert bundle["tree_size"] == 5
    res = verify_slsa_bundle(bundle)
    assert res.valid is True

    # Tampering a single field in the SLSA bundle must fail closed
    tampered_bundle = json.loads(json.dumps(bundle))
    tampered_bundle["entries"][2]["payload"]["summary"] = "forged commit summary"
    tampered_res = verify_slsa_bundle(tampered_bundle)
    assert tampered_res.valid is False


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 8, 9, 17])
def test_inclusion_proofs_all_leaves_various_sizes(tmp_path: Path, size: int) -> None:
    ledger = MerkleProvenanceLedger(tmp_path / f"ledger_{size}.jsonl")
    for i in range(size):
        ledger.record_action("custom", f"actor-{i}", {"index": i, "note": f"item-{i}"})

    for seq in range(size):
        proof = ledger.generate_inclusion_proof(seq)
        res = verify_inclusion_proof(proof)
        assert res.valid is True, f"Failed for size={size}, seq={seq}: {res.reason}"
        # O(log N) compactness check
        assert len(proof.siblings) <= size.bit_length()


def test_consistency_proofs_honest_append_vs_rewritten_history(tmp_path: Path) -> None:
    ledger = MerkleProvenanceLedger(tmp_path / "consistent.jsonl")
    checkpoints: list[tuple[int, str]] = []

    for i in range(1, 18):
        ledger.record_action("tool_call", "L2:builder", {"step": i})
        if i in {1, 2, 3, 5, 8, 13, 17}:
            checkpoints.append((i, ledger.merkle_root()))

    # Every pair (old_size <= new_size) must verify cleanly
    for idx_a, (old_size, old_root) in enumerate(checkpoints):
        for new_size, new_root in checkpoints[idx_a:]:
            proof = ledger.generate_consistency_proof(old_size, new_size)
            res = verify_consistency_proof(old_root, new_root, proof)
            assert res.valid is True, (
                f"Consistency failed for {old_size}->{new_size}: {res.reason}"
            )

    # Rewritten history at same size must FAIL consistency against original old_root
    forked = MerkleProvenanceLedger(tmp_path / "forked.jsonl")
    for i in range(1, 18):
        val = 999 if i == 2 else i
        forked.record_action("tool_call", "L2:builder", {"step": val})

    orig_old_size, orig_old_root = checkpoints[3]  # size=5
    forked_new_root = forked.merkle_root()
    forged_proof = forked.generate_consistency_proof(orig_old_size, 17)
    # Supplying the honest old_root against the forked tree's proof must fail
    tampered_proof = ConsistencyProof(
        old_size=orig_old_size,
        new_size=17,
        old_root=orig_old_root,
        new_root=forked_new_root,
        proof_hashes=forged_proof.proof_hashes,
    )
    res_fail = verify_consistency_proof(orig_old_root, forked_new_root, tampered_proof)
    assert res_fail.valid is False


def test_adversarial_tamper_suite_fails_closed(tmp_path: Path) -> None:
    base_path = tmp_path / "base.jsonl"
    ledger = MerkleProvenanceLedger(base_path)
    for i in range(6):
        ledger.record_action("custom", "L2:builder", {"step": i, "msg": f"hello-{i}"})

    orig_lines = base_path.read_text(encoding="utf-8").splitlines()

    # 1. Mutate 1 character in a payload at seq=3
    mutated_path = tmp_path / "mutated.jsonl"
    lines_mut = list(orig_lines)
    lines_mut[3] = lines_mut[3].replace("hello-3", "hello-X")
    mutated_path.write_text("\n".join(lines_mut) + "\n", encoding="utf-8")
    res_mut = verify_ledger_file(mutated_path)
    assert res_mut.valid is False
    assert res_mut.failure_seq == 3

    # 2. Delete a middle line (seq=2)
    deleted_path = tmp_path / "deleted.jsonl"
    lines_del = orig_lines[:2] + orig_lines[3:]
    deleted_path.write_text("\n".join(lines_del) + "\n", encoding="utf-8")
    res_del = verify_ledger_file(deleted_path)
    assert res_del.valid is False
    assert res_del.failure_seq == 2

    # 3. Swap two entries (seq=1 and seq=2)
    swapped_path = tmp_path / "swapped.jsonl"
    lines_swap = list(orig_lines)
    lines_swap[1], lines_swap[2] = lines_swap[2], lines_swap[1]
    swapped_path.write_text("\n".join(lines_swap) + "\n", encoding="utf-8")
    res_swap = verify_ledger_file(swapped_path)
    assert res_swap.valid is False
    assert res_swap.failure_seq == 1

    # 4. Forge a sibling hash in an inclusion proof
    proof = ledger.generate_inclusion_proof(2)
    bad_siblings = list(proof.siblings)
    side0, hash0 = bad_siblings[0]
    flipped = ("0" if hash0[0] != "0" else "1") + hash0[1:]
    bad_siblings[0] = (side0, flipped)
    forged_proof = InclusionProof(
        seq=proof.seq,
        tree_size=proof.tree_size,
        leaf_hash=proof.leaf_hash,
        merkle_root=proof.merkle_root,
        siblings=tuple(bad_siblings),
    )
    assert verify_inclusion_proof(forged_proof).valid is False

    # 5. RFC 6962 second-preimage domain separation: leaf(left||right) != node(left, right)
    left = b"\xaa" * 32
    right = b"\xbb" * 32
    assert hash_leaf_bytes(left + right) != hash_node_bytes(left, right)


def test_privacy_rail_rejects_secrets_and_raw_images(tmp_path: Path) -> None:
    ledger = MerkleProvenanceLedger(tmp_path / "privacy.jsonl")

    forbidden_payloads = [
        {"note": "Authorization: Bearer " + "super_secret_token_123456"},
        {"api_key": "sk-proj-" + "1234567890abcdef1234567890"},
        {"token_val": "ghp_" + "1234567890abcdefghij1234567890"},
        {"img": "data:image/png;base64," + "iVBORw0KGgoAAAANSUhEUgAAAAUA"},
        {"raw_b64": "iVBORw0KGgo" + "AAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"},
        {"raw_bytes": b"\x89PNG\r\n\x1a\n"},
    ]

    for bad in forbidden_payloads:
        with pytest.raises(ReceiptPrivacyError):
            ledger.record_action("custom", "L2:builder", bad)

    # Ledger file must not have been created or polluted by rejected writes
    assert not ledger.path.exists()


def test_hmac_checkpoint_signing(tmp_path: Path) -> None:
    ledger = MerkleProvenanceLedger(tmp_path / "signed.jsonl")
    _populate_lifecycle_ledger(ledger)
    key = b"zero-trust-signing-key-32-bytes!"

    sig = ledger.sign_checkpoint(key)
    assert verify_checkpoint_signature(sig, key) is True
    assert verify_checkpoint_signature(sig, b"wrong-key") is False


def test_offline_verification_performance_500_entries(tmp_path: Path) -> None:
    ledger_path = tmp_path / "perf500.jsonl"
    # Build 500 valid chained entries directly in memory and flush once for fast test setup
    ledger = MerkleProvenanceLedger(ledger_path)
    from fractalpus.merkle_provenance.ledger import (
        GENESIS_HASH,
        LedgerEntry,
        canonical_json_bytes,
        compute_entry_hash,
        compute_merkle_root,
        hash_leaf,
    )

    prev_hash = GENESIS_HASH
    leaves: list[str] = []
    lines: list[str] = []
    for seq in range(500):
        core = {
            "seq": seq,
            "timestamp_utc": "2026-12-25T10:00:00Z",
            "action_type": "tool_call",
            "actor": "L2:builder:perf",
            "payload": {"tool_name": "read_file", "seq": seq},
            "prev_entry_hash": prev_hash,
        }
        lh = hash_leaf(core)
        eh = compute_entry_hash(prev_hash, lh)
        leaves.append(lh)
        prev_hash = eh
        # Final entry gets exact full Merkle root
        root = compute_merkle_root(leaves) if seq == 499 else lh
        entry = LedgerEntry(
            seq=seq,
            timestamp_utc=core["timestamp_utc"],
            action_type=core["action_type"],
            actor=core["actor"],
            payload=core["payload"],
            prev_entry_hash=core["prev_entry_hash"],
            leaf_hash=lh,
            entry_hash=eh,
            merkle_root=root,
        )
        lines.append(canonical_json_bytes(entry.to_dict()).decode("utf-8"))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    t0 = time.perf_counter()
    audit = verify_ledger_file(ledger_path)
    elapsed_s = time.perf_counter() - t0

    assert audit.valid is True
    assert audit.entry_count == 500
    assert elapsed_s < 0.5, f"Offline verification of 500 entries took {elapsed_s:.3f}s"

    # Also verify inclusion proof generation + verification is fast
    proof = ledger.generate_inclusion_proof(250)
    assert verify_inclusion_proof(proof).valid is True


def test_cli_merkle_autodiscovery_and_roundtrip(tmp_path: Path) -> None:
    ledger_path = tmp_path / "cli_ledger.jsonl"
    bundle_path = tmp_path / "bundle.json"

    rec = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "merkle",
            "record",
            "--ledger",
            str(ledger_path),
            "--action",
            "tool_call",
            "--actor",
            "L2:builder:cli",
            "--payload-json",
            '{"tool_name":"pytest","exit_code":0}',
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rec.returncode == 0, rec.stderr

    ver = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "merkle",
            "verify",
            "--ledger",
            str(ledger_path),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver.returncode == 0, ver.stderr
    ver_data = json.loads(ver.stdout)
    assert ver_data["valid"] is True
    assert ver_data["entry_count"] == 1

    prv = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "merkle",
            "prove",
            "--ledger",
            str(ledger_path),
            "--seq",
            "0",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert prv.returncode == 0, prv.stderr
    prv_data = json.loads(prv.stdout)
    assert verify_inclusion_proof(InclusionProof.from_dict(prv_data)).valid is True

    exp = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "merkle",
            "export-slsa",
            "--ledger",
            str(ledger_path),
            "--out",
            str(bundle_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert exp.returncode == 0, exp.stderr
    loaded_bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert verify_slsa_bundle(loaded_bundle).valid is True
