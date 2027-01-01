"""Behavioral tests for the cross-seat tile-diff and occlusion invalidation bus."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.world_fabric.occlusion_invalidation_bus import (
    OcclusionInvalidationBus,
    rects_intersect,
    validate_rect,
)
from fractalpus.world_fabric.perceptual_dedup_broker import (
    FrameTileDigest,
    PerceptualDedupBroker,
)


def test_rect_validation_and_intersection() -> None:
    assert validate_rect((10, 20, 100, 50)) == (10, 20, 100, 50)
    assert rects_intersect((0, 0, 100, 100), (50, 50, 100, 100)) is True
    assert rects_intersect((0, 0, 100, 100), (100, 0, 50, 50)) is False
    assert rects_intersect((0, 0, 100, 100), (0, 100, 50, 50)) is False

    with pytest.raises(ValueError):
        validate_rect((0, 0, 0, 10))
    with pytest.raises(ValueError):
        validate_rect((0, 0, 10, -5))
    with pytest.raises(ValueError):
        validate_rect((True, 0, 10, 10))


def test_sibling_seat_selective_invalidation_keeps_unaffected_tiles_warm() -> None:
    bus = OcclusionInvalidationBus()
    broker_a = PerceptualDedupBroker(default_ttl_s=30.0)
    broker_b = PerceptualDedupBroker(default_ttl_s=30.0)
    broker_a.attach_occlusion_bus(bus, seat_id="seat-alpha")
    broker_b.attach_occlusion_bus(bus, seat_id="seat-beta")

    hit_tile = FrameTileDigest("surface-main", "tile-hit", "h1", rect=(0, 0, 100, 100))
    warm_tile = FrameTileDigest("surface-main", "tile-warm", "h2", rect=(200, 200, 100, 100))
    other_surface = FrameTileDigest("surface-side", "tile-other", "h3", rect=(0, 0, 100, 100))

    for broker in (broker_a, broker_b):
        broker.resolve(hit_tile, lambda: "v1-hit")
        broker.resolve(warm_tile, lambda: "v1-warm")
        broker.resolve(other_surface, lambda: "v1-other")

    receipts = bus.broadcast_z_order_change(
        source_seat_id="seat-alpha",
        target_surface_id="surface-main",
        occluder_surface_id="surface-modal",
        z_order_before=1,
        z_order_after=5,
        occluded_rects=[(20, 20, 50, 50)],
        reason="modal raised over top-left tile",
    )
    assert len(receipts) == 2
    for receipt in receipts:
        assert receipt.invalidated_tile_keys == ("tile-hit",)
        assert receipt.invalidated_count == 1
        assert receipt.kept_warm_count == 2
        assert receipt.whole_surface is False

    # Warm tiles remain cached_hit without recompute; occluded tile recomputes
    for broker in (broker_a, broker_b):
        res_warm = broker.resolve(warm_tile, lambda: "should-not-run")
        assert res_warm.receipt.provenance == "cached_hit"
        res_other = broker.resolve(other_surface, lambda: "should-not-run")
        assert res_other.receipt.provenance == "cached_hit"
        res_hit = broker.resolve(hit_tile, lambda: "v2-hit")
        assert res_hit.receipt.provenance == "fresh_miss"
        assert res_hit.value == "v2-hit"

    snap = bus.snapshot()
    assert snap.published_events == 1
    assert snap.delivered_events == 2
    assert snap.total_invalidated_tiles == 2
    assert snap.total_kept_warm_tiles == 4
    assert snap.active_subscribers == 2
    assert snap.subscriber_errors == 0


def test_whole_surface_invalidation_when_rects_empty() -> None:
    broker = PerceptualDedupBroker(default_ttl_s=30.0)
    bus = broker.create_occlusion_bus(seat_id="seat-solo")

    broker.resolve(FrameTileDigest("surf-1", "t1", "h1", rect=(0, 0, 50, 50)), lambda: "a")
    broker.resolve(FrameTileDigest("surf-1", "t2", "h2", rect=(100, 100, 50, 50)), lambda: "b")
    broker.resolve(FrameTileDigest("surf-2", "t3", "h3", rect=(0, 0, 50, 50)), lambda: "c")

    receipts = bus.publish(
        "window_minimized",
        source_seat_id="seat-solo",
        target_surface_id="surf-1",
        occluded_rects=(),
    )
    assert len(receipts) == 1
    assert receipts[0].whole_surface is True
    assert receipts[0].invalidated_count == 2
    assert receipts[0].kept_warm_count == 1


def test_none_rect_tile_is_conservatively_invalidated() -> None:
    broker = PerceptualDedupBroker(default_ttl_s=30.0)
    bus = broker.create_occlusion_bus(seat_id="seat-1")

    no_rect = FrameTileDigest("surf-1", "full-frame", "h1", rect=None)
    far_rect = FrameTileDigest("surf-1", "far-tile", "h2", rect=(500, 500, 50, 50))
    broker.resolve(no_rect, lambda: "frame")
    broker.resolve(far_rect, lambda: "far")

    receipts = bus.broadcast_occlusion(
        source_seat_id="seat-1",
        target_surface_id="surf-1",
        occluded_rects=[(0, 0, 10, 10)],
    )
    assert receipts[0].invalidated_tile_keys == ("full-frame",)
    assert receipts[0].kept_warm_count == 1


def test_detach_unsubscribe_and_persist_receipts(tmp_path: Path) -> None:
    broker = PerceptualDedupBroker(default_ttl_s=30.0)
    bus = broker.create_occlusion_bus(seat_id="seat-1")
    broker.resolve(FrameTileDigest("surf-1", "t1", "h1", rect=(0, 0, 50, 50)), lambda: "v1")

    bus.broadcast_tile_diff(
        source_seat_id="seat-1",
        target_surface_id="surf-1",
        dirty_rects=[(0, 0, 10, 10)],
        reason="cursor blink",
    )
    out_file = tmp_path / "receipts.json"
    saved = bus.persist_receipts(out_file)
    assert saved == out_file
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["snapshot"]["published_events"] == 1
    assert data["snapshot"]["total_invalidated_tiles"] == 1
    assert len(data["events"]) == 1
    assert len(data["receipts"]) == 1

    broker.detach_occlusion_bus()
    assert broker.occlusion_bus is None
    assert bus.snapshot().active_subscribers == 0
    assert bus.unsubscribe("nonexistent") is False


def test_concurrent_publish_and_resolve_thread_safety() -> None:
    bus = OcclusionInvalidationBus()
    broker = PerceptualDedupBroker(default_ttl_s=30.0)
    broker.attach_occlusion_bus(bus, seat_id="seat-main")

    stop = threading.Event()

    def publisher() -> None:
        try:
            for i in range(25):
                bus.broadcast_tile_diff(
                    source_seat_id="seat-other",
                    target_surface_id="surf-live",
                    dirty_rects=[(i % 4 * 10, 0, 20, 20)],
                )
        finally:
            stop.set()

    def resolver() -> None:
        counter = 0
        while not stop.is_set() or counter < 25:
            d = FrameTileDigest("surf-live", f"t-{counter % 4}", "h", rect=(0, 0, 40, 40))
            broker.resolve(d, lambda c=counter: f"val-{c}")
            counter += 1

    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(publisher), pool.submit(resolver), pool.submit(resolver)]
        for f in futs:
            f.result(timeout=10.0)

    assert bus.snapshot().published_events == 25
    assert len(bus.recent_events(limit=5)) == 5
