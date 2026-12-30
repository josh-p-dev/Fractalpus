"""Shared standalone image diff metrics helper."""

from __future__ import annotations

import hashlib
from pathlib import Path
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

from fractalpus.ghost_hands.jev_vision_pyramid import (
    compute_dhash_64,
    dhash_hamming_distance,
    encode_png_rgb,
    generate_overlapping_tiles,
)
from fractalpus.ghost_hands.visual_cells.effects import _emit_ghost_hands_decision_effect
from fractalpus.ghost_hands.visual_cells.image_decode import (
    _decode_image_rgb_fast,
    _is_uniform_rgb,
    _read_raw_bytes,
    _rgb_buffers_equal,
)
from fractalpus.ghost_hands.visual_cells.models import _PNG_MAGIC
from fractalpus.ghost_hands.visual_cells.tile_metrics import (
    _compute_tile_metrics,
    _extract_tile_luma,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics_np import (
    _compute_tile_metrics_np,
    _rgb_to_luma_np,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics_pil import (
    _compute_tile_metrics_pil,
    _rgb_to_luma_pil,
)


def compute_image_diff_metrics(
    baseline: bytes | str | Path,
    candidate: bytes | str | Path,
    *,
    tile_grid: tuple[int, int] | None = None,
    overlap_ratio: float = 0.20,
    tile_diff_threshold: float = 0.02,
    ssim_min_threshold: float = 0.92,
    dhash_max_hamming: int = 4,
) -> dict[str, Any]:
    """Compute SHA-256, 64-bit dHash, and overlapping tile-grid perceptual diff metrics."""
    try:
        raw_b = _read_raw_bytes(baseline)
        raw_c = _read_raw_bytes(candidate)
        w_b, h_b, rgb_b = _decode_image_rgb_fast(raw_b)
        if raw_b == raw_c:
            w_c, h_c, rgb_c = w_b, h_b, rgb_b
        else:
            w_c, h_c, rgb_c = _decode_image_rgb_fast(raw_c)
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.ghost_hands.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before="image_pair",
            after=f"error:{type(exc).__name__}",
            receipt_id=type(exc).__name__,
            effective=False,
            crash_count=1,
            detail={"error_type": type(exc).__name__},
        )
        raise

    base_sha = hashlib.sha256(raw_b).hexdigest()
    cand_sha = hashlib.sha256(raw_c).hexdigest()
    exact_match = base_sha == cand_sha

    if raw_b.startswith(_PNG_MAGIC):
        base_png = raw_b
    else:
        b_bytes = (
            rgb_b.tobytes()
            if (_np is not None and isinstance(rgb_b, _np.ndarray))
            else rgb_b
        )
        base_png = encode_png_rgb(w_b, h_b, b_bytes)
    if raw_c.startswith(_PNG_MAGIC):
        cand_png = raw_c
    else:
        c_bytes = (
            rgb_c.tobytes()
            if (_np is not None and isinstance(rgb_c, _np.ndarray))
            else rgb_c
        )
        cand_png = encode_png_rgb(w_c, h_c, c_bytes)

    baseline_dhash: str | None = None
    candidate_dhash: str | None = None
    dhash_hamming: int | None = None
    try:
        baseline_dhash = compute_dhash_64(base_png)
        candidate_dhash = compute_dhash_64(cand_png)
        dhash_hamming = dhash_hamming_distance(baseline_dhash, candidate_dhash)
    except (ValueError, OSError):
        baseline_dhash = None
        candidate_dhash = None
        dhash_hamming = None

    dimension_mismatch = (w_b, h_b) != (w_c, h_c)
    blank_frame_collapse = (not _rgb_buffers_equal(rgb_c, rgb_b)) and _is_uniform_rgb(rgb_c)

    def _finish(
        *,
        short_circuited: bool,
        reason: str,
        tiles_total: int,
        tiles_pruned: int,
        mutated: int,
        mean_abs_diff: float,
        min_ssim: float,
        min_ncc: float,
        detail_extra: dict[str, Any],
    ) -> dict[str, Any]:
        metrics = {
            "baseline_sha256": base_sha,
            "candidate_sha256": cand_sha,
            "exact_match": exact_match,
            "baseline_dhash": baseline_dhash,
            "candidate_dhash": candidate_dhash,
            "dhash_hamming": dhash_hamming,
            "short_circuited": short_circuited,
            "short_circuit_reason": reason,
            "blank_frame_collapse": blank_frame_collapse,
            "dimension_mismatch": dimension_mismatch,
            "tiles_total": tiles_total,
            "tiles_pruned": tiles_pruned,
            "mutated_tiles_count": mutated,
            "mean_abs_diff": round(mean_abs_diff, 6),
            "min_ssim_proxy": round(min_ssim, 6),
            "min_ncc_score": round(min_ncc, 6),
        }
        _emit_ghost_hands_decision_effect(
            action="compute_image_diff_metrics",
            consumer_id="fractalpus.ghost_hands.visual_pr_gate.verify_r7_before_after",
            activation_mechanism="compute_image_diff_metrics",
            before=base_sha[:16],
            after=f"{reason}:{cand_sha[:16]}" if short_circuited or dimension_mismatch else f"{reason}:mutated={mutated}",
            receipt_id=cand_sha[:16],
            effective=True,
            detail={"short_circuit_reason": reason, **detail_extra},
        )
        return metrics

    if dimension_mismatch:
        return _finish(short_circuited=False, reason="dimension_mismatch", tiles_total=0, tiles_pruned=0, mutated=0, mean_abs_diff=1.0, min_ssim=0.0, min_ncc=0.0, detail_extra={"dimension_mismatch": True})

    tiles = generate_overlapping_tiles(w_b, h_b, grid=tile_grid, overlap_ratio=overlap_ratio)
    tiles_total = len(tiles)

    if exact_match and not blank_frame_collapse:
        return _finish(short_circuited=True, reason="exact_sha256_match", tiles_total=tiles_total, tiles_pruned=tiles_total, mutated=0, mean_abs_diff=0.0, min_ssim=1.0, min_ncc=1.0, detail_extra={"tiles_total": tiles_total})

    if not blank_frame_collapse and dhash_hamming is not None and dhash_hamming <= dhash_max_hamming:
        return _finish(short_circuited=True, reason="dhash_near_match", tiles_total=tiles_total, tiles_pruned=tiles_total, mutated=0, mean_abs_diff=0.0, min_ssim=1.0, min_ncc=1.0, detail_extra={"tiles_total": tiles_total})

    mutated_tiles_count = 0
    mad_sum, min_ssim, min_ncc = 0.0, 1.0, 1.0
    use_np = _np is not None
    use_pil = (not use_np) and (_PILImage is not None and _PILImageChops is not None and _PILImageStat is not None)
    luma_full_a = _rgb_to_luma_np(rgb_b, w_b, h_b) if use_np else None
    luma_full_b = _rgb_to_luma_np(rgb_c, w_c, h_c) if use_np else None
    gray_full_a = _rgb_to_luma_pil(rgb_b, w_b, h_b) if use_pil else None
    gray_full_b = _rgb_to_luma_pil(rgb_c, w_c, h_c) if use_pil else None

    for _tile_id, tx, ty, tw, th in tiles:
        if use_np:
            mad, ssim_proxy, ncc = _compute_tile_metrics_np(luma_full_a, luma_full_b, tx, ty, tw, th)
        elif use_pil:
            mad, ssim_proxy, ncc = _compute_tile_metrics_pil(gray_full_a, gray_full_b, tx, ty, tw, th)
        else:
            mad, ssim_proxy, ncc = _compute_tile_metrics(
                _extract_tile_luma(rgb_b, w_b, tx, ty, tw, th),
                _extract_tile_luma(rgb_c, w_c, tx, ty, tw, th),
            )
        mad_sum += mad
        min_ssim = min(min_ssim, ssim_proxy)
        min_ncc = min(min_ncc, ncc)
        if mad > tile_diff_threshold or ssim_proxy < ssim_min_threshold:
            mutated_tiles_count += 1

    mean_abs_diff = (mad_sum / tiles_total) if tiles_total > 0 else 0.0
    reason = "blank_frame_collapse" if blank_frame_collapse else "frame_changed"
    return _finish(
        short_circuited=False,
        reason=reason,
        tiles_total=tiles_total,
        tiles_pruned=tiles_total - mutated_tiles_count,
        mutated=mutated_tiles_count,
        mean_abs_diff=mean_abs_diff,
        min_ssim=min_ssim,
        min_ncc=min_ncc,
        detail_extra={"mutated_tiles_count": mutated_tiles_count},
    )
