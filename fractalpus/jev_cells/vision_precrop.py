"""Deterministic vision pre-crop & tile-beam ROI planner (pure geometry, zero binary deps).

Generates overlapping multi-scale tiles and saliency-guided ROI crops over
normalized ``[0, 1]`` frame coordinates, with exact coordinate round-trip
mapping (``max_abs_err < 1e-6``) and high-density target coverage verification.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class NormalizedBox:
    """Axis-aligned bounding box in normalized ``[0.0, 1.0]`` coordinates."""

    x1: float
    y1: float
    x2: float
    y2: float

    def __post_init__(self) -> None:
        if not (0.0 <= self.x1 < self.x2 <= 1.0):
            raise ValueError(f"Invalid x bounds: [{self.x1}, {self.x2}]")
        if not (0.0 <= self.y1 < self.y2 <= 1.0):
            raise ValueError(f"Invalid y bounds: [{self.y1}, {self.y2}]")

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def area(self) -> float:
        return self.width * self.height

    def to_dict(self) -> dict[str, float]:
        return {"x1": self.x1, "y1": self.y1, "x2": self.x2, "y2": self.y2}


@dataclass(frozen=True)
class TileSpec:
    """Single tile or saliency ROI crop specification."""

    tile_id: str
    scale: int
    row: int
    col: int
    bounds: NormalizedBox
    saliency_score: float = 0.0
    kind: str = "grid"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tile_id": self.tile_id,
            "scale": self.scale,
            "row": self.row,
            "col": self.col,
            "bounds": self.bounds.to_dict(),
            "saliency_score": self.saliency_score,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class CoverageReport:
    """Verification report for target coverage across generated tiles."""

    total_targets: int
    covered_targets: int
    coverage_ratio: float
    uncovered_indices: tuple[int, ...]
    min_containment: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp01(val: float) -> float:
    return max(0.0, min(1.0, float(val)))


def generate_multiscale_tiles(
    *,
    scales: Sequence[int] = (1, 2, 3),
    overlap: float = 0.25,
) -> list[TileSpec]:
    """Generate deterministic overlapping multi-scale tiles over ``[0, 1]^2``."""
    if not (0.0 <= overlap < 0.9):
        raise ValueError("overlap must be in [0.0, 0.9)")
    tiles: list[TileSpec] = []
    for scale in scales:
        if scale < 1:
            raise ValueError(f"scale must be >= 1, got {scale}")
        if scale == 1:
            tiles.append(
                TileSpec(
                    tile_id="s1_r0_c0",
                    scale=1,
                    row=0,
                    col=0,
                    bounds=NormalizedBox(0.0, 0.0, 1.0, 1.0),
                    kind="grid",
                )
            )
            continue

        # Tile width/height sized so ``scale`` tiles span [0, 1] with ``overlap``
        tile_span = 1.0 / (scale - overlap * (scale - 1))
        stride = tile_span * (1.0 - overlap)
        for r in range(scale):
            y1 = 0.0 if r == 0 else min(1.0 - tile_span, r * stride)
            y2 = 1.0 if r == scale - 1 else min(1.0, y1 + tile_span)
            for c in range(scale):
                x1 = 0.0 if c == 0 else min(1.0 - tile_span, c * stride)
                x2 = 1.0 if c == scale - 1 else min(1.0, x1 + tile_span)
                tiles.append(
                    TileSpec(
                        tile_id=f"s{scale}_r{r}_c{c}",
                        scale=scale,
                        row=r,
                        col=c,
                        bounds=NormalizedBox(
                            _clamp01(x1),
                            _clamp01(y1),
                            _clamp01(x2),
                            _clamp01(y2),
                        ),
                        kind="grid",
                    )
                )
    return tiles


def plan_saliency_rois(
    saliency_boxes: Sequence[tuple[NormalizedBox, float]],
    *,
    padding: float = 0.08,
    scales: Sequence[int] = (1, 2),
    overlap: float = 0.25,
) -> list[TileSpec]:
    """Combine multi-scale grid tiles with saliency-guided padded ROI crops."""
    tiles = generate_multiscale_tiles(scales=scales, overlap=overlap)
    ordered = sorted(saliency_boxes, key=lambda item: float(item[1]), reverse=True)
    for idx, (box, score) in enumerate(ordered):
        pad_x = max(padding * box.width, padding * 0.5)
        pad_y = max(padding * box.height, padding * 0.5)
        x1 = _clamp01(box.x1 - pad_x)
        y1 = _clamp01(box.y1 - pad_y)
        x2 = _clamp01(box.x2 + pad_x)
        y2 = _clamp01(box.y2 + pad_y)
        if x2 <= x1:
            x2 = min(1.0, x1 + 1e-4)
        if y2 <= y1:
            y2 = min(1.0, y1 + 1e-4)
        tiles.append(
            TileSpec(
                tile_id=f"roi_{idx}",
                scale=0,
                row=idx,
                col=0,
                bounds=NormalizedBox(x1, y1, x2, y2),
                saliency_score=float(score),
                kind="roi",
            )
        )
    return tiles


def map_tile_box_to_frame(
    tile_box: NormalizedBox,
    tile_bounds: NormalizedBox,
) -> NormalizedBox:
    """Map a normalized box inside ``tile_bounds`` back to full-frame ``[0, 1]`` coords."""
    fx1 = tile_bounds.x1 + tile_box.x1 * tile_bounds.width
    fy1 = tile_bounds.y1 + tile_box.y1 * tile_bounds.height
    fx2 = tile_bounds.x1 + tile_box.x2 * tile_bounds.width
    fy2 = tile_bounds.y1 + tile_box.y2 * tile_bounds.height
    return NormalizedBox(_clamp01(fx1), _clamp01(fy1), _clamp01(fx2), _clamp01(fy2))


def map_frame_box_to_tile(
    frame_box: NormalizedBox,
    tile_bounds: NormalizedBox,
) -> NormalizedBox | None:
    """Project a full-frame normalized box into ``tile_bounds`` local ``[0, 1]`` coords.

    Returns ``None`` if the frame box does not intersect the tile.
    """
    ix1 = max(frame_box.x1, tile_bounds.x1)
    iy1 = max(frame_box.y1, tile_bounds.y1)
    ix2 = min(frame_box.x2, tile_bounds.x2)
    iy2 = min(frame_box.y2, tile_bounds.y2)
    if ix2 <= ix1 or iy2 <= iy1:
        return None
    tx1 = (ix1 - tile_bounds.x1) / tile_bounds.width
    ty1 = (iy1 - tile_bounds.y1) / tile_bounds.height
    tx2 = (ix2 - tile_bounds.x1) / tile_bounds.width
    ty2 = (iy2 - tile_bounds.y1) / tile_bounds.height
    return NormalizedBox(_clamp01(tx1), _clamp01(ty1), _clamp01(tx2), _clamp01(ty2))


def _containment_ratio(target: NormalizedBox, tile: NormalizedBox) -> float:
    ix1 = max(target.x1, tile.x1)
    iy1 = max(target.y1, tile.y1)
    ix2 = min(target.x2, tile.x2)
    iy2 = min(target.y2, tile.y2)
    if ix2 <= ix1 or iy2 <= iy1 or target.area <= 0.0:
        return 0.0
    inter_area = (ix2 - ix1) * (iy2 - iy1)
    return inter_area / target.area


def verify_target_coverage(
    targets: Sequence[NormalizedBox],
    tiles: Sequence[TileSpec],
    *,
    min_containment: float = 0.99,
) -> CoverageReport:
    """Verify that every target box is cleanly covered by at least one tile."""
    if not targets:
        return CoverageReport(
            total_targets=0,
            covered_targets=0,
            coverage_ratio=1.0,
            uncovered_indices=(),
            min_containment=min_containment,
        )
    uncovered: list[int] = []
    for idx, target in enumerate(targets):
        best = max((_containment_ratio(target, t.bounds) for t in tiles), default=0.0)
        if best + 1e-9 < min_containment:
            uncovered.append(idx)
    covered = len(targets) - len(uncovered)
    return CoverageReport(
        total_targets=len(targets),
        covered_targets=covered,
        coverage_ratio=covered / len(targets),
        uncovered_indices=tuple(uncovered),
        min_containment=min_containment,
    )
