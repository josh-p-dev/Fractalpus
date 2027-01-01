"""Behavioral tests for YS-2 Read-Only UIA Perception Snapshot Cache (#7657)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric.native_uia_cache_bridge import (
    create_uia_readonly_snapshot_cache,
)
from fractalpus.world_fabric.uia_readonly_snapshot_cache import (
    UIAReadOnlySnapshotCache,
)


class _FakeClock:
    def __init__(self, start_ms: int = 1000) -> None:
        self._now = start_ms

    def __call__(self) -> int:
        return self._now

    def advance(self, delta_ms: int) -> None:
        self._now += delta_ms


def test_cold_miss_then_warm_cross_seat_hit() -> None:
    clock = _FakeClock()
    cache = UIAReadOnlySnapshotCache(
        default_ttl_ms=5000,
        estimated_capture_cost_usd=0.005,
        clock_ms=clock,
    )
    capture_calls = 0

    def capture() -> dict[str, object]:
        nonlocal capture_calls
        capture_calls += 1
        return {"title": "Editor", "nodes": [{"role": "button", "name": "Save"}]}

    miss_res = cache.get_or_capture(
        window_id="win-1",
        tree_hash="hash-a",
        capture_fn=capture,
        seat_id="seat-1",
    )
    assert miss_res["ok"] is True
    assert miss_res["read_only"] is True
    assert miss_res["cache_verdict"] == "miss"
    assert miss_res["cross_seat_reuse"] is False
    assert capture_calls == 1

    hit_res = cache.get_or_capture(
        window_id="win-1",
        tree_hash="hash-a",
        capture_fn=capture,
        seat_id="seat-2",
    )
    assert hit_res["ok"] is True
    assert hit_res["read_only"] is True
    assert hit_res["cost_usd"] == 0.0
    assert hit_res["cache_verdict"] == "hit"
    assert hit_res["cross_seat_reuse"] is True
    assert hit_res["reason_codes"] == ["FRESH"]
    assert capture_calls == 1

    stats = cache.snapshot_stats()
    assert stats["hits"] == 1
    assert stats["misses"] == 1
    assert stats["cross_seat_hits"] == 1
    assert stats["hit_rate"] == 0.5
    assert stats["estimated_cost_saved_usd"] == 0.005


def test_ttl_expiry_invalidation() -> None:
    clock = _FakeClock()
    cache = UIAReadOnlySnapshotCache(default_ttl_ms=100, clock_ms=clock)
    cache.put_snapshot(
        window_id="win-ttl",
        tree_hash="h1",
        snapshot={"title": "Browser"},
        seat_id="seat-1",
    )
    clock.advance(150)

    res = cache.get_snapshot(window_id="win-ttl", tree_hash="h1", seat_id="seat-2")
    assert res["ok"] is False
    assert res["cache_verdict"] == "stale"
    assert "TTL_EXPIRED" in res["reason_codes"]
    assert cache.snapshot_stats()["stale_invalidations"] == 1


def test_tree_hash_focus_geometry_and_epoch_invalidations() -> None:
    clock = _FakeClock()
    cache = UIAReadOnlySnapshotCache(default_ttl_ms=5000, clock_ms=clock)

    # Tree hash mismatch
    cache.put_snapshot(
        window_id="win-hash",
        tree_hash="h1",
        snapshot={"v": 1},
        seat_id="seat-1",
    )
    r_hash = cache.get_snapshot(window_id="win-hash", tree_hash="h2", seat_id="seat-2")
    assert r_hash["ok"] is False
    assert r_hash["cache_verdict"] == "stale"
    assert "TREE_HASH_MISMATCH" in r_hash["reason_codes"]

    # Focus changed
    cache.put_snapshot(
        window_id="win-focus",
        tree_hash="h1",
        snapshot={"v": 1},
        seat_id="seat-1",
    )
    r_focus = cache.get_snapshot(
        window_id="win-focus",
        tree_hash="h1",
        seat_id="seat-2",
        focus_changed=True,
    )
    assert r_focus["ok"] is False
    assert r_focus["cache_verdict"] == "stale"
    assert "FOCUS_CHANGED" in r_focus["reason_codes"]

    # Geometry changed
    cache.put_snapshot(
        window_id="win-geom",
        tree_hash="h1",
        snapshot={"v": 1},
        seat_id="seat-1",
    )
    r_geom = cache.get_snapshot(
        window_id="win-geom",
        tree_hash="h1",
        seat_id="seat-2",
        geometry_changed=True,
    )
    assert r_geom["ok"] is False
    assert r_geom["cache_verdict"] == "stale"
    assert "GEOMETRY_CHANGED" in r_geom["reason_codes"]

    # Epoch regression / stale epoch
    cache.put_snapshot(
        window_id="win-epoch",
        tree_hash="h1",
        snapshot={"v": 1},
        seat_id="seat-1",
        cache_epoch=2,
    )
    r_stale_epoch = cache.get_snapshot(
        window_id="win-epoch",
        tree_hash="h1",
        seat_id="seat-2",
        frame_epoch=5,
    )
    assert r_stale_epoch["ok"] is False
    assert r_stale_epoch["cache_verdict"] == "stale"
    assert "STALE_EPOCH" in r_stale_epoch["reason_codes"]

    cache.put_snapshot(
        window_id="win-epoch-ooo",
        tree_hash="h1",
        snapshot={"v": 1},
        seat_id="seat-1",
        cache_epoch=9,
    )
    r_ooo = cache.get_snapshot(
        window_id="win-epoch-ooo",
        tree_hash="h1",
        seat_id="seat-2",
        frame_epoch=4,
    )
    assert r_ooo["ok"] is False
    assert r_ooo["cache_verdict"] == "stale"
    assert "OUT_OF_ORDER_EPOCH" in r_ooo["reason_codes"]


def test_snapshot_immutability_and_defensive_copy() -> None:
    clock = _FakeClock()
    cache = UIAReadOnlySnapshotCache(clock_ms=clock)
    source: dict[str, object] = {"meta": {"count": 1}, "items": [{"id": "a"}]}
    cache.put_snapshot(window_id="win-imm", tree_hash="h1", snapshot=source)

    # Mutating original input dict must not affect cached snapshot
    meta = source["meta"]
    assert isinstance(meta, dict)
    meta["count"] = 999

    res = cache.get_snapshot(window_id="win-imm", tree_hash="h1")
    assert res["ok"] is True
    snap = res["snapshot"]
    assert snap["meta"]["count"] == 1
    with pytest.raises(TypeError):
        snap["meta"]["count"] = 2
    assert isinstance(snap["items"], tuple)


def test_concurrent_multi_seat_fanout_thread_safety() -> None:
    clock = _FakeClock()
    cache = UIAReadOnlySnapshotCache(default_ttl_ms=5000, clock_ms=clock)
    cache.put_snapshot(
        window_id="win-shared",
        tree_hash="h-shared",
        snapshot={"title": "Shared Desktop"},
        seat_id="seat-0",
    )
    lock = threading.Lock()
    results: list[dict[str, object]] = []

    def worker(seat_idx: int) -> None:
        r = cache.get_snapshot(
            window_id="win-shared",
            tree_hash="h-shared",
            seat_id=f"seat-{seat_idx}",
        )
        with lock:
            results.append(r)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(worker, range(1, 33)))

    assert len(results) == 32
    assert all(r["ok"] is True and r["cost_usd"] == 0.0 and r["cross_seat_reuse"] is True for r in results)
    stats = cache.snapshot_stats()
    assert stats["hits"] == 32
    assert stats["cross_seat_hits"] == 32


def test_bridge_factory_wiring() -> None:
    clock = _FakeClock()
    cache = create_uia_readonly_snapshot_cache(default_ttl_ms=2500, clock_ms=clock)
    assert isinstance(cache, UIAReadOnlySnapshotCache)
    cache.put_snapshot(window_id="win-b", tree_hash="hb", snapshot={"ok": True})
    hit = cache.get_snapshot(window_id="win-b", tree_hash="hb", seat_id="seat-x")
    assert hit["ok"] is True
    assert hit["read_only"] is True
    assert hit["cost_usd"] == 0.0
