"""Behavioral tests for AS-3 Multi-Seat Canon Law 1 Lease & Focus-Safety Arbitrator (#8073)."""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path

import pytest

from fractalpus.desktop_pool.multi_seat_lease_arbitrator import (
    DENY_BACKPRESSURE_DEFERRED,
    DENY_CANON_LAW_1_VIOLATION,
    DENY_CRITICAL_PRESSURE_DEFERRED,
    DENY_DESKTOP_ONE_FOCUS_PROTECTED,
    DENY_LEASE_HELD_BY_OTHER_SEAT,
    DENY_SEAT_NOT_FOUND,
    PRESSURE_LEVEL_CRITICAL,
    PRESSURE_LEVEL_NOMINAL,
    LeaseRequest,
    MultiSeatLeaseArbitrator,
    is_desktop_one_alias,
)
from fractalpus.desktop_pool.multi_seat_pressure_balancer import (
    MultiSeatPressureBalancer,
    ResourcePressureSignals,
    SeatPressureInput,
)


@pytest.mark.parametrize(
    "alias",
    [
        "desktop-1",
        "Desktop-1",
        "desktop_1",
        "desktop1",
        "desktop 1",
        "  DESKTOP   1 ",
        "default",
        "primary",
        "human",
        "human-desktop",
    ],
)
def test_desktop_one_alias_focus_theft_rejected(alias: str) -> None:
    assert is_desktop_one_alias(alias) is True
    arb = MultiSeatLeaseArbitrator()
    decision = arb.acquire(
        LeaseRequest(
            seat_id="seat-x",
            desktop_id=alias,
            owner_id="agent-1",
            ttl_seconds=15.0,
            input_mode="os_hardware",
        ),
        now=100.0,
    )
    assert decision.granted is False
    assert decision.reason == DENY_DESKTOP_ONE_FOCUS_PROTECTED
    assert decision.lease is None
    assert arb.snapshot()["active_lease_count"] == 0


def test_explicit_is_desktop_one_flag_rejected() -> None:
    arb = MultiSeatLeaseArbitrator()
    decision = arb.acquire(
        LeaseRequest(
            seat_id="custom-human",
            desktop_id="custom-desktop-99",
            owner_id="agent-1",
            is_desktop_one=True,
        ),
        now=100.0,
    )
    assert decision.granted is False
    assert decision.reason == DENY_DESKTOP_ONE_FOCUS_PROTECTED


def test_canon_law_1_non_hardware_input_denied() -> None:
    arb = MultiSeatLeaseArbitrator()
    for bad_mode in ("cdp_inject", "wm_settext", "private_rpc", "synthetic_bypass"):
        decision = arb.acquire(
            LeaseRequest(
                seat_id="seat-2",
                desktop_id="desktop-2",
                owner_id="agent-1",
                input_mode=bad_mode,
            ),
            now=100.0,
        )
        assert decision.granted is False
        assert decision.reason == DENY_CANON_LAW_1_VIOLATION


def test_fair_priority_fifo_arbitration_and_ttl_reclaim() -> None:
    arb = MultiSeatLeaseArbitrator()
    requests = [
        LeaseRequest(
            seat_id="seat-low",
            desktop_id="desktop-2",
            owner_id="owner-a",
            priority=0,
            requested_at=95.0,
            ttl_seconds=10.0,
        ),
        LeaseRequest(
            seat_id="seat-high",
            desktop_id="desktop-3",
            owner_id="owner-b",
            priority=5,
            requested_at=99.0,
            ttl_seconds=10.0,
        ),
        LeaseRequest(
            seat_id="seat-mid",
            desktop_id="desktop-4",
            owner_id="owner-c",
            priority=0,
            requested_at=90.0,
            ttl_seconds=10.0,
        ),
    ]
    decisions = arb.arbitrate(requests, now=100.0)
    assert [d.seat_id for d in decisions] == ["seat-high", "seat-mid", "seat-low"]
    assert all(d.granted for d in decisions)
    assert decisions[0].lease is not None
    assert decisions[1].lease is not None
    assert decisions[0].lease.fifo_seq < decisions[1].lease.fifo_seq

    # Contention by another owner fails while lease is active.
    blocked = arb.acquire(
        LeaseRequest(seat_id="seat-high", desktop_id="desktop-3", owner_id="owner-other"),
        now=105.0,
    )
    assert blocked.granted is False
    assert blocked.reason == DENY_LEASE_HELD_BY_OTHER_SEAT

    # Renew succeeds for owner, fails for other.
    assert arb.renew("seat-high", "owner-other", 20.0, now=105.0).granted is False
    renewed = arb.renew("seat-high", "owner-b", 20.0, now=105.0)
    assert renewed.granted is True
    assert renewed.lease is not None
    assert renewed.lease.expires_at == 125.0

    # At t=111.0, seat-low and seat-mid expire and are reclaimed; seat-high remains.
    reclaimed = arb.reclaim_expired(now=111.0)
    assert set(reclaimed) == {"seat-low", "seat-mid"}
    assert arb.snapshot()["active_lease_count"] == 1

    # Clean release
    assert arb.release("seat-high", "owner-other") is False
    assert arb.release("seat-high", "owner-b") is True
    assert arb.release("seat-high", "owner-b") is False
    assert arb.renew("seat-high", "owner-b", 10.0, now=112.0).reason == DENY_SEAT_NOT_FOUND


def test_multithreaded_contention_is_deadlock_free_and_exclusive() -> None:
    arb = MultiSeatLeaseArbitrator()
    results: list[tuple[str, bool]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker(idx: int) -> None:
        owner = f"worker-{idx}"
        barrier.wait()
        decision = arb.acquire(
            LeaseRequest(
                seat_id="contested-seat",
                desktop_id="desktop-7",
                owner_id=owner,
                ttl_seconds=30.0,
            ),
            now=200.0,
        )
        with lock:
            results.append((owner, decision.granted))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
        assert not t.is_alive()

    winners = [owner for owner, granted in results if granted]
    assert len(winners) == 1
    assert len(results) == 8


def test_dynamic_pressure_scaling_and_balancer_runtime_wiring() -> None:
    arb = MultiSeatLeaseArbitrator()
    balancer = MultiSeatPressureBalancer(lease_arbitrator=arb)

    # Nominal: over 100 concurrent non-Desktop-1 leases allowed (zero invented cap).
    nominal_requests = [
        LeaseRequest(
            seat_id=f"seat-{idx:03d}",
            desktop_id=f"desktop-{idx + 2}",
            owner_id=f"owner-{idx:03d}",
        )
        for idx in range(120)
    ]
    decision, lease_decisions = balancer.evaluate_with_arbitration(
        ResourcePressureSignals(ram_utilization=0.20, cpu_utilization=0.15),
        seats=[
            SeatPressureInput(seat_id="human-d1", desktop_id="desktop-1", latency_ms=10.0)
        ],
        lease_requests=nominal_requests,
        timestamp=300.0,
    )
    assert decision.level == PRESSURE_LEVEL_NOMINAL
    assert len(lease_decisions) == 120
    assert all(d.granted for d in lease_decisions)

    # Protected seat reported by balancer is blocked by arbitrator.
    d1_attempt = arb.acquire(
        LeaseRequest(
            seat_id="human-d1",
            desktop_id="custom-desktop-42",
            owner_id="owner-intruder",
        ),
        now=301.0,
    )
    assert d1_attempt.granted is False
    assert d1_attempt.reason == DENY_DESKTOP_ONE_FOCUS_PROTECTED

    # Backpressure defers inactive low-priority request while allowing active high-priority.
    bp_decision, bp_leases = balancer.evaluate_with_arbitration(
        ResourcePressureSignals(cpu_utilization=0.84),
        lease_requests=[
            LeaseRequest(
                seat_id="bp-inactive",
                desktop_id="desktop-200",
                owner_id="owner-low",
                priority=0,
                is_active=False,
            ),
            LeaseRequest(
                seat_id="bp-active",
                desktop_id="desktop-201",
                owner_id="owner-hi",
                priority=2,
                is_active=True,
            ),
        ],
        timestamp=302.0,
    )
    assert bp_decision.level == "backpressure"
    by_seat = {d.seat_id: d for d in bp_leases}
    assert by_seat["bp-inactive"].granted is False
    assert by_seat["bp-inactive"].reason == DENY_BACKPRESSURE_DEFERRED
    assert by_seat["bp-active"].granted is True

    # Critical pressure defers new hardware-input leases.
    crit_decision, crit_leases = balancer.evaluate_with_arbitration(
        ResourcePressureSignals(ram_utilization=0.95),
        lease_requests=[
            LeaseRequest(
                seat_id="crit-seat",
                desktop_id="desktop-300",
                owner_id="owner-crit",
                priority=10,
            )
        ],
        timestamp=303.0,
    )
    assert crit_decision.level == PRESSURE_LEVEL_CRITICAL
    assert crit_leases[0].granted is False
    assert crit_leases[0].reason == DENY_CRITICAL_PRESSURE_DEFERRED


def test_atomic_receipt_persistence(tmp_path: Path) -> None:
    arb = MultiSeatLeaseArbitrator()
    arb.acquire(
        LeaseRequest(seat_id="s-1", desktop_id="desktop-2", owner_id="o-1"),
        now=500.0,
    )
    receipt = arb.write_receipt_atomic(tmp_path / "receipt.json")
    assert receipt.is_file()
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["active_lease_count"] == 1
    assert payload["pressure_level"] == PRESSURE_LEVEL_NOMINAL


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"seat_id": "", "desktop_id": "desktop-2", "owner_id": "o1"},
        {"seat_id": "s1", "desktop_id": "   ", "owner_id": "o1"},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": ""},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "ttl_seconds": 0.0},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "ttl_seconds": -5.0},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "ttl_seconds": math.nan},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "ttl_seconds": math.inf},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "ttl_seconds": True},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "priority": True},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "requested_at": -1.0},
        {"seat_id": "s1", "desktop_id": "desktop-2", "owner_id": "o1", "input_mode": " "},
    ],
)
def test_strict_input_validation_fails_closed(bad_kwargs: dict[str, object]) -> None:
    arb = MultiSeatLeaseArbitrator()
    with pytest.raises(ValueError):
        arb.acquire(LeaseRequest(**bad_kwargs))  # type: ignore[arg-type]
