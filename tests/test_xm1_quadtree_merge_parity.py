"""Parity and hygiene tests for Blood S0 quadtree dirty-tile merge."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
QUADTREE_BLOOD_PATH = (
    REPO_ROOT / "fractalpus-native" / "dirty_tile_s0" / "quadtree_merge.blood"
)
BLOOD_LOCATOR_PATH = (
    REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"
)

_FORBIDDEN_CAP_TOKENS = (
    "HARD_" + "CAP_",
    "MAX_" + "WORKERS",
    "MAX_" + "TABS",
)
_WINDOWS_DRIVE_RE = re.compile(r'["\'][A-Za-z]:\\\\')
_USER_HOME_RE = re.compile(r'(?:Users|home)[/\\\\][A-Za-z0-9._-]+')


def py_merge_quadtree_rects(
    grid_cols: int,
    grid_rows: int,
    tile_size: int,
    dirty_mask: list[bool] | tuple[bool, ...],
    min_children_to_merge: int = 3,
) -> list[dict[str, int]]:
    """Reference bottom-up 2x2 quadtree merge oracle for dirty tiles.

    Returns a sorted list of dicts with keys:
    ``{x, y, w, h, level, dirty_tiles}``.
    """
    if grid_cols <= 0 or grid_rows <= 0:
        return []

    effective_tile = 64 if tile_size <= 0 else tile_size
    frame_w = grid_cols * effective_tile
    frame_h = grid_rows * effective_tile
    total_cells = grid_cols * grid_rows

    # Each active node is keyed by (gx, gy) at the current level.
    active: dict[tuple[int, int], dict[str, int]] = {}
    for row in range(grid_rows):
        for col in range(grid_cols):
            idx = row * grid_cols + col
            if idx < len(dirty_mask) and idx < total_cells and dirty_mask[idx]:
                active[(col, row)] = {
                    "x": col * effective_tile,
                    "y": row * effective_tile,
                    "w": effective_tile,
                    "h": effective_tile,
                    "level": 0,
                    "dirty_tiles": 1,
                }

    if not active:
        return []

    finalized: list[dict[str, int]] = []
    threshold = max(1, min_children_to_merge)
    level = 0
    current = active

    while current:
        groups: dict[tuple[int, int], list[tuple[tuple[int, int], dict[str, int]]]] = {}
        for coord, node in current.items():
            parent_coord = (coord[0] // 2, coord[1] // 2)
            groups.setdefault(parent_coord, []).append((coord, node))

        next_level: dict[tuple[int, int], dict[str, int]] = {}
        merged_any = False
        next_span = effective_tile * (1 << (level + 1))

        for (px, py), members in groups.items():
            if len(members) >= threshold:
                merged_any = True
                x0 = px * next_span
                y0 = py * next_span
                x1 = min(x0 + next_span, frame_w)
                y1 = min(y0 + next_span, frame_h)
                dirty_sum = sum(m[1]["dirty_tiles"] for m in members)
                next_level[(px, py)] = {
                    "x": x0,
                    "y": y0,
                    "w": x1 - x0,
                    "h": y1 - y0,
                    "level": level + 1,
                    "dirty_tiles": dirty_sum,
                }
            else:
                for _, node in members:
                    finalized.append(node)

        if not merged_any:
            break
        if len(next_level) == 1:
            sole_node = next(iter(next_level.values()))
            if sole_node["w"] >= frame_w and sole_node["h"] >= frame_h:
                finalized.append(sole_node)
                break
        current = next_level
        level += 1

    finalized.sort(key=lambda r: (r["y"], r["x"], -r["level"], r["w"], r["h"]))
    return finalized


def _locate_blood_binary() -> str | None:
    if not BLOOD_LOCATOR_PATH.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(BLOOD_LOCATOR_PATH), "--json", "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict):
        for key in ("blood", "path", "blood_path"):
            val = payload.get(key)
            if isinstance(val, str) and Path(val).is_file():
                return val
            if isinstance(val, dict):
                nested = val.get("path")
                if isinstance(nested, str) and Path(nested).is_file():
                    return nested
    return None


def test_blood_module_hygiene_and_syntax_laws() -> None:
    assert QUADTREE_BLOOD_PATH.is_file(), (
        f"Expected Blood module at {QUADTREE_BLOOD_PATH}"
    )
    source = QUADTREE_BLOOD_PATH.read_text(encoding="utf-8")

    assert "#[test]" not in source
    assert "@test" not in source
    assert re.search(r"\bpub\s+fn\s+test_[A-Za-z0-9_]*\s*\([^)]*\)\s*->\s*u8\b", source), (
        "Expected at least one `pub fn test_* (...) -> u8` self-test function"
    )

    for token in _FORBIDDEN_CAP_TOKENS:
        assert token not in source, f"Forbidden cap token found: {token}"

    assert not _WINDOWS_DRIVE_RE.search(source), (
        "Windows drive path literal found in Blood module"
    )
    assert not _USER_HOME_RE.search(source), (
        "User home path literal found in Blood module"
    )


def test_reference_oracle_cases() -> None:
    # Empty grids
    assert py_merge_quadtree_rects(0, 0, 64, []) == []
    assert py_merge_quadtree_rects(4, 4, 64, [False] * 16) == []

    # Single dirty tile
    single_mask = [False] * 16
    single_mask[5] = True  # (col=1, row=1)
    assert py_merge_quadtree_rects(4, 4, 32, single_mask) == [
        {"x": 32, "y": 32, "w": 32, "h": 32, "level": 0, "dirty_tiles": 1}
    ]

    # Sparse disjoint tiles preserved: different quadrants
    diff_quad_mask = [False] * 16
    diff_quad_mask[0] = True   # (0, 0)
    diff_quad_mask[15] = True  # (3, 3)
    assert py_merge_quadtree_rects(4, 4, 16, diff_quad_mask) == [
        {"x": 0, "y": 0, "w": 16, "h": 16, "level": 0, "dirty_tiles": 1},
        {"x": 48, "y": 48, "w": 16, "h": 16, "level": 0, "dirty_tiles": 1},
    ]

    # Sparse disjoint tiles preserved: 2 diagonal tiles in same quadrant
    diag_mask = [False] * 16
    diag_mask[0] = True  # (0, 0)
    diag_mask[5] = True  # (1, 1)
    assert py_merge_quadtree_rects(4, 4, 16, diag_mask) == [
        {"x": 0, "y": 0, "w": 16, "h": 16, "level": 0, "dirty_tiles": 1},
        {"x": 16, "y": 16, "w": 16, "h": 16, "level": 0, "dirty_tiles": 1},
    ]

    # Dense quadrant collapse: 3 of 4 children
    three_of_four = [False] * 16
    for idx in (0, 1, 4):
        three_of_four[idx] = True
    assert py_merge_quadtree_rects(4, 4, 16, three_of_four) == [
        {"x": 0, "y": 0, "w": 32, "h": 32, "level": 1, "dirty_tiles": 3}
    ]

    # Dense quadrant collapse: 4 of 4 children
    four_of_four = [False] * 16
    for idx in (0, 1, 4, 5):
        four_of_four[idx] = True
    assert py_merge_quadtree_rects(4, 4, 16, four_of_four) == [
        {"x": 0, "y": 0, "w": 32, "h": 32, "level": 1, "dirty_tiles": 4}
    ]

    # Full-frame saturation: 4x4 all-True collapses to 1 rect
    assert py_merge_quadtree_rects(4, 4, 16, [True] * 16) == [
        {"x": 0, "y": 0, "w": 64, "h": 64, "level": 2, "dirty_tiles": 16}
    ]

    # Odd dimensions: 3x5 grid clamped properly to frame bounds
    odd_rects = py_merge_quadtree_rects(3, 5, 10, [True] * 15)
    assert odd_rects
    for rect in odd_rects:
        assert rect["x"] >= 0
        assert rect["y"] >= 0
        assert rect["x"] + rect["w"] <= 30
        assert rect["y"] + rect["h"] <= 50
    assert sum(r["dirty_tiles"] for r in odd_rects) == 15

    # Idempotent re-merge: rasterizing merged rects and re-merging yields same output
    re_mask = [False] * 16
    for r in py_merge_quadtree_rects(4, 4, 16, three_of_four):
        for gy in range(r["y"] // 16, (r["y"] + r["h"]) // 16):
            for gx in range(r["x"] // 16, (r["x"] + r["w"]) // 16):
                re_mask[gy * 4 + gx] = True
    assert py_merge_quadtree_rects(4, 4, 16, re_mask) == [
        {"x": 0, "y": 0, "w": 32, "h": 32, "level": 1, "dirty_tiles": 4}
    ]

    # Zero tile_size defaults to 64
    assert py_merge_quadtree_rects(2, 2, 0, [True, False, False, False]) == [
        {"x": 0, "y": 0, "w": 64, "h": 64, "level": 0, "dirty_tiles": 1}
    ]


def test_blood_cli_check_and_locator() -> None:
    blood_bin = _locate_blood_binary()
    if not blood_bin:
        pytest.skip("blood binary not available")

    proc = subprocess.run(
        [blood_bin, "check", QUADTREE_BLOOD_PATH.name],
        cwd=str(QUADTREE_BLOOD_PATH.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood check failed (rc={proc.returncode}):\n"
        f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
    )
