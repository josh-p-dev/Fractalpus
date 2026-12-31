"""Behavioral tests for DP-1 Disjoint Seat-Pool Scheduler & HDESK/Chrome-Profile Lease Coordinator."""

from __future__ import annotations

from pathlib import Path

from fractalpus.desktop_pool import (
    DESKTOP_1_FORBIDDEN_INDEX,
    FIRST_ISOLATED_DESKTOP_INDEX,
    PoolSnapshot,
    SeatAcquireResult,
    SeatLease,
    SeatPoolScheduler,
)
from fractalpus.mcp_server.gen3_organs import desktop_pool_seat_scheduler_organ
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
) -> tuple[SeatPoolScheduler, CrossProjectHeadroomBroker]:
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
        workspace="test_desktop_pool",
        use_native_broker=False,
        clock=_clock,
    )
    return scheduler, broker


def test_disjoint_150_plus_seats_zero_collisions_and_clean_release(tmp_path: Path) -> None:
    """Acquire 150 concurrent seats with zero HDESK or Chrome-profile collisions and no static cap."""
    scheduler, _broker = _make_scheduler(tmp_path, cpu_pct=18.0, ram_pct=25.0)
    seat_count = 150
    leases: list[SeatLease] = []

    for idx in range(seat_count):
        res = scheduler.acquire_seat(f"agent-{idx:03d}")
        assert isinstance(res, SeatAcquireResult)
        assert res.ok is True
        assert res.admitted is True
        assert res.action == "admit"
        assert res.lease is not None
        assert res.lease.desktop_index >= FIRST_ISOLATED_DESKTOP_INDEX
        assert res.lease.desktop_index != DESKTOP_1_FORBIDDEN_INDEX
        leases.append(res.lease)

    desktop_indices = {lease.desktop_index for lease in leases}
    hdesk_uris = {lease.hdesk_uri for lease in leases}
    chrome_profiles = {lease.chrome_profile_path for lease in leases}

    assert len(desktop_indices) == seat_count
    assert len(hdesk_uris) == seat_count
    assert len(chrome_profiles) == seat_count
    assert DESKTOP_1_FORBIDDEN_INDEX not in desktop_indices

    snap = scheduler.pool_snapshot()
    assert isinstance(snap, PoolSnapshot)
    assert snap.active_seat_count == seat_count
    assert snap.desktop_1_protected is True
    assert snap.headroom_snapshot["total_active_leases"] == seat_count

    # Release all seats and verify clean state
    for lease in leases:
        rel = scheduler.release_seat(lease.seat_id)
        assert rel["ok"] is True
        assert rel["released_count"] == 1

    final_snap = scheduler.pool_snapshot()
    assert final_snap.active_seat_count == 0
    assert final_snap.headroom_snapshot["total_active_leases"] == 0


def test_explicit_hdesk_and_profile_collision_rejected_without_headroom_leak(
    tmp_path: Path,
) -> None:
    """Conflicting HDESK or Chrome-profile requests are rejected by lease_broker_bridge."""
    scheduler, _broker = _make_scheduler(tmp_path)
    custom_profile = str(tmp_path / "isolated_profiles" / "shared-seat-profile")

    first = scheduler.acquire_seat(
        "agent-alpha",
        requested_desktop_index=7,
        requested_chrome_profile=custom_profile,
    )
    assert first.ok is True
    assert first.admitted is True
    assert first.lease is not None

    # Colliding HDESK desktop index
    dup_hdesk = scheduler.acquire_seat("agent-beta", requested_desktop_index=7)
    assert dup_hdesk.ok is False
    assert dup_hdesk.admitted is False
    assert dup_hdesk.action == "reject"
    assert len(dup_hdesk.conflicts) >= 1

    # Colliding Chrome profile subtree
    dup_profile = scheduler.acquire_seat(
        "agent-gamma",
        requested_desktop_index=8,
        requested_chrome_profile=f"{custom_profile}/nested",
    )
    assert dup_profile.ok is False
    assert dup_profile.admitted is False
    assert dup_profile.action == "reject"
    assert len(dup_profile.conflicts) >= 1

    # Headroom lease count must stay at 1 (no leaked headroom leases on conflict)
    snap = scheduler.pool_snapshot()
    assert snap.active_seat_count == 1
    assert snap.headroom_snapshot["total_active_leases"] == 1


def test_headroom_backpressure_pace_and_defer_and_429(tmp_path: Path) -> None:
    """Moderate/high OS pressure and 429 Retry-After windows drive pace/defer without static caps."""
    # Moderate pressure -> pace
    pace_scheduler, _ = _make_scheduler(tmp_path / "pace", cpu_pct=72.0, ram_pct=40.0)
    pace_res = pace_scheduler.acquire_seat("agent-pace")
    assert pace_res.ok is True
    assert pace_res.admitted is False
    assert pace_res.action == "pace"
    assert pace_res.retry_after_seconds > 0.0
    assert pace_res.lease is None

    # High pressure -> defer_with_retry_after
    defer_scheduler, _ = _make_scheduler(tmp_path / "defer", cpu_pct=30.0, ram_pct=88.0)
    defer_res = defer_scheduler.acquire_seat("agent-defer")
    assert defer_res.ok is True
    assert defer_res.admitted is False
    assert defer_res.action == "defer_with_retry_after"
    assert defer_res.retry_after_seconds > 0.0
    assert defer_res.lease is None

    # Shared HTTP 429 Retry-After window -> defer_with_retry_after
    rl_scheduler, rl_broker = _make_scheduler(tmp_path / "rl", cpu_pct=15.0, ram_pct=20.0)
    rl_broker.record_rate_limit("gemini", retry_after_seconds=12.5, workspace="other_ws")
    rl_res = rl_scheduler.acquire_seat("agent-rl", provider="gemini")
    assert rl_res.ok is True
    assert rl_res.admitted is False
    assert rl_res.action == "defer_with_retry_after"
    assert rl_res.retry_after_seconds >= 12.0
    assert "rate_limit_429" in rl_res.reason


def test_desktop_1_and_default_chrome_profile_strictly_excluded(tmp_path: Path) -> None:
    """Desktop-1 and user-default Chrome profiles are unconditionally rejected."""
    scheduler, _ = _make_scheduler(tmp_path)

    for bad_idx in (0, 1, -3):
        res = scheduler.acquire_seat("agent-bad-idx", requested_desktop_index=bad_idx)
        assert res.ok is False
        assert res.admitted is False
        assert res.action == "reject"

    for bad_uri in ("Default", "desktop-1", "hdesk://desktop-1", "hdesk://default"):
        res = scheduler.acquire_seat("agent-bad-uri", requested_hdesk_uri=bad_uri)
        assert res.ok is False
        assert res.admitted is False
        assert res.reason == "desktop_1_forbidden"

    synthetic_default_profile = "synthetic/Google/Chrome/User Data/Default"
    synthetic_root_profile = "synthetic/Google/Chrome/User Data"
    for bad_profile in (synthetic_default_profile, synthetic_root_profile, "Default"):
        res = scheduler.acquire_seat("agent-bad-prof", requested_chrome_profile=bad_profile)
        assert res.ok is False
        assert res.admitted is False
        assert res.reason == "default_chrome_profile_forbidden"

    # Auto-allocation starts at Desktop 2
    ok_res = scheduler.acquire_seat("agent-ok")
    assert ok_res.admitted is True
    assert ok_res.lease is not None
    assert ok_res.lease.desktop_index == FIRST_ISOLATED_DESKTOP_INDEX


def test_gen3_organ_entrypoint_dispatch(tmp_path: Path) -> None:
    """Live Gen-3 organ dispatches status, acquire, snapshot, and release against SeatPoolScheduler."""
    session_id = "test_organ_session"

    status_resp = desktop_pool_seat_scheduler_organ.handle(
        {"action": "status", "session_id": session_id, "reset": True},
        tmp_path,
    )
    assert status_resp["ok"] is True
    assert status_resp["organ"] == "desktop_pool_seat_scheduler"
    assert status_resp["snapshot"]["active_seat_count"] == 0
    assert status_resp["snapshot"]["desktop_1_protected"] is True

    # Desktop-1 rejection flows through the organ
    reject_resp = desktop_pool_seat_scheduler_organ.handle(
        {
            "action": "acquire",
            "session_id": session_id,
            "agent_id": "organ-agent-1",
            "requested_desktop_index": 1,
        },
        tmp_path,
    )
    assert reject_resp["ok"] is False
    assert reject_resp["result"]["reason"] == "desktop_1_forbidden"

    # Unknown action returns structured error
    bad_action = desktop_pool_seat_scheduler_organ.handle(
        {"action": "nonexistent", "session_id": session_id},
        tmp_path,
    )
    assert bad_action["ok"] is False
    assert "Unknown" in bad_action["error"]

    # Release missing seat returns clean 0-count receipt
    rel_resp = desktop_pool_seat_scheduler_organ.handle(
        {"action": "release", "session_id": session_id, "agent_id": "nobody"},
        tmp_path,
    )
    assert rel_resp["ok"] is True
    assert rel_resp["receipt"]["released_count"] == 0
