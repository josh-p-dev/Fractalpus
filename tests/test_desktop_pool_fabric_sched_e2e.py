"""Behavioral E2E tests for Desktop-Pool fabric_sync, seat_sched, and telemetry_guard.

Covers:
1. Multi-seat fairness and zero invented concurrency caps under RAM/CPU/429 backpressure.
2. Fail-closed stale-snapshot rejection in World-Fabric freshness decay and WASAPI meters.
3. Desktop-1 non-interference alerting and Hard Privacy Rail capture path enforcement.
4. Cross-module E2E flow combining admission, shared grounding cache, and telemetry.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from fractalpus.desktop_pool.fabric_sync_bridge import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DesktopPoolFabricSyncBridge,
)
from fractalpus.desktop_pool.native_seat_sched_bridge import (
    score_and_admit_seat,
    score_and_admit_seat_python,
)
from fractalpus.desktop_pool.pool_telemetry_guard import (
    CapturePathViolationError,
    DesktopPoolTelemetryGuard,
    is_desktop_one,
    validate_capture_path,
)
from fractalpus.world_fabric.freshness_decay import FreshnessPolicy


def test_seat_sched_zero_invented_caps_and_healthy_admission() -> None:
    """Healthy pool admits large seat requests with zero invented concurrency caps."""
    res = score_and_admit_seat_python(
        requested_desktop_index=0,
        active_seats=250,
        requested_seats=500,
        wait_age_seconds=12.5,
        ram_used_pct=42.0,
        cpu_used_pct=38.0,
    )
    assert res["ok"] is True
    assert res["decision"] == "admit"
    assert res["reason"] == "healthy"
    assert res["admitted"] is True
    assert res["admitted_seats"] == 500
    assert res["allocated_desktop_index"] == 252
    assert res["recommended_delay_ms"] == 0
    assert res["desktop_1_protected"] is True
    assert res["priority_score"] == pytest.approx(12500.0)


def test_seat_sched_fairness_priority_ordering() -> None:
    """Older wait-age requests receive strictly higher priority scores."""
    ages = [0.5, 4.0, 15.2, 60.0]
    scored = [
        score_and_admit_seat(
            requested_seats=1,
            wait_age_seconds=age,
            ram_used_pct=50.0,
            cpu_used_pct=50.0,
            force_python=True,
        )
        for age in ages
    ]
    priorities = [item["priority_score"] for item in scored]
    assert priorities == sorted(priorities)
    assert len(set(priorities)) == len(ages)


@pytest.mark.parametrize(
    ("ram_pct", "cpu_pct", "expected_decision", "expected_reason", "expected_admitted_seats"),
    [
        (88.0, 40.0, "throttle", "ram_pressure", 5),
        (40.0, 90.0, "throttle", "cpu_pressure", 5),
        (89.0, 91.0, "throttle", "ram_and_cpu_pressure", 5),
        (95.0, 40.0, "backoff", "ram_pressure", 0),
        (40.0, 96.0, "backoff", "cpu_pressure", 0),
        (97.0, 98.0, "backoff", "ram_and_cpu_pressure", 0),
    ],
)
def test_seat_sched_ram_cpu_backpressure(
    ram_pct: float,
    cpu_pct: float,
    expected_decision: str,
    expected_reason: str,
    expected_admitted_seats: int,
) -> None:
    """RAM/CPU pressure throttles proportionally and critical pressure backs off."""
    res = score_and_admit_seat_python(
        requested_seats=10,
        active_seats=0,
        ram_used_pct=ram_pct,
        cpu_used_pct=cpu_pct,
        throttle_delay_ms=300,
    )
    assert res["ok"] is True
    assert res["decision"] == expected_decision
    assert res["reason"] == expected_reason
    assert res["admitted_seats"] == expected_admitted_seats
    assert res["recommended_delay_ms"] == 300
    assert res["admitted"] is (expected_decision == "throttle")


def test_seat_sched_429_and_hard_protections() -> None:
    """429/Retry-After backs off; Desktop-1 and default Chrome profile are rejected."""
    limited = score_and_admit_seat_python(
        requested_seats=4,
        rate_limited=True,
        retry_after_ms=1750,
    )
    assert limited["ok"] is True
    assert limited["decision"] == "backoff"
    assert limited["reason"] == "rate_limited_429"
    assert limited["admitted"] is False
    assert limited["recommended_delay_ms"] == 1750

    d1_idx = score_and_admit_seat_python(requested_desktop_index=1)
    assert d1_idx["ok"] is False
    assert d1_idx["decision"] == "reject"
    assert d1_idx["reason"] == "desktop_1_forbidden"
    assert d1_idx["admitted"] is False

    d1_flag = score_and_admit_seat_python(hdesk_forbidden=True)
    assert d1_flag["ok"] is False
    assert d1_flag["reason"] == "desktop_1_forbidden"

    prof = score_and_admit_seat_python(default_profile_forbidden=True)
    assert prof["ok"] is False
    assert prof["decision"] == "reject"
    assert prof["reason"] == "default_chrome_profile_forbidden"


def test_fabric_sync_multi_seat_sharing_and_stale_eviction() -> None:
    """Shared cache serves fresh hits across seats and fails closed on stale entries."""
    policy = FreshnessPolicy(half_life_seconds=10.0, verify_threshold=0.42)
    bridge = DesktopPoolFabricSyncBridge(tile_size=64, freshness_policy=policy)

    bridge.publish_grounding(
        "seat-1",
        "btn-save",
        (10, 10, 50, 30),
        source="uia",
        label="Save",
        confidence=1.0,
        cached_at=100.0,
    )

    fresh_hit = bridge.lookup_grounding("seat-2", "btn-save", now_ts=102.0)
    assert fresh_hit.hit is True
    assert fresh_hit.evicted_stale is False
    assert fresh_hit.entry is not None
    assert fresh_hit.freshness_decision is not None
    assert fresh_hit.freshness_decision.decision == DECISION_HIT_FRESH

    # Far past TTL -> fail-closed eviction.
    stale_miss = bridge.lookup_grounding("seat-3", "btn-save", now_ts=500.0)
    assert stale_miss.hit is False
    assert stale_miss.entry is None
    assert stale_miss.evicted_stale is True
    assert stale_miss.freshness_decision is not None
    assert stale_miss.freshness_decision.decision == DECISION_EVICT_STALE

    # Subsequent lookup stays a miss until re-published.
    after_evict = bridge.lookup_grounding("seat-4", "btn-save", now_ts=501.0)
    assert after_evict.hit is False
    assert after_evict.entry is None
    assert after_evict.evicted_stale is False

    # Re-publish restores the entry cleanly.
    bridge.publish_grounding(
        "seat-4",
        "btn-save",
        (10, 10, 50, 30),
        source="uia",
        label="Save",
        confidence=1.0,
        cached_at=502.0,
    )
    recovered = bridge.lookup_grounding("seat-5", "btn-save", now_ts=503.0)
    assert recovered.hit is True
    assert recovered.entry is not None

    metrics = bridge.get_metrics(verification_level="unit_verified")
    assert metrics.witness_valid is True
    assert metrics.evicted_stale_count == 1
    assert metrics.active_seats >= 4


def test_fabric_sync_dirty_region_invalidation_and_thread_safety() -> None:
    """Dirty-region invalidation clears intersecting boxes; concurrent lookups stay consistent."""
    bridge = DesktopPoolFabricSyncBridge(tile_size=32)
    bridge.publish_grounding("seat-0", "box-a", (0, 0, 20, 20), cached_at=10.0)
    bridge.publish_grounding("seat-0", "box-b", (200, 200, 220, 220), cached_at=10.0)

    inv = bridge.invalidate_dirty_tiles(0, 0, 25, 25, reason="ui_mutation")
    assert "box-a" in inv.invalidated_box_ids
    assert "box-b" not in inv.invalidated_box_ids

    errors: list[Exception] = []
    hits: list[bool] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        try:
            res = bridge.lookup_grounding(f"seat-{idx}", "box-b", now_ts=10.5)
            with lock:
                hits.append(res.hit)
        except (RuntimeError, ValueError, KeyError, TypeError, AssertionError) as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 21)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert len(hits) == 20
    assert all(hits)
    assert bridge.lookup_grounding("seat-99", "box-a", now_ts=10.5).hit is False


def test_telemetry_guard_unbounded_seats_and_desktop1_alerts() -> None:
    """Telemetry guard tracks >100 seats without caps and alerts on Desktop-1 interference."""
    guard = DesktopPoolTelemetryGuard()
    for idx in range(120):
        guard.record_seat(
            seat_id=f"seat-{idx}",
            desktop_id=f"desktop-{idx + 2}",
            status="healthy",
            actions_completed=idx + 1,
            latency_ms=10.0,
            last_heartbeat_ts=100.0 + idx,
        )
    guard.record_reclamation(dead_pid_count=2, expired_count=3, timestamp=250.0)
    guard.record_fairness_wait(wait_age_seconds=1.5)
    guard.record_fairness_wait(wait_age_seconds=3.5)
    guard.record_human_input_yield(desktop_id="desktop-1", seat_id="seat-2", timestamp=251.0)

    clean = guard.aggregate_telemetry()
    assert clean["total_seats"] == 120
    assert clean["healthy_seats"] == 120
    assert clean["total_actions_completed"] == sum(range(1, 121))
    assert clean["desktop1_compliant"] is True
    assert clean["overall_status"] == "healthy"
    assert clean["human_yield_count"] == 1
    assert clean["total_reclaimed_leases"] == 5
    assert clean["fairness_max_wait_seconds"] == pytest.approx(3.5)
    assert "COMPLIANT" in guard.render_plain_english_summary()

    # Desktop-1 interference event flips compliance to non_compliant.
    assert is_desktop_one("Primary") is True
    assert is_desktop_one("desktop-2") is False
    ev = guard.record_focus_event(
        desktop_id="Primary",
        event_type="focus_steal",
        seat_id="seat-7",
        detail="unexpected activation",
        timestamp=260.0,
    )
    assert ev.is_desktop_one is True
    assert ev.is_interference is True

    alerted = guard.aggregate_telemetry()
    assert alerted["desktop1_compliant"] is False
    assert alerted["overall_status"] == "non_compliant"
    assert alerted["focus_steal_count"] == 1
    assert alerted["alerts"][0]["code"] == "DESKTOP_1_INTERFERENCE"
    assert "NON-COMPLIANT" in guard.render_plain_english_summary()


def test_telemetry_guard_capture_path_privacy_rail(tmp_path: Path) -> None:
    """Capture path validation allows .ops/captures and fails closed on escapes."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    allowed = validate_capture_path(
        ".ops/captures/mosaic/seat2.png",
        repo_root=repo_root,
    )
    assert allowed == (repo_root / ".ops" / "captures" / "mosaic" / "seat2.png").resolve()

    with pytest.raises(CapturePathViolationError) as empty_exc:
        validate_capture_path("   ", repo_root=repo_root)
    assert empty_exc.value.reason == "empty_path"

    with pytest.raises(CapturePathViolationError) as trav_exc:
        validate_capture_path(".ops/captures/../../secret.png", repo_root=repo_root)
    assert trav_exc.value.reason == "path_traversal"

    with pytest.raises(CapturePathViolationError) as tracked_exc:
        validate_capture_path("fractalpus/desktop_pool/frame.png", repo_root=repo_root)
    assert tracked_exc.value.reason == "tracked_workspace_path"

    outside = tmp_path / "unapproved" / "shot.png"
    with pytest.raises(CapturePathViolationError) as out_exc:
        validate_capture_path(outside, repo_root=repo_root)
    assert out_exc.value.reason == "outside_allowed_roots"


def test_telemetry_guard_audio_meter_stale_snapshot_rejection() -> None:
    """Stale WASAPI audio-meter snapshots fail closed instead of reporting fresh signal."""
    guard = DesktopPoolTelemetryGuard()
    res = guard.validate_audio_meters(
        now_ms=10_000,
        stale_after_ms=1_000,
        noise_floor=0.005,
        target_pids=[4242],
        samples=[{"pid": 4242, "peak": 0.5, "ts_ms": 1_000}],
        force_python=True,
    )
    assert isinstance(res, dict)
    assert res.get("stale_count", 0) >= 1 or res.get("ok") is False


def test_cross_module_desktop_pool_e2e_flow() -> None:
    """End-to-end flow: admit seat -> share grounding -> record telemetry."""
    admission = score_and_admit_seat(
        requested_seats=4,
        active_seats=0,
        wait_age_seconds=2.0,
        ram_used_pct=87.0,
        cpu_used_pct=50.0,
        force_python=True,
    )
    assert admission["decision"] == "throttle"
    assert admission["admitted"] is True
    assert admission["admitted_seats"] == 2
    desktop_idx = admission["allocated_desktop_index"]
    assert desktop_idx >= 2

    bridge = DesktopPoolFabricSyncBridge()
    bridge.publish_grounding(
        f"seat-{desktop_idx}",
        "toolbar-play",
        (0, 0, 40, 40),
        cached_at=1000.0,
    )
    lookup = bridge.lookup_grounding(f"seat-{desktop_idx + 1}", "toolbar-play", now_ts=1000.2)
    assert lookup.hit is True

    guard = DesktopPoolTelemetryGuard()
    guard.record_fairness_wait(wait_age_seconds=2.0)
    guard.record_seat(
        seat_id=f"seat-{desktop_idx}",
        desktop_id=f"desktop-{desktop_idx}",
        status="active",
        actions_completed=1,
        latency_ms=lookup.receipt.latency_ms,
        last_heartbeat_ts=1000.2,
    )
    summary = guard.aggregate_telemetry()
    assert summary["total_seats"] == 1
    assert summary["healthy_seats"] == 1
    assert summary["desktop1_compliant"] is True
