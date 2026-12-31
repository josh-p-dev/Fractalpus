"""Contract tests for desktop-pool audio route, WASAPI meter, and seat pressure bridges.

Verifies:
- Pure pressure governance (zero invented concurrency caps).
- Deterministic classification and validation across Python fallbacks.
- Honest malformed/unavailable native binary fallback handling.
- Windows ``CREATE_NO_WINDOW`` subprocess flag contract.
- Schema parity and CLI entrypoint behavior.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.desktop_pool import native_audio_route_bridge as audio_bridge
from fractalpus.desktop_pool import native_seat_pressure_bridge as pressure_bridge
from fractalpus.desktop_pool import native_wasapi_meter_bridge as meter_bridge

_INVENTED_CAP_TOKENS = (
    "HARD_CAP_",
    "MAX_WORKERS",
    "MAX_TABS",
    "clamp_concurrency",
)


@pytest.mark.parametrize(
    "module",
    [audio_bridge, meter_bridge, pressure_bridge],
)
def test_bridge_has_no_invented_cap_constants(module: object) -> None:
    source = Path(module.__file__).read_text(encoding="utf-8")
    for token in _INVENTED_CAP_TOKENS:
        assert token not in source, f"Found forbidden invented cap token {token!r} in {module.__name__}"


@pytest.mark.parametrize(
    "module",
    [audio_bridge, meter_bridge, pressure_bridge],
)
def test_bridge_self_test_python_fallback(module: object) -> None:
    result = module.self_test(force_python=True)
    assert result["ok"] is True
    assert result["backend"] == "python_fallback"
    assert result["engine"] == module.ENGINE_NAME
    assert result["version"] == module.ENGINE_VERSION


@pytest.mark.parametrize(
    "module",
    [audio_bridge, meter_bridge, pressure_bridge],
)
def test_bridge_subprocess_creationflags_contract(module: object) -> None:
    flags = module._subprocess_creationflags()
    if sys.platform == "win32":
        expected = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
        assert flags == expected
    else:
        assert flags == 0


def test_audio_route_classification_and_validation() -> None:
    routes = [
        {
            "pid": 1001,
            "seat_id": "seat-1",
            "process_name": "app.exe",
            "endpoint_id": "ep-1",
            "expected_endpoint_id": "ep-1",
            "sample_rate_hz": 48000,
            "volume_pct": 80,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 1002,
            "seat_id": "seat-2",
            "process_name": "app.exe",
            "endpoint_id": "ep-2",
            "expected_endpoint_id": "ep-2",
            "sample_rate_hz": 48000,
            "volume_pct": 50,
            "muted": True,
            "leak_to_primary": False,
        },
        {
            "pid": 1003,
            "seat_id": "seat-3",
            "process_name": "app.exe",
            "endpoint_id": "ep-3",
            "expected_endpoint_id": "ep-3",
            "sample_rate_hz": 48000,
            "volume_pct": 50,
            "muted": False,
            "leak_to_primary": True,
        },
        {
            "pid": 1004,
            "seat_id": "seat-4",
            "process_name": "app.exe",
            "endpoint_id": "ep-wrong",
            "expected_endpoint_id": "ep-4",
            "sample_rate_hz": 48000,
            "volume_pct": 50,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 1005,
            "seat_id": "seat-5",
            "process_name": "app.exe",
            "endpoint_id": "ep-5",
            "expected_endpoint_id": "ep-5",
            "sample_rate_hz": -1,
            "volume_pct": 50,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 1006,
            "seat_id": "seat-6",
            "process_name": "app.exe",
            "endpoint_id": "ep-6",
            "expected_endpoint_id": "ep-6",
            "sample_rate_hz": 48000,
            "volume_pct": -5,
            "muted": False,
            "leak_to_primary": False,
        },
        {
            "pid": 1007,
            "seat_id": "seat-7",
            "process_name": "app.exe",
            "endpoint_id": "ep-7",
            "expected_endpoint_id": "ep-7",
            "sample_rate_hz": 48000,
            "volume_pct": 120,
            "muted": False,
            "leak_to_primary": False,
        },
    ]

    result = audio_bridge.validate_audio_routes(routes, force_python=True)
    assert result["ok"] is True
    assert result["backend"] == "python_fallback"
    assert result["engine"] == audio_bridge.ENGINE_NAME
    assert result["valid_count"] == 2
    assert result["invalid_count"] == 5

    invalid_reasons = {item["pid"]: item["reason"] for item in result["invalid"]}
    assert invalid_reasons == {
        1003: "leak_to_primary",
        1004: "endpoint_mismatch",
        1005: "invalid_sample_rate",
        1006: "invalid_volume",
        1007: "invalid_volume",
    }


def test_wasapi_meter_validation_detects_leak_clipping_invalid_and_stale() -> None:
    result = meter_bridge.validate_meters(
        now_ms=10_000,
        stale_after_ms=1_000,
        noise_floor=0.005,
        target_pids=[100],
        samples=[
            {"pid": 100, "state": "active", "muted": False, "peak": 0.5, "timestamp_ms": 9_500},
            {"pid": 200, "state": "active", "muted": False, "peak": 0.995, "timestamp_ms": 9_800},
            {"pid": 300, "state": "active", "muted": True, "peak": 0.8, "timestamp_ms": 9_800},
            {"pid": 400, "state": "inactive", "muted": False, "peak": math.nan, "timestamp_ms": 8_000},
            {"pid": 500, "state": "active", "muted": False, "peak": 1.5, "timestamp_ms": 11_000},
        ],
        force_python=True,
    )

    assert result["ok"] is True
    assert result["backend"] == "python_fallback"
    assert result["engine"] == meter_bridge.ENGINE_NAME
    assert result["active_session_count"] == 4
    assert result["max_peak"] == pytest.approx(0.995)
    assert result["leak_pids"] == [200]
    assert result["clipping_pids"] == [200]
    assert result["invalid_pids"] == [400, 500]
    assert result["stale_count"] == 2
    assert result["isolation_ok"] is False


def test_seat_pressure_healthy_throttle_critical_and_rate_limit() -> None:
    healthy = pressure_bridge.evaluate_seat_pressure(
        requested_seats=16,
        ram_used_pct=40.0,
        cpu_used_pct=35.0,
        force_python=True,
    )
    assert healthy["decision"] == "admit"
    assert healthy["reason"] == "healthy"
    assert healthy["admitted_seats"] == 16
    assert healthy["recommended_delay_ms"] == 0

    ram_hot = pressure_bridge.evaluate_seat_pressure(
        requested_seats=10,
        ram_used_pct=88.0,
        cpu_used_pct=40.0,
        force_python=True,
    )
    assert ram_hot["decision"] == "throttle"
    assert ram_hot["reason"] == "ram_pressure"
    assert ram_hot["admitted_seats"] == 5
    assert ram_hot["recommended_delay_ms"] > 0

    critical = pressure_bridge.evaluate_seat_pressure(
        requested_seats=10,
        ram_used_pct=96.0,
        cpu_used_pct=96.0,
        force_python=True,
    )
    assert critical["decision"] == "throttle"
    assert critical["reason"] == "ram_and_cpu_pressure"
    assert critical["admitted_seats"] == 0

    backoff = pressure_bridge.evaluate_seat_pressure(
        requested_seats=10,
        rate_limited=True,
        retry_after_ms=1500,
        force_python=True,
    )
    assert backoff["decision"] == "backoff"
    assert backoff["reason"] == "rate_limited_429"
    assert backoff["admitted_seats"] == 0
    assert backoff["recommended_delay_ms"] == 1500


def test_malformed_native_binary_falls_back_cleanly(tmp_path: Path) -> None:
    fake_bin = tmp_path / "broken_s0.py"
    fake_bin.write_text("not a real executable", encoding="utf-8")

    audio_res = audio_bridge.validate_audio_routes([], binary_path=fake_bin)
    assert audio_res["ok"] is True
    assert audio_res["backend"] == "python_fallback"

    meter_res = meter_bridge.validate_meters(now_ms=1000, binary_path=fake_bin)
    assert meter_res["ok"] is True
    assert meter_res["backend"] == "python_fallback"

    pressure_res = pressure_bridge.evaluate_seat_pressure(requested_seats=4, binary_path=fake_bin)
    assert pressure_res["ok"] is True
    assert pressure_res["backend"] == "python_fallback"


def test_seat_pressure_cli_rejects_empty_stdin(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin.read", lambda: "")
    rc = pressure_bridge.main(["evaluate"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert out["error"] == "empty stdin"
