"""Tests for GN-3 (#9171) multi-ring canary rollback & monotonic epoch verifier."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fractalpus.upgrade_cells.canary_ring_controller import (
    RING_ORDER,
    CanaryRingController,
    compute_cohort_target_count,
    run_rollback_verification,
)
from fractalpus.upgrade_cells.canary_ring_rollback_verifier import (
    CanaryRingRollbackVerifier,
    RingRollbackVerificationReceipt,
    compute_receipt_sha384,
    verify_epoch_monotonic,
    verify_multi_ring_canary_rollback,
    verify_receipt_integrity,
)


def test_clean_full_ring_convergence() -> None:
    receipt = verify_multi_ring_canary_rollback(
        fleet_size=20,
        baseline_epoch=10,
        baseline_version="5.21.0",
        target_epoch=11,
        target_version="5.22.0",
    )
    assert receipt.ok is True
    assert receipt.converged is True
    assert receipt.halted_at_ring is None
    assert receipt.rollback_triggered is False
    assert receipt.epoch_regression_rejected is False
    assert receipt.controller_state == "COMPLETE"
    assert [s.ring for s in receipt.stages] == list(RING_ORDER)
    assert all(s.promoted and not s.halted and not s.rolled_back for s in receipt.stages)
    assert receipt.final_ring_epochs == {"canary": 11, "early": 11, "general": 11}
    assert receipt.final_ring_versions == {
        "canary": "5.22.0",
        "early": "5.22.0",
        "general": "5.22.0",
    }
    assert receipt.rollback_actions == ()
    assert len(receipt.receipt_sha384) == hashlib.sha384().digest_size * 2
    assert receipt.verify_integrity() is True


def test_canary_ring_parity_failure_halts_and_rolls_back() -> None:
    fleet_size = 20
    canary_target = compute_cohort_target_count(fleet_size, "canary")
    receipt = verify_multi_ring_canary_rollback(
        fleet_size=fleet_size,
        baseline_epoch=3,
        baseline_version="5.20.0",
        target_epoch=4,
        target_version="5.21.0",
        ring_outcomes={"canary": [False] * canary_target},
    )
    assert receipt.ok is False
    assert receipt.converged is False
    assert receipt.rollback_triggered is True
    assert receipt.halted_at_ring == "canary"
    assert receipt.controller_state == "PAUSED"
    assert len(receipt.stages) == 1
    assert receipt.stages[0].ring == "canary"
    assert receipt.stages[0].rolled_back is True
    assert receipt.stages[0].halted is True
    assert receipt.final_ring_epochs == {"canary": 3, "early": 3, "general": 3}
    assert receipt.final_ring_versions == {
        "canary": "5.20.0",
        "early": "5.20.0",
        "general": "5.20.0",
    }
    assert len(receipt.rollback_actions) == 1
    assert receipt.rollback_actions[0].from_epoch == 4
    assert receipt.rollback_actions[0].to_epoch == 3
    assert receipt.verify_integrity() is True


def test_early_ring_parity_failure_halts_general_and_rolls_back_early() -> None:
    fleet_size = 20
    early_target = compute_cohort_target_count(fleet_size, "early")
    receipt = verify_multi_ring_canary_rollback(
        fleet_size=fleet_size,
        baseline_epoch=7,
        baseline_version="5.20.1",
        target_epoch=8,
        target_version="5.21.1",
        ring_outcomes={
            "canary": [True] * compute_cohort_target_count(fleet_size, "canary"),
            "early": [False] * early_target,
        },
    )
    assert receipt.ok is False
    assert receipt.converged is False
    assert receipt.rollback_triggered is True
    assert receipt.halted_at_ring == "early"
    assert receipt.controller_state == "PAUSED"
    assert [s.ring for s in receipt.stages] == ["canary", "early"]
    # Prior healthy canary stays at target epoch; early rolled back; general untouched at baseline.
    assert receipt.final_ring_epochs == {"canary": 8, "early": 7, "general": 7}
    assert receipt.final_ring_versions == {
        "canary": "5.21.1",
        "early": "5.20.1",
        "general": "5.20.1",
    }
    assert receipt.verify_integrity() is True


def test_monotonic_epoch_regression_and_invalid_types_rejected() -> None:
    assert verify_epoch_monotonic(5, 5) is True
    assert verify_epoch_monotonic(5, 6) is True
    assert verify_epoch_monotonic(5, 4) is False
    assert verify_epoch_monotonic(5, True) is False
    assert verify_epoch_monotonic(5, -1) is False
    assert verify_epoch_monotonic(True, 6) is False
    assert verify_epoch_monotonic(5, "6") is False

    receipt = verify_multi_ring_canary_rollback(
        fleet_size=10,
        baseline_epoch=10,
        baseline_version="5.22.0",
        target_epoch=9,
        target_version="5.21.0",
    )
    assert receipt.ok is False
    assert receipt.converged is False
    assert receipt.epoch_regression_rejected is True
    assert receipt.rollback_triggered is False
    assert receipt.controller_state == "PAUSED"
    assert receipt.stages == ()
    assert receipt.verify_integrity() is True


def test_receipt_integrity_and_round_trip() -> None:
    receipt = verify_multi_ring_canary_rollback(
        fleet_size=10,
        baseline_epoch=1,
        baseline_version="1.0.0",
        target_epoch=2,
        target_version="1.1.0",
    )
    as_dict = receipt.to_dict()
    assert compute_receipt_sha384(as_dict) == receipt.receipt_sha384
    assert verify_receipt_integrity(as_dict) is True

    restored = RingRollbackVerificationReceipt.from_dict(as_dict)
    assert restored == receipt
    assert restored.verify_integrity() is True

    tampered = dict(as_dict)
    tampered["target_version"] = "9.9.9"
    assert verify_receipt_integrity(tampered) is False


def test_proportional_scaling_zero_invented_cap() -> None:
    large_fleet = 2000
    receipt = verify_multi_ring_canary_rollback(
        fleet_size=large_fleet,
        baseline_epoch=1,
        baseline_version="1.0.0",
        target_epoch=2,
        target_version="1.0.1",
    )
    assert receipt.converged is True
    expected_canary = compute_cohort_target_count(large_fleet, "canary")
    expected_early = compute_cohort_target_count(large_fleet, "early")
    expected_general = compute_cohort_target_count(large_fleet, "general")
    assert [s.target_count for s in receipt.stages] == [
        expected_canary,
        expected_early,
        expected_general,
    ]
    assert expected_canary == 100
    assert expected_early == 500
    assert expected_general == 2000


def test_state_path_persistence_round_trip(tmp_path: Path) -> None:
    state_file = tmp_path / "canary_state.json"
    verifier = CanaryRingRollbackVerifier(
        fleet_size=20,
        baseline_epoch=2,
        baseline_version="2.0.0",
        state_path=state_file,
    )
    receipt = verifier.run_staged_upgrade(target_epoch=3, target_version="2.1.0")
    assert receipt.converged is True
    assert state_file.is_file()

    reloaded = CanaryRingController.from_path(state_file)
    assert reloaded.state.state == "COMPLETE"
    assert reloaded.state.fleet_size == 20


def test_controller_run_rollback_verification_delegation() -> None:
    payload = run_rollback_verification(
        fleet_size=20,
        baseline_epoch=4,
        baseline_version="5.21.0",
        target_epoch=5,
        target_version="5.22.0",
    )
    assert payload["ok"] is True
    assert payload["converged"] is True
    assert payload["controller_state"] == "COMPLETE"
    assert verify_receipt_integrity(payload) is True
