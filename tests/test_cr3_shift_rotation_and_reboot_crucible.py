"""CR-3 Shift-Rotation and Simulated Host Reboot Resurrection Crucible tests."""

from __future__ import annotations

from pathlib import Path

from fractalpus.chaos.live_bus_fault_suite import BusChaosSuite
from fractalpus.epistemic.handoff_fidelity_verifier import verify_handoff_fidelity


def test_shift_rotation_and_reboot_resurrection_crucible_e2e(tmp_path: Path) -> None:
    """End-to-end 5 consecutive forced rotations + simulated abrupt host reboot."""
    report = BusChaosSuite().run_all(
        tmp_path,
        scenarios=["shift_rotation_and_reboot_resurrection_crucible"],
    )

    assert report.passed is True
    assert report.total_scenarios == 1
    assert report.failed_count == 0
    assert len(report.receipts) == 1

    receipt = report.receipts[0]
    assert receipt.scenario_id == "shift_rotation_and_reboot_resurrection_crucible"
    assert receipt.recovered is True

    details = receipt.details
    assert details["handoff_fidelity_score"] == 1.0
    assert details["lost_prs"] == 0
    assert details["lost_leases"] == 0
    assert details["founder_interventions"] == 0


def test_verify_handoff_fidelity_detects_dropped_pr_lease_and_stale_parent_cid() -> None:
    """Negative/adversarial falsification test for verify_handoff_fidelity."""
    outgoing = {
        "parent_cid": "cid-shift-1",
        "next_parent_cid": "cid-shift-2",
        "active_epics": ["#8376"],
        "open_prs": ["#9001", "#9002"],
        "active_leases": ["lease-alpha", "lease-beta"],
        "cid_bindings": {
            "child-1": "cid-shift-1",
            "child-2": "cid-shift-1",
        },
        "invariants": ["zero-silent-fallbacks"],
    }
    incoming = {
        "parent_cid": "cid-shift-2",
        "retired_parent_cid": "cid-shift-1",
        "active_epics": ["#8376"],
        "open_prs": ["#9001"],
        "active_leases": ["lease-alpha"],
        "cid_bindings": {
            "child-1": "cid-shift-2",
            "child-2": "cid-shift-1",
        },
        "invariants": ["zero-silent-fallbacks"],
    }

    receipt = verify_handoff_fidelity(
        outgoing,
        incoming,
        expected_parent_cid="cid-shift-2",
        retired_parent_cid="cid-shift-1",
    )

    assert receipt.passed is False
    assert receipt.handoff_fidelity_score < 1.0
    assert receipt.lost_prs > 0
    assert receipt.lost_leases > 0
    assert len(receipt.stale_parent_cids) > 0
