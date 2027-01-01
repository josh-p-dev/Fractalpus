"""Behavioral parity tests for native Blood S0 backoff jitter window and Python fallback."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.autopilot.blood_ipc_bridge import (
    compute_backoff_jitter_window,
    locate_backoff_window_binary,
)


def test_python_fallback_determinism_and_window_bounds() -> None:
    r1 = compute_backoff_jitter_window(
        attempt=2,
        base_delay_ms=100.0,
        max_delay_ms=10000.0,
        jitter_ratio=0.4,
        seed=42,
        prefer_native=False,
    )
    r2 = compute_backoff_jitter_window(
        attempt=2,
        base_delay_ms=100.0,
        max_delay_ms=10000.0,
        jitter_ratio=0.4,
        seed=42,
        prefer_native=False,
    )
    assert r1["ok"] is True
    assert r1["engine"] == "backoff_window_s0"
    assert r1["backend"] == "python_fallback"
    assert r1["used_native"] is False
    assert r1["fallback_reason"] == "native_disabled"
    assert r1["raw_delay_ms"] == 400.0
    assert r1["window_min_ms"] == pytest.approx(240.0)
    assert r1["window_max_ms"] == pytest.approx(400.0)
    assert r1["window_min_ms"] <= r1["delay_ms"] <= r1["window_max_ms"]
    assert r1["delay_ms"] == r2["delay_ms"]


def test_exponential_growth_and_max_delay_clamp() -> None:
    a0 = compute_backoff_jitter_window(
        attempt=0, base_delay_ms=50.0, max_delay_ms=500.0, jitter_ratio=0.0, prefer_native=False
    )
    a1 = compute_backoff_jitter_window(
        attempt=1, base_delay_ms=50.0, max_delay_ms=500.0, jitter_ratio=0.0, prefer_native=False
    )
    a2 = compute_backoff_jitter_window(
        attempt=2, base_delay_ms=50.0, max_delay_ms=500.0, jitter_ratio=0.0, prefer_native=False
    )
    a5 = compute_backoff_jitter_window(
        attempt=5, base_delay_ms=50.0, max_delay_ms=500.0, jitter_ratio=0.0, prefer_native=False
    )
    assert a0["raw_delay_ms"] == 50.0
    assert a1["raw_delay_ms"] == 100.0
    assert a2["raw_delay_ms"] == 200.0
    assert a5["raw_delay_ms"] == 500.0
    assert a5["delay_ms"] == 500.0


def test_retry_after_honored_never_below_retry_after() -> None:
    res = compute_backoff_jitter_window(
        attempt=1,
        base_delay_ms=100.0,
        max_delay_ms=1000.0,
        jitter_ratio=0.5,
        retry_after_ms=5000.0,
        http_429=True,
        seed=7,
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["retry_after_honored"] is True
    assert res["delay_ms"] >= 5000.0
    assert res["window_min_ms"] >= 5000.0
    assert res["window_max_ms"] >= 5000.0
    assert res["pressure_state"] == "rate_limited"
    assert res["should_shed"] is True
    assert res["recommended_scale_factor"] == 0.25


def test_pressure_and_latency_scaling() -> None:
    elev = compute_backoff_jitter_window(
        attempt=0,
        base_delay_ms=100.0,
        max_delay_ms=60000.0,
        jitter_ratio=0.0,
        ram_pressure=0.55,
        cpu_pressure=0.1,
        latency_ratio=1.0,
        prefer_native=False,
    )
    assert elev["pressure_multiplier"] == 1.5
    assert elev["pressure_state"] == "elevated"
    assert elev["should_shed"] is False
    assert elev["recommended_scale_factor"] == 0.75

    bp = compute_backoff_jitter_window(
        attempt=0,
        base_delay_ms=100.0,
        max_delay_ms=60000.0,
        jitter_ratio=0.0,
        ram_pressure=0.85,
        cpu_pressure=0.1,
        latency_ratio=1.0,
        prefer_native=False,
    )
    assert bp["pressure_multiplier"] == 2.0
    assert bp["pressure_state"] == "backpressure"
    assert bp["should_shed"] is False
    assert bp["recommended_scale_factor"] == 0.5

    shed = compute_backoff_jitter_window(
        attempt=2,
        base_delay_ms=100.0,
        max_delay_ms=60000.0,
        jitter_ratio=0.5,
        ram_pressure=0.92,
        cpu_pressure=0.2,
        latency_ratio=2.0,
        seed=7,
        prefer_native=False,
    )
    assert shed["pressure_multiplier"] == 4.0
    assert shed["raw_delay_ms"] == 1600.0
    assert shed["window_min_ms"] == 800.0
    assert shed["window_max_ms"] == 1600.0
    assert shed["should_shed"] is True
    assert shed["recommended_scale_factor"] == 0.25


@pytest.mark.parametrize(
    "kwargs",
    [
        {"attempt": -1},
        {"seed": -5},
        {"base_delay_ms": -1.0},
        {"base_delay_ms": math.nan},
        {"base_delay_ms": math.inf},
        {"max_delay_ms": -10.0},
        {"jitter_ratio": -0.1},
        {"jitter_ratio": 1.1},
        {"jitter_ratio": math.nan},
        {"retry_after_ms": -1.0},
        {"retry_after_ms": math.inf},
        {"ram_pressure": -0.2},
        {"cpu_pressure": math.nan},
        {"latency_ratio": -0.5},
    ],
)
def test_fail_closed_invalid_fields(kwargs: dict[str, object]) -> None:
    res = compute_backoff_jitter_window(prefer_native=False, **kwargs)  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["error_code"] == "INVALID_FIELD"
    assert res["used_native"] is False


def test_locate_backoff_window_binary_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin = tmp_path / "custom_backoff_bin.exe"
    fake_bin.write_text("placeholder", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_BACKOFF_WINDOW_BIN", str(fake_bin))
    located = locate_backoff_window_binary(repo_root=tmp_path)
    assert located == fake_bin


def test_native_binary_error_falls_back_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_bin = tmp_path / "failing_bin.bat" if sys.platform == "win32" else tmp_path / "failing_bin"
    if sys.platform == "win32":
        bad_bin.write_text("@echo off\r\nexit /b 3\r\n", encoding="utf-8")
    else:
        bad_bin.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        bad_bin.chmod(0o755)
    monkeypatch.setenv("FRACTALPUS_BACKOFF_WINDOW_BIN", str(bad_bin))

    res = compute_backoff_jitter_window(attempt=1, base_delay_ms=100.0, prefer_native=True)
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"].startswith("native_")


def test_native_blood_binary_parity_when_available() -> None:
    bin_path = locate_backoff_window_binary()
    if bin_path is None:
        pytest.skip("native backoff_window_s0 binary not built/available")

    py_res = compute_backoff_jitter_window(
        attempt=2,
        base_delay_ms=100.0,
        max_delay_ms=60000.0,
        jitter_ratio=0.25,
        retry_after_ms=500.0,
        http_429=True,
        ram_pressure=0.2,
        cpu_pressure=0.2,
        latency_ratio=1.0,
        seed=42,
        prefer_native=False,
    )
    nat_res = compute_backoff_jitter_window(
        attempt=2,
        base_delay_ms=100.0,
        max_delay_ms=60000.0,
        jitter_ratio=0.25,
        retry_after_ms=500.0,
        http_429=True,
        ram_pressure=0.2,
        cpu_pressure=0.2,
        latency_ratio=1.0,
        seed=42,
        prefer_native=True,
    )
    assert nat_res["ok"] is True
    assert nat_res["used_native"] is True
    assert nat_res["backend"] == "native_blood_s0"
    assert nat_res["delay_ms"] == pytest.approx(py_res["delay_ms"])
    assert nat_res["retry_after_honored"] == py_res["retry_after_honored"]
    assert nat_res["pressure_state"] == py_res["pressure_state"]

    # Also verify malformed JSON fails closed on the native binary directly
    proc = subprocess.run(
        [str(bin_path)],
        input="not-json",
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    assert proc.returncode != 0
    parsed = json.loads(proc.stdout.strip())
    assert parsed["ok"] is False
    assert parsed["error_code"] == "INVALID_JSON"
