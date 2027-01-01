"""Behavioral tests for AB-1 MultiSeatActionLeaseBroker and SeatPoolScheduler wiring."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fractalpus.desktop_pool.multi_seat_lease_broker import (
    ActionLease,
    BrokerFairnessSnapshot,
    HardwarePressureSignal,
    LeaseBrokerDecision,
    MultiSeatActionLeaseBroker,
)
from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    MachineHeadroomSample,
    RetryAfterWindow,
)


def _make_sample(
    *,
    cpu_pct: float = 20.0,
    ram_pct: float = 30.0,
    active_429_windows: tuple[RetryAfterWindow, ...] = (),
    timestamp: float = 1000.0,
) -> MachineHeadroomSample:
    return MachineHeadroomSample(
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
        ram_available_mb=32768.0,
        ram_total_mb=65536.0,
        source="synthetic_headroom_test",
        timestamp=timestamp,
        gpu=None,
        active_429_windows=active_429_windows,
    )


def _make_scheduler(
    tmp_path: Path,
    *,
    cpu_pct: float = 20.0,
    ram_pct: float = 30.0,
    now_ref: list[float] | None = None,
) -> tuple[SeatPoolScheduler, list[float]]:
    clock_box = now_ref if now_ref is not None else [1000.0]

    def _clock() -> float:
        return clock_box[0]

    def _sampler(windows: tuple[RetryAfterWindow, ...]) -> MachineHeadroomSample:
        return _make_sample(
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
            active_429_windows=tuple(windows),
            timestamp=clock_box[0],
        )

    broker = CrossProjectHeadroomBroker(
        state_file=tmp_path / "headroom_state.json",
        headroom_sampler=_sampler,
        clock=_clock,
    )
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "isolated_profiles",
        workspace="test_ab1_multi_seat_lease_broker",
        use_native_broker=False,
        clock=_clock,
    )
    return scheduler, clock_box


def test_deadlock_free_concurrent_opposing_order_acquisition() -> None:
    """Overlapping resource sets acquired in opposing orders never deadlock."""
    broker = MultiSeatActionLeaseBroker(default_ttl_seconds=30.0)
    thread_count = 12
    iterations = 15
    barrier = threading.Barrier(thread_count)
    errors: list[BaseException] = []
    acquired_totals: list[int] = []
    lock = threading.Lock()

    def _worker(idx: int) -> None:
        seat_id = f"seat-{idx:02d}"
        # Opposing orders to exercise canonical sorting under contention.
        resources = ["r2", "r1", "r2"] if idx % 2 == 0 else ["r1", "r2"]
        local_acquired = 0
        try:
            barrier.wait(timeout=5.0)
            for _ in range(iterations):
                decision = broker.acquire(seat_id, resources)
                assert isinstance(decision, LeaseBrokerDecision)
                assert decision.ok is True
                if decision.admitted:
                    assert decision.lease is not None
                    assert isinstance(decision.lease, ActionLease)
                    assert decision.lease.resource_keys == ("r1", "r2")
                    local_acquired += 1
                    rel = broker.release(decision.lease.lease_id)
                    assert rel["ok"] is True
                    assert rel["released_count"] == 1
                else:
                    assert decision.action == "defer"
                    assert decision.reason == "resource_conflict"
                    assert decision.conflicting_resources
        finally:
            with lock:
                acquired_totals.append(local_acquired)

    with ThreadPoolExecutor(max_workers=thread_count) as executor:
        futures = [executor.submit(_worker, i) for i in range(thread_count)]
        for fut in futures:
            fut.result(timeout=10.0)

    assert not errors
    assert sum(acquired_totals) >= 1
    snap = broker.fairness_snapshot()
    assert isinstance(snap, BrokerFairnessSnapshot)
    assert snap.active_lease_count == 0
    assert snap.total_acquired_count == snap.total_released_count


def test_starvation_free_aging_promotes_low_priority_waiter() -> None:
    """Low-priority waiter with aging overtakes newly arriving high-priority seat."""
    now_box = [1000.0]
    broker = MultiSeatActionLeaseBroker(
        clock=lambda: now_box[0],
        aging_rate_per_second=1.0,
        default_ttl_seconds=60.0,
    )

    holder = broker.acquire("holder-seat", ["shared-res"], priority=10)
    assert holder.admitted is True

    # Low-priority waiter arrives with 10s of accumulated wait age -> effective 10.0
    low_waiter = broker.acquire(
        "low-aging-seat",
        ["shared-res"],
        priority=0,
        wait_age_seconds=10.0,
    )
    assert low_waiter.admitted is False
    assert low_waiter.action == "defer"
    assert low_waiter.effective_priority == 10.0

    # New high-priority waiter arrives with 0s wait age -> effective 5.0
    high_waiter = broker.acquire(
        "new-high-seat",
        ["shared-res"],
        priority=5,
        wait_age_seconds=0.0,
    )
    assert high_waiter.admitted is False
    assert high_waiter.effective_priority == 5.0
    assert low_waiter.effective_priority > high_waiter.effective_priority

    snap = broker.fairness_snapshot()
    assert snap.waiting_seat_count == 2
    assert snap.next_fair_waiter == "low-aging-seat"
    assert snap.max_current_wait_age_seconds >= 10.0


def test_lease_expiry_reap_renewal_and_cleanup() -> None:
    """Expired leases are reaped; renew extends TTL; release helpers clean up."""
    now_box = [1000.0]
    broker = MultiSeatActionLeaseBroker(
        clock=lambda: now_box[0],
        default_ttl_seconds=10.0,
    )

    first = broker.acquire("seat-a", ["gpu-0", "hdesk-2"], ttl_seconds=10.0)
    assert first.admitted is True
    assert first.lease is not None
    original_expires = first.lease.expires_at
    assert original_expires == 1010.0

    # Renew extends expires_at and increments renewal_count.
    now_box[0] = 1005.0
    renewed = broker.renew(first.lease.lease_id, ttl_seconds=20.0)
    assert renewed.ok is True
    assert renewed.admitted is True
    assert renewed.lease is not None
    assert renewed.lease.expires_at == 1025.0
    assert renewed.lease.renewal_count == 1

    # Conflict while lease is active.
    blocked = broker.acquire("seat-b", ["gpu-0"])
    assert blocked.admitted is False
    assert blocked.action == "defer"
    assert blocked.conflicting_resources == ("gpu-0",)

    # Advance past renewed expiry and reap.
    now_box[0] = 1026.0
    reaped = broker.reap_expired(now=now_box[0])
    assert reaped["ok"] is True
    assert reaped["reaped_count"] == 1

    # Next waiter can now acquire the freed resource.
    second = broker.acquire("seat-b", ["gpu-0"])
    assert second.admitted is True
    assert second.lease is not None

    # release_by_seat cleans up seat-b cleanly.
    rel_seat = broker.release_by_seat("seat-b")
    assert rel_seat["ok"] is True
    assert rel_seat["released_count"] == 1

    # Releasing a non-existent lease is a clean no-op.
    rel_missing = broker.release("missing-lease-id")
    assert rel_missing["ok"] is True
    assert rel_missing["released_count"] == 0

    snap = broker.fairness_snapshot()
    assert snap.active_lease_count == 0
    assert snap.total_reaped_count == 1
    assert snap.total_renewed_count == 1
    assert snap.total_released_count == 1


def test_hardware_pressure_throttling_and_unbounded_healthy_scaling() -> None:
    """Pressure signals throttle/defer; healthy headroom admits 100+ disjoint seats."""
    broker = MultiSeatActionLeaseBroker(
        default_ttl_seconds=30.0,
        ram_defer_pct=85.0,
        cpu_defer_pct=90.0,
        latency_defer_ms=5000.0,
    )

    p_429 = HardwarePressureSignal(rate_limited_429=True, retry_after_seconds=3.5)
    d_429 = broker.acquire("seat-429", ["r-429"], pressure=p_429)
    assert d_429.admitted is False
    assert d_429.action == "throttle"
    assert d_429.reason == "rate_limit_429"
    assert d_429.retry_after_seconds == 3.5

    d_ram = broker.acquire("seat-ram", ["r-ram"], pressure=HardwarePressureSignal(ram_pct=90.0))
    assert d_ram.admitted is False
    assert d_ram.action == "defer"
    assert d_ram.reason == "ram_pressure"

    d_cpu = broker.acquire("seat-cpu", ["r-cpu"], pressure=HardwarePressureSignal(cpu_pct=95.0))
    assert d_cpu.admitted is False
    assert d_cpu.action == "defer"
    assert d_cpu.reason == "cpu_pressure"

    d_lat = broker.acquire(
        "seat-lat",
        ["r-lat"],
        pressure=HardwarePressureSignal(latency_ms=6000.0),
    )
    assert d_lat.admitted is False
    assert d_lat.action == "defer"
    assert d_lat.reason == "latency_pressure"

    # Healthy headroom: admit 120 concurrent disjoint seats with no static cap.
    healthy = HardwarePressureSignal(ram_pct=30.0, cpu_pct=20.0, latency_ms=100.0)
    seat_count = 120
    for idx in range(seat_count):
        res = broker.acquire(f"scale-{idx:03d}", [f"res-{idx:03d}"], pressure=healthy)
        assert res.ok is True
        assert res.admitted is True

    snap = broker.fairness_snapshot(pressure=healthy)
    assert snap.active_lease_count == seat_count
    assert snap.pressure_throttled is False

    throttled_snap = broker.fairness_snapshot(pressure=p_429)
    assert throttled_snap.pressure_throttled is True
    assert throttled_snap.retry_after_seconds == 3.5


def test_seat_pool_scheduler_end_to_end_action_lease_integration(tmp_path: Path) -> None:
    """SeatPoolScheduler tracks, releases, and reaps action leases via action_lease_snapshot."""
    scheduler, clock_box = _make_scheduler(tmp_path, cpu_pct=15.0, ram_pct=25.0)

    res_a = scheduler.acquire_seat("sched-seat-a", lease_ttl_seconds=10.0)
    res_b = scheduler.acquire_seat("sched-seat-b", lease_ttl_seconds=10.0)
    assert res_a.ok is True and res_a.admitted is True
    assert res_b.ok is True and res_b.admitted is True

    snap = scheduler.action_lease_snapshot()
    assert isinstance(snap, BrokerFairnessSnapshot)
    assert snap.active_lease_count == 2

    # Release seat A removes its action lease.
    rel_a = scheduler.release_seat("sched-seat-a")
    assert rel_a["ok"] is True
    snap_after_release = scheduler.action_lease_snapshot()
    assert snap_after_release.active_lease_count == 1
    assert snap_after_release.total_released_count >= 1

    # Advance clock past TTL and reclaim stale leases -> reaps seat B's action lease.
    clock_box[0] = 1020.0
    scheduler.reclaim_stale_leases(now=clock_box[0])
    snap_after_reap = scheduler.action_lease_snapshot()
    assert snap_after_reap.active_lease_count == 0
    assert snap_after_reap.total_reaped_count >= 1
