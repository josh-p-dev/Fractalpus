"""Tests for GE-2 #9090 cross-repo living-memory supersession & tombstone reconciler."""

from __future__ import annotations

from datetime import datetime, timezone

from fractalpus.memory_cells.living_issue_sync_verifier import (
    LivingIssueSyncRecord,
    verify_living_issue_memory_sync,
    verify_living_issue_supersessions,
)
from fractalpus.memory_cells.supersession_tombstone_reconciler import (
    MemorySupersessionNode,
    TombstoneReconciliationReceipt,
    reconcile_memory_supersessions,
)

FIXED_NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_empty_graph_reconciles() -> None:
    receipt = reconcile_memory_supersessions([], now_utc=FIXED_NOW)
    assert receipt.reconciled is True
    assert receipt.active_ids == ()
    assert receipt.tombstoned_ids == ()
    assert receipt.canonical_targets == {}
    assert receipt.cycle_ids == ()
    assert receipt.dangling_targets == ()
    assert receipt.duplicate_ids == ()
    assert receipt.errors == ()
    assert receipt.created_at == FIXED_NOW.isoformat()


def test_multihop_chain_tombstones_ancestors() -> None:
    nodes = [
        MemorySupersessionNode(id="A", repo="org/repo-a", superseded_by="B"),
        MemorySupersessionNode(id="B", repo="org/repo-b", superseded_by="C"),
        MemorySupersessionNode(id="C", repo="org/repo-c", superseded_by=None),
    ]
    receipt = reconcile_memory_supersessions(nodes, now_utc=FIXED_NOW)
    assert receipt.reconciled is True
    assert receipt.active_ids == ("C",)
    assert receipt.tombstoned_ids == ("A", "B")
    assert receipt.canonical_targets == {"A": "C", "B": "C", "C": "C"}
    assert receipt.cycle_ids == ()
    assert receipt.dangling_targets == ()
    assert receipt.errors == ()

    round_tripped = TombstoneReconciliationReceipt.from_dict(receipt.to_dict())
    assert round_tripped == receipt


def test_two_node_cycle_fails_closed() -> None:
    nodes = [
        MemorySupersessionNode(id="A", superseded_by="B"),
        MemorySupersessionNode(id="B", superseded_by="A"),
    ]
    receipt = reconcile_memory_supersessions(nodes, now_utc=FIXED_NOW)
    assert receipt.reconciled is False
    assert receipt.cycle_ids == ("A", "B")
    assert receipt.active_ids == ()
    assert receipt.tombstoned_ids == ()
    assert any("cycle detected" in err and "A" in err and "B" in err for err in receipt.errors)


def test_self_cycle_fails_closed() -> None:
    nodes = [MemorySupersessionNode(id="A", superseded_by="A")]
    receipt = reconcile_memory_supersessions(nodes, now_utc=FIXED_NOW)
    assert receipt.reconciled is False
    assert receipt.cycle_ids == ("A",)
    assert receipt.active_ids == ()
    assert receipt.tombstoned_ids == ()
    assert any("A -> A" in err for err in receipt.errors)


def test_dangling_target_fails_closed() -> None:
    nodes = [
        MemorySupersessionNode(id="A", superseded_by="B"),
        MemorySupersessionNode(id="B", superseded_by="MISSING"),
    ]
    receipt = reconcile_memory_supersessions(nodes, now_utc=FIXED_NOW)
    assert receipt.reconciled is False
    assert receipt.dangling_targets == ("MISSING",)
    assert receipt.active_ids == ()
    assert receipt.tombstoned_ids == ()
    assert any("B" in err and "MISSING" in err for err in receipt.errors)


def test_duplicate_node_ids_fail_closed() -> None:
    nodes = [
        MemorySupersessionNode(id="A", superseded_by=None),
        MemorySupersessionNode(id="A", superseded_by="B"),
        MemorySupersessionNode(id="B", superseded_by=None),
    ]
    receipt = reconcile_memory_supersessions(nodes, now_utc=FIXED_NOW)
    assert receipt.reconciled is False
    assert receipt.duplicate_ids == ("A",)
    assert any("duplicate" in err and "A" in err for err in receipt.errors)


def test_disjoint_branches_converge_on_same_head() -> None:
    nodes = [
        {"id": "B1", "superseded_by": "B2", "scope": "repo-1"},
        {"id": "B2", "superseded_by": "HEAD", "scope": "repo-1"},
        {"id": "C1", "superseded_by": "HEAD", "scope": "repo-2"},
        {"id": "HEAD", "superseded_by": None, "scope": "shared"},
        {"id": "SOLO", "superseded_by": None, "scope": "repo-3"},
    ]
    receipt = reconcile_memory_supersessions(nodes, now_utc=FIXED_NOW)
    assert receipt.reconciled is True
    assert receipt.active_ids == ("HEAD", "SOLO")
    assert receipt.tombstoned_ids == ("B1", "B2", "C1")
    assert receipt.canonical_targets == {
        "B1": "HEAD",
        "B2": "HEAD",
        "C1": "HEAD",
        "HEAD": "HEAD",
        "SOLO": "SOLO",
    }


def test_living_issue_sync_verifier_integration() -> None:
    nodes_ok = [
        MemorySupersessionNode(id="org/repo#1", superseded_by="org/repo#2"),
        MemorySupersessionNode(id="org/repo#2", superseded_by="org/repo#3"),
        MemorySupersessionNode(id="org/repo#3", superseded_by=None),
    ]
    ss_receipt = verify_living_issue_supersessions(nodes_ok, now_utc=FIXED_NOW)
    assert ss_receipt.reconciled is True
    assert ss_receipt.active_ids == ("org/repo#3",)
    assert ss_receipt.tombstoned_ids == ("org/repo#1", "org/repo#2")

    records = [
        LivingIssueSyncRecord(
            repo="org/repo",
            issue_number=3,
            state="closed",
            pr_sha="abcdef1",
            decision_log=("Superseded #1 and #2",),
        )
    ]
    ok_report = verify_living_issue_memory_sync(
        records, now_utc=FIXED_NOW, supersession_nodes=nodes_ok
    )
    assert ok_report.synced is True

    nodes_bad = [
        MemorySupersessionNode(id="org/repo#1", superseded_by="org/repo#999"),
    ]
    bad_report = verify_living_issue_memory_sync(
        records, now_utc=FIXED_NOW, supersession_nodes=nodes_bad
    )
    assert bad_report.synced is False
    assert any("org/repo#999" in reason for reason in bad_report.reasons)
