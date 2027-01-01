"""Behavioral and adversarial tests for FR-3 #9016 ring convergence reporter."""

from __future__ import annotations

import json

import pytest

from fractalpus.upgrade_cells.canary_ring_controller import CanaryRingController
from fractalpus.upgrade_cells.ring_convergence_reporter import (
    RING_ORDER,
    SCHEMA_VERSION,
    RingBreakdown,
    RingConvergenceReport,
    RingNodeStatus,
    build_ring_convergence_report,
    nodes_from_rollout_receipts,
)

FIXED_TS = "2027-01-01T00:00:00Z"


def _node(
    node_id: str,
    *,
    repo: str = "fractalpus",
    ring: str = "canary",
    target_version: str = "2.0.0",
    current_version: str = "2.0.0",
    state: str = "converged",
    error: str = "",
) -> RingNodeStatus:
    return RingNodeStatus(
        node_id=node_id,
        repo=repo,
        ring=ring,
        target_version=target_version,
        current_version=current_version,
        state=state,
        updated_utc=FIXED_TS,
        error=error,
    )


def test_fully_converged_ring_is_ready() -> None:
    report = build_ring_convergence_report(
        [_node("h1"), _node("h2")],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert report.schema_version == SCHEMA_VERSION
    assert report.total_count == 2
    assert report.converged_count == 2
    assert report.convergence_ratio == 1.0
    assert report.ready_for_next_ring is True
    assert report.failed_node_ids == ()
    assert report.rolled_back_node_ids == ()
    assert report.lagging_node_ids == ()
    assert report.blocking_reasons == ()
    assert report.per_ring["canary"].ready_for_next_ring is True
    assert report.per_ring["early"].ready_for_next_ring is False


def test_partial_lagging_ring_not_ready() -> None:
    report = build_ring_convergence_report(
        [
            _node("h1", state="converged"),
            _node("h2", state="lagging", current_version="1.9.0"),
        ],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert report.convergence_ratio == 0.5
    assert report.lagging_count == 1
    assert report.lagging_node_ids == ("h2",)
    assert report.ready_for_next_ring is False
    assert report.per_ring["canary"].ready_for_next_ring is False


def test_failed_and_rolled_back_nodes_block_promotion() -> None:
    report = build_ring_convergence_report(
        [
            _node("h1", state="converged"),
            _node("h3", state="failed", error="boom"),
            _node("h2", state="rolled_back", current_version="1.9.0"),
        ],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert report.failed_count == 1
    assert report.rolled_back_count == 1
    assert report.failed_node_ids == ("h3",)
    assert report.rolled_back_node_ids == ("h2",)
    assert report.ready_for_next_ring is False
    assert any("h3" in reason for reason in report.blocking_reasons)
    assert any("h2" in reason for reason in report.blocking_reasons)


def test_earlier_ring_failure_blocks_later_active_ring() -> None:
    report = build_ring_convergence_report(
        [
            _node("canary-bad", ring="canary", state="failed"),
            _node("early-ok", ring="early", state="converged"),
        ],
        target_version="2.0.0",
        active_ring="early",
        generated_utc=FIXED_TS,
    )
    assert report.per_ring["early"].ready_for_next_ring is True
    assert report.ready_for_next_ring is False
    assert any("canary-bad" in reason for reason in report.blocking_reasons)


def test_empty_ring_fails_closed() -> None:
    report = build_ring_convergence_report(
        [],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert report.total_count == 0
    assert report.convergence_ratio == 0.0
    assert report.ready_for_next_ring is False
    assert set(RING_ORDER).issubset(report.per_ring)
    assert report.per_repo == {}


def test_multi_repo_and_multi_ring_breakdown() -> None:
    report = build_ring_convergence_report(
        [
            _node("a1", repo="alpha", ring="canary", state="converged"),
            _node("b1", repo="beta", ring="canary", state="lagging", current_version="1.0.0"),
            _node("a2", repo="alpha", ring="early", state="converged"),
        ],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert {"alpha", "beta"}.issubset(report.per_repo)
    assert len(report.per_repo) == 2
    assert report.per_repo["alpha"]["convergence_ratio"] == 1.0
    assert report.per_repo["alpha"]["total_count"] == 2
    assert report.per_repo["beta"]["convergence_ratio"] == 0.0
    assert report.per_repo["beta"]["lagging_count"] == 1
    assert report.per_ring["canary"].repos == ("alpha", "beta")
    assert report.per_ring["early"].repos == ("alpha",)


def test_version_mismatch_reclassified_as_lagging() -> None:
    report = build_ring_convergence_report(
        [_node("stale", state="converged", current_version="1.8.0")],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    assert report.converged_count == 0
    assert report.lagging_count == 1
    assert report.lagging_node_ids == ("stale",)
    assert report.convergence_ratio == 0.0
    assert report.ready_for_next_ring is False


def test_duplicate_node_id_fails_closed() -> None:
    with pytest.raises(ValueError, match="duplicate node_id"):
        build_ring_convergence_report(
            [_node("dup"), _node("dup")],
            target_version="2.0.0",
        )


def test_roundtrip_and_strict_validation() -> None:
    original = build_ring_convergence_report(
        [_node("n1", repo="r1"), _node("n2", repo="r2", state="pending")],
        target_version="2.0.0",
        active_ring="canary",
        generated_utc=FIXED_TS,
    )
    payload = original.to_dict()
    rehydrated = RingConvergenceReport.from_mapping(payload)
    assert rehydrated == original

    # Missing field fails closed
    bad = dict(payload)
    bad.pop("target_version")
    with pytest.raises(ValueError, match="target_version"):
        RingConvergenceReport.from_mapping(bad)

    # Invalid node state fails closed
    with pytest.raises(ValueError, match="unknown node state"):
        _node("bad-state", state="unknown")

    # Invalid breakdown sum fails closed
    bad_bd = original.per_ring["canary"].to_dict()
    bad_bd["total_count"] = 99
    with pytest.raises(ValueError, match="sum"):
        RingBreakdown.from_mapping(bad_bd)


def test_serialized_json_contains_no_eta_fields() -> None:
    report = build_ring_convergence_report(
        [_node("n1"), _node("n2", state="lagging", current_version="1.0.0")],
        target_version="2.0.0",
        generated_utc=FIXED_TS,
    )
    serialized = json.dumps(report.to_dict()).lower()
    for forbidden in ("eta", "estimated_time", "remaining_seconds"):
        assert forbidden not in serialized


def test_nodes_from_rollout_receipts_and_controller_integration() -> None:
    green = CanaryRingController(fleet_size=10)
    green.record_receipt(
        "canary",
        ok=True,
        version="3.0.0",
        host_id="canary-01",
        repo="fractalpus",
        timestamp_utc=FIXED_TS,
    )
    green_report = green.convergence_report(target_version="3.0.0")
    assert green_report.ready_for_next_ring is True
    assert green_report.convergence_ratio == 1.0
    assert green_report.failed_node_ids == ()

    failing = CanaryRingController(fleet_size=10)
    failing.record_receipt(
        "canary",
        ok=True,
        version="3.0.0",
        host_id="canary-ok",
        timestamp_utc=FIXED_TS,
    )
    failing.record_receipt(
        "canary",
        ok=False,
        version="3.0.0",
        host_id="canary-bad",
        error="healthcheck failed",
        timestamp_utc=FIXED_TS,
    )
    failing.record_receipt(
        "canary",
        ok=False,
        version="2.9.0",
        host_id="canary-rb",
        rolled_back=True,
        timestamp_utc=FIXED_TS,
    )
    failing_report = failing.convergence_report()
    assert failing_report.target_version == "3.0.0"
    assert failing_report.ready_for_next_ring is False
    assert failing_report.failed_node_ids == ("canary-bad",)
    assert failing_report.rolled_back_node_ids == ("canary-rb",)

    converted = nodes_from_rollout_receipts(failing.state.receipts, target_version="3.0.0")
    assert len(converted) == 3
