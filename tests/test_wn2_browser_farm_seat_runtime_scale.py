"""Scale, concurrency, backpressure, and leak-free teardown tests for BrowserFarm & SeatRuntime."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path
from unittest import mock

import pytest

from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    BrowserFarmError,
    CanonLawViolationError,
    HeadroomSnapshot,
    TabGroupSpec,
)
from fractalpus.ghost_hands.seat_runtime import (
    NativeWindowsVirtualDesktopSeat,
    SeatRuntimeManager,
)


def test_browser_farm_concurrent_provision_and_release_no_leaks(tmp_path: Path) -> None:
    """Concurrent multi-session acquire/release leaves zero active leases or leaked dirs."""
    farm = BrowserFarm(profiles_root=tmp_path / "profiles")

    def _worker(idx: int) -> str:
        lease = farm.provision_profile(f"agent-{idx}")
        farm.open_tab_group(
            lease.lease_id,
            TabGroupSpec(tab_group_id=f"tg-{idx}", title=f"Tab {idx}"),
        )
        receipt = farm.release_profile(lease.lease_id, cleanup_dir=True)
        assert receipt["ok"] is True
        assert receipt["released"] is True
        return lease.lease_id

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        lease_ids = list(pool.map(_worker, range(24)))

    assert len(set(lease_ids)) == 24
    status = farm.status()
    assert status["active_count"] == 0
    assert status["total_provisioned"] == 24
    assert status["total_released"] == 24
    assert list((tmp_path / "profiles").glob("lease_*")) == []


def test_browser_farm_partial_init_failure_cleans_dir(tmp_path: Path) -> None:
    """If marker write fails during provision_profile, the profile dir is removed."""
    profiles_root = tmp_path / "profiles"
    farm = BrowserFarm(profiles_root=profiles_root)

    with (
        mock.patch.object(Path, "write_text", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        farm.provision_profile("failing-agent")

    assert farm.status()["active_count"] == 0
    assert farm.status()["total_provisioned"] == 0
    assert list(profiles_root.glob("lease_*")) == []


def test_browser_farm_idempotent_release_and_teardown(tmp_path: Path) -> None:
    """Repeated release_profile and teardown_all calls are idempotent and don't double-count."""
    farm = BrowserFarm(profiles_root=tmp_path / "profiles")
    lease = farm.provision_profile("agent-idem")

    first = farm.release_profile(lease.lease_id, cleanup_dir=True)
    second = farm.release_profile(lease.lease_id, cleanup_dir=True)
    teardown = farm.teardown_all(cleanup_dir=True)

    assert first["released"] is True
    assert second["released"] is True
    assert teardown["ok"] is True
    assert teardown["released_count"] == 0
    assert farm.status()["total_released"] == 1
    with pytest.raises(BrowserFarmError, match="inactive"):
        farm.send_hardware_action(lease.lease_id, "key_press", {"key": "Return"})


def test_browser_farm_backpressure_rate_limit_and_headroom(tmp_path: Path) -> None:
    """Admission responds to HTTP 429 Retry-After and live headroom without static caps."""
    farm = BrowserFarm(profiles_root=tmp_path / "profiles")
    fake_headroom = HeadroomSnapshot(
        free_ram_mb=1024.0,
        total_ram_mb=4096.0,
        cpu_count=8,
        cpu_load_pct=25.0,
        per_browser_ram_mb=256.0,
        recommended_concurrency=3,
        source="test_stub",
    )

    with mock.patch(
        "fractalpus.ghost_hands.browser_farm.probe_browser_headroom",
        return_value=fake_headroom,
    ):
        ok_admit = farm.check_admission(now=100.0)
        assert ok_admit["admitted"] is True
        assert ok_admit["reason"] == "within_live_headroom"

        farm.record_rate_limit(15.0, now=100.0)
        limited = farm.check_admission(now=105.0)
        assert limited["admitted"] is False
        assert limited["reason"] == "rate_limited_retry_after"
        assert limited["retry_after_seconds"] == pytest.approx(10.0)

        for idx in range(3):
            farm.provision_profile(f"agent-hp-{idx}")
        pressure = farm.check_admission(now=120.0)
        assert pressure["admitted"] is False
        assert pressure["reason"] == "headroom_pressure"

    farm.teardown_all(cleanup_dir=True)


def test_browser_farm_canon_law_blocks_hollowing(tmp_path: Path) -> None:
    """Canon Law 1 blocks forbidden CDP/hollowing actions and records violations."""
    farm = BrowserFarm(profiles_root=tmp_path / "profiles")
    lease = farm.provision_profile("agent-canon")
    try:
        with pytest.raises(CanonLawViolationError):
            farm.send_hardware_action(lease.lease_id, "runtime.evaluate", {"expr": "1+1"})
        with pytest.raises(CanonLawViolationError):
            farm.launch_browser(
                lease.lease_id,
                dry_run=True,
                extra_args=["--remote-debugging-port=9222"],
            )
        assert farm.status()["violation_count"] == 2
    finally:
        farm.teardown_all(cleanup_dir=True)


def test_seat_runtime_concurrent_lease_and_exception_teardown() -> None:
    """Concurrent acquire_lease binds owner/ttl atomically and releases cleanly on exception."""
    mgr = SeatRuntimeManager()

    def _worker(idx: int) -> tuple[str, float | None]:
        with mgr.lease(
            NativeWindowsVirtualDesktopSeat.surface_kind,
            owner_id=f"owner-{idx}",
            ttl_seconds=30.0,
            desktop_index=2,
        ) as seat:
            lease = mgr.get_lease(seat.seat_id)
            assert lease is not None
            return (lease.owner_id, lease.ttl_seconds)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_worker, range(24)))

    assert len(results) == 24
    assert all(ttl == 30.0 for _, ttl in results)
    assert mgr.list_seats() == []

    # Exception inside lease context still releases the seat.
    leaked_seat_id: str | None = None
    with (
        pytest.raises(RuntimeError, match="boom"),
        mgr.lease(
            NativeWindowsVirtualDesktopSeat.surface_kind,
            owner_id="crash-owner",
            desktop_index=2,
        ) as seat,
    ):
        leaked_seat_id = seat.seat_id
        raise RuntimeError("boom")

    assert leaked_seat_id is not None
    assert mgr.get_seat(leaked_seat_id) is None
    assert mgr.get_lease(leaked_seat_id) is None
    assert mgr.release_seat(leaked_seat_id) is False
