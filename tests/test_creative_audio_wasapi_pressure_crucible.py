"""Multi-seat audio routing, WASAPI metering, and seat-pressure crucible tests.

Exercises the pure-stdlib Python bridges for:
- ``audio_route_s0`` (per-seat audio isolation, zero cross-seat bleed)
- ``wasapi_meter_s0`` (empirical silence & clipping proof hooks, leak detection)
- ``seat_pressure_s0`` (dynamic RAM/CPU/429 backpressure, zero invented caps)
"""

from __future__ import annotations

import io
import json
import math
from typing import Any

import pytest

from fractalpus.desktop_pool import native_audio_route_bridge as audio_bridge
from fractalpus.desktop_pool import native_seat_pressure_bridge as pressure_bridge
from fractalpus.desktop_pool import native_wasapi_meter_bridge as meter_bridge


def _route(
    pid: int,
    seat_id: str,
    process_name: str,
    endpoint_id: str,
    expected_endpoint_id: str,
    *,
    sample_rate_hz: int = 48000,
    volume_pct: int = 80,
    muted: bool = False,
    leak_to_primary: bool = False,
) -> dict[str, Any]:
    return {
        "pid": pid,
        "seat_id": seat_id,
        "process_name": process_name,
        "endpoint_id": endpoint_id,
        "expected_endpoint_id": expected_endpoint_id,
        "sample_rate_hz": sample_rate_hz,
        "volume_pct": volume_pct,
        "muted": muted,
        "leak_to_primary": leak_to_primary,
    }


def _sample(
    pid: int,
    session_id: str,
    peak: float,
    channel: str,
    timestamp_ms: int,
    *,
    muted: bool = False,
    state: str = "active",
) -> dict[str, Any]:
    return {
        "pid": pid,
        "session_id": session_id,
        "peak": peak,
        "muted": muted,
        "channel": channel,
        "timestamp_ms": timestamp_ms,
        "state": state,
    }


def test_self_tests_python_fallback_schema() -> None:
    audio_st = audio_bridge.self_test(force_python=True)
    meter_st = meter_bridge.self_test(force_python=True)
    pressure_st = pressure_bridge.self_test(force_python=True)

    for payload, engine in (
        (audio_st, "audio_route_s0"),
        (meter_st, "wasapi_meter_s0"),
        (pressure_st, "seat_pressure_s0"),
    ):
        assert payload["ok"] is True
        assert payload["backend"] == "python_fallback"
        assert payload["engine"] == engine
        assert isinstance(payload["version"], str) and payload["version"]


def test_audio_route_per_seat_isolation_parallel_score_and_browser() -> None:
    routes = [
        _route(1001, "seat-score", "reaper.exe", "virt-score", "virt-score", volume_pct=85),
        _route(1002, "seat-browser", "chrome.exe", "virt-browser", "virt-browser", volume_pct=70),
        _route(1003, "seat-bleed", "chrome.exe", "virt-score", "virt-browser"),
        _route(
            1004,
            "seat-primary-leak",
            "reaper.exe",
            "virt-score",
            "virt-score",
            leak_to_primary=True,
        ),
        _route(1005, "seat-muted", "browser-tab", "virt-m", "virt-m", volume_pct=0, muted=True),
        _route(1006, "seat-bad-rate", "synth", "virt-s", "virt-s", sample_rate_hz=0),
        _route(1007, "seat-bad-vol", "synth", "virt-v", "virt-v", volume_pct=101),
    ]

    resp = audio_bridge.validate_audio_routes(routes, force_python=True)
    assert resp["ok"] is True
    assert resp["engine"] == "audio_route_s0"
    assert resp["valid_count"] == 3
    assert resp["invalid_count"] == 4

    valid_reasons = {row["pid"]: row["reason"] for row in resp["valid"]}
    invalid_reasons = {row["pid"]: row["reason"] for row in resp["invalid"]}
    assert valid_reasons == {1001: "ok", 1002: "ok", 1005: "muted"}
    assert invalid_reasons == {
        1003: "endpoint_mismatch",
        1004: "leak_to_primary",
        1006: "invalid_sample_rate",
        1007: "invalid_volume",
    }


def test_wasapi_meter_silence_clipping_and_leak_proof_hooks() -> None:
    samples = [
        _sample(2001, "score-main", 0.72, "seat-score", 980),
        _sample(2002, "browser-silence", 0.0, "seat-browser", 990),
        _sample(2003, "noise-floor-edge", 0.01, "seat-edge", 995),
        _sample(2004, "below-clip", 0.989, "seat-headroom", 995, muted=True),
        _sample(2005, "at-clip", 0.99, "seat-clip-a", 995, muted=True),
        _sample(2006, "unity-clip", 1.0, "seat-clip-b", 995, muted=True),
        _sample(2007, "leak-1", 0.22, "seat-leak", 990),
        _sample(2007, "leak-2-dup", 0.44, "seat-leak", 992),
        _sample(2008, "invalid-nan", math.nan, "seat-bad", 1200),
        _sample(2009, "invalid-neg", -0.1, "seat-bad2", 100),
    ]

    resp = meter_bridge.validate_meters(
        now_ms=1000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[2001],
        samples=samples,
        force_python=True,
    )
    assert resp["ok"] is True
    assert resp["engine"] == "wasapi_meter_s0"
    assert resp["leak_pids"] == [2007]
    assert resp["clipping_pids"] == [2005, 2006]
    assert resp["invalid_pids"] == [2008, 2009]
    assert resp["stale_count"] == 2
    assert resp["max_peak"] == 1.0
    assert resp["isolation_ok"] is False


def test_seat_pressure_dynamic_backpressure_and_zero_invented_caps() -> None:
    healthy_huge = pressure_bridge.evaluate_seat_pressure(
        requested_seats=100_000,
        ram_used_pct=42.0,
        cpu_used_pct=35.0,
        force_python=True,
    )
    assert healthy_huge["decision"] == "admit"
    assert healthy_huge["reason"] == "healthy"
    assert healthy_huge["admitted_seats"] == 100_000
    assert healthy_huge["recommended_delay_ms"] == 0

    ram_hot = pressure_bridge.evaluate_seat_pressure(
        requested_seats=10,
        ram_used_pct=88.0,
        cpu_used_pct=30.0,
        force_python=True,
    )
    assert ram_hot["decision"] == "throttle"
    assert ram_hot["reason"] == "ram_pressure"
    assert ram_hot["admitted_seats"] == 5
    assert ram_hot["recommended_delay_ms"] == 250

    cpu_hot = pressure_bridge.evaluate_seat_pressure(
        requested_seats=10,
        ram_used_pct=30.0,
        cpu_used_pct=89.0,
        force_python=True,
    )
    assert cpu_hot["decision"] == "throttle"
    assert cpu_hot["reason"] == "cpu_pressure"
    assert cpu_hot["admitted_seats"] == 5

    both_hot = pressure_bridge.evaluate_seat_pressure(
        requested_seats=8,
        ram_used_pct=90.0,
        cpu_used_pct=90.0,
        force_python=True,
    )
    assert both_hot["decision"] == "throttle"
    assert both_hot["reason"] == "ram_and_cpu_pressure"
    assert both_hot["admitted_seats"] == 4

    critical = pressure_bridge.evaluate_seat_pressure(
        requested_seats=16,
        ram_used_pct=96.0,
        cpu_used_pct=20.0,
        force_python=True,
    )
    assert critical["decision"] == "throttle"
    assert critical["admitted_seats"] == 0

    single_floor = pressure_bridge.evaluate_seat_pressure(
        requested_seats=1,
        ram_used_pct=90.0,
        cpu_used_pct=20.0,
        force_python=True,
    )
    assert single_floor["admitted_seats"] == 1

    backoff = pressure_bridge.evaluate_seat_pressure(
        requested_seats=8,
        ram_used_pct=15.0,
        cpu_used_pct=15.0,
        retry_after_ms=1500,
        rate_limited=True,
        force_python=True,
    )
    assert backoff["decision"] == "backoff"
    assert backoff["reason"] == "rate_limited_429"
    assert backoff["admitted_seats"] == 0
    assert backoff["recommended_delay_ms"] == 1500


def test_seat_pressure_cli_entrypoint(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    assert pressure_bridge.main(["--version"]) == 0
    assert "seat_pressure_s0" in capsys.readouterr().out

    assert pressure_bridge.main(["self-test"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    payload = json.dumps({"requested_seats": 6, "ram_used_pct": 25.0, "cpu_used_pct": 20.0})
    monkeypatch.setattr("sys.stdin", io.StringIO(payload))
    assert pressure_bridge.main(["evaluate"]) == 0
    evaluated = json.loads(capsys.readouterr().out)
    assert evaluated["decision"] == "admit"
    assert evaluated["admitted_seats"] == 6


def test_combined_multi_seat_creative_crucible_lifecycle() -> None:
    routes = [
        _route(3001, "seat-orchestra", "reaper.exe", "virt-orch", "virt-orch"),
        _route(3002, "seat-browser", "chrome.exe", "virt-web", "virt-web"),
    ]
    route_resp = audio_bridge.validate_audio_routes(routes, force_python=True)
    assert route_resp["invalid_count"] == 0

    clean_meters = meter_bridge.validate_meters(
        now_ms=2000,
        stale_after_ms=500,
        noise_floor=0.01,
        target_pids=[3001, 3002],
        samples=[
            _sample(3001, "orch-out", 0.62, "seat-orchestra", 1980),
            _sample(3002, "web-out", 0.41, "seat-browser", 1985),
        ],
        force_python=True,
    )
    assert clean_meters["isolation_ok"] is True
    assert clean_meters["clipping_pids"] == []

    admit = pressure_bridge.evaluate_seat_pressure(
        requested_seats=2,
        ram_used_pct=55.0,
        cpu_used_pct=48.0,
        force_python=True,
    )
    assert admit["decision"] == "admit"
    assert admit["admitted_seats"] == 2
