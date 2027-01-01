"""Tests for GP-2 #9162 living-memory tombstone GC & active-graph integrity verifier."""

from __future__ import annotations

import math
from datetime import datetime, timezone

from fractalpus.memory_cells.supersession_tombstone_reconciler import (
    MemorySupersessionNode,
    reconcile_and_gc_memory_tombstones,
)
from fractalpus.memory_cells.tombstone_graph_integrity_verifier import (
    TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION,
    TombstoneGCReceipt,
    verify_and_gc_tombstone_graph,
)

FIXED_NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc)


def test_empty_graph_is_valid_and_deterministic() -> None:
    receipt = verify_and_gc_tombstone_graph([], retention_seconds=3600, now=FIXED_NOW)
    assert isinstance(receipt, TombstoneGCReceipt)
    assert receipt.schema_version == TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION
    assert receipt.graph_valid is True
    assert receipt.status == "ok"
    assert receipt.retained_active_ids == ()
    assert receipt.retained_tombstone_ids == ()
    assert receipt.pruned_ids == ()
    assert receipt.pruned_count == 0
    assert receipt.dangling_active_pointers == ()
    assert receipt.errors == ()
    assert receipt.created_at == FIXED_NOW.isoformat()
    payload = receipt.to_dict()
    assert payload["schema_version"] == TOMBSTONE_GRAPH_INTEGRITY_SCHEMA_VERSION
    assert payload["pruned_ids"] == []
    assert payload["pruned_count"] == 0


def test_prunes_expired_unreferenced_tombstones_only() -> None:
    nodes = [
        MemorySupersessionNode(
            id="old_chain_a",
            superseded_by="head",
            timestamp="2027-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="recent_chain_b",
            superseded_by="head",
            timestamp="2027-01-10T11:30:00Z",
        ),
        MemorySupersessionNode(
            id="old_standalone_tomb",
            status="tombstone",
            timestamp="2027-01-05T00:00:00+00:00",
        ),
        MemorySupersessionNode(
            id="no_timestamp_tomb",
            status="archived",
            timestamp="",
        ),
        MemorySupersessionNode(
            id="head",
            superseded_by=None,
            timestamp="2027-01-10T11:55:00Z",
        ),
    ]
    receipt = verify_and_gc_tombstone_graph(
        nodes,
        retention_seconds=3600,
        now=FIXED_NOW,
    )
    assert receipt.graph_valid is True
    assert receipt.status == "pruned"
    assert receipt.retained_active_ids == ("head",)
    assert receipt.pruned_ids == ("old_chain_a", "old_standalone_tomb")
    assert receipt.pruned_count == 2
    assert receipt.retained_tombstone_ids == ("no_timestamp_tomb", "recent_chain_b")
    assert receipt.dangling_active_pointers == ()
    assert receipt.errors == ()


def test_preserves_expired_tombstone_when_referenced_by_active_node() -> None:
    nodes = [
        MemorySupersessionNode(
            id="tomb_pinned",
            superseded_by="active_head",
            timestamp="2026-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="tomb_unreferenced",
            superseded_by="active_head",
            timestamp="2026-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="active_head",
            superseded_by=None,
            timestamp="2027-01-10T12:00:00Z",
        ),
    ]
    receipt = verify_and_gc_tombstone_graph(
        nodes,
        retention_seconds=60,
        now="2027-01-10T14:00:00+02:00",
        active_references={"active_head": ["tomb_pinned"]},
    )
    assert receipt.graph_valid is True
    assert receipt.status == "pruned"
    assert receipt.retained_active_ids == ("active_head",)
    assert receipt.retained_tombstone_ids == ("tomb_pinned",)
    assert receipt.pruned_ids == ("tomb_unreferenced",)
    assert receipt.pruned_count == 1
    assert receipt.created_at == FIXED_NOW.isoformat()


def test_retention_none_keeps_all_tombstones() -> None:
    nodes = [
        {"id": "t1", "superseded_by": "a1", "timestamp": "2020-01-01T00:00:00Z"},
        {"id": "a1", "superseded_by": None, "timestamp": "2027-01-10T12:00:00Z"},
    ]
    receipt = verify_and_gc_tombstone_graph(nodes, retention_seconds=None, now=FIXED_NOW)
    assert receipt.graph_valid is True
    assert receipt.status == "ok"
    assert receipt.pruned_ids == ()
    assert receipt.pruned_count == 0
    assert receipt.retained_tombstone_ids == ("t1",)
    assert receipt.retained_active_ids == ("a1",)


def test_dangling_superseded_by_fails_closed() -> None:
    nodes = [
        MemorySupersessionNode(
            id="a",
            superseded_by="missing_target",
            timestamp="2020-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="old_tomb",
            status="tombstone",
            timestamp="2020-01-01T00:00:00Z",
        ),
    ]
    receipt = verify_and_gc_tombstone_graph(nodes, retention_seconds=0, now=FIXED_NOW)
    assert receipt.graph_valid is False
    assert receipt.status == "invalid"
    assert receipt.pruned_count == 0
    assert receipt.pruned_ids == ()
    assert "a->missing_target" in receipt.dangling_active_pointers
    assert receipt.errors


def test_dangling_active_reference_fails_closed() -> None:
    nodes = [
        MemorySupersessionNode(
            id="old_tomb",
            status="tombstone",
            timestamp="2020-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="active_1",
            superseded_by=None,
            timestamp="2027-01-10T12:00:00Z",
        ),
    ]
    receipt = verify_and_gc_tombstone_graph(
        nodes,
        retention_seconds=0,
        now=FIXED_NOW,
        active_references={"active_1": ["ghost_node"]},
    )
    assert receipt.graph_valid is False
    assert receipt.status == "invalid"
    assert receipt.pruned_count == 0
    assert receipt.pruned_ids == ()
    assert receipt.dangling_active_pointers == ("active_1->ghost_node",)
    assert any("ghost_node" in err for err in receipt.errors)


def test_cycles_duplicates_and_empty_ids_fail_closed() -> None:
    cycle_nodes = [
        MemorySupersessionNode(id="x", superseded_by="y", timestamp="2020-01-01T00:00:00Z"),
        MemorySupersessionNode(id="y", superseded_by="x", timestamp="2020-01-01T00:00:00Z"),
    ]
    r_cycle = verify_and_gc_tombstone_graph(cycle_nodes, retention_seconds=0, now=FIXED_NOW)
    assert r_cycle.graph_valid is False
    assert r_cycle.pruned_count == 0
    assert any("cycle" in err for err in r_cycle.errors)

    dup_nodes = [
        MemorySupersessionNode(id="d", superseded_by=None),
        MemorySupersessionNode(id="d", superseded_by=None),
    ]
    r_dup = verify_and_gc_tombstone_graph(dup_nodes, retention_seconds=0, now=FIXED_NOW)
    assert r_dup.graph_valid is False
    assert r_dup.pruned_count == 0
    assert any("duplicate" in err for err in r_dup.errors)

    empty_nodes = [MemorySupersessionNode(id="  ", superseded_by=None)]
    r_empty = verify_and_gc_tombstone_graph(empty_nodes, retention_seconds=0, now=FIXED_NOW)
    assert r_empty.graph_valid is False
    assert r_empty.pruned_count == 0
    assert any("empty" in err for err in r_empty.errors)


def test_invalid_retention_and_now_fail_closed() -> None:
    nodes = [
        MemorySupersessionNode(id="old", status="tombstone", timestamp="2020-01-01T00:00:00Z"),
    ]
    for bad_retention in (-1.0, math.nan, math.inf):
        receipt = verify_and_gc_tombstone_graph(
            nodes, retention_seconds=bad_retention, now=FIXED_NOW
        )
        assert receipt.graph_valid is False
        assert receipt.pruned_count == 0
        assert any("retention_seconds" in err for err in receipt.errors)

    bad_now = verify_and_gc_tombstone_graph(nodes, retention_seconds=0, now="not-a-timestamp")
    assert bad_now.graph_valid is False
    assert bad_now.pruned_count == 0
    assert any("invalid now timestamp" in err for err in bad_now.errors)


def test_tombstone_source_in_active_references_does_not_block_gc() -> None:
    nodes = [
        MemorySupersessionNode(
            id="tomb_a",
            status="tombstone",
            timestamp="2020-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="tomb_b",
            status="tombstone",
            timestamp="2020-01-01T00:00:00Z",
        ),
        MemorySupersessionNode(
            id="active_ok",
            status="active",
            timestamp="2027-01-10T12:00:00Z",
        ),
    ]
    receipt = verify_and_gc_tombstone_graph(
        nodes,
        retention_seconds=60,
        now=FIXED_NOW,
        active_references={"tomb_a": ["tomb_b", "nonexistent"]},
    )
    assert receipt.graph_valid is True
    assert receipt.pruned_ids == ("tomb_a", "tomb_b")
    assert receipt.pruned_count == 2
    assert receipt.retained_active_ids == ("active_ok",)


def test_reconcile_and_gc_memory_tombstones_live_wiring() -> None:
    nodes = [
        MemorySupersessionNode(id="v1", superseded_by="v2", timestamp="2026-06-01T00:00:00Z"),
        MemorySupersessionNode(id="v2", superseded_by="v3", timestamp="2027-01-10T11:50:00Z"),
        MemorySupersessionNode(id="v3", superseded_by=None, timestamp="2027-01-10T12:00:00Z"),
    ]
    recon, gc = reconcile_and_gc_memory_tombstones(
        nodes,
        retention_seconds=3600,
        now_utc=FIXED_NOW,
    )
    assert recon.reconciled is True
    assert recon.active_ids == ("v3",)
    assert recon.tombstoned_ids == ("v1", "v2")
    assert gc.graph_valid is True
    assert gc.status == "pruned"
    assert gc.pruned_ids == ("v1",)
    assert gc.retained_tombstone_ids == ("v2",)
    assert gc.retained_active_ids == ("v3",)
