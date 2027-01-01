"""Behavioral tests for fractalpus.fleet.production_endurance_crucible."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.fleet.production_endurance_crucible import (
    AdaptiveBackpressureController,
    BackpressureSignal,
    EnduranceConfig,
    EnduranceReceipt,
    EnduranceThresholds,
    ProductionEnduranceCrucible,
    RoundSample,
    SlopeMetrics,
    compute_ols_slope,
)


def _healthy_probe(round_index: int, concurrency: int) -> RoundSample:
    """Return a deterministic healthy sample with compounding efficiency."""
    is_cold = round_index == 0
    return RoundSample(
        round_index=round_index,
        rss_bytes=64 * 1024 * 1024 + (round_index % 2) * 1024,
        handle_count=40 + (round_index % 2),
        child_process_count=2,
        latency_ms=120.0 if is_cold else max(40.0, 90.0 - round_index * 5.0),
        cache_hit_rate=0.10 if is_cold else min(0.95, 0.50 + round_index * 0.10),
        focus_theft_events=0,
        concurrency=concurrency,
        orphaned_worktrees=0,
        leaked_leases=0,
        backpressure=BackpressureSignal(
            ram_utilization=0.30,
            cpu_utilization=0.25,
            latency_ms=50.0,
            rate_limited_429=False,
            retry_after_seconds=0.0,
        ),
    )


def test_healthy_multi_round_endurance_trial(tmp_path: Path) -> None:
    config = EnduranceConfig(
        rounds=5,
        initial_concurrency=2,
        provenance="simulated",
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config,
        probe_fn=_healthy_probe,
        controller=AdaptiveBackpressureController(),
    ).run()

    assert isinstance(receipt, EnduranceReceipt)
    assert receipt.passed is True
    assert receipt.failures == []
    assert receipt.rounds_completed == 5
    assert receipt.total_focus_theft_events == 0
    assert receipt.orphaned_worktrees == 0
    assert receipt.leaked_leases == 0
    assert isinstance(receipt.slopes, SlopeMetrics)
    assert receipt.latency_improved is True
    assert receipt.cache_improved is True


def test_rss_leak_slope_fails_closed(tmp_path: Path) -> None:
    def rss_leak_probe(round_index: int, concurrency: int) -> RoundSample:
        sample = _healthy_probe(round_index, concurrency)
        sample.rss_bytes = 50 * 1024 * 1024 + round_index * 20 * 1024 * 1024
        return sample

    config = EnduranceConfig(
        rounds=5,
        initial_concurrency=2,
        provenance="simulated",
        thresholds=EnduranceThresholds(max_rss_slope_bytes_per_round=5 * 1024 * 1024),
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(config=config, probe_fn=rss_leak_probe).run()

    assert receipt.passed is False
    assert any("rss" in msg.lower() for msg in receipt.failures)


def test_handle_leak_slope_fails_closed(tmp_path: Path) -> None:
    def handle_leak_probe(round_index: int, concurrency: int) -> RoundSample:
        sample = _healthy_probe(round_index, concurrency)
        sample.handle_count = 30 + round_index * 10
        return sample

    config = EnduranceConfig(
        rounds=5,
        initial_concurrency=2,
        provenance="simulated",
        thresholds=EnduranceThresholds(max_handle_slope_per_round=1.0),
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config, probe_fn=handle_leak_probe
    ).run()

    assert receipt.passed is False
    assert any("handle" in msg.lower() for msg in receipt.failures)


def test_child_process_leak_slope_fails_closed(tmp_path: Path) -> None:
    def process_leak_probe(round_index: int, concurrency: int) -> RoundSample:
        sample = _healthy_probe(round_index, concurrency)
        sample.child_process_count = 1 + round_index * 3
        return sample

    config = EnduranceConfig(
        rounds=5,
        initial_concurrency=2,
        provenance="simulated",
        thresholds=EnduranceThresholds(max_process_slope_per_round=0.5),
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config, probe_fn=process_leak_probe
    ).run()

    assert receipt.passed is False
    assert any("process" in msg.lower() for msg in receipt.failures)


def test_desktop_focus_theft_fails_closed(tmp_path: Path) -> None:
    def focus_theft_probe(round_index: int, concurrency: int) -> RoundSample:
        sample = _healthy_probe(round_index, concurrency)
        if round_index == 2:
            sample.focus_theft_events = 1
        return sample

    config = EnduranceConfig(
        rounds=4,
        initial_concurrency=2,
        provenance="simulated",
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config, probe_fn=focus_theft_probe
    ).run()

    assert receipt.passed is False
    assert receipt.total_focus_theft_events == 1
    assert any("focus" in msg.lower() for msg in receipt.failures)


def test_orphaned_worktree_fails_closed(tmp_path: Path) -> None:
    def orphan_probe(round_index: int, concurrency: int) -> RoundSample:
        sample = _healthy_probe(round_index, concurrency)
        if round_index == 3:
            sample.orphaned_worktrees = 1
        return sample

    config = EnduranceConfig(
        rounds=4,
        initial_concurrency=2,
        provenance="simulated",
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(config=config, probe_fn=orphan_probe).run()

    assert receipt.passed is False
    assert receipt.orphaned_worktrees >= 1
    assert any(
        "orphan" in msg.lower() or "worktree" in msg.lower()
        for msg in receipt.failures
    )


def test_leaked_lease_fails_closed(tmp_path: Path) -> None:
    def lease_leak_probe(round_index: int, concurrency: int) -> RoundSample:
        sample = _healthy_probe(round_index, concurrency)
        if round_index == 2:
            sample.leaked_leases = 2
        return sample

    config = EnduranceConfig(
        rounds=4,
        initial_concurrency=2,
        provenance="simulated",
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config, probe_fn=lease_leak_probe
    ).run()

    assert receipt.passed is False
    assert receipt.leaked_leases >= 2
    assert any("lease" in msg.lower() for msg in receipt.failures)


@pytest.mark.parametrize(
    "signal",
    [
        BackpressureSignal(ram_utilization=0.95),
        BackpressureSignal(cpu_utilization=0.95),
        BackpressureSignal(latency_ms=5000.0),
        BackpressureSignal(rate_limited_429=True),
        BackpressureSignal(retry_after_seconds=5.0),
    ],
)
def test_backpressure_scales_down_to_floor_one(signal: BackpressureSignal) -> None:
    controller = AdaptiveBackpressureController()
    scaled = controller.evaluate(4, signal)
    assert 1 <= scaled < 4

    at_floor = controller.evaluate(1, signal)
    assert at_floor == 1


def test_backpressure_scales_up_without_invented_cap() -> None:
    controller = AdaptiveBackpressureController()
    healthy = BackpressureSignal(
        ram_utilization=0.20,
        cpu_utilization=0.15,
        latency_ms=30.0,
        rate_limited_429=False,
        retry_after_seconds=0.0,
    )
    current = 1
    for _ in range(10):
        next_val = controller.evaluate(current, healthy)
        assert next_val > current
        current = next_val

    # High starting concurrency still scales up under low pressure (no invented cap).
    assert controller.evaluate(1000, healthy) > 1000


def test_compounding_latency_and_cache_progression(tmp_path: Path) -> None:
    config = EnduranceConfig(
        rounds=5,
        initial_concurrency=2,
        provenance="simulated",
        thresholds=EnduranceThresholds(
            steady_state_start_round=1,
            require_compounding_efficiency=True,
            min_cache_hit_rate_improvement=0.10,
        ),
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config, probe_fn=_healthy_probe
    ).run()

    assert receipt.passed is True
    assert receipt.warm_latency_ms < receipt.cold_latency_ms
    assert receipt.warm_cache_hit_rate > receipt.cold_cache_hit_rate
    assert receipt.latency_improved is True
    assert receipt.cache_improved is True


def test_receipt_serialization_and_write(tmp_path: Path) -> None:
    config = EnduranceConfig(
        rounds=3,
        initial_concurrency=2,
        provenance="live_verified",
        workspace_root=tmp_path,
    )
    receipt = ProductionEnduranceCrucible(
        config=config, probe_fn=_healthy_probe
    ).run()

    data = receipt.to_dict()
    assert data["schema_version"] == "1.0"
    assert data["provenance"] == "live_verified"
    assert data["passed"] is True
    assert isinstance(data["failures"], list)
    assert data["rounds_completed"] == 3
    assert len(data["samples"]) == 3

    parsed = json.loads(receipt.to_json())
    assert parsed["provenance"] == "live_verified"
    assert parsed["passed"] is True

    out_path = tmp_path / "receipt.json"
    returned = receipt.write_receipt(out_path)
    assert returned == out_path
    assert out_path.exists()
    on_disk = json.loads(out_path.read_text(encoding="utf-8"))
    assert on_disk["rounds_completed"] == 3
    assert on_disk["passed"] is True


@pytest.mark.parametrize("bad_provenance", ["", "unknown", "estimated", "fake"])
def test_invalid_provenance_raises_value_error(bad_provenance: str) -> None:
    config = EnduranceConfig(rounds=2, provenance=bad_provenance)
    with pytest.raises(ValueError, match="provenance"):
        ProductionEnduranceCrucible(config=config, probe_fn=_healthy_probe).run()


def test_compute_ols_slope_accuracy() -> None:
    assert compute_ols_slope([]) == pytest.approx(0.0)
    assert compute_ols_slope([42.0]) == pytest.approx(0.0)
    assert compute_ols_slope([5.0, 5.0, 5.0, 5.0]) == pytest.approx(0.0)
    assert compute_ols_slope([10.0, 13.0, 16.0, 19.0]) == pytest.approx(3.0)
    assert compute_ols_slope([10.0, 8.0, 6.0, 4.0]) == pytest.approx(-2.0)


def test_fleet_coordinator_run_endurance_crucible_entrypoint(tmp_path: Path) -> None:
    from fractalpus.fleet import fleet_coordinator

    receipt_path = tmp_path / "fleet_endurance_receipt.json"
    config = EnduranceConfig(
        rounds=4,
        initial_concurrency=2,
        provenance="simulated",
        workspace_root=tmp_path,
    )
    receipt = fleet_coordinator.run_endurance_crucible(
        config=config,
        probe_fn=_healthy_probe,
        receipt_path=receipt_path,
    )
    assert receipt.passed is True
    assert receipt.rounds_completed == 4
    assert receipt_path.is_file()
    persisted = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert persisted["passed"] is True
    assert persisted["provenance"] == "simulated"
