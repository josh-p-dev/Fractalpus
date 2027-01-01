"""Multi-reader scale & freshness behavioral tests for world_fabric native bridges.

Exercises 10 -> 100+ concurrent reader threads across all 9 pure-stdlib
``fractalpus/world_fabric/native_*_bridge.py`` modules:
- native_dirty_hash_bridge
- native_freshness_decay_bridge
- native_hwnd_bounds_bridge
- native_read_share_metrics_bridge
- native_share_hit_bridge
- native_surface_id_bridge
- native_tile_coherence_bridge
- native_tile_cohere_bridge
- native_uia_cache_bridge
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from fractalpus.world_fabric import (
    native_dirty_hash_bridge,
    native_freshness_decay_bridge,
    native_hwnd_bounds_bridge,
    native_read_share_metrics_bridge,
    native_share_hit_bridge,
    native_surface_id_bridge,
    native_tile_cohere_bridge,
    native_tile_coherence_bridge,
    native_uia_cache_bridge,
)


@pytest.mark.parametrize("reader_count", [12, 120])
def test_dirty_hash_bridge_concurrent_readers_and_epoch_validation(reader_count: int) -> None:
    prev = [
        {"tile_id": "t0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "t1", "x": 1, "y": 0, "digest": "bbb"},
    ]
    curr = [
        {"tile_id": "t0", "x": 0, "y": 0, "digest": "aaa"},
        {"tile_id": "t1", "x": 1, "y": 0, "digest": "ccc"},
        {"tile_id": "t2", "x": 2, "y": 0, "digest": "ddd"},
    ]

    def _read(idx: int) -> dict:
        if idx % 10 == 0:
            return native_dirty_hash_bridge.compute_dirty_hash_delta(
                prev, curr, prev_epoch=5, curr_epoch=4, binary_path="nonexistent_bin"
            )
        if idx % 11 == 0:
            return native_dirty_hash_bridge.compute_dirty_hash_delta(
                prev, curr, prev_epoch=-1, binary_path="nonexistent_bin"
            )
        return native_dirty_hash_bridge.compute_dirty_hash_delta(
            prev, curr, prev_epoch=4, curr_epoch=5, binary_path="nonexistent_bin"
        )

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        results = list(pool.map(_read, range(reader_count)))

    assert len(results) == reader_count
    for idx, res in enumerate(results):
        if idx % 10 == 0:
            assert res["ok"] is False
            assert res["error"] == "STALE_EPOCH"
        elif idx % 11 == 0:
            assert res["ok"] is False
            assert res["error"] == "INVALID_EPOCH"
        else:
            assert res["ok"] is True
            assert res["changed_count"] == 2
            assert res["unchanged_count"] == 1
            assert res["read_only"] is True


@pytest.mark.parametrize("reader_count", [12, 120])
def test_freshness_decay_bridge_concurrent_readers(reader_count: int) -> None:
    def _read(idx: int) -> dict:
        if idx % 5 == 0:
            return native_freshness_decay_bridge.score_freshness_decay_stdlib(
                {
                    "base_confidence": 0.98,
                    "source": "jev",
                    "elapsed_seconds": 1.0,
                    "entry_epoch": 1,
                    "current_epoch": 2,
                }
            )
        return native_freshness_decay_bridge.score_freshness_decay_stdlib(
            {
                "base_confidence": 0.98,
                "source": "jev",
                "elapsed_seconds": 0.5,
                "entry_epoch": 2,
                "current_epoch": 2,
            }
        )

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        results = list(pool.map(_read, range(reader_count)))

    for idx, res in enumerate(results):
        assert res["ok"] is True
        if idx % 5 == 0:
            assert res["decision"] == "evict_stale"
            assert res["reason"] == "stale_epoch"
        else:
            assert res["decision"] == "hit_fresh"
            assert res["effective_confidence"] >= 0.78


@pytest.mark.parametrize("reader_count", [12, 120])
def test_hwnd_bounds_bridge_concurrent_readers(reader_count: int) -> None:
    def _read(idx: int) -> dict:
        return native_hwnd_bounds_bridge.canonicalize_hwnd_bounds_stdlib(
            {
                "left": 0,
                "top": 0,
                "right": 1920,
                "bottom": 1080,
                "dpi": 96,
                "monitor_left": 0,
                "monitor_top": 0,
                "monitor_right": 1920,
                "monitor_bottom": 1080,
                "cache_epoch": 1 if idx % 6 == 0 else 2,
                "frame_epoch": 2,
            }
        )

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        results = list(pool.map(_read, range(reader_count)))

    for idx, res in enumerate(results):
        assert res["ok"] is True
        assert res["read_only"] is True
        if idx % 6 == 0:
            assert res["is_stale_epoch"] is True
            assert "STALE_EPOCH" in res["flags"]
        else:
            assert res["is_stale_epoch"] is False
            assert "OK" in res["flags"]


@pytest.mark.parametrize("reader_count", [12, 120])
def test_read_share_and_share_hit_bridges_concurrent_readers(reader_count: int) -> None:
    payload = {
        "total_lookups": 100,
        "hits": 90,
        "stale_read_faults": 0,
        "cross_agent_reuse_hits": 70,
        "solo_hits": 20,
        "unique_keys": 10,
        "total_latency_ms": 100.0,
        "total_cold_latency_ms": 1000.0,
        "total_cost_usd": 0.1,
        "total_cold_cost_usd": 1.0,
        "bytes_served": 1000,
        "cold_baseline_bytes": 10000,
    }

    def _read_metrics(_: int) -> dict:
        return native_read_share_metrics_bridge.score_read_share_metrics_stdlib(payload)

    def _read_hit(_: int) -> dict:
        return native_share_hit_bridge.score_share_hit_stdlib(payload)

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        metrics_res = list(pool.map(_read_metrics, range(reader_count)))
        hit_res = list(pool.map(_read_hit, range(reader_count)))

    for res in metrics_res:
        assert res["ok"] is True
        assert res["coherency_verified"] is True
        assert res["is_superlinear"] is True
    for res in hit_res:
        assert res["ok"] is True
        assert res["coherency_verified"] is True
        assert res["fan_out_multiplier"] == pytest.approx(8.0)


@pytest.mark.parametrize("reader_count", [12, 120])
def test_surface_id_bridge_concurrent_readers(reader_count: int) -> None:
    payload = {
        "surface_id": "  Main   Window  ",
        "bounds": {"x1": 0, "y1": 0, "x2": 100, "y2": 100},
        "dirty_regions": [
            {"x1": 0, "y1": 0, "x2": 20, "y2": 20},
            {"x1": 10, "y1": 10, "x2": 40, "y2": 40},
        ],
    }

    def _read(_: int) -> dict:
        return native_surface_id_bridge._canonicalize_fallback(payload)

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        results = list(pool.map(_read, range(reader_count)))

    fingerprints = {r["fingerprint"] for r in results}
    assert len(fingerprints) == 1
    assert all(r["ok"] is True and r["surface_id"] == "main window" for r in results)


@pytest.mark.parametrize("reader_count", [12, 120])
def test_tile_coherence_and_cohere_bridges_concurrent_readers(reader_count: int) -> None:
    def _read_coherence(idx: int) -> dict:
        return native_tile_coherence_bridge.evaluate_tile_coherence_stdlib(
            {
                "tile_id": f"tile-{idx}",
                "cache_gen": 1 if idx % 4 == 0 else 2,
                "frame_gen": 2,
                "cache_epoch": 3,
                "frame_epoch": 3,
                "cache_hash": "abc",
                "frame_hash": "abc",
                "ttl_ms": 5000,
                "age_ms": 100,
            }
        )

    def _read_cohere(idx: int) -> dict:
        tile_epoch = 1 if idx % 4 == 0 else 3
        return native_tile_cohere_bridge.check_tile_coherence(
            3,
            2,
            [{"tile_key": f"k-{idx}", "tile_epoch": tile_epoch, "digest": "xyz"}],
            prefer_blood=False,
        )

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        coherence_res = list(pool.map(_read_coherence, range(reader_count)))
        cohere_res = list(pool.map(_read_cohere, range(reader_count)))

    for idx, res in enumerate(coherence_res):
        assert res["ok"] is True
        if idx % 4 == 0:
            assert res["coherent"] is False
            assert res["action"] == "invalidate"
        else:
            assert res["coherent"] is True
            assert res["action"] == "hit"

    for idx, res in enumerate(cohere_res):
        assert res["ok"] is True
        if idx % 4 == 0:
            assert res["coherent"] is False
            assert res["verdict"] == "stale_tiles"
        else:
            assert res["coherent"] is True
            assert res["verdict"] == "coherent"


@pytest.mark.parametrize("reader_count", [12, 120])
def test_uia_cache_bridge_concurrent_readers(reader_count: int) -> None:
    def _read(idx: int) -> dict:
        return native_uia_cache_bridge.evaluate_uia_cache_stdlib(
            {
                "window_id": "win-1",
                "tree_hash": "h1",
                "cached_tree_hash": "h1",
                "age_ms": 6000 if idx % 3 == 0 else 100,
                "ttl_ms": 5000,
                "cache_epoch": 2,
                "frame_epoch": 2,
            }
        )

    with ThreadPoolExecutor(max_workers=reader_count) as pool:
        results = list(pool.map(_read, range(reader_count)))

    for idx, res in enumerate(results):
        assert res["ok"] is True
        assert res["read_only"] is True
        if idx % 3 == 0:
            assert res["verdict"] == "stale"
            assert res["is_fresh"] is False
            assert "TTL_EXPIRED" in res["reason_codes"]
        else:
            assert res["verdict"] == "hit"
            assert res["is_fresh"] is True
