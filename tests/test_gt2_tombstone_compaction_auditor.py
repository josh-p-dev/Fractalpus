"""Tests for GT-2 #9198 living-memory tombstone cycle-free invariant & SHA-384 compaction auditor."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from fractalpus.memory_cells.supersession_tombstone_reconciler import (
    MemorySupersessionNode,
)
from fractalpus.memory_cells.tombstone_compaction_auditor import (
    TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION,
    CompactionAuditReceipt,
    audit_tombstone_compaction,
)
from fractalpus.memory_cells.tombstone_graph_integrity_verifier import (
    verify_gc_and_audit_compaction,
)

FIXED_NOW = datetime(2027, 1, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_empty_graph_passes_deterministically() -> None:
    receipt = audit_tombstone_compaction([], [], now=FIXED_NOW)
    assert isinstance(receipt, CompactionAuditReceipt)
    assert receipt.schema_version == TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION
    assert receipt.audit_passed is True
    assert receipt.status == "passed"
    assert receipt.digests_match is True
    assert receipt.before_active_digest == receipt.after_active_digest
    assert len(receipt.before_active_digest) == hashlib.sha384().digest_size * 2
    assert receipt.before_node_count == 0
    assert receipt.after_node_count == 0
    assert receipt.nodes_removed == 0
    assert receipt.bytes_reduced == 0
    assert receipt.byte_reduction_ratio == 0.0
    assert receipt.dropped_active_ids == ()
    assert receipt.added_active_ids == ()
    assert receipt.mutated_active_ids == ()
    assert receipt.cycle_ids == ()
    assert receipt.cycle_paths == ()
    assert receipt.errors == ()
    assert receipt.created_at == FIXED_NOW.isoformat()
    payload = receipt.to_dict()
    assert payload["audit_passed"] is True
    assert payload["schema_version"] == TOMBSTONE_COMPACTION_AUDIT_SCHEMA_VERSION


def test_lossless_compaction_preserves_sha384_digest_with_exact_metrics() -> None:
    before = [
        MemorySupersessionNode(
            id="tomb_1",
            superseded_by="active_a",
            status="superseded",
            timestamp="2026-01-01T00:00:00Z",
            metadata={"note": "old revision 1"},
        ),
        MemorySupersessionNode(
            id="tomb_2",
            status="tombstone",
            timestamp="2026-01-02T00:00:00Z",
            metadata={"note": "archived standalone"},
        ),
        MemorySupersessionNode(
            id="active_a",
            status="active",
            timestamp="2027-01-10T00:00:00Z",
            metadata={"value": 42, "repo": "Fractalpus"},
        ),
    ]
    after = [before[2]]

    receipt = audit_tombstone_compaction(before, after, now=FIXED_NOW)
    assert receipt.audit_passed is True
    assert receipt.status == "passed"
    assert receipt.digests_match is True
    assert receipt.before_active_digest == receipt.after_active_digest
    assert len(receipt.before_active_digest) == hashlib.sha384().digest_size * 2
    assert receipt.before_node_count == 3
    assert receipt.after_node_count == 1
    assert receipt.nodes_removed == 2
    assert receipt.before_bytes > receipt.after_bytes > 0
    assert receipt.bytes_reduced == receipt.before_bytes - receipt.after_bytes
    assert receipt.byte_reduction_ratio == receipt.bytes_reduced / receipt.before_bytes
    assert receipt.dropped_active_ids == ()
    assert receipt.added_active_ids == ()
    assert receipt.mutated_active_ids == ()
    assert receipt.cycle_ids == ()
    assert receipt.errors == ()


def test_dropping_active_node_fails_closed() -> None:
    node_a = MemorySupersessionNode(id="active_a", status="active", metadata={"k": "v1"})
    node_b = MemorySupersessionNode(id="active_b", status="active", metadata={"k": "v2"})
    tomb = MemorySupersessionNode(id="tomb_1", status="tombstone", timestamp="2026-01-01T00:00:00Z")

    receipt = audit_tombstone_compaction([node_a, node_b, tomb], [node_a], now=FIXED_NOW)
    assert receipt.audit_passed is False
    assert receipt.status == "failed"
    assert receipt.digests_match is False
    assert receipt.dropped_active_ids == ("active_b",)
    assert receipt.added_active_ids == ()
    assert receipt.mutated_active_ids == ()
    assert any("active_b" in err for err in receipt.errors)
    assert any("SHA-384 digest mismatch" in err for err in receipt.errors)


def test_mutating_active_node_payload_same_count_fails_closed() -> None:
    before = [
        MemorySupersessionNode(id="active_a", status="active", metadata={"score": 1}),
        MemorySupersessionNode(id="active_b", status="active", metadata={"score": 2}),
    ]
    after = [
        MemorySupersessionNode(id="active_a", status="active", metadata={"score": 999}),
        MemorySupersessionNode(id="active_b", status="active", metadata={"score": 2}),
    ]

    receipt = audit_tombstone_compaction(before, after, now=FIXED_NOW)
    assert receipt.audit_passed is False
    assert receipt.status == "failed"
    assert receipt.before_node_count == receipt.after_node_count == 2
    assert receipt.nodes_removed == 0
    assert receipt.digests_match is False
    assert receipt.dropped_active_ids == ()
    assert receipt.added_active_ids == ()
    assert receipt.mutated_active_ids == ("active_a",)
    assert any("mutated" in err and "active_a" in err for err in receipt.errors)


def test_two_node_and_three_node_cycles_fail_closed() -> None:
    two_cycle = [
        MemorySupersessionNode(id="n1", superseded_by="n2"),
        MemorySupersessionNode(id="n2", superseded_by="n1"),
    ]
    r2 = audit_tombstone_compaction(two_cycle, two_cycle, now=FIXED_NOW)
    assert r2.audit_passed is False
    assert r2.status == "failed"
    assert r2.cycle_ids == ("n1", "n2")
    assert any("n1 -> n2 -> n1" in path for path in r2.cycle_paths)
    assert any("cycle detected" in err for err in r2.errors)

    three_cycle = [
        MemorySupersessionNode(id="a", superseded_by="b"),
        MemorySupersessionNode(id="b", superseded_by="c"),
        MemorySupersessionNode(id="c", superseded_by="a"),
    ]
    r3 = audit_tombstone_compaction(three_cycle, three_cycle, now=FIXED_NOW)
    assert r3.audit_passed is False
    assert r3.status == "failed"
    assert r3.cycle_ids == ("a", "b", "c")
    assert any("a -> b -> c -> a" in path for path in r3.cycle_paths)
    assert any("cycle detected" in err for err in r3.errors)


def test_cycle_introduced_only_in_after_snapshot_fails_closed() -> None:
    before = [
        MemorySupersessionNode(id="x", superseded_by="y"),
        MemorySupersessionNode(id="y", superseded_by=None),
    ]
    after = [
        MemorySupersessionNode(id="x", superseded_by="y"),
        MemorySupersessionNode(id="y", superseded_by="x"),
    ]
    receipt = audit_tombstone_compaction(before, after, now=FIXED_NOW)
    assert receipt.audit_passed is False
    assert receipt.cycle_ids == ("x", "y")
    assert any("after: cycle detected" in err for err in receipt.errors)


def test_verify_gc_and_audit_compaction_wiring() -> None:
    nodes = [
        MemorySupersessionNode(
            id="old_tomb",
            superseded_by="head",
            timestamp="2026-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="head",
            superseded_by=None,
            timestamp="2027-01-15T11:55:00Z",
            metadata={"payload": "intact"},
        ),
    ]
    gc_receipt, audit_receipt = verify_gc_and_audit_compaction(
        nodes,
        retention_seconds=3600,
        now=FIXED_NOW,
    )
    assert gc_receipt.graph_valid is True
    assert gc_receipt.pruned_ids == ("old_tomb",)
    assert audit_receipt.audit_passed is True
    assert audit_receipt.digests_match is True
    assert audit_receipt.nodes_removed == 1
    assert audit_receipt.bytes_reduced > 0
