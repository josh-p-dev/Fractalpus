"""NumPy-accelerated tile metrics and ROI shift estimation."""

from __future__ import annotations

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


def _rgb_to_luma_np(rgb: Any, w: int, h: int) -> Any:
    """Convert raw RGB bytes or ``(H, W, 3)`` uint8 ndarray into float32 luma in ``[0, 1]``."""
    if isinstance(rgb, _np.ndarray):
        arr = (
            rgb
            if rgb.shape == (h, w, 3) and rgb.dtype == _np.uint8
            else _np.asarray(rgb, dtype=_np.uint8).reshape((h, w, 3))
        )
    else:
        arr = _np.frombuffer(rgb, dtype=_np.uint8).reshape((h, w, 3))
    wr = _np.float32(0.299 / 255.0)
    wg = _np.float32(0.587 / 255.0)
    wb = _np.float32(0.114 / 255.0)
    if h <= 32 or w == 0:
        out = _np.multiply(arr[:, :, 0], wr, dtype=_np.float32)
        tmp = _np.multiply(arr[:, :, 1], wg, dtype=_np.float32)
        out += tmp
        _np.multiply(arr[:, :, 2], wb, out=tmp)
        out += tmp
        return out
    rows = 32
    out = _np.empty((h, w), dtype=_np.float32)
    tmp = _np.empty((rows, w), dtype=_np.float32)
    for y0 in range(0, h, rows):
        y1 = min(h, y0 + rows)
        t = tmp[: y1 - y0]
        o = out[y0:y1]
        s = arr[y0:y1]
        _np.multiply(s[:, :, 0], wr, out=o)
        _np.multiply(s[:, :, 1], wg, out=t)
        o += t
        _np.multiply(s[:, :, 2], wb, out=t)
        o += t
    return out


def _compute_tile_metrics_np(
    luma_a: Any,
    luma_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
) -> tuple[float, float, float]:
    """Vectorized NumPy tile metrics matching pure-stdlib semantics."""
    a = luma_a[y : y + h, x : x + w]
    b = luma_b[y : y + h, x : x + w]
    n = a.size
    if n == 0:
        return 0.0, 1.0, 1.0

    af = a if a.dtype == _np.float32 else a.astype(_np.float32, copy=False)
    bf = b if b.dtype == _np.float32 else b.astype(_np.float32, copy=False)
    inv_n = 1.0 / n

    da = _np.subtract(af, bf)
    _np.abs(da, out=da)
    mad = float(da.sum(dtype=_np.float32)) * inv_n
    if mad == 0.0:
        return 0.0, 1.0, 1.0

    mean_a = float(af.sum(dtype=_np.float32)) * inv_n
    mean_b = float(bf.sum(dtype=_np.float32)) * inv_n

    # Reuse the contiguous (h, w) float32 buffer `da` and use BLAS sdot on 1D views.
    _np.subtract(af, _np.float32(mean_a), out=da)
    db = _np.subtract(bf, _np.float32(mean_b))
    da_1d = da.ravel()
    db_1d = db.ravel()
    var_a = max(0.0, float(_np.dot(da_1d, da_1d)) * inv_n)
    var_b = max(0.0, float(_np.dot(db_1d, db_1d)) * inv_n)
    cov = float(_np.dot(da_1d, db_1d)) * inv_n
    return _ncc_ssim(mean_a, mean_b, var_a, var_b, cov, mad)


def _estimate_roi_shift_np(
    luma_a: Any,
    luma_b: Any,
    x: int,
    y: int,
    w: int,
    h: int,
    max_shift: int,
) -> tuple[int, int]:
    """Tier-2 vectorized NumPy local shift search (2-stage for large tiles)."""
    if max_shift <= 0 or w <= 0 or h <= 0:
        return (0, 0)

    img_h, img_w = luma_a.shape
    valid_shifts = _valid_roi_shifts(img_w, img_h, x, y, w, h, max_shift)
    if not valid_shifts:
        return (0, 0)

    patch_a = luma_a[y : y + h, x : x + w]
    if patch_a.size == 0:
        return (0, 0)

    pa_f32 = patch_a if patch_a.dtype == _np.float32 else patch_a.astype(_np.float32, copy=False)

    s = 4
    if w * h <= 16384 or h < s or w < s:
        best_shift = (0, 0)
        best_mad = float("inf")
        buf = _np.empty_like(pa_f32)
        for dx, dy in valid_shifts:
            pb = luma_b[y + dy : y + dy + h, x + dx : x + dx + w]
            pb_f32 = pb if pb.dtype == _np.float32 else pb.astype(_np.float32, copy=False)
            _np.subtract(pa_f32, pb_f32, out=buf)
            _np.abs(buf, out=buf)
            mad = float(buf.mean(dtype=_np.float64))
            if mad < best_mad:
                best_mad = mad
                best_shift = (dx, dy)
                if mad == 0.0:
                    return best_shift
        return best_shift

    # Stage 1: Exact 4x4 box-sum sweep via separable 4-tap float32 sums
    # (prevents thin-stroke aliasing; sums avoid multiplying the full box grid by 1/16).
    h_s = h // s
    w_s = w // s
    ch = h_s * s
    cw = w_s * s
    pa_sum = (
        pa_f32[:ch, :cw]
        .reshape(h_s, s, w_s, s)
        .sum(axis=(1, 3), dtype=_np.float32)
    )

    min_y = min(y + dy for _, dy in valid_shifts)
    max_y = max(y + dy for _, dy in valid_shifts) + ch
    min_x = min(x + dx for dx, _ in valid_shifts)
    max_x = max(x + dx for dx, _ in valid_shifts) + cw
    sub_b = luma_b[min_y:max_y, min_x:max_x]
    sub_b_f32 = sub_b if sub_b.dtype == _np.float32 else sub_b.astype(_np.float32, copy=False)
    hsum = _np.add(sub_b_f32[:, :-3], sub_b_f32[:, 1:-2])
    hsum += sub_b_f32[:, 2:-1]
    hsum += sub_b_f32[:, 3:]
    box_f32 = _np.add(hsum[:-3, :], hsum[1:-2, :])
    box_f32 += hsum[2:-1, :]
    box_f32 += hsum[3:, :]

    coarse_scores: list[tuple[float, int, int, int]] = []
    coarse_buf = _np.empty_like(pa_sum)
    for idx, (dx, dy) in enumerate(valid_shifts):
        y0 = (y + dy) - min_y
        x0 = (x + dx) - min_x
        _np.subtract(pa_sum, box_f32[y0 : y0 + ch : s, x0 : x0 + cw : s], out=coarse_buf)
        _np.abs(coarse_buf, out=coarse_buf)
        csum = float(coarse_buf.sum(dtype=_np.float32))
        coarse_scores.append((csum, idx, dx, dy))

    coarse_scores.sort(key=lambda item: (item[0], item[1]))
    # Order Stage 2 best-coarse-first to tighten monotonic early-exit bound immediately.
    candidates: list[tuple[int, int, int]] = [
        (item[2], item[3], item[1]) for item in coarse_scores[:6]
    ]
    if (0, 0) in valid_shifts and all((dx, dy) != (0, 0) for dx, dy, _idx in candidates):
        candidates.append((0, 0, valid_shifts.index((0, 0))))

    # Stage 2: exact full-resolution SAD over selected candidates with
    # cache-friendly 32-row strips and exact monotonic early-exit pruning.
    pa_full = _np.ascontiguousarray(pa_f32)
    strip = min(32, h)
    buf = _np.empty((strip, w), dtype=_np.float32)
    best_shift = (0, 0)
    best_sum = float("inf")
    best_idx = 10**9
    for dx, dy, idx in candidates:
        pb = luma_b[y + dy : y + dy + h, x + dx : x + dx + w]
        pb_f32 = pb if pb.dtype == _np.float32 else pb.astype(_np.float32, copy=False)
        running = 0.0
        aborted = False
        for r0 in range(0, h, strip):
            r1 = min(h, r0 + strip)
            b_sl = buf[: r1 - r0]
            _np.subtract(pa_full[r0:r1], pb_f32[r0:r1], out=b_sl)
            _np.abs(b_sl, out=b_sl)
            running += float(b_sl.sum(dtype=_np.float32))
            if running > best_sum:
                aborted = True
                break
        if not aborted and (running < best_sum or (running == best_sum and idx < best_idx)):
            best_sum = running
            best_shift = (dx, dy)
            best_idx = idx
            if running == 0.0:
                return best_shift
    return best_shift
