"""Behavioral tests for ER-1 #8828 staged canary ring rollout & pause controller."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.activation_receipt import (
    build_activation_receipt,
    verify_activation_receipt,
)
from fractalpus.upgrade_cells.canary_ring_controller import (
    DEFAULT_COHORT_RATIOS,
    DEFAULT_PAUSE_FAILURE_THRESHOLD,
    RING_ORDER,
    CanaryRingController,
    PauseFailureReceipt,
    compute_cohort_target_count,
    load_rollout_state,
    save_rollout_state,
)


def test_canary_green_advances_to_early_and_general() -> None:
    """100% green canary advances to early; green early advances to general."""
    assert RING_ORDER == ("canary", "early", "general")
    assert DEFAULT_COHORT_RATIOS["canary"] == 0.05
    assert DEFAULT_PAUSE_FAILURE_THRESHOLD == 0.10

    ctrl = CanaryRingController(fleet_size=20)
    assert ctrl.is_cohort_eligible("canary") is True
    assert ctrl.is_cohort_eligible("early") is False
    assert ctrl.is_cohort_eligible("general") is False

    # canary target for fleet_size=20 @ 0.05 is 1
    ctrl.record_receipt("canary", ok=True, host_id="h1", version="1.0.0")
    res = ctrl.evaluate_and_advance()
    assert res.advanced is True
    assert res.previous_ring == "canary"
    assert res.active_ring == "early"
    assert res.cohort_target_count == 1
    assert ctrl.is_cohort_eligible("early") is True
    assert ctrl.is_cohort_eligible("general") is False

    # early target for fleet_size=20 @ 0.25 is 5
    for idx in range(5):
        ctrl.record_receipt("early", ok=True, host_id=f"e{idx}", version="1.0.0")
    res2 = ctrl.evaluate_and_advance()
    assert res2.advanced is True
    assert res2.previous_ring == "early"
    assert res2.active_ring == "general"
    assert res2.cohort_target_count == 5
    assert ctrl.is_cohort_eligible("general") is True


def test_insufficient_sample_does_not_advance() -> None:
    """Ring waits until recorded receipt count reaches cohort_target_count."""
    ctrl = CanaryRingController(fleet_size=100)
    # canary target for 100 @ 0.05 is 5
    for idx in range(4):
        ctrl.record_receipt("canary", ok=True, host_id=f"h{idx}")
    res = ctrl.evaluate_and_advance()
    assert res.advanced is False
    assert res.state == "ACTIVE"
    assert res.active_ring == "canary"
    assert res.total_count == 4
    assert res.cohort_target_count == 5


@pytest.mark.parametrize(("passed", "failed"), [(9, 1), (8, 2)])
def test_failure_spike_pauses_and_emits_receipt(passed: int, failed: int) -> None:
    """Exact 10% and >10% failure rates pause rollout and block downstream rings."""
    ctrl = CanaryRingController(fleet_size=200)
    for idx in range(passed):
        ctrl.record_receipt("canary", ok=True, host_id=f"ok-{idx}")
    for idx in range(failed):
        ctrl.record_receipt("canary", ok=False, host_id=f"fail-{idx}", error="boom")

    res = ctrl.evaluate_and_advance()
    assert res.state == "PAUSED"
    assert res.advanced is False
    assert res.failure_receipt is not None
    assert isinstance(res.failure_receipt, PauseFailureReceipt)
    assert res.failure_receipt.ring == "canary"
    assert res.failure_receipt.failed_count == failed
    assert res.failure_receipt.total_count == passed + failed
    assert res.failure_receipt.failure_rate == pytest.approx(failed / (passed + failed))

    # All cohorts blocked while paused
    for ring in RING_ORDER:
        assert ctrl.is_cohort_eligible(ring) is False


def test_proportional_scaling_no_invented_cap() -> None:
    """Cohort counts scale proportionally from 10 hosts to 1,000,000 hosts."""
    assert compute_cohort_target_count(10, "canary") == 1
    assert compute_cohort_target_count(10, "early") == 3
    assert compute_cohort_target_count(10, "general") == 10

    assert compute_cohort_target_count(1_000_000, "canary") == 50_000
    assert compute_cohort_target_count(1_000_000, "early") == 250_000
    assert compute_cohort_target_count(1_000_000, "general") == 1_000_000


def test_atomic_persistence_round_trip_and_fail_closed(tmp_path: Path) -> None:
    """Valid state round-trips atomically; corrupt/truncated/invalid JSON raises ValueError."""
    state_path = tmp_path / "rollout_state.json"
    ctrl = CanaryRingController(fleet_size=40, state_path=state_path)
    ctrl.record_receipt("canary", ok=True, host_id="h1", version="2.0.0")
    save_rollout_state(state_path, ctrl.state)

    loaded = load_rollout_state(state_path)
    assert loaded.fleet_size == 40
    assert len(loaded.receipts["canary"]) == 1

    # Corrupt JSON
    state_path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="corrupt rollout state"):
        load_rollout_state(state_path)

    # Truncated / empty file
    state_path.write_text("   ", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_rollout_state(state_path)

    # Wrong top-level type
    state_path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        load_rollout_state(state_path)

    # Missing required field
    bad_payload = loaded.to_dict()
    del bad_payload["fleet_size"]
    state_path.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(ValueError, match="missing required field: fleet_size"):
        load_rollout_state(state_path)


def test_manual_pause_and_resume() -> None:
    """Manual pause blocks cohorts; resume restores ACTIVE state."""
    ctrl = CanaryRingController(fleet_size=20)
    receipt = ctrl.pause("operator hold", ring="canary", failure_rate=0.0, failed_count=0, total_count=0)
    assert receipt.reason == "operator hold"
    assert ctrl.state.state == "PAUSED"
    assert ctrl.is_cohort_eligible("canary") is False

    ctrl.resume(reason="cleared")
    assert ctrl.state.state == "ACTIVE"
    assert ctrl.state.failure_receipt is None
    assert ctrl.is_cohort_eligible("canary") is True


def test_activation_receipt_integration_and_sha256_integrity(tmp_path: Path) -> None:
    """build_activation_receipt attaches canary_ring_status before computing receipt_sha256."""
    state_path = tmp_path / "ring_state.json"

    ok_receipt = build_activation_receipt(
        activated_version="5.30.0",
        activated_commit_sha="deadbeef",
        python_site_packages={},
        plugin_json_version="5.30.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2027-01-01T00:00:00Z",
        tier1_canary_ok=True,
        rollout_ring="canary",
        rollout_fleet_size=20,
        rollout_state_path=state_path,
    )
    assert ok_receipt["canary_ring_status"]["advanced"] is True
    assert ok_receipt["canary_ring_status"]["active_ring"] == "early"
    assert verify_activation_receipt(ok_receipt)["ok"] is True

    # Failure receipt on early ring pauses rollout
    fail_receipt = build_activation_receipt(
        activated_version="5.30.0",
        activated_commit_sha="deadbeef",
        python_site_packages={},
        plugin_json_version="5.30.0",
        native_binary_sha256="",
        recycled_mcp_pids=[],
        activated_utc="2027-01-01T00:05:00Z",
        tier1_canary_ok=False,
        rollout_ring="early",
        rollout_state_path=state_path,
    )
    assert fail_receipt["canary_ring_status"]["state"] == "PAUSED"
    assert fail_receipt["canary_ring_status"]["failure_receipt"] is not None
    assert verify_activation_receipt(fail_receipt)["ok"] is True


def test_invalid_inputs_raise_value_error() -> None:
    """Invalid fleet_size, bool, and unknown ring raise ValueError."""
    with pytest.raises(ValueError):
        compute_cohort_target_count(0, "canary")
    with pytest.raises(ValueError):
        compute_cohort_target_count(-5, "canary")
    with pytest.raises(ValueError):
        compute_cohort_target_count(True, "canary")
    with pytest.raises(ValueError):
        compute_cohort_target_count(10, "unknown")
    with pytest.raises(ValueError):
        CanaryRingController(fleet_size=0)
