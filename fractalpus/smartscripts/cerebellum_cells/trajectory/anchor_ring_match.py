"""Multi-scale visual-anchor ring candidate matching and $0 local drift healing."""

from __future__ import annotations

import copy
import math
import time
import uuid
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    _canonical_json,
    _sha256_hex,
    _utc_now_iso,
)

from .anchors import DesktopAnchor, TrajectoryStep
from .constants import (
    DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
    DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
    DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
    DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
)
from .dhash import (
    _MASK_64,
    _bbox_to_roi_norm_milli,
    _compute_sibling_offset_entry,
    _decode_frame_to_rgb,
    _dhash_64_coarse_match_fast,
    _dhash_64_hex_from_rgb,
    _dhash_64_int_from_rgb_fast,
    _expand_outer_ring_bbox,
    _roi_norm_milli_to_bbox,
    compute_dhash_hamming,
)
from .validation import _apply_anchor_patch

if TYPE_CHECKING:
    from .drift_models import DriftResolution, DriftSignal, HealProvenanceReceipt
    from .playbook import CompiledPlaybook

__all__ = [
    "_roi_iou",
    "_score_sibling_consistency",
    "match_anchor_ring_candidates",
    "resolve_local_anchor_ring_drift",
]


def _roi_iou(a: Sequence[int], b: Sequence[int]) -> float:
    ax, ay, aw, ah = float(a[0]), float(a[1]), float(a[2]), float(a[3])
    bx, by, bw, bh = float(b[0]), float(b[1]), float(b[2]), float(b[3])
    ix0 = max(ax, bx)
    iy0 = max(ay, by)
    ix1 = min(ax + aw, bx + bw)
    iy1 = min(ay + ah, by + bh)
    iw = ix1 - ix0
    ih = iy1 - iy0
    if iw <= 0.0 or ih <= 0.0:
        return 0.0
    inter = iw * ih
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0.0 else 0.0


def _score_sibling_consistency(
    expected_offsets: Sequence[Mapping[str, Any]],
    observed_offsets: Sequence[Mapping[str, Any]],
    tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
) -> float:
    if not expected_offsets:
        return 1.0
    if not observed_offsets:
        return 0.0
    matched = 0.0
    tol = max(1.0, float(tolerance_milli))
    for exp in expected_offsets:
        ex = float(exp.get("dx_milli", 0))
        ey = float(exp.get("dy_milli", 0))
        exp_role = str(exp.get("role") or "").strip().lower()
        exp_hash = str(exp.get("dhash") or "").strip().lower()
        best_match = 0.0
        for obs in observed_offsets:
            ox = float(obs.get("dx_milli", 0))
            oy = float(obs.get("dy_milli", 0))
            dist = math.hypot(ox - ex, oy - ey)
            if dist > tol:
                continue
            obs_role = str(obs.get("role") or "").strip().lower()
            if exp_role and obs_role and exp_role != obs_role:
                continue
            pos_score = max(0.0, 1.0 - (dist / tol) * 0.4)
            obs_hash = str(obs.get("dhash") or "").strip().lower()
            if exp_hash and obs_hash:
                h_dist = compute_dhash_hamming(exp_hash, obs_hash)
                if h_dist > 20:
                    continue
                hash_sim = 1.0 - (h_dist / 64.0)
                score = 0.55 * pos_score + 0.45 * hash_sim
            else:
                score = pos_score
            if score > best_match:
                best_match = score
        matched += best_match
    return matched / len(expected_offsets)


def match_anchor_ring_candidates(
    anchor: DesktopAnchor,
    *,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    observed_siblings: Sequence[Mapping[str, Any]] | None = None,
    min_confidence: float = DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
    inner_max_hamming: int = DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
    outer_max_hamming: int = DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
    sibling_tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    ambiguity_margin: float = 0.04,
    outer_scale: float = 2.0,
) -> dict[str, Any]:
    """Match a ``DesktopAnchor`` multi-scale ring locally at $0 token cost.

    Supports both fast candidate-region lists and pure-stdlib multi-scale
    coarse-to-fine sliding-window search over RGB/PNG frames. Strictly rejects
    wrong/distractor targets and ambiguous duplicate hits.
    """
    t0 = time.perf_counter()
    target_inner = (anchor.inner_ring_dhash or anchor.pixel_hash_anchor or "").strip().lower()
    target_outer = (anchor.outer_ring_dhash or "").strip().lower()

    if not target_inner:
        return {
            "hit": False,
            "confidence": 0.0,
            "reason": "missing_inner_ring_dhash",
            "candidate_count": 0,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    decoded = _decode_frame_to_rgb(frame_rgb=frame_rgb, image_bytes=image_bytes)
    width, height = (decoded[0], decoded[1]) if decoded is not None else (0, 0)
    rgb = decoded[2] if decoded is not None else b""

    eval_candidates: list[dict[str, Any]] = []

    if candidates:
        for cand in candidates:
            if not isinstance(cand, Mapping):
                continue
            cand_roi_raw = cand.get("roi_norm_milli")
            cand_bbox_raw = cand.get("bbox")
            if isinstance(cand_bbox_raw, (list, tuple)) and len(cand_bbox_raw) == 4:
                c_bbox: tuple[int, int, int, int] | None = (
                    int(cand_bbox_raw[0]),
                    int(cand_bbox_raw[1]),
                    int(cand_bbox_raw[2]),
                    int(cand_bbox_raw[3]),
                )
                if width > 0 and height > 0:
                    c_roi = _bbox_to_roi_norm_milli(c_bbox, width, height)
                elif isinstance(cand_roi_raw, (list, tuple)) and len(cand_roi_raw) == 4:
                    c_roi = (int(cand_roi_raw[0]), int(cand_roi_raw[1]), int(cand_roi_raw[2]), int(cand_roi_raw[3]))
                else:
                    c_roi = (0, 0, 0, 0)
            elif isinstance(cand_roi_raw, (list, tuple)) and len(cand_roi_raw) == 4:
                c_roi = (int(cand_roi_raw[0]), int(cand_roi_raw[1]), int(cand_roi_raw[2]), int(cand_roi_raw[3]))
                c_bbox = _roi_norm_milli_to_bbox(c_roi, width, height) if (width > 0 and height > 0) else None
            else:
                continue

            c_inner = str(
                cand.get("inner_ring_dhash")
                or cand.get("dhash")
                or cand.get("pixel_hash")
                or ""
            ).strip().lower()
            c_outer = str(cand.get("outer_ring_dhash") or "").strip().lower()
            if not c_inner and decoded is not None and c_bbox is not None:
                c_inner = _dhash_64_hex_from_rgb(width, height, rgb, c_bbox, fast_point_sample=True)
            if not c_outer and target_outer and decoded is not None and c_bbox is not None:
                o_bbox = _expand_outer_ring_bbox(c_bbox, width, height, outer_scale=outer_scale)
                c_outer = _dhash_64_hex_from_rgb(width, height, rgb, o_bbox, fast_point_sample=True)

            cand_sib_offsets = cand.get("sibling_offsets")
            if not isinstance(cand_sib_offsets, (list, tuple)):
                sib_source = cand.get("siblings")
                if not isinstance(sib_source, (list, tuple)):
                    sib_source = observed_siblings
                if isinstance(sib_source, (list, tuple)):
                    computed_sibs: list[dict[str, Any]] = []
                    for sib in sib_source:
                        if not isinstance(sib, Mapping):
                            continue
                        if isinstance(sib.get("roi_norm_milli"), (list, tuple)) and len(sib["roi_norm_milli"]) == 4:
                            sr = sib["roi_norm_milli"]
                        elif isinstance(sib.get("bbox"), (list, tuple)) and len(sib["bbox"]) == 4 and width > 0 and height > 0:
                            sr = _bbox_to_roi_norm_milli(sib["bbox"], width, height)
                        else:
                            continue
                        if _roi_iou(c_roi, sr) > 0.5:
                            continue
                        computed_sibs.append(
                            _compute_sibling_offset_entry(
                                c_roi,
                                sr,
                                role=str(sib.get("role") or ""),
                                label=str(sib.get("label") or sib.get("name") or ""),
                                dhash=str(sib.get("dhash") or sib.get("inner_ring_dhash") or ""),
                            )
                        )
                    cand_sib_offsets = computed_sibs
                else:
                    cand_sib_offsets = []

            eval_candidates.append(
                {
                    "roi_norm_milli": c_roi,
                    "bbox": c_bbox,
                    "inner_ring_dhash": c_inner,
                    "outer_ring_dhash": c_outer,
                    "sibling_offsets": cand_sib_offsets,
                    "label": str(cand.get("label") or cand.get("name") or ""),
                }
            )
    elif decoded is not None and anchor.roi_norm_milli is not None:
        base_bbox = _roi_norm_milli_to_bbox(anchor.roi_norm_milli, width, height)
        bx, by, bw, bh = base_bbox
        cx0 = bx + bw * 0.5
        cy0 = by + bh * 0.5
        search_rx = max(int(round(width * 0.22)), bw * 2)
        search_ry = max(int(round(height * 0.22)), bh * 2)
        step_x = max(8, bw // 3)
        step_y = max(8, bh // 3)
        scales = (0.85, 1.0, 1.15)
        stride = width * 3
        try:
            target_inner_int = int(target_inner, 16)
        except ValueError:
            target_inner_int = -1
        try:
            target_outer_int = int(target_outer, 16) if target_outer else -1
        except ValueError:
            target_outer_int = -1

        coarse_hits: list[tuple[int, tuple[int, int, int, int], int]] = []
        coarse_limit = inner_max_hamming + 4
        if target_inner_int >= 0:
            target_rows = tuple((target_inner_int >> (r * 8)) & 0xFF for r in range(8))
            for sc in scales:
                sw = max(8, min(width, int(round(bw * sc))))
                sh = max(8, min(height, int(round(bh * sc))))
                x_min = max(0, int(round(cx0 - search_rx - sw * 0.5)))
                x_max = min(max(0, width - sw), int(round(cx0 + search_rx - sw * 0.5)))
                y_min = max(0, int(round(cy0 - search_ry - sh * 0.5)))
                y_max = min(max(0, height - sh), int(round(cy0 + search_ry - sh * 0.5)))
                dx_offs = tuple(((2 * c + 1) * sw // 18) * 3 for c in range(9))
                dy_offs = tuple(((2 * r + 1) * sh // 16) * stride for r in range(8))
                for y in range(y_min, y_max + 1, step_y):
                    row_base = y * stride
                    for x in range(x_min, x_max + 1, step_x):
                        d_in, h_int = _dhash_64_coarse_match_fast(
                            rgb,
                            row_base + x * 3,
                            dx_offs,
                            dy_offs,
                            target_rows,
                            coarse_limit,
                        )
                        if d_in <= coarse_limit:
                            coarse_hits.append((d_in, (x, y, sw, sh), h_int))

        coarse_hits.sort(key=lambda item: item[0])
        top_coarse = coarse_hits[:6]

        # Fine local refinement around the top coarse windows using fast point sampling.
        seen_wins: set[tuple[int, int, int, int]] = set()
        fine_step_x = max(3, step_x // 3)
        fine_step_y = max(3, step_y // 3)
        refined: list[tuple[int, int, tuple[int, int, int, int], int, int]] = []
        for _d, (cx, cy, cw, ch), _h in top_coarse[:4]:
            for dy in (-fine_step_y, 0, fine_step_y):
                for dx in (-fine_step_x, 0, fine_step_x):
                    fx = max(0, min(width - cw, cx + dx))
                    fy = max(0, min(height - ch, cy + dy))
                    win = (fx, fy, cw, ch)
                    if win in seen_wins:
                        continue
                    seen_wins.add(win)
                    h_int = _dhash_64_int_from_rgb_fast(stride, rgb, fx, fy, cw, ch)
                    d_in = ((target_inner_int ^ h_int) & _MASK_64).bit_count()
                    o_int = 0
                    d_out = 0
                    if target_outer_int >= 0:
                        o_win = _expand_outer_ring_bbox(
                            win, width, height, outer_scale=outer_scale
                        )
                        o_int = _dhash_64_int_from_rgb_fast(
                            stride, rgb, o_win[0], o_win[1], o_win[2], o_win[3]
                        )
                        d_out = ((target_outer_int ^ o_int) & _MASK_64).bit_count()
                    refined.append((d_in * 2 + d_out, d_in, win, h_int, o_int))
        refined.sort(key=lambda item: (item[0], item[1]))

        for _score, _d, win, h_int, o_int in refined[:6]:
            c_inner = f"{h_int:016x}"
            c_outer = f"{o_int:016x}" if target_outer_int >= 0 else ""
            c_roi = _bbox_to_roi_norm_milli(win, width, height)
            cand_sibs: list[dict[str, Any]] = []
            if observed_siblings:
                for sib in observed_siblings:
                    if not isinstance(sib, Mapping):
                        continue
                    if isinstance(sib.get("bbox"), (list, tuple)) and len(sib["bbox"]) == 4:
                        sr = _bbox_to_roi_norm_milli(sib["bbox"], width, height)
                    elif isinstance(sib.get("roi_norm_milli"), (list, tuple)) and len(sib["roi_norm_milli"]) == 4:
                        sr = sib["roi_norm_milli"]
                    else:
                        continue
                    if _roi_iou(c_roi, sr) > 0.5:
                        continue
                    cand_sibs.append(
                        _compute_sibling_offset_entry(
                            c_roi,
                            sr,
                            role=str(sib.get("role") or ""),
                            label=str(sib.get("label") or sib.get("name") or ""),
                            dhash=str(sib.get("dhash") or ""),
                        )
                    )
            eval_candidates.append(
                {
                    "roi_norm_milli": c_roi,
                    "bbox": win,
                    "inner_ring_dhash": c_inner,
                    "outer_ring_dhash": c_outer,
                    "sibling_offsets": cand_sibs,
                    "label": "",
                }
            )

    if not eval_candidates:
        return {
            "hit": False,
            "confidence": 0.0,
            "reason": "no_local_candidates_within_threshold",
            "candidate_count": 0,
            "latency_ms": (time.perf_counter() - t0) * 1000.0,
        }

    scored: list[dict[str, Any]] = []
    for cand in eval_candidates:
        c_inner = cand["inner_ring_dhash"]
        if not c_inner:
            continue
        inner_hamming = compute_dhash_hamming(target_inner, c_inner)
        if inner_hamming > inner_max_hamming:
            continue
        inner_sim = 1.0 - (inner_hamming / 64.0)

        outer_hamming: int | None = None
        outer_sim: float | None = None
        if target_outer and cand["outer_ring_dhash"]:
            outer_hamming = compute_dhash_hamming(target_outer, cand["outer_ring_dhash"])
            if outer_hamming > outer_max_hamming:
                continue
            outer_sim = 1.0 - (outer_hamming / 64.0)

        has_sib_evidence = bool(anchor.sibling_offsets and cand["sibling_offsets"])
        sib_score: float | None = None
        if has_sib_evidence:
            sib_score = _score_sibling_consistency(
                anchor.sibling_offsets,
                cand["sibling_offsets"],
                tolerance_milli=sibling_tolerance_milli,
            )
            if sib_score < 0.5:
                continue

        # Weighted multi-scale confidence score.
        if outer_sim is not None and sib_score is not None:
            conf = 0.50 * inner_sim + 0.25 * outer_sim + 0.25 * sib_score
        elif outer_sim is not None:
            conf = 0.65 * inner_sim + 0.35 * outer_sim
        elif sib_score is not None:
            conf = 0.65 * inner_sim + 0.35 * sib_score
        else:
            conf = inner_sim

        scored.append(
            {
                **cand,
                "inner_hamming": inner_hamming,
                "outer_hamming": outer_hamming,
                "inner_similarity": inner_sim,
                "outer_similarity": outer_sim,
                "sibling_consistency": sib_score,
                "confidence": conf,
            }
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if not scored:
        return {
            "hit": False,
            "confidence": 0.0,
            "reason": "all_candidates_rejected_by_ring_gates",
            "candidate_count": len(eval_candidates),
            "latency_ms": elapsed_ms,
        }

    scored.sort(key=lambda item: item["confidence"], reverse=True)
    best = scored[0]
    if best["confidence"] < min_confidence:
        return {
            "hit": False,
            "confidence": float(best["confidence"]),
            "reason": f"confidence_below_threshold:{best['confidence']:.4f}<{min_confidence:.4f}",
            "candidate_count": len(eval_candidates),
            "latency_ms": elapsed_ms,
        }

    # Ambiguity guard: reject when a spatially distinct runner-up matches nearly identically.
    for other in scored[1:]:
        if _roi_iou(best["roi_norm_milli"], other["roi_norm_milli"]) < 0.3:
            if (best["confidence"] - other["confidence"]) < ambiguity_margin:
                return {
                    "hit": False,
                    "confidence": float(best["confidence"]),
                    "reason": "ambiguous_distractor_candidate",
                    "candidate_count": len(eval_candidates),
                    "latency_ms": elapsed_ms,
                }
            break

    roi = best["roi_norm_milli"]
    bbox = best["bbox"]
    center: tuple[int, int] | None = None
    if bbox is not None:
        center = (bbox[0] + bbox[2] // 2, bbox[1] + bbox[3] // 2)

    return {
        "hit": True,
        "confidence": float(best["confidence"]),
        "roi_norm_milli": roi,
        "bbox": bbox,
        "center": center,
        "inner_ring_dhash": best["inner_ring_dhash"],
        "outer_ring_dhash": best["outer_ring_dhash"],
        "inner_hamming": best["inner_hamming"],
        "outer_hamming": best["outer_hamming"],
        "inner_similarity": float(best["inner_similarity"]),
        "outer_similarity": float(best["outer_similarity"]) if best["outer_similarity"] is not None else None,
        "sibling_consistency": float(best["sibling_consistency"]) if best["sibling_consistency"] is not None else None,
        "candidate_count": len(eval_candidates),
        "tokens_used": 0,
        "estimated_cost_usd": 0.0,
        "resolver_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "latency_ms": elapsed_ms,
        "reason": "local_anchor_ring_healed",
    }


def resolve_local_anchor_ring_drift(
    signal: DriftSignal,
    step: TrajectoryStep,
    playbook: CompiledPlaybook,
    *,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    min_confidence: float = DEFAULT_ANCHOR_RING_MIN_CONFIDENCE,
    inner_max_hamming: int = DEFAULT_ANCHOR_RING_INNER_MAX_HAMMING,
    outer_max_hamming: int = DEFAULT_ANCHOR_RING_OUTER_MAX_HAMMING,
    sibling_tolerance_milli: int = DEFAULT_ANCHOR_RING_SIBLING_TOLERANCE_MILLI,
    resolver_name: str = "local_anchor_ring_drift_resolver",
) -> DriftResolution | None:
    """Attempt a $0, <40ms local multi-scale anchor-ring drift self-heal.

    Returns a resolved ``DriftResolution`` with ``tokens_used == 0``,
    ``estimated_cost_usd == 0.0``, and ``resolver_kind == "local_anchor_ring"``
    when local confidence passes strict false-positive gates; otherwise returns
    ``None`` so the caller escalates to hosted Jev Vision.
    """
    from .drift_models import DriftResolution, HealProvenanceReceipt

    if step.sensitive_redacted:
        return None
    anchor = step.desktop_anchor
    if anchor is None or not anchor.has_anchor_ring():
        return None

    observed = signal.observed_state if isinstance(signal.observed_state, Mapping) else {}
    obs_candidates = observed.get("candidate_regions")
    if obs_candidates is None:
        obs_candidates = observed.get("candidates")
    obs_siblings = observed.get("observed_siblings")
    if obs_siblings is None:
        obs_siblings = observed.get("siblings")
    obs_frame_rgb = frame_rgb if frame_rgb is not None else observed.get("frame_rgb")
    obs_image_bytes = (
        image_bytes
        if image_bytes is not None
        else (observed.get("image_bytes") or observed.get("screenshot_bytes"))
    )

    if not obs_candidates and obs_frame_rgb is None and not obs_image_bytes:
        return None

    match = match_anchor_ring_candidates(
        anchor,
        candidates=obs_candidates if isinstance(obs_candidates, (list, tuple)) else None,
        frame_rgb=obs_frame_rgb,  # type: ignore[arg-type]
        image_bytes=obs_image_bytes if isinstance(obs_image_bytes, (bytes, bytearray)) else None,
        observed_siblings=obs_siblings if isinstance(obs_siblings, (list, tuple)) else None,
        min_confidence=min_confidence,
        inner_max_hamming=inner_max_hamming,
        outer_max_hamming=outer_max_hamming,
        sibling_tolerance_milli=sibling_tolerance_milli,
    )
    if not match.get("hit"):
        return None

    patch: dict[str, Any] = {"roi_norm_milli": match["roi_norm_milli"]}
    if match.get("inner_ring_dhash"):
        patch["inner_ring_dhash"] = match["inner_ring_dhash"]
    if match.get("outer_ring_dhash"):
        patch["outer_ring_dhash"] = match["outer_ring_dhash"]

    patched_step, patch_diff = _apply_anchor_patch(step, patch)
    recovered_grounding: dict[str, Any] = {"roi_norm_milli": list(match["roi_norm_milli"])}
    if match.get("bbox") is not None:
        norm_bbox = list(match["bbox"])
        patch_diff["bbox"] = {"old": None, "new": norm_bbox}
        recovered_grounding["bbox"] = norm_bbox
    if match.get("center") is not None:
        norm_center = list(match["center"])
        patch_diff["center"] = {"old": None, "new": norm_center}
        recovered_grounding["center"] = norm_center
    patched_step.metadata["recovered_grounding"] = recovered_grounding

    latency_ms = float(match["latency_ms"])
    receipt_sha256 = _sha256_hex(
        _canonical_json(
            {
                "confidence": round(float(match["confidence"]), 6),
                "inner_hamming": match["inner_hamming"],
                "outer_hamming": match["outer_hamming"],
                "patch_diff": patch_diff,
                "playbook_id": playbook.playbook_id,
                "resolver_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
                "step_index": step.step_index,
            }
        )
    )
    grounding_receipt = {
        "resolved": True,
        "tier_used": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "resolver_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "execution_kind": LOCAL_ANCHOR_RING_RESOLVER_KIND,
        "model_id": "",
        "tokens_used": 0,
        "estimated_cost_usd": 0.0,
        "cost_usd_est": 0.0,
        "latency_ms": latency_ms,
        "confidence": float(match["confidence"]),
        "inner_hamming": match["inner_hamming"],
        "outer_hamming": match["outer_hamming"],
        "inner_similarity": match["inner_similarity"],
        "outer_similarity": match["outer_similarity"],
        "sibling_consistency": match["sibling_consistency"],
        "candidate_count": match["candidate_count"],
        "roi_norm_milli": list(match["roi_norm_milli"]),
        "bbox": list(match["bbox"]) if match.get("bbox") is not None else None,
        "center": list(match["center"]) if match.get("center") is not None else None,
        "receipt_sha256": receipt_sha256,
        "reason": "local_anchor_ring_healed",
    }
    heal_provenance = HealProvenanceReceipt(
        heal_id=f"heal-{uuid.uuid4().hex[:12]}",
        playbook_id=playbook.playbook_id,
        old_version=playbook.version,
        new_version=playbook.version + 1,
        old_playbook_sha256=playbook.playbook_sha256,
        new_playbook_sha256="",
        drifted_step_index=step.step_index,
        drift_kind=signal.drift_kind,
        drift_reason=signal.reason,
        patch_diff=copy.deepcopy(patch_diff),
        resolver_name=resolver_name,
        resolver_kind=LOCAL_ANCHOR_RING_RESOLVER_KIND,
        model_id="",
        jev_call_id="",
        jev_receipt_sha256=receipt_sha256,
        heal_latency_ms=latency_ms,
        heal_tokens_used=0,
        heal_cost_usd=0.0,
        postconditions_reverified=False,
        healed_at_utc=_utc_now_iso(),
    )
    return DriftResolution(
        resolved=True,
        patched_step=patched_step,
        patch_diff=patch_diff,
        resolver_name=resolver_name,
        resolver_kind=LOCAL_ANCHOR_RING_RESOLVER_KIND,
        model_id="",
        latency_ms=latency_ms,
        tokens_used=0,
        estimated_cost_usd=0.0,
        jev_call_id="",
        jev_receipt_sha256=receipt_sha256,
        reason="local_anchor_ring_healed",
        tier_used=LOCAL_ANCHOR_RING_RESOLVER_KIND,
        grounding_receipt=grounding_receipt,
        heal_provenance=heal_provenance,
    )
