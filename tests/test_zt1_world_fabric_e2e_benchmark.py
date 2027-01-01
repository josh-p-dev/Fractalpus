"""Unit and integration tests for ZT-1 #7878 World-State Fabric E2E benchmark."""

from __future__ import annotations

import itertools
import json

import pytest

from fractalpus.benchmarks.multi_seat_scaling_harness import (
    MultiSeatScalingReport,
    run_world_fabric_scaling_benchmark,
)
from fractalpus.benchmarks.world_fabric_e2e_benchmark import (
    DEFAULT_HOSTED_JEV_COST_USD,
    DEFAULT_HOSTED_JEV_LATENCY_MS,
    HOSTED_JEV_MODEL,
    HostedJevCallSummary,
    WorldFabricE2EBenchmarkReport,
    WorldFabricTierResult,
    run_world_fabric_e2e_benchmark,
    run_world_fabric_e2e_tier,
)


def test_multi_seat_scaling_across_tiers_no_hard_cap() -> None:
    report = run_world_fabric_e2e_benchmark(seat_tiers=(1, 4, 16, 64), tiles_per_round=4)
    assert report.seat_tiers == (1, 4, 16, 64)
    assert len(report.tiers) == 4
    assert [t.seat_count for t in report.tiers] == [1, 4, 16, 64]
    assert report.hit_rate_monotone_non_decreasing is True
    assert report.cost_per_seat_non_increasing is True
    assert report.all_fusion_accurate is True

    hit_ratios = [t.cache_hit_ratio for t in report.tiers]
    assert hit_ratios[0] == 0.0
    assert hit_ratios[-1] > hit_ratios[1] > hit_ratios[0]
    for prev, curr in itertools.pairwise(hit_ratios):
        assert curr >= prev


def test_shared_grounding_cache_hit_rate_and_cost_per_seat() -> None:
    report = run_world_fabric_e2e_benchmark(seat_tiers=(1, 4, 16, 64), tiles_per_round=3)
    costs = [t.cost_per_seat_usd for t in report.tiers]
    for prev, curr in itertools.pairwise(costs):
        assert curr <= prev
    assert costs[-1] < costs[0]

    tier_64 = report.tiers[-1]
    assert tier_64.total_lookups == 64 * 3
    assert tier_64.cache_misses == 3
    assert tier_64.cache_hits == 63 * 3
    assert tier_64.cross_agent_reuse_hits == 63 * 3
    assert tier_64.cache_hit_ratio == pytest.approx(63 / 64)


def test_perception_fusion_stale_eviction_and_dedup() -> None:
    result = run_world_fabric_e2e_tier(seat_count=8, tiles_per_round=4)
    assert result.perception_fusion_accuracy == 1.0
    assert result.stale_evictions >= 1
    assert result.dedup_cached_hits == result.cache_hits
    assert result.dedup_avoided_calls == result.cache_hits
    assert result.cache_hits + result.cache_misses == result.total_lookups


def test_honest_hosted_jev_attribution() -> None:
    result = run_world_fabric_e2e_tier(
        seat_count=5,
        tiles_per_round=4,
        hosted_jev_latency_ms=DEFAULT_HOSTED_JEV_LATENCY_MS,
        hosted_jev_cost_usd=DEFAULT_HOSTED_JEV_COST_USD,
    )
    jev = result.jev_attribution
    assert jev.model == HOSTED_JEV_MODEL
    assert jev.execution_mode == "hosted"
    assert jev.is_local_only is False
    assert jev.hosted_calls == result.cache_misses
    assert jev.hosted_calls > 0
    assert jev.cache_served_hits == result.cache_hits
    assert jev.cache_served_hits > 0
    assert jev.total_hosted_cost_usd > 0.0
    assert jev.total_hosted_latency_ms > 0.0
    assert jev.total_hosted_cost_usd == pytest.approx(jev.hosted_calls * DEFAULT_HOSTED_JEV_COST_USD)
    assert jev.total_hosted_latency_ms == pytest.approx(jev.hosted_calls * DEFAULT_HOSTED_JEV_LATENCY_MS)
    assert jev.avoided_hosted_calls == result.cache_hits
    assert jev.avoided_hosted_cost_usd == pytest.approx(result.cache_hits * DEFAULT_HOSTED_JEV_COST_USD)
    assert len(jev.request_ids) == jev.hosted_calls
    assert result.total_cost_usd == pytest.approx(jev.total_hosted_cost_usd)


def test_json_round_trip_dataclasses() -> None:
    report = run_world_fabric_e2e_benchmark(seat_tiers=(1, 4), tiles_per_round=2)

    report_payload = json.loads(json.dumps(report.to_dict()))
    restored_report = WorldFabricE2EBenchmarkReport.from_dict(report_payload)
    assert restored_report == report

    tier = report.tiers[1]
    tier_payload = json.loads(json.dumps(tier.to_dict()))
    restored_tier = WorldFabricTierResult.from_dict(tier_payload)
    assert restored_tier == tier

    jev = tier.jev_attribution
    jev_payload = json.loads(json.dumps(jev.to_dict()))
    restored_jev = HostedJevCallSummary.from_dict(jev_payload)
    assert restored_jev == jev


def test_input_validation_errors() -> None:
    with pytest.raises(ValueError, match="seat_count must be > 0"):
        run_world_fabric_e2e_tier(0)

    with pytest.raises(ValueError, match="seat_count must be > 0"):
        run_world_fabric_e2e_tier(-3)

    with pytest.raises(TypeError, match="seat_count must be an int"):
        run_world_fabric_e2e_tier(True)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="tiles_per_round must be > 0"):
        run_world_fabric_e2e_tier(2, tiles_per_round=0)

    with pytest.raises(ValueError, match="hosted_jev_latency_ms must be > 0.0"):
        run_world_fabric_e2e_tier(2, hosted_jev_latency_ms=0.0)

    with pytest.raises(ValueError, match="hosted_jev_cost_usd must be > 0.0"):
        run_world_fabric_e2e_tier(2, hosted_jev_cost_usd=-0.01)

    with pytest.raises(ValueError, match="verification_tier"):
        run_world_fabric_e2e_tier(2, verification_tier="bogus_tier")

    with pytest.raises(ValueError, match="seat_tiers must contain at least one"):
        run_world_fabric_e2e_benchmark(seat_tiers=())

    with pytest.raises(ValueError, match="benchmark_id must be a non-empty string"):
        run_world_fabric_e2e_benchmark(seat_tiers=(1,), benchmark_id="   ")


def test_multi_seat_scaling_harness_end_to_end_wiring() -> None:
    report = run_world_fabric_scaling_benchmark(
        seat_tiers=(1, 4, 16),
        tiles_per_round=3,
        verification_tier="unit_verified",
        require_live=False,
    )
    assert isinstance(report, MultiSeatScalingReport)
    assert report.passed is True
    assert report.canon_law_1_passed is True
    assert report.stage_b_paused is True
    assert len(report.tiers) == 3

    receipt = report.metadata.get("world_fabric_receipt")
    assert isinstance(receipt, dict)
    assert receipt["tiles_per_round"] == 3
    assert len(receipt["tiers"]) == 3
    assert [t["seat_count"] for t in receipt["tiers"]] == [1, 4, 16]
    assert receipt["tiers"][-1]["jev_attribution"]["model"] == HOSTED_JEV_MODEL
    assert receipt["tiers"][-1]["jev_attribution"]["is_local_only"] is False
