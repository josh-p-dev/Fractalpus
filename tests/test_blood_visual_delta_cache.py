"""Behavioral tests for the Blood 64x64 Visual Delta Cache & SharedWorldStateFabric bridge (#4762)."""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric
from fractalpus.ghost_hands.visual_delta_bridge import (
    TILE_SIZE,
    DirtyRegion,
    DirtyTile,
    VisualDeltaCache,
    compute_tile_hash,
    slice_frame_to_tiles,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def _make_synthetic_rgba_frame(width: int = 256, height: int = 256) -> bytearray:
    """Create a deterministic synthetic RGBA desktop frame with distinct per-tile patterns."""
    buf = bytearray(width * height * 4)
    for y in range(height):
        row_offset = y * width * 4
        for x in range(width):
            idx = row_offset + x * 4
            buf[idx] = (x * 3 + y) & 0xFF
            buf[idx + 1] = (y * 5 + (x // 4)) & 0xFF
            buf[idx + 2] = ((x ^ y) + 17) & 0xFF
            buf[idx + 3] = 255
    return buf


def _mutate_rect_rgba(
    frame: bytearray,
    width: int,
    *,
    x: int,
    y: int,
    w: int,
    h: int,
) -> bytearray:
    """Return a copy of frame with a localized RGBA rectangle mutated."""
    mutated = bytearray(frame)
    for py in range(y, y + h):
        for px in range(x, x + w):
            idx = (py * width + px) * 4
            mutated[idx] = (mutated[idx] ^ 0xFF) & 0xFF
            mutated[idx + 1] = (mutated[idx + 1] + 73) & 0xFF
            mutated[idx + 2] = (mutated[idx + 2] ^ 0xAA) & 0xFF
    return mutated


def _default_native_binary() -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    exe = "visual_delta_cache.exe" if os.name == "nt" else "visual_delta_cache"
    return repo_root / "native" / "visual_delta_cache" / "target" / "release" / exe


def test_tile_hashing_and_slicing_contract() -> None:
    """64x64 tile slicing produces 16 distinct deterministic FNV-1a 64-bit hashes for 256x256 RGBA."""
    assert TILE_SIZE == 64
    frame = bytes(_make_synthetic_rgba_frame(256, 256))
    tiles = slice_frame_to_tiles(frame, 256, 256, channels=4, tile_size=TILE_SIZE)

    assert len(tiles) == 16
    coords = {(t.col, t.row) for t in tiles}
    assert coords == {(c, r) for c in range(4) for r in range(4)}
    for t in tiles:
        assert len(t.hash) == 16
        assert t.hash == t.hash.lower()
        int(t.hash, 16)  # valid hex
    # All 16 tiles in our gradient frame have distinct content -> distinct hashes
    assert len({t.hash for t in tiles}) == 16
    # Deterministic FNV-1a check on empty vs non-empty bytes
    assert compute_tile_hash(b"") == "cbf29ce484222325"
    assert compute_tile_hash(b"fractalpus") == compute_tile_hash(b"fractalpus")
    assert compute_tile_hash(b"fractalpus") != compute_tile_hash(b"fractalpuS")


def test_multi_agent_overlapping_frame_burst_sub_ms_hit_and_zero_redundant_vision(
    tmp_path: Path,
) -> None:
    """24 overlapping agents observing an unchanged 256x256 frame hit cache in <1ms with 0 redundant jev calls."""
    fabric = SharedWorldStateFabric(prefer_native=False)
    cache = VisualDeltaCache(
        fabric=fabric,
        binary_path=tmp_path / "nonexistent_visual_delta_cache.exe",
        default_ttl_ms=30_000,
    )
    frame = bytes(_make_synthetic_rgba_frame(256, 256))
    vision_calls: list[tuple[str, list[tuple[int, int]]]] = []

    def vision_callback(surface_id: str, dirty_tiles: list[DirtyTile]) -> dict[tuple[int, int], str]:
        vision_calls.append((surface_id, [(t.col, t.row) for t in dirty_tiles]))
        return {
            (t.col, t.row): json.dumps({"tile": [t.col, t.row], "model": MODEL_SLUG_JEV_1_16_0})
            for t in dirty_tiles
        }

    # First observation by agent-0 populates all 16 tiles
    first = cache.process_frame(
        "desktop-0",
        frame,
        256,
        256,
        agent_id="agent-0",
        now_ms=1_000,
        vision_callback=vision_callback,
    )
    assert first.total_tiles == 16
    assert first.cache_hits == 0
    assert first.cache_misses == 16
    assert len(first.dirty_tiles) == 16
    assert all(t.reason == "new" for t in first.dirty_tiles)
    assert len(vision_calls) == 1

    # Burst 24 concurrent agents observing the exact same frame
    def observe(agent_idx: int) -> tuple[float, object]:
        t0 = time.perf_counter()
        res = cache.process_frame(
            "desktop-0",
            frame,
            256,
            256,
            agent_id=f"agent-{agent_idx}",
            now_ms=1_050 + agent_idx,
            vision_callback=vision_callback,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return elapsed_ms, res

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(observe, range(1, 25)))

    for _, res in results:
        assert res.total_tiles == 16
        assert res.cache_hits == 16
        assert res.cache_misses == 0
        assert res.dirty_tiles == []
        assert res.hit_rate == pytest.approx(1.0)
        assert res.vision_calls_saved == 16

    # Measure sequential hot-path shared hash cache lookup latency (<1ms on 16 tiles)
    tiles = slice_frame_to_tiles(frame, 256, 256, channels=4, tile_size=TILE_SIZE)
    surface_cache = cache._cache["desktop-0"]
    t_start = time.perf_counter()
    dirty_hot, hits_hot = cache._python_diff_frame(tiles, surface_cache, now_ms=1_200)
    hot_ms = (time.perf_counter() - t_start) * 1000.0
    assert dirty_hot == []
    assert len(hits_hot) == 16
    assert hot_ms < 1.0

    # Zero redundant vision_callback invocations across all 24 concurrent observations
    assert len(vision_calls) == 1


def test_localized_dirty_tile_mutation_and_region_invalidation(tmp_path: Path) -> None:
    """Mutating pixel (70, 70) dirties ONLY tile (1, 1); invalidate_regions dirties ONLY tile (1, 0)."""
    cache = VisualDeltaCache(
        binary_path=tmp_path / "nonexistent_visual_delta_cache.exe",
        default_ttl_ms=30_000,
    )
    base_frame = _make_synthetic_rgba_frame(256, 256)
    vision_batches: list[list[tuple[int, int]]] = []

    def vision_callback(surface_id: str, dirty_tiles: list[DirtyTile]) -> dict[tuple[int, int], str]:
        vision_batches.append([(t.col, t.row) for t in dirty_tiles])
        return {(t.col, t.row): json.dumps({"ok": True}) for t in dirty_tiles}

    # Prime cache
    r0 = cache.process_frame(
        "win-1",
        bytes(base_frame),
        256,
        256,
        now_ms=10_000,
        vision_callback=vision_callback,
    )
    assert r0.cache_misses == 16
    assert len(vision_batches) == 1

    # Mutate localized 4x4 rectangle inside tile (1, 1): x in [70..73], y in [70..73]
    mutated_frame = _mutate_rect_rgba(base_frame, 256, x=70, y=70, w=4, h=4)
    r1 = cache.process_frame(
        "win-1",
        bytes(mutated_frame),
        256,
        256,
        now_ms=10_100,
        vision_callback=vision_callback,
    )
    assert r1.cache_hits == 15
    assert r1.cache_misses == 1
    assert len(r1.dirty_tiles) == 1
    assert r1.dirty_tiles[0].col == 1
    assert r1.dirty_tiles[0].row == 1
    assert r1.dirty_tiles[0].reason == "mutated"
    assert vision_batches[-1] == [(1, 1)]

    # Explicitly invalidate region covering exact tile (1, 0): x=64, y=0, w=64, h=64
    invalidated = cache.invalidate_regions(
        "win-1",
        [DirtyRegion(x=64, y=0, w=64, h=64)],
        now_ms=10_200,
    )
    assert invalidated == [(1, 0)]

    # Next frame (unchanged from mutated_frame) should miss ONLY tile (1, 0)
    r2 = cache.process_frame(
        "win-1",
        bytes(mutated_frame),
        256,
        256,
        now_ms=10_250,
        vision_callback=vision_callback,
    )
    assert r2.cache_hits == 15
    assert r2.cache_misses == 1
    assert len(r2.dirty_tiles) == 1
    assert (r2.dirty_tiles[0].col, r2.dirty_tiles[0].row) == (1, 0)
    assert vision_batches[-1] == [(1, 0)]


def test_ttl_freshness_and_expiration(tmp_path: Path) -> None:
    """Tiles stay fresh within ttl_ms and expire with reason=='expired' once now_ms passes ttl_ms."""
    cache = VisualDeltaCache(
        binary_path=tmp_path / "nonexistent_visual_delta_cache.exe",
        default_ttl_ms=500,
    )
    frame = bytes(_make_synthetic_rgba_frame(256, 256))
    calls = 0

    def vision_callback(surface_id: str, dirty_tiles: list[DirtyTile]) -> dict[tuple[int, int], str]:
        nonlocal calls
        calls += 1
        return {(t.col, t.row): "{}" for t in dirty_tiles}

    r0 = cache.process_frame("surf-ttl", frame, 256, 256, now_ms=1_000, ttl_ms=500, vision_callback=vision_callback)
    assert r0.cache_misses == 16
    assert calls == 1

    # Within TTL (age = 400ms < 500ms) -> full cache hit
    r1 = cache.process_frame("surf-ttl", frame, 256, 256, now_ms=1_400, ttl_ms=500, vision_callback=vision_callback)
    assert r1.cache_hits == 16
    assert r1.cache_misses == 0
    assert calls == 1

    # Past TTL (age = 600ms > 500ms) -> all 16 tiles expire
    r2 = cache.process_frame("surf-ttl", frame, 256, 256, now_ms=1_600, ttl_ms=500, vision_callback=vision_callback)
    assert r2.cache_hits == 0
    assert r2.cache_misses == 16
    assert len(r2.dirty_tiles) == 16
    assert all(t.reason == "expired" for t in r2.dirty_tiles)
    assert calls == 2


def test_fail_closed_python_fallback_and_native_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing binary fails closed to deterministic Python fallback with honest telemetry and native parity."""
    missing_bin = tmp_path / "does_not_exist_visual_delta_cache.exe"
    monkeypatch.setenv("FRACTALPUS_VISUAL_DELTA_CACHE_BIN", str(missing_bin))

    py_cache = VisualDeltaCache(default_ttl_ms=10_000)
    frame = _make_synthetic_rgba_frame(256, 256)
    mutated = _mutate_rect_rgba(frame, 256, x=130, y=10, w=8, h=8)  # tile (2, 0)

    py_r0 = py_cache.process_frame("parity-surf", bytes(frame), 256, 256, now_ms=5_000)
    py_r1 = py_cache.process_frame("parity-surf", bytes(frame), 256, 256, now_ms=5_100)
    py_r2 = py_cache.process_frame("parity-surf", bytes(mutated), 256, 256, now_ms=5_200)

    assert py_r0.used_native is False
    assert py_r0.fallback_reason != ""
    assert py_r1.cache_hits == 16
    assert py_r2.cache_hits == 15
    assert [(t.col, t.row, t.reason) for t in py_r2.dirty_tiles] == [(2, 0, "mutated")]

    py_tel = py_cache.telemetry()
    assert py_tel.used_native is False
    assert py_tel.fallback_reason != ""
    assert py_tel.frames_processed == 3
    assert py_tel.cache_hits == 31
    assert py_tel.cache_misses == 17

    # If the native Blood binary is built, verify exact parity against it
    native_bin = _default_native_binary()
    if native_bin.exists():
        monkeypatch.delenv("FRACTALPUS_VISUAL_DELTA_CACHE_BIN", raising=False)
        native_cache = VisualDeltaCache(binary_path=native_bin, default_ttl_ms=10_000)
        nat_r0 = native_cache.process_frame("parity-surf", bytes(frame), 256, 256, now_ms=5_000)
        nat_r1 = native_cache.process_frame("parity-surf", bytes(frame), 256, 256, now_ms=5_100)
        nat_r2 = native_cache.process_frame("parity-surf", bytes(mutated), 256, 256, now_ms=5_200)

        assert nat_r0.used_native is True
        assert nat_r0.cache_hits == py_r0.cache_hits
        assert nat_r0.cache_misses == py_r0.cache_misses
        assert [(t.col, t.row, t.hash, t.reason) for t in nat_r0.dirty_tiles] == [
            (t.col, t.row, t.hash, t.reason) for t in py_r0.dirty_tiles
        ]
        assert nat_r1.cache_hits == py_r1.cache_hits == 16
        assert nat_r1.cache_misses == py_r1.cache_misses == 0
        assert [(t.col, t.row, t.hash, t.reason) for t in nat_r2.dirty_tiles] == [
            (t.col, t.row, t.hash, t.reason) for t in py_r2.dirty_tiles
        ]


def test_ssot_vision_model_and_shared_world_state_fabric_cross_instance_sharing(
    tmp_path: Path,
) -> None:
    """Two separate VisualDeltaCache instances sharing a SharedWorldStateFabric share tile hashes & groundings."""
    fabric = SharedWorldStateFabric(prefer_native=False)
    missing_bin = tmp_path / "nonexistent.exe"
    cache_a = VisualDeltaCache(fabric=fabric, binary_path=missing_bin, default_ttl_ms=30_000)
    cache_b = VisualDeltaCache(fabric=fabric, binary_path=missing_bin, default_ttl_ms=30_000)

    frame = bytes(_make_synthetic_rgba_frame(256, 256))
    calls_a = 0
    calls_b = 0

    def cb_a(surface_id: str, dirty_tiles: list[DirtyTile]) -> dict[tuple[int, int], str]:
        nonlocal calls_a
        calls_a += 1
        return {
            (t.col, t.row): json.dumps({"grounding": f"btn-{t.col}-{t.row}", "author": "agent-a"})
            for t in dirty_tiles
        }

    def cb_b(surface_id: str, dirty_tiles: list[DirtyTile]) -> dict[tuple[int, int], str]:
        nonlocal calls_b
        calls_b += 1
        return {(t.col, t.row): "{}" for t in dirty_tiles}

    res_a = cache_a.process_frame(
        "shared-desktop",
        frame,
        256,
        256,
        agent_id="agent-a",
        now_ms=20_000,
        vision_callback=cb_a,
    )
    assert res_a.vision_model == MODEL_SLUG_JEV_1_16_0
    assert cache_a.telemetry().vision_model == MODEL_SLUG_JEV_1_16_0
    assert res_a.cache_misses == 16
    assert calls_a == 1

    # Second independent cache instance attached to the same SharedWorldStateFabric
    # must hit all 16 tiles from the shared fabric without calling cb_b
    res_b = cache_b.process_frame(
        "shared-desktop",
        frame,
        256,
        256,
        agent_id="agent-b",
        now_ms=20_100,
        vision_callback=cb_b,
    )
    assert res_b.vision_model == MODEL_SLUG_JEV_1_16_0
    assert res_b.cache_hits == 16
    assert res_b.cache_misses == 0
    assert res_b.dirty_tiles == []
    assert calls_b == 0
    assert len(res_b.cached_hits) == 16
    # Verify groundings written by agent-a are visible to agent-b via SharedWorldStateFabric
    hit_0_0 = next(h for h in res_b.cached_hits if h.col == 0 and h.row == 0)
    assert "btn-0-0" in hit_0_0.grounding_json


def test_live_entrypoint_runtime_visual_delta_wiring(tmp_path: Path) -> None:
    """Verify visual_delta_bridge is live-wired through GhostHandsRuntime and fractalpus.cli."""
    import fractalpus.cli as cli_entrypoint
    from fractalpus.ghost_hands.runtime import WIRED_ORGAN_IDS, create_runtime

    assert hasattr(cli_entrypoint, "main")
    assert "fractalpus.ghost_hands.visual_delta_bridge" in WIRED_ORGAN_IDS

    runtime = create_runtime(repo_root=tmp_path)
    frame = bytes(((i * 31) + 7) % 256 for i in range(128 * 128 * 4))
    r1 = runtime.diff_visual_frame("hwnd:live-rt", frame, 128, 128, now_ms=10_000)
    assert r1.total_tiles == 4
    assert r1.cache_misses == 4
    assert r1.cache_hits == 0

    r2 = runtime.diff_visual_frame("hwnd:live-rt", frame, 128, 128, now_ms=10_050)
    assert r2.cache_hits == 4
    assert r2.cache_misses == 0
    assert r2.dirty_tiles == []

    inv = runtime.invalidate_visual_regions(
        "hwnd:live-rt", [DirtyRegion(x=0, y=0, w=64, h=64)], now_ms=10_060
    )
    assert inv == [(0, 0)]
    telem = runtime.visual_delta_telemetry()
    assert telem.cache_hits >= 4
    assert telem.vision_model == MODEL_SLUG_JEV_1_16_0
