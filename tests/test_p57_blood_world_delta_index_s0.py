"""Live-entrypoint tests for P57.1 Blood world_delta_index_s0 spatial dirty-tile index."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from fractalpus.ghost_hands.shared_world_state import (
    WORLD_DELTA_INDEX_S0_ENV_VAR,
    SharedWorldStateFabric,
    SpatialBBox,
    SpatialTileEntry,
    batch_query_spatial_dirty_tiles,
    discover_spatial_index_s0_binary,
    query_spatial_dirty_tiles,
)
from fractalpus.ghost_hands.world_fabric_telemetry import (
    WorldFabricTelemetryAggregator,
    run_spatial_superlinear_benchmark,
)
from fractalpus.ghost_hands.world_merkle_bridge import fnv1a_64_hex


def _sample_tiles(now_ms: int) -> list[SpatialTileEntry]:
    return [
        SpatialTileEntry(
            tile_id="tile-a",
            x0=0,
            y0=0,
            x1=64,
            y1=64,
            dirty_hash="hash-a1",
            payload_json='{"region":"nw"}',
            updated_at_ms=now_ms - 1_000,
            ttl_ms=10_000,
            author_agent_id="agent-1",
        ),
        SpatialTileEntry(
            tile_id="tile-b",
            x0=64,
            y0=0,
            x1=128,
            y1=64,
            dirty_hash="hash-b1",
            payload_json='{"region":"ne"}',
            updated_at_ms=now_ms - 2_000,
            ttl_ms=10_000,
            author_agent_id="agent-2",
        ),
        SpatialTileEntry(
            tile_id="tile-c",
            x0=32,
            y0=32,
            x1=96,
            y1=96,
            dirty_hash="hash-c1",
            payload_json='{"region":"center"}',
            updated_at_ms=now_ms - 8_000,
            ttl_ms=10_000,
            author_agent_id="agent-3",
        ),
        SpatialTileEntry(
            tile_id="tile-expired",
            x0=0,
            y0=0,
            x1=64,
            y1=64,
            dirty_hash="hash-exp",
            payload_json='{"region":"old"}',
            updated_at_ms=now_ms - 15_000,
            ttl_ms=10_000,
            author_agent_id="agent-4",
        ),
    ]


def test_query_spatial_dirty_tiles_python_and_native_parity() -> None:
    now_ms = 1_700_000_000_000
    tiles = _sample_tiles(now_ms)
    query_bbox = SpatialBBox(x0=10, y0=10, x1=64, y1=64)

    py_res = query_spatial_dirty_tiles(
        tiles,
        query_bbox,
        now_ms=now_ms,
        min_freshness=0.0,
        prefer_native=False,
    )
    assert py_res["ok"] is True
    assert py_res["op"] == "spatial_query"
    assert py_res["backend"] == "python_fallback"
    assert py_res["expired_count"] == 1
    assert py_res["hit_count"] == 2
    assert [h["tile_id"] for h in py_res["hits"]] == ["tile-a", "tile-c"]
    expected_hash = fnv1a_64_hex("tile-a=hash-a1,tile-c=hash-c1")
    assert py_res["spatial_hash"] == expected_hash

    if discover_spatial_index_s0_binary() is not None:
        native_res = query_spatial_dirty_tiles(
            tiles,
            query_bbox,
            now_ms=now_ms,
            min_freshness=0.0,
            prefer_native=True,
        )
        assert native_res["ok"] is True
        assert native_res["backend"] != "python_fallback"
        for key in (
            "hits",
            "hit_count",
            "matched_count",
            "fresh_hit_count",
            "expired_count",
            "stale_count",
            "hit_rate",
            "mean_freshness",
            "spatial_hash",
        ):
            if key in py_res and key in native_res:
                assert native_res[key] == py_res[key]


def test_batch_query_spatial_dirty_tiles_python_and_native_parity() -> None:
    now_ms = 1_700_000_000_000
    tiles = _sample_tiles(now_ms)
    queries = [
        {"query_id": "nw", "query_bbox": SpatialBBox(0, 0, 32, 32), "min_freshness": 0.5},
        {"query_id": "center", "query_bbox": SpatialBBox(32, 32, 96, 96), "min_freshness": 0.1},
        {"query_id": "empty", "query_bbox": SpatialBBox(200, 200, 264, 264), "min_freshness": 0.0},
    ]

    py_batch = batch_query_spatial_dirty_tiles(
        tiles,
        queries,
        now_ms=now_ms,
        prefer_native=False,
    )
    assert py_batch["ok"] is True
    assert py_batch["op"] == "batch_spatial_lookup"
    assert py_batch["backend"] == "python_fallback"
    assert py_batch["query_count"] == 3
    assert len(py_batch["results"]) == 3
    assert [h["tile_id"] for h in py_batch["results"][0]["hits"]] == ["tile-a"]
    assert [h["tile_id"] for h in py_batch["results"][1]["hits"]] == ["tile-a", "tile-b", "tile-c"]
    assert py_batch["results"][2]["hits"] == []

    if discover_spatial_index_s0_binary() is not None:
        native_batch = batch_query_spatial_dirty_tiles(
            tiles,
            queries,
            now_ms=now_ms,
            prefer_native=True,
        )
        assert native_batch["ok"] is True
        assert native_batch["backend"] != "python_fallback"
        assert native_batch["query_count"] == py_batch["query_count"]
        for py_item, nat_item in zip(py_batch["results"], native_batch["results"], strict=True):
            for key in (
                "query_id",
                "hits",
                "hit_count",
                "matched_count",
                "fresh_hit_count",
                "expired_count",
                "stale_count",
                "hit_rate",
                "mean_freshness",
                "spatial_hash",
            ):
                if key in py_item and key in nat_item:
                    assert nat_item[key] == py_item[key]


def test_spatial_lookup_sub_1ms_latency() -> None:
    now_ms = 1_700_000_000_000
    tiles = [
        SpatialTileEntry(
            tile_id=f"tile-{i:03d}",
            x0=(i % 16) * 64,
            y0=(i // 16) * 64,
            x1=(i % 16) * 64 + 64,
            y1=(i // 16) * 64 + 64,
            dirty_hash=f"h-{i:04x}",
            updated_at_ms=now_ms - 500,
            ttl_ms=60_000,
            author_agent_id=f"writer-{i % 8}",
        )
        for i in range(64)
    ]
    queries = [
        {
            "query_id": f"q-{q}",
            "query_bbox": SpatialBBox(
                x0=(q % 16) * 64 + 8,
                y0=(q // 16) * 64 + 8,
                x1=(q % 16) * 64 + 56,
                y1=(q // 16) * 64 + 56,
            ),
            "min_freshness": 0.0,
        }
        for q in range(32)
    ]

    start_ns = time.perf_counter_ns()
    py_batch = batch_query_spatial_dirty_tiles(
        tiles,
        queries,
        now_ms=now_ms,
        prefer_native=False,
    )
    wall_per_query_ms = ((time.perf_counter_ns() - start_ns) / 1_000_000.0) / len(queries)
    assert py_batch["ok"] is True
    assert py_batch["elapsed_ms"] / len(queries) < 1.0
    assert wall_per_query_ms < 1.0

    if discover_spatial_index_s0_binary() is not None:
        native_batch = batch_query_spatial_dirty_tiles(
            tiles,
            queries,
            now_ms=now_ms,
            prefer_native=True,
        )
        assert native_batch["ok"] is True
        if "elapsed_ms" in native_batch:
            assert float(native_batch["elapsed_ms"]) / len(queries) < 1.0


def test_freshness_ttl_aabb_boundaries_and_deduplication() -> None:
    now_ms = 100_000
    tiles = [
        # Touching edge at x=64 (x1 == query.x0): must NOT overlap.
        SpatialTileEntry(
            tile_id="touch-left",
            x0=0,
            y0=0,
            x1=64,
            y1=64,
            dirty_hash="h-touch-left",
            updated_at_ms=now_ms,
            ttl_ms=10_000,
        ),
        # Touching edge at y=64 (y0 == query.y1): must NOT overlap.
        SpatialTileEntry(
            tile_id="touch-bottom",
            x0=64,
            y0=64,
            x1=128,
            y1=128,
            dirty_hash="h-touch-bottom",
            updated_at_ms=now_ms,
            ttl_ms=10_000,
        ),
        # Positive overlap area (1px x 1px).
        SpatialTileEntry(
            tile_id="overlap-1px",
            x0=63,
            y0=63,
            x1=65,
            y1=65,
            dirty_hash="h-1px",
            updated_at_ms=now_ms - 2_500,
            ttl_ms=10_000,
        ),
        # Duplicate tile_id: older entry should be superseded by newer updated_at_ms.
        SpatialTileEntry(
            tile_id="dup-tile",
            x0=64,
            y0=0,
            x1=128,
            y1=64,
            dirty_hash="h-old",
            updated_at_ms=now_ms - 9_000,
            ttl_ms=10_000,
        ),
        SpatialTileEntry(
            tile_id="dup-tile",
            x0=64,
            y0=0,
            x1=128,
            y1=64,
            dirty_hash="h-new",
            updated_at_ms=now_ms - 1_000,
            ttl_ms=10_000,
        ),
        # Exactly at TTL boundary (age_ms == ttl_ms): must be expired.
        SpatialTileEntry(
            tile_id="exact-ttl-expired",
            x0=64,
            y0=0,
            x1=128,
            y1=64,
            dirty_hash="h-exp",
            updated_at_ms=now_ms - 10_000,
            ttl_ms=10_000,
        ),
    ]
    query_bbox = SpatialBBox(x0=64, y0=0, x1=128, y1=64)

    res_all = query_spatial_dirty_tiles(
        tiles,
        query_bbox,
        now_ms=now_ms,
        min_freshness=0.0,
        prefer_native=False,
    )
    assert res_all["expired_count"] == 1
    assert [h["tile_id"] for h in res_all["hits"]] == ["dup-tile", "overlap-1px"]
    by_id = {h["tile_id"]: h for h in res_all["hits"]}
    assert by_id["dup-tile"]["dirty_hash"] == "h-new"
    assert by_id["dup-tile"]["freshness"] == pytest.approx(0.9, abs=1e-6)
    assert by_id["overlap-1px"]["freshness"] == pytest.approx(0.75, abs=1e-6)

    # Filter with min_freshness=0.8 excludes overlap-1px (0.75) but keeps dup-tile (0.9).
    res_filtered = query_spatial_dirty_tiles(
        tiles,
        query_bbox,
        now_ms=now_ms,
        min_freshness=0.8,
        prefer_native=False,
    )
    assert [h["tile_id"] for h in res_filtered["hits"]] == ["dup-tile"]


def test_graceful_fallback_when_env_binary_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing_bin = tmp_path / "nonexistent_world_delta_index_s0_bin"
    monkeypatch.setenv(WORLD_DELTA_INDEX_S0_ENV_VAR, str(missing_bin))
    assert os.environ[WORLD_DELTA_INDEX_S0_ENV_VAR] == str(missing_bin)

    now_ms = 50_000
    tile = SpatialTileEntry(
        tile_id="tile-fallback",
        x0=0,
        y0=0,
        x1=32,
        y1=32,
        dirty_hash="h-fb",
        updated_at_ms=now_ms,
        ttl_ms=5_000,
    )
    res = query_spatial_dirty_tiles(
        [tile],
        SpatialBBox(0, 0, 16, 16),
        now_ms=now_ms,
        prefer_native=True,
    )
    assert res["ok"] is True
    assert res["backend"] == "python_fallback"
    assert [h["tile_id"] for h in res["hits"]] == ["tile-fallback"]


def test_shared_world_state_fabric_spatial_entrypoints() -> None:
    now_ms = 200_000
    with SharedWorldStateFabric(prefer_native=False) as fabric:
        stored = fabric.put_spatial_tile(
            tile_id="region-1",
            x0=0,
            y0=0,
            x1=128,
            y1=128,
            dirty_hash="hash-r1",
            payload_json='{"widgets":4}',
            ttl_ms=30_000,
            author_agent_id="seat-alpha",
            updated_at_ms=now_ms - 3_000,
        )
        assert isinstance(stored, SpatialTileEntry)
        assert stored.tile_id == "region-1"

        res = fabric.query_spatial_region(
            SpatialBBox(16, 16, 64, 64),
            now_ms=now_ms,
            min_freshness=0.5,
            prefer_native=False,
        )
        assert res["ok"] is True
        assert res["hit_count"] == 1
        assert res["hits"][0]["tile_id"] == "region-1"
        assert res["hits"][0]["dirty_hash"] == "hash-r1"
        assert res["hits"][0]["freshness"] == pytest.approx(0.9, abs=1e-6)


def test_telemetry_aggregator_and_spatial_superlinear_benchmark() -> None:
    agg = WorldFabricTelemetryAggregator()
    agg.record_spatial_query_result({"hit_count": 2, "elapsed_ms": 0.12})
    agg.record_spatial_query_result({"hit_count": 0, "elapsed_ms": 0.08})
    metrics = agg.spatial_query_metrics()
    assert metrics["spatial_s0_lookups"] == 2
    assert metrics["spatial_s0_hits"] == 1
    assert metrics["spatial_s0_hit_rate"] == pytest.approx(0.5, abs=1e-6)
    assert metrics["spatial_s0_sub_1ms_lookups"] == 2
    assert metrics["spatial_s0_sub_1ms_ratio"] == pytest.approx(1.0, abs=1e-6)

    bench = run_spatial_superlinear_benchmark(
        writer_tiers=(1, 4, 16),
        queries_per_tier=24,
        prefer_native=False,
    )
    assert bench["invented_caps"] is False
    assert bench["concurrency_policy"] == "os_headroom_unbounded"
    assert bench["monotonic_hit_rate"] is True
    assert bench["hit_rate_improved"] is True
    assert bench["sub_1ms_verified"] is True
    assert bench["superlinear_spatial_verified"] is True
    tiers = bench["tiers"]
    assert len(tiers) == 3
    assert tiers[-1]["hit_rate"] > tiers[0]["hit_rate"]
    assert all(t["mean_latency_ms"] < 1.0 for t in tiers)
