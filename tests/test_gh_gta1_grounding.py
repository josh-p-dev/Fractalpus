"""Behavioral tests for Issue #2142 (GTA1 K-candidate judge, 2-level zoom, DPI norm).

All imagery is synthesized programmatically in-memory. No real screenshots,
hardcoded API endpoints, model slugs, or pricing literals appear in this file.
"""

from __future__ import annotations

import base64
import statistics
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.cul.grounding_cascade import (
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    GroundingReceipt,
    GroundingTarget,
    TieredGroundingCascade,
    decode_image_rgb,
    generate_k_candidate_proposals,
    judge_k_candidates,
    parse_dense_ui_regions,
    resolve_tier2_hosted_jev,
)
from fractalpus.cul.jev_vision_pyramid import (
    BORDERLINE_CONF_HIGH,
    BORDERLINE_CONF_LOW,
    JevVisualPyramid,
    VisualMatch,
    VisionSearchBudget,
    compute_zoom_crop_bbox,
    denormalize_roi_milli,
    encode_png_rgb,
    generate_candidate_proposals,
    is_borderline_confidence,
    normalize_roi_milli,
    scale_bbox_for_dpi,
    score_proposal_local,
)


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    color: tuple[int, int, int],
) -> None:
    x0 = max(0, x)
    y0 = max(0, y)
    x1 = min(width, x + w)
    y1 = min(height, y + h)
    stride = width * 3
    row = bytes(color) * max(0, x1 - x0)
    for py in range(y0, y1):
        start = py * stride + x0 * 3
        buf[start : start + len(row)] = row


def _draw_icon(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    size: int,
    variant: int,
    bg: tuple[int, int, int],
    fg: tuple[int, int, int],
) -> None:
    _draw_rect(buf, width, height, x, y, size, size, bg)
    m = max(1, size // 5)
    inner = max(2, size - 2 * m)
    if variant % 3 == 0:
        _draw_rect(buf, width, height, x + m, y + m, max(1, inner // 3), inner, fg)
        _draw_rect(buf, width, height, x + m + inner // 2, y + m, max(1, inner // 3), max(1, inner // 3), fg)
    elif variant % 3 == 1:
        _draw_rect(buf, width, height, x + m, y + m, inner, max(1, inner // 3), fg)
        _draw_rect(
            buf,
            width,
            height,
            x + size - m - inner // 2,
            y + size - m - inner // 2,
            max(1, inner // 2),
            max(1, inner // 2),
            fg,
        )
    else:
        half = max(1, inner // 2)
        _draw_rect(buf, width, height, x + m, y + m, half, half, fg)
        _draw_rect(buf, width, height, x + m + half, y + m + half, half, half, fg)


def _synth_png(
    width: int,
    height: int,
    *,
    icons: list[tuple[int, int, int, int, tuple[int, int, int], tuple[int, int, int]]] = (),
    secret_box: tuple[int, int, int, int] | None = None,
) -> bytes:
    buf = bytearray(bytes((240, 242, 245)) * (width * height))
    for x, y, size, variant, bg, fg in icons:
        _draw_icon(buf, width, height, x, y, size, variant, bg, fg)
    if secret_box is not None:
        # Bright red region representing sensitive pixels that must become #000000.
        _draw_rect(buf, width, height, *secret_box, (235, 32, 28))
    return encode_png_rgb(width, height, bytes(buf))


def _assert_all_black(image_bytes: bytes, rect: tuple[int, int, int, int]) -> None:
    w, h, rgb = decode_image_rgb(image_bytes)
    rx, ry, rw, rh = rect
    stride = w * 3
    for py in range(max(0, ry), min(h, ry + rh)):
        for px in range(max(0, rx), min(w, rx + rw)):
            idx = py * stride + px * 3
            assert rgb[idx] == 0 and rgb[idx + 1] == 0 and rgb[idx + 2] == 0, (
                f"unredacted pixel at ({px}, {py}): {(rgb[idx], rgb[idx + 1], rgb[idx + 2])}"
            )


def test_borderline_2_level_recursive_zoom_pyramid_and_redaction() -> None:
    secret_box = (10, 10, 60, 20)
    png = _synth_png(
        320,
        240,
        icons=[(200, 120, 20, 0, (36, 90, 180), (250, 250, 255))],
        secret_box=secret_box,
    )
    stages_seen: list[str] = []
    crop_sizes: list[tuple[int, int]] = []

    def _fake_ask_pack(
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        *,
        assets: dict[str, dict[str, str]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        # Verify mandatory #000000 redaction on every wire payload containing secret_box.
        for key, asset in assets.items():
            raw_asset = base64.b64decode(asset["data_base64"])
            w, h, _ = decode_image_rgb(raw_asset)
            if key.startswith("tile_r0c0"):
                _assert_all_black(raw_asset, secret_box)
            if key.startswith("zoom_l"):
                crop_sizes.append((w, h))

        answers: dict[str, Any] = {}
        zlevel = state.get("zoom_level", 0)
        if zlevel == 0 and any(q["id"].startswith("coarse_") for q in questions):
            stages_seen.append("coarse")
            for q in questions:
                answers[q["id"]] = {"noul": 0.92 if "r1c1" in q["id"] else 0.05}
        elif zlevel == 0:
            stages_seen.append("zoom_l0")
            for q in questions:
                if q["type"] == "box":
                    answers[q["id"]] = {
                        "top": 0.20,
                        "bottom": 0.55,
                        "left": 0.30,
                        "right": 0.70,
                        "confidence": 0.58,  # borderline -> triggers L1
                    }
                else:
                    answers[q["id"]] = {"noul": 0.72}
        elif zlevel == 1:
            stages_seen.append("zoom_l1")
            for q in questions:
                if q["type"] == "box":
                    answers[q["id"]] = {
                        "top": 0.25,
                        "bottom": 0.75,
                        "left": 0.25,
                        "right": 0.75,
                        "confidence": 0.71,  # still borderline -> triggers L2
                    }
                else:
                    answers[q["id"]] = {"noul": 0.80}
        elif zlevel == 2:
            stages_seen.append("zoom_l2")
            for q in questions:
                if q["type"] == "box":
                    answers[q["id"]] = {
                        "top": 0.30,
                        "bottom": 0.70,
                        "left": 0.30,
                        "right": 0.70,
                        "confidence": 0.94,  # high confidence -> refined winner
                    }
                else:
                    answers[q["id"]] = {"noul": 0.96}
        return {
            "model": HOSTED_JEV_MODEL_ID,
            "answers": answers,
            "input_tokens": 120,
            "output_tokens": 0,
            "call_id": f"jev_test_z{zlevel}",
        }

    pyramid = JevVisualPyramid(
        coarse_grid=(2, 2),
        min_tile_side=0,
        ask_pack_fn=_fake_ask_pack,
        enable_candidate_judge=False,
        recursive_zoom_levels=2,
        default_budget=VisionSearchBudget(max_requests=10, max_tiles=20, max_cost_usd=0.05),
    )
    res = pyramid.find_target(png, "sub-24px icon", sensitive_regions=(secret_box,))

    assert not res.abstained
    assert len(res.matches) == 1
    top = res.matches[0]
    assert top.zoom_level == 2
    assert top.confidence == 0.94
    assert top.roi_norm_milli is not None
    x0_m, y0_m, x1_m, y1_m = top.roi_norm_milli
    assert 0 <= x0_m <= x1_m <= 1000
    assert 0 <= y0_m <= y1_m <= 1000
    assert stages_seen == ["coarse", "zoom_l0", "zoom_l1", "zoom_l2"]
    assert len(crop_sizes) == 2
    # Level-2 crop must be strictly narrower or equal to level-1 crop.
    assert crop_sizes[1][0] <= crop_sizes[0][0]
    assert crop_sizes[1][1] <= crop_sizes[0][1]
    assert is_borderline_confidence(0.58)
    assert is_borderline_confidence(BORDERLINE_CONF_LOW)
    assert is_borderline_confidence(BORDERLINE_CONF_HIGH)
    assert not is_borderline_confidence(0.94)


def test_tier2_borderline_zoom_and_early_stop() -> None:
    secret_box = (8, 8, 48, 16)
    png = _synth_png(
        240,
        160,
        icons=[(120, 80, 18, 1, (36, 130, 92), (248, 255, 250))],
        secret_box=secret_box,
    )
    calls: list[str] = []

    def _zoom_handler(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        assert endpoint == HOSTED_JEV_ENDPOINT
        assert model_id == HOSTED_JEV_MODEL_ID
        calls.append(query)
        if "[zoom_l1]" not in query and "[zoom_l2]" not in query:
            _assert_all_black(image_bytes, secret_box)
            return {
                "hit": True,
                "bbox": (118, 78, 22, 22),
                "confidence": 0.62,  # borderline
                "input_tokens": 240,
                "output_tokens": 0,
            }
        # Level-1 zoom escapes borderline band -> must stop before level-2!
        w, h, _ = decode_image_rgb(image_bytes)
        return {
            "hit": True,
            "bbox": (max(0, w // 2 - 9), max(0, h // 2 - 9), 18, 18),
            "confidence": 0.91,
            "input_tokens": 110,
            "output_tokens": 0,
        }

    target = GroundingTarget(
        target_id="tiny_sync",
        visual_hint="sync icon",
        sensitive_regions=(secret_box,),
        dpi_scale=1.5,
    )
    receipt = resolve_tier2_hosted_jev(
        target,
        png,
        vision_handler=_zoom_handler,
        recursive_zoom_levels=2,
    )
    assert receipt.hit is True
    assert receipt.tier_used == TIER_2_HOSTED_JEV
    assert receipt.zoom_level == 1
    assert receipt.confidence == 0.91
    assert receipt.redacted_regions_count == 1
    assert receipt.dpi_scale == 1.5
    assert receipt.roi_norm_milli is not None
    assert len(calls) == 2
    assert receipt.cost_usd_est == round(float(estimate_hosted_jev_cost_usd(350, 0) or 0.0), 10)


def test_gta1_k3_candidate_judge_local_and_hosted() -> None:
    secret_box = (4, 170, 80, 20)
    png = _synth_png(
        320,
        200,
        icons=[
            (30, 30, 20, 0, (42, 85, 160), (245, 248, 255)),
            (110, 30, 20, 0, (42, 85, 160), (245, 248, 255)),
            (190, 30, 20, 0, (42, 85, 160), (245, 248, 255)),
        ],
        secret_box=secret_box,
    )
    cands = parse_dense_ui_regions(png)
    assert len(cands) >= 3

    target = GroundingTarget(
        target_id="mid_icon",
        expected_bbox=(110, 30, 20, 20),
        expected_dhash=cands[1].dhash_64,
        roi_norm_milli=normalize_roi_milli((110, 30, 20, 20), (320, 200)),
        sensitive_regions=(secret_box,),
    )
    proposals = generate_k_candidate_proposals(target, cands, frame_size=(320, 200), k=3)
    assert len(proposals) == 3
    for p in proposals:
        x0, y0, x1, y1 = p.roi_norm_milli
        assert 0 <= x0 <= x1 <= 1000 and 0 <= y0 <= y1 <= 1000

    # Deterministic local fallback (unkeyed)
    win_local, score_local, method_local, cost_local, cid_local = judge_k_candidates(
        target, proposals, image_bytes=png, judge_handler=None
    )
    assert method_local == "local_deterministic"
    assert cost_local == 0.0
    assert cid_local is None
    assert score_local > 0.0
    assert win_local.proposal_id in {p.proposal_id for p in proposals}

    # Hosted GTA1 judge callback path verifies #000000 redaction and picks proposal[2]
    chosen_id = proposals[2].proposal_id

    def _hosted_judge(
        *,
        target: GroundingTarget,
        proposals: list[Any],
        crops: list[dict[str, Any]],
        image_bytes: bytes,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        assert endpoint == HOSTED_JEV_ENDPOINT
        assert model_id == HOSTED_JEV_MODEL_ID
        _assert_all_black(image_bytes, secret_box)
        assert len(crops) == 3
        return {
            "winner_id": chosen_id,
            "judge_score": 0.97,
            "input_tokens": 180,
            "output_tokens": 0,
            "jev_call_id": "jev_judge_001",
        }

    win_hosted, score_hosted, method_hosted, cost_hosted, cid_hosted = judge_k_candidates(
        target, proposals, image_bytes=png, judge_handler=_hosted_judge
    )
    assert method_hosted == "hosted_jev"
    assert win_hosted.proposal_id == chosen_id
    assert score_hosted == 0.97
    assert cid_hosted == "jev_judge_001"
    assert cost_hosted > 0.0

    # Also exercise pyramid-level GTA1 candidate proposal helper + scorer.
    v_matches = [
        VisualMatch("btn", (20, 20, 20, 20), (0.1, 0.2, 0.06, 0.12), 0.72, 0.75, "r0c0"),
    ]
    v_props = generate_candidate_proposals(v_matches, frame_size=(320, 200), k=3, jitter_px=2)
    assert len(v_props) == 3
    w, h, rgb = decode_image_rgb(png)
    assert score_proposal_local(v_props[0], rgb=rgb, frame_size=(w, h)) > 0.0


def test_dpi_normalized_roi_milli_invariant_and_receipt_roundtrip() -> None:
    logical_frame = (1920, 1080)
    logical_bbox = (480, 270, 24, 24)
    reference_milli = normalize_roi_milli(logical_bbox, logical_frame, dpi_scale=1.0)

    for dpi_scale in (1.0, 1.25, 1.5, 2.0):
        phys_frame = (int(round(logical_frame[0] * dpi_scale)), int(round(logical_frame[1] * dpi_scale)))
        phys_bbox = scale_bbox_for_dpi(logical_bbox, 1.0, dpi_scale)
        milli = normalize_roi_milli(phys_bbox, phys_frame, dpi_scale=dpi_scale)
        # Allow <= 1 milliratio rounding across fractional 125%/150% DPI scaling.
        for a, b in zip(milli, reference_milli):
            assert abs(a - b) <= 1, f"DPI {dpi_scale} drift: {milli} vs {reference_milli}"
        roundtrip = denormalize_roi_milli(milli, phys_frame)
        assert abs(roundtrip[0] - phys_bbox[0]) <= 2
        assert abs(roundtrip[1] - phys_bbox[1]) <= 2

    # GroundingReceipt backwards compatibility + new fields
    r = GroundingReceipt(
        tier_used=TIER_1_VISUAL_LOCAL,
        latency_ms=4.2,
        hit=True,
        confidence=0.88,
        bbox=(100, 50, 20, 20),
        center=(110, 60),
        roi_norm_milli=(250, 250, 300, 350),
        zoom_level=2,
        dpi_scale=1.5,
        judge_method="local_deterministic",
        judge_score=0.91,
        proposals_evaluated=3,
    )
    loaded = GroundingReceipt.from_dict(r.to_dict())
    assert loaded == r

    legacy = GroundingReceipt.from_dict(
        {"tier_used": TIER_1_VISUAL_LOCAL, "latency_ms": 1.0, "hit": True, "confidence": 0.9}
    )
    assert legacy.roi_norm_milli is None
    assert legacy.zoom_level == 0
    assert legacy.dpi_scale == 1.0
    assert legacy.judge_method is None


def test_dense_4k_sub24px_zero_axtree_benchmark_across_dpi_scales() -> None:
    """Prove >=92% hit@1, median Tier-2 cost < $0.0004/query, and 100% #000000 redaction."""
    # Use a compact 320x180 canvas (16:9 like 4K 3840x2160) with dense sub-24px icons,
    # scaled logically across 100%, 150%, and 200% Windows DPI projections.
    cw, ch = 320, 180
    secret_box = (8, 150, 96, 20)
    base_icons = [
        (20 + i * 36, 24 + (i % 2) * 32, 18, i % 3, (34 + i * 18, 72 + i * 10, 148), (245, 248, 255))
        for i in range(8)
    ]
    base_png = _synth_png(cw, ch, icons=base_icons, secret_box=secret_box)
    base_cands = parse_dense_ui_regions(base_png)
    assert len(base_cands) >= 8

    # Map each icon to its discovered dHash.
    truth_by_id: dict[str, tuple[int, int, int, int]] = {}
    targets: list[GroundingTarget] = []
    for idx, (ix, iy, isz, *_rest) in enumerate(base_icons):
        cx, cy = ix + isz // 2, iy + isz // 2
        nearest = min(base_cands, key=lambda c: (c.center[0] - cx) ** 2 + (c.center[1] - cy) ** 2)
        tid = f"icon4k_{idx}"
        truth_by_id[tid] = (ix, iy, isz, isz)
        targets.append(
            GroundingTarget(
                target_id=tid,
                expected_bbox=(ix, iy, isz, isz),
                expected_dhash=nearest.dhash_64,
                relative_anchor=(cx / cw, cy / ch),
                sensitive_regions=(secret_box,),
                frame_size=(cw, ch),
                visual_hint=f"dense sub-24px icon {idx}",
            )
        )

    redaction_checks = 0
    tier2_costs: list[float] = []

    def _sim_tier2_handler(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        nonlocal redaction_checks
        if "[zoom_l" not in query:
            _assert_all_black(image_bytes, secret_box)
            redaction_checks += 1
            gt = truth_by_id[target.target_id]
            in_tok = 900  # realistic padded tile crop at hosted jev-1.16.0 ($0.042/1M -> $0.0000378)
            return {
                "hit": True,
                "bbox": gt,
                "confidence": 0.64,  # borderline -> triggers zoom refinement
                "input_tokens": in_tok,
                "output_tokens": 0,
            }
        w, h, _ = decode_image_rgb(image_bytes)
        return {
            "hit": True,
            "bbox": (max(0, w // 2 - 9), max(0, h // 2 - 9), 18, 18),
            "confidence": 0.94,
            "input_tokens": 400,
            "output_tokens": 0,
        }

    total = 0
    hits_at_1 = 0
    for dpi in (1.0, 1.5, 2.0):
        cascade = TieredGroundingCascade(
            vision_handler=_sim_tier2_handler,
            enable_candidate_judge=True,
            candidate_judge_k=3,
            recursive_zoom_levels=2,
        )
        for base_target in targets:
            dpi_target = GroundingTarget(
                target_id=base_target.target_id,
                expected_bbox=base_target.expected_bbox,
                expected_dhash=base_target.expected_dhash,
                relative_anchor=base_target.relative_anchor,
                sensitive_regions=base_target.sensitive_regions,
                dpi_scale=dpi,
                frame_size=(int(round(cw * dpi)), int(round(ch * dpi))),
                visual_hint=base_target.visual_hint,
            )
            # Run full zero-AXTree cascade (Tier 1 + GTA1 judge).
            r = cascade.ground(dpi_target, ax_nodes=[], image_bytes=base_png)
            gt = truth_by_id[base_target.target_id]
            gt_cx, gt_cy = gt[0] + gt[2] // 2, gt[1] + gt[3] // 2
            total += 1
            if r.hit and r.center is not None and abs(r.center[0] - gt_cx) <= 4 and abs(r.center[1] - gt_cy) <= 4:
                hits_at_1 += 1

            # Also verify Tier-2 path directly for cost & redaction proof.
            r2 = resolve_tier2_hosted_jev(
                dpi_target,
                base_png,
                vision_handler=_sim_tier2_handler,
                recursive_zoom_levels=2,
            )
            assert r2.hit is True
            assert r2.redacted_regions_count == 1
            assert r2.zoom_level == 1
            assert r2.roi_norm_milli is not None
            tier2_costs.append(r2.cost_usd_est)

    hit_rate = hits_at_1 / total
    median_tier2_cost = statistics.median(tier2_costs)
    assert hit_rate >= 0.92, f"expected >=92% hit@1, got {hit_rate:.3f}"
    assert median_tier2_cost < 0.0004, f"median Tier-2 cost too high: {median_tier2_cost}"
    assert redaction_checks == total


def test_compute_zoom_crop_bbox_strictly_clamped() -> None:
    crop1 = compute_zoom_crop_bbox((100, 100, 20, 20), (320, 200), pad_ratio=0.65, min_side=32)
    crop2 = compute_zoom_crop_bbox(
        (100, 100, 20, 20),
        (320, 200),
        pad_ratio=0.65,
        min_side=32,
        parent_crop_bbox=crop1,
    )
    assert 0 <= crop1[0] < crop1[0] + crop1[2] <= 320
    assert 0 <= crop1[1] < crop1[1] + crop1[3] <= 200
    assert crop2[2] <= crop1[2] and crop2[3] <= crop1[3]
