"""Behavioral tests for YS-3 hosted ``jev-1.16.0`` visual grounding fanout cache."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fractalpus.world_fabric.jev_grounding_fanout_cache import (
    JevGroundingFanoutCache,
    JevGroundingResponse,
)
from fractalpus.world_fabric.shared_grounding_cache import (
    SharedGroundingCache,
    create_jev_grounding_fanout_cache,
)


def test_cold_hosted_jev_call_emits_provenance_receipt() -> None:
    cache = JevGroundingFanoutCache(cold_baseline_cost_usd=0.004)
    calls = 0

    def resolver(surface_id: str, query_key: str, frame_version: int) -> JevGroundingResponse:
        nonlocal calls
        calls += 1
        return JevGroundingResponse(
            bbox=(10, 20, 100, 40),
            label="Submit",
            confidence=0.97,
            cost_usd=0.004,
            request_id="req-cold-1",
        )

    res = cache.get_or_resolve(
        "win-1",
        "btn-submit",
        resolver,
        seat_id="seat-a",
        frame_version=1,
    )

    assert calls == 1
    assert res.hit is False
    assert res.coalesced is False
    assert res.model == "jev-1.16.0"
    assert res.execution_mode == "hosted_api"
    assert res.receipt is not None
    assert res.receipt.execution_mode == "hosted_api"
    assert res.receipt.model_slug == "jev-1.16.0"
    assert res.receipt.is_local is False
    assert len(res.receipt.receipt_sha256) == 64

    metrics = cache.snapshot_metrics()
    assert metrics.misses == 1
    assert metrics.hits == 0
    assert metrics.hosted_jev_calls == 1
    assert len(metrics.receipts) == 1


def test_cross_seat_fanout_scales_hit_rate_and_lowers_cost_and_latency() -> None:
    cache = JevGroundingFanoutCache(cold_baseline_cost_usd=0.005)
    calls = 0

    def resolver(surface_id: str, query_key: str, frame_version: int) -> JevGroundingResponse:
        nonlocal calls
        calls += 1
        time.sleep(0.015)
        return JevGroundingResponse(
            bbox=(24, 48, 120, 32),
            label="Search",
            confidence=0.99,
            cost_usd=0.005,
            request_id="req-fanout-1",
        )

    for i in range(10):
        cache.get_or_resolve(
            "surf-1",
            "search-box",
            resolver,
            seat_id=f"seat-{i}",
            frame_version=2,
        )
    m10 = cache.snapshot_metrics()

    for i in range(10, 120):
        cache.get_or_resolve(
            "surf-1",
            "search-box",
            resolver,
            seat_id=f"seat-{i}",
            frame_version=2,
        )
    m120 = cache.snapshot_metrics()

    assert calls == 1
    assert m10.hosted_jev_calls == 1
    assert m120.hosted_jev_calls == 1
    assert m120.hit_rate > m10.hit_rate
    assert m120.hit_rate == 119 / 120
    assert m120.cross_seat_reuse_hits == 119
    assert m120.mean_latency_ms < m10.mean_latency_ms
    assert m120.estimated_cost_saved_usd > m10.estimated_cost_saved_usd


def test_single_flight_coalesces_concurrent_cold_seats() -> None:
    cache = JevGroundingFanoutCache(cold_baseline_cost_usd=0.002)
    calls = 0
    call_lock = threading.Lock()
    barrier = threading.Barrier(12)

    def resolver(surface_id: str, query_key: str, frame_version: int) -> JevGroundingResponse:
        nonlocal calls
        with call_lock:
            calls += 1
        time.sleep(0.03)
        return JevGroundingResponse(
            bbox=(5, 5, 80, 30),
            label="Run",
            confidence=0.95,
            cost_usd=0.002,
            request_id="req-sf-1",
        )

    def worker(idx: int) -> tuple[bool, bool, tuple[int, int, int, int]]:
        barrier.wait()
        res = cache.get_or_resolve(
            "surf-sf",
            "btn-run",
            resolver,
            seat_id=f"seat-{idx}",
            frame_version=3,
        )
        return (res.hit, res.coalesced, res.bbox)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(worker, range(12)))

    assert calls == 1
    assert all(bbox == (5, 5, 80, 30) for _, _, bbox in results)
    assert sum(1 for hit, _, _ in results if not hit) == 1
    assert sum(1 for _, coalesced, _ in results if coalesced) == 11

    metrics = cache.snapshot_metrics()
    assert metrics.hosted_jev_calls == 1
    assert metrics.coalesced_waiters == 11
    assert metrics.cross_seat_reuse_hits == 11


def test_dirty_region_and_surface_invalidation_force_fresh_call() -> None:
    cache = JevGroundingFanoutCache()
    calls = 0

    def resolver(surface_id: str, query_key: str, frame_version: int) -> JevGroundingResponse:
        nonlocal calls
        calls += 1
        return JevGroundingResponse(
            bbox=(10, 10, 50, 50),
            label=f"v{calls}",
            confidence=0.96,
            cost_usd=0.002,
            request_id=f"req-inv-{calls}",
        )

    first = cache.get_or_resolve("surf-inv", "box-a", resolver, seat_id="s1", frame_version=1)
    assert first.label == "v1"
    assert calls == 1

    invalidated = cache.invalidate_region("surf-inv", 20, 20, 10, 10, reason="dirty_tile")
    assert "box-a" in invalidated

    second = cache.get_or_resolve("surf-inv", "box-a", resolver, seat_id="s2", frame_version=1)
    assert second.label == "v2"
    assert second.hit is False
    assert calls == 2

    dropped = cache.invalidate_surface("surf-inv", reason="surface_reset")
    assert dropped == 1

    third = cache.get_or_resolve("surf-inv", "box-a", resolver, seat_id="s3", frame_version=1)
    assert third.label == "v3"
    assert third.hit is False
    assert calls == 3

    metrics = cache.snapshot_metrics()
    assert metrics.hosted_jev_calls == 3
    assert len(metrics.receipts) == 3


def test_shared_grounding_cache_factory_entrypoint() -> None:
    backing = SharedGroundingCache()
    fanout = create_jev_grounding_fanout_cache(backing, cold_baseline_cost_usd=0.003)
    assert isinstance(fanout, JevGroundingFanoutCache)
    assert fanout.cache is backing
