"""Behavioral and adversarial tests for FF-1 #8924 shift graph auditor."""
from __future__ import annotations

from fractalpus.supervisor.lifecycle import audit_shift_graph_for_lifecycle
from fractalpus.supervisor.shift_graph_auditor import (
    ShiftGraphAuditReport,
    ShiftNode,
    audit_shift_graph,
    parse_shift_tier,
)


def test_empty_graph_is_healthy() -> None:
    report = audit_shift_graph([])
    assert report.healthy is True
    assert report.checked_count == 0
    assert report.violations == []
    assert report.violation_codes == []


def test_valid_l0_to_l3_tree_passes() -> None:
    nodes = [
        ShiftNode(node_id="l0-main", tier="L0", parent_id=None, status="active", role="orchestrator"),
        ShiftNode(node_id="l1-core", tier="L1", parent_id="l0-main", status="active", role="coordinator"),
        ShiftNode(node_id="l2-ff", tier=2, parent_id="l1-core", status="active", role="lead"),
        ShiftNode(node_id="l3-ff1", tier="L3", parent_id="l2-ff", status="active", role="builder"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is True
    assert report.checked_count == 4
    assert report.violations == []
    assert report.orphan_node_ids == []
    assert report.cycle_node_ids == []
    assert report.tier_inversion_node_ids == []
    assert report.depth_violation_node_ids == []


def test_orphaned_l2_with_retired_l1_fails_closed() -> None:
    nodes = [
        ShiftNode(node_id="l0-1", tier="L0", status="active"),
        ShiftNode(node_id="l1-old", tier="L1", parent_id="l0-1", status="retired"),
        ShiftNode(node_id="l2-live", tier="L2", parent_id="l1-old", status="active"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is False
    assert report.orphan_node_ids == ["l2-live"]
    assert "ORPHAN_RETIRED_PARENT" in report.violation_codes


def test_multi_hop_orphan_subtree_flags_l2_and_l3() -> None:
    nodes = [
        ShiftNode(node_id="l0-1", tier="L0", status="active"),
        ShiftNode(node_id="l1-old", tier="L1", parent_id="l0-1", status="archived"),
        ShiftNode(node_id="l2-live", tier="L2", parent_id="l1-old", status="active"),
        ShiftNode(node_id="l3-live", tier="L3", parent_id="l2-live", status="active"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is False
    assert report.orphan_node_ids == ["l2-live", "l3-live"]
    codes_by_node = {(v.node_id, v.code) for v in report.violations}
    assert ("l2-live", "ORPHAN_RETIRED_PARENT") in codes_by_node
    assert ("l3-live", "ORPHAN_ANCESTOR") in codes_by_node


def test_missing_parent_and_descendant_fail_closed() -> None:
    nodes = [
        ShiftNode(node_id="l2-orphan", tier="L2", parent_id="l1-missing", status="active"),
        ShiftNode(node_id="l3-child", tier="L3", parent_id="l2-orphan", status="active"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is False
    assert report.orphan_node_ids == ["l2-orphan", "l3-child"]
    codes_by_node = {(v.node_id, v.code) for v in report.violations}
    assert ("l2-orphan", "ORPHAN_MISSING_PARENT") in codes_by_node
    assert ("l3-child", "ORPHAN_ANCESTOR") in codes_by_node


def test_cycles_and_self_loops_fail_closed() -> None:
    nodes = [
        ShiftNode(node_id="a", tier="L1", parent_id="b", status="active"),
        ShiftNode(node_id="b", tier="L2", parent_id="a", status="active"),
        ShiftNode(node_id="self", tier="L1", parent_id="self", status="active"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is False
    assert report.cycle_node_ids == ["a", "b", "self"]
    assert "PARENT_CHILD_CYCLE" in report.violation_codes


def test_tier_inversion_equal_and_reversed_fail_closed() -> None:
    nodes = [
        ShiftNode(node_id="l2-root", tier="L2", status="active"),
        ShiftNode(node_id="l1-child", tier="L1", parent_id="l2-root", status="active"),
        ShiftNode(node_id="l1-peer", tier="L1", parent_id="l1-child", status="active"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is False
    assert report.tier_inversion_node_ids == ["l1-child", "l1-peer"]
    assert "TIER_INVERSION" in report.violation_codes


def test_illegal_l4_plus_depth_fails_closed() -> None:
    nodes = [
        ShiftNode(node_id="l3-parent", tier="L3", status="active"),
        ShiftNode(node_id="l4-bad", tier="L4", parent_id="l3-parent", status="active"),
        ShiftNode(node_id="l5-bad", tier=5, parent_id="l4-bad", status="active"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is False
    assert report.depth_violation_node_ids == ["l4-bad", "l5-bad"]
    assert "ILLEGAL_DEPTH_L4_PLUS" in report.violation_codes


def test_retired_leaf_does_not_trigger_false_positive_orphan() -> None:
    nodes = [
        ShiftNode(node_id="l1-retired", tier="L1", parent_id="l0-gone", status="retired"),
    ]
    report = audit_shift_graph(nodes)
    assert report.healthy is True
    assert report.orphan_node_ids == []
    assert report.violations == []


def test_lifecycle_wiring_helper_delegates() -> None:
    raw = [
        {"node_id": "l0-root", "tier": "L0", "status": "active"},
        {"node_id": "l1-sub", "tier": "L1", "parent_id": "l0-root", "status": "active"},
    ]
    report = audit_shift_graph_for_lifecycle(raw)
    assert isinstance(report, ShiftGraphAuditReport)
    assert report.healthy is True
    assert report.checked_count == 2
    assert parse_shift_tier("L3+") == 3
    assert parse_shift_tier("bad") is None
