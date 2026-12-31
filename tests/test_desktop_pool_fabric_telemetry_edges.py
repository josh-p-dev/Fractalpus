"""Behavioral edge tests for fail-closed hardening in fabric_sync_bridge and pool_telemetry_guard."""

from __future__ import annotations

import math

import pytest

from fractalpus.desktop_pool.fabric_sync_bridge import (
    DECISION_EVICT_STALE,
    DesktopPoolFabricSyncBridge,
)
from fractalpus.desktop_pool.pool_telemetry_guard import DesktopPoolTelemetryGuard
from fractalpus.world_fabric.freshness_decay import FreshnessPolicy

_BAD_FLOATS: tuple[object, ...] = (
    math.nan,
    math.inf,
    -math.inf,
    -0.01,
    True,
    False,
    "1.0",
)

_BAD_INTS: tuple[object, ...] = (
    0,
    -1,
    True,
    False,
    1.5,
    "64",
)


class TestFabricSyncBridgeFailClosed:
    """Fail-closed validation and stale-seat eviction for DesktopPoolFabricSyncBridge."""

    @pytest.mark.parametrize("bad_value", _BAD_FLOATS)
    def test_init_rejects_invalid_cold_baseline(self, bad_value: object) -> None:
        with pytest.raises(ValueError):
            DesktopPoolFabricSyncBridge(cold_baseline_latency_ms=bad_value)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            DesktopPoolFabricSyncBridge(cold_baseline_cost_usd=bad_value)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_id", ["", "   ", None, 123])
    def test_publish_rejects_invalid_ids(self, bad_id: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.publish_grounding(bad_id, "box-1", (0, 0, 10, 10))  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            bridge.publish_grounding("seat-1", bad_id, (0, 0, 10, 10))  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_value", [*_BAD_FLOATS, 1.01])
    def test_publish_rejects_invalid_confidence(self, bad_value: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.publish_grounding(
                "seat-1",
                "box-1",
                (0, 0, 10, 10),
                confidence=bad_value,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_value", _BAD_FLOATS)
    def test_publish_rejects_non_finite_numeric_params(self, bad_value: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.publish_grounding(
                "seat-1", "box-1", (0, 0, 10, 10), cached_at=bad_value  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            bridge.publish_grounding(
                "seat-1", "box-1", (0, 0, 10, 10), latency_ms=bad_value  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            bridge.publish_grounding(
                "seat-1", "box-1", (0, 0, 10, 10), cost_usd=bad_value  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_metadata", ["not-a-dict", 42, ["a", "b"], True])
    def test_publish_rejects_non_dict_metadata(self, bad_metadata: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.publish_grounding(
                "seat-1",
                "box-1",
                (0, 0, 10, 10),
                metadata=bad_metadata,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_value", _BAD_FLOATS)
    def test_lookup_rejects_non_finite_numeric_params(self, bad_value: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.lookup_grounding(
                "seat-1", "box-1", now_ts=bad_value  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            bridge.lookup_grounding(
                "seat-1", "box-1", hit_latency_ms=bad_value  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            bridge.lookup_grounding(
                "seat-1", "box-1", miss_latency_ms=bad_value  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_cached_at", [math.nan, math.inf, -5.0, "bad", True])
    def test_lookup_handles_malformed_cached_at_metadata(self, bad_cached_at: object) -> None:
        bridge = DesktopPoolFabricSyncBridge(freshness_policy=FreshnessPolicy())
        bridge._index.register_box(
            "box-malformed",
            (0, 0, 16, 16),
            source="uia",
            label="btn",
            confidence=0.9,
            metadata={"cached_at": bad_cached_at},
        )
        res = bridge.lookup_grounding("seat-2", "box-malformed", now_ts=1_000_000.0)
        assert res.hit is False
        assert res.evicted_stale is True
        assert res.freshness_decision is not None
        assert res.freshness_decision.decision == DECISION_EVICT_STALE

    def test_stale_seat_eviction_and_happy_path_preserved(self) -> None:
        bridge = DesktopPoolFabricSyncBridge(freshness_policy=FreshnessPolicy())
        bridge.publish_grounding("seat-1", "box-ok", (0, 0, 32, 32), cached_at=100.0)

        hit_res = bridge.lookup_grounding("seat-2", "box-ok", now_ts=100.1)
        assert hit_res.hit is True
        assert hit_res.evicted_stale is False

        stale_res = bridge.lookup_grounding("seat-2", "box-ok", now_ts=1_000_000.0)
        assert stale_res.hit is False
        assert stale_res.evicted_stale is True
        assert stale_res.freshness_decision is not None
        assert stale_res.freshness_decision.decision == DECISION_EVICT_STALE

        metrics = bridge.get_metrics()
        assert metrics.evicted_stale_count == 1
        assert metrics.witness_valid is True

    @pytest.mark.parametrize("bad_frame", ["bytes", 123, None, [0, 1]])
    def test_apply_frame_diff_rejects_non_bytes(self, bad_frame: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.apply_frame_diff(bad_frame, 4, 4)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_dim", _BAD_INTS)
    def test_apply_frame_diff_rejects_invalid_dimensions(self, bad_dim: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        frame = b"\x00" * 16
        with pytest.raises(ValueError):
            bridge.apply_frame_diff(frame, bad_dim, 4)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            bridge.apply_frame_diff(frame, 4, bad_dim)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            bridge.apply_frame_diff(frame, 4, 4, channels=bad_dim)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_payload", [None, "str", 123, ["a"]])
    def test_canonicalize_surface_rejects_non_dict(self, bad_payload: object) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError):
            bridge.canonicalize_surface(bad_payload)  # type: ignore[arg-type]


class TestPoolTelemetryGuardFailClosed:
    """Fail-closed validation and empty-pool handling for DesktopPoolTelemetryGuard."""

    def test_empty_pool_summary_and_telemetry(self) -> None:
        guard = DesktopPoolTelemetryGuard()
        telemetry = guard.aggregate_telemetry()
        assert telemetry["total_seats"] == 0
        assert telemetry["healthy_seats"] == 0
        assert telemetry["avg_latency_ms"] == 0.0
        assert telemetry["max_latency_ms"] == 0.0
        assert telemetry["overall_status"] == "healthy"
        assert telemetry["desktop1_compliant"] is True

        summary = guard.render_plain_english_summary()
        assert "0/0 seat(s) healthy" in summary
        assert "COMPLIANT" in summary

    @pytest.mark.parametrize("bad_value", _BAD_FLOATS)
    def test_record_methods_reject_non_finite_metrics(self, bad_value: object) -> None:
        guard = DesktopPoolTelemetryGuard()
        with pytest.raises(ValueError):
            guard.record_reclamation(timestamp=bad_value)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            guard.record_fairness_wait(wait_age_seconds=bad_value)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            guard.record_seat(
                seat_id="s1", desktop_id="d2", latency_ms=bad_value  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            guard.record_seat(
                seat_id="s1", desktop_id="d2", last_heartbeat_ts=bad_value  # type: ignore[arg-type]
            )
        with pytest.raises(ValueError):
            guard.record_focus_event(
                desktop_id="d2", event_type="focus", timestamp=bad_value  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_value", _BAD_FLOATS)
    def test_validate_audio_meters_rejects_bad_noise_floor(self, bad_value: object) -> None:
        guard = DesktopPoolTelemetryGuard()
        with pytest.raises(ValueError):
            guard.validate_audio_meters(
                now_ms=1000,
                stale_after_ms=500,
                noise_floor=bad_value,  # type: ignore[arg-type]
                samples=[],
                force_python=True,
            )

    @pytest.mark.parametrize("bad_ms", [-1, True, False, 1.5, "1000"])
    def test_validate_audio_meters_rejects_bad_timestamps(self, bad_ms: object) -> None:
        guard = DesktopPoolTelemetryGuard()
        with pytest.raises(ValueError):
            guard.validate_audio_meters(
                now_ms=bad_ms,  # type: ignore[arg-type]
                stale_after_ms=500,
                samples=[],
                force_python=True,
            )
        with pytest.raises(ValueError):
            guard.validate_audio_meters(
                now_ms=1000,
                stale_after_ms=bad_ms,  # type: ignore[arg-type]
                samples=[],
                force_python=True,
            )

    def test_happy_path_seat_and_yield_preserved(self) -> None:
        guard = DesktopPoolTelemetryGuard()
        guard.record_seat(
            seat_id="seat-a",
            desktop_id="desktop-2",
            status="healthy",
            actions_completed=5,
            latency_ms=12.5,
            last_heartbeat_ts=100.0,
        )
        guard.record_human_input_yield(seat_id="seat-a", timestamp=101.0)
        telemetry = guard.aggregate_telemetry()
        assert telemetry["total_seats"] == 1
        assert telemetry["healthy_seats"] == 1
        assert telemetry["total_actions_completed"] == 5
        assert telemetry["avg_latency_ms"] == 12.5
        assert telemetry["human_yield_count"] == 1
        assert telemetry["desktop1_compliant"] is True
