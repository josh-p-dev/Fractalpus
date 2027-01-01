"""Tests for Multi-Seat Spine Heartbeat & Action-Latency Telemetry Collector (BM-2, Issue #8193)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.desktop_pool.chrome_profile_pool import (
    HARDWARE_INPUT_POLICY,
    ChromeProfileAcquireResult,
    ChromeProfileLease,
)
from fractalpus.ghost_hands.hardware_choreographer import (
    ChoreographyStep,
    HardwareInputKind,
    PerceptualFrame,
)
from fractalpus.ghost_hands.multi_seat_spine import MultiSeatSpine, SpineTaskSpec
from fractalpus.ghost_hands.spine_latency_collector import (
    SpineLatencyCollector,
    compute_percentile_summary,
    load_telemetry_receipt,
)


def test_percentile_summary_empty_single_and_multi() -> None:
    empty = compute_percentile_summary([])
    assert empty.count == 0
    assert empty.min_ms == 0.0
    assert empty.max_ms == 0.0
    assert empty.p50_ms == 0.0
    assert empty.p95_ms == 0.0
    assert empty.p99_ms == 0.0

    single = compute_percentile_summary([42.5])
    assert single.count == 1
    assert single.min_ms == 42.5
    assert single.max_ms == 42.5
    assert single.p50_ms == 42.5
    assert single.p95_ms == 42.5
    assert single.p99_ms == 42.5

    multi = compute_percentile_summary([10.0, 20.0, 30.0, 40.0, 50.0])
    assert multi.count == 5
    assert multi.min_ms == 10.0
    assert multi.max_ms == 50.0
    assert multi.p50_ms == 30.0
    assert multi.p95_ms == 48.0
    assert multi.p99_ms == 49.6


def test_heartbeat_staleness_and_multi_seat_isolation() -> None:
    now_ref = [1000.0]
    collector = SpineLatencyCollector(clock=lambda: now_ref[0])

    hb_a = collector.record_heartbeat("seat-a", status="healthy")
    assert hb_a.sequence == 1
    assert collector.is_seat_healthy("seat-a", stale_after_s=10.0) is True
    assert collector.is_seat_healthy("seat-b", stale_after_s=10.0) is False

    now_ref[0] = 1005.0
    hb_b = collector.record_heartbeat("seat-b", status="degraded")
    assert hb_b.sequence == 1
    assert collector.is_seat_healthy("seat-a", stale_after_s=10.0) is True
    assert collector.is_seat_healthy("seat-b", stale_after_s=10.0) is False

    now_ref[0] = 1015.0
    assert collector.is_seat_healthy("seat-a", stale_after_s=10.0) is False

    hb_a2 = collector.record_heartbeat("seat-a", status="healthy")
    assert hb_a2.sequence == 2
    assert collector.is_seat_healthy("seat-a", stale_after_s=10.0) is True


def test_atomic_receipt_write_and_reload_round_trip(tmp_path: Path) -> None:
    collector = SpineLatencyCollector(clock=lambda: 2000.0)
    collector.record_heartbeat("seat-1", status="healthy", details={"surface": "s1"})
    collector.record_latency("seat-1", "click", 12.0, ok=True, status="ok")
    collector.record_latency("seat-1", "type", 28.0, ok=False, status="timeout")
    collector.record_heartbeat("seat-2", status="healthy", details={"surface": "s2"})
    collector.record_latency("seat-2", "click", 20.0, ok=True, status="ok")

    receipt_path = tmp_path / "telemetry" / "spine_receipt.json"
    written = collector.write_receipt(receipt_path, stale_after_s=30.0)
    assert written == receipt_path
    assert receipt_path.is_file()

    loaded = load_telemetry_receipt(receipt_path)
    assert loaded["schema_version"] == "1.0"
    assert loaded["seat_count"] == 2
    assert loaded["healthy_seat_count"] == 2
    assert loaded["total_samples"] == 3
    assert loaded["total_errors"] == 1
    assert loaded["aggregate_latency"]["count"] == 3
    assert loaded["aggregate_latency"]["p50_ms"] == 20.0
    assert loaded["seats"]["seat-1"]["error_count"] == 1
    assert loaded["seats"]["seat-2"]["error_count"] == 0


def test_multi_seat_spine_collects_telemetry_on_execution(tmp_path: Path) -> None:
    spine = MultiSeatSpine()
    profile_dir = tmp_path / "profile-1"
    profile_dir.mkdir()
    fake_lease = ChromeProfileLease(
        lease_id="lease-test-1",
        agent_id="agent-1",
        profile_dir=str(profile_dir),
        status="active",
        input_policy=HARDWARE_INPUT_POLICY,
        acquired_at=1000.0,
        updated_at=1000.0,
    )
    spine.profile_pool.acquire_profile = lambda *args, **kwargs: ChromeProfileAcquireResult(  # type: ignore[method-assign]
        ok=True,
        admitted=True,
        action="admit",
        reason="ok",
        retry_after_seconds=0.0,
        lease=fake_lease,
    )
    spine.profile_pool.release_profile = lambda lease_id: {"ok": True}  # type: ignore[method-assign]
    spine.profile_pool.reap_stale_leases = lambda: {"reaped_count": 0}  # type: ignore[method-assign]

    spec = SpineTaskSpec(
        seat_id="seat-live-1",
        agent_id="agent-1",
        surface_id="surface-1",
        steps=(
            ChoreographyStep(
                step_id="step-1",
                kind=HardwareInputKind.MOUSE_CLICK,
                params={"button": "left"},
            ),
        ),
    )

    frame_counter = [0]

    def observe() -> PerceptualFrame:
        frame_counter[0] += 1
        return PerceptualFrame(payload=bytes([frame_counter[0] % 256]) * 16)

    def dispatch(step: ChoreographyStep) -> None:
        return None

    receipt = spine.run_seat(spec, observe=observe, dispatch=dispatch)
    assert receipt.seat_id == "seat-live-1"

    snap = spine.snapshot()
    telemetry = snap["latency_telemetry"]
    assert telemetry["seat_count"] == 1
    assert telemetry["total_samples"] == 1
    assert "seat-live-1" in telemetry["seats"]
    assert telemetry["seats"]["seat-live-1"]["latency"]["count"] == 1
    assert telemetry["seats"]["seat-live-1"]["heartbeat"] is not None
