"""Behavioral parity and latency benchmark tests for Pure-Blood dirty_tile_s0."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CRATE_DIR = _REPO_ROOT / "fractalpus-native" / "dirty_tile_s0"


def _find_native_binary() -> Path | None:
    candidates = [
        _CRATE_DIR / "target" / "release" / "dirty_tile_s0.exe",
        _CRATE_DIR / "target" / "release" / "dirty_tile_s0",
        _CRATE_DIR / "dirty_tile_s0.exe",
        _CRATE_DIR / "dirty_tile_s0",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_native(binary: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [str(binary)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"dirty_tile_s0 exited {proc.returncode}: {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout)


def _py_build_dirty_bboxes(dirty_tiles: list[dict[str, Any]], tile_size: int) -> list[dict[str, int]]:
    coords = sorted((int(t["row"]), int(t["col"])) for t in dirty_tiles)
    bboxes: list[dict[str, int]] = []
    i = 0
    n = len(coords)
    while i < n:
        row, col_start = coords[i]
        col_end = col_start
        i += 1
        while i < n and coords[i][0] == row:
            next_col = coords[i][1]
            if next_col == col_end:
                i += 1
            elif next_col == col_end + 1:
                col_end = next_col
                i += 1
            else:
                break
        bboxes.append(
            {
                "x": col_start * tile_size,
                "y": row * tile_size,
                "w": (col_end - col_start + 1) * tile_size,
                "h": tile_size,
            }
        )
    bboxes.sort(key=lambda b: (b["y"], b["x"]))
    return bboxes


def _py_diff_frame(
    now_ms: int,
    tile_size_opt: int | None,
    tiles: list[dict[str, Any]],
    cached_tiles: list[dict[str, Any]],
) -> dict[str, Any]:
    tile_size = 64 if (tile_size_opt is None or tile_size_opt == 0) else tile_size_opt
    cache_map = {(int(c["col"]), int(c["row"])): c for c in cached_tiles}
    dirty_tiles: list[dict[str, Any]] = []
    cached_hits: list[dict[str, Any]] = []
    for t in tiles:
        key = (int(t["col"]), int(t["row"]))
        c = cache_map.get(key)
        if c is not None:
            age_ms = now_ms - int(c["updated_at_ms"]) if now_ms >= int(c["updated_at_ms"]) else 0
            if c["hash"] != t["hash"]:
                dirty_tiles.append(
                    {"col": t["col"], "row": t["row"], "hash": t["hash"], "reason": "mutated"}
                )
            elif int(c["ttl_ms"]) > 0 and age_ms >= int(c["ttl_ms"]):
                dirty_tiles.append(
                    {"col": t["col"], "row": t["row"], "hash": t["hash"], "reason": "expired"}
                )
            else:
                cached_hits.append(
                    {
                        "col": t["col"],
                        "row": t["row"],
                        "hash": t["hash"],
                        "age_ms": age_ms,
                        "grounding_json": c["grounding_json"],
                    }
                )
        else:
            dirty_tiles.append(
                {"col": t["col"], "row": t["row"], "hash": t["hash"], "reason": "new"}
            )
    return {
        "ok": True,
        "dirty_tiles": dirty_tiles,
        "cached_hits": cached_hits,
        "dirty_bboxes": _py_build_dirty_bboxes(dirty_tiles, tile_size),
    }


def _py_invalidate_regions(tile_size_in: int, regions: list[dict[str, int]]) -> dict[str, Any]:
    tile_size = 64 if tile_size_in == 0 else tile_size_in
    seen: set[tuple[int, int]] = set()
    for r in regions:
        if r["w"] == 0 or r["h"] == 0:
            continue
        col_start = r["x"] // tile_size
        col_end = (r["x"] + r["w"] - 1) // tile_size
        row_start = r["y"] // tile_size
        row_end = (r["y"] + r["h"] - 1) // tile_size
        for row in range(row_start, row_end + 1):
            for col in range(col_start, col_end + 1):
                seen.add((row, col))
    coords = [{"col": c, "row": r} for r, c in sorted(seen)]
    return {"ok": True, "invalidated_tiles": coords}


def _strip_backend(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "backend"}


def test_python_reference_coalescing_zero_delta_and_boundaries() -> None:
    # Unchanged zero-delta fast path with clock skew and ttl=0
    tiles = [
        {"col": 0, "row": 0, "hash": "h0"},
        {"col": 1, "row": 0, "hash": "h1"},
    ]
    cached = [
        {
            "col": 0,
            "row": 0,
            "hash": "h0",
            "updated_at_ms": 900,
            "ttl_ms": 500,
            "vision_model": "jev",
            "grounding_json": "{}",
        },
        {
            "col": 1,
            "row": 0,
            "hash": "h1",
            "updated_at_ms": 1200,
            "ttl_ms": 0,
            "vision_model": "jev",
            "grounding_json": "{}",
        },
    ]
    res = _py_diff_frame(1000, None, tiles, cached)
    assert res["dirty_tiles"] == []
    assert res["dirty_bboxes"] == []
    assert [h["age_ms"] for h in res["cached_hits"]] == [100, 0]

    # Empty frame
    empty = _py_diff_frame(1000, 0, [], [])
    assert empty == {"ok": True, "dirty_tiles": [], "cached_hits": [], "dirty_bboxes": []}

    # Multi-region coalescing with duplicates and unsorted input
    dirty = [
        {"col": 5, "row": 2, "hash": "a", "reason": "new"},
        {"col": 2, "row": 0, "hash": "b", "reason": "new"},
        {"col": 0, "row": 0, "hash": "c", "reason": "new"},
        {"col": 1, "row": 0, "hash": "d", "reason": "new"},
        {"col": 1, "row": 0, "hash": "d_dup", "reason": "mutated"},
        {"col": 4, "row": 0, "hash": "e", "reason": "new"},
        {"col": 5, "row": 0, "hash": "f", "reason": "new"},
        {"col": 6, "row": 2, "hash": "g", "reason": "new"},
    ]
    assert _py_build_dirty_bboxes(dirty, 32) == [
        {"x": 0, "y": 0, "w": 96, "h": 32},
        {"x": 128, "y": 0, "w": 64, "h": 32},
        {"x": 160, "y": 64, "w": 64, "h": 32},
    ]

    # Invalidate zero-size skipped + single-pixel origin tile
    inv = _py_invalidate_regions(
        0,
        [
            {"x": 0, "y": 0, "w": 0, "h": 100},
            {"x": 0, "y": 0, "w": 100, "h": 0},
            {"x": 0, "y": 0, "w": 1, "h": 1},
        ],
    )
    assert inv == {"ok": True, "invalidated_tiles": [{"col": 0, "row": 0}]}


def test_dirty_tile_s0_native_python_parity_and_latency() -> None:
    binary = _find_native_binary()
    if binary is None:
        pytest.skip("dirty_tile_s0 native binary not built in this environment")

    cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (
            {"op": "diff_frame", "now_ms": 1000, "tile_size": None, "tiles": [], "cached_tiles": []},
            _py_diff_frame(1000, None, [], []),
        ),
        (
            {
                "op": "diff_frame",
                "now_ms": 1000,
                "tile_size": 64,
                "tiles": [
                    {"col": 0, "row": 0, "hash": "h0"},
                    {"col": 1, "row": 0, "hash": "h1_new"},
                    {"col": 2, "row": 0, "hash": "h2"},
                    {"col": 0, "row": 1, "hash": "h_exp"},
                ],
                "cached_tiles": [
                    {
                        "col": 0,
                        "row": 0,
                        "hash": "h0",
                        "updated_at_ms": 900,
                        "ttl_ms": 500,
                        "vision_model": "jev",
                        "grounding_json": "{\"ok\":true}",
                    },
                    {
                        "col": 1,
                        "row": 0,
                        "hash": "h1_old",
                        "updated_at_ms": 900,
                        "ttl_ms": 500,
                        "vision_model": "jev",
                        "grounding_json": "{}",
                    },
                    {
                        "col": 0,
                        "row": 1,
                        "hash": "h_exp",
                        "updated_at_ms": 500,
                        "ttl_ms": 500,
                        "vision_model": "jev",
                        "grounding_json": "{}",
                    },
                ],
            },
            _py_diff_frame(
                1000,
                64,
                [
                    {"col": 0, "row": 0, "hash": "h0"},
                    {"col": 1, "row": 0, "hash": "h1_new"},
                    {"col": 2, "row": 0, "hash": "h2"},
                    {"col": 0, "row": 1, "hash": "h_exp"},
                ],
                [
                    {
                        "col": 0,
                        "row": 0,
                        "hash": "h0",
                        "updated_at_ms": 900,
                        "ttl_ms": 500,
                        "vision_model": "jev",
                        "grounding_json": "{\"ok\":true}",
                    },
                    {
                        "col": 1,
                        "row": 0,
                        "hash": "h1_old",
                        "updated_at_ms": 900,
                        "ttl_ms": 500,
                        "vision_model": "jev",
                        "grounding_json": "{}",
                    },
                    {
                        "col": 0,
                        "row": 1,
                        "hash": "h_exp",
                        "updated_at_ms": 500,
                        "ttl_ms": 500,
                        "vision_model": "jev",
                        "grounding_json": "{}",
                    },
                ],
            ),
        ),
        (
            {
                "op": "invalidate",
                "tile_size": 0,
                "regions": [
                    {"x": 0, "y": 0, "w": 0, "h": 10},
                    {"x": 0, "y": 0, "w": 65, "h": 64},
                ],
            },
            _py_invalidate_regions(
                0,
                [{"x": 0, "y": 0, "w": 0, "h": 10}, {"x": 0, "y": 0, "w": 65, "h": 64}],
            ),
        ),
    ]

    for payload, expected in cases:
        t0 = time.perf_counter()
        native = _run_native(binary, payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert native["backend"] == "blood_s0"
        assert _strip_backend(native) == expected
        assert elapsed_ms < 5000.0
