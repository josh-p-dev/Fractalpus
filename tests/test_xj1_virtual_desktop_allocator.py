"""Behavioral tests for VirtualDesktopAllocator and SeatPoolScheduler integration."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler
from fractalpus.desktop_pool.virtual_desktop_allocator import (
    VALID_TRANSITIONS,
    DesktopBackendResult,
    DesktopState,
    NoopVirtualDesktopBackend,
    VirtualDesktopAllocator,
)
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    MachineHeadroomSample,
)


class _FailingCreateBackend:
    """Backend that raises during desktop creation."""

    backend_kind: str = "failing_create_test"

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        raise RuntimeError(f"backend create failed for desktop {desktop_index} ({name})")

    def destroy_desktop(self, desktop_id: str) -> bool:
        return False

    def list_desktops(self) -> tuple[str, ...]:
        return ()


class _ErrorResultBackend:
    """Backend that returns a DesktopBackendResult containing an error."""

    backend_kind: str = "error_result_test"

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        return DesktopBackendResult(
            desktop_id=f"err-desktop-{desktop_index}",
            os_desktop_created=False,
            backend_kind=self.backend_kind,
            name=name,
            error="hdesk_quota_unavailable",
        )

    def destroy_desktop(self, desktop_id: str) -> bool:
        return False

    def list_desktops(self) -> tuple[str, ...]:
        return ()


def _healthy_headroom_broker(tmp_path: Path) -> CrossProjectHeadroomBroker:
    return CrossProjectHeadroomBroker(
        state_file=tmp_path / "headroom_broker_state.json",
        headroom_sampler=lambda windows: MachineHeadroomSample(
            cpu_pct=15.0,
            ram_pct=25.0,
            ram_available_mb=16384.0,
            ram_total_mb=32768.0,
            source="test_sampler",
            timestamp=1_700_000_000.0,
            active_429_windows=tuple(windows),
        ),
    )


def test_lifecycle_state_machine_and_honest_provenance() -> None:
    """ALLOCATING -> BOUND -> ACTIVE -> RELEASING -> RELEASED with honest provenance."""
    assert DesktopState.BOUND in VALID_TRANSITIONS[DesktopState.ALLOCATING]
    assert DesktopState.ACTIVE in VALID_TRANSITIONS[DesktopState.BOUND]
    assert DesktopState.RELEASING in VALID_TRANSITIONS[DesktopState.ACTIVE]
    assert DesktopState.RELEASED in VALID_TRANSITIONS[DesktopState.RELEASING]
    assert VALID_TRANSITIONS[DesktopState.RELEASED] == frozenset()
    assert VALID_TRANSITIONS[DesktopState.FAILED] == frozenset()

    backend = NoopVirtualDesktopBackend()
    allocator = VirtualDesktopAllocator(backend=backend)
    res = allocator.allocate(seat_id="seat-a", agent_id="agent-a")
    assert res.ok is True
    assert res.admitted is True
    assert res.allocation is not None

    alloc = res.allocation
    assert alloc.state is DesktopState.BOUND
    assert alloc.backend_kind == "noop_in_memory"
    assert alloc.os_desktop_created is False
    assert alloc.desktop_index >= 2
    assert alloc.desktop_id in backend.list_desktops()

    active = allocator.activate(
        alloc.desktop_id, epoch=alloc.epoch, lease_token=alloc.lease_token
    )
    assert active.state is DesktopState.ACTIVE
    assert active.os_desktop_created is False

    rel = allocator.release(
        alloc.desktop_id, epoch=alloc.epoch, lease_token=alloc.lease_token
    )
    assert rel["ok"] is True
    assert rel["already_released"] is False
    assert rel["state"] == DesktopState.RELEASED.value
    assert alloc.desktop_id not in backend.list_desktops()

    stored = allocator.get_allocation(alloc.desktop_id)
    assert stored is not None
    assert stored.state is DesktopState.RELEASED
    assert stored.released_at is not None


@pytest.mark.parametrize("bad_index", [1, 0, -1])
def test_desktop_1_and_non_isolated_indices_refused(bad_index: int) -> None:
    """Desktop 1, 0, and negative indices are rejected."""
    allocator = VirtualDesktopAllocator()
    res = allocator.allocate(
        seat_id=f"seat-bad-{bad_index}",
        agent_id="agent-bad",
        requested_desktop_index=bad_index,
    )
    assert res.ok is False
    assert res.admitted is False
    assert res.action == "deny"
    assert res.reason == "desktop_1_forbidden"
    assert res.allocation is None


@pytest.mark.parametrize("bad_uri", ["hdesk://desktop-1", "winsta0/default", "default"])
def test_forbidden_hdesk_uris_refused(bad_uri: str) -> None:
    """Forbidden desktop URIs targeting Desktop 1 or default desktop are rejected."""
    allocator = VirtualDesktopAllocator()
    res = allocator.allocate(
        seat_id="seat-uri-bad",
        agent_id="agent-bad",
        requested_hdesk_uri=bad_uri,
    )
    assert res.ok is False
    assert res.admitted is False
    assert res.action == "deny"
    assert res.reason == "desktop_1_forbidden"
    assert res.allocation is None


def test_double_release_and_unknown_release_are_idempotent() -> None:
    """Releasing the same desktop twice or an unknown ID succeeds idempotently."""
    allocator = VirtualDesktopAllocator()
    res = allocator.allocate(seat_id="seat-idem", agent_id="agent-idem")
    assert res.allocation is not None
    desktop_id = res.allocation.desktop_id

    first = allocator.release(desktop_id)
    assert first["ok"] is True
    assert first["already_released"] is False

    second = allocator.release(desktop_id)
    assert second["ok"] is True
    assert second["already_released"] is True
    assert second["state"] == DesktopState.RELEASED.value

    unknown = allocator.release("does-not-exist")
    assert unknown["ok"] is True
    assert unknown["already_released"] is True


def test_orphan_detection_reap_and_context_manager_teardown() -> None:
    """find_orphans/reap_orphans clean stale seats and __exit__ tears down on error."""
    allocator = VirtualDesktopAllocator()
    r1 = allocator.allocate(seat_id="seat-live", agent_id="a1")
    r2 = allocator.allocate(seat_id="seat-orphan", agent_id="a2")
    assert r1.allocation is not None and r2.allocation is not None

    orphans = allocator.find_orphans({"seat-live"})
    assert len(orphans) == 1
    assert orphans[0].seat_id == "seat-orphan"

    reaped = allocator.reap_orphans({"seat-live"})
    assert reaped["ok"] is True
    assert reaped["reaped_count"] == 1
    assert reaped["released_desktop_ids"] == [r2.allocation.desktop_id]
    assert len(allocator.active_allocations()) == 1

    with pytest.raises(RuntimeError, match="boom"), VirtualDesktopAllocator() as ctx_alloc:
        c1 = ctx_alloc.allocate(seat_id="seat-ctx-1", agent_id="c1")
        c2 = ctx_alloc.allocate(seat_id="seat-ctx-2", agent_id="c2")
        assert c1.allocation is not None and c2.allocation is not None
        assert len(ctx_alloc.active_allocations()) == 2
        raise RuntimeError("boom")

    assert len(ctx_alloc.active_allocations()) == 0


def test_monotonic_epoch_fencing_and_lease_token_validation() -> None:
    """Epochs strictly increase; stale epoch or wrong lease_token is rejected."""
    allocator = VirtualDesktopAllocator()
    r1 = allocator.allocate(seat_id="seat-1", agent_id="a1")
    r2 = allocator.allocate(seat_id="seat-2", agent_id="a2")
    assert r1.allocation is not None and r2.allocation is not None
    assert r2.allocation.epoch > r1.allocation.epoch

    a1 = r1.allocation
    with pytest.raises(ValueError, match="Stale epoch"):
        allocator.activate(a1.desktop_id, epoch=a1.epoch + 99, lease_token=a1.lease_token)
    with pytest.raises(ValueError, match="Invalid lease_token"):
        allocator.activate(a1.desktop_id, epoch=a1.epoch, lease_token="wrong-token")

    bad_epoch_rel = allocator.release(
        a1.desktop_id, epoch=a1.epoch + 99, lease_token=a1.lease_token
    )
    assert bad_epoch_rel["ok"] is False
    assert bad_epoch_rel["reason"] == "stale_epoch"

    bad_token_rel = allocator.release(
        a1.desktop_id, epoch=a1.epoch, lease_token="wrong-token"
    )
    assert bad_token_rel["ok"] is False
    assert bad_token_rel["reason"] == "invalid_lease_token"

    # Allocation remains live after rejected fencing attempts
    assert len(allocator.active_allocations()) == 2


def test_one_seat_per_desktop_and_one_desktop_per_seat() -> None:
    """Duplicate seat_id or occupied desktop_index is rejected cleanly."""
    allocator = VirtualDesktopAllocator()
    first = allocator.allocate(
        seat_id="seat-uniq", agent_id="a1", requested_desktop_index=4
    )
    assert first.ok is True and first.admitted is True

    dup_seat = allocator.allocate(
        seat_id="seat-uniq", agent_id="a1", requested_desktop_index=5
    )
    assert dup_seat.ok is False
    assert dup_seat.admitted is False
    assert dup_seat.reason == "seat_already_allocated"

    dup_index = allocator.allocate(
        seat_id="seat-other", agent_id="a2", requested_desktop_index=4
    )
    assert dup_index.ok is False
    assert dup_index.admitted is False
    assert dup_index.reason == "desktop_already_allocated"


def test_real_pressure_backpressure_without_invented_caps() -> None:
    """RAM/CPU/429 backpressure throttles/backs off while healthy headroom scales freely."""
    allocator = VirtualDesktopAllocator()

    high_ram = allocator.allocate(
        seat_id="seat-ram", agent_id="a1", ram_used_pct=96.0
    )
    assert high_ram.admitted is False
    assert high_ram.action == "throttle"

    high_cpu = allocator.allocate(
        seat_id="seat-cpu", agent_id="a2", cpu_used_pct=96.0
    )
    assert high_cpu.admitted is False
    assert high_cpu.action == "throttle"

    rate_lim = allocator.allocate(
        seat_id="seat-429",
        agent_id="a3",
        rate_limited=True,
        retry_after_ms=5000,
    )
    assert rate_lim.admitted is False
    assert rate_lim.action == "backoff"
    assert rate_lim.retry_after_seconds >= 5.0

    # Healthy headroom allows allocating multiple isolated desktops with no invented cap
    for idx in range(6):
        res = allocator.allocate(
            seat_id=f"seat-healthy-{idx}",
            agent_id=f"agent-healthy-{idx}",
            ram_used_pct=20.0,
            cpu_used_pct=10.0,
        )
        assert res.ok is True
        assert res.admitted is True
    assert len(allocator.active_allocations()) == 6


def test_backend_failure_sets_failed_state_without_active_lease() -> None:
    """Custom failing backends transition to FAILED and leave zero active leases."""
    exc_alloc = VirtualDesktopAllocator(backend=_FailingCreateBackend())
    r_exc = exc_alloc.allocate(seat_id="seat-fail-exc", agent_id="a1")
    assert r_exc.ok is False
    assert r_exc.admitted is False
    assert r_exc.allocation is not None
    assert r_exc.allocation.state is DesktopState.FAILED
    assert len(exc_alloc.active_allocations()) == 0

    err_alloc = VirtualDesktopAllocator(backend=_ErrorResultBackend())
    r_err = err_alloc.allocate(seat_id="seat-fail-err", agent_id="a2")
    assert r_err.ok is False
    assert r_err.admitted is False
    assert r_err.allocation is not None
    assert r_err.allocation.state is DesktopState.FAILED
    assert r_err.reason == "hdesk_quota_unavailable"
    assert len(err_alloc.active_allocations()) == 0


def test_seat_pool_scheduler_binds_and_releases_virtual_desktops(tmp_path: Path) -> None:
    """SeatPoolScheduler binds desktops on acquire and releases on release/teardown."""
    allocator = VirtualDesktopAllocator()
    scheduler = SeatPoolScheduler(
        headroom_broker=_healthy_headroom_broker(tmp_path),
        use_native_broker=False,
        virtual_desktop_allocator=allocator,
    )

    s1 = scheduler.acquire_seat("agent-1")
    s2 = scheduler.acquire_seat("agent-2")
    assert s1.ok is True and s1.admitted is True and s1.lease is not None
    assert s2.ok is True and s2.admitted is True and s2.lease is not None
    assert len(allocator.active_allocations()) == 2

    rel1 = scheduler.release_seat(s1.lease.seat_id)
    assert rel1["ok"] is True
    assert rel1["released_count"] == 1
    assert len(allocator.active_allocations()) == 1
    assert allocator.active_allocations()[0].seat_id == s2.lease.seat_id

    teardown = scheduler.teardown_all()
    assert teardown["ok"] is True
    assert teardown["released_count"] == 1
    assert len(allocator.active_allocations()) == 0
