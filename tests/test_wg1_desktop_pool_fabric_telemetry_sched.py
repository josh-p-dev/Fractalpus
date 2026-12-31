"""Behavioral tests for Desktop Pool scheduling, fabric sync, and telemetry guard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.desktop_pool.fabric_sync_bridge import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DesktopPoolFabricSyncBridge,
    verify_witness_receipt,
)
from fractalpus.desktop_pool.pool_telemetry_guard import (
    CapturePathViolationError,
    DesktopPoolTelemetryGuard,
    is_desktop_one,
    validate_capture_path,
)
from fractalpus.desktop_pool.seat_scheduler import (
    FIRST_ISOLATED_DESKTOP_INDEX,
    SeatPoolScheduler,
)
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    MachineHeadroomSample,
)


class _ManualClock:
    """Deterministic clock for TTL, aging, and retry-after tests."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_sample(
    *,
    cpu_pct: float = 15.0,
    ram_pct: float = 25.0,
    timestamp: float = 1_000.0,
    active_429_windows: tuple[Any, ...] = (),
) -> MachineHeadroomSample:
    return MachineHeadroomSample(
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
        ram_available_mb=12_000.0,
        ram_total_mb=16_000.0,
        source="synthetic",
        timestamp=timestamp,
        active_429_windows=active_429_windows,
    )


def _make_scheduler(
    tmp_path: Path,
    *,
    clock: _ManualClock | None = None,
    cpu_pct: float = 15.0,
    ram_pct: float = 25.0,
    pid_alive_fn: Any = None,
    default_lease_ttl_seconds: float | None = None,
) -> tuple[SeatPoolScheduler, CrossProjectHeadroomBroker, dict[str, float], _ManualClock]:
    manual_clock = clock if clock is not None else _ManualClock()
    load = {"cpu_pct": cpu_pct, "ram_pct": ram_pct}

    def _sample(active_429_windows: Any = ()) -> MachineHeadroomSample:
        return _make_sample(
            cpu_pct=load["cpu_pct"],
            ram_pct=load["ram_pct"],
            timestamp=manual_clock.now,
            active_429_windows=tuple(active_429_windows),
        )

    broker = CrossProjectHeadroomBroker(
        state_file=tmp_path / "headroom_state.json",
        headroom_sampler=_sample,
        clock=manual_clock,
    )
    scheduler = SeatPoolScheduler(
        headroom_broker=broker,
        profile_root=tmp_path / "profiles",
        workspace="wg1-test",
        use_native_broker=False,
        clock=manual_clock,
        pid_alive_fn=pid_alive_fn,
        default_lease_ttl_seconds=default_lease_ttl_seconds,
    )
    return scheduler, broker, load, manual_clock


# ---------------------------------------------------------------------------
# SeatPoolScheduler: multi-seat isolation, fairness, reclamation, backpressure
# ---------------------------------------------------------------------------


def test_scheduler_allocates_disjoint_isolated_seats(tmp_path: Path) -> None:
    scheduler, _broker, _load, _clock = _make_scheduler(tmp_path)

    r1 = scheduler.acquire_seat("agent-alpha")
    r2 = scheduler.acquire_seat("agent-beta")
    r3 = scheduler.acquire_seat("agent-gamma")

    assert r1.ok and r1.admitted and r1.lease is not None
    assert r2.ok and r2.admitted and r2.lease is not None
    assert r3.ok and r3.admitted and r3.lease is not None

    indices = {r1.lease.desktop_index, r2.lease.desktop_index, r3.lease.desktop_index}
    profiles = {
        r1.lease.chrome_profile_path,
        r2.lease.chrome_profile_path,
        r3.lease.chrome_profile_path,
    }
    assert indices == {
        FIRST_ISOLATED_DESKTOP_INDEX,
        FIRST_ISOLATED_DESKTOP_INDEX + 1,
        FIRST_ISOLATED_DESKTOP_INDEX + 2,
    }
    assert len(profiles) == 3

    rel = scheduler.release_seat(r2.lease.seat_id)
    assert rel["ok"] and rel["released_count"] == 1
    assert rel["active_seat_count"] == 2

    # Freed desktop index is reused cleanly on the next acquisition.
    r4 = scheduler.acquire_seat("agent-delta")
    assert r4.ok and r4.admitted and r4.lease is not None
    assert r4.lease.desktop_index == r2.lease.desktop_index


@pytest.mark.parametrize(
    "forbidden_uri",
    ["default", "desktop-1", "hdesk://desktop-1", "winsta0/default", "primary"],
)
def test_scheduler_rejects_desktop_1_and_default_profiles(
    tmp_path: Path,
    forbidden_uri: str,
) -> None:
    scheduler, _broker, _load, _clock = _make_scheduler(tmp_path)

    by_index = scheduler.acquire_seat("agent-a", requested_desktop_index=1)
    assert not by_index.ok and not by_index.admitted
    assert by_index.reason == "desktop_1_forbidden"

    by_uri = scheduler.acquire_seat("agent-a", requested_hdesk_uri=forbidden_uri)
    assert not by_uri.ok and not by_uri.admitted
    assert by_uri.reason == "desktop_1_forbidden"

    bad_profile = "chrome" + "/" + "user data" + "/" + "default"
    by_profile = scheduler.acquire_seat("agent-a", requested_chrome_profile=bad_profile)
    assert not by_profile.ok and not by_profile.admitted
    assert by_profile.reason == "default_chrome_profile_forbidden"


def test_scheduler_fifo_wait_age_fairness_ordering(tmp_path: Path) -> None:
    scheduler, _broker, _load, clock = _make_scheduler(tmp_path)

    scheduler.register_waiter("agent-late")
    clock.advance(5.0)
    scheduler.register_waiter("agent-older", wait_age_seconds=20.0)
    clock.advance(1.0)
    scheduler.register_waiter("agent-newest")

    assert scheduler.next_fair_waiter() == "agent-older"
    metrics = scheduler.fairness_metrics()
    assert metrics["waiting_agent_count"] == 3
    assert metrics["next_fair_waiter"] == "agent-older"
    assert metrics["max_current_wait_age_seconds"] >= 21.0

    acquired = scheduler.acquire_seat("agent-older")
    assert acquired.ok and acquired.admitted and acquired.lease is not None
    assert acquired.lease.wait_age_seconds >= 21.0
    assert scheduler.next_fair_waiter() == "agent-late"


def test_scheduler_reclaims_dead_pid_and_expired_leases(tmp_path: Path) -> None:
    alive_pids = {1001, 1002}
    scheduler, _broker, _load, clock = _make_scheduler(
        tmp_path,
        pid_alive_fn=lambda pid: pid in alive_pids,
        default_lease_ttl_seconds=30.0,
    )

    r_dead = scheduler.acquire_seat("agent-dead", owner_pid=1001)
    r_exp = scheduler.acquire_seat("agent-exp", owner_pid=1002, lease_ttl_seconds=10.0)
    r_keep = scheduler.acquire_seat("agent-keep", owner_pid=1002, lease_ttl_seconds=60.0)

    assert r_dead.lease is not None
    assert r_exp.lease is not None
    assert r_keep.lease is not None

    # Mark PID 1001 dead and advance past agent-exp's TTL.
    alive_pids.discard(1001)
    clock.advance(15.0)

    reclaimed = scheduler.reclaim_stale_leases()
    assert reclaimed["ok"] is True
    assert reclaimed["reclaimed_count"] == 2
    assert reclaimed["reclaimed_dead_pid_count"] == 1
    assert reclaimed["reclaimed_expired_count"] == 1
    assert reclaimed["active_seat_count"] == 1
    assert reclaimed["reasons"][r_dead.lease.seat_id] == "dead_pid"
    assert reclaimed["reasons"][r_exp.lease.seat_id] == "expired_lease"

    fm = scheduler.fairness_metrics()
    assert fm["reclaimed_dead_pid_count"] == 1
    assert fm["reclaimed_expired_count"] == 1
    assert fm["total_reclaimed_leases"] == 2


def test_scheduler_backpressure_ram_cpu_and_429_retry_after(tmp_path: Path) -> None:
    scheduler, broker, load, clock = _make_scheduler(tmp_path)

    # Under healthy headroom, admission succeeds.
    ok_res = scheduler.acquire_seat("agent-ok")
    assert ok_res.ok and ok_res.admitted

    # High RAM triggers deferral with retry-after.
    load["ram_pct"] = 95.0
    ram_res = scheduler.acquire_seat("agent-ram-wait")
    assert ram_res.ok and not ram_res.admitted
    assert ram_res.action == "defer_with_retry_after"
    assert ram_res.retry_after_seconds > 0.0

    # High CPU also defers.
    load["ram_pct"] = 25.0
    load["cpu_pct"] = 96.0
    cpu_res = scheduler.acquire_seat("agent-cpu-wait")
    assert cpu_res.ok and not cpu_res.admitted
    assert cpu_res.action == "defer_with_retry_after"

    # Healthy CPU/RAM but active HTTP 429 Retry-After window defers that provider.
    load["cpu_pct"] = 20.0
    broker.record_rate_limit(
        "openai",
        30.0,
        workspace="wg1-test",
        reason="rate_limit",
    )
    rl_res = scheduler.acquire_seat("agent-429-wait", provider="openai")
    assert rl_res.ok and not rl_res.admitted
    assert rl_res.action == "defer_with_retry_after"
    assert rl_res.retry_after_seconds >= 29.0

    # Once the Retry-After window expires, acquisition succeeds.
    clock.advance(31.0)
    recovered = scheduler.acquire_seat("agent-429-wait", provider="openai")
    assert recovered.ok and recovered.admitted and recovered.lease is not None


# ---------------------------------------------------------------------------
# DesktopPoolFabricSyncBridge: idempotency, staleness, partial invalidation
# ---------------------------------------------------------------------------


def test_fabric_bridge_publish_lookup_and_witness_receipt() -> None:
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)

    bridge.publish_grounding(
        "seat-1",
        "btn-submit",
        (10, 10, 50, 30),
        source="uia",
        label="Submit",
        confidence=1.0,
        cached_at=1_000.0,
    )

    hit_res = bridge.lookup_grounding("seat-2", "btn-submit", now_ts=1_001.0)
    assert hit_res.hit is True
    assert hit_res.evicted_stale is False
    assert hit_res.entry is not None and hit_res.entry.box_id == "btn-submit"
    assert hit_res.freshness_decision is not None
    assert hit_res.freshness_decision.decision == DECISION_HIT_FRESH

    # Repeated lookup by another seat is idempotent and stays a fresh hit.
    hit_res_2 = bridge.lookup_grounding("seat-3", "btn-submit", now_ts=1_002.0)
    assert hit_res_2.hit is True

    metrics = bridge.get_metrics()
    assert metrics.witness_valid is True
    assert verify_witness_receipt(metrics.witness_receipt) is True
    assert metrics.active_seats >= 3


def test_fabric_bridge_evicts_stale_and_recovers_on_republish() -> None:
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)

    bridge.publish_grounding(
        "seat-1",
        "stale-box",
        (0, 0, 40, 40),
        confidence=0.9,
        cached_at=100.0,
    )

    # Far in the future, freshness decay must evict the stale entry.
    stale_res = bridge.lookup_grounding("seat-2", "stale-box", now_ts=100_000.0)
    assert stale_res.hit is False
    assert stale_res.evicted_stale is True
    assert stale_res.freshness_decision is not None
    assert stale_res.freshness_decision.decision == DECISION_EVICT_STALE

    # Subsequent lookup misses cleanly without double-evicting.
    miss_res = bridge.lookup_grounding("seat-2", "stale-box", now_ts=100_001.0)
    assert miss_res.hit is False
    assert miss_res.evicted_stale is False

    # Republishing restores the entry to a healthy fresh state.
    bridge.publish_grounding(
        "seat-2",
        "stale-box",
        (0, 0, 40, 40),
        confidence=1.0,
        cached_at=100_002.0,
    )
    recovered = bridge.lookup_grounding("seat-3", "stale-box", now_ts=100_003.0)
    assert recovered.hit is True
    assert recovered.evicted_stale is False

    metrics = bridge.get_metrics()
    assert metrics.evicted_stale_count == 1
    assert metrics.witness_valid is True


def test_fabric_bridge_partial_dirty_tile_invalidation() -> None:
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)

    bridge.publish_grounding("seat-1", "box-a", (0, 0, 32, 32), cached_at=1_000.0)
    bridge.publish_grounding("seat-1", "box-b", (200, 200, 232, 232), cached_at=1_000.0)

    inv = bridge.invalidate_dirty_tiles(0, 0, 48, 48, reason="ui_update")
    assert "box-a" in inv.invalidated_box_ids
    assert "box-b" not in inv.invalidated_box_ids

    res_a = bridge.lookup_grounding("seat-2", "box-a", now_ts=1_001.0)
    res_b = bridge.lookup_grounding("seat-2", "box-b", now_ts=1_001.0)
    assert res_a.hit is False
    assert res_b.hit is True

    metrics = bridge.get_metrics()
    assert metrics.invalidation_events == 1


# ---------------------------------------------------------------------------
# DesktopPoolTelemetryGuard: health aggregation, Desktop-1 guard, privacy rail
# ---------------------------------------------------------------------------


def test_telemetry_guard_aggregates_health_reclamation_and_yield_receipts() -> None:
    guard = DesktopPoolTelemetryGuard()

    guard.record_seat(
        seat_id="seat-1",
        desktop_id="desktop-2",
        status="healthy",
        actions_completed=12,
        latency_ms=10.0,
        last_heartbeat_ts=100.0,
    )
    guard.record_seat(
        seat_id="seat-2",
        desktop_id="desktop-3",
        status="degraded",
        actions_completed=8,
        latency_ms=30.0,
        last_heartbeat_ts=101.0,
    )
    guard.record_reclamation(dead_pid_count=1, expired_count=2, timestamp=102.0)
    guard.record_fairness_wait(wait_age_seconds=4.0)
    guard.record_fairness_wait(wait_age_seconds=8.0)
    guard.record_human_input_yield(seat_id="seat-1", timestamp=103.0)

    agg = guard.aggregate_telemetry()
    assert agg["overall_status"] == "healthy"
    assert agg["desktop1_compliant"] is True
    assert agg["total_seats"] == 2
    assert agg["healthy_seats"] == 1
    assert agg["total_actions_completed"] == 20
    assert agg["avg_latency_ms"] == 20.0
    assert agg["max_latency_ms"] == 30.0
    assert agg["total_reclaimed_leases"] == 3
    assert agg["fairness_wait_samples"] == 2
    assert agg["fairness_avg_wait_seconds"] == 6.0
    assert agg["human_yield_count"] == 1
    assert agg["focus_steal_count"] == 0

    summary = guard.render_plain_english_summary()
    assert "COMPLIANT" in summary
    assert "1/2 seat(s) healthy" in summary


def test_telemetry_guard_flags_desktop_1_interference() -> None:
    guard = DesktopPoolTelemetryGuard()

    assert is_desktop_one("desktop-1") is True
    assert is_desktop_one("Desktop 1") is True
    assert is_desktop_one("desktop-2") is False

    ev = guard.record_focus_event(
        desktop_id="desktop-1",
        event_type="focus_steal",
        seat_id="seat-9",
        detail="unexpected window activation",
        timestamp=200.0,
    )
    assert ev.is_desktop_one is True
    assert ev.is_interference is True

    agg = guard.aggregate_telemetry()
    assert agg["overall_status"] == "non_compliant"
    assert agg["desktop1_compliant"] is False
    assert agg["focus_steal_count"] == 1
    assert len(agg["alerts"]) == 1
    assert agg["alerts"][0]["code"] == "DESKTOP_1_INTERFERENCE"
    assert "NON-COMPLIANT" in guard.render_plain_english_summary()


def test_telemetry_guard_capture_path_privacy_rail(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    allowed_capture = repo_root / ".ops" / "captures" / "frame.png"
    allowed_capture.parent.mkdir(parents=True)

    resolved = validate_capture_path(allowed_capture, repo_root=repo_root)
    assert resolved == allowed_capture.resolve(strict=False)

    with pytest.raises(CapturePathViolationError) as exc_traversal:
        validate_capture_path(".ops/captures/../secret.png", repo_root=repo_root)
    assert exc_traversal.value.reason == "path_traversal"

    with pytest.raises(CapturePathViolationError) as exc_tracked:
        validate_capture_path(repo_root / "src" / "leak.png", repo_root=repo_root)
    assert exc_tracked.value.reason == "tracked_workspace_path"
