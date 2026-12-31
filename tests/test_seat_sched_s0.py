"""Behavioral & parity tests for Pure-Blood S0 ``seat_sched_s0`` and its Python bridge."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fractalpus.desktop_pool import native_seat_sched_bridge as bridge


def test_self_test_python_fallback() -> None:
    result = bridge.self_test(force_python=True)
    assert result["ok"] is True
    assert result["backend"] == "python_fallback"
    assert result["engine"] == "seat_sched_s0"
    assert result["version"] == bridge.ENGINE_VERSION


def test_desktop_1_and_default_profile_forbidden() -> None:
    d1 = bridge.score_and_admit_seat(
        requested_desktop_index=1,
        requested_seats=4,
        force_python=True,
    )
    assert d1["ok"] is False
    assert d1["admitted"] is False
    assert d1["reason"] == "desktop_1_forbidden"
    assert d1["desktop_1_protected"] is True

    hdesk = bridge.score_and_admit_seat(
        hdesk_forbidden=True,
        requested_seats=4,
        force_python=True,
    )
    assert hdesk["ok"] is False
    assert hdesk["reason"] == "desktop_1_forbidden"

    prof = bridge.score_and_admit_seat(
        default_profile_forbidden=True,
        requested_seats=4,
        force_python=True,
    )
    assert prof["ok"] is False
    assert prof["reason"] == "default_chrome_profile_forbidden"


def test_healthy_admission_and_fairness_priority() -> None:
    low_wait = bridge.score_and_admit_seat(
        active_seats=2,
        requested_seats=8,
        wait_age_seconds=2.0,
        ram_used_pct=40.0,
        cpu_used_pct=30.0,
        force_python=True,
    )
    high_wait = bridge.score_and_admit_seat(
        active_seats=2,
        requested_seats=8,
        wait_age_seconds=15.0,
        ram_used_pct=40.0,
        cpu_used_pct=30.0,
        force_python=True,
    )
    assert low_wait["ok"] is True
    assert low_wait["admitted"] is True
    assert low_wait["decision"] == "admit"
    assert low_wait["allocated_desktop_index"] == 4
    assert high_wait["priority_score"] > low_wait["priority_score"]


def test_pressure_throttle_and_rate_limit_backoff() -> None:
    throttled = bridge.score_and_admit_seat(
        active_seats=1,
        requested_seats=10,
        ram_used_pct=90.0,
        cpu_used_pct=20.0,
        force_python=True,
    )
    assert throttled["ok"] is True
    assert throttled["decision"] == "throttle"
    assert throttled["reason"] == "ram_pressure"
    assert throttled["admitted_seats"] == 5
    assert throttled["admitted"] is True

    critical = bridge.score_and_admit_seat(
        active_seats=0,
        requested_seats=10,
        ram_used_pct=96.0,
        cpu_used_pct=96.0,
        force_python=True,
    )
    assert critical["ok"] is True
    assert critical["decision"] == "backoff"
    assert critical["reason"] == "ram_and_cpu_pressure"
    assert critical["admitted"] is False
    assert critical["admitted_seats"] == 0

    backoff = bridge.score_and_admit_seat(
        active_seats=0,
        requested_seats=4,
        retry_after_ms=1500,
        rate_limited=True,
        force_python=True,
    )
    assert backoff["ok"] is True
    assert backoff["decision"] == "backoff"
    assert backoff["reason"] == "rate_limited_429"
    assert backoff["admitted"] is False
    assert backoff["recommended_delay_ms"] == 1500


def test_cli_evaluate_and_env_override_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does_not_exist_seat_sched_s0"
    monkeypatch.setenv("FRACTALPUS_SEAT_SCHED_S0_BIN", str(missing))
    assert bridge.find_seat_sched_binary() is None

    monkeypatch.setattr(
        sys,
        "stdin",
        __import__("io").StringIO(
            json.dumps({"requested_seats": 6, "active_seats": 0, "ram_used_pct": 25.0})
        ),
    )
    rc = bridge.main(["evaluate"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["decision"] == "admit"
    assert out["allocated_desktop_index"] == 2


def test_seat_pool_scheduler_live_entrypoint_delegation() -> None:
    from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler

    scheduler = SeatPoolScheduler()
    admitted = scheduler.score_seat_admission(
        requested_seats=4,
        wait_age_seconds=5.0,
        ram_used_pct=30.0,
        cpu_used_pct=20.0,
    )
    assert admitted["ok"] is True
    assert admitted["admitted"] is True
    assert admitted["engine"] == "seat_sched_s0"
    assert admitted["allocated_desktop_index"] == 2

    blocked = scheduler.score_seat_admission(requested_desktop_index=1)
    assert blocked["ok"] is False
    assert blocked["reason"] == "desktop_1_forbidden"

