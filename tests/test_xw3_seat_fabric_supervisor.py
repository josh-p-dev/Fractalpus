"""Behavioral tests for XW-3 Live Seat-Fabric Lifecycle Supervisor."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fractalpus.desktop_pool.chrome_profile_pool import ChromeProfilePool
from fractalpus.desktop_pool.fabric_sync_bridge import DesktopPoolFabricSyncBridge
from fractalpus.desktop_pool.seat_fabric_supervisor import (
    BackpressureSignal,
    DirtyTileBroadcastReceipt,
    SeatFabricSupervisor,
)


@dataclass
class _HealthyDecision:
    admitted: bool = True
    action: str = "admit"
    reason: str = "headroom_ok"
    retry_after_seconds: float = 0.0
    lease_id: str | None = None


class _HealthyHeadroomBroker:
    def __init__(self) -> None:
        self._seq = 0
        self.released: list[str] = []

    def request_admission(
        self,
        *,
        workspace: str,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        acquire_lease: bool = True,
    ) -> _HealthyDecision:
        _ = (workspace, provider, wait_age_seconds, acquire_lease)
        self._seq += 1
        return _HealthyDecision(lease_id=f"hl-{self._seq}")

    def release_lease(self, lease_id: str) -> None:
        self.released.append(lease_id)


def _make_pool(tmp_path: Path, **kwargs: object) -> ChromeProfilePool:
    return ChromeProfilePool(
        profile_root=tmp_path / "profiles",
        headroom_broker=_HealthyHeadroomBroker(),  # type: ignore[arg-type]
        **kwargs,  # type: ignore[arg-type]
    )


def _make_frame(
    width: int,
    height: int,
    *,
    fill: int = 12,
    patch_rect: tuple[int, int, int, int] | None = None,
    patch_value: int = 240,
) -> bytes:
    buf = bytearray([fill] * (width * height * 4))
    if patch_rect is not None:
        px, py, pw, ph = patch_rect
        for y in range(py, min(py + ph, height)):
            for x in range(px, min(px + pw, width)):
                offset = (y * width + x) * 4
                buf[offset : offset + 4] = bytes([patch_value, patch_value, patch_value, 255])
    return bytes(buf)


def test_healthy_backpressure_allows_concurrent_seats_without_arbitrary_cap(
    tmp_path: Path,
) -> None:
    pool = _make_pool(tmp_path)
    supervisor = SeatFabricSupervisor(profile_pool=pool)

    healthy = BackpressureSignal(ram_used_ratio=0.35, cpu_used_ratio=0.25)
    for idx in range(12):
        decision, rec = supervisor.acquire_seat(f"seat-{idx}", backpressure=healthy)
        assert decision.admitted is True
        assert decision.action == "admit"
        assert rec is not None
        assert rec.seat_id == f"seat-{idx}"

    snap = supervisor.snapshot()
    assert snap.active_seat_count == 12
    assert snap.admitted_admissions == 12
    assert snap.throttled_admissions == 0

    teardown = supervisor.teardown_all()
    assert teardown["ok"] is True
    assert teardown["released_count"] == 12
    assert supervisor.snapshot().active_seat_count == 0


def test_backpressure_throttles_on_ram_cpu_and_429(tmp_path: Path) -> None:
    pool = _make_pool(tmp_path)
    supervisor = SeatFabricSupervisor(
        profile_pool=pool,
        ram_pressure_threshold=0.85,
        cpu_pressure_threshold=0.90,
        default_retry_after_seconds=4.0,
    )

    ram_decision, ram_rec = supervisor.acquire_seat(
        "seat-ram",
        backpressure=BackpressureSignal(ram_used_ratio=0.91, cpu_used_ratio=0.20),
    )
    assert ram_decision.admitted is False
    assert ram_decision.action == "hold"
    assert ram_decision.reason == "ram_pressure"
    assert ram_decision.retry_after_seconds == 4.0
    assert ram_rec is None

    cpu_decision, cpu_rec = supervisor.acquire_seat(
        "seat-cpu",
        backpressure=BackpressureSignal(ram_used_ratio=0.20, cpu_used_ratio=0.95),
    )
    assert cpu_decision.admitted is False
    assert cpu_decision.action == "hold"
    assert cpu_decision.reason == "cpu_pressure"
    assert cpu_rec is None

    rl_decision, rl_rec = supervisor.acquire_seat(
        "seat-429",
        backpressure=BackpressureSignal(
            ram_used_ratio=0.10,
            cpu_used_ratio=0.10,
            http_429_active=True,
            retry_after_seconds=9.5,
        ),
    )
    assert rl_decision.admitted is False
    assert rl_decision.action == "throttle"
    assert rl_decision.reason == "http_429_backpressure"
    assert rl_decision.retry_after_seconds == 9.5
    assert rl_rec is None

    assert supervisor.snapshot().throttled_admissions == 3


def test_idempotent_double_release_and_crash_safe_teardown(tmp_path: Path) -> None:
    pool = _make_pool(tmp_path)
    supervisor = SeatFabricSupervisor(profile_pool=pool)

    _, rec = supervisor.acquire_seat("seat-1")
    assert rec is not None
    assert Path(rec.profile_dir).exists()

    first = supervisor.release_seat("seat-1")
    second = supervisor.release_seat("seat-1")
    assert first["ok"] is True and first["released"] is True
    assert second["ok"] is True and second["released"] is False
    assert pool.snapshot()["active_lease_count"] == 0


def test_reap_stale_preserves_active_and_tier_b_paused_seats(tmp_path: Path) -> None:
    now = 1000.0
    alive_pids = {101: True, 202: False, 303: False}
    pool = _make_pool(
        tmp_path,
        clock=lambda: now,
        pid_alive_fn=lambda pid: alive_pids.get(pid, False),
    )
    supervisor = SeatFabricSupervisor(
        profile_pool=pool,
        clock=lambda: now,
        pid_alive_fn=lambda pid: alive_pids.get(pid, False),
    )

    _, active_rec = supervisor.acquire_seat("seat-active", owner_pid=101, lease_ttl_seconds=60.0)
    _, dead_rec = supervisor.acquire_seat("seat-dead", owner_pid=202, lease_ttl_seconds=60.0)
    _, paused_rec = supervisor.acquire_seat("seat-paused", owner_pid=303, lease_ttl_seconds=5.0)
    assert active_rec and dead_rec and paused_rec

    pause_res = supervisor.pause_seat_for_tier_b(
        "seat-paused",
        reason="login_mfa_wall",
        category="mfa",
    )
    assert pause_res["ok"] is True

    now = 1020.0
    reap = supervisor.reap_stale(now=now)
    assert reap["ok"] is True
    assert reap["reaped_seat_ids"] == ["seat-dead"]
    assert reap["preserved_tier_b_seat_ids"] == ["seat-paused"]
    assert reap["active_seat_count"] == 2

    snap = supervisor.snapshot()
    assert snap.paused_tier_b_seat_count == 1
    assert {s.seat_id for s in snap.seats} == {"seat-active", "seat-paused"}

    supervisor.teardown_all()


def test_dirty_tile_invalidation_broadcast_and_bridge_wiring(tmp_path: Path) -> None:
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)
    pool = _make_pool(tmp_path)
    supervisor = bridge.create_supervisor(profile_pool=pool)

    bridge_events: list[object] = []
    bridge.register_invalidation_listener(bridge_events.append)

    seat_b_receipts: list[DirtyTileBroadcastReceipt] = []
    supervisor.acquire_seat("seat-a")
    supervisor.acquire_seat("seat-b")
    supervisor.register_invalidation_listener("seat-b", seat_b_receipts.append)

    bridge.publish_grounding(
        "seat-a",
        "left-btn",
        (8, 8, 24, 24),
        source="jev",
        label="Left",
        confidence=0.98,
        cached_at=100.0,
    )
    bridge.publish_grounding(
        "seat-a",
        "right-btn",
        (72, 8, 24, 24),
        source="jev",
        label="Right",
        confidence=0.98,
        cached_at=100.0,
    )

    assert bridge.lookup_grounding("seat-b", "left-btn", now_ts=100.5).hit is True

    receipt = supervisor.broadcast_invalidation(0, 0, 48, 48, reason="left_panel_scroll")
    assert receipt.sequence == 1
    assert receipt.invalidated_box_ids == ("left-btn",)
    assert receipt.notified_seat_ids == ("seat-b",)
    assert len(seat_b_receipts) == 1
    assert len(bridge_events) == 1

    assert bridge.lookup_grounding("seat-b", "left-btn", now_ts=101.0).hit is False
    assert bridge.lookup_grounding("seat-b", "right-btn", now_ts=101.0).hit is True

    pulled = supervisor.pull_invalidation_events("seat-a", since_seq=0)
    assert len(pulled) == 1
    assert pulled[0].sequence == 1

    frame_v1 = _make_frame(128, 64, fill=10)
    supervisor.broadcast_frame_diff(frame_v1, 128, 64, frame_id="f1")
    bridge.publish_grounding(
        "seat-a",
        "right-btn",
        (72, 8, 24, 24),
        source="jev",
        label="Right",
        confidence=0.98,
        cached_at=101.2,
    )
    frame_v2 = _make_frame(128, 64, fill=10, patch_rect=(70, 10, 16, 16), patch_value=245)
    diff_receipt = supervisor.broadcast_frame_diff(frame_v2, 128, 64, frame_id="f2")
    assert diff_receipt.source_op == "frame_diff"
    assert diff_receipt.invalidated_box_ids == ("right-btn",)
    assert bridge.lookup_grounding("seat-b", "right-btn", now_ts=101.5).hit is False

    supervisor.teardown_all()
