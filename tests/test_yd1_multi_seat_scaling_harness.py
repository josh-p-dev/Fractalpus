"""Behavioral tests for the multi-seat (10 -> 100+) scaling benchmark harness."""

from __future__ import annotations

import json
import math

import pytest

from fractalpus.benchmarks.continuous_e2e_suite import (
    BANNED_HOLLOWING_SHORTCUTS,
    BenchmarkReceipt,
    CostReceipts,
    evaluate_benchmark_regression,
    run_continuous_e2e_benchmark_gate,
)
from fractalpus.benchmarks.multi_seat_scaling_harness import (
    STAGE_B_ISSUE,
    LatencyPercentiles,
    MultiSeatScalingReport,
    TierMeasurement,
    capture_resource_snapshot,
    compute_compounding_deltas,
    compute_latency_percentiles,
    evaluate_multi_seat_scaling,
    run_multi_seat_scaling_harness,
)


def _sample_tier(
    seat_count: int,
    *,
    p50_ms: float = 10.0,
    wall_clock_ms: float = 100.0,
    total_cost_usd: float = 0.10,
    cache_hits: int = 8,
    cache_misses: int = 2,
    verification_tier: str = "unit_verified",
    shortcuts: tuple[str, ...] = (),
) -> TierMeasurement:
    return TierMeasurement(
        seat_count=seat_count,
        verification_tier=verification_tier,
        latency=LatencyPercentiles(
            p50_ms=p50_ms,
            p95_ms=p50_ms * 1.5,
            p99_ms=p50_ms * 1.8,
            max_ms=p50_ms * 2.0,
            mean_ms=p50_ms * 1.1,
            sample_count=seat_count,
        ),
        wall_clock_ms=wall_clock_ms,
        total_cost_usd=total_cost_usd,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        hollowing_shortcuts_detected=shortcuts,
        resource_snapshot=capture_resource_snapshot(),
        recorded_utc="2026-01-01T00:00:00+00:00",
    )


def test_compute_latency_percentiles_exact_and_empty() -> None:
    empty = compute_latency_percentiles([])
    assert empty.sample_count == 0
    assert empty.p50_ms == 0.0
    assert empty.max_ms == 0.0

    pct = compute_latency_percentiles([100.0, 10.0, 50.0, 20.0, 40.0])
    assert pct.sample_count == 5
    assert pct.p50_ms == 40.0
    assert pct.p95_ms == 100.0
    assert pct.p99_ms == 100.0
    assert pct.max_ms == 100.0
    assert math.isclose(pct.mean_ms, 44.0)


def test_finite_number_validation_rejects_nan_inf_and_negative() -> None:
    with pytest.raises(ValueError, match="finite"):
        compute_latency_percentiles([1.0, float("nan")])
    with pytest.raises(ValueError, match="finite"):
        compute_latency_percentiles([float("inf")])
    with pytest.raises(ValueError, match=">= 0.0"):
        compute_latency_percentiles([-5.0])


def test_compounding_deltas_fresher_faster_cheaper() -> None:
    t1 = _sample_tier(1, p50_ms=20.0, wall_clock_ms=20.0, total_cost_usd=0.10, cache_hits=1, cache_misses=9)
    t100 = _sample_tier(100, p50_ms=10.0, wall_clock_ms=200.0, total_cost_usd=2.00, cache_hits=90, cache_misses=10)
    deltas = compute_compounding_deltas([t100, t1])
    assert len(deltas) == 2
    d100 = deltas[1]
    assert d100.baseline_seat_count == 1
    assert d100.tier_seat_count == 100
    assert math.isclose(d100.latency_speedup_x, 2.0)
    assert math.isclose(d100.cost_reduction_ratio, 0.8)
    assert math.isclose(d100.throughput_gain_x, 10.0)
    assert math.isclose(d100.shared_state_reuse_delta, 0.8)
    assert d100.fresher_faster_cheaper is True


def test_run_harness_supports_100_plus_tiers_and_round_trips_json() -> None:
    def runner(seats: int) -> dict[str, object]:
        return {
            "latency_samples_ms": [float(10.0 / (1.0 + seats / 100.0)) for _ in range(min(seats, 10))],
            "wall_clock_ms": 50.0 + seats * 0.5,
            "total_cost_usd": 0.01 * seats,
            "cache_hits": seats * 3,
            "cache_misses": max(1, seats // 5),
        }

    report = run_multi_seat_scaling_harness(runner, seat_tiers=(1, 10, 50, 125))
    assert report.passed is True
    assert report.stage_b_paused is True
    assert report.stage_b_issue == STAGE_B_ISSUE
    assert report.canon_law_1_passed is True
    assert [t.seat_count for t in report.tiers] == [1, 10, 50, 125]

    payload = json.dumps(report.to_dict(), sort_keys=True)
    restored = MultiSeatScalingReport.from_dict(json.loads(payload))
    assert restored.to_dict() == report.to_dict()


def test_canon_law_1_rejects_banned_hollowing_shortcuts() -> None:
    banned = next(iter(sorted(BANNED_HOLLOWING_SHORTCUTS)))
    tier = _sample_tier(10, shortcuts=(banned,))
    report = evaluate_multi_seat_scaling([tier])
    assert report.passed is False
    assert report.canon_law_1_passed is False
    assert banned in report.hollowing_shortcuts_detected
    assert any("Canon Law 1" in r for r in report.reasons)


def test_honesty_ladder_and_stage_b_pause_enforced() -> None:
    unit_tier = _sample_tier(10, verification_tier="unit_verified")
    # Claiming live_verified with unit_verified tier must fail
    mismatch = evaluate_multi_seat_scaling([unit_tier], verification_tier="live_verified")
    assert mismatch.passed is False
    assert any("Honesty Ladder" in r for r in mismatch.reasons)

    # require_live=True with unit_verified must fail
    req_live = evaluate_multi_seat_scaling([unit_tier], verification_tier="unit_verified", require_live=True)
    assert req_live.passed is False

    # Stage B must stay paused
    unpaused = evaluate_multi_seat_scaling([unit_tier], stage_b_paused=False)
    assert unpaused.passed is False
    assert any(STAGE_B_ISSUE in r for r in unpaused.reasons)


def test_continuous_e2e_suite_integration() -> None:
    receipt = BenchmarkReceipt(
        suite_id="yd1-integration",
        verification_tier="unit_verified",
        visual_frame_coherence=0.98,
        spectral_audio_health=0.97,
        hardware_input_purity=1.0,
        wall_clock_ms=120.0,
        cost_receipts=CostReceipts(s0_usd=0.01, s1_usd=0.02, s2_usd=0.03),
    )
    good_scaling = evaluate_multi_seat_scaling(
        [
            _sample_tier(1, p50_ms=20.0, wall_clock_ms=20.0, total_cost_usd=0.10, cache_hits=1, cache_misses=9),
            _sample_tier(100, p50_ms=10.0, wall_clock_ms=200.0, total_cost_usd=2.0, cache_hits=90, cache_misses=10),
        ]
    )
    pass_gate = evaluate_benchmark_regression(receipt, multi_seat_scaling=good_scaling.to_dict())
    assert pass_gate.passed is True
    assert "multi_seat_scaling" in pass_gate.details
    assert pass_gate.details["multi_seat_scaling"]["passed"] is True

    banned = next(iter(sorted(BANNED_HOLLOWING_SHORTCUTS)))
    bad_scaling = evaluate_multi_seat_scaling([_sample_tier(10, shortcuts=(banned,))])
    fail_gate = run_continuous_e2e_benchmark_gate(receipt, multi_seat_scaling=bad_scaling.to_dict())
    assert fail_gate.passed is False
    assert "multi_seat_scaling" in fail_gate.failed_axes
