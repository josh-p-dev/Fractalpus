"""Behavioral tests for Input Pacing SLO Watchdog and verifier wiring."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.desktop_pool.human_yield_motion_verifier import (
    HumanYieldEvent,
    MotionSample,
    verify_human_yield_and_motion,
)
from fractalpus.desktop_pool.input_pacing_slo_monitor import (
    DEFAULT_HUMAN_YIELD_SLO_MS,
    InputPacingSample,
    InputPacingSLOConfig,
    evaluate_input_pacing_slo,
    write_input_pacing_slo_receipt,
)


def _clean_pacing_samples() -> list[InputPacingSample]:
    return [
        InputPacingSample(timestamp_ms=1000.0 + idx * 8.0, input_latency_ms=3.0 + (idx % 3), yield_latency_ms=7.5)
        for idx in range(10)
    ]


def _smooth_motion_samples() -> list[MotionSample]:
    return [
        MotionSample(x=100.0, y=100.0, timestamp_ms=1000.0, input_origin="hardware_os"),
        MotionSample(x=112.0, y=109.0, timestamp_ms=1008.0, input_origin="hardware_os"),
        MotionSample(x=124.0, y=118.0, timestamp_ms=1016.0, input_origin="hardware_os"),
    ]


def test_clean_pacing_passes_latency_jitter_and_yield_slo() -> None:
    receipt = evaluate_input_pacing_slo(_clean_pacing_samples(), seat_id="seat-slo-1")
    assert receipt.passed is True
    assert receipt.sample_count == 10
    assert receipt.seat_id == "seat-slo-1"
    assert receipt.anomalies == ()
    assert receipt.reason == "ok"
    assert receipt.human_yield_slo_ms == DEFAULT_HUMAN_YIELD_SLO_MS
    assert receipt.human_yield_slo_compliant is True
    assert receipt.p50_latency_ms is not None and receipt.p50_latency_ms <= 8.0
    assert receipt.p95_latency_ms is not None and receipt.p95_latency_ms <= 12.0
    assert receipt.p99_latency_ms is not None and receipt.p99_latency_ms <= 15.0
    assert receipt.frame_jitter_p95_ms == pytest.approx(0.0)
    assert receipt.frame_jitter_range_ms == pytest.approx(0.0)
    assert receipt.mean_frame_delta_ms == pytest.approx(8.0)


def test_latency_breach_fails_closed_with_reason_codes() -> None:
    samples = [
        InputPacingSample(timestamp_ms=1000.0 + idx * 8.0, input_latency_ms=18.0, yield_latency_ms=6.0)
        for idx in range(5)
    ]
    receipt = evaluate_input_pacing_slo(samples)
    assert receipt.passed is False
    assert "latency_p50_slo_breach" in receipt.anomalies
    assert "latency_p95_slo_breach" in receipt.anomalies
    assert "latency_p99_slo_breach" in receipt.anomalies


def test_jitter_breach_fails_closed_with_reason_codes() -> None:
    timestamps = [1000.0, 1004.0, 1030.0, 1034.0, 1060.0]
    samples = [
        InputPacingSample(timestamp_ms=ts, input_latency_ms=2.0, yield_latency_ms=6.0)
        for ts in timestamps
    ]
    receipt = evaluate_input_pacing_slo(samples)
    assert receipt.passed is False
    assert "frame_jitter_p95_slo_breach" in receipt.anomalies
    assert "frame_jitter_range_slo_breach" in receipt.anomalies


def test_human_yield_16ms_boundary_and_above_fail_closed() -> None:
    samples = [
        InputPacingSample(timestamp_ms=1000.0, input_latency_ms=2.0, yield_latency_ms=16.0),
        InputPacingSample(timestamp_ms=1008.0, input_latency_ms=2.0, yield_latency_ms=10.0),
    ]
    receipt = evaluate_input_pacing_slo(samples)
    assert receipt.passed is False
    assert receipt.human_yield_slo_compliant is False
    assert "human_yield_slo_breach" in receipt.anomalies
    assert receipt.max_yield_latency_ms == pytest.approx(16.0)


def test_malformed_and_empty_inputs_fail_closed() -> None:
    assert "empty_sample_set" in evaluate_input_pacing_slo([]).anomalies

    for bad_ts, bad_lat, bad_yield in [
        (math.nan, 2.0, 5.0),
        (1000.0, math.inf, 5.0),
        (-1.0, 2.0, 5.0),
        (1000.0, -2.0, 5.0),
        (True, 2.0, 5.0),
        (1000.0, False, 5.0),
        (1000.0, 2.0, math.nan),
        (1000.0, 2.0, -0.1),
    ]:
        bad = [InputPacingSample(timestamp_ms=bad_ts, input_latency_ms=bad_lat, yield_latency_ms=bad_yield)]  # type: ignore[arg-type]
        receipt = evaluate_input_pacing_slo(bad)
        assert receipt.passed is False
        assert "malformed_telemetry" in receipt.anomalies


def test_atomic_receipt_write_round_trip(tmp_path: Path) -> None:
    receipt = evaluate_input_pacing_slo(_clean_pacing_samples(), seat_id="seat-rt")
    out_path = tmp_path / "nested" / "pacing_slo_receipt.json"
    written = write_input_pacing_slo_receipt(out_path, receipt)
    assert written == out_path
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded == receipt.to_dict()
    assert loaded["passed"] is True
    assert loaded["seat_id"] == "seat-rt"


def test_verifier_integration_with_pacing_slo_monitor() -> None:
    event = HumanYieldEvent(
        human_input_ts_ms=1000.0,
        agent_yield_ts_ms=1010.0,
        seat_id="seat-wired",
    )
    pass_verdict = verify_human_yield_and_motion(
        event,
        _smooth_motion_samples(),
        pacing_samples=_clean_pacing_samples(),
        pacing_slo_config=InputPacingSLOConfig(),
    )
    assert pass_verdict.passed is True
    assert pass_verdict.pacing_slo_receipt is not None
    assert pass_verdict.pacing_slo_receipt.passed is True
    assert pass_verdict.to_dict()["pacing_slo_receipt"]["passed"] is True

    slow_pacing = [
        InputPacingSample(timestamp_ms=1000.0 + idx * 8.0, input_latency_ms=2.0, yield_latency_ms=20.0)
        for idx in range(4)
    ]
    fail_verdict = verify_human_yield_and_motion(
        event,
        _smooth_motion_samples(),
        pacing_samples=slow_pacing,
    )
    assert fail_verdict.passed is False
    assert "human_yield_slo_breach" in fail_verdict.anomalies
