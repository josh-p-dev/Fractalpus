"""Live entrypoint tests for P34 Blood S0 dirty-tile differ, bridge, and optical sieve."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.ghost_hands.optical_sieve import (
    MassOpticalSieve,
    filter_dirty_items,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric
from fractalpus.ghost_hands.visual_delta_bridge import (
    DirtyRegion,
    DirtyTile,
    VisualDeltaCache,
    WindowCaptureIndexer,
    WindowCaptureRegion,
    compute_dirty_bboxes,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIRTY_TILE_S0 = (
    REPO_ROOT / "fractalpus-native" / "dirty_tile_s0" / "build" / "dirty_tile_s0.exe"
)
HAS_NATIVE_S0 = NATIVE_DIRTY_TILE_S0.is_file()


def _make_frame(width: int, height: int, fill: bytes = b"\x11\x22\x33\xff") -> bytearray:
    """Create a raw RGBA pixel buffer of exact size width * height * 4."""
    return bytearray(fill * (width * height))


def _paint_tile(
    frame: bytearray,
    width: int,
    col: int,
    row: int,
    color: bytes,
    *,
    tile_size: int = 64,
) -> None:
    """Mutate a single tile region inside an RGBA frame buffer."""
    stride = width * 4
    y0 = row * tile_size
    x0 = col * tile_size * 4
    row_bytes = color * tile_size
    for y in range(y0, y0 + tile_size):
        start = y * stride + x0
        frame[start : start + tile_size * 4] = row_bytes


# ---------------------------------------------------------------------------
# 1. compute_dirty_bboxes
# ---------------------------------------------------------------------------


def test_compute_dirty_bboxes_empty_and_invalid_tile_size() -> None:
    assert compute_dirty_bboxes([]) == []
    with pytest.raises(ValueError, match="tile_size must be positive"):
        compute_dirty_bboxes(
            [DirtyTile(col=0, row=0, hash="0" * 16, reason="new")],
            tile_size=0,
        )


def test_compute_dirty_bboxes_coalesces_contiguous_and_sorts_by_y_x() -> None:
    tiles = [
        # Unsorted input across multiple rows with contiguous and isolated runs
        DirtyTile(col=5, row=2, hash="a" * 16, reason="mutated"),
        DirtyTile(col=2, row=0, hash="b" * 16, reason="new"),
        DirtyTile(col=0, row=0, hash="c" * 16, reason="new"),
        DirtyTile(col=1, row=0, hash="d" * 16, reason="new"),
        DirtyTile(col=4, row=0, hash="e" * 16, reason="new"),
        DirtyTile(col=1, row=2, hash="f" * 16, reason="mutated"),
        DirtyTile(col=2, row=2, hash="1" * 16, reason="mutated"),
        # Duplicate tile coordinate should not double-count width
        DirtyTile(col=1, row=0, hash="d" * 16, reason="new"),
    ]
    bboxes = compute_dirty_bboxes(tiles, tile_size=64)
    assert bboxes == [
        DirtyRegion(x=0, y=0, w=192, h=64),   # row 0, cols 0..2
        DirtyRegion(x=256, y=0, w=64, h=64),  # row 0, col 4
        DirtyRegion(x=64, y=128, w=128, h=64),  # row 2, cols 1..2
        DirtyRegion(x=320, y=128, w=64, h=64),  # row 2, col 5
    ]


# ---------------------------------------------------------------------------
# 2. VisualDeltaCache + SharedWorldStateFabric + Native S0 Parity
# ---------------------------------------------------------------------------


def test_visual_delta_cache_python_diff_invalidate_and_fabric_dedup() -> None:
    fabric = SharedWorldStateFabric()
    agent_a = VisualDeltaCache(fabric=fabric, prefer_native=False, tile_size=64)
    agent_b = VisualDeltaCache(fabric=fabric, prefer_native=False, tile_size=64)

    width, height = 256, 128  # 4x2 = 8 tiles
    frame1 = _make_frame(width, height, b"\x10\x20\x30\xff")
    calls_a = 0

    def vision_a(surface_id: str, dirty: list[DirtyTile]) -> dict[str, dict[str, str]]:
        nonlocal calls_a
        calls_a += 1
        return {f"{d.col}:{d.row}": {"surface": surface_id, "label": "ok"} for d in dirty}

    res1 = agent_a.process_frame(
        "desk-0",
        frame1,
        width,
        height,
        agent_id="agent-a",
        now_ms=1000,
        vision_callback=vision_a,
    )
    assert not res1.used_native
    assert res1.cache_misses == 8
    assert res1.cache_hits == 0
    assert calls_a == 1
    assert res1.dirty_bboxes == [
        DirtyRegion(x=0, y=0, w=256, h=64),
        DirtyRegion(x=0, y=64, w=256, h=64),
    ]

    # Agent B reading the same unchanged frame gets 100% cache hits via SharedWorldStateFabric
    calls_b = 0

    def vision_b(_surface_id: str, _dirty: list[DirtyTile]) -> dict[str, str]:
        nonlocal calls_b
        calls_b += 1
        return {}

    res_b = agent_b.process_frame(
        "desk-0",
        frame1,
        width,
        height,
        agent_id="agent-b",
        now_ms=1500,
        vision_callback=vision_b,
    )
    assert res_b.cache_hits == 8
    assert res_b.cache_misses == 0
    assert res_b.dirty_bboxes == []
    assert calls_b == 0

    # Mutate two contiguous tiles on row 1 (cols 1, 2)
    frame2 = bytearray(frame1)
    _paint_tile(frame2, width, col=1, row=1, color=b"\xee\x44\x22\xff")
    _paint_tile(frame2, width, col=2, row=1, color=b"\xee\x44\x22\xff")
    res2 = agent_a.process_frame("desk-0", frame2, width, height, now_ms=2000)
    assert [(d.col, d.row, d.reason) for d in res2.dirty_tiles] == [
        (1, 1, "mutated"),
        (2, 1, "mutated"),
    ]
    assert res2.dirty_bboxes == [DirtyRegion(x=64, y=64, w=128, h=64)]

    # Invalidate top-left tile region (col 0, row 0)
    inv = agent_a.invalidate_regions("desk-0", [DirtyRegion(x=10, y=10, w=32, h=32)])
    assert inv == [(0, 0)]
    res3 = agent_a.process_frame("desk-0", frame2, width, height, now_ms=2500)
    assert [(d.col, d.row, d.reason) for d in res3.dirty_tiles] == [(0, 0, "new")]


@pytest.mark.skipif(not HAS_NATIVE_S0, reason="native dirty_tile_s0 binary not built")
def test_visual_delta_cache_native_s0_parity() -> None:
    py_cache = VisualDeltaCache(prefer_native=False, tile_size=64)
    native_cache = VisualDeltaCache(
        binary_path=NATIVE_DIRTY_TILE_S0,
        prefer_native=True,
        tile_size=64,
    )
    assert native_cache.used_native, f"expected native S0, fallback={native_cache.fallback_reason}"

    width, height = 256, 128
    frame1 = _make_frame(width, height, b"\x22\x33\x44\xff")
    r1_py = py_cache.process_frame("parity", frame1, width, height, now_ms=1000)
    r1_nat = native_cache.process_frame("parity", frame1, width, height, now_ms=1000)
    assert r1_nat.dirty_tiles == r1_py.dirty_tiles
    assert r1_nat.cached_hits == r1_py.cached_hits
    assert r1_nat.dirty_bboxes == r1_py.dirty_bboxes

    frame2 = bytearray(frame1)
    _paint_tile(frame2, width, col=0, row=0, color=b"\xaa\xbb\xcc\xff")
    _paint_tile(frame2, width, col=1, row=0, color=b"\xaa\xbb\xcc\xff")
    _paint_tile(frame2, width, col=3, row=1, color=b"\xdd\xee\xff\xff")
    r2_py = py_cache.process_frame("parity", frame2, width, height, now_ms=2000)
    r2_nat = native_cache.process_frame("parity", frame2, width, height, now_ms=2000)
    assert r2_nat.dirty_tiles == r2_py.dirty_tiles
    assert r2_nat.cached_hits == r2_py.cached_hits
    assert r2_nat.dirty_bboxes == r2_py.dirty_bboxes

    regions = [DirtyRegion(x=0, y=0, w=80, h=70), DirtyRegion(x=192, y=64, w=64, h=64)]
    assert native_cache.invalidate_regions("parity", regions) == py_cache.invalidate_regions(
        "parity", regions
    )


# ---------------------------------------------------------------------------
# 3. WindowCaptureIndexer + 128 concurrent windows + Native S0 parity
# ---------------------------------------------------------------------------


def test_window_capture_indexer_lifecycle_python() -> None:
    indexer = WindowCaptureIndexer(prefer_native=False)

    w_base = [
        WindowCaptureRegion("win-1", 0, 0, 800, 600, "hash_a"),
        WindowCaptureRegion("win-2", 800, 0, 800, 600, "hash_b"),
        WindowCaptureRegion("win-3", 0, 600, 800, 600, "hash_c"),
        WindowCaptureRegion("win-4", 800, 600, 800, 600, "hash_d"),
    ]
    res1 = indexer.index_windows(w_base)
    assert res1.total_windows == 4
    assert res1.skipped_count == 0
    assert {d.window_id: d.reason for d in res1.dirty_windows} == {
        "win-1": "new",
        "win-2": "new",
        "win-3": "new",
        "win-4": "new",
    }

    # Second pass: win-1 unchanged, win-2 moved, win-3 resized, win-4 mutated
    w_next = [
        WindowCaptureRegion("win-1", 0, 0, 800, 600, "hash_a"),
        WindowCaptureRegion("win-2", 820, 10, 800, 600, "hash_b"),
        WindowCaptureRegion("win-3", 0, 600, 1024, 768, "hash_c"),
        WindowCaptureRegion("win-4", 800, 600, 800, 600, "hash_d2"),
    ]
    res2 = indexer.index_windows(w_next)
    assert res2.unchanged_windows == ["win-1"]
    assert res2.skipped_count == 1
    dirty_map = {d.window_id: d.reason for d in res2.dirty_windows}
    assert set(dirty_map) == {"win-2", "win-3", "win-4"}
    assert dirty_map["win-4"] == "mutated"


@pytest.mark.skipif(not HAS_NATIVE_S0, reason="native dirty_tile_s0 binary not built")
def test_window_capture_indexer_native_s0_parity() -> None:
    py_idx = WindowCaptureIndexer(prefer_native=False)
    nat_idx = WindowCaptureIndexer(binary_path=NATIVE_DIRTY_TILE_S0, prefer_native=True)
    assert nat_idx.used_native, f"expected native S0, fallback={nat_idx.fallback_reason}"

    batch1 = [
        WindowCaptureRegion("w1", 0, 0, 640, 480, "h1"),
        WindowCaptureRegion("w2", 640, 0, 640, 480, "h2"),
        WindowCaptureRegion("w3", 0, 480, 640, 480, "h3"),
    ]
    r1_py = py_idx.index_windows(batch1)
    r1_nat = nat_idx.index_windows(batch1)
    assert r1_nat.unchanged_windows == r1_py.unchanged_windows
    assert [d.window_id for d in r1_nat.dirty_windows] == [d.window_id for d in r1_py.dirty_windows]

    batch2 = [
        WindowCaptureRegion("w1", 0, 0, 640, 480, "h1"),      # unchanged
        WindowCaptureRegion("w2", 650, 0, 640, 480, "h2"),    # moved
        WindowCaptureRegion("w3", 0, 480, 640, 480, "h3_new"),  # mutated
    ]
    r2_py = py_idx.index_windows(batch2)
    r2_nat = nat_idx.index_windows(batch2)
    assert r2_nat.unchanged_windows == r2_py.unchanged_windows
    assert [d.window_id for d in r2_nat.dirty_windows] == [d.window_id for d in r2_py.dirty_windows]


def test_128_concurrent_windows_no_caps() -> None:
    indexer = WindowCaptureIndexer(prefer_native=False)
    n_windows = 128
    windows = [
        WindowCaptureRegion(f"seat-{i}", (i % 16) * 120, (i // 16) * 100, 120, 100, f"h{i}")
        for i in range(n_windows)
    ]

    lock = threading.Lock()
    dirty_seen: list[int] = []

    def submit_chunk(chunk: list[WindowCaptureRegion]) -> None:
        res = indexer.index_windows(chunk)
        with lock:
            dirty_seen.append(len(res.dirty_windows))

    chunks = [windows[i : i + 16] for i in range(0, n_windows, 16)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(submit_chunk, chunks))

    assert sum(dirty_seen) == n_windows

    # Re-indexing all 128 unchanged windows skips all 128
    res_repeat = indexer.index_windows(windows)
    assert res_repeat.total_windows == n_windows
    assert res_repeat.skipped_count == n_windows
    assert res_repeat.dirty_windows == []


# ---------------------------------------------------------------------------
# 4. Sub-millisecond throughput verification (pure Python)
# ---------------------------------------------------------------------------


def test_pure_python_sub_millisecond_throughput() -> None:
    tiles = [
        DirtyTile(col=c, row=r, hash=f"{c:08x}{r:08x}", reason="mutated")
        for r in range(8)
        for c in range(0, 16, 2 if r % 2 == 0 else 1)
    ]
    t0 = time.perf_counter()
    for _ in range(100):
        bboxes = compute_dirty_bboxes(tiles, tile_size=64)
    bbox_avg_ms = ((time.perf_counter() - t0) * 1000.0) / 100.0
    assert bboxes
    assert bbox_avg_ms < 1.0, f"compute_dirty_bboxes avg {bbox_avg_ms:.3f}ms >= 1.0ms"

    indexer = WindowCaptureIndexer(prefer_native=False)
    windows = [
        WindowCaptureRegion(f"w-{i}", i * 10, 0, 100, 100, f"hash-{i}")
        for i in range(64)
    ]
    indexer.index_windows(windows)
    t1 = time.perf_counter()
    for _ in range(100):
        res = indexer.index_windows(windows)
    idx_avg_ms = ((time.perf_counter() - t1) * 1000.0) / 100.0
    assert res.skipped_count == 64
    assert idx_avg_ms < 1.0, f"index_windows avg {idx_avg_ms:.3f}ms >= 1.0ms"


# ---------------------------------------------------------------------------
# 5. optical_sieve integration (filter_dirty_items + MassOpticalSieve.run)
# ---------------------------------------------------------------------------


def test_optical_sieve_filter_dirty_items_and_mass_sieve_skip_unchanged() -> None:
    items = [
        {"item_id": f"tile-{i}", "data": bytes([i, i + 1, i + 2, 255]) * 16}
        for i in range(12)
    ]
    indexer = WindowCaptureIndexer(prefer_native=False)

    dirty1, skipped1 = filter_dirty_items(items, window_indexer=indexer)
    assert len(dirty1) == 12
    assert skipped1 == 0

    dirty2, skipped2 = filter_dirty_items(items, window_indexer=indexer)
    assert dirty2 == []
    assert skipped2 == 12

    # Mutate 2 items and verify only those 2 are re-scored by MassOpticalSieve
    mutated_items = [dict(item) for item in items]
    mutated_items[3]["data"] = b"\xff\x00\x00\xff" * 16
    mutated_items[9]["data"] = b"\x00\xff\x00\xff" * 16

    sieve = MassOpticalSieve(mode="visual", cell_width=240, cell_height=180, pilot_size=2)
    wave0_seen: list[str] = []

    def pilot_scorer(_item: object) -> dict[str, object]:
        return {"positive": False, "call_id": "pilot"}

    def wave0_scorer(item: dict[str, object]) -> float:
        wave0_seen.append(str(item["item_id"]))
        return 0.1

    out = sieve.run(
        mutated_items,
        pilot_scorer_fn=pilot_scorer,
        wave0_scorer_fn=wave0_scorer,
        window_indexer=indexer,
        skip_unchanged=True,
    )
    assert out["dirty_tile_skipped"] == 10
    assert out["wave_calls"]["wave0"] == 2
    assert wave0_seen == ["tile-3", "tile-9"]

    # Also verify delta_cache path inside MassOpticalSieve.run
    delta_cache = VisualDeltaCache(prefer_native=False, tile_size=64)
    out_d1 = sieve.run(
        items[:4],
        pilot_scorer_fn=pilot_scorer,
        wave0_scorer_fn=lambda _item: 0.1,
        delta_cache=delta_cache,
        skip_unchanged=True,
        surface_id="sieve-delta",
    )
    assert out_d1["dirty_tile_skipped"] == 0
    assert out_d1["wave_calls"]["wave0"] == 4

    out_d2 = sieve.run(
        items[:4],
        pilot_scorer_fn=pilot_scorer,
        wave0_scorer_fn=lambda _item: 0.1,
        delta_cache=delta_cache,
        skip_unchanged=True,
        surface_id="sieve-delta",
    )
    assert out_d2["dirty_tile_skipped"] == 4
    assert out_d2["wave_calls"]["wave0"] == 0
