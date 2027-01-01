"""Parity and static contract tests for XI-2 (#7408) tile_coalescer.blood."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BLOOD_MODULE = REPO_ROOT / "fractalpus-native" / "world_delta_index_s0" / "tile_coalescer.blood"

SOURCE_FLAG_NONE = 0
SOURCE_FLAG_WGC = 1
SOURCE_FLAG_UIA = 2
SOURCE_FLAG_BOTH = 3
BPS_SCALE = 10000


@dataclass(frozen=True)
class DirtyTileRect:
    x: int
    y: int
    w: int
    h: int
    gen: int = 0
    source_flags: int = SOURCE_FLAG_NONE


@dataclass(frozen=True)
class CoalescePairResult:
    merged: bool
    rect: DirtyTileRect
    waste_area: int


def rect_valid(r: DirtyTileRect) -> bool:
    return r.w >= 0 and r.h >= 0


def rect_empty(r: DirtyTileRect) -> bool:
    return r.w <= 0 or r.h <= 0


def rect_area(r: DirtyTileRect) -> int:
    return 0 if rect_empty(r) else r.w * r.h


def rects_overlap_or_touch(a: DirtyTileRect, b: DirtyTileRect, gap_px: int = 0) -> bool:
    if rect_empty(a) or rect_empty(b):
        return False
    g = max(gap_px, 0)
    return (
        a.x <= b.x + b.w + g
        and a.x + a.w + g >= b.x
        and a.y <= b.y + b.h + g
        and a.y + a.h + g >= b.y
    )


def rect_contains(outer: DirtyTileRect, inner: DirtyTileRect) -> bool:
    if rect_empty(outer):
        return False
    if rect_empty(inner):
        return True
    return (
        inner.x >= outer.x
        and inner.y >= outer.y
        and inner.x + inner.w <= outer.x + outer.w
        and inner.y + inner.h <= outer.y + outer.h
    )


def rect_union(a: DirtyTileRect, b: DirtyTileRect) -> DirtyTileRect:
    flags = a.source_flags | b.source_flags
    max_gen = max(a.gen, b.gen)
    if rect_empty(a) and rect_empty(b):
        return DirtyTileRect(0, 0, 0, 0, max_gen, flags)
    if rect_empty(a):
        return DirtyTileRect(b.x, b.y, b.w, b.h, max_gen, flags)
    if rect_empty(b):
        return DirtyTileRect(a.x, a.y, a.w, a.h, max_gen, flags)
    x1 = min(a.x, b.x)
    y1 = min(a.y, b.y)
    x2 = max(a.x + a.w, b.x + b.w)
    y2 = max(a.y + a.h, b.y + b.h)
    return DirtyTileRect(x1, y1, x2 - x1, y2 - y1, max_gen, flags)


def rect_intersection_area(a: DirtyTileRect, b: DirtyTileRect) -> int:
    if rect_empty(a) or rect_empty(b):
        return 0
    if not (a.x < b.x + b.w and a.x + a.w > b.x and a.y < b.y + b.h and a.y + a.h > b.y):
        return 0
    x1 = max(a.x, b.x)
    y1 = max(a.y, b.y)
    x2 = min(a.x + a.w, b.x + b.w)
    y2 = min(a.y + a.h, b.y + b.h)
    return (x2 - x1) * (y2 - y1)


def coalesce_area_waste(a: DirtyTileRect, b: DirtyTileRect) -> int:
    if rect_empty(a) or rect_empty(b):
        return 0
    merged = rect_union(a, b)
    union_area = rect_area(merged)
    covered = rect_area(a) + rect_area(b) - rect_intersection_area(a, b)
    return union_area - covered if union_area > covered else 0


def coalesce_pair(
    a: DirtyTileRect,
    b: DirtyTileRect,
    gap_px: int = 0,
    max_waste_bps: int = 0,
) -> CoalescePairResult:
    waste = coalesce_area_waste(a, b)
    merged = rect_union(a, b)
    if rect_empty(a) or rect_empty(b):
        return CoalescePairResult(True, merged, 0)
    if rect_contains(a, b) or rect_contains(b, a):
        return CoalescePairResult(True, merged, 0)
    if rects_overlap_or_touch(a, b, gap_px):
        return CoalescePairResult(True, merged, waste)
    union_area = rect_area(merged)
    if max_waste_bps >= 0 and union_area > 0 and waste * BPS_SCALE <= union_area * max_waste_bps:
        return CoalescePairResult(True, merged, waste)
    return CoalescePairResult(False, a, waste)


def burst_reduction_ratio(input_count: int, output_count: int) -> int:
    if input_count <= 0 or output_count >= input_count:
        return 0
    return ((input_count - output_count) * BPS_SCALE) // input_count


def test_blood_module_contract_and_hygiene() -> None:
    assert BLOOD_MODULE.is_file(), f"Missing {BLOOD_MODULE}"
    text = BLOOD_MODULE.read_text(encoding="utf-8")

    # Blood test syntax law: never @test or #[test]
    assert "@test" not in text
    assert "#[test]" not in text

    # Required namespace and types
    assert "namespace world_delta_index_s0" in text
    assert "pub struct DirtyTileRect" in text
    assert "pub struct CoalescePairResult" in text

    # Required operations
    for fn_name in (
        "rect_valid",
        "rect_empty",
        "rect_area",
        "rects_overlap_or_touch",
        "rect_contains",
        "rect_union",
        "rect_intersection_area",
        "coalesce_area_waste",
        "coalesce_pair",
        "burst_reduction_ratio",
    ):
        assert f"pub fn {fn_name}(" in text

    # Blood pub fn test_*() -> u8 tests present
    test_fns = re.findall(r"pub fn (test_[a-z0-9_]+)\(\) -> u8", text)
    assert len(test_fns) >= 7

    # Zero invented caps or machine-local paths
    for forbidden in ("HARD_CAP_", "MAX_WORKERS", "MAX_TABS", "C:\\Users\\", "/Users/"):
        assert forbidden not in text


def test_rect_basic_parity() -> None:
    r = DirtyTileRect(10, 20, 30, 40, 1, SOURCE_FLAG_WGC)
    z = DirtyTileRect(0, 0, 0, 10, 0, SOURCE_FLAG_NONE)
    neg = DirtyTileRect(0, 0, -5, 10, 0, SOURCE_FLAG_NONE)

    assert rect_valid(r) and not rect_empty(r) and rect_area(r) == 1200
    assert rect_valid(z) and rect_empty(z) and rect_area(z) == 0
    assert not rect_valid(neg) and rect_empty(neg) and rect_area(neg) == 0


def test_overlap_touch_and_gap_parity() -> None:
    a = DirtyTileRect(0, 0, 10, 10, 1, SOURCE_FLAG_WGC)
    b = DirtyTileRect(10, 0, 10, 10, 2, SOURCE_FLAG_UIA)
    c = DirtyTileRect(14, 0, 10, 10, 3, SOURCE_FLAG_WGC)

    assert rects_overlap_or_touch(a, b, 0)
    assert not rects_overlap_or_touch(a, c, 0)
    assert rects_overlap_or_touch(a, c, 4)
    assert not rects_overlap_or_touch(a, c, -5)


def test_contains_and_union_flags_parity() -> None:
    outer = DirtyTileRect(0, 0, 100, 100, 1, SOURCE_FLAG_WGC)
    inner = DirtyTileRect(10, 10, 20, 20, 2, SOURCE_FLAG_UIA)
    outside = DirtyTileRect(90, 90, 20, 20, 3, SOURCE_FLAG_WGC)

    assert rect_contains(outer, inner)
    assert not rect_contains(outer, outside)

    a = DirtyTileRect(10, 20, 30, 40, 2, SOURCE_FLAG_WGC)
    b = DirtyTileRect(25, 10, 50, 30, 5, SOURCE_FLAG_UIA)
    u = rect_union(a, b)
    assert (u.x, u.y, u.w, u.h) == (10, 10, 65, 50)
    assert u.gen == 5
    assert u.source_flags == SOURCE_FLAG_BOTH


def test_coalesce_waste_pair_and_burst_ratio_parity() -> None:
    a = DirtyTileRect(0, 0, 10, 10, 1, SOURCE_FLAG_WGC)
    b = DirtyTileRect(10, 10, 10, 10, 2, SOURCE_FLAG_UIA)
    c = DirtyTileRect(10, 0, 10, 10, 4, SOURCE_FLAG_UIA)
    far = DirtyTileRect(100, 100, 10, 10, 2, SOURCE_FLAG_WGC)

    assert coalesce_area_waste(a, b) == 200
    assert coalesce_area_waste(a, c) == 0

    r1 = coalesce_pair(a, c, 0, 0)
    assert r1.merged and r1.rect.w == 20 and r1.rect.source_flags == SOURCE_FLAG_BOTH
    assert r1.rect.gen == 4 and r1.waste_area == 0

    r2 = coalesce_pair(a, far, 0, 1000)
    assert not r2.merged

    # Within waste ratio threshold (200 / 400 = 5000 bps)
    r3 = coalesce_pair(a, b, -1, 5000)
    assert r3.merged and r3.waste_area == 200

    assert burst_reduction_ratio(0, 0) == 0
    assert burst_reduction_ratio(4, 4) == 0
    assert burst_reduction_ratio(4, 1) == 7500
    assert burst_reduction_ratio(10, 12) == 0
