"""Real behavioral tests for streaming, tamper-proof incremental Merkle verification."""

from __future__ import annotations

import json
import tracemalloc
from pathlib import Path

from fractalpus.merkle_provenance.ledger import (
    CNSA2_EMPTY_TREE_ROOT,
    MerkleFrontier,
    MerkleProvenanceLedger,
    compute_merkle_root,
    hash_leaf,
)
from fractalpus.merkle_provenance.verifier import (
    verify_ledger_file,
    verify_ledger_incremental,
)


def _populate_ledger(path: Path, count: int) -> MerkleProvenanceLedger:
    ledger = MerkleProvenanceLedger(path)
    for idx in range(count):
        ledger.record_tool_call(
            actor="builder",
            tool_name=f"tool_{idx}",
            arguments_summary=f"call {idx}",
            exit_code=0,
            fsync=False,
        )
    return ledger


def test_merkle_frontier_matches_recursive_rfc6962_root() -> None:
    frontier = MerkleFrontier()
    leaves: list[str] = []
    assert frontier.root() == CNSA2_EMPTY_TREE_ROOT

    for i in range(1, 35):
        leaf = hash_leaf({"idx": i})
        leaves.append(leaf)
        assert frontier.append(leaf) == compute_merkle_root(leaves)
        assert frontier.size == i


def test_clean_chain_and_incremental_resume(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    ledger = _populate_ledger(ledger_path, 4)

    res1, cp1 = verify_ledger_incremental(ledger_path)
    assert res1.valid is True
    assert res1.entry_count == 4
    assert cp1 is not None
    assert cp1.tree_size == 4

    # Unchanged re-verify keeps checkpoint valid.
    res_same, cp_same = verify_ledger_incremental(ledger_path, cp1)
    assert res_same.valid is True
    assert res_same.reason == "ok (unchanged)"
    assert cp_same == cp1

    # Append 3 more entries and verify incrementally.
    for idx in range(4, 7):
        ledger.record_tool_call(
            actor="builder",
            tool_name=f"tool_{idx}",
            arguments_summary=f"call {idx}",
            exit_code=0,
            fsync=False,
        )

    res2, cp2 = verify_ledger_incremental(ledger_path, cp1)
    assert res2.valid is True
    assert res2.entry_count == 7
    assert cp2 is not None
    assert cp2.tree_size == 7
    assert cp2.merkle_root == ledger.merkle_root()


def test_mid_chain_mutation_detected_in_full_and_incremental(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    _populate_ledger(ledger_path, 6)

    res_init, cp = verify_ledger_incremental(ledger_path)
    assert res_init.valid is True
    assert cp is not None

    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[2])
    tampered["payload"]["arguments_summary"] = "tampered payload"
    lines[2] = json.dumps(tampered, sort_keys=True, separators=(",", ":"))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    full_res = verify_ledger_file(ledger_path)
    assert full_res.valid is False
    assert full_res.failure_seq == 2
    assert "leaf_hash mismatch" in full_res.reason

    inc_res, inc_cp = verify_ledger_incremental(ledger_path, cp)
    assert inc_res.valid is False
    assert inc_cp is None
    assert inc_res.failure_seq == 2


def test_truncated_tail_and_missing_newline_fail_closed(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    _populate_ledger(ledger_path, 5)
    _, cp = verify_ledger_incremental(ledger_path)
    assert cp is not None

    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    # Drop trailing entry entirely.
    ledger_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")

    res_trunc = verify_ledger_file(ledger_path, expected_checkpoint=cp)
    assert res_trunc.valid is False
    assert "truncated" in res_trunc.reason

    inc_trunc, inc_cp = verify_ledger_incremental(ledger_path, cp)
    assert inc_trunc.valid is False
    assert inc_cp is None
    assert "truncated" in inc_trunc.reason

    # Missing trailing newline.
    ledger_path.write_text("\n".join(lines), encoding="utf-8")
    res_nl = verify_ledger_file(ledger_path)
    assert res_nl.valid is False
    assert "newline" in res_nl.reason


def test_digest_mismatch_prev_hash_and_merkle_root(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    _populate_ledger(ledger_path, 4)

    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    orig_lines = list(lines)

    # Bad prev_entry_hash.
    bad_prev = json.loads(lines[1])
    bad_prev["prev_entry_hash"] = "a" * 64
    lines[1] = json.dumps(bad_prev, sort_keys=True, separators=(",", ":"))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res_prev = verify_ledger_file(ledger_path)
    assert res_prev.valid is False
    assert res_prev.failure_seq == 1
    assert "hash-chain break" in res_prev.reason

    # Bad stored merkle_root.
    lines = list(orig_lines)
    bad_root = json.loads(lines[3])
    bad_root["merkle_root"] = "b" * 64
    lines[3] = json.dumps(bad_root, sort_keys=True, separators=(",", ":"))
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res_root = verify_ledger_file(ledger_path)
    assert res_root.valid is False
    assert res_root.failure_seq == 3
    assert "merkle_root mismatch" in res_root.reason


def test_corrupt_jsonl_line_fails_closed(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    _populate_ledger(ledger_path, 3)

    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    lines[1] = "{not valid json"
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    res = verify_ledger_file(ledger_path)
    assert res.valid is False
    assert res.failure_seq == 1
    assert "corrupt JSONL" in res.reason


def test_streaming_verification_uses_bounded_memory(tmp_path: Path) -> None:
    ledger_path = tmp_path / "large_ledger.jsonl"
    ledger = MerkleProvenanceLedger(ledger_path)
    # Build a multi-MB ledger file with large payloads.
    big_chunk = "x" * 32768
    for idx in range(64):
        ledger.record_tool_call(
            actor="builder",
            tool_name="bulk_emit",
            arguments_summary=big_chunk,
            exit_code=0,
            metadata={"i": idx},
            fsync=False,
        )

    file_size = ledger_path.stat().st_size
    assert file_size > 2_000_000

    tracemalloc.start()
    res, cp = verify_ledger_incremental(ledger_path)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert res.valid is True
    assert res.entry_count == 64
    assert cp is not None
    # Streaming peak memory must be far smaller than the total ledger file size.
    assert peak < file_size
