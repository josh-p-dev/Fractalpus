"""Markdown formatter and tiered pixel gate runner helpers for VisualPrGate."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import datetime, timezone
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

from fractalpus.ghost_hands.grounding_cascade import EXECUTION_KIND_LOCAL
from fractalpus.ghost_hands.jev_vision_pyramid import (
    JevVisualPyramid,
    VisionSearchBudget,
    encode_png_rgb,
    generate_overlapping_tiles,
)
from fractalpus.ghost_hands.visual_cells.effects import _verify_zero_stealth_consent
from fractalpus.ghost_hands.visual_cells.image_decode import (
    _is_uniform_rgb,
    _rgb_buffers_equal,
    _rgb_to_rgba_bytes,
)
from fractalpus.ghost_hands.visual_cells.models import (
    _PNG_MAGIC,
    TileDiffResult,
    VisualPrGateConfig,
    VisualPrReceipt,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics import (
    _compute_tile_dhash_hamming,
    _compute_tile_metrics,
    _estimate_roi_shift,
    _extract_tile_luma,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics_np import (
    _compute_tile_metrics_np,
    _estimate_roi_shift_np,
    _rgb_to_luma_np,
)
from fractalpus.ghost_hands.visual_cells.tile_metrics_pil import (
    _compute_tile_metrics_pil,
    _estimate_roi_shift_pil,
    _rgb_to_luma_pil,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    HOSTED_JEV_VISION_EXECUTION_KIND,
)


def format_pr_markdown(receipt: VisualPrReceipt) -> str:
    """Render a GitHub PR comment Markdown summary table from a receipt."""
    lines = [
        f"### Ghost Hands v2 Visual PR Gate — `{receipt.verdict}` ({receipt.mode})",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| Verdict | **{receipt.verdict}** |",
        f"| Baseline SHA-256 | `{receipt.baseline_sha256[:16]}...` |",
        f"| Candidate SHA-256 | `{receipt.candidate_sha256[:16]}...` |",
        f"| Tiles (Total / Pruned) | `{receipt.tiles_total}` / `{receipt.tiles_pruned}` ({receipt.prune_ratio:.1%}) |",
        f"| Mutated Tiles | `{len(receipt.mutated_tiles)}` |",
        f"| Tier 0 Passed | `{receipt.tier0_passed}` |",
        f"| Tier 1 Confidence | `{receipt.tier1_confidence:.3f}` |",
        f"| Tier 3 Escalated | `{receipt.tier3_escalated}` (`${receipt.tier3_cost_usd:.4f}`) |",
        f"| Execution Kind | `{receipt.execution_kind}` |",
        f"| Total Cost | `${receipt.total_cost_usd:.4f}` |",
        f"| Kill-Switch Clear | `{receipt.kill_switch_clear}` |",
        f"| Zero-Stealth Verified | `{receipt.zero_stealth_verified}` |",
    ]
    return "\n".join(lines)


def run_tiered_pixel_gate(
    config: VisualPrGateConfig,
    *,
    w_base: int,
    h_base: int,
    rgb_base: Any,
    raw_base: bytes,
    w_cand: int,
    h_cand: int,
    rgb_cand: Any,
    raw_cand: bytes,
    mode: str,
    target_label: str,
    tier0_passed: bool,
    tier0_findings: list[str],
    dxgi_probe: dict[str, Any] | None = None,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> VisualPrReceipt:
    base_sha = hashlib.sha256(raw_base).hexdigest()
    cand_sha = hashlib.sha256(raw_cand).hexdigest()
    ts = datetime.now(timezone.utc).isoformat()
    zero_stealth = _verify_zero_stealth_consent()

    if not _rgb_buffers_equal(rgb_cand, rgb_base) and _is_uniform_rgb(rgb_cand):
        tier0_passed = False
        tier0_findings = list(tier0_findings) + ["blank_frame_collapse:candidate_uniform_frame"]

    if (w_base, h_base) != (w_cand, h_cand):
        findings = list(tier0_findings) + [
            f"dimension_mismatch:{w_base}x{h_base}_vs_{w_cand}x{h_cand}"
        ]
        receipt = VisualPrReceipt(
            verdict="FAIL",
            mode=mode,
            baseline_sha256=base_sha,
            candidate_sha256=cand_sha,
            tier0_passed=False,
            tier0_findings=findings,
            tier1_confidence=0.0,
            kill_switch_clear=True,
            zero_stealth_verified=zero_stealth,
            dxgi_probe=dxgi_probe,
            timestamp_utc=ts,
        )
        receipt.markdown_table = format_pr_markdown(receipt)
        return receipt

    # Tier 1: Coarse overlapping tile sweep ($0.00)
    tiles = generate_overlapping_tiles(
        w_base,
        h_base,
        grid=config.tile_grid,
        overlap_ratio=config.overlap_ratio,
    )
    mutated_tiles: list[TileDiffResult] = []
    tier2_shifts: dict[str, tuple[int, int]] = {}
    dhash_pruned_tiles = 0

    # Optional Rust daemon perception_batch_diff fast-path probe (fail-open to local Python/NumPy dHash).
    daemon_client = config.daemon_client
    if daemon_client is not None and hasattr(daemon_client, "perception_batch_diff"):
        try:
            rgba_cand = _rgb_to_rgba_bytes(rgb_cand, w_cand, h_cand)
            daemon_client.perception_batch_diff(
                surface_id=0,
                width=w_cand,
                height=h_cand,
                pixels_rgba=rgba_cand,
                tile_size=max(16, min(w_cand, h_cand) // 4) if min(w_cand, h_cand) >= 64 else max(1, min(w_cand, h_cand)),
                max_hamming=int(config.dhash_max_hamming),
            )
        except Exception:
            pass

    if base_sha == cand_sha and _rgb_buffers_equal(rgb_base, rgb_cand):
        # Tier 1 exact SHA-256 fast path: skip per-pixel tile math entirely
        tiles_total = len(tiles)
        tiles_pruned = tiles_total
        dhash_pruned_tiles = tiles_total
        prune_ratio = 1.0
    else:
        tile_results: list[TileDiffResult] = []
        use_np = _np is not None
        use_pil = (not use_np) and (
            _PILImage is not None
            and _PILImageChops is not None
            and _PILImageStat is not None
        )
        luma_full_a: Any = None
        luma_full_b: Any = None
        gray_full_a: Any = None
        gray_full_b: Any = None

        if use_np:
            luma_full_a = _rgb_to_luma_np(rgb_base, w_base, h_base)
            luma_full_b = _rgb_to_luma_np(rgb_cand, w_cand, h_cand)
        elif use_pil:
            gray_full_a = _rgb_to_luma_pil(rgb_base, w_base, h_base)
            gray_full_b = _rgb_to_luma_pil(rgb_cand, w_cand, h_cand)

        for tile_id, tx, ty, tw, th in tiles:
            luma_a_flat: list[float] | None = None
            luma_b_flat: list[float] | None = None
            if use_np:
                mad, ssim_proxy, ncc = _compute_tile_metrics_np(
                    luma_full_a, luma_full_b, tx, ty, tw, th
                )
            elif use_pil:
                mad, ssim_proxy, ncc = _compute_tile_metrics_pil(
                    gray_full_a, gray_full_b, tx, ty, tw, th
                )
            else:
                luma_a_flat = _extract_tile_luma(rgb_base, w_base, tx, ty, tw, th)
                luma_b_flat = _extract_tile_luma(rgb_cand, w_cand, tx, ty, tw, th)
                mad, ssim_proxy, ncc = _compute_tile_metrics(luma_a_flat, luma_b_flat)

            if mad == 0.0:
                tile_dhash_hamming = 0
            else:
                tile_dhash_hamming = _compute_tile_dhash_hamming(
                    use_np=use_np,
                    use_pil=use_pil,
                    luma_full_a=luma_full_a,
                    luma_full_b=luma_full_b,
                    gray_full_a=gray_full_a,
                    gray_full_b=gray_full_b,
                    luma_a_flat=luma_a_flat,
                    luma_b_flat=luma_b_flat,
                    tx=tx,
                    ty=ty,
                    tw=tw,
                    th=th,
                )

            is_mutated = (
                mad > config.tile_diff_threshold
                or ssim_proxy < config.ssim_min_threshold
            )
            if not is_mutated and tile_dhash_hamming <= config.dhash_max_hamming:
                dhash_pruned_tiles += 1

            shift_px = (0, 0)
            if is_mutated:
                # Tier 2: Fine ROI shift localization on mutated tile only ($0.00)
                if use_np:
                    shift_px = _estimate_roi_shift_np(
                        luma_full_a,
                        luma_full_b,
                        tx,
                        ty,
                        tw,
                        th,
                        config.roi_shift_tolerance_px,
                    )
                elif use_pil:
                    shift_px = _estimate_roi_shift_pil(
                        gray_full_a,
                        gray_full_b,
                        tx,
                        ty,
                        tw,
                        th,
                        config.roi_shift_tolerance_px,
                    )
                else:
                    shift_px = _estimate_roi_shift(
                        rgb_base,
                        rgb_cand,
                        w_base,
                        h_base,
                        tx,
                        ty,
                        tw,
                        th,
                        config.roi_shift_tolerance_px,
                    )
                tier2_shifts[tile_id] = shift_px

            td = TileDiffResult(
                tile_id=tile_id,
                bbox_px=(tx, ty, tw, th),
                mean_abs_diff=round(mad, 6),
                ssim_proxy=round(ssim_proxy, 6),
                ncc_score=round(ncc, 6),
                mutated=is_mutated,
                shift_px=shift_px,
                dhash_hamming=tile_dhash_hamming,
            )
            tile_results.append(td)
            if is_mutated:
                mutated_tiles.append(td)

        tiles_total = len(tile_results)
        tiles_pruned = tiles_total - len(mutated_tiles)
        prune_ratio = (tiles_pruned / tiles_total) if tiles_total > 0 else 1.0

    # Tier 1 confidence: 1.0 when all tiles match, lower when ambiguous
    if not mutated_tiles:
        tier1_confidence = 1.0
    else:
        avg_ssim = sum(t.ssim_proxy for t in mutated_tiles) / len(mutated_tiles)
        tier1_confidence = max(0.0, min(1.0, avg_ssim))

    # Tier 3: Budget-gated VLM escalation ONLY when ambiguous & allowed
    tier3_escalated = False
    tier3_cost_usd = 0.0
    if (
        mutated_tiles
        and tier1_confidence < config.confidence_threshold
        and config.allow_tier3_vlm
        and config.paid_budget_usd > 0.0
        and ask_pack_fn is not None
    ):
        budget = VisionSearchBudget(max_cost_usd=config.paid_budget_usd)
        pyramid = JevVisualPyramid(ask_pack_fn=ask_pack_fn, default_budget=budget)
        cand_bytes = (
            rgb_cand.tobytes()
            if (_np is not None and isinstance(rgb_cand, _np.ndarray))
            else rgb_cand
        )
        cand_png = (
            raw_cand
            if raw_cand.startswith(_PNG_MAGIC)
            else encode_png_rgb(w_cand, h_cand, cand_bytes)
        )
        if hasattr(pyramid, "escalate_changed_rois"):
            esc_res = pyramid.escalate_changed_rois(
                cand_png,
                mutated_tiles,
                rubric=f"visual regression in {target_label}",
                paid_budget_usd=config.paid_budget_usd,
                allow_tier3_vlm=config.allow_tier3_vlm,
                confidence_threshold=config.confidence_threshold,
                local_confidence=tier1_confidence,
            )
            if isinstance(esc_res, dict):
                tier3_cost_usd = float(esc_res.get("cost_usd", 0.0))
                tier3_escalated = bool(esc_res.get("escalated", False))
                for f in esc_res.get("findings", []):
                    tier0_findings.append(f"tier3:{f.get('label') or f.get('query', 'defect')}")
                if esc_res.get("findings"):
                    tier0_passed = False
            else:
                tier3_cost_usd = float(getattr(esc_res, "estimated_cost_usd", 0.0))
                tier3_escalated = True
        else:
            esc_res = pyramid.find_target(
                cand_png,
                query=f"visual regression in {target_label}",
            )
            tier3_cost_usd = float(getattr(esc_res, "cost_usd_est", None) or getattr(esc_res, "estimated_cost_usd", 0.0) or 0.0)
            tier3_escalated = True

    # Verdict
    if not tier0_passed:
        verdict = "FAIL"
    elif not mutated_tiles:
        verdict = "PASS"
    elif all(
        abs(s[0]) <= config.roi_shift_tolerance_px
        and abs(s[1]) <= config.roi_shift_tolerance_px
        for s in tier2_shifts.values()
    ) and tier1_confidence >= config.confidence_threshold:
        verdict = "WARN"
    else:
        verdict = "FAIL"

    execution_kind = (
        HOSTED_JEV_VISION_EXECUTION_KIND if tier3_escalated else EXECUTION_KIND_LOCAL
    )
    if not tier3_escalated:
        tier3_cost_usd = 0.0

    receipt = VisualPrReceipt(
        verdict=verdict,
        mode=mode,
        baseline_sha256=base_sha,
        candidate_sha256=cand_sha,
        tiles_total=tiles_total,
        tiles_pruned=tiles_pruned,
        prune_ratio=round(prune_ratio, 6),
        mutated_tiles=mutated_tiles,
        tier0_passed=tier0_passed,
        tier0_findings=tier0_findings,
        tier1_confidence=round(tier1_confidence, 6),
        tier2_roi_shifts=tier2_shifts,
        tier3_escalated=tier3_escalated,
        tier3_cost_usd=round(tier3_cost_usd, 6),
        total_cost_usd=round(tier3_cost_usd, 6),
        kill_switch_clear=True,
        zero_stealth_verified=zero_stealth,
        dxgi_probe=dxgi_probe,
        timestamp_utc=ts,
        execution_kind=execution_kind,
        dhash_pruned_tiles=dhash_pruned_tiles,
    )
    receipt.markdown_table = format_pr_markdown(receipt)
    return receipt
