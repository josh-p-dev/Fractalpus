"""Cross-module parity and latency tests for audio_route_s0 and wasapi_meter_s0."""

from __future__ import annotations

import math
import time

import pytest

from fractalpus.desktop_pool import (
    native_audio_route_bridge as route_bridge,
)
from fractalpus.desktop_pool import (
    native_wasapi_meter_bridge as meter_bridge,
)


def _route_entry(
    *,
    pid: int,
    seat_id: str,
    endpoint_id: str,
    expected_endpoint_id: str,
    sample_rate_hz: int = 48000,
    volume_pct: int = 80,
    muted: bool = False,
    leak_to_primary: bool = False,
) -> dict[str, object]:
    return {
        "pid": pid,
        "seat_id": seat_id,
        "process_name": f"app-{seat_id}",
        "endpoint_id": endpoint_id,
        "expected_endpoint_id": expected_endpoint_id,
        "sample_rate_hz": sample_rate_hz,
        "volume_pct": volume_pct,
        "muted": muted,
        "leak_to_primary": leak_to_primary,
    }


def _meter_sample(
    *,
    pid: int,
    seat_id: str,
    peak: float,
    muted: bool = False,
    timestamp_ms: int = 990,
    state: str = "active",
) -> dict[str, object]:
    return {
        "pid": pid,
        "session_id": f"sess-{seat_id}",
        "peak": peak,
        "muted": muted,
        "channel": seat_id,
        "timestamp_ms": timestamp_ms,
        "state": state,
    }


def test_per_seat_endpoint_isolation_parity() -> None:
    """Isolated seats pass both bridges; leaking/mismatched seats fail both."""
    clean_routes = [
        _route_entry(pid=101, seat_id="seat-1", endpoint_id="virt-1", expected_endpoint_id="virt-1"),
        _route_entry(pid=102, seat_id="seat-2", endpoint_id="virt-2", expected_endpoint_id="virt-2"),
    ]
    clean_route_resp = route_bridge.validate_audio_routes(clean_routes, force_python=True)
    clean_meter_resp = meter_bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[101, 102],
        samples=[
            _meter_sample(pid=101, seat_id="seat-1", peak=0.35),
            _meter_sample(pid=102, seat_id="seat-2", peak=0.20),
        ],
        force_python=True,
    )
    assert clean_route_resp["ok"] is True
    assert clean_route_resp["valid_count"] == 2
    assert clean_route_resp["invalid_count"] == 0
    assert clean_meter_resp["ok"] is True
    assert clean_meter_resp["isolation_ok"] is True
    assert clean_meter_resp["leak_pids"] == []

    # Cross-seat leak / wrong endpoint must be flagged by both modules.
    leaked_routes = [
        _route_entry(pid=101, seat_id="seat-1", endpoint_id="virt-1", expected_endpoint_id="virt-1"),
        _route_entry(
            pid=202,
            seat_id="seat-2",
            endpoint_id="primary-speakers",
            expected_endpoint_id="virt-2",
            leak_to_primary=True,
        ),
    ]
    leaked_route_resp = route_bridge.validate_audio_routes(leaked_routes, force_python=True)
    leaked_meter_resp = meter_bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[101],
        samples=[
            _meter_sample(pid=101, seat_id="seat-1", peak=0.35),
            _meter_sample(pid=202, seat_id="seat-2", peak=0.45),
        ],
        force_python=True,
    )
    assert leaked_route_resp["invalid_count"] == 1
    assert leaked_route_resp["invalid"][0]["pid"] == 202
    assert leaked_route_resp["invalid"][0]["reason"] == "leak_to_primary"
    assert leaked_meter_resp["isolation_ok"] is False
    assert leaked_meter_resp["leak_pids"] == [202]


def test_silence_and_clipping_boundary_parity() -> None:
    """Muted/silent seats stay clean; clipping peaks are surfaced without dropping valid routes."""
    routes = [
        _route_entry(
            pid=301,
            seat_id="seat-silent",
            endpoint_id="virt-1",
            expected_endpoint_id="virt-1",
            volume_pct=0,
            muted=True,
        ),
        _route_entry(
            pid=302,
            seat_id="seat-quiet",
            endpoint_id="virt-2",
            expected_endpoint_id="virt-2",
            volume_pct=10,
            muted=False,
        ),
        _route_entry(
            pid=303,
            seat_id="seat-clip",
            endpoint_id="virt-3",
            expected_endpoint_id="virt-3",
            volume_pct=100,
            muted=False,
        ),
    ]
    route_resp = route_bridge.validate_audio_routes(routes, force_python=True)
    meter_resp = meter_bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[302, 303],
        samples=[
            _meter_sample(pid=301, seat_id="seat-silent", peak=0.0, muted=True),
            _meter_sample(pid=302, seat_id="seat-quiet", peak=0.005, muted=False),
            _meter_sample(pid=303, seat_id="seat-clip", peak=0.995, muted=False),
        ],
        force_python=True,
    )

    assert route_resp["valid_count"] == 3
    assert route_resp["invalid_count"] == 0
    assert [item["reason"] for item in route_resp["valid"]] == ["muted", "ok", "ok"]
    assert meter_resp["clipping_pids"] == [303]
    assert meter_resp["leak_pids"] == []
    assert meter_resp["invalid_pids"] == []


def test_fail_closed_invalid_id_and_bounds_parity() -> None:
    """Out-of-bounds values and NaN/non-finite samples fail closed in both bridges."""
    routes = [
        _route_entry(
            pid=401,
            seat_id="seat-bad-ep",
            endpoint_id="virt-wrong",
            expected_endpoint_id="virt-1",
        ),
        _route_entry(
            pid=402,
            seat_id="seat-bad-rate",
            endpoint_id="virt-2",
            expected_endpoint_id="virt-2",
            sample_rate_hz=0,
        ),
        _route_entry(
            pid=403,
            seat_id="seat-bad-vol",
            endpoint_id="virt-3",
            expected_endpoint_id="virt-3",
            volume_pct=150,
        ),
    ]
    route_resp = route_bridge.validate_audio_routes(routes, force_python=True)
    meter_resp = meter_bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[401],
        samples=[
            _meter_sample(pid=401, seat_id="seat-bad-ep", peak=0.5),
            _meter_sample(pid=402, seat_id="seat-bad-rate", peak=1.25),
            _meter_sample(pid=403, seat_id="seat-bad-vol", peak=math.nan),
        ],
        force_python=True,
    )

    assert route_resp["valid_count"] == 0
    assert route_resp["invalid_count"] == 3
    assert {item["reason"] for item in route_resp["invalid"]} == {
        "endpoint_mismatch",
        "invalid_sample_rate",
        "invalid_volume",
    }
    assert meter_resp["isolation_ok"] is False
    assert meter_resp["invalid_pids"] == [402, 403]


def test_latency_sanity_check() -> None:
    """Batch validation across both bridges stays well under a generous latency bound."""
    seat_count = 32
    routes = [
        _route_entry(
            pid=1000 + i,
            seat_id=f"seat-{i}",
            endpoint_id=f"virt-{i}",
            expected_endpoint_id=f"virt-{i}",
        )
        for i in range(seat_count)
    ]
    samples = [
        _meter_sample(pid=1000 + i, seat_id=f"seat-{i}", peak=0.25)
        for i in range(seat_count)
    ]
    target_pids = [1000 + i for i in range(seat_count)]

    start = time.perf_counter()
    route_resp = route_bridge.validate_audio_routes(routes, force_python=True)
    meter_resp = meter_bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=target_pids,
        samples=samples,
        force_python=True,
    )
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert route_resp["valid_count"] == seat_count
    assert meter_resp["isolation_ok"] is True
    assert elapsed_ms < 500.0, f"parity batch latency too high: {elapsed_ms:.2f}ms"


def test_native_vs_python_parity_when_binaries_present() -> None:
    """When native S0 binaries are built, self-test metadata matches Python fallback."""
    route_bin = route_bridge.find_audio_route_binary()
    if route_bin is None:
        pytest.skip("audio_route_s0 native binary not built yet")

    native_st = route_bridge.self_test(binary_path=route_bin)
    py_st = route_bridge.self_test(force_python=True)
    assert native_st["ok"] is True
    assert native_st["engine"] == py_st["engine"]
    assert native_st["version"] == py_st["version"]
