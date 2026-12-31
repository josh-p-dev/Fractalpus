"""Behavioral and parity tests for seat_pressure_s0 and its Python bridge."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fractalpus.desktop_pool.native_seat_pressure_bridge import (
    ENGINE_NAME,
    ENGINE_VERSION,
    evaluate_seat_pressure,
    evaluate_seat_pressure_python,
    find_seat_pressure_binary,
    main,
    self_test,
)


def test_healthy_pressure_admits_all_requested_seats() -> None:
    res = evaluate_seat_pressure_python(
        requested_seats=12,
        ram_used_pct=42.5,
        cpu_used_pct=31.0,
    )
    assert res["ok"] is True
    assert res["engine"] == ENGINE_NAME
    assert res["decision"] == "admit"
    assert res["reason"] == "healthy"
    assert res["admitted_seats"] == 12
    assert res["recommended_delay_ms"] == 0


def test_zero_invented_cap_at_high_requested_counts() -> None:
    res = evaluate_seat_pressure_python(
        requested_seats=10_000,
        ram_used_pct=20.0,
        cpu_used_pct=15.0,
    )
    assert res["decision"] == "admit"
    assert res["admitted_seats"] == 10_000


def test_high_ram_or_cpu_throttles() -> None:
    ram_res = evaluate_seat_pressure_python(
        requested_seats=10,
        ram_used_pct=88.0,
        cpu_used_pct=30.0,
    )
    assert ram_res["decision"] == "throttle"
    assert ram_res["reason"] == "ram_pressure"
    assert ram_res["admitted_seats"] == 5
    assert ram_res["recommended_delay_ms"] > 0

    cpu_res = evaluate_seat_pressure_python(
        requested_seats=10,
        ram_used_pct=40.0,
        cpu_used_pct=90.0,
    )
    assert cpu_res["decision"] == "throttle"
    assert cpu_res["reason"] == "cpu_pressure"
    assert cpu_res["admitted_seats"] == 5

    crit_res = evaluate_seat_pressure_python(
        requested_seats=10,
        ram_used_pct=96.0,
        cpu_used_pct=96.0,
    )
    assert crit_res["decision"] == "throttle"
    assert crit_res["reason"] == "ram_and_cpu_pressure"
    assert crit_res["admitted_seats"] == 0


def test_active_429_retry_after_backs_off() -> None:
    res = evaluate_seat_pressure_python(
        requested_seats=8,
        ram_used_pct=25.0,
        cpu_used_pct=20.0,
        retry_after_ms=1500,
        rate_limited=True,
    )
    assert res["decision"] == "backoff"
    assert res["reason"] == "rate_limited_429"
    assert res["admitted_seats"] == 0
    assert res["recommended_delay_ms"] == 1500


def test_cli_live_entrypoint(capsys: pytest.CaptureFixture[str]) -> None:
    rc_ver = main(["--version"])
    assert rc_ver == 0
    assert f"{ENGINE_NAME} {ENGINE_VERSION}" in capsys.readouterr().out

    rc_st = main(["self-test"])
    assert rc_st == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["engine"] == ENGINE_NAME

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.desktop_pool.native_seat_pressure_bridge", "evaluate"],
        input=json.dumps({"requested_seats": 6, "ram_used_pct": 30.0, "cpu_used_pct": 20.0}),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["decision"] == "admit"
    assert out["admitted_seats"] == 6


def test_self_test_and_optional_native_parity() -> None:
    py_st = self_test(force_python=True)
    assert py_st["ok"] is True
    assert py_st["backend"] == "python_fallback"

    binary = find_seat_pressure_binary()
    if binary is None:
        pytest.skip("compiled seat_pressure_s0 binary not present")

    native = evaluate_seat_pressure(
        requested_seats=8,
        ram_used_pct=40.0,
        cpu_used_pct=35.0,
        binary_path=binary,
    )
    fallback = evaluate_seat_pressure(
        requested_seats=8,
        ram_used_pct=40.0,
        cpu_used_pct=35.0,
        force_python=True,
    )
    for key in ("ok", "engine", "decision", "reason", "requested_seats", "admitted_seats"):
        assert native[key] == fallback[key]


def test_desktop_pool_public_reexport() -> None:
    from fractalpus.desktop_pool import evaluate_seat_pressure as pool_eval

    res = pool_eval(requested_seats=4, ram_used_pct=10.0, cpu_used_pct=10.0, force_python=True)
    assert res["ok"] is True
    assert res["decision"] == "admit"
    assert res["admitted_seats"] == 4
