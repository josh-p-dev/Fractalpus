"""Behavioral tests for multi-seat scheduler backpressure and lease reaper parity."""

from __future__ import annotations

import math
from pathlib import Path

from fractalpus.desktop_pool.native_lease_reap_bridge import (
    _has_valid_reap_schema,
    reap_leases,
    reap_leases_python,
)
from fractalpus.desktop_pool.seat_scheduler import (
    FIRST_ISOLATED_DESKTOP_INDEX,
    SeatPoolScheduler,
)
from fractalpus.runtime.headroom_broker import HeadroomBrokerDecision


class _StubHeadroomBroker:
    """Minimal headroom broker stub for deterministic admission/backpressure tests."""

    def __init__(self) -> None:
        self.admit = True
        self.retry_after = 0.0
        self.action = "admit"
        self.reason = "ok"
        self.released: list[str] = []
        self._seq = 0

    def request_admission(
        self,
        *,
        workspace: str,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        acquire_lease: bool = True,
    ) -> HeadroomBrokerDecision:
        del provider, wait_age_seconds, acquire_lease
        if not self.admit:
            return HeadroomBrokerDecision(
                admitted=False,
                action=self.action,
                reason=self.reason,
                retry_after_seconds=self.retry_after,
                lease_id=None,
                workspace=workspace,
                priority_score=0.0,
                active_workspace_leases=0,
                total_active_leases=self._seq,
                sample={},
                timestamp=0.0,
            )
        self._seq += 1
        return HeadroomBrokerDecision(
            admitted=True,
            action="admit",
            reason="ok",
            retry_after_seconds=0.0,
            lease_id=f"hr-{self._seq}",
            workspace=workspace,
            priority_score=1.0,
            active_workspace_leases=self._seq,
            total_active_leases=self._seq,
            sample={},
            timestamp=0.0,
        )

    def release_lease(self, lease_id: str) -> None:
        self.released.append(lease_id)

    def snapshot_state(self) -> dict[str, object]:
        return {"released_count": len(self.released)}


def test_dynamic_multi_seat_scaling_without_static_cap(tmp_path: Path) -> None:
    broker = _StubHeadroomBroker()
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,  # type: ignore[arg-type]
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
    )

    acquired = [scheduler.acquire_seat(f"agent-{i}") for i in range(12)]
    assert all(res.ok and res.admitted and res.lease is not None for res in acquired)

    desktop_indices = [res.lease.desktop_index for res in acquired if res.lease is not None]
    profiles = [res.lease.chrome_profile_path for res in acquired if res.lease is not None]

    assert min(desktop_indices) >= FIRST_ISOLATED_DESKTOP_INDEX
    assert len(set(desktop_indices)) == 12
    assert len(set(profiles)) == 12


def test_backpressure_clamps_non_finite_and_negative_retry_after(tmp_path: Path) -> None:
    broker = _StubHeadroomBroker()
    broker.admit = False
    broker.action = "defer"
    broker.reason = "ram_pressure"
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,  # type: ignore[arg-type]
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
    )

    for bad_value in (float("nan"), float("inf"), float("-inf"), -5.0):
        broker.retry_after = bad_value
        res = scheduler.acquire_seat("agent-pressure")
        assert res.ok is True
        assert res.admitted is False
        assert math.isfinite(res.retry_after_seconds)
        assert res.retry_after_seconds == 0.0

    broker.retry_after = 2.5
    res = scheduler.acquire_seat("agent-pressure")
    assert res.retry_after_seconds == 2.5


def test_deterministic_orphan_reclamation_under_seat_churn(tmp_path: Path) -> None:
    now = 1000.0
    alive_pids = {101, 102, 999}
    broker = _StubHeadroomBroker()
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,  # type: ignore[arg-type]
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: now,
        pid_alive_fn=lambda pid: pid in alive_pids,
    )

    s_active = scheduler.acquire_seat("active", owner_pid=101, lease_ttl_seconds=60.0)
    s_dead = scheduler.acquire_seat("dead", owner_pid=999, lease_ttl_seconds=60.0)
    s_expiring = scheduler.acquire_seat("expiring", owner_pid=102, lease_ttl_seconds=10.0)
    s_pidless = scheduler.acquire_seat("pidless")

    assert all(r.admitted and r.lease is not None for r in (s_active, s_dead, s_expiring, s_pidless))

    alive_pids.remove(999)
    now = 1020.0
    reclaimed = scheduler.reclaim_stale_leases(now=now)
    assert reclaimed["ok"] is True
    assert reclaimed["reclaimed_count"] == 2
    assert reclaimed["reclaimed_dead_pid_count"] == 1
    assert reclaimed["reclaimed_expired_count"] == 1
    assert reclaimed["reasons"][s_dead.lease.seat_id] == "dead_pid"  # type: ignore[union-attr]
    assert reclaimed["reasons"][s_expiring.lease.seat_id] == "expired_lease"  # type: ignore[union-attr]

    remaining_agents = scheduler.pool_snapshot().active_agent_ids
    assert set(remaining_agents) == {"active", "pidless"}


def test_fair_wait_queue_orders_by_age_then_fifo(tmp_path: Path) -> None:
    now = 500.0
    broker = _StubHeadroomBroker()
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,  # type: ignore[arg-type]
        profile_root=tmp_path / "profiles",
        use_native_broker=False,
        clock=lambda: now,
    )

    scheduler.register_waiter("first", wait_age_seconds=5.0)
    scheduler.register_waiter("second", wait_age_seconds=5.0)
    scheduler.register_waiter("older", wait_age_seconds=20.0)
    assert scheduler.next_fair_waiter() == "older"

    broker.admit = True
    res = scheduler.acquire_seat("older")
    assert res.admitted is True
    assert scheduler.next_fair_waiter() == "first"


def test_reap_leases_python_handles_malformed_fields_safely() -> None:
    result = reap_leases_python(
        now_ms=10_000,
        leases=[
            {
                "lease_id": "bad-types",
                "holder_cid": "cid-1",
                "pid": None,
                "expires_at_ms": "not-an-int",
                "status": "active",
                "pid_alive": True,
            },
            {
                "lease_id": "bool-expiry",
                "holder_cid": "cid-2",
                "pid": True,
                "expires_at_ms": False,
                "status": "active",
                "pid_alive": True,
            },
            {
                "lease_id": "healthy",
                "holder_cid": "cid-3",
                "pid": 4242,
                "expires_at_ms": 20_000,
                "status": "active",
                "pid_alive": True,
            },
        ],
    )

    assert result["ok"] is True
    assert result["backend"] == "python_fallback"
    assert _has_valid_reap_schema(result) is True
    assert result["reap_count"] == 2
    assert result["keep_count"] == 1
    assert result["keep"][0]["lease_id"] == "healthy"


def test_reap_leases_falls_back_on_invalid_native_schema(monkeypatch) -> None:
    fake_bin = Path(__file__)
    monkeypatch.setattr(
        "fractalpus.desktop_pool.native_lease_reap_bridge.find_lease_reap_binary",
        lambda _explicit=None: fake_bin,
    )
    monkeypatch.setattr(
        "fractalpus.desktop_pool.native_lease_reap_bridge._invoke_native",
        lambda *_args, **_kwargs: {"ok": True, "reap": [], "keep": [], "reap_count": 99, "keep_count": 0},
    )

    result = reap_leases(
        now_ms=5_000,
        leases=[
            {
                "lease_id": "l1",
                "holder_cid": "c1",
                "pid": 100,
                "expires_at_ms": 9_000,
                "status": "active",
                "pid_alive": True,
            }
        ],
    )

    assert result["backend"] == "python_fallback"
    assert result["keep_count"] == 1
    assert result["reap_count"] == 0
