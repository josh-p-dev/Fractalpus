"""Tests for IB-2 (#9442) Distributed Bus 4-Tier Topology Policy & Hard L4+ Ceiling Enforcement Verifier."""
from __future__ import annotations

import pytest

from fractalpus.bus_cells.topology_policy_enforcement_verifier import (
    ERR_HARD_L4_CEILING,
    ERR_INVALID_TIER_LABEL,
    ERR_MANIFEST_TOPOLOGY,
    ERR_NATIVE_SWARM_TIER,
    ERR_OWNED_GLOB_OVERLAP,
    ERR_SAME_TIER,
    ERR_SKIP_TIER,
    ERR_UPWARD_TIER,
    compute_receipt_sha384,
    parse_tier,
    verify_enforcement_receipt,
    verify_manifest_topology_enforcement,
    verify_native_swarm_spawn,
    verify_tier_transition,
)


@pytest.mark.parametrize("parent,target", [("L0", "L1"), ("L1", "L2"), ("L2", "L3")])
def test_valid_downward_single_tier_transitions(parent: str, target: str) -> None:
    receipt = verify_tier_transition(parent, target)
    assert receipt["ok"] is True
    assert receipt["violations"] == []
    assert len(receipt["receipt_sha384"]) == 96
    assert verify_enforcement_receipt(receipt) is True


@pytest.mark.parametrize(
    "parent,target,expected_code",
    [
        ("L3", "L4", ERR_HARD_L4_CEILING),
        ("L4", "L5", ERR_HARD_L4_CEILING),
        ("L0", "L99", ERR_HARD_L4_CEILING),
        ("L0", "L2", ERR_SKIP_TIER),
        ("L0", "L3", ERR_SKIP_TIER),
        ("L1", "L3", ERR_SKIP_TIER),
        ("L1", "L1", ERR_SAME_TIER),
        ("L2", "L2", ERR_SAME_TIER),
        ("L3", "L3", ERR_SAME_TIER),
        ("L2", "L1", ERR_UPWARD_TIER),
        ("L3", "L0", ERR_UPWARD_TIER),
        ("L3", "L2", ERR_UPWARD_TIER),
        ("L0", "LX", ERR_INVALID_TIER_LABEL),
        ("INVALID", "L1", ERR_INVALID_TIER_LABEL),
        (None, "L1", ERR_INVALID_TIER_LABEL),
    ],
)
def test_rejected_tier_transitions(parent: object, target: object, expected_code: str) -> None:
    receipt = verify_tier_transition(parent, target)
    assert receipt["ok"] is False
    codes = {v["code"] for v in receipt["violations"]}
    assert expected_code in codes
    assert verify_enforcement_receipt(receipt) is True


def test_native_swarm_only_allowed_at_l3() -> None:
    ok_res = verify_native_swarm_spawn("L3")
    assert ok_res["ok"] is True
    assert verify_enforcement_receipt(ok_res) is True

    for forbidden in ("L0", "L1", "L2"):
        bad = verify_native_swarm_spawn(forbidden)
        assert bad["ok"] is False
        assert any(v["code"] == ERR_NATIVE_SWARM_TIER for v in bad["violations"])
        assert verify_enforcement_receipt(bad) is True

    l4_bad = verify_tier_transition("L4", "L5", is_native_swarm=True)
    assert l4_bad["ok"] is False
    assert any(v["code"] == ERR_HARD_L4_CEILING for v in l4_bad["violations"])


def test_parse_tier() -> None:
    assert parse_tier("L0") == 0
    assert parse_tier("l3") == 3
    assert parse_tier(" L4 ") == 4
    assert parse_tier("L99") == 99
    assert parse_tier("tier1") is None
    assert parse_tier(1) is None


def test_manifest_disjoint_passes() -> None:
    manifest = {
        "epic_issue": "9438",
        "conversations": [
            {
                "slot": "ib1",
                "level": "L3",
                "role": "builder",
                "ticket_issue": "9441",
                "owned_globs": ["fractalpus/alpha.py"],
                "status": "pending",
            },
            {
                "slot": "ib2",
                "level": "L3",
                "role": "builder",
                "ticket_issue": "9442",
                "owned_globs": ["fractalpus/beta.py"],
                "status": "pending",
            },
        ],
    }
    receipt = verify_manifest_topology_enforcement(manifest)
    assert receipt["ok"] is True
    assert receipt["violations"] == []
    assert verify_enforcement_receipt(receipt) is True


def test_manifest_rejects_overlapping_globs_and_l4_ceiling() -> None:
    manifest = {
        "epic_issue": "9438",
        "conversations": [
            {
                "slot": "slot_a",
                "level": "L3",
                "role": "builder",
                "ticket_issue": "9441",
                "owned_globs": ["fractalpus/shared.py"],
                "status": "active",
            },
            {
                "slot": "slot_b",
                "level": "L4",
                "role": "builder",
                "ticket_issue": "9441",
                "owned_globs": ["fractalpus/shared.py"],
                "status": "active",
            },
        ],
    }
    receipt = verify_manifest_topology_enforcement(manifest)
    assert receipt["ok"] is False
    codes = {v["code"] for v in receipt["violations"]}
    assert ERR_HARD_L4_CEILING in codes
    assert ERR_OWNED_GLOB_OVERLAP in codes
    assert ERR_MANIFEST_TOPOLOGY in codes
    assert verify_enforcement_receipt(receipt) is True


def test_receipt_tamper_detection_fail_closed() -> None:
    receipt = verify_tier_transition("L0", "L1")
    assert verify_enforcement_receipt(receipt) is True
    assert receipt["receipt_sha384"] == compute_receipt_sha384(receipt)

    tampered = dict(receipt)
    tampered["ok"] = False
    assert verify_enforcement_receipt(tampered) is False

    missing_digest = {k: v for k, v in receipt.items() if k != "receipt_sha384"}
    assert verify_enforcement_receipt(missing_digest) is False
    assert verify_enforcement_receipt("not-a-dict") is False  # type: ignore[arg-type]


def test_live_org_bus_entrypoint_topology_enforcement() -> None:
    """Exercise live scripts.org_bus entrypoint alongside the topology policy verifier."""
    from fractalpus.bus_cells.topology_policy_cell import (
        evaluate_manifest_topology as cell_evaluate_manifest_topology,
    )
    from scripts import org_bus

    valid_manifest = {
        "epic_issue": "9438",
        "conversations": [
            {
                "slot": "ib1-live",
                "level": "L3",
                "role": "builder",
                "ticket_issue": "9441",
                "owned_globs": ["fractalpus/bus_cells/slot_alpha.py"],
                "status": "pending",
            },
            {
                "slot": "ib2-live",
                "level": "L3",
                "role": "builder",
                "ticket_issue": "9442",
                "owned_globs": ["fractalpus/bus_cells/slot_beta.py"],
                "status": "pending",
            },
        ],
    }
    assert org_bus.evaluate_manifest_topology(valid_manifest) == []
    assert cell_evaluate_manifest_topology(valid_manifest) == []
    assert org_bus.find_owned_glob_overlaps(valid_manifest["conversations"]) == []
    org_bus.assert_no_owned_glob_overlaps(valid_manifest["conversations"])
    valid_receipt = verify_manifest_topology_enforcement(valid_manifest)
    assert valid_receipt["ok"] is True
    assert valid_receipt["violations"] == []
    assert verify_enforcement_receipt(valid_receipt) is True

    conflict_manifest = {
        "epic_issue": "9438",
        "conversations": [
            {
                "slot": "ib-conflict-a",
                "level": "L3",
                "role": "builder",
                "ticket_issue": "9442",
                "owned_globs": ["fractalpus/bus_cells/shared_target.py"],
                "status": "active",
            },
            {
                "slot": "ib-conflict-b",
                "level": "L4",
                "role": "builder",
                "ticket_issue": "9442",
                "owned_globs": ["fractalpus/bus_cells/shared_target.py"],
                "status": "active",
            },
        ],
    }
    warnings = org_bus.evaluate_manifest_topology(conflict_manifest)
    assert any(w.get("code") == "duplicate_role_issue" for w in warnings)
    overlaps = org_bus.find_owned_glob_overlaps(conflict_manifest["conversations"])
    assert len(overlaps) == 1
    with pytest.raises(ValueError, match="overlapping owned_globs"):
        org_bus.assert_no_owned_glob_overlaps(conflict_manifest["conversations"])

    conflict_receipt = verify_manifest_topology_enforcement(conflict_manifest)
    assert conflict_receipt["ok"] is False
    codes = {v["code"] for v in conflict_receipt["violations"]}
    assert ERR_HARD_L4_CEILING in codes
    assert ERR_OWNED_GLOB_OVERLAP in codes
    assert ERR_MANIFEST_TOPOLOGY in codes
    assert verify_enforcement_receipt(conflict_receipt) is True

