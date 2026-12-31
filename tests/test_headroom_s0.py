"""Behavioral and CLI parity tests for Pure-Blood S0 headroom_s0 bridge."""

from __future__ import annotations

import json
import math
import subprocess
import sys

from fractalpus.hardware.native_headroom_bridge import (
    evaluate_headroom,
    evaluate_headroom_json,
    health_check,
)


def test_healthy_headroom_allows() -> None:
    receipt = evaluate_headroom(
        {
            "ram_used_pct": 42.0,
            "cpu_used_pct": 31.0,
            "latency_ms": 120.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert receipt["ok"] is True
    assert receipt["decision"] == "allow"
    assert receipt["reason"] == "healthy_headroom"
    assert receipt["recommended_delay_ms"] == 0
    assert receipt["pressure"]["max_pressure"] == 0.42


def test_ram_pressure_throttle_and_defer() -> None:
    throttled = evaluate_headroom(
        {
            "ram_used_pct": 85.0,
            "cpu_used_pct": 25.0,
            "latency_ms": 100.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert throttled["ok"] is True
    assert throttled["decision"] == "throttle"
    assert throttled["reason"] == "ram_elevated_pressure"
    assert throttled["recommended_delay_ms"] == 500

    deferred = evaluate_headroom(
        {
            "ram_used_pct": 94.0,
            "cpu_used_pct": 25.0,
            "latency_ms": 100.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert deferred["ok"] is True
    assert deferred["decision"] == "defer"
    assert deferred["reason"] == "ram_critical_pressure"
    assert deferred["recommended_delay_ms"] == 2000


def test_cpu_saturation_throttle_and_defer() -> None:
    throttled = evaluate_headroom(
        {
            "ram_used_pct": 40.0,
            "cpu_used_pct": 88.0,
            "latency_ms": 50.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert throttled["ok"] is True
    assert throttled["decision"] == "throttle"
    assert throttled["reason"] == "cpu_elevated_pressure"

    deferred = evaluate_headroom(
        {
            "ram_used_pct": 40.0,
            "cpu_used_pct": 97.5,
            "latency_ms": 50.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert deferred["ok"] is True
    assert deferred["decision"] == "defer"
    assert deferred["reason"] == "cpu_saturated"


def test_rate_limit_429_and_retry_after_backoff() -> None:
    receipt = evaluate_headroom(
        {
            "ram_used_pct": 20.0,
            "cpu_used_pct": 10.0,
            "latency_ms": 40.0,
            "rate_limit_429": True,
            "retry_after_s": 3.5,
        },
        prefer_native=False,
    )
    assert receipt["ok"] is True
    assert receipt["decision"] == "defer"
    assert receipt["reason"] == "rate_limit_429_backoff"
    assert receipt["recommended_delay_ms"] == 3500
    assert receipt["pressure"]["rate_limit_pressure"] == 1.0


def test_invalid_nan_negative_and_malformed_json_fail_closed() -> None:
    nan_receipt = evaluate_headroom(
        {
            "ram_used_pct": math.nan,
            "cpu_used_pct": 20.0,
            "latency_ms": 50.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert nan_receipt["ok"] is False
    assert nan_receipt["decision"] == "defer"
    assert nan_receipt["error"] == "non_finite_numeric_field"

    neg_receipt = evaluate_headroom(
        {
            "ram_used_pct": -5.0,
            "cpu_used_pct": 20.0,
            "latency_ms": 50.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        },
        prefer_native=False,
    )
    assert neg_receipt["ok"] is False
    assert neg_receipt["error"] == "invalid_ram_used_pct"

    malformed = evaluate_headroom_json("{not valid json", prefer_native=False)
    assert malformed["ok"] is False
    assert malformed["decision"] == "defer"
    assert malformed["error"] == "malformed_json"


def test_health_check_contract() -> None:
    receipt = health_check(prefer_native=False)
    assert receipt["ok"] is True
    assert receipt["package"] == "headroom_s0"
    assert receipt["unsafe_used"] is False
    assert receipt["crypto_std_used"] is False


def test_cli_live_entrypoint() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.hardware.native_headroom_bridge", "--health"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    health = json.loads(proc.stdout.strip())
    assert health["ok"] is True
    assert health["package"] == "headroom_s0"

    payload = json.dumps(
        {
            "ram_used_pct": 55.0,
            "cpu_used_pct": 40.0,
            "latency_ms": 150.0,
            "rate_limit_429": False,
            "retry_after_s": 0.0,
        }
    )
    eval_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.hardware.native_headroom_bridge", "eval", payload],
        capture_output=True,
        text=True,
        check=False,
    )
    assert eval_proc.returncode == 0
    decision = json.loads(eval_proc.stdout.strip())
    assert decision["ok"] is True
    assert decision["decision"] == "allow"


def test_broker_check_headroom_gate_live_caller() -> None:
    from fractalpus.hardware.cross_repo_headroom_broker import check_headroom_gate

    receipt = check_headroom_gate(
        ram_used_pct=45.0,
        cpu_used_pct=20.0,
        latency_ms=80.0,
        prefer_native=False,
    )
    assert receipt["ok"] is True
    assert receipt["decision"] == "allow"
