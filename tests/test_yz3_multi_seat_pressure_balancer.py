"""Behavioral tests for YZ-3 Multi-Seat Pressure Balancer (#7715)."""

from __future__ import annotations

import math

import pytest

from fractalpus.desktop_pool.multi_seat_pressure_balancer import (
    ACTION_ALLOW_SCALE_UP,
    ACTION_DEFER_NEW_SEAT,
    ACTION_REBALANCE_CANDIDATES,
    ACTION_SHED_CAPTURE_FPS,
    ACTION_THROTTLE_NON_ACTIVE_SEATS,
    PRESSURE_LEVEL_BACKPRESSURE,
    PRESSURE_LEVEL_CRITICAL,
    PRESSURE_LEVEL_ELEVATED,
    PRESSURE_LEVEL_NOMINAL,
    MultiSeatPressureBalancer,
    ResourcePressureSignals,
    SeatPressureInput,
)
from fractalpus.desktop_pool.pool_telemetry_guard import DesktopPoolTelemetryGuard


def test_nominal_scaling_over_100_seats_zero_invented_cap() -> None:
    balancer = MultiSeatPressureBalancer()
    seats = [
        SeatPressureInput(
            seat_id=f"seat-{idx:03d}",
            desktop_id=f"desktop-{idx + 2}",
            latency_ms=15.0,
            ram_mb=128.0,
            cpu_percent=4.0,
            handle_count=120,
        )
        for idx in range(150)
    ]
    decision = balancer.evaluate(
        ResourcePressureSignals(
            ram_utilization=0.25,
            cpu_utilization=0.20,
            handle_utilization=0.18,
            handle_count=18000,
            wasapi_buffer_pressure=0.05,
        ),
        seats,
        timestamp=1000.0,
    )
    assert decision.level == PRESSURE_LEVEL_NOMINAL
    assert decision.recommended_actions == (ACTION_ALLOW_SCALE_UP,)
    assert decision.seat_count == 150
    assert len(decision.rebalance_candidates) == 150
    assert balancer.evaluation_count == 1
    assert balancer.last_decision == decision


@pytest.mark.parametrize(
    ("signals", "expected_level", "expected_dominant", "required_actions"),
    [
        (
            ResourcePressureSignals(ram_utilization=0.65),
            PRESSURE_LEVEL_ELEVATED,
            "ram",
            {ACTION_SHED_CAPTURE_FPS},
        ),
        (
            ResourcePressureSignals(cpu_utilization=0.84),
            PRESSURE_LEVEL_BACKPRESSURE,
            "cpu",
            {
                ACTION_SHED_CAPTURE_FPS,
                ACTION_THROTTLE_NON_ACTIVE_SEATS,
                ACTION_REBALANCE_CANDIDATES,
            },
        ),
        (
            ResourcePressureSignals(handle_utilization=0.95, handle_count=90000),
            PRESSURE_LEVEL_CRITICAL,
            "handles",
            {
                ACTION_SHED_CAPTURE_FPS,
                ACTION_THROTTLE_NON_ACTIVE_SEATS,
                ACTION_DEFER_NEW_SEAT,
                ACTION_REBALANCE_CANDIDATES,
            },
        ),
        (
            ResourcePressureSignals(wasapi_glitch_count=10),
            PRESSURE_LEVEL_CRITICAL,
            "wasapi",
            {ACTION_DEFER_NEW_SEAT, ACTION_REBALANCE_CANDIDATES},
        ),
        (
            ResourcePressureSignals(wasapi_stale_meter_count=4),
            PRESSURE_LEVEL_BACKPRESSURE,
            "wasapi",
            {
                ACTION_SHED_CAPTURE_FPS,
                ACTION_THROTTLE_NON_ACTIVE_SEATS,
                ACTION_REBALANCE_CANDIDATES,
            },
        ),
    ],
)
def test_pressure_transitions_across_subsystems(
    signals: ResourcePressureSignals,
    expected_level: str,
    expected_dominant: str,
    required_actions: set[str],
) -> None:
    balancer = MultiSeatPressureBalancer()
    decision = balancer.evaluate(signals, timestamp=2000.0)
    assert decision.level == expected_level
    assert decision.dominant_signal == expected_dominant
    assert required_actions.issubset(set(decision.recommended_actions))


def test_desktop_one_is_never_rebalanced() -> None:
    balancer = MultiSeatPressureBalancer()
    seats = [
        SeatPressureInput(
            seat_id="human-seat",
            desktop_id="Desktop-1",
            status="degraded",
            latency_ms=999.0,
            ram_mb=4096.0,
            cpu_percent=99.0,
            handle_count=5000,
        ),
        SeatPressureInput(
            seat_id="explicit-d1",
            desktop_id="custom-seat",
            is_desktop_one=True,
            latency_ms=800.0,
        ),
        SeatPressureInput(
            seat_id="worker-seat",
            desktop_id="desktop-3",
            latency_ms=40.0,
        ),
    ]
    decision = balancer.evaluate(
        ResourcePressureSignals(ram_utilization=0.92),
        seats,
        timestamp=3000.0,
    )
    candidate_ids = [c.seat_id for c in decision.rebalance_candidates]
    assert "human-seat" not in candidate_ids
    assert "explicit-d1" not in candidate_ids
    assert candidate_ids == ["worker-seat"]
    assert decision.protected_desktop_one_seats == ("explicit-d1", "human-seat")


def test_rebalance_candidate_ranking_and_top_k() -> None:
    balancer = MultiSeatPressureBalancer()
    seats = [
        SeatPressureInput(
            seat_id="seat-low",
            desktop_id="desktop-2",
            latency_ms=10.0,
            ram_mb=100.0,
            cpu_percent=5.0,
        ),
        SeatPressureInput(
            seat_id="seat-heavy",
            desktop_id="desktop-3",
            status="degraded",
            latency_ms=260.0,
            ram_mb=2048.0,
            cpu_percent=90.0,
            handle_count=2000,
            is_active=False,
        ),
        SeatPressureInput(
            seat_id="seat-mid",
            desktop_id="desktop-4",
            latency_ms=150.0,
            ram_mb=1024.0,
            cpu_percent=50.0,
        ),
    ]
    decision = balancer.evaluate(
        ResourcePressureSignals(cpu_utilization=0.82),
        seats,
        top_k_candidates=2,
        timestamp=4000.0,
    )
    assert [c.seat_id for c in decision.rebalance_candidates] == ["seat-heavy", "seat-mid"]
    assert decision.rebalance_candidates[0].score > decision.rebalance_candidates[1].score
    assert "high_latency" in decision.rebalance_candidates[0].reasons
    assert "inactive_seat" in decision.rebalance_candidates[0].reasons


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"ram_utilization": True},
        {"cpu_utilization": math.nan},
        {"handle_utilization": math.inf},
        {"ram_utilization": -0.1},
        {"ram_utilization": 1.1},
        {"handle_count": -1},
        {"handle_count": False},
        {"wasapi_glitch_count": -2},
        {"wasapi_stale_meter_count": True},
    ],
)
def test_fail_closed_signal_validation(bad_kwargs: dict[str, object]) -> None:
    balancer = MultiSeatPressureBalancer()
    with pytest.raises(ValueError):
        balancer.evaluate(ResourcePressureSignals(**bad_kwargs))  # type: ignore[arg-type]


def test_pool_telemetry_guard_wire_in() -> None:
    guard = DesktopPoolTelemetryGuard()
    guard.record_seat(
        seat_id="d1",
        desktop_id="desktop-1",
        status="healthy",
        latency_ms=500.0,
    )
    guard.record_seat(
        seat_id="w1",
        desktop_id="desktop-2",
        status="degraded",
        latency_ms=300.0,
    )
    guard.record_seat(
        seat_id="w2",
        desktop_id="desktop-3",
        status="healthy",
        latency_ms=25.0,
    )
    result = guard.evaluate_pressure_balance(
        ram_utilization=0.85,
        cpu_utilization=0.50,
        wasapi_buffer_pressure=0.40,
        timestamp=5000.0,
    )
    assert result["level"] == PRESSURE_LEVEL_CRITICAL
    assert result["seat_count"] == 3
    assert result["protected_desktop_one_seats"] == ["d1"]
    assert [c["seat_id"] for c in result["rebalance_candidates"]] == ["w1", "w2"]
