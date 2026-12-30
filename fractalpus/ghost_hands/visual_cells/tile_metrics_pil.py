"""Pillow-accelerated tile metrics and ROI shift estimation."""

from __future__ import annotations

import math
from typing import Any

try:
    import numpy as _np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional fast-path
    _np = None

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
    from PIL import ImageChops as _PILImageChops
    from PIL import ImageStat as _PILImageStat
    from PIL import PngImagePlugin as _PILPngImagePlugin
except Exception:  # pragma: no cover - optional fast-path
    _PILImage = None
    _PILImageChops = None
    _PILImageStat = None
    _PILPngImagePlugin = None

from fractalpus.ghost_hands.visual_cells.tile_metrics import (
    _ncc_ssim,
    _valid_roi_shifts,
)


def _rgb_to_luma_pil(rgb: bytes, w: int, h: int) -> Any:
    """Convert raw RGB bytes into a PIL grayscale ('L') image."""
    return _PILImage.frombytes("RGB", (w, h), rgb).convert("L")


def _pil_diff_mad(img_a: Any, img_b: Any) -> float:
    """Compute mean absolute difference in ``[0, 1]`` for equal-size 'L' images."""
    hist = _PILImageChops.difference(img_a, img_b).histogram()
    total_px = sum(hist)
    if total_px == 0:
        return 0.0
    weighted = sum(val * count for val, count in enumerate(hist))
    return weighted / (255.0 * total_px)


def _compute_tile_metrics_pil(
    gray_a: Any,
    gray_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
) -> tuple[float, float, float]:
    """Fast Pillow fallback tile metrics matching pure-stdlib semantics."""
    if w <= 0 or h <= 0:
        return 0.0, 1.0, 1.0

    box = (x, y, x + w, y + h)
    tile_a = gray_a.crop(box)
    tile_b = gray_b.crop(box)

    mad = _pil_diff_mad(tile_a, tile_b)
    if mad == 0.0:
        return 0.0, 1.0, 1.0

    stat_a = _PILImageStat.Stat(tile_a)
    stat_b = _PILImageStat.Stat(tile_b)
    mean_a = stat_a.mean[0] / 255.0
    mean_b = stat_b.mean[0] / 255.0
    inv_255_sq = 1.0 / (255.0 * 255.0)
    var_a = stat_a.var[0] * inv_255_sq
    var_b = stat_b.var[0] * inv_255_sq

    if w * h <= 4096:
        raw_a = tile_a.tobytes()
        raw_b = tile_b.tobytes()
        n = len(raw_a)
        ma_255 = stat_a.mean[0]
        mb_255 = stat_b.mean[0]
        cov = (
            sum((pa - ma_255) * (pb - mb_255) for pa, pb in zip(raw_a, raw_b)) / n
        ) * inv_255_sq
    else:
        rw = min(w, 64)
        rh = min(h, 64)
        bilinear = getattr(_PILImage, "Resampling", _PILImage).BILINEAR
        raw_a = tile_a.resize((rw, rh), bilinear).tobytes()
        raw_b = tile_b.resize((rw, rh), bilinear).tobytes()
        n = len(raw_a)
        s_ma = sum(raw_a) / n
        s_mb = sum(raw_b) / n
        s_va = (sum((pa - s_ma) ** 2 for pa in raw_a) / n) * inv_255_sq
        s_vb = (sum((pb - s_mb) ** 2 for pb in raw_b) / n) * inv_255_sq
        s_cov = (
            sum((pa - s_ma) * (pb - s_mb) for pa, pb in zip(raw_a, raw_b)) / n
        ) * inv_255_sq
        s_denom = math.sqrt(s_va * s_vb)
        if s_denom < 1e-12:
            cov = 0.0
        else:
            corr = max(-1.0, min(1.0, s_cov / s_denom))
            cov = corr * math.sqrt(var_a * var_b)
    return _ncc_ssim(mean_a, mean_b, var_a, var_b, cov, mad)


def _estimate_roi_shift_pil(
    gray_a: Any,
    gray_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    max_shift: int,
) -> tuple[int, int]:
    """Tier-2 Pillow fallback local shift search (2-stage for large tiles)."""
    if max_shift <= 0 or w <= 0 or h <= 0:
        return (0, 0)

    img_w, img_h = gray_a.size
    valid_shifts = _valid_roi_shifts(img_w, img_h, x, y, w, h, max_shift)
    if not valid_shifts:
        return (0, 0)

    tile_a = gray_a.crop((x, y, x + w, y + h))
    if w * h <= 16384:
        best_shift = (0, 0)
        best_mad = float("inf")
        for dx, dy in valid_shifts:
            tile_b = gray_b.crop((x + dx, y + dy, x + dx + w, y + dy + h))
            mad = _pil_diff_mad(tile_a, tile_b)
            if mad < best_mad:
                best_mad = mad
                best_shift = (dx, dy)
        return best_shift

    cw = max(1, w // 4)
    ch = max(1, h // 4)
    bilinear = getattr(_PILImage, "Resampling", _PILImage).BILINEAR
    tile_a_coarse = tile_a.resize((cw, ch), bilinear)
    coarse_scores: list[tuple[float, int, int, int]] = []
    for idx, (dx, dy) in enumerate(valid_shifts):
        tile_b_coarse = gray_b.crop((x + dx, y + dy, x + dx + w, y + dy + h)).resize(
            (cw, ch), bilinear
        )
        cmad = _pil_diff_mad(tile_a_coarse, tile_b_coarse)
        coarse_scores.append((cmad, idx, dx, dy))

    coarse_scores.sort(key=lambda item: (item[0], item[1]))
    top_map: dict[tuple[int, int], int] = {
        (item[2], item[3]): item[1] for item in coarse_scores[:5]
    }
    if (0, 0) in valid_shifts and (0, 0) not in top_map:
        top_map[(0, 0)] = valid_shifts.index((0, 0))
    candidates = [shift for shift, _idx in sorted(top_map.items(), key=lambda kv: kv[1])]

    best_shift = (0, 0)
    best_mad = float("inf")
    for dx, dy in candidates:
        tile_b = gray_b.crop((x + dx, y + dy, x + dx + w, y + dy + h))
        mad = _pil_diff_mad(tile_a, tile_b)
        if mad < best_mad:
            best_mad = mad
            best_shift = (dx, dy)
    return best_shift
