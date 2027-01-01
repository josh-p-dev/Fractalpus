"""Behavioral and adversarial tests for Hardware Input Latency & Focus-Contention Profiler."""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path

import pytest

from fractalpus.desktop_pool.hardware_input_profiler import (
    HardwareInputEvent,
    HardwareInputProfiler,
    compute_percentile,
    profile_hardware_input_events,
    write_hardware_input_profile,
)
from fractalpus.desktop_pool.input_pacing_slo_monitor import (
    build_hardware_input_profile_from_events,
)


def test_100_timings_and_3_focus_steals_exact_percentiles_and_receipts() -> None:
    profiler = HardwareInputProfiler(default_seat_id="seat-ep2-1")
    steal_indices = {12: (2001, "PopupA"), 47: (2002, "ToastB"), 89: (2003, "ModalC")}
    expected_latencies_ns: list[float] = []

    for idx in range(100):
        duration_ns = (idx + 1) * 1_000_000  # 1ms .. 100ms
        expected_latencies_ns.append(float(duration_ns))
        actual_hwnd, title = steal_indices.get(idx, (1000, "TargetApp"))
        profiler.record(
            action_type="mouse_click" if idx % 2 == 0 else "key_press",
            dispatched_ns=idx * 10_000_000,
            acknowledged_ns=idx * 10_000_000 + duration_ns,
            expected_hwnd=1000,
            actual_hwnd=actual_hwnd,
            window_title=title,
        )

    profile = profiler.build_profile()
    assert profile.sample_count == 100
    assert profile.seat_id == "seat-ep2-1"
    assert profile.focus_steal_count == 3
    assert profile.clean_focus is False

    expected_p50 = compute_percentile(expected_latencies_ns, 50.0)
    expected_p95 = compute_percentile(expected_latencies_ns, 95.0)
    expected_p99 = compute_percentile(expected_latencies_ns, 99.0)
    assert profile.p50_latency_ns == pytest.approx(expected_p50)
    assert profile.p50_latency_ms == pytest.approx(expected_p50 / 1_000_000.0)
    assert profile.p95_latency_ns == pytest.approx(expected_p95)
    assert profile.p95_latency_ms == pytest.approx(expected_p95 / 1_000_000.0)
    assert profile.p99_latency_ns == pytest.approx(expected_p99)
    assert profile.p99_latency_ms == pytest.approx(expected_p99 / 1_000_000.0)
    assert profile.min_latency_ms == pytest.approx(1.0)
    assert profile.max_latency_ms == pytest.approx(100.0)

    assert len(profile.focus_steals) == 3
    assert [(s.expected_hwnd, s.actual_hwnd, s.window_title, s.seat_id) for s in profile.focus_steals] == [
        (1000, 2001, "PopupA", "seat-ep2-1"),
        (1000, 2002, "ToastB", "seat-ep2-1"),
        (1000, 2003, "ModalC", "seat-ep2-1"),
    ]


def test_clean_focus_run_reports_zero_steals() -> None:
    events = [
        HardwareInputEvent(
            action_type="mouse_move",
            dispatched_ns=1_000_000,
            acknowledged_ns=3_500_000,
            expected_hwnd=42,
            actual_hwnd=42,
            seat_id="seat-clean",
            window_title="MainWindow",
        )
    ]
    profile = profile_hardware_input_events(events)
    assert profile.focus_steal_count == 0
    assert profile.clean_focus is True
    assert profile.focus_steals == ()
    assert profile.p50_latency_ms == pytest.approx(2.5)


def test_malformed_and_negative_duration_timings_fail_closed() -> None:
    with pytest.raises(ValueError, match="acknowledged_ns"):
        HardwareInputEvent(
            action_type="click",
            dispatched_ns=5_000,
            acknowledged_ns=4_999,
            expected_hwnd=1,
            actual_hwnd=1,
        )

    for bad_val in (True, False, math.nan, math.inf, -math.inf, -1, 1.5):
        with pytest.raises(ValueError):
            HardwareInputEvent(
                action_type="click",
                dispatched_ns=bad_val,  # type: ignore[arg-type]
                acknowledged_ns=10_000,
                expected_hwnd=1,
                actual_hwnd=1,
            )

    for bad_hwnd in (True, False, -5, 2.5):
        with pytest.raises(ValueError):
            HardwareInputEvent(
                action_type="click",
                dispatched_ns=100,
                acknowledged_ns=200,
                expected_hwnd=bad_hwnd,  # type: ignore[arg-type]
                actual_hwnd=1,
            )

    with pytest.raises(ValueError, match="action_type"):
        HardwareInputEvent(
            action_type="   ",
            dispatched_ns=100,
            acknowledged_ns=200,
            expected_hwnd=1,
            actual_hwnd=1,
        )

    with pytest.raises(ValueError, match="non-empty"):
        profile_hardware_input_events([])


def test_json_serialization_utc_timestamp_and_atomic_write(tmp_path: Path) -> None:
    events = [
        HardwareInputEvent(
            action_type="key_press",
            dispatched_ns=100,
            acknowledged_ns=2_100_100,
            expected_hwnd=10,
            actual_hwnd=10,
            seat_id="seat-json",
        )
    ]
    profile = profile_hardware_input_events(events)
    parsed = json.loads(profile.to_json())
    ts = parsed["generated_at_utc"]
    assert ts.endswith(("+00:00", "Z"))
    datetime.fromisoformat(ts.replace("Z", "+00:00"))

    out_path = tmp_path / "nested" / "hardware_input_profile.json"
    written = write_hardware_input_profile(out_path, profile)
    assert written == out_path
    assert json.loads(out_path.read_text(encoding="utf-8")) == parsed


def test_input_pacing_slo_monitor_wiring_helper() -> None:
    events = [
        HardwareInputEvent(
            action_type="mouse_click",
            dispatched_ns=0,
            acknowledged_ns=4_000_000,
            expected_hwnd=7,
            actual_hwnd=9,
            window_title="Overlay",
        )
    ]
    profile = build_hardware_input_profile_from_events(events, seat_id="seat-wired")
    assert profile.sample_count == 1
    assert profile.seat_id == "seat-wired"
    assert profile.focus_steal_count == 1
    assert profile.clean_focus is False
    assert profile.p50_latency_ms == pytest.approx(4.0)
