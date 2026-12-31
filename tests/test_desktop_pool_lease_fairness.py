"""Behavioral tests for desktop-pool lease fairness, dead-PID/expired reclamation, and telemetry."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.desktop_pool.pool_telemetry_guard import DesktopPoolTelemetryGuard
from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    HeadroomBrokerDecision,
)


class _FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _RecordingHeadroomBroker(CrossProjectHeadroomBroker):
    """Lightweight real subclass that tracks acquired/released headroom lease IDs."""

    def __init__(self, clock: _FakeClock) -> None:
        super().__init__(clock=clock)
        self.released_lease_ids: list[str] = []
        self.last_wait_ages: list[float] = []
        self.admit_next = True
        self._seq = 0

    def request_admission(
        self,
        *,
        workspace: str,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        acquire_lease: bool = True,
        **kwargs: Any,
    ) -> HeadroomBrokerDecision:
        self.last_wait_ages.append(float(wait_age_seconds))
        if not self.admit_next:
            return HeadroomBrokerDecision(
                admitted=False,
                action="defer",
                reason="test_backoff",
                workspace=workspace,
                priority_score=float(wait_age_seconds),
                retry_after_seconds=1.0,
                lease_id=None,
                active_workspace_leases=0,
                total_active_leases=0,
                sample=None,
                timestamp=float(self._clock()),
            )
        self._seq += 1
        lease_id = f"hl-{self._seq}" if acquire_lease else None
        return HeadroomBrokerDecision(
            admitted=True,
            action="admit",
            reason="headroom_ok",
            workspace=workspace,
            priority_score=float(wait_age_seconds),
            retry_after_seconds=0.0,
            lease_id=lease_id,
            active_workspace_leases=0,
            total_active_leases=0,
            sample=None,
            timestamp=float(self._clock()),
        )

    def release_lease(self, lease_id: str) -> bool:
        self.released_lease_ids.append(lease_id)
        return True


def test_fifo_and_wait_age_fairness_ordering(tmp_path: Path) -> None:
    clock = _FakeClock()
    broker = _RecordingHeadroomBroker(clock)
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=clock,
    )

    # Register three waiters with deterministic arrival order.
    scheduler.register_waiter("agent-a")
    clock.advance(5.0)
    scheduler.register_waiter("agent-b")
    clock.advance(5.0)
    scheduler.register_waiter("agent-c")

    # Longest-waiting agent ("agent-a") is always selected first.
    assert scheduler.next_fair_waiter() == "agent-a"

    # Explicit older wait_age promotes "agent-c" ahead of "agent-a".
    effective_c = scheduler.register_waiter("agent-c", wait_age_seconds=30.0)
    assert effective_c == pytest.approx(30.0)
    assert scheduler.next_fair_waiter() == "agent-c"

    # Acquiring removes agent-c from the wait queue and records fairness metrics.
    res = scheduler.acquire_seat("agent-c")
    assert res.ok and res.admitted and res.lease is not None
    assert res.lease.wait_age_seconds == pytest.approx(30.0)
    assert broker.last_wait_ages[-1] == pytest.approx(30.0)
    assert scheduler.next_fair_waiter() == "agent-a"

    metrics = scheduler.fairness_metrics()
    assert metrics["waiting_agent_count"] == 2
    assert metrics["admitted_with_wait_count"] == 1
    assert metrics["max_admitted_wait_seconds"] == pytest.approx(30.0)


def test_dead_pid_and_expired_lease_reclamation_zero_leaks(tmp_path: Path) -> None:
    clock = _FakeClock()
    broker = _RecordingHeadroomBroker(clock)
    alive_pids: set[int] = {101, 202}

    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=clock,
        pid_alive_fn=lambda pid: pid in alive_pids,
        default_lease_ttl_seconds=60.0,
    )

    r1 = scheduler.acquire_seat("agent-dead", owner_pid=101, lease_ttl_seconds=120.0)
    r2 = scheduler.acquire_seat("agent-ttl", owner_pid=202, lease_ttl_seconds=10.0)
    assert r1.ok and r1.admitted and r1.lease is not None
    assert r2.ok and r2.admitted and r2.lease is not None
    hl1 = r1.lease.headroom_lease_id
    hl2 = r2.lease.headroom_lease_id
    assert hl1 is not None and hl2 is not None

    # Simulate PID 101 exiting and clock passing agent-ttl's expiration.
    alive_pids.discard(101)
    clock.advance(15.0)

    reclaim = scheduler.reclaim_stale_leases()
    assert reclaim["ok"] is True
    assert reclaim["reclaimed_count"] == 2
    assert reclaim["reclaimed_dead_pid_count"] == 1
    assert reclaim["reclaimed_expired_count"] == 1
    assert reclaim["active_seat_count"] == 0
    assert set(broker.released_lease_ids) == {hl1, hl2}

    # Re-acquiring succeeds immediately with no stale broker conflict.
    r3 = scheduler.acquire_seat("agent-fresh", owner_pid=202)
    assert r3.ok and r3.admitted and r3.lease is not None
    assert r3.lease.desktop_index == 2

    metrics = scheduler.fairness_metrics()
    assert metrics["reclaimed_dead_pid_count"] == 1
    assert metrics["reclaimed_expired_count"] == 1
    assert metrics["total_reclaimed_leases"] == 2


def test_desktop_1_and_default_chrome_invariants_preserved(tmp_path: Path) -> None:
    clock = _FakeClock()
    broker = _RecordingHeadroomBroker(clock)
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=clock,
    )

    d1 = scheduler.acquire_seat("agent-x", requested_desktop_index=1)
    assert not d1.ok and d1.reason == "desktop_1_forbidden"

    h1 = scheduler.acquire_seat("agent-x", requested_hdesk_uri="hdesk://default")
    assert not h1.ok and h1.reason == "desktop_1_forbidden"

    c1 = scheduler.acquire_seat(
        "agent-x",
        requested_chrome_profile="Google/Chrome/User Data/Default",
    )
    assert not c1.ok and c1.reason == "default_chrome_profile_forbidden"


def test_telemetry_guard_surfaces_reclamation_and_fairness() -> None:
    guard = DesktopPoolTelemetryGuard()
    guard.record_reclamation(dead_pid_count=2, expired_count=3, timestamp=500.0)
    guard.record_fairness_wait(wait_age_seconds=4.0)
    guard.record_fairness_wait(wait_age_seconds=12.0)

    tel = guard.aggregate_telemetry()
    assert tel["reclaimed_dead_pid_count"] == 2
    assert tel["reclaimed_expired_count"] == 3
    assert tel["total_reclaimed_leases"] == 5
    assert tel["last_reclaim_ts"] == pytest.approx(500.0)
    assert tel["fairness_wait_samples"] == 2
    assert tel["fairness_avg_wait_seconds"] == pytest.approx(8.0)
    assert tel["fairness_max_wait_seconds"] == pytest.approx(12.0)
    assert tel["desktop1_compliant"] is True
