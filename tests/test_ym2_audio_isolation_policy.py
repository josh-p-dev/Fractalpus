"""Tests for YM-2 per-seat virtual audio isolation policy and bridge wiring."""

from __future__ import annotations

import pytest

from fractalpus.desktop_pool.audio_isolation_policy import (
    AudioIsolationError,
    AudioIsolationPolicy,
    assert_audio_isolated,
    evaluate_audio_isolation,
)
from fractalpus.desktop_pool.native_audio_route_bridge import evaluate_isolated_routes


def _route(
    *,
    pid: int = 1001,
    seat_id: str = "seat-a",
    endpoint_id: str = "vcam-cable-a",
    expected_endpoint_id: str = "vcam-cable-a",
    sample_rate_hz: int = 48000,
    volume_pct: int = 80,
    muted: bool = False,
    leak_to_primary: bool = False,
) -> dict[str, object]:
    return {
        "pid": pid,
        "seat_id": seat_id,
        "process_name": "app.exe",
        "endpoint_id": endpoint_id,
        "expected_endpoint_id": expected_endpoint_id,
        "sample_rate_hz": sample_rate_hz,
        "volume_pct": volume_pct,
        "muted": muted,
        "leak_to_primary": leak_to_primary,
    }


def _meter(
    *,
    pid: int = 1001,
    peak: float = 0.25,
    state: str = "active",
    muted: bool = False,
    timestamp_ms: int = 1000,
) -> dict[str, object]:
    return {
        "pid": pid,
        "peak": peak,
        "state": state,
        "muted": muted,
        "timestamp_ms": timestamp_ms,
    }


def test_clean_isolated_routes_pass() -> None:
    routes = [
        _route(pid=101, seat_id="seat-1", endpoint_id="vb-1", expected_endpoint_id="vb-1"),
        _route(pid=102, seat_id="seat-2", endpoint_id="vb-2", expected_endpoint_id="vb-2"),
    ]
    verdict = assert_audio_isolated(
        routes,
        meter_samples=[_meter(pid=101, peak=0.3), _meter(pid=102, peak=0.2)],
        now_ms=1100,
        policy=AudioIsolationPolicy(force_python=True, expect_active_audio=True),
    )
    assert verdict["ok"] is True
    assert verdict["isolated"] is True
    assert verdict["reason_codes"] == []
    assert len(verdict["seat_reports"]) == 2
    assert verdict["meter_summary"] is not None


def test_leak_to_primary_fails_closed() -> None:
    with pytest.raises(AudioIsolationError) as exc_info:
        assert_audio_isolated(
            [_route(leak_to_primary=True)],
            policy=AudioIsolationPolicy(force_python=True),
        )
    assert "leak_to_primary" in exc_info.value.verdict["reason_codes"]
    assert exc_info.value.verdict["isolated"] is False


def test_endpoint_collision_detected() -> None:
    routes = [
        _route(pid=101, seat_id="seat-1", endpoint_id="shared-vb", expected_endpoint_id="shared-vb"),
        _route(pid=102, seat_id="seat-2", endpoint_id="shared-vb", expected_endpoint_id="shared-vb"),
    ]
    verdict = evaluate_audio_isolation(routes, policy=AudioIsolationPolicy(force_python=True))
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "endpoint_collision" in verdict["reason_codes"]


def test_shared_endpoint_allowed_when_policy_permits() -> None:
    routes = [
        _route(pid=101, seat_id="seat-1", endpoint_id="shared-vb", expected_endpoint_id="shared-vb"),
        _route(pid=102, seat_id="seat-2", endpoint_id="shared-vb", expected_endpoint_id="shared-vb"),
    ]
    verdict = evaluate_audio_isolation(
        routes,
        policy=AudioIsolationPolicy(disallow_shared_endpoints=False, force_python=True),
    )
    assert verdict["ok"] is True
    assert verdict["isolated"] is True


def test_route_mismatch_and_invalid_params() -> None:
    routes = [
        _route(pid=1, seat_id="s1", endpoint_id="wrong", expected_endpoint_id="right"),
        _route(pid=2, seat_id="s2", sample_rate_hz=0),
        _route(pid=3, seat_id="s3", volume_pct=150),
    ]
    verdict = evaluate_audio_isolation(routes, policy=AudioIsolationPolicy(force_python=True))
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert "endpoint_mismatch" in verdict["reason_codes"]
    assert "invalid_sample_rate" in verdict["reason_codes"]
    assert "invalid_volume" in verdict["reason_codes"]


def test_meter_clipping_leak_invalid_stale_and_silence() -> None:
    routes = [_route(pid=101)]
    samples = [
        _meter(pid=101, peak=0.995, timestamp_ms=1000),
        _meter(pid=999, peak=0.4, timestamp_ms=1000),
        _meter(pid=102, peak=1.5, timestamp_ms=1000),
        _meter(pid=101, peak=0.1, timestamp_ms=10),
    ]
    verdict = evaluate_audio_isolation(
        routes,
        meter_samples=samples,
        now_ms=2000,
        policy=AudioIsolationPolicy(force_python=True),
    )
    assert verdict["ok"] is False
    assert verdict["isolated"] is False
    assert set(verdict["reason_codes"]) == {
        "audio_clipping",
        "meter_leak",
        "invalid_meter_sample",
        "stale_meter_sample",
    }

    silent_verdict = evaluate_audio_isolation(
        routes,
        meter_samples=[_meter(pid=101, peak=0.001, timestamp_ms=1000)],
        now_ms=1100,
        policy=AudioIsolationPolicy(expect_active_audio=True, force_python=True),
    )
    assert silent_verdict["ok"] is False
    assert silent_verdict["isolated"] is True
    assert silent_verdict["reason_codes"] == ["unexpected_silence"]


def test_native_bridge_lazy_wrapper() -> None:
    verdict = evaluate_isolated_routes(
        [_route(pid=101)],
        policy=AudioIsolationPolicy(force_python=True),
    )
    assert verdict["ok"] is True
    assert verdict["isolated"] is True
