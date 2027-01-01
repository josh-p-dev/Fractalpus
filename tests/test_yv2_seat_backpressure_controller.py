"""Behavioral tests for YV-2 seat backpressure controller and scheduler wiring."""

from __future__ import annotations

import math

from fractalpus.desktop_pool.seat_backpressure_controller import (
    BackpressureDecision,
    ResourceTelemetrySnapshot,
    SeatBackpressureController,
    sample_host_resource_telemetry,
)
from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler


def _snapshot(
    *,
    ram_used_ratio: float = 0.35,
    cpu_load_pct: float = 25.0,
    handle_pressure_ratio: float | None = 0.20,
    spawn_latency_ema_ms: float | None = 120.0,
    step_latency_ema_ms: float | None = 80.0,
    timestamp: float = 1_000.0,
) -> ResourceTelemetrySnapshot:
    total = 64 * 1024 * 1024 * 1024
    avail = int(total * (1.0 - ram_used_ratio))
    return ResourceTelemetrySnapshot(
        ram_available_bytes=avail,
        ram_total_bytes=total,
        ram_used_ratio=ram_used_ratio,
        cpu_load_pct=cpu_load_pct,
        process_handle_count=2000,
        gdi_handle_count=500,
        user_handle_count=500,
        handle_pressure_ratio=handle_pressure_ratio,
        spawn_latency_ema_ms=spawn_latency_ema_ms,
        step_latency_ema_ms=step_latency_ema_ms,
        timestamp=timestamp,
        source="injected",
    )


def test_elastic_ramp_up_from_10_to_100_plus_without_invented_cap() -> None:
    controller = SeatBackpressureController()
    seats = 10
    steps = 0
    healthy = _snapshot(ram_used_ratio=0.30, cpu_load_pct=20.0, handle_pressure_ratio=0.15)

    while seats <= 100 and steps < 50:
        decision = controller.evaluate(seats, telemetry=healthy)
        assert isinstance(decision, BackpressureDecision)
        assert decision.action == "admit"
        assert decision.admitted is True
        assert decision.recommended_delay_seconds == 0.0
        assert decision.target_concurrency_delta > 0
        assert decision.recommended_target_seats > seats
        seats = decision.recommended_target_seats
        steps += 1

    assert seats > 100
    assert controller.state == "normal"


def test_rapid_backoff_on_ram_cpu_handle_and_latency_spikes() -> None:
    cases = [
        ("ram_pause", _snapshot(ram_used_ratio=0.94)),
        ("cpu_pause", _snapshot(cpu_load_pct=96.0)),
        ("handle_pause", _snapshot(handle_pressure_ratio=0.91)),
        ("latency_pause", _snapshot(spawn_latency_ema_ms=4200.0)),
    ]
    for expected_reason, telemetry in cases:
        controller = SeatBackpressureController()
        decision = controller.evaluate(40, telemetry=telemetry)
        assert decision.action == "pause"
        assert decision.admitted is False
        assert expected_reason in decision.reason
        assert decision.recommended_target_seats == 20
        assert decision.target_concurrency_delta == -20
        assert decision.recommended_delay_seconds > 0.0


def test_throttle_decision_reduces_target_moderately() -> None:
    controller = SeatBackpressureController()
    decision = controller.evaluate(40, telemetry=_snapshot(ram_used_ratio=0.84))
    assert decision.action == "throttle"
    assert decision.admitted is False
    assert "ram_throttle" in decision.reason
    assert decision.recommended_target_seats == 30
    assert decision.target_concurrency_delta == -10
    assert decision.recommended_delay_seconds > 0.0


def test_hysteresis_prevents_oscillation_and_recovers_after_pressure_clears() -> None:
    controller = SeatBackpressureController()

    # Enter pause due to RAM spike
    pause_decision = controller.evaluate(50, telemetry=_snapshot(ram_used_ratio=0.93))
    assert pause_decision.action == "pause"
    assert controller.state == "pause"

    # Drop RAM into hysteresis band (between resume=0.72 and throttle=0.80)
    hold_decision = controller.evaluate(50, telemetry=_snapshot(ram_used_ratio=0.76))
    assert hold_decision.action == "pause"
    assert hold_decision.admitted is False
    assert hold_decision.reason == "hysteresis_hold_pause"

    # Clear below resume threshold -> recovers to admit
    recover_decision = controller.evaluate(50, telemetry=_snapshot(ram_used_ratio=0.60))
    assert recover_decision.action == "admit"
    assert recover_decision.admitted is True
    assert recover_decision.reason == "healthy_headroom"
    assert controller.state == "normal"


def test_latency_ema_updates_drive_backpressure() -> None:
    controller = SeatBackpressureController(ema_alpha=0.5)
    ema1 = controller.record_spawn_latency_ms(2000.0)
    assert math.isclose(ema1, 2000.0)
    ema2 = controller.record_step_latency_ms(4000.0)
    assert math.isclose(ema2, 4000.0)

    decision = controller.evaluate(
        20,
        telemetry=_snapshot(spawn_latency_ema_ms=None, step_latency_ema_ms=None),
    )
    assert decision.action == "pause"
    assert decision.admitted is False
    assert "latency_pause" in decision.reason


def test_live_host_telemetry_sampler_returns_valid_snapshot() -> None:
    snap = sample_host_resource_telemetry()
    assert snap.source == "live"
    assert 0.0 <= snap.ram_used_ratio <= 1.0
    assert 0.0 <= snap.cpu_load_pct <= 100.0
    assert math.isfinite(snap.timestamp)
    payload = snap.to_dict()
    assert payload["source"] == "live"


def test_seat_scheduler_integration_admits_and_pauses_via_backpressure() -> None:
    current = {"snap": _snapshot(ram_used_ratio=0.35, cpu_load_pct=20.0)}
    controller = SeatBackpressureController(telemetry_sampler=lambda: current["snap"])
    scheduler = SeatPoolScheduler(
        workspace="yv2-test",
        use_native_broker=False,
        backpressure_controller=controller,
    )

    admitted = scheduler.acquire_seat("agent-1")
    assert admitted.ok is True
    assert admitted.admitted is True
    assert admitted.lease is not None

    current["snap"] = _snapshot(ram_used_ratio=0.95, cpu_load_pct=30.0)
    paused = scheduler.acquire_seat("agent-2")
    assert paused.ok is True
    assert paused.admitted is False
    assert paused.action == "pause"
    assert paused.reason.startswith("backpressure:")
    assert paused.retry_after_seconds > 0.0

    bp_state = scheduler.backpressure_decision()
    assert bp_state is not None
    assert bp_state.action == "pause"

    scheduler.teardown_all()
