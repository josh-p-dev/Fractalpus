"""Pure-Python tile dHash, luma extraction, NCC/SSIM, and ROI shift helpers."""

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

from fractalpus.ghost_hands.jev_vision_pyramid import dhash_hamming_distance


def _compute_tile_dhash_64_from_luma_2d(luma_2d: Any, x: int, y: int, w: int, h: int) -> str:
    """Compute 64-bit horizontal gradient dHash (16-char hex) for a tile crop on a float luma grid."""
    if w <= 0 or h <= 0:
        return "0" * 16
    use_np_arr = _np is not None and isinstance(luma_2d, _np.ndarray)
    tile = luma_2d[y : y + h, x : x + w] if use_np_arr else None
    grid = [[0.0] * 9 for _ in range(8)]
    for r in range(8):
        y0, y1 = (r * h) // 8, max((r * h) // 8 + 1, ((r + 1) * h) // 8)
        for c in range(9):
            x0, x1 = (c * w) // 9, max((c * w) // 9 + 1, ((c + 1) * w) // 9)
            if use_np_arr:
                grid[r][c] = float(tile[y0:y1, x0:x1].mean())
            else:
                vals = [luma_2d[py * w + px] for py in range(y0, min(h, y1)) for px in range(x0, min(w, x1))]
                grid[r][c] = (sum(vals) / len(vals)) if vals else 0.0
    bits = 0
    for r in range(8):
        row = grid[r]
        for c in range(8):
            if row[c] > row[c + 1]:
                bits |= 1 << (r * 8 + c)
    return f"{bits:016x}"


def _compute_tile_dhash_64_from_pil(gray_im: Any, x: int, y: int, w: int, h: int) -> str:
    """Compute 64-bit horizontal gradient dHash (16-char hex) for a tile crop on a PIL 'L' image."""
    if w <= 0 or h <= 0:
        return "0" * 16
    tile = gray_im.crop((x, y, x + w, y + h))
    resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "BOX", 4)
    small = tile.resize((9, 8), resample=resample)
    px = list(small.tobytes())
    bits = 0
    for r in range(8):
        row_off = r * 9
        for c in range(8):
            if px[row_off + c] > px[row_off + c + 1]:
                bits |= 1 << (r * 8 + c)
    return f"{bits:016x}"


def _compute_tile_dhash_hamming(
    *,
    use_np: bool,
    use_pil: bool,
    luma_full_a: Any,
    luma_full_b: Any,
    gray_full_a: Any,
    gray_full_b: Any,
    luma_a_flat: list[float] | None,
    luma_b_flat: list[float] | None,
    tx: int,
    ty: int,
    tw: int,
    th: int,
) -> int:
    if use_np:
        ha = _compute_tile_dhash_64_from_luma_2d(luma_full_a, tx, ty, tw, th)
        hb = _compute_tile_dhash_64_from_luma_2d(luma_full_b, tx, ty, tw, th)
    elif use_pil:
        ha = _compute_tile_dhash_64_from_pil(gray_full_a, tx, ty, tw, th)
        hb = _compute_tile_dhash_64_from_pil(gray_full_b, tx, ty, tw, th)
    else:
        assert luma_a_flat is not None and luma_b_flat is not None
        ha = _compute_tile_dhash_64_from_luma_2d(luma_a_flat, tx, ty, tw, th)
        hb = _compute_tile_dhash_64_from_luma_2d(luma_b_flat, tx, ty, tw, th)
    return dhash_hamming_distance(ha, hb)


def _extract_tile_luma(
    rgb: bytes,
    img_w: int,
    x: int,
    y: int,
    w: int,
    h: int,
) -> list[float]:
    luma: list[float] = []
    for py in range(y, y + h):
        row_off = py * img_w * 3
        for px in range(x, x + w):
            off = row_off + px * 3
            r = rgb[off]
            g = rgb[off + 1]
            b = rgb[off + 2]
            luma.append((0.299 * r + 0.587 * g + 0.114 * b) / 255.0)
    return luma


def _ncc_ssim(mean_a: float, mean_b: float, var_a: float, var_b: float, cov: float, mad: float) -> tuple[float, float, float]:
    denom_ncc = math.sqrt(var_a * var_b)
    ncc = (1.0 if mad < 1e-6 else 0.0) if denom_ncc < 1e-12 else max(-1.0, min(1.0, cov / denom_ncc))
    c1, c2 = 0.01 ** 2, 0.03 ** 2
    ssim_den = (mean_a ** 2 + mean_b ** 2 + c1) * (var_a + var_b + c2)
    ssim_proxy = max(0.0, min(1.0, (2.0 * mean_a * mean_b + c1) * (2.0 * cov + c2) / ssim_den)) if ssim_den > 0 else 1.0
    return mad, ssim_proxy, ncc


def _valid_roi_shifts(img_w: int, img_h: int, x: int, y: int, w: int, h: int, max_shift: int) -> list[tuple[int, int]]:
    return [
        (dx, dy)
        for dy in range(-max_shift, max_shift + 1)
        if 0 <= y + dy and y + dy + h <= img_h
        for dx in range(-max_shift, max_shift + 1)
        if 0 <= x + dx and x + dx + w <= img_w
    ]


def _compute_tile_metrics(luma_a: list[float], luma_b: list[float]) -> tuple[float, float, float]:
    """Return ``(mean_abs_diff, ssim_proxy, ncc_score)`` for equal-length luma vectors."""
    n = len(luma_a)
    if n == 0:
        return 0.0, 1.0, 1.0
    mad = sum(abs(a - b) for a, b in zip(luma_a, luma_b)) / n
    mean_a, mean_b = sum(luma_a) / n, sum(luma_b) / n
    var_a = sum((a - mean_a) ** 2 for a in luma_a) / n
    var_b = sum((b - mean_b) ** 2 for b in luma_b) / n
    cov = sum((a - mean_a) * (b - mean_b) for a, b in zip(luma_a, luma_b)) / n
    return _ncc_ssim(mean_a, mean_b, var_a, var_b, cov, mad)


def _estimate_roi_shift(
    rgb_a: bytes,
    rgb_b: bytes,
    img_w: int,
    img_h: int,
    x: int,
    y: int,
    w: int,
    h: int,
    max_shift: int,
) -> tuple[int, int]:
    """Tier-2 bounded local search for (dx, dy) shift on a mutated tile."""
    if max_shift <= 0:
        return (0, 0)
    luma_a = _extract_tile_luma(rgb_a, img_w, x, y, w, h)
    best_shift = (0, 0)
    best_mad = float("inf")

    for dy in range(-max_shift, max_shift + 1):
        ny = y + dy
        if ny < 0 or ny + h > img_h:
            continue
        for dx in range(-max_shift, max_shift + 1):
            nx = x + dx
            if nx < 0 or nx + w > img_w:
                continue
            luma_b = _extract_tile_luma(rgb_b, img_w, nx, ny, w, h)
            mad = sum(abs(a - b) for a, b in zip(luma_a, luma_b)) / len(luma_a)
            if mad < best_mad:
                best_mad = mad
                best_shift = (dx, dy)

    return best_shift
