"""Tests for Pure-Blood S0 ``wasapi_meter_s0`` and its Python bridge."""

from __future__ import annotations

import math

from fractalpus.desktop_pool import native_wasapi_meter_bridge as bridge
from fractalpus.desktop_pool.pool_telemetry_guard import DesktopPoolTelemetryGuard


def test_wasapi_meter_self_test_fallback() -> None:
    resp = bridge.self_test(force_python=True)
    assert resp["ok"] is True
    assert resp["engine"] == "wasapi_meter_s0"
    assert resp["backend"] == "python_fallback"
    assert resp["version"] == "0.1.0"


def test_wasapi_meter_clean_isolation() -> None:
    resp = bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[100],
        samples=[
            {
                "pid": 100,
                "session_id": "seat-1",
                "peak": 0.42,
                "muted": False,
                "channel": "seat-1",
                "timestamp_ms": 980,
                "state": "active",
            },
            {
                "pid": 200,
                "session_id": "seat-2-quiet",
                "peak": 0.002,
                "muted": False,
                "channel": "seat-2",
                "timestamp_ms": 990,
                "state": "active",
            },
        ],
        force_python=True,
    )
    assert resp["ok"] is True
    assert resp["active_session_count"] == 2
    assert resp["max_peak"] == 0.42
    assert resp["leak_pids"] == []
    assert resp["clipping_pids"] == []
    assert resp["invalid_pids"] == []
    assert resp["stale_count"] == 0
    assert resp["isolation_ok"] is True


def test_wasapi_meter_detects_leak_clipping_invalid_and_stale() -> None:
    resp = bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[100],
        samples=[
            {
                "pid": 100,
                "session_id": "seat-1-clip",
                "peak": 0.995,
                "muted": False,
                "channel": "seat-1",
                "timestamp_ms": 950,
                "state": "active",
            },
            {
                "pid": 200,
                "session_id": "seat-2-leak",
                "peak": 0.3,
                "muted": False,
                "channel": "seat-2",
                "timestamp_ms": 960,
                "state": "active",
            },
            {
                "pid": 300,
                "session_id": "seat-3-muted",
                "peak": 0.8,
                "muted": True,
                "channel": "seat-3",
                "timestamp_ms": 200,
                "state": "inactive",
            },
            {
                "pid": 400,
                "session_id": "seat-4-oob",
                "peak": 1.25,
                "muted": False,
                "channel": "seat-4",
                "timestamp_ms": 1100,
                "state": "expired",
            },
            {
                "pid": 500,
                "session_id": "seat-5-nan",
                "peak": math.nan,
                "muted": False,
                "channel": "seat-5",
                "timestamp_ms": 995,
                "state": "active",
            },
        ],
        force_python=True,
    )
    assert resp["ok"] is True
    assert resp["active_session_count"] == 3
    assert resp["max_peak"] == 0.995
    assert resp["leak_pids"] == [200]
    assert resp["clipping_pids"] == [100]
    assert resp["invalid_pids"] == [400, 500]
    assert resp["stale_count"] == 2
    assert resp["isolation_ok"] is False


def test_pool_telemetry_guard_uses_wasapi_meter_bridge() -> None:
    guard = DesktopPoolTelemetryGuard()
    result = guard.validate_audio_meters(
        now_ms=1000,
        target_pids=[42],
        samples=[
            {
                "pid": 42,
                "session_id": "s-42",
                "peak": 0.25,
                "muted": False,
                "channel": "seat-a",
                "timestamp_ms": 990,
                "state": "active",
            }
        ],
        force_python=True,
    )
    assert result["ok"] is True
    assert result["engine"] == "wasapi_meter_s0"
    assert result["isolation_ok"] is True
