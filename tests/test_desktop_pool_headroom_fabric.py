"""Behavioral tests for DesktopPoolFabricSyncBridge and CrossRepoHeadroomBroker."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from fractalpus.desktop_pool.fabric_sync_bridge import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DesktopPoolFabricSyncBridge,
    verify_witness_receipt,
)
from fractalpus.hardware.cross_repo_headroom_broker import (
    PRESSURE_AMPLE,
    PRESSURE_CRITICAL,
    PRESSURE_PRESSURED,
    CrossRepoHeadroomBroker,
    HardwareHeadroomSnapshot,
    recommend_wave_concurrency,
)
from fractalpus.world_fabric.freshness_decay import FreshnessPolicy, FreshnessSignals


def _make_snapshot(
    *,
    ram_total_mb: float | None = 65536.0,
    ram_available_mb: float | None = 49152.0,
    ram_used_pct: float | None = 25.0,
    cpu_count: int = 16,
    cpu_utilization_pct: float | None = 20.0,
    vram_total_mb: float | None = 24576.0,
    vram_free_mb: float | None = 20480.0,
    vram_used_pct: float | None = 16.7,
    gpu_utilization_pct: float | None = 10.0,
    pressure_level: str = PRESSURE_AMPLE,
    pressure_score: float = 0.25,
) -> HardwareHeadroomSnapshot:
    return HardwareHeadroomSnapshot(
        measured_utc="2026-12-31T00:00:00+00:00",
        ram_total_mb=ram_total_mb,
        ram_available_mb=ram_available_mb,
        ram_used_pct=ram_used_pct,
        cpu_count=cpu_count,
        cpu_utilization_pct=cpu_utilization_pct,
        vram_total_mb=vram_total_mb,
        vram_free_mb=vram_free_mb,
        vram_used_pct=vram_used_pct,
        gpu_utilization_pct=gpu_utilization_pct,
        gpu_backend="cuda",
        gpu_available=True,
        gpu_names=("TestGPU",),
        pressure_level=pressure_level,
        pressure_score=pressure_score,
        source="injected_test",
    )


class TestDesktopPoolFabricSyncBridge:
    def test_multi_seat_publish_lookup_compounding_and_witness(self) -> None:
        bridge = DesktopPoolFabricSyncBridge(tile_size=64)
        base_ts = 1_700_000_000.0

        entry = bridge.publish_grounding(
            "seat-1",
            "btn-submit",
            (10, 20, 120, 50),
            source="uia",
            label="Submit",
            confidence=0.98,
            cached_at=base_ts,
        )
        assert entry.box_id == "btn-submit"

        hit_2 = bridge.lookup_grounding("seat-2", "btn-submit", now_ts=base_ts + 0.5)
        hit_3 = bridge.lookup_grounding("seat-3", "btn-submit", now_ts=base_ts + 1.0)
        assert hit_2.hit is True
        assert hit_2.evicted_stale is False
        assert hit_2.freshness_decision is not None
        assert hit_2.freshness_decision.decision == DECISION_HIT_FRESH
        assert hit_3.hit is True
        assert hit_3.entry is not None
        assert hit_3.entry.label == "Submit"

        metrics = bridge.get_metrics()
        assert metrics.active_seats == 3
        assert metrics.witness_valid is True
        assert verify_witness_receipt(metrics.witness_receipt) is True
        assert metrics.evicted_stale_count == 0

    def test_freshness_decay_evicts_stale_entry(self) -> None:
        policy = FreshnessPolicy()
        bridge = DesktopPoolFabricSyncBridge(freshness_policy=policy)
        base_ts = 1_700_000_000.0

        bridge.publish_grounding(
            "seat-1",
            "stale-box",
            (0, 0, 50, 50),
            confidence=0.9,
            cached_at=base_ts,
        )

        # Far in the future so freshness decays well below eviction threshold.
        result = bridge.lookup_grounding(
            "seat-2",
            "stale-box",
            signals=FreshnessSignals(
                pixel_delta_magnitude=0.9,
                focus_transitions=5,
                input_mutations=5,
            ),
            now_ts=base_ts + 3600.0,
        )
        assert result.hit is False
        assert result.evicted_stale is True
        assert result.freshness_decision is not None
        assert result.freshness_decision.decision == DECISION_EVICT_STALE

        # Subsequent lookup sees clean miss (already evicted).
        second = bridge.lookup_grounding("seat-3", "stale-box", now_ts=base_ts + 3601.0)
        assert second.hit is False
        assert second.evicted_stale is False
        assert bridge.get_metrics().evicted_stale_count == 1

    def test_dirty_tile_invalidation(self) -> None:
        bridge = DesktopPoolFabricSyncBridge(tile_size=64)
        base_ts = 1_700_000_000.0
        bridge.publish_grounding("seat-1", "near-box", (10, 10, 40, 40), cached_at=base_ts)
        bridge.publish_grounding("seat-1", "far-box", (500, 500, 540, 540), cached_at=base_ts)

        inv = bridge.invalidate_dirty_tiles(0, 0, 64, 64, reason="click")
        assert "near-box" in inv.invalidated_box_ids
        assert "far-box" not in inv.invalidated_box_ids

        assert bridge.lookup_grounding("seat-2", "near-box", now_ts=base_ts + 1.0).hit is False
        assert bridge.lookup_grounding("seat-2", "far-box", now_ts=base_ts + 1.0).hit is True
        assert bridge.get_metrics().invalidation_events == 1

    def test_frame_diff_updates_invalidate_changed_tiles(self) -> None:
        bridge = DesktopPoolFabricSyncBridge(tile_size=8)
        base_ts = 1_700_000_000.0
        width, height, channels = 16, 8, 4
        frame_a = bytes([0] * (width * height * channels))

        first_diff = bridge.apply_frame_diff(frame_a, width, height, channels=channels, frame_id="f1")
        assert first_diff.frame_version >= 1

        bridge.publish_grounding("seat-1", "left-tile", (0, 0, 4, 4), cached_at=base_ts)
        bridge.publish_grounding("seat-1", "right-tile", (10, 0, 14, 4), cached_at=base_ts)

        # Mutate only the left tile (x in 0..7).
        buf = bytearray(frame_a)
        for y in range(height):
            for x in range(8):
                idx = (y * width + x) * channels
                buf[idx] = 255
        second_diff = bridge.apply_frame_diff(bytes(buf), width, height, channels=channels, frame_id="f2")
        assert "left-tile" in second_diff.invalidated_box_ids
        assert "right-tile" not in second_diff.invalidated_box_ids
        assert bridge.get_metrics().frame_diffs_applied == 2

    def test_invalid_identifiers_rejected(self) -> None:
        bridge = DesktopPoolFabricSyncBridge()
        with pytest.raises(ValueError, match="seat_id"):
            bridge.publish_grounding("", "box-1", (0, 0, 10, 10))
        with pytest.raises(ValueError, match="seat_id"):
            bridge.lookup_grounding("   ", "box-1")
        with pytest.raises(ValueError, match="box_id"):
            bridge.lookup_grounding("seat-1", "")

    def test_concurrent_multi_thread_access(self) -> None:
        bridge = DesktopPoolFabricSyncBridge(tile_size=64)
        base_ts = 1_700_000_000.0
        bridge.publish_grounding("seed-seat", "shared-box", (0, 0, 32, 32), cached_at=base_ts)
        errors: list[Exception] = []
        hits: list[bool] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                res = bridge.lookup_grounding(
                    f"seat-{idx}",
                    "shared-box",
                    now_ts=base_ts + 0.1,
                )
                with lock:
                    hits.append(res.hit)
            except (ValueError, RuntimeError) as exc:  # pragma: no cover - captured for assertion
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert not errors
        assert len(hits) == 16
        assert all(hits)
        assert bridge.get_metrics().witness_valid is True


class TestCrossRepoHeadroomBroker:
    def test_heartbeat_release_and_evict_stale_tenants(self, tmp_path: Path) -> None:
        now = [1000.0]
        broker = CrossRepoHeadroomBroker(
            broker_dir=tmp_path,
            stale_ttl_seconds=30.0,
            telemetry_sampler=lambda: _make_snapshot(),
            clock=lambda: now[0],
        )

        lease_a = broker.heartbeat("repo-a", active_demand_weight=2.0)
        assert lease_a.repo_id == "repo-a"

        now[0] = 1020.0
        broker.heartbeat("repo-b", active_demand_weight=1.0)
        assert [t.repo_id for t in broker.list_active_tenants()] == ["repo-a", "repo-b"]

        now[0] = 1040.0
        evicted = broker.evict_stale_tenants()
        assert evicted == ("repo-a",)
        assert [t.repo_id for t in broker.list_active_tenants()] == ["repo-b"]

        assert broker.release("repo-b") is True
        assert broker.release("repo-b") is False
        assert broker.list_active_tenants() == ()

    def test_weighted_fair_share_arbitration(self, tmp_path: Path) -> None:
        now = [1000.0]
        broker = CrossRepoHeadroomBroker(
            broker_dir=tmp_path,
            stale_ttl_seconds=60.0,
            telemetry_sampler=lambda: _make_snapshot(
                ram_available_mb=40000.0,
                vram_free_mb=12000.0,
            ),
            clock=lambda: now[0],
        )
        broker.heartbeat("repo-heavy", active_demand_weight=3.0)
        arb = broker.arbitrate("repo-light", active_demand_weight=1.0)

        assert arb.active_tenants == 2
        assert arb.fair_cpu_share_pct == pytest.approx(25.0)
        assert arb.fair_ram_share_mb == pytest.approx(10000.0)
        assert arb.fair_vram_share_mb == pytest.approx(3000.0)
        assert arb.should_backpressure is False

    def test_wave_concurrency_scales_across_pressure_and_rate_limits(self) -> None:
        ample = recommend_wave_concurrency(
            500,
            snapshot=_make_snapshot(
                ram_available_mb=131072.0,
                cpu_count=64,
                cpu_utilization_pct=10.0,
                pressure_level=PRESSURE_AMPLE,
                pressure_score=0.20,
            ),
            ram_per_agent_mb=128.0,
        )
        assert ample.recommended_concurrency == 500
        assert ample.limiting_factor == "none"
        assert ample.should_backpressure is False

        pressured = recommend_wave_concurrency(
            200,
            snapshot=_make_snapshot(
                ram_available_mb=65536.0,
                pressure_level=PRESSURE_PRESSURED,
                pressure_score=0.82,
            ),
        )
        assert 1 <= pressured.recommended_concurrency < 200
        assert pressured.should_backpressure is True

        critical = recommend_wave_concurrency(
            200,
            snapshot=_make_snapshot(
                ram_available_mb=65536.0,
                pressure_level=PRESSURE_CRITICAL,
                pressure_score=0.95,
            ),
        )
        assert critical.recommended_concurrency == 0
        assert critical.limiting_factor == "pressure"
        assert critical.should_backpressure is True

        ram_exhausted = recommend_wave_concurrency(
            100,
            snapshot=_make_snapshot(
                ram_available_mb=64.0,
                pressure_level=PRESSURE_AMPLE,
                pressure_score=0.50,
            ),
            ram_per_agent_mb=128.0,
        )
        assert ram_exhausted.recommended_concurrency == 0
        assert ram_exhausted.limiting_factor == "ram"
        assert ram_exhausted.should_backpressure is True

        rate_limited = recommend_wave_concurrency(
            200,
            snapshot=_make_snapshot(
                ram_available_mb=131072.0,
                pressure_level=PRESSURE_AMPLE,
                pressure_score=0.20,
            ),
            retry_after_seconds=10.0,
            rate_limit_429_count=2,
        )
        assert 1 <= rate_limited.recommended_concurrency < 200
        assert rate_limited.limiting_factor == "rate_limit"
        assert rate_limited.should_backpressure is True

    def test_allocate_wave_headroom_integrates_arbitration(self, tmp_path: Path) -> None:
        broker = CrossRepoHeadroomBroker(
            broker_dir=tmp_path,
            telemetry_sampler=lambda: _make_snapshot(
                ram_available_mb=65536.0,
                cpu_count=32,
                pressure_level=PRESSURE_AMPLE,
                pressure_score=0.25,
            ),
        )
        rec = broker.allocate_wave_headroom("repo-main", 120, ram_per_agent_mb=128.0)
        assert rec.recommended_concurrency == 120
        assert rec.active_tenants == 1
        assert rec.to_dict()["recommended_concurrency"] == 120

    def test_corrupted_tenants_json_fails_closed(self, tmp_path: Path) -> None:
        tenants_path = tmp_path / "tenants.json"
        tenants_path.write_text("{not-valid-json", encoding="utf-8")
        broker = CrossRepoHeadroomBroker(
            broker_dir=tmp_path,
            telemetry_sampler=lambda: _make_snapshot(),
        )
        assert broker.list_active_tenants() == ()

        # Writing a new heartbeat cleanly overwrites the corrupted file.
        broker.heartbeat("repo-recovered")
        parsed = json.loads(tenants_path.read_text(encoding="utf-8"))
        assert "repo-recovered" in parsed["tenants"]

    def test_invalid_inputs_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="stale_ttl_seconds"):
            CrossRepoHeadroomBroker(broker_dir=tmp_path, stale_ttl_seconds=0.0)
        with pytest.raises(ValueError, match="stale_ttl_seconds"):
            CrossRepoHeadroomBroker(broker_dir=tmp_path, stale_ttl_seconds=-5.0)

        broker = CrossRepoHeadroomBroker(
            broker_dir=tmp_path,
            telemetry_sampler=lambda: _make_snapshot(),
        )
        with pytest.raises(ValueError, match="repo_id"):
            broker.heartbeat("")
        with pytest.raises(ValueError, match="repo_id"):
            broker.arbitrate("   ")
