"""Behavioral tests for <16ms human-input-yield and hardware motion verifier."""

from __future__ import annotations

import math

import pytest

from fractalpus.desktop_pool.human_yield_motion_verifier import (
    DEFAULT_YIELD_LATENCY_THRESHOLD_MS,
    HumanYieldEvent,
    MotionEnvelopeConfig,
    MotionSample,
    verify_hardware_motion_envelope,
    verify_human_input_yield,
    verify_human_yield_and_motion,
)
from fractalpus.desktop_pool.seat_fabric_supervisor import SeatFabricSupervisor


def _smooth_samples() -> list[MotionSample]:
    return [
        MotionSample(x=100.0, y=100.0, timestamp_ms=1000.0, input_origin="hardware_os"),
        MotionSample(x=112.0, y=109.0, timestamp_ms=1008.0, input_origin="hardware_os"),
        MotionSample(x=124.0, y=118.0, timestamp_ms=1016.0, input_origin="hardware_os"),
    ]


def test_valid_yield_and_smooth_motion_passes_with_metrics() -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=1012.5,
        seat_id="seat-alpha",
        input_origin="hardware_os",
    )
    verdict = verify_human_yield_and_motion(event, _smooth_samples())
    assert verdict.passed is True
    assert verdict.seat_id == "seat-alpha"
    assert verdict.anomalies == ()
    assert verdict.reasons == ()
    assert verdict.yield_receipt.yield_latency_ms == pytest.approx(12.5)
    assert verdict.yield_receipt.threshold_ms == DEFAULT_YIELD_LATENCY_THRESHOLD_MS
    assert verdict.motion_receipt.sample_count == 3
    assert verdict.motion_receipt.total_distance_px == pytest.approx(30.0)
    assert verdict.motion_receipt.max_step_distance_px == pytest.approx(15.0)
    assert verdict.motion_receipt.max_velocity_px_per_ms == pytest.approx(15.0 / 8.0)
    assert verdict.motion_receipt.min_dt_ms == pytest.approx(8.0)
    serialized = verdict.to_dict()
    assert serialized["passed"] is True
    assert serialized["yield_receipt"]["yield_latency_ms"] == pytest.approx(12.5)


def test_exact_16ms_boundary_fails_closed() -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=1016.0,
        seat_id="seat-boundary",
    )
    receipt = verify_human_input_yield(event)
    assert receipt.passed is False
    assert "slow_yield_exceeded_threshold" in receipt.anomalies
    assert receipt.yield_latency_ms == pytest.approx(16.0)


def test_slow_yield_fails_closed() -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=1025.0,
        seat_id="seat-slow",
    )
    receipt = verify_human_input_yield(event)
    assert receipt.passed is False
    assert "slow_yield_exceeded_threshold" in receipt.anomalies


@pytest.mark.parametrize(
    ("yielded", "agent_ts"),
    [
        (False, 1005.0),
        (True, None),
        (False, None),
    ],
)
def test_missed_yield_fails_closed(yielded: bool, agent_ts: float | None) -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=agent_ts,
        yielded=yielded,
        seat_id="seat-missed",
    )
    receipt = verify_human_input_yield(event)
    assert receipt.passed is False
    assert "missed_yield" in receipt.anomalies


def test_non_monotonic_yield_timestamp_fails_closed() -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1010.0,
        agent_yield_ts_ms=1005.0,
        seat_id="seat-non-mono",
    )
    receipt = verify_human_input_yield(event)
    assert receipt.passed is False
    assert "non_monotonic_yield_timestamp" in receipt.anomalies


def test_motion_non_monotonic_and_zero_dt_fail_closed() -> None:
    non_mono = [
        MotionSample(x=0.0, y=0.0, timestamp_ms=100.0),
        MotionSample(x=10.0, y=0.0, timestamp_ms=90.0),
    ]
    r_non_mono = verify_hardware_motion_envelope(non_mono)
    assert r_non_mono.passed is False
    assert "non_monotonic_timestamp" in r_non_mono.anomalies

    zero_dt = [
        MotionSample(x=0.0, y=0.0, timestamp_ms=100.0),
        MotionSample(x=10.0, y=0.0, timestamp_ms=100.0),
    ]
    r_zero_dt = verify_hardware_motion_envelope(zero_dt)
    assert r_zero_dt.passed is False
    assert "zero_dt_jump" in r_zero_dt.anomalies


def test_motion_teleport_and_velocity_spike_fail_closed() -> None:
    teleport = [
        MotionSample(x=0.0, y=0.0, timestamp_ms=100.0),
        MotionSample(x=400.0, y=0.0, timestamp_ms=120.0),
    ]
    r_teleport = verify_hardware_motion_envelope(teleport)
    assert r_teleport.passed is False
    assert "synthetic_teleport_step" in r_teleport.anomalies

    spike = [
        MotionSample(x=0.0, y=0.0, timestamp_ms=100.0),
        MotionSample(x=50.0, y=0.0, timestamp_ms=102.0),
    ]
    r_spike = verify_hardware_motion_envelope(spike)
    assert r_spike.passed is False
    assert "synthetic_velocity_spike" in r_spike.anomalies


@pytest.mark.parametrize(
    "driver",
    [
        "bpy",
        "WM_SETTEXT",
        "CDP Runtime.evaluate",
        "fluidsynth",
        "reaper -renderproject",
    ],
)
def test_hollowing_bypass_drivers_fail_closed(driver: str) -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=1005.0,
        input_origin="hardware_os",
        source_driver=driver,
    )
    y_receipt = verify_human_input_yield(event)
    assert y_receipt.passed is False
    assert "hollowing_bypass_driver" in y_receipt.anomalies

    samples = [
        MotionSample(x=0.0, y=0.0, timestamp_ms=100.0, source_driver=driver),
        MotionSample(x=10.0, y=10.0, timestamp_ms=110.0, source_driver=driver),
    ]
    m_receipt = verify_hardware_motion_envelope(samples)
    assert m_receipt.passed is False
    assert "hollowing_bypass_driver" in m_receipt.anomalies


def test_non_hardware_origin_fails_closed() -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=1005.0,
        input_origin="synthetic_macro",
    )
    assert "non_hardware_origin" in verify_human_input_yield(event).anomalies

    samples = [
        MotionSample(x=0.0, y=0.0, timestamp_ms=100.0, input_origin="synthetic_macro"),
        MotionSample(x=5.0, y=5.0, timestamp_ms=110.0, input_origin="synthetic_macro"),
    ]
    assert "non_hardware_origin" in verify_hardware_motion_envelope(samples).anomalies


def test_malformed_telemetry_and_insufficient_samples_fail_closed() -> None:
    nan_event = HumanYieldEvent(human_input_ts_ms=math.nan, agent_yield_ts_ms=1005.0)
    assert "malformed_telemetry" in verify_human_input_yield(nan_event).anomalies

    inf_event = HumanYieldEvent(human_input_ts_ms=1000.0, agent_yield_ts_ms=math.inf)
    assert "malformed_telemetry" in verify_human_input_yield(inf_event).anomalies

    bool_event = HumanYieldEvent(human_input_ts_ms=True, agent_yield_ts_ms=1005.0)  # type: ignore[arg-type]
    assert "malformed_telemetry" in verify_human_input_yield(bool_event).anomalies

    assert "insufficient_samples" in verify_hardware_motion_envelope([]).anomalies
    assert (
        "insufficient_samples"
        in verify_hardware_motion_envelope([MotionSample(x=0.0, y=0.0, timestamp_ms=1.0)]).anomalies
    )

    bad_samples = [
        MotionSample(x=math.nan, y=0.0, timestamp_ms=1.0),
        MotionSample(x=1.0, y=1.0, timestamp_ms=2.0),
    ]
    assert "malformed_telemetry" in verify_hardware_motion_envelope(bad_samples).anomalies


def test_supervisor_wiring_records_pass_and_fail_verdicts() -> None:
    supervisor = SeatFabricSupervisor(motion_envelope_config=MotionEnvelopeConfig())

    pass_verdict = supervisor.verify_seat_human_yield_motion(
        "seat-1",
        HumanYieldEvent(human_input_ts_ms=1000.0, agent_yield_ts_ms=1010.0),
        _smooth_samples(),
    )
    assert pass_verdict.passed is True
    assert pass_verdict.seat_id == "seat-1"

    fail_verdict = supervisor.verify_seat_human_yield_motion(
        "seat-2",
        HumanYieldEvent(human_input_ts_ms=1000.0, agent_yield_ts_ms=1020.0),
        _smooth_samples(),
    )
    assert fail_verdict.passed is False
    assert fail_verdict.seat_id == "seat-2"
    assert "slow_yield_exceeded_threshold" in fail_verdict.anomalies

    all_verdicts = supervisor.recent_yield_motion_verdicts()
    assert len(all_verdicts) == 2
    assert supervisor.recent_yield_motion_verdicts("seat-1") == (pass_verdict,)
    assert supervisor.recent_yield_motion_verdicts("seat-2") == (fail_verdict,)
    assert fail_verdict.to_dict()["seat_id"] == "seat-2"
