"""Behavioral tests for hardware-pressure seat memory & watermark governor."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.desktop_pool.seat_admission_telemetry import SeatAdmissionTelemetry
from fractalpus.desktop_pool.seat_memory_governor import (
    SeatGovernorDecision,
    SeatMemoryGovernor,
    SeatMemorySample,
    read_host_memory_pressure,
    select_reclaim_candidates,
)


def _sample(
    seat_id: str,
    rss_bytes: int,
    idle_seconds: float,
    *,
    active: bool = False,
    desktop_index: int = 2,
) -> SeatMemorySample:
    return SeatMemorySample(
        seat_id=seat_id,
        rss_bytes=rss_bytes,
        idle_seconds=idle_seconds,
        active=active,
        desktop_index=desktop_index,
    )


@pytest.mark.parametrize("requested_seats", [1000, 10000])
def test_unbounded_admission_when_healthy(requested_seats: int) -> None:
    gov = SeatMemoryGovernor()
    decision = gov.evaluate_admission(
        requested_seats,
        ram_used_pct=35.0,
        cpu_used_pct=20.0,
        latency_ms=15.0,
    )
    assert isinstance(decision, SeatGovernorDecision)
    assert decision.watermark_level == "healthy"
    assert decision.decision == "admit"
    assert decision.admitted_seats == requested_seats
    assert decision.recommended_delay_ms == 0
    assert decision.reclaim_seat_ids == ()
    assert decision.reclaimable_bytes == 0
    assert decision.has_invented_cap is False


def test_watermark_transitions_and_monotonic_delays() -> None:
    gov = SeatMemoryGovernor()
    seats = [
        _sample("idle-old", 500_000, 120.0, active=False),
        _sample("idle-new", 300_000, 45.0, active=False),
        _sample("busy", 900_000, 300.0, active=True),
    ]

    healthy = gov.evaluate_admission(8, ram_used_pct=40.0, seats=seats)
    elevated = gov.evaluate_admission(8, ram_used_pct=75.0, seats=seats)
    high = gov.evaluate_admission(8, ram_used_pct=88.0, seats=seats)
    critical = gov.evaluate_admission(8, ram_used_pct=96.0, seats=seats)
    limited = gov.evaluate_admission(
        8, ram_used_pct=20.0, rate_limited=True, retry_after_ms=1500, seats=seats
    )

    assert healthy.watermark_level == "healthy"
    assert elevated.watermark_level == "elevated"
    assert high.watermark_level == "high"
    assert critical.watermark_level == "critical"
    assert limited.watermark_level == "rate_limited"

    assert healthy.decision == "admit"
    assert elevated.decision == "throttle"
    assert high.decision == "throttle"
    assert critical.decision == "backoff"
    assert limited.decision == "backoff"

    assert (
        healthy.recommended_delay_ms
        <= elevated.recommended_delay_ms
        <= high.recommended_delay_ms
        <= critical.recommended_delay_ms
    )
    assert limited.recommended_delay_ms == 1500
    assert critical.admitted_seats == 0
    assert limited.admitted_seats == 0
    assert "busy" not in critical.reclaim_seat_ids
    assert set(critical.reclaim_seat_ids) == {"idle-old", "idle-new"}


def test_reclaim_ordering_active_exclusion_and_target_bytes() -> None:
    seats = [
        _sample("active-huge", 9_000_000, 999.0, active=True),
        _sample("too-fresh", 8_000_000, 10.0, active=False),
        _sample("b-seat", 400_000, 100.0, active=False),
        _sample("a-seat", 400_000, 100.0, active=False),
        _sample("bigger-tie", 700_000, 100.0, active=False),
        _sample("oldest", 100_000, 200.0, active=False),
    ]

    all_idle = select_reclaim_candidates(seats, reclaim_target_bytes=0, min_idle_seconds=30.0)
    assert all_idle == ("oldest", "bigger-tie", "a-seat", "b-seat")

    targeted = select_reclaim_candidates(
        seats, reclaim_target_bytes=750_000, min_idle_seconds=30.0
    )
    assert targeted == ("oldest", "bigger-tie")


@pytest.mark.parametrize(
    "bad_sample_kwargs",
    [
        {"seat_id": "", "rss_bytes": 10, "idle_seconds": 5.0, "active": False},
        {"seat_id": "   ", "rss_bytes": 10, "idle_seconds": 5.0, "active": False},
        {"seat_id": "s1", "rss_bytes": -1, "idle_seconds": 5.0, "active": False},
        {"seat_id": "s1", "rss_bytes": True, "idle_seconds": 5.0, "active": False},
        {"seat_id": "s1", "rss_bytes": 10, "idle_seconds": -0.1, "active": False},
        {"seat_id": "s1", "rss_bytes": 10, "idle_seconds": math.nan, "active": False},
        {"seat_id": "s1", "rss_bytes": 10, "idle_seconds": math.inf, "active": False},
        {"seat_id": "s1", "rss_bytes": 10, "idle_seconds": 5.0, "active": 1},
    ],
)
def test_fail_closed_sample_validation(bad_sample_kwargs: dict[str, Any]) -> None:
    with pytest.raises((ValueError, TypeError)):
        SeatMemorySample(**bad_sample_kwargs)


@pytest.mark.parametrize(
    ("elevated", "high", "critical"),
    [
        (0.0, 85.0, 95.0),
        (90.0, 85.0, 95.0),
        (70.0, 98.0, 95.0),
        (70.0, 85.0, 101.0),
    ],
)
def test_fail_closed_watermark_order(
    elevated: float, high: float, critical: float
) -> None:
    with pytest.raises(ValueError):
        SeatMemoryGovernor(elevated=elevated, high=high, critical=critical)


def test_atomic_state_path_persistence_roundtrip(tmp_path: Path) -> None:
    state_file = tmp_path / "gov" / "state.json"
    gov = SeatMemoryGovernor(state_path=state_file)
    decision = gov.evaluate_admission(
        4,
        ram_used_pct=88.0,
        seats=[_sample("idle-1", 250_000, 90.0, active=False)],
    )

    assert state_file.is_file()
    leftovers = list(state_file.parent.glob("*.tmp"))
    assert leftovers == []
    loaded = json.loads(state_file.read_text(encoding="utf-8"))
    assert loaded == decision.to_dict()
    assert loaded["watermark_level"] == "high"
    assert loaded["has_invented_cap"] is False


def test_read_host_memory_pressure_schema_and_bounds() -> None:
    pressure = read_host_memory_pressure()
    assert {
        "ram_used_pct",
        "total_bytes",
        "available_bytes",
        "source",
    }.issubset(pressure.keys())
    assert 0.0 <= pressure["ram_used_pct"] <= 100.0
    assert pressure["total_bytes"] >= 0
    assert pressure["available_bytes"] >= 0
    assert isinstance(pressure["source"], str) and pressure["source"]


def test_telemetry_integration_record_governed_admission() -> None:
    gov = SeatMemoryGovernor()
    telemetry = SeatAdmissionTelemetry(governor=gov)
    seats = [
        _sample("idle-a", 400_000, 100.0, active=False),
        _sample("active-b", 600_000, 200.0, active=True),
    ]

    r_ok, d_ok = telemetry.record_governed_admission(
        requested_seats=10, ram_used_pct=30.0, seats=seats
    )
    assert r_ok.admitted is True
    assert d_ok.watermark_level == "healthy"

    r_crit, d_crit = telemetry.record_governed_admission(
        requested_seats=10, ram_used_pct=96.0, seats=seats
    )
    assert r_crit.admitted is False
    assert r_crit.decision == "backoff"
    assert d_crit.watermark_level == "critical"
    assert d_crit.reclaim_seat_ids == ("idle-a",)

    snap = telemetry.snapshot()
    assert snap["total_evaluations"] == 2
    assert snap["watermark_alerts"] == 1
    assert snap["reclaim_candidates_total"] == 1
    assert snap["has_invented_cap"] is False
