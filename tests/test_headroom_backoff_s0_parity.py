"""Behavioral parity, boundary, and latency tests for headroom_s0 & backoff_window_s0."""

from __future__ import annotations

import math
import time
from typing import Any

import pytest

from fractalpus.hardware.native_headroom_bridge import (
    evaluate_headroom,
    evaluate_headroom_json,
    evaluate_headroom_python,
    health_check,
)
from fractalpus.scale_ops.native_backoff_bridge import (
    compute_backoff_window,
    parse_retry_after_window,
)

_FORBIDDEN_CAP_KEYS = frozenset({"hard_cap", "max_workers", "max_tabs", "concurrency_cap"})


def _assert_no_invented_caps(receipt: dict[str, Any]) -> None:
    lower_keys = {k.lower() for k in receipt}
    assert not (lower_keys & _FORBIDDEN_CAP_KEYS), f"unexpected cap keys: {lower_keys & _FORBIDDEN_CAP_KEYS}"


@pytest.mark.parametrize(
    ("signals", "expected_decision", "expected_reason", "expected_delay_ms"),
    [
        (
            {"ram_used_pct": 40.0, "cpu_used_pct": 30.0, "latency_ms": 100.0, "rate_limit_429": False, "retry_after_s": 0.0},
            "allow",
            "healthy_headroom",
            0,
        ),
        (
            {"ram_used_pct": 80.0, "cpu_used_pct": 20.0, "latency_ms": 50.0, "rate_limit_429": False, "retry_after_s": 0.0},
            "throttle",
            "ram_elevated_pressure",
            500,
        ),
        (
            {"ram_used_pct": 40.0, "cpu_used_pct": 80.0, "latency_ms": 50.0, "rate_limit_429": False, "retry_after_s": 0.0},
            "throttle",
            "cpu_elevated_pressure",
            400,
        ),
        (
            {"ram_used_pct": 30.0, "cpu_used_pct": 30.0, "latency_ms": 2000.0, "rate_limit_429": False, "retry_after_s": 0.0},
            "throttle",
            "latency_elevated",
            300,
        ),
        (
            {"ram_used_pct": 92.0, "cpu_used_pct": 20.0, "latency_ms": 50.0, "rate_limit_429": False, "retry_after_s": 0.0},
            "defer",
            "ram_critical_pressure",
            2000,
        ),
        (
            {"ram_used_pct": 50.0, "cpu_used_pct": 95.0, "latency_ms": 50.0, "rate_limit_429": False, "retry_after_s": 0.0},
            "defer",
            "cpu_saturated",
            1500,
        ),
        (
            {"ram_used_pct": 10.0, "cpu_used_pct": 10.0, "latency_ms": 20.0, "rate_limit_429": True, "retry_after_s": 0.0},
            "defer",
            "rate_limit_429_backoff",
            1000,
        ),
        (
            {"ram_used_pct": 10.0, "cpu_used_pct": 10.0, "latency_ms": 20.0, "rate_limit_429": True, "retry_after_s": 3.5},
            "defer",
            "rate_limit_429_backoff",
            3500,
        ),
    ],
)
def test_headroom_threshold_decisions_and_no_caps(
    signals: dict[str, Any],
    expected_decision: str,
    expected_reason: str,
    expected_delay_ms: int,
) -> None:
    receipt = evaluate_headroom_python(signals)
    assert receipt["ok"] is True
    assert receipt["decision"] == expected_decision
    assert receipt["reason"] == expected_reason
    assert receipt["recommended_delay_ms"] == expected_delay_ms
    _assert_no_invented_caps(receipt)


@pytest.mark.parametrize(
    ("bad_signals", "expected_error"),
    [
        ({"ram_used_pct": -1.0, "cpu_used_pct": 10.0, "latency_ms": 10.0, "retry_after_s": 0.0}, "invalid_ram_used_pct"),
        ({"ram_used_pct": 10.0, "cpu_used_pct": 101.0, "latency_ms": 10.0, "retry_after_s": 0.0}, "invalid_cpu_used_pct"),
        ({"ram_used_pct": 10.0, "cpu_used_pct": 10.0, "latency_ms": -5.0, "retry_after_s": 0.0}, "invalid_latency_ms"),
        ({"ram_used_pct": 10.0, "cpu_used_pct": 10.0, "latency_ms": 10.0, "retry_after_s": -1.0}, "invalid_retry_after_s"),
        ({"ram_used_pct": math.nan, "cpu_used_pct": 10.0, "latency_ms": 10.0, "retry_after_s": 0.0}, "non_finite_numeric_field"),
        ({"ram_used_pct": 10.0, "cpu_used_pct": 10.0, "latency_ms": 10.0, "retry_after_s": 0.0, "rate_limit_429": "yes"}, "invalid_rate_limit_429"),
    ],
)
def test_headroom_invalid_signals_fail_closed(bad_signals: dict[str, Any], expected_error: str) -> None:
    receipt = evaluate_headroom_python(bad_signals)
    assert receipt["ok"] is False
    assert receipt["decision"] == "defer"
    assert receipt["error"] == expected_error


def test_headroom_malformed_json_and_health() -> None:
    bad = evaluate_headroom_json("{not-json", prefer_native=False)
    assert bad["ok"] is False
    assert bad["error"] == "malformed_json"

    health = health_check(prefer_native=False)
    assert health["ok"] is True
    assert health["package"] == "headroom_s0"


def test_headroom_native_python_parity_if_built() -> None:
    sample = {"ram_used_pct": 85.0, "cpu_used_pct": 40.0, "latency_ms": 150.0, "rate_limit_429": False, "retry_after_s": 0.0}
    py_res = evaluate_headroom(sample, prefer_native=False)
    auto_res = evaluate_headroom(sample, prefer_native=True)
    assert auto_res["ok"] == py_res["ok"]
    assert auto_res["decision"] == py_res["decision"]
    assert auto_res["reason"] == py_res["reason"]
    assert auto_res["recommended_delay_ms"] == py_res["recommended_delay_ms"]


def test_backoff_window_states_retry_after_and_caps() -> None:
    clear = compute_backoff_window(force_python=True)
    assert clear["ok"] is True
    assert clear["pressure_state"] == "clear"
    assert clear["should_shed"] is False
    assert clear["recommended_scale_factor"] == 1.0
    assert clear["delay_seconds"] == 0.0
    _assert_no_invented_caps(clear)

    elev = compute_backoff_window(ram_pressure=0.55, cpu_pressure=0.2, force_python=True)
    assert elev["pressure_state"] == "elevated"
    assert elev["pressure_multiplier"] == 1.5
    assert elev["recommended_scale_factor"] == 0.75

    bp = compute_backoff_window(ram_pressure=0.85, cpu_pressure=0.1, force_python=True)
    assert bp["pressure_state"] == "backpressure"
    assert bp["pressure_multiplier"] == 2.0
    assert bp["recommended_scale_factor"] == 0.5
    assert bp["should_shed"] is False

    rl = compute_backoff_window(
        consecutive_failures=3,
        retry_after="12.5",
        http_429=True,
        force_python=True,
    )
    assert rl["pressure_state"] == "rate_limited"
    assert rl["retry_after_used"] is True
    assert rl["delay_seconds"] == 12.5
    assert rl["should_shed"] is True
    assert rl["recommended_scale_factor"] == 0.25

    clamped = compute_backoff_window(
        consecutive_failures=10,
        base_delay_seconds=2.0,
        max_delay_seconds=15.0,
        latency_ratio=5.0,
        http_429=True,
        force_python=True,
    )
    assert clamped["delay_seconds"] == 15.0
    assert clamped["pressure_multiplier"] == 4.0
    assert clamped["recommended_scale_factor"] == 0.25

    assert parse_retry_after_window("-5") == 0.0
    assert parse_retry_after_window("not-a-number") is None


def test_headroom_and_backoff_latency_budget() -> None:
    sig = {"ram_used_pct": 55.0, "cpu_used_pct": 45.0, "latency_ms": 200.0, "rate_limit_429": False, "retry_after_s": 0.0}
    t0 = time.perf_counter()
    for _ in range(200):
        res_h = evaluate_headroom_python(sig)
        res_b = compute_backoff_window(ram_pressure=0.55, cpu_pressure=0.45, force_python=True)
        assert res_h["ok"] is True
        assert res_b["ok"] is True
    elapsed_s = time.perf_counter() - t0
    assert elapsed_s < 2.0, f"200 parity evaluations took {elapsed_s:.3f}s"
