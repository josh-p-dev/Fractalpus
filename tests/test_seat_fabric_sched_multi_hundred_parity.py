"""Behavioral parity tests for 100+ seat scaling in seat_sched_s0 and seat_fabric_s0.

Covers:
- 100+ concurrent seat admission with zero invented caps
- Starvation-free wait-age priority ordering
- Dynamic RAM/CPU pressure throttling and critical backoff
- HTTP 429 / Retry-After backoff
- Desktop-1 / default Chrome profile protection
- Exact parity between native Blood S0 (when binary is present) and Python fallback
"""

from __future__ import annotations

import pytest

from fractalpus.desktop_pool.native_seat_sched_bridge import (
    find_seat_sched_binary,
    score_and_admit_seat,
    score_and_admit_seat_python,
)


@pytest.mark.parametrize("seat_count", [100, 128, 256])
def test_multi_hundred_seat_admission_zero_cap(seat_count: int) -> None:
    resp = score_and_admit_seat_python(
        requested_desktop_index=0,
        active_seats=seat_count,
        requested_seats=seat_count + 16,
        wait_age_seconds=4.0,
        ram_used_pct=45.0,
        cpu_used_pct=35.0,
    )
    assert resp["ok"] is True
    assert resp["decision"] == "admit"
    assert resp["reason"] == "healthy"
    assert resp["admitted"] is True
    assert resp["admitted_seats"] == seat_count + 16
    assert resp["allocated_desktop_index"] == seat_count + 2
    assert resp["desktop_1_protected"] is True
    assert resp["recommended_delay_ms"] == 0


def test_starvation_free_wait_age_priority_ordering() -> None:
    older = score_and_admit_seat_python(active_seats=120, requested_seats=128, wait_age_seconds=30.5)
    newer = score_and_admit_seat_python(active_seats=120, requested_seats=128, wait_age_seconds=1.25)
    assert older["priority_score"] > newer["priority_score"]
    assert older["priority_score"] == pytest.approx(30500.0)
    assert newer["priority_score"] == pytest.approx(1250.0)


def test_dynamic_ram_and_cpu_backpressure_throttling() -> None:
    ram_hot = score_and_admit_seat_python(
        active_seats=40,
        requested_seats=120,
        ram_used_pct=90.0,
        cpu_used_pct=30.0,
        ram_throttle_pct=85.0,
        cpu_throttle_pct=85.0,
        throttle_delay_ms=250,
    )
    assert ram_hot["ok"] is True
    assert ram_hot["decision"] == "throttle"
    assert ram_hot["reason"] == "ram_pressure"
    assert ram_hot["admitted_seats"] == 60
    assert ram_hot["admitted"] is True
    assert ram_hot["recommended_delay_ms"] == 250

    both_hot = score_and_admit_seat_python(
        active_seats=80,
        requested_seats=120,
        ram_used_pct=88.0,
        cpu_used_pct=89.0,
    )
    assert both_hot["decision"] == "throttle"
    assert both_hot["reason"] == "ram_and_cpu_pressure"
    assert both_hot["admitted_seats"] == 60
    assert both_hot["admitted"] is False

    critical = score_and_admit_seat_python(
        active_seats=100,
        requested_seats=120,
        ram_used_pct=96.0,
        cpu_used_pct=50.0,
    )
    assert critical["decision"] == "backoff"
    assert critical["reason"] == "ram_pressure"
    assert critical["admitted_seats"] == 0
    assert critical["admitted"] is False


def test_rate_limited_429_and_retry_after_backoff() -> None:
    resp = score_and_admit_seat_python(
        active_seats=110,
        requested_seats=128,
        retry_after_ms=1750,
        rate_limited=True,
    )
    assert resp["ok"] is True
    assert resp["decision"] == "backoff"
    assert resp["reason"] == "rate_limited_429"
    assert resp["admitted"] is False
    assert resp["admitted_seats"] == 0
    assert resp["recommended_delay_ms"] == 1750


def test_desktop_1_and_default_profile_protection() -> None:
    d1 = score_and_admit_seat_python(requested_desktop_index=1, active_seats=0, requested_seats=128)
    assert d1["ok"] is False
    assert d1["decision"] == "reject"
    assert d1["reason"] == "desktop_1_forbidden"
    assert d1["desktop_1_protected"] is True

    prof = score_and_admit_seat_python(
        requested_desktop_index=2,
        default_profile_forbidden=True,
        active_seats=0,
        requested_seats=128,
    )
    assert prof["ok"] is False
    assert prof["decision"] == "reject"
    assert prof["reason"] == "default_chrome_profile_forbidden"


def test_native_vs_python_parity_when_binary_available() -> None:
    if find_seat_sched_binary() is None:
        pytest.skip("seat_sched_s0 native binary not built in this environment")
    cases = [
        {"active_seats": 128, "requested_seats": 150, "wait_age_seconds": 12.0, "ram_used_pct": 40.0, "cpu_used_pct": 30.0},
        {"active_seats": 40, "requested_seats": 120, "wait_age_seconds": 20.0, "ram_used_pct": 90.0, "cpu_used_pct": 40.0},
        {"active_seats": 100, "requested_seats": 120, "wait_age_seconds": 5.0, "ram_used_pct": 50.0, "cpu_used_pct": 96.0},
        {"active_seats": 10, "requested_seats": 50, "retry_after_ms": 1200, "rate_limited": True},
        {"requested_desktop_index": 1, "active_seats": 0, "requested_seats": 10},
    ]
    comparable_keys = (
        "ok",
        "decision",
        "reason",
        "admitted",
        "desktop_1_protected",
        "allocated_desktop_index",
        "admitted_seats",
        "recommended_delay_ms",
        "priority_score",
    )
    for kwargs in cases:
        py_res = score_and_admit_seat_python(**kwargs)
        native_res = score_and_admit_seat(**kwargs)
        for key in comparable_keys:
            assert native_res[key] == py_res[key], f"mismatch on {key} for {kwargs}"
