"""Behavioral and native-vs-Python parity tests for backoff_window_s0."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.scale_ops.native_backoff_bridge import (
    compute_backoff_window,
    parse_retry_after_window,
    resolve_backoff_window_s0_binary,
)
from fractalpus.scale_ops.provider_backoff import parse_retry_after


def test_clear_window_python_fallback() -> None:
    res = compute_backoff_window(
        consecutive_failures=0,
        base_delay_seconds=1.0,
        max_delay_seconds=60.0,
        ram_pressure=0.1,
        cpu_pressure=0.2,
        latency_ratio=1.0,
        http_429=False,
        force_python=True,
    )
    assert res["ok"] is True
    assert res["engine"] == "backoff_window_s0"
    assert res["backend"] == "python_fallback"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "force_python"
    assert res["delay_seconds"] == 0.0
    assert res["retry_after_used"] is False
    assert res["pressure_multiplier"] == 1.0
    assert res["pressure_state"] == "clear"
    assert res["should_shed"] is False
    assert res["recommended_scale_factor"] == 1.0


def test_retry_after_delta_and_http_date_parity() -> None:
    assert parse_retry_after_window("12.5") == parse_retry_after("12.5")
    assert parse_retry_after_window("-3") == parse_retry_after("-3") == 0.0
    assert parse_retry_after_window("nan") is None
    assert parse_retry_after_window("not-a-date") is None

    res = compute_backoff_window(
        consecutive_failures=4,
        base_delay_seconds=1.0,
        max_delay_seconds=60.0,
        retry_after="9.5",
        http_429=True,
        force_python=True,
    )
    assert res["retry_after_used"] is True
    assert res["delay_seconds"] == 9.5
    assert res["pressure_state"] == "rate_limited"
    assert res["should_shed"] is True
    assert res["recommended_scale_factor"] == 0.25


def test_exponential_backoff_and_pressure_scaling() -> None:
    r_429 = compute_backoff_window(
        consecutive_failures=3,
        base_delay_seconds=1.0,
        max_delay_seconds=60.0,
        http_429=True,
        force_python=True,
    )
    assert r_429["delay_seconds"] == 4.0
    assert r_429["retry_after_used"] is False
    assert r_429["should_shed"] is True

    r_ram = compute_backoff_window(
        consecutive_failures=0,
        base_delay_seconds=2.0,
        max_delay_seconds=60.0,
        ram_pressure=0.92,
        cpu_pressure=0.3,
        latency_ratio=1.0,
        http_429=False,
        force_python=True,
    )
    assert r_ram["pressure_multiplier"] == 4.0
    assert r_ram["pressure_state"] == "backpressure"
    assert r_ram["should_shed"] is True
    assert r_ram["recommended_scale_factor"] == 0.25


def test_env_disable_and_missing_binary_fallback(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FRACTALPUS_BACKOFF_WINDOW_S0_DISABLE", "1")
    res_disabled = compute_backoff_window(http_429=True)
    assert res_disabled["backend"] == "python_fallback"
    assert res_disabled["fallback_reason"] == "disabled_by_env"

    monkeypatch.delenv("FRACTALPUS_BACKOFF_WINDOW_S0_DISABLE", raising=False)
    missing = tmp_path / "does_not_exist_backoff_window_s0"
    assert resolve_backoff_window_s0_binary(binary_path=missing) is None
    res_missing = compute_backoff_window(binary_path=missing, http_429=True)
    assert res_missing["backend"] == "python_fallback"
    assert res_missing["fallback_reason"] == "native_binary_not_found"


def test_http_date_retry_after_and_invalid_binary_fallback(tmp_path: Path) -> None:
    res_date = compute_backoff_window(
        retry_after="Thu, 01 Jan 1970 00:00:10 GMT",
        now_wall=0.0,
        http_429=True,
    )
    assert res_date["ok"] is True
    assert res_date["backend"] == "python_fallback"
    assert res_date["fallback_reason"] == "http_date_retry_after"
    assert res_date["retry_after_used"] is True
    assert res_date["delay_seconds"] == 10.0

    # A non-executable file must fail closed to python_fallback with a reason.
    bad_bin = tmp_path / "not_a_binary.bin"
    bad_bin.write_bytes(b"not-an-exe")
    res_bad = compute_backoff_window(
        binary_path=bad_bin,
        consecutive_failures=2,
        base_delay_seconds=1.0,
        max_delay_seconds=60.0,
        http_429=True,
    )
    assert res_bad["ok"] is True
    assert res_bad["used_native"] is False
    assert res_bad["backend"] == "python_fallback"
    assert isinstance(res_bad["fallback_reason"], str)
    assert res_bad["delay_seconds"] == 2.0

    encoded = json.dumps(res_bad)
    assert "backoff_window_s0" in encoded
