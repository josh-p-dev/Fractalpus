"""Tests for live HDESK / WGC / WASAPI multi-seat telemetry & AdaptiveScheduler rebalancing."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from fractalpus.autopilot.adaptive_scheduler import (
    AdaptiveScheduler,
    DesktopRebalanceDecision,
)
from fractalpus.ghost_hands.win_hdesk_studio_bridge import (
    CanonLaw1ViolationError,
    FocusStealViolationError,
    HumanTakeoverActiveError,
    HumanYieldPreemptionGate,
    MultiSeatTelemetryRegistry,
    MultiSeatTelemetrySnapshot,
    WinHdeskStudioBridge,
    collect_multi_seat_telemetry,
    enforce_canon_law_1,
)


@dataclass(frozen=True)
class _FakeWindow:
    hwnd: int
    pid: int
    title: str
    width: int = 800
    height: int = 600


@dataclass(frozen=True)
class _FakeDesktop1Snapshot:
    visible_windows: tuple[_FakeWindow, ...]
    hwnds: tuple[int, ...]
    foreground_hwnd: int
    foreground_pid: int


def _make_bridge(
    seat_id: str,
    *,
    yield_gate: HumanYieldPreemptionGate | None = None,
) -> WinHdeskStudioBridge:
    return WinHdeskStudioBridge(
        seat_id=seat_id,
        hdesk_name=f"FractalpusTest_{seat_id}",
        dry_run=True,
        yield_gate=yield_gate,
    )


def _make_scheduler(
    *,
    desktop_telemetry_sampler=None,
) -> AdaptiveScheduler:
    return AdaptiveScheduler(
        cpu_budget_pct=100.0,
        rss_soft_limit_mb=1024 * 1024.0,
        max_throttle_factor=4.0,
        rss_sampler=lambda: 64.0,
        desktop_telemetry_sampler=desktop_telemetry_sampler,
    )


def test_bridge_lease_and_telemetry_registry_lifecycle() -> None:
    registry = MultiSeatTelemetryRegistry()

    with _make_bridge("seat-a") as bridge_a, _make_bridge("seat-b") as bridge_b:
        assert bridge_a.lease is not None
        assert bridge_a.lease.active is True
        assert bridge_a.lease.portable_degraded is True

        wgc_a = bridge_a.record_wgc_telemetry(
            fps=60.0,
            dirty_tile_ratio=1.5,  # clamped to 1.0
            frames_captured=120,
            dropped_frames=-3,  # clamped to 0
            capture_active=True,
        )
        assert wgc_a.fps == 60.0
        assert wgc_a.dirty_tile_ratio == 1.0
        assert wgc_a.dropped_frames == 0

        wasapi_a = bridge_a.record_wasapi_telemetry(
            process_id=4242,
            render_active=True,
            capture_active=False,
            peak_level=1.4,  # clamped to 1.0
            sample_rate_hz=48000,
            isolated_endpoint=True,
        )
        assert wasapi_a.peak_level == 1.0
        assert wasapi_a.render_active is True
        assert wasapi_a.process_id == 4242

        bridge_b.record_wgc_telemetry(
            fps=30.0,
            dirty_tile_ratio=0.2,
            frames_captured=60,
            dropped_frames=2,
            capture_active=True,
        )

        seat_a = bridge_a.seat_telemetry()
        assert seat_a.seat_id == "seat-a"
        assert seat_a.wgc.fps == 60.0
        assert seat_a.wasapi.render_active is True
        assert seat_a.human_yield_active is False
        assert seat_a.zero_px_invariant_held is True

        direct_snap = collect_multi_seat_telemetry([bridge_a, bridge_b])
        assert isinstance(direct_snap, MultiSeatTelemetrySnapshot)
        assert direct_snap.active_seats >= 2
        assert direct_snap.total_wgc_fps == pytest.approx(90.0)
        assert direct_snap.total_dropped_frames == 2
        assert direct_snap.active_wasapi_streams == 1
        assert direct_snap.human_desktop_priority_active is False
        assert direct_snap.zero_px_invariant_all_held is True

        reg_a = registry.register(bridge_a)
        reg_b = registry.register(bridge_b)
        assert reg_a == "seat-a"
        assert reg_b == "seat-b"

        reg_snap = registry.snapshot()
        assert reg_snap.active_seats == direct_snap.active_seats
        assert reg_snap.total_wgc_fps == pytest.approx(90.0)

        assert registry.unregister("seat-a") is True
        assert registry.unregister("seat-a") is False
        after_unreg = registry.snapshot()
        assert after_unreg.active_seats == direct_snap.active_seats - 1
        assert registry.unregister(bridge_b) is True

    assert bridge_a.lease.active is False
    assert bridge_b.lease.active is False


def test_scheduler_ingest_and_sampler_integration() -> None:
    registry = MultiSeatTelemetryRegistry()
    bridge = _make_bridge("seat-sched")
    bridge.acquire_lease()
    try:
        bridge.record_wgc_telemetry(
            fps=60.0,
            dirty_tile_ratio=0.1,
            frames_captured=600,
            dropped_frames=0,
        )
        registry.register(bridge)

        scheduler = _make_scheduler(desktop_telemetry_sampler=registry.snapshot)
        sampled = scheduler.sample_resources()
        snap = scheduler.snapshot()

        for payload in (sampled, snap):
            assert payload["desktop_active_seats"] >= 1
            assert payload["desktop_human_priority_yielding"] is False
            assert payload["desktop_backpressure_level"] == "nominal"
            assert payload["desktop_pacing_multiplier"] == 1.0
            assert payload["desktop_recommended_wgc_fps_scale"] == 1.0

        # Direct ingest path
        decision = scheduler.ingest_desktop_telemetry(registry.snapshot())
        assert isinstance(decision, DesktopRebalanceDecision)
        assert decision.backpressure_level == "nominal"
        assert decision.pacing_multiplier == 1.0
        assert decision.recommended_wgc_fps_scale == 1.0
        assert decision.defer_background_seats is False
    finally:
        bridge.close()


def test_headroom_driven_rebalance_elevates_and_recovers() -> None:
    registry = MultiSeatTelemetryRegistry()
    bridge = _make_bridge("seat-pressure")
    bridge.acquire_lease()
    try:
        registry.register(bridge)
        scheduler = _make_scheduler(desktop_telemetry_sampler=registry.snapshot)

        # 1. Nominal baseline
        bridge.record_wgc_telemetry(fps=60.0, dirty_tile_ratio=0.2, dropped_frames=0)
        nominal = scheduler.ingest_desktop_telemetry(registry.snapshot())
        assert nominal.backpressure_level == "nominal"
        assert nominal.pacing_multiplier == 1.0
        assert nominal.recommended_wgc_fps_scale == 1.0
        assert nominal.defer_background_seats is False

        # 2. Dropped frames + high dirty_tile_ratio + active WASAPI streams
        bridge.record_wgc_telemetry(fps=60.0, dirty_tile_ratio=0.9, dropped_frames=10)
        bridge.record_wasapi_telemetry(render_active=True, capture_active=True, peak_level=0.7)
        pressured = scheduler.ingest_desktop_telemetry(registry.snapshot())
        assert pressured.backpressure_level in {"elevated", "high"}
        assert pressured.pacing_multiplier > 1.0
        assert pressured.recommended_wgc_fps_scale < 1.0
        assert scheduler.snapshot()["throttle_factor"] >= pressured.pacing_multiplier

        # 3. Pressure clears -> clean recovery to nominal
        bridge.record_wgc_telemetry(fps=60.0, dirty_tile_ratio=0.1, dropped_frames=0)
        bridge.record_wasapi_telemetry(render_active=False, capture_active=False, peak_level=0.0)
        recovered = scheduler.ingest_desktop_telemetry(registry.snapshot())
        assert recovered.backpressure_level == "nominal"
        assert recovered.pacing_multiplier == 1.0
        assert recovered.recommended_wgc_fps_scale == 1.0
        assert recovered.defer_background_seats is False
    finally:
        bridge.close()


def test_no_invented_seat_caps_with_twelve_plus_seats() -> None:
    registry = MultiSeatTelemetryRegistry()
    bridges = [_make_bridge(f"seat-{idx}") for idx in range(14)]
    try:
        for idx, bridge in enumerate(bridges):
            bridge.acquire_lease()
            bridge.record_wgc_telemetry(
                fps=30.0,
                dirty_tile_ratio=0.1,
                frames_captured=idx + 1,
                dropped_frames=0,
            )
            registry.register(bridge)

        snap = registry.snapshot()
        assert snap.active_seats >= 14
        assert len(snap.seats) >= 14

        scheduler = _make_scheduler()
        decision = scheduler.ingest_desktop_telemetry(snap)
        assert decision.active_seats >= 14
        assert decision.backpressure_level == "nominal"
    finally:
        for bridge in bridges:
            bridge.close()


def test_human_desktop_priority_yield_and_recovery() -> None:
    gate = HumanYieldPreemptionGate()
    registry = MultiSeatTelemetryRegistry()
    bridge = _make_bridge("seat-human-yield", yield_gate=gate)
    bridge.acquire_lease()
    try:
        registry.register(bridge)
        scheduler = _make_scheduler(desktop_telemetry_sampler=registry.snapshot)

        # Trigger human hardware input preemption
        event = gate.on_human_hardware_input(source="mouse_move")
        assert event.detected is True
        assert event.yielded is True

        with pytest.raises(HumanTakeoverActiveError):
            bridge.validate_action("click", action_kind="mouse_click")

        yield_snap = registry.snapshot()
        assert yield_snap.human_desktop_priority_active is True
        assert yield_snap.human_takeover_count >= 1

        decision = scheduler.ingest_desktop_telemetry(yield_snap)
        assert decision.human_priority_yielding is True
        assert decision.defer_background_seats is True
        assert decision.backpressure_level == "human_yield"
        assert decision.pacing_multiplier > 1.0
        assert decision.recommended_wgc_fps_scale < 1.0

        # Release human takeover -> restores cleanly
        gate.release_human_takeover()
        restored_snap = registry.snapshot()
        assert restored_snap.human_desktop_priority_active is False

        restored_decision = scheduler.ingest_desktop_telemetry(restored_snap)
        assert restored_decision.human_priority_yielding is False
        assert restored_decision.defer_background_seats is False
        assert restored_decision.backpressure_level == "nominal"
        assert restored_decision.pacing_multiplier == 1.0
        assert restored_decision.recommended_wgc_fps_scale == 1.0
    finally:
        bridge.close()


def test_canon_law_1_and_zero_px_desktop1_invariance_propagate() -> None:
    verdict = enforce_canon_law_1("mouse_click 100 200", action_kind="mouse_click")
    assert verdict.allowed is True

    with pytest.raises(CanonLaw1ViolationError):
        enforce_canon_law_1("blender --background scene.blend", action_kind="process_launch")

    registry = MultiSeatTelemetryRegistry()
    bridge = _make_bridge("seat-audit")
    bridge.acquire_lease()
    try:
        registry.register(bridge)

        # Clean action passes bridge Canon Law 1 check
        assert bridge.validate_action("read_uia", action_kind="read_uia").allowed is True
        with pytest.raises(CanonLaw1ViolationError):
            bridge.validate_action("Runtime.evaluate", action_kind="hardware_input")

        before = _FakeDesktop1Snapshot(
            visible_windows=(_FakeWindow(hwnd=1, pid=100, title="Human"),),
            hwnds=(1,),
            foreground_hwnd=1,
            foreground_pid=100,
        )
        # Clean audit keeps zero_px_invariant_held True
        ok_audit = bridge.audit_desktop1_invariance(before, before, tracked_pids=(999,))
        assert ok_audit.invariant_held is True
        assert registry.snapshot().zero_px_invariant_all_held is True

        # Leaked window from tracked PID fails audit and propagates to snapshot
        after_leak = _FakeDesktop1Snapshot(
            visible_windows=(
                _FakeWindow(hwnd=1, pid=100, title="Human"),
                _FakeWindow(hwnd=2, pid=999, title="Leaked", width=640, height=480),
            ),
            hwnds=(1, 2),
            foreground_hwnd=2,
            foreground_pid=999,
        )
        with pytest.raises(FocusStealViolationError):
            bridge.audit_desktop1_invariance(
                before,
                after_leak,
                tracked_pids=(999,),
                raise_on_violation=True,
            )

        assert bridge.seat_telemetry().zero_px_invariant_held is False
        assert registry.snapshot().zero_px_invariant_all_held is False
    finally:
        bridge.close()
