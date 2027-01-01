"""Behavioral unit tests for the Deterministic Merkle Chain Integrity Auditor."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.merkle_provenance.chain_integrity_audit import (
    ChainAnomaly,
    ChainIntegrityAuditReportV1,
    audit_chain_entries,
    audit_chain_file,
    audit_chain_integrity,
)

from fractalpus.merkle_provenance import verifier
from fractalpus.merkle_provenance.ledger import (
    EMPTY_TREE_ROOT,
    GENESIS_HASH,
    LedgerEntry,
    MerkleFrontier,
    MerkleProvenanceLedger,
    canonical_json_bytes,
    compute_entry_hash,
    hash_leaf,
)


def _build_ledger(tmp_path: Path, count: int = 4) -> tuple[Path, list[LedgerEntry]]:
    """Create a real multi-entry MerkleProvenanceLedger on disk."""
    ledger_path = tmp_path / "provenance.jsonl"
    ledger = MerkleProvenanceLedger(ledger_path)
    entries: list[LedgerEntry] = []
    for idx in range(count):
        entry = ledger.record_action(
            "tool_call",
            f"agent-{idx}",
            {"step": idx, "tool": "pytest", "status": "ok"},
            timestamp_utc=f"2026-01-01T00:00:0{idx}Z",
            fsync=False,
        )
        entries.append(entry)
    return ledger_path, entries


def _make_entry_dict(
    *,
    seq: int,
    prev_entry_hash: str,
    frontier: MerkleFrontier,
    timestamp_utc: str | None = None,
    action_type: str = "tool_call",
    actor: str = "tester",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a valid entry dict and advance *frontier*."""
    ts = timestamp_utc or f"2026-01-01T00:00:{seq:02d}Z"
    body = payload if payload is not None else {"seq": seq, "ok": True}
    core = {
        "seq": seq,
        "timestamp_utc": ts,
        "action_type": action_type,
        "actor": actor,
        "payload": body,
        "prev_entry_hash": prev_entry_hash,
    }
    leaf_hash = hash_leaf(core)
    entry_hash = compute_entry_hash(prev_entry_hash, leaf_hash)
    merkle_root = frontier.append(leaf_hash)
    return {
        **core,
        "leaf_hash": leaf_hash,
        "entry_hash": entry_hash,
        "merkle_root": merkle_root,
    }


def _write_jsonl(path: Path, records: list[str | dict[str, Any]]) -> Path:
    lines: list[str] = []
    for rec in records:
        if isinstance(rec, str):
            lines.append(rec)
        else:
            lines.append(json.dumps(rec, sort_keys=True, separators=(",", ":")))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def _anomaly_kinds(report: ChainIntegrityAuditReportV1) -> set[str]:
    return {a.kind for a in report.anomalies}


def _expected_receipt_digest(report: ChainIntegrityAuditReportV1) -> str:
    payload = report.to_dict()
    payload.pop("receipt_digest", None)
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def test_valid_chain_file_and_in_memory_sequences(tmp_path: Path) -> None:
    ledger_path, entries = _build_ledger(tmp_path, count=4)
    expected_root = entries[-1].merkle_root
    expected_head = entries[-1].entry_hash

    file_report = audit_chain_file(ledger_path)
    entry_report = audit_chain_entries(entries)
    dict_report = audit_chain_entries([e.to_dict() for e in entries])

    for report in (file_report, entry_report, dict_report):
        assert isinstance(report, ChainIntegrityAuditReportV1)
        assert report.valid is True
        assert report.entry_count == 4
        assert report.merkle_root == expected_root
        assert report.head_hash == expected_head
        assert report.genesis_hash == GENESIS_HASH
        assert report.anomalies == ()
        assert len(report.receipt_digest) == 64
        assert report.receipt_digest == _expected_receipt_digest(report)

    assert file_report.receipt_digest == entry_report.receipt_digest
    assert entry_report.receipt_digest == dict_report.receipt_digest


def test_empty_chain_and_missing_file(tmp_path: Path) -> None:
    empty_seq_report = audit_chain_entries([])
    assert empty_seq_report.valid is True
    assert empty_seq_report.entry_count == 0
    assert empty_seq_report.merkle_root == EMPTY_TREE_ROOT
    assert empty_seq_report.head_hash == GENESIS_HASH
    assert empty_seq_report.anomalies == ()

    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8", newline="\n")
    empty_file_report = audit_chain_file(empty_file)
    assert empty_file_report.valid is True
    assert empty_file_report.entry_count == 0
    assert empty_file_report.merkle_root == EMPTY_TREE_ROOT
    assert empty_file_report.head_hash == GENESIS_HASH
    assert empty_file_report.anomalies == ()
    assert empty_file_report.receipt_digest == empty_seq_report.receipt_digest

    missing_path = tmp_path / "does_not_exist.jsonl"
    missing_fail = audit_chain_file(missing_path, missing_ok=False)
    assert missing_fail.valid is False
    assert missing_fail.entry_count == 0
    assert missing_fail.merkle_root == EMPTY_TREE_ROOT
    assert "missing_file" in _anomaly_kinds(missing_fail)
    assert all(isinstance(a, ChainAnomaly) for a in missing_fail.anomalies)
    assert all(isinstance(a.to_dict(), dict) for a in missing_fail.anomalies)

    missing_allowed = audit_chain_file(missing_path, missing_ok=True)
    assert missing_allowed.valid is True
    assert missing_allowed.entry_count == 0
    assert missing_allowed.merkle_root == EMPTY_TREE_ROOT
    assert missing_allowed.head_hash == GENESIS_HASH
    assert missing_allowed.anomalies == ()


def test_single_byte_payload_tampering_caught(tmp_path: Path) -> None:
    ledger_path, _entries = _build_ledger(tmp_path, count=3)
    raw = ledger_path.read_text(encoding="utf-8")
    tampered = raw.replace('"status":"ok"', '"status":"no"', 1)
    assert tampered != raw
    ledger_path.write_text(tampered, encoding="utf-8", newline="\n")

    report = audit_chain_file(ledger_path)
    assert report.valid is False
    assert "leaf_hash_mismatch" in _anomaly_kinds(report)


def test_modified_entry_hash_and_merkle_root_caught(tmp_path: Path) -> None:
    _ledger_path, entries = _build_ledger(tmp_path, count=3)

    bad_entry_hash_records = [e.to_dict() for e in entries]
    bad_entry_hash_records[1]["entry_hash"] = "a" * 64
    eh_report = audit_chain_entries(bad_entry_hash_records)
    assert eh_report.valid is False
    assert "entry_hash_mismatch" in _anomaly_kinds(eh_report)

    bad_root_records = [e.to_dict() for e in entries]
    bad_root_records[2]["merkle_root"] = "b" * 64
    mr_report = audit_chain_entries(bad_root_records)
    assert mr_report.valid is False
    assert "merkle_root_mismatch" in _anomaly_kinds(mr_report)


def test_sequence_gap_caught() -> None:
    frontier = MerkleFrontier()
    e0 = _make_entry_dict(seq=0, prev_entry_hash=GENESIS_HASH, frontier=frontier)
    e1 = _make_entry_dict(seq=1, prev_entry_hash=e0["entry_hash"], frontier=frontier)
    e3 = _make_entry_dict(seq=3, prev_entry_hash=e1["entry_hash"], frontier=frontier)

    report = audit_chain_entries([e0, e1, e3])
    assert report.valid is False
    assert "seq_gap" in _anomaly_kinds(report)


def test_duplicate_seq_and_fork_detected() -> None:
    frontier = MerkleFrontier()
    e0 = _make_entry_dict(seq=0, prev_entry_hash=GENESIS_HASH, frontier=frontier)
    e1 = _make_entry_dict(
        seq=1,
        prev_entry_hash=e0["entry_hash"],
        frontier=frontier,
        payload={"branch": "left"},
    )
    fork_frontier = MerkleFrontier()
    _make_entry_dict(seq=0, prev_entry_hash=GENESIS_HASH, frontier=fork_frontier)
    e1_fork = _make_entry_dict(
        seq=1,
        prev_entry_hash=e0["entry_hash"],
        frontier=fork_frontier,
        payload={"branch": "right"},
    )

    report = audit_chain_entries([e0, e1, e1_fork])
    assert report.valid is False
    kinds = _anomaly_kinds(report)
    assert "duplicate_seq" in kinds
    assert "fork_detected" in kinds


def test_linkage_break_and_genesis_prev_hash_mismatch() -> None:
    frontier = MerkleFrontier()
    e0 = _make_entry_dict(seq=0, prev_entry_hash=GENESIS_HASH, frontier=frontier)
    e1_bad_link = _make_entry_dict(seq=1, prev_entry_hash="c" * 64, frontier=frontier)

    link_report = audit_chain_entries([e0, e1_bad_link])
    assert link_report.valid is False
    assert "linkage_break" in _anomaly_kinds(link_report)

    gen_frontier = MerkleFrontier()
    wrong_genesis = _make_entry_dict(seq=0, prev_entry_hash="d" * 64, frontier=gen_frontier)
    genesis_report = audit_chain_entries([wrong_genesis])
    assert genesis_report.valid is False
    assert "genesis_prev_hash_mismatch" in _anomaly_kinds(genesis_report)


def test_fail_closed_parse_schema_and_type_anomalies(tmp_path: Path) -> None:
    malformed_path = _write_jsonl(tmp_path / "malformed.jsonl", ["{not valid json"])
    malformed_report = audit_chain_file(malformed_path)
    assert malformed_report.valid is False
    assert "malformed_jsonl" in _anomaly_kinds(malformed_report)

    bad_utf8_path = tmp_path / "bad_utf8.jsonl"
    bad_utf8_path.write_bytes(b"\xff\xfe\n")
    bad_utf8_report = audit_chain_file(bad_utf8_path)
    assert bad_utf8_report.valid is False
    assert "malformed_jsonl" in _anomaly_kinds(bad_utf8_report)

    non_obj_path = _write_jsonl(tmp_path / "non_obj.jsonl", ["[1, 2, 3]"])
    non_obj_report = audit_chain_file(non_obj_path)
    assert non_obj_report.valid is False
    assert "non_object_record" in _anomaly_kinds(non_obj_report)

    non_obj_mem = audit_chain_entries(["not-a-dict"])  # type: ignore[list-item]
    assert non_obj_mem.valid is False
    assert "non_object_record" in _anomaly_kinds(non_obj_mem)

    frontier = MerkleFrontier()
    valid_e0 = _make_entry_dict(seq=0, prev_entry_hash=GENESIS_HASH, frontier=frontier)

    missing_field = dict(valid_e0)
    missing_field.pop("merkle_root")
    missing_report = audit_chain_entries([missing_field])
    assert missing_report.valid is False
    assert "missing_field" in _anomaly_kinds(missing_report)

    invalid_digest = dict(valid_e0)
    invalid_digest["leaf_hash"] = "not-a-sha256"
    digest_report = audit_chain_entries([invalid_digest])
    assert digest_report.valid is False
    assert "invalid_digest" in _anomaly_kinds(digest_report)

    bool_seq = dict(valid_e0)
    bool_seq["seq"] = True
    bool_report = audit_chain_entries([bool_seq])
    assert bool_report.valid is False
    assert "invalid_field_type" in _anomaly_kinds(bool_report)

    neg_seq = dict(valid_e0)
    neg_seq["seq"] = -1
    neg_report = audit_chain_entries([neg_seq])
    assert neg_report.valid is False
    assert "invalid_field_type" in _anomaly_kinds(neg_report)


def test_receipt_digest_determinism_and_sensitivity(tmp_path: Path) -> None:
    ledger_path, entries = _build_ledger(tmp_path, count=3)

    first = audit_chain_file(ledger_path)
    second = audit_chain_file(ledger_path)
    assert first.receipt_digest == second.receipt_digest
    assert first.to_dict() == second.to_dict()

    mutated = [e.to_dict() for e in entries]
    mutated[0]["payload"] = {**mutated[0]["payload"], "status": "changed"}
    mutated_report = audit_chain_entries(mutated)
    assert mutated_report.valid is False
    assert mutated_report.receipt_digest != first.receipt_digest


def test_verifier_wrapper_end_to_end(tmp_path: Path) -> None:
    ledger_path, entries = _build_ledger(tmp_path, count=3)

    direct_file = audit_chain_integrity(ledger_path)
    wrapped_file = verifier.audit_chain_integrity(ledger_path)
    assert isinstance(wrapped_file, ChainIntegrityAuditReportV1)
    assert wrapped_file.valid is True
    assert wrapped_file.receipt_digest == direct_file.receipt_digest

    wrapped_entries = verifier.audit_chain_integrity(entries)
    assert isinstance(wrapped_entries, ChainIntegrityAuditReportV1)
    assert wrapped_entries.valid is True
    assert wrapped_entries.entry_count == 3
    assert wrapped_entries.merkle_root == entries[-1].merkle_root
    assert wrapped_entries.receipt_digest == direct_file.receipt_digest

    wrapped_missing = verifier.audit_chain_integrity(
        tmp_path / "missing.jsonl",
        missing_ok=True,
    )
    assert wrapped_missing.valid is True
    assert wrapped_missing.entry_count == 0
    assert wrapped_missing.merkle_root == EMPTY_TREE_ROOT
