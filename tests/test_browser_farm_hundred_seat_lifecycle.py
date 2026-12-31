"""Behavioral lifecycle tests for 100+ seat parallel private Chrome profile pool."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.desktop_pool.pool_telemetry_guard import DesktopPoolTelemetryGuard
from fractalpus.desktop_pool.seat_scheduler import SeatPoolScheduler
from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    CanonLawViolationError,
    HeadroomSnapshot,
)


def _fake_headroom(recommended: int = 128) -> HeadroomSnapshot:
    return HeadroomSnapshot(
        free_ram_mb=32768.0,
        total_ram_mb=65536.0,
        cpu_count=16,
        cpu_load_pct=15.0,
        per_browser_ram_mb=256.0,
        recommended_concurrency=recommended,
        source="test_stub",
    )


def test_hundred_plus_concurrent_provisions_and_leak_free_teardown(tmp_path: Path) -> None:
    seat_count = 120
    profiles_root = tmp_path / "profiles"

    with BrowserFarm(profiles_root=profiles_root) as farm:
        with ThreadPoolExecutor(max_workers=16) as pool:
            leases = list(
                pool.map(lambda i: farm.provision_profile(f"agent-{i}"), range(seat_count))
            )

        assert len(leases) == seat_count
        assert len({lease.lease_id for lease in leases}) == seat_count
        status = farm.status()
        assert status["active_count"] == seat_count
        assert status["total_provisioned"] == seat_count
        assert status["total_released"] == 0

        # Context manager exit invokes teardown_all(cleanup_dir=True)
        for lease in leases:
            assert Path(lease.user_data_dir).is_dir()

    status_after = farm.status()
    assert status_after["active_count"] == 0
    assert status_after["total_released"] == seat_count
    remaining = [p for p in profiles_root.iterdir() if p.is_dir()]
    assert remaining == []


def test_dynamic_headroom_and_429_retry_after_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    farm = BrowserFarm(profiles_root=tmp_path / "profiles")
    monkeypatch.setattr(
        "fractalpus.ghost_hands.browser_farm.probe_browser_headroom",
        lambda per_browser_ram_mb=256.0: _fake_headroom(recommended=2),
    )

    adm_0 = farm.check_admission(now=100.0)
    assert adm_0["admitted"] is True
    assert adm_0["reason"] == "within_live_headroom"

    # Trigger dynamic 429 Retry-After window
    farm.record_rate_limit(15.0, now=100.0)
    adm_rl = farm.check_admission(now=105.0)
    assert adm_rl["admitted"] is False
    assert adm_rl["reason"] == "rate_limited_retry_after"
    assert adm_rl["retry_after_seconds"] == pytest.approx(10.0)

    # After Retry-After expires, headroom allows admission again
    adm_ok = farm.check_admission(now=116.0)
    assert adm_ok["admitted"] is True

    # Provision up to live headroom; next request sees headroom_pressure (not an invented cap)
    farm.provision_profile("s1")
    farm.provision_profile("s2")
    adm_full = farm.check_admission(now=116.0)
    assert adm_full["admitted"] is False
    assert adm_full["reason"] == "headroom_pressure"

    farm.teardown_all(cleanup_dir=True)


def test_orphan_pid_and_disk_profile_reaper(tmp_path: Path) -> None:
    profiles_root = tmp_path / "profiles"
    farm = BrowserFarm(profiles_root=profiles_root)

    # 1. Tracked lease with dead numeric PID
    dead_lease = farm.provision_profile("dead-agent")
    dead_lease.pid = 424242

    # 2. Tracked lease with live numeric PID
    live_lease = farm.provision_profile("live-agent")
    live_lease.pid = 111111

    # 3. Tracked lease with exited Popen handle
    exited_lease = farm.provision_profile("exited-agent")
    farm._processes[exited_lease.lease_id] = SimpleNamespace(  # type: ignore[assignment]
        pid=333333,
        poll=lambda: 1,
        terminate=lambda: None,
        wait=lambda timeout=None: 1,
    )

    # 4. Disk-only orphan with dead PID
    dead_disk = profiles_root / "lease_orphan_dead"
    dead_disk.mkdir(parents=True)
    (dead_disk / "ghost_hands_lease.json").write_text(
        json.dumps({"pid": 555555}), encoding="utf-8"
    )

    # 5. Disk-only orphan with live PID (must be skipped!)
    live_disk = profiles_root / "lease_orphan_live"
    live_disk.mkdir(parents=True)
    (live_disk / "ghost_hands_lease.json").write_text(
        json.dumps({"pid": 777777}), encoding="utf-8"
    )

    # 6. Disk-only orphan with no marker
    bare_disk = profiles_root / "lease_orphan_bare"
    bare_disk.mkdir(parents=True)

    live_pids = {111111, 777777}
    reap = farm.reap_orphans(
        cleanup_dirs=True,
        pid_alive_fn=lambda pid: pid in live_pids,
    )
    assert reap["ok"] is True
    assert set(reap["reaped_lease_ids"]) == {dead_lease.lease_id, exited_lease.lease_id}
    assert set(reap["reaped_disk_dirs"]) == {"lease_orphan_dead", "lease_orphan_bare"}
    assert reap["skipped_live_disk_dirs"] == ["lease_orphan_live"]
    assert not dead_disk.exists()
    assert not bare_disk.exists()
    assert live_disk.exists()
    assert farm.status()["active_count"] == 1
    assert farm.status()["total_reaped"] == 4

    farm.teardown_all(cleanup_dir=True)


def test_canon_law_1_blocks_cdp_and_js_inject(tmp_path: Path) -> None:
    with BrowserFarm(profiles_root=tmp_path / "profiles") as farm:
        lease = farm.provision_profile("canon-test")
        with pytest.raises(CanonLawViolationError):
            farm.launch_browser(
                lease.lease_id,
                dry_run=True,
                extra_args=("--remote-debugging-port=9222",),
            )
        with pytest.raises(CanonLawViolationError):
            farm.send_hardware_action(
                lease.lease_id,
                "runtime.evaluate",
                {"expression": "1+1"},
            )


def test_seat_scheduler_hundred_seat_lifecycle_and_teardown(tmp_path: Path) -> None:
    now_ref = [1000.0]
    alive_pids: set[int] = set()

    class _AllowBroker:
        def __init__(self) -> None:
            self.active: set[str] = set()

        def request_admission(self, **kwargs: object) -> SimpleNamespace:
            lid = f"hr-{len(self.active) + 1}-{now_ref[0]}"
            self.active.add(lid)
            return SimpleNamespace(
                admitted=True,
                action="admit",
                reason="ok",
                retry_after_seconds=0.0,
                lease_id=lid,
            )

        def release_lease(self, lease_id: str) -> None:
            self.active.discard(lease_id)

        def snapshot_state(self) -> dict[str, object]:
            return {"active": len(self.active)}

    broker = _AllowBroker()
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,  # type: ignore[arg-type]
        profile_root=tmp_path / "sched_profiles",
        use_native_broker=False,
        clock=lambda: now_ref[0],
        pid_alive_fn=lambda pid: pid in alive_pids,
    )

    acquired_ids: list[str] = []
    for i in range(105):
        pid = 20000 + i
        alive_pids.add(pid)
        res = scheduler.acquire_seat(f"agent-{i}", owner_pid=pid)
        assert res.ok and res.admitted and res.lease is not None
        assert res.lease.desktop_index >= 2
        acquired_ids.append(res.lease.seat_id)

    assert scheduler.pool_snapshot().active_seat_count == 105

    # Simulate 5 dead PIDs -> reclaimed automatically
    for i in range(5):
        alive_pids.discard(20000 + i)
    reclaim = scheduler.reclaim_stale_leases()
    assert reclaim["reclaimed_dead_pid_count"] == 5
    assert scheduler.pool_snapshot().active_seat_count == 100

    # Bulk leak-free teardown
    teardown = scheduler.teardown_all()
    assert teardown["ok"] is True
    assert teardown["released_count"] == 100
    assert teardown["active_seat_count"] == 0
    assert len(broker.active) == 0


def test_telemetry_guard_remove_seat_prevents_leak() -> None:
    guard = DesktopPoolTelemetryGuard()
    guard.record_seat(seat_id="s-1", desktop_id="desktop-2")
    guard.record_seat(seat_id="s-2", desktop_id="desktop-3")
    assert guard.aggregate_telemetry()["total_seats"] == 2
    assert guard.remove_seat("s-1") is True
    assert guard.remove_seat("s-missing") is False
    assert guard.aggregate_telemetry()["total_seats"] == 1
