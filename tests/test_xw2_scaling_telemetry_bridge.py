"""Behavioral tests for XW-2 Empirical Scaling Telemetry Bridge."""

from __future__ import annotations

import copy

import pytest

from fractalpus.world_fabric.freshness_decay import FreshnessPolicy, FreshnessSignals
from fractalpus.world_fabric.read_share_metrics import (
    ReadShareLedger,
    build_scaling_telemetry_report,
    verify_witness_receipt,
)
from fractalpus.world_fabric.scaling_telemetry_bridge import (
    MultiSeatTelemetryReport,
    ScalingTelemetryBridge,
    TelemetryBridgeReceipt,
    compare_shared_vs_unshared,
    verify_telemetry_receipt,
)
from fractalpus.world_fabric.shared_grounding_cache import SharedGroundingCache


def _populate_and_read(
    cache: SharedGroundingCache,
    seat_count: int,
    *,
    surface_id: str = "win-main",
    box_id: str = "btn-submit",
    now_ts: float = 100.0,
) -> None:
    cache.put(
        surface_id,
        box_id,
        (10, 20, 120, 40),
        agent_id="seat-0",
        source="uia",
        label="Submit",
        confidence=0.98,
        now_ts=now_ts,
    )
    for idx in range(1, seat_count):
        res = cache.get(
            surface_id,
            box_id,
            agent_id=f"seat-{idx}",
            now_ts=now_ts + 0.05,
        )
        assert res.hit is True


def test_capture_cache_100_plus_seats_and_accuracy() -> None:
    cache = SharedGroundingCache(
        tile_size=64,
        policy=FreshnessPolicy(),
        cold_baseline_latency_ms=200.0,
        cold_baseline_cost_usd=0.002,
    )
    _populate_and_read(cache, 105)
    miss = cache.get("win-main", "missing-box", agent_id="seat-1", now_ts=100.1)
    assert miss.hit is False

    bridge = ScalingTelemetryBridge(prefer_native=False, verification_level="unit_verified")
    receipt = bridge.capture_cache(cache)

    assert isinstance(receipt, TelemetryBridgeReceipt)
    assert receipt.surfaces == 1
    assert receipt.total_cached_boxes == 1
    assert receipt.active_agents == 105
    assert receipt.hits == 104
    assert receipt.misses == 2  # 1 write-back miss + 1 missing-box miss
    assert receipt.cross_agent_reuse_hits == 104
    assert receipt.stale_read_faults == 0
    assert receipt.coherency_verified is True
    assert receipt.backend == "python_stdlib_fallback"
    assert receipt.native_backend_used is False
    assert receipt.share_ratio > 0.9
    assert receipt.estimated_calls_saved == 104
    assert receipt.estimated_ms_saved > 0.0
    assert verify_telemetry_receipt(receipt) is True
    assert verify_witness_receipt(receipt.to_dict()) is True


def test_invalidation_and_stale_eviction_counts_propagate() -> None:
    cache = SharedGroundingCache(
        tile_size=64,
        policy=FreshnessPolicy(half_life_seconds=1.0),
    )
    cache.put(
        "win-main",
        "box-a",
        (0, 0, 50, 50),
        agent_id="seat-0",
        now_ts=10.0,
    )
    evicted = cache.get(
        "win-main",
        "box-a",
        agent_id="seat-1",
        signals=FreshnessSignals(elapsed_seconds=5.0),
        now_ts=15.0,
    )
    assert evicted.hit is False

    bridge = ScalingTelemetryBridge(prefer_native=False)
    receipt = bridge.capture_cache(cache)
    assert receipt.stale_evictions == 1
    assert receipt.invalidations >= 1
    assert verify_telemetry_receipt(receipt) is True


def test_witness_verification_fails_closed_on_tampering() -> None:
    ledger = ReadShareLedger()
    ledger.record_lookup(
        "seat-0",
        "surface::btn",
        hit=False,
        latency_ms=100.0,
        cost_usd=0.01,
        cold_baseline_latency_ms=100.0,
        cold_baseline_cost_usd=0.01,
        write_back=True,
    )
    ledger.record_lookup(
        "seat-1",
        "surface::btn",
        hit=True,
        latency_ms=1.0,
        cost_usd=0.0,
        cold_baseline_latency_ms=100.0,
        cold_baseline_cost_usd=0.01,
    )
    bridge = ScalingTelemetryBridge(prefer_native=False)
    receipt = bridge.capture_ledger(ledger)
    assert verify_telemetry_receipt(receipt) is True

    tampered = copy.deepcopy(receipt.to_dict())
    tampered["hits"] = 9999
    assert verify_telemetry_receipt(tampered) is False

    missing_digest = copy.deepcopy(receipt.to_dict())
    missing_digest.pop("witness_sha256", None)
    assert verify_telemetry_receipt(missing_digest) is False

    assert verify_telemetry_receipt("not-a-receipt") is False  # type: ignore[arg-type]


def test_monotonic_scaling_tiers_1_10_100_and_shared_vs_unshared() -> None:
    tiers: dict[int, SharedGroundingCache] = {}
    for seats in (1, 10, 100):
        c = SharedGroundingCache(
            tile_size=64,
            cold_baseline_latency_ms=250.0,
            cold_baseline_cost_usd=0.002,
        )
        _populate_and_read(c, seats)
        tiers[seats] = c

    bridge = ScalingTelemetryBridge(prefer_native=True)
    report = bridge.compare_tiers(tiers)

    assert isinstance(report, MultiSeatTelemetryReport)
    assert report.seat_counts == [1, 10, 100]
    assert report.monotonic_share_ratio is True
    assert report.monotonic_reuse_ratio is True
    assert report.all_tiers_coherent is True
    assert verify_telemetry_receipt(report) is True

    # Honest backend provenance: either native S0 binary or stdlib fallback.
    if report.native_backend_used:
        assert report.backend != "python_stdlib_fallback"
    else:
        assert report.backend == "python_stdlib_fallback"

    comp_1 = compare_shared_vs_unshared(report.tiers["1"].receipt)
    comp_100 = compare_shared_vs_unshared(report.tiers["100"].receipt)
    assert comp_100["valid_shared_hits"] > comp_1["valid_shared_hits"]
    assert comp_100["call_savings_ratio"] > comp_1["call_savings_ratio"]


def test_read_share_metrics_wired_entrypoint() -> None:
    c1 = SharedGroundingCache(tile_size=64)
    c10 = SharedGroundingCache(tile_size=64)
    _populate_and_read(c1, 1)
    _populate_and_read(c10, 10)

    report_dict = build_scaling_telemetry_report(
        {1: c1, 10: c10},
        prefer_native=False,
        verification_level="unit_verified",
    )
    assert report_dict["seat_counts"] == [1, 10]
    assert report_dict["backend"] == "python_stdlib_fallback"
    assert report_dict["native_backend_used"] is False
    assert verify_witness_receipt(report_dict) is True


def test_invalid_inputs_raise_explicitly() -> None:
    bridge = ScalingTelemetryBridge()
    with pytest.raises(ValueError, match="non-empty"):
        bridge.compare_tiers({})
    with pytest.raises(TypeError, match="SharedGroundingCache"):
        bridge.capture_cache("invalid")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ReadShareLedger"):
        bridge.capture_ledger("invalid")  # type: ignore[arg-type]
