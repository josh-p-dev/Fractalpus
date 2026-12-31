"""Behavioral hardening tests for SeatPoolScheduler and DesktopPoolTelemetryGuard (WF-2 #6229)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.desktop_pool.pool_telemetry_guard import DesktopPoolTelemetryGuard
from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    MachineHeadroomSample,
    RetryAfterWindow,
)


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


def _make_broker(
    tmp_path: Path,
    clock: _FakeClock,
    *,
    cpu_pct: float = 20.0,
    ram_pct: float = 30.0,
) -> CrossProjectHeadroomBroker:
    def _sampler(windows: tuple[RetryAfterWindow, ...] | list[RetryAfterWindow]) -> MachineHeadroomSample:
        return MachineHeadroomSample(
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
            ram_available_mb=16384.0,
            ram_total_mb=32768.0,
            source="test-sampler",
            timestamp=clock(),
            active_429_windows=tuple(windows),
        )

    return CrossProjectHeadroomBroker(
        state_file=tmp_path / "headroom_state.json",
        headroom_sampler=_sampler,
        clock=clock,
    )


def _make_scheduler(
    tmp_path: Path,
    clock: _FakeClock | None = None,
    *,
    broker: CrossProjectHeadroomBroker | None = None,
    pid_alive_fn: Any = None,
) -> SeatPoolScheduler:
    clk = clock if clock is not None else _FakeClock()
    brk = broker if broker is not None else _make_broker(tmp_path, clk)
    return SeatPoolScheduler(
        headroom_broker=brk,
        profile_root=tmp_path / "profiles",
        workspace="wf2-test-pool",
        use_native_broker=False,
        clock=clk,
        pid_alive_fn=pid_alive_fn if pid_alive_fn is not None else (lambda _pid: True),
    )


# ---------------------------------------------------------------------------
# 1. SeatPoolScheduler fail-closed rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_wait_age",
    [float("nan"), float("inf"), float("-inf"), -1.0, True],
)
def test_acquire_seat_rejects_invalid_wait_age(tmp_path: Path, bad_wait_age: Any) -> None:
    scheduler = _make_scheduler(tmp_path)
    result = scheduler.acquire_seat("agent-a", wait_age_seconds=bad_wait_age)
    assert result.ok is False
    assert result.admitted is False
    assert result.action == "reject"
    assert result.reason == "invalid_wait_age"


@pytest.mark.parametrize("bad_pid", [0, -5, True, "123"])
def test_acquire_seat_rejects_invalid_owner_pid(tmp_path: Path, bad_pid: Any) -> None:
    scheduler = _make_scheduler(tmp_path)
    result = scheduler.acquire_seat("agent-a", owner_pid=bad_pid)
    assert result.ok is False
    assert result.admitted is False
    assert result.action == "reject"
    assert result.reason == "invalid_owner_pid"


@pytest.mark.parametrize(
    "bad_ttl",
    [0.0, -2.0, float("nan"), float("inf"), True],
)
def test_acquire_seat_rejects_invalid_lease_ttl(tmp_path: Path, bad_ttl: Any) -> None:
    scheduler = _make_scheduler(tmp_path)
    result = scheduler.acquire_seat("agent-a", lease_ttl_seconds=bad_ttl)
    assert result.ok is False
    assert result.admitted is False
    assert result.action == "reject"
    assert result.reason == "invalid_lease_ttl"


@pytest.mark.parametrize(
    "bad_wait_age",
    [float("nan"), float("inf"), float("-inf"), -0.5, True],
)
def test_register_waiter_rejects_invalid_wait_age(tmp_path: Path, bad_wait_age: Any) -> None:
    scheduler = _make_scheduler(tmp_path)
    with pytest.raises(ValueError):
        scheduler.register_waiter("agent-a", wait_age_seconds=bad_wait_age)


@pytest.mark.parametrize("bad_now", [float("nan"), float("inf"), True])
def test_reclaim_stale_leases_rejects_invalid_now(tmp_path: Path, bad_now: Any) -> None:
    scheduler = _make_scheduler(tmp_path)
    with pytest.raises(ValueError):
        scheduler.reclaim_stale_leases(now=bad_now)


# ---------------------------------------------------------------------------
# 2. SeatPoolScheduler fairness & deterministic tie-breaking
# ---------------------------------------------------------------------------


def test_next_fair_waiter_prefers_oldest_wait_and_fifo_tie_break(tmp_path: Path) -> None:
    clock = _FakeClock()
    scheduler = _make_scheduler(tmp_path, clock)

    scheduler.register_waiter("agent-c", wait_age_seconds=5.0)
    scheduler.register_waiter("agent-b", wait_age_seconds=20.0)
    scheduler.register_waiter("agent-a", wait_age_seconds=20.0)

    # Oldest wait age wins; equal 20.0s wait ages break ties by FIFO enqueue order (agent-b before agent-a).
    assert scheduler.next_fair_waiter() == "agent-b"


def test_acquire_seat_releases_waiter_and_tracks_fairness_metrics(tmp_path: Path) -> None:
    clock = _FakeClock()
    scheduler = _make_scheduler(tmp_path, clock)

    scheduler.register_waiter("agent-1", wait_age_seconds=12.5)
    scheduler.register_waiter("agent-2", wait_age_seconds=4.0)
    assert scheduler.next_fair_waiter() == "agent-1"

    result = scheduler.acquire_seat("agent-1")
    assert result.ok is True
    assert result.admitted is True
    assert result.lease is not None
    assert result.lease.desktop_index >= 2

    metrics = scheduler.fairness_metrics()
    assert metrics["waiting_agent_count"] == 1
    assert metrics["next_fair_waiter"] == "agent-2"
    assert metrics["admitted_with_wait_count"] == 1
    assert metrics["avg_admitted_wait_seconds"] == pytest.approx(12.5)
    assert metrics["max_admitted_wait_seconds"] == pytest.approx(12.5)


# ---------------------------------------------------------------------------
# 3. SeatPoolScheduler backpressure engagement & recovery
# ---------------------------------------------------------------------------


def test_acquire_seat_defers_during_429_and_recovers_after_window(tmp_path: Path) -> None:
    clock = _FakeClock()
    broker = _make_broker(tmp_path, clock)
    scheduler = _make_scheduler(tmp_path, clock, broker=broker)

    broker.record_rate_limit(
        "gemini",
        retry_after_seconds=30.0,
        workspace="wf2-test-pool",
        reason="http_429",
    )

    deferred = scheduler.acquire_seat("agent-bp", provider="gemini")
    assert deferred.ok is True
    assert deferred.admitted is False
    assert deferred.action == "defer_with_retry_after"
    assert deferred.retry_after_seconds == pytest.approx(30.0)
    assert deferred.lease is None

    # Advance past the Retry-After window -> admission recovers.
    clock.advance(31.0)
    recovered = scheduler.acquire_seat("agent-bp", provider="gemini")
    assert recovered.ok is True
    assert recovered.admitted is True
    assert recovered.action == "admit"
    assert recovered.lease is not None
    assert recovered.lease.desktop_index >= 2


# ---------------------------------------------------------------------------
# 4. DesktopPoolTelemetryGuard fail-closed rejection & valid aggregation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_count", [-1, True, 1.5])
def test_record_reclamation_rejects_invalid_counts(bad_count: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_reclamation(dead_pid_count=bad_count)
    with pytest.raises(ValueError):
        guard.record_reclamation(expired_count=bad_count)


@pytest.mark.parametrize("bad_ts", [float("nan"), float("inf"), float("-inf"), -1.0, True])
def test_record_reclamation_rejects_invalid_timestamp(bad_ts: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_reclamation(dead_pid_count=1, timestamp=bad_ts)


@pytest.mark.parametrize("bad_age", [float("nan"), float("inf"), float("-inf"), -0.1, True])
def test_record_fairness_wait_rejects_invalid_wait_age(bad_age: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_fairness_wait(wait_age_seconds=bad_age)


@pytest.mark.parametrize("bad_latency", [float("nan"), float("inf"), float("-inf"), -1.0, True])
def test_record_seat_rejects_invalid_latency(bad_latency: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_seat(seat_id="s-1", desktop_id="desktop-2", latency_ms=bad_latency)


@pytest.mark.parametrize("bad_actions", [-1, True, 2.5])
def test_record_seat_rejects_invalid_actions_completed(bad_actions: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_seat(seat_id="s-1", desktop_id="desktop-2", actions_completed=bad_actions)


@pytest.mark.parametrize("bad_ts", [float("nan"), float("inf"), float("-inf"), -1.0, True])
def test_record_seat_rejects_invalid_heartbeat_ts(bad_ts: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_seat(seat_id="s-1", desktop_id="desktop-2", last_heartbeat_ts=bad_ts)


@pytest.mark.parametrize("bad_ts", [float("nan"), float("inf"), float("-inf"), -1.0, True])
def test_record_focus_event_rejects_invalid_timestamp(bad_ts: Any) -> None:
    guard = DesktopPoolTelemetryGuard()
    with pytest.raises(ValueError):
        guard.record_focus_event(
            desktop_id="desktop-1",
            event_type="human_yield",
            timestamp=bad_ts,
        )


def test_telemetry_guard_valid_inputs_aggregate_and_preserve_desktop_1_check() -> None:
    guard = DesktopPoolTelemetryGuard()
    guard.record_seat(
        seat_id="seat-2",
        desktop_id="desktop-2",
        status="healthy",
        actions_completed=5,
        latency_ms=42.5,
        last_heartbeat_ts=100.0,
    )
    guard.record_reclamation(dead_pid_count=1, expired_count=2, timestamp=101.0)
    guard.record_fairness_wait(wait_age_seconds=3.0)
    guard.record_human_input_yield(desktop_id="desktop-1", seat_id="seat-2", timestamp=102.0)

    clean = guard.aggregate_telemetry()
    assert clean["overall_status"] == "healthy"
    assert clean["desktop1_compliant"] is True
    assert clean["total_seats"] == 1
    assert clean["total_actions_completed"] == 5
    assert clean["reclaimed_dead_pid_count"] == 1
    assert clean["reclaimed_expired_count"] == 2
    assert clean["total_reclaimed_leases"] == 3
    assert clean["fairness_wait_samples"] == 1
    assert clean["human_yield_count"] == 1

    guard.record_focus_event(
        desktop_id="desktop-1",
        event_type="focus_steal",
        seat_id="seat-2",
        timestamp=103.0,
    )
    violated = guard.aggregate_telemetry()
    assert violated["overall_status"] == "non_compliant"
    assert violated["desktop1_compliant"] is False
    assert violated["focus_steal_count"] == 1
