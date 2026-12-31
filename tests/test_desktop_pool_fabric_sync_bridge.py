"""Behavioral tests for DP-2 Desktop Pool World-Fabric multi-seat cache bridge."""

from __future__ import annotations

from pathlib import Path

from fractalpus.desktop_pool.fabric_sync_bridge import (
    DECISION_EVICT_STALE,
    DECISION_HIT_FRESH,
    DesktopPoolFabricSyncBridge,
    verify_witness_receipt,
)
from fractalpus.mcp_server.gen3_organs import desktop_pool_fabric_sync_organ
from fractalpus.world_fabric.freshness_decay import FreshnessSignals


def _make_frame(
    width: int,
    height: int,
    *,
    fill: int = 10,
    patch_rect: tuple[int, int, int, int] | None = None,
    patch_value: int = 240,
) -> bytes:
    """Create a deterministic RGBA raw frame buffer with an optional mutated rectangle."""
    buf = bytearray([fill] * (width * height * 4))
    if patch_rect is not None:
        px, py, pw, ph = patch_rect
        for y in range(py, min(py + ph, height)):
            for x in range(px, min(px + pw, width)):
                offset = (y * width + x) * 4
                buf[offset : offset + 4] = bytes([patch_value, patch_value, patch_value, 255])
    return bytes(buf)


def test_multi_seat_write_back_and_superlinear_compounding() -> None:
    """Seat 1 write-back serves Seats 2..N with hit_rate(N) > hit_rate(1) and valid witness."""
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)
    base_ts = 1000.0

    bridge.publish_grounding(
        "seat-1",
        "btn-submit",
        (10, 10, 40, 20),
        source="jev",
        label="Submit",
        confidence=0.98,
        cached_at=base_ts,
    )
    bridge.publish_grounding(
        "seat-1",
        "input-search",
        (140, 10, 50, 24),
        source="uia",
        label="Search",
        confidence=0.95,
        cached_at=base_ts,
    )

    for seat_idx in range(2, 7):
        seat_id = f"seat-{seat_idx}"
        res_btn = bridge.lookup_grounding(seat_id, "btn-submit", now_ts=base_ts + 1.0)
        res_search = bridge.lookup_grounding(seat_id, "input-search", now_ts=base_ts + 1.0)
        assert res_btn.hit is True
        assert res_btn.freshness_decision is not None
        assert res_btn.freshness_decision.decision == DECISION_HIT_FRESH
        assert res_btn.receipt.cross_agent_reuse is True

        assert res_search.hit is True
        assert res_search.freshness_decision is not None
        assert res_search.freshness_decision.decision == DECISION_HIT_FRESH
        assert res_search.receipt.cross_agent_reuse is True

    metrics = bridge.get_metrics()
    assert metrics.active_seats == 6
    assert metrics.scaling.hit_rate_n > metrics.scaling.hit_rate_1
    assert metrics.scaling.read_share_lift > 0.0
    assert metrics.scaling.cross_agent_reuse_hits == 10
    assert metrics.scaling.coherency_verified is True
    assert metrics.witness_valid is True
    assert verify_witness_receipt(metrics.witness_receipt) is True


def test_dirty_tile_invalidation_and_frame_diff_coherency() -> None:
    """Dirty-region and frame-diff invalidation evict only overlapping boxes, keeping clean tiles hot."""
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)
    base_ts = 2000.0

    # Baseline frame (128x64 -> 2 tiles: (0,0) and (1,0))
    frame_v1 = _make_frame(128, 64, fill=20)
    bridge.apply_frame_diff(frame_v1, 128, 64, frame_id="f1")

    bridge.publish_grounding(
        "seat-1",
        "left-box",
        (8, 8, 32, 32),
        source="jev",
        label="Left",
        confidence=0.97,
        cached_at=base_ts,
    )
    bridge.publish_grounding(
        "seat-1",
        "right-box",
        (72, 8, 32, 32),
        source="jev",
        label="Right",
        confidence=0.97,
        cached_at=base_ts,
    )

    # Mutate only the left tile (0,0) in frame_v2
    frame_v2 = _make_frame(128, 64, fill=20, patch_rect=(10, 10, 16, 16), patch_value=250)
    diff = bridge.apply_frame_diff(frame_v2, 128, 64, frame_id="f2")
    assert diff.dirty_tiles == ((0, 0),)
    assert diff.invalidated_box_ids == ("left-box",)
    assert diff.preserved_box_count == 1

    # Left box is a miss for seat-2; right box remains hot
    miss_left = bridge.lookup_grounding("seat-2", "left-box", now_ts=base_ts + 0.5)
    hit_right = bridge.lookup_grounding("seat-2", "right-box", now_ts=base_ts + 0.5)
    assert miss_left.hit is False
    assert hit_right.hit is True

    # Explicit region invalidation on right box evicts it cleanly
    inv = bridge.invalidate_dirty_tiles(70, 0, 40, 40, reason="right_panel_scroll")
    assert inv.invalidated_box_ids == ("right-box",)
    assert inv.remaining_box_count == 0
    miss_right = bridge.lookup_grounding("seat-3", "right-box", now_ts=base_ts + 1.0)
    assert miss_right.hit is False


def test_freshness_decay_evicts_stale_entries_without_corrupting_fresh_ones() -> None:
    """Stale entries are evicted on lookup when decayed below policy threshold."""
    bridge = DesktopPoolFabricSyncBridge(tile_size=64)
    base_ts = 3000.0

    bridge.publish_grounding(
        "seat-1",
        "stale-box",
        (10, 10, 20, 20),
        source="jev",
        label="Stale",
        confidence=0.95,
        cached_at=base_ts,
    )
    bridge.publish_grounding(
        "seat-1",
        "fresh-box",
        (10, 10, 20, 20),
        source="jev",
        label="Fresh",
        confidence=0.99,
        cached_at=base_ts + 120.0,
    )

    # Lookup stale-box after 120s (4 half-lives) -> DECISION_EVICT_STALE
    stale_res = bridge.lookup_grounding(
        "seat-2",
        "stale-box",
        signals=FreshnessSignals(pixel_delta_magnitude=0.5),
        now_ts=base_ts + 120.0,
    )
    assert stale_res.hit is False
    assert stale_res.evicted_stale is True
    assert stale_res.freshness_decision is not None
    assert stale_res.freshness_decision.decision == DECISION_EVICT_STALE

    # Overlapping fresh-box must still hit cleanly
    fresh_res = bridge.lookup_grounding("seat-2", "fresh-box", now_ts=base_ts + 120.5)
    assert fresh_res.hit is True
    assert fresh_res.freshness_decision is not None
    assert fresh_res.freshness_decision.decision == DECISION_HIT_FRESH

    metrics = bridge.get_metrics()
    assert metrics.evicted_stale_count == 1


def test_gen3_organ_live_entrypoint_dispatch(tmp_path: Path) -> None:
    """Verify Gen-3 organ cell dispatches status, publish, lookup, invalidate, and metrics."""
    pool_id = "test-pool-dp2"

    status_resp = desktop_pool_fabric_sync_organ.handle(
        {"action": "status", "pool_id": pool_id, "reset": True},
        tmp_path,
    )
    assert status_resp["ok"] is True
    assert status_resp["organ"] == "desktop_pool_fabric_sync"
    assert status_resp["boxes_cached"] == 0

    pub_resp = desktop_pool_fabric_sync_organ.handle(
        {
            "action": "publish",
            "pool_id": pool_id,
            "seat_id": "seat-a",
            "box_id": "nav-home",
            "bbox": [12, 12, 36, 24],
            "source": "jev",
            "label": "Home",
            "confidence": 0.96,
            "cached_at": 5000.0,
        },
        tmp_path,
    )
    assert pub_resp["ok"] is True
    assert pub_resp["entry"]["box_id"] == "nav-home"

    lookup_resp = desktop_pool_fabric_sync_organ.handle(
        {
            "action": "lookup",
            "pool_id": pool_id,
            "seat_id": "seat-b",
            "box_id": "nav-home",
            "now_ts": 5001.0,
        },
        tmp_path,
    )
    assert lookup_resp["ok"] is True
    assert lookup_resp["result"]["hit"] is True

    metrics_resp = desktop_pool_fabric_sync_organ.handle(
        {"action": "metrics", "pool_id": pool_id},
        tmp_path,
    )
    assert metrics_resp["ok"] is True
    assert metrics_resp["witness_valid"] is True
    assert metrics_resp["metrics"]["active_seats"] == 2
    assert metrics_resp["metrics"]["scaling"]["hit_rate_n"] > metrics_resp["metrics"]["scaling"]["hit_rate_1"]

    inv_resp = desktop_pool_fabric_sync_organ.handle(
        {
            "action": "invalidate",
            "pool_id": pool_id,
            "region": [0, 0, 64, 64],
            "reason": "header_refresh",
        },
        tmp_path,
    )
    assert inv_resp["ok"] is True
    assert inv_resp["invalidated_box_ids"] == ["nav-home"]
    assert inv_resp["remaining_box_count"] == 0

    bad_resp = desktop_pool_fabric_sync_organ.handle(
        {"action": "unknown_action", "pool_id": pool_id},
        tmp_path,
    )
    assert bad_resp["ok"] is False
