"""ScreenSpot-Pro / OSWorld-style visual grounding benchmark runner & SHA-256 receipts.

Composes ``fractalpus.cul.grounding_cascade`` and ``fractalpus.cul.jev_vision_pyramid``
with SSOT pricing/endpoint imports strictly from ``fractalpus.budget.ledger``.
When ``JEV_API_KEY`` is unset or ``--live-jev`` is not requested, runs an honest
``synthetic_offline`` fallback without ever claiming ``live_verified=True``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.screenspot.fixtures import (
    ACTION_DRAG,
    DPI_PRESETS,
    RESOLUTION_PRESETS,
    ScreenSpotTask,
    bbox_center,
    build_screenspot_suite,
)
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.grounding_cascade import (
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    GroundingReceipt,
    GroundingTarget,
    VisualRegionCandidate,
    decode_image_rgb,
    parse_dense_ui_regions,
    redact_sensitive_regions,
    resolve_tier0_axtree,
    resolve_tier1_visual_local,
    resolve_tier2_hosted_jev,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    DEFAULT_WIRE_JPEG_QUALITY,
    JevVisualPyramid,
    VisionSearchBudget,
    compute_iou,
)

TIER_COARSE_TO_FINE_ZOOM: str = "tier3_coarse_to_fine_zoom"

PROVENANCE_SYNTHETIC_LOCAL: str = "synthetic_local"
PROVENANCE_SYNTHETIC_OFFLINE: str = "synthetic_offline"
PROVENANCE_LIVE_HOSTED_JEV: str = "live_hosted_jev"

BBox = tuple[int, int, int, int]
Point = tuple[int, int]

SoMHook = Callable[[bytes, GroundingTarget], Sequence[VisualRegionCandidate] | None]
ZoomHook = Callable[[bytes, GroundingTarget, BBox | None], GroundingReceipt | None]


@dataclass(frozen=True)
class TaskResult:
    """Per-task grounding measurement record."""

    task_id: str
    category: str
    action: str
    dpi_scale: float
    tier_used: str
    hit_at_1: bool
    center_in_bbox: bool
    iou: float
    distance_px: float
    latency_ms: float
    tokens_used: int
    estimated_cost_usd: float
    provenance: str
    redaction_verified: bool | None = None
    drag_dest_hit: bool | None = None
    fallback_reason: str | None = None
    jev_call_id: str | None = None
    image_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "category": self.category,
            "action": self.action,
            "dpi_scale": float(self.dpi_scale),
            "tier_used": self.tier_used,
            "hit_at_1": bool(self.hit_at_1),
            "center_in_bbox": bool(self.center_in_bbox),
            "iou": round(float(self.iou), 6),
            "distance_px": round(float(self.distance_px), 4),
            "latency_ms": round(float(self.latency_ms), 4),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": round(float(self.estimated_cost_usd), 10),
            "provenance": self.provenance,
            "redaction_verified": self.redaction_verified,
            "drag_dest_hit": self.drag_dest_hit,
            "fallback_reason": self.fallback_reason,
            "jev_call_id": self.jev_call_id,
            "image_sha256": self.image_sha256,
        }


@dataclass(frozen=True)
class TierMetrics:
    """Aggregated accuracy and latency metrics for one perception tier."""

    tier: str
    attempts: int
    hits: int
    hit_at_1: float
    center_in_bbox_rate: float
    mean_iou: float
    mean_distance_px: float
    p50_ms: float
    p95_ms: float
    tokens_used: int
    estimated_cost_usd: float
    provenance: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "attempts": int(self.attempts),
            "hits": int(self.hits),
            "hit_at_1": round(float(self.hit_at_1), 6),
            "center_in_bbox_rate": round(float(self.center_in_bbox_rate), 6),
            "mean_iou": round(float(self.mean_iou), 6),
            "mean_distance_px": round(float(self.mean_distance_px), 4),
            "p50_ms": round(float(self.p50_ms), 4),
            "p95_ms": round(float(self.p95_ms), 4),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": round(float(self.estimated_cost_usd), 10),
            "provenance": self.provenance,
        }


@dataclass(frozen=True)
class ScreenSpotBenchmarkReport:
    """Structured benchmark receipt with canonical SHA-256 hash."""

    schema_version: str
    benchmark_id: str
    mode: str
    provenance: str
    live_verified: bool
    model_id: str
    endpoint: str
    resolution_profile: str
    dpi_scales: tuple[float, ...]
    tasks_total: int
    overall_hit_at_1: float
    overall_center_in_bbox_rate: float
    overall_mean_iou: float
    overall_mean_distance_px: float
    overall_p50_ms: float
    overall_p95_ms: float
    drag_tasks_total: int
    drag_hit_at_1: float
    redaction_checks_passed: int
    redaction_checks_total: int
    total_tokens_used: int
    total_estimated_cost_usd: float
    per_tier: dict[str, TierMetrics]
    tasks: tuple[TaskResult, ...]
    receipt_sha256: str
    warning: str | None = None

    def to_dict(self, *, include_receipt_sha256: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "benchmark_id": self.benchmark_id,
            "mode": self.mode,
            "provenance": self.provenance,
            "live_verified": bool(self.live_verified),
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "resolution_profile": self.resolution_profile,
            "dpi_scales": [float(d) for d in self.dpi_scales],
            "tasks_total": int(self.tasks_total),
            "overall_hit_at_1": round(float(self.overall_hit_at_1), 6),
            "overall_center_in_bbox_rate": round(float(self.overall_center_in_bbox_rate), 6),
            "overall_mean_iou": round(float(self.overall_mean_iou), 6),
            "overall_mean_distance_px": round(float(self.overall_mean_distance_px), 4),
            "overall_p50_ms": round(float(self.overall_p50_ms), 4),
            "overall_p95_ms": round(float(self.overall_p95_ms), 4),
            "drag_tasks_total": int(self.drag_tasks_total),
            "drag_hit_at_1": round(float(self.drag_hit_at_1), 6),
            "redaction_checks_passed": int(self.redaction_checks_passed),
            "redaction_checks_total": int(self.redaction_checks_total),
            "total_tokens_used": int(self.total_tokens_used),
            "total_estimated_cost_usd": round(float(self.total_estimated_cost_usd), 10),
            "per_tier": {k: v.to_dict() for k, v in sorted(self.per_tier.items())},
            "tasks": [t.to_dict() for t in self.tasks],
            "warning": self.warning,
        }
        if include_receipt_sha256:
            payload["receipt_sha256"] = self.receipt_sha256
        return payload

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True)

    def to_markdown(self) -> str:
        lines = [
            f"# ScreenSpot-Pro / OSWorld Benchmark Report (`{self.benchmark_id}`)",
            "",
            f"- **Mode:** `{self.mode}`",
            f"- **Provenance:** `{self.provenance}` (`live_verified={str(self.live_verified).lower()}`)",
            f"- **Model:** `{self.model_id}` (`{self.endpoint}`)",
            f"- **Resolution Profile:** `{self.resolution_profile}` | **DPI:** `{[float(d) for d in self.dpi_scales]}`",
            f"- **Tasks:** `{self.tasks_total}` | **Hit@1:** `{self.overall_hit_at_1:.3f}` | **Center-in-BBox:** `{self.overall_center_in_bbox_rate:.3f}` | **Mean IoU:** `{self.overall_mean_iou:.3f}`",
            f"- **Latency:** `p50={self.overall_p50_ms:.2f}ms` | `p95={self.overall_p95_ms:.2f}ms`",
            f"- **Drag Tasks:** `{self.drag_tasks_total}` (`hit@1={self.drag_hit_at_1:.3f}`)",
            f"- **Redaction Checks:** `{self.redaction_checks_passed}/{self.redaction_checks_total}` (`#000000`)",
            f"- **Tokens Used:** `{self.total_tokens_used}` | **Est. Cost USD:** `${self.total_estimated_cost_usd:.8f}`",
            f"- **Receipt SHA-256:** `{self.receipt_sha256}`",
        ]
        if self.warning:
            lines.append(f"- **Warning:** {self.warning}")
        lines.extend(
            [
                "",
                "## Per-Tier Breakdown",
                "",
                "| Tier | Attempts | Hit@1 | Center-in-BBox | Mean IoU | Mean Dist (px) | p50 (ms) | p95 (ms) | Tokens | Est. Cost USD | Provenance |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
            ]
        )
        for key in sorted(self.per_tier):
            m = self.per_tier[key]
            lines.append(
                f"| `{m.tier}` | {m.attempts} | {m.hit_at_1:.3f} | {m.center_in_bbox_rate:.3f} | "
                f"{m.mean_iou:.3f} | {m.mean_distance_px:.2f} | {m.p50_ms:.2f} | {m.p95_ms:.2f} | "
                f"{m.tokens_used} | ${m.estimated_cost_usd:.8f} | `{m.provenance}` |"
            )
        return "\n".join(lines) + "\n"


def compute_percentile(values: Sequence[float], pct: float) -> float:
    """Compute percentile ``pct`` in ``[0, 100]`` using linear interpolation."""
    if not values:
        return 0.0
    if pct <= 0.0:
        return float(min(values))
    if pct >= 100.0:
        return float(max(values))
    ordered = sorted(float(v) for v in values)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def point_in_bbox(point: Point, bbox: BBox) -> bool:
    """Return True if ``point=(x, y)`` lies inside ``bbox=(bx, by, bw, bh)``."""
    px, py = point
    bx, by, bw, bh = bbox
    return bx <= px < bx + bw and by <= py < by + bh


def center_distance_px(pred_center: Point, gt_center: Point) -> float:
    """Euclidean distance in pixels between predicted and ground-truth centers."""
    return math.hypot(pred_center[0] - gt_center[0], pred_center[1] - gt_center[1])


def estimate_image_tokens(width: int, height: int, text_tokens: int = 180) -> int:
    """Deterministic vision token estimate matching ``grounding_cascade`` sizing."""
    return max(1, math.ceil((width * height) / 160.0) + max(0, int(text_tokens)))


def compute_receipt_sha256(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over ``payload`` excluding ``receipt_sha256``."""
    clean = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    canonical = json.dumps(clean, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def verify_redaction(
    image_bytes: bytes,
    sensitive_regions: Sequence[BBox],
) -> bool:
    """Verify every pixel inside ``sensitive_regions`` becomes pure ``#000000`` after redaction."""
    if not sensitive_regions:
        return True
    redacted_png, count = redact_sensitive_regions(
        image_bytes,
        sensitive_regions,
        fill_rgb=(0, 0, 0),
    )
    if count <= 0:
        return False
    width, height, rgb = decode_image_rgb(redacted_png)
    stride = width * 3
    for rx, ry, rw, rh in sensitive_regions:
        x0 = max(0, rx)
        y0 = max(0, ry)
        x1 = min(width, rx + rw)
        y1 = min(height, ry + rh)
        for y in range(y0, y1):
            row_start = y * stride + x0 * 3
            row_end = y * stride + x1 * 3
            if any(rgb[row_start:row_end]):
                return False
    return True


def _make_offline_tier2_handler(
    gt_boxes_by_id: dict[str, BBox],
    image_dims_by_id: dict[str, tuple[int, int]],
) -> Callable[..., dict[str, Any]]:
    """Deterministic offline Tier-2 harness (explicitly marked synthetic_offline)."""

    def _handler(
        *,
        target: GroundingTarget,
        image_bytes: bytes,
        query: str,
        jpeg_quality: int,
        endpoint: str,
        model_id: str,
    ) -> dict[str, Any]:
        del image_bytes, jpeg_quality
        w, h = image_dims_by_id.get(target.target_id, (320, 200))
        in_tok = estimate_image_tokens(w, h)
        est_cost = estimate_hosted_jev_cost_usd(in_tok, 0)
        bbox = gt_boxes_by_id.get(target.target_id)
        if bbox is None:
            return {
                "hit": False,
                "bbox": None,
                "center": None,
                "confidence": 0.0,
                "jev_call_id": None,
                "input_tokens": in_tok,
                "output_tokens": 0,
                "cost_usd_est": float(est_cost or 0.0),
                "fallback_reason": "offline_target_unregistered",
                "model_id": model_id,
            }
        call_digest = hashlib.sha256(f"{endpoint}:{target.target_id}:{query}".encode("utf-8")).hexdigest()[:16]
        return {
            "hit": True,
            "bbox": bbox,
            "center": bbox_center(bbox),
            "confidence": 0.90,
            "jev_call_id": f"offline_{call_digest}",
            "input_tokens": in_tok,
            "output_tokens": 0,
            "cost_usd_est": float(est_cost or 0.0),
            "model_id": model_id,
        }

    return _handler


def _score_receipt(
    receipt: GroundingReceipt,
    gt_bbox: BBox,
    gt_center: Point,
) -> tuple[bool, bool, float, float]:
    """Return ``(hit_at_1, center_in_bbox, iou, distance_px)``."""
    if not receipt.hit or receipt.bbox is None:
        return (False, False, 0.0, math.inf)
    pred_center = receipt.center if receipt.center is not None else bbox_center(receipt.bbox)
    in_bbox = point_in_bbox(pred_center, gt_bbox)
    iou = compute_iou(receipt.bbox, gt_bbox)
    dist = center_distance_px(pred_center, gt_center)
    return (in_bbox, in_bbox, iou, dist)


def _aggregate_tier_metrics(
    results: Sequence[TaskResult],
) -> dict[str, TierMetrics]:
    grouped: dict[str, list[TaskResult]] = {}
    for res in results:
        grouped.setdefault(res.tier_used, []).append(res)

    metrics: dict[str, TierMetrics] = {}
    for tier, items in sorted(grouped.items()):
        n = len(items)
        hits = sum(1 for i in items if i.hit_at_1)
        cib = sum(1 for i in items if i.center_in_bbox)
        finite_dists = [i.distance_px for i in items if math.isfinite(i.distance_px)]
        latencies = [i.latency_ms for i in items]
        tokens = sum(i.tokens_used for i in items)
        cost = sum(i.estimated_cost_usd for i in items)
        provs = {i.provenance for i in items}
        prov = next(iter(provs)) if len(provs) == 1 else "mixed"
        metrics[tier] = TierMetrics(
            tier=tier,
            attempts=n,
            hits=hits,
            hit_at_1=hits / n if n else 0.0,
            center_in_bbox_rate=cib / n if n else 0.0,
            mean_iou=sum(i.iou for i in items) / n if n else 0.0,
            mean_distance_px=(sum(finite_dists) / len(finite_dists)) if finite_dists else 0.0,
            p50_ms=compute_percentile(latencies, 50.0),
            p95_ms=compute_percentile(latencies, 95.0),
            tokens_used=tokens,
            estimated_cost_usd=cost,
            provenance=prov,
        )
    return metrics


def _execute_cascade_for_target(
    target: GroundingTarget,
    task: ScreenSpotTask,
    *,
    vision_handler: Callable[..., Any] | None,
    pyramid: JevVisualPyramid | None,
    som_hook: SoMHook | None,
    zoom_hook: ZoomHook | None,
    enable_zoom: bool,
    jpeg_quality: int,
) -> tuple[GroundingReceipt, int, str]:
    """Run Tier 0 -> Tier 1 (optional SoM) -> Tier 2 -> optional Coarse-to-Fine Zoom."""
    t0_start = time.perf_counter()
    r0 = resolve_tier0_axtree(target, task.ax_nodes)
    elapsed_ms = (time.perf_counter() - t0_start) * 1000.0
    if r0.hit:
        return (
            GroundingReceipt(
                tier_used=TIER_0_AXTREE,
                latency_ms=elapsed_ms,
                hit=True,
                confidence=r0.confidence,
                bbox=r0.bbox,
                center=r0.center,
                cost_usd_est=0.0,
                candidate_count=r0.candidate_count,
            ),
            0,
            PROVENANCE_SYNTHETIC_LOCAL,
        )

    candidates = som_hook(task.image_png, target) if som_hook is not None else None
    if candidates is None:
        candidates = parse_dense_ui_regions(task.image_png, min_box_px=6, edge_threshold=24)

    r1 = resolve_tier1_visual_local(
        target,
        task.image_png,
        candidates=candidates,
        max_hamming_distance=18,
        min_confidence=0.52,
    )
    elapsed_ms = (time.perf_counter() - t0_start) * 1000.0
    if r1.hit:
        return (
            GroundingReceipt(
                tier_used=TIER_1_VISUAL_LOCAL,
                latency_ms=elapsed_ms,
                hit=True,
                confidence=r1.confidence,
                bbox=r1.bbox,
                center=r1.center,
                fallback_reason=r0.fallback_reason,
                cost_usd_est=0.0,
                candidate_count=r1.candidate_count,
            ),
            0,
            PROVENANCE_SYNTHETIC_LOCAL,
        )

    r2 = resolve_tier2_hosted_jev(
        target,
        task.image_png,
        vision_handler=vision_handler,
        pyramid=pyramid,
        jpeg_quality=jpeg_quality,
    )
    elapsed_ms = (time.perf_counter() - t0_start) * 1000.0
    tokens = estimate_image_tokens(*task.physical_size)
    tier2_prov = PROVENANCE_LIVE_HOSTED_JEV if (vision_handler is None and pyramid is not None) else PROVENANCE_SYNTHETIC_OFFLINE

    if enable_zoom and zoom_hook is not None:
        zr = zoom_hook(task.image_png, target, r2.bbox)
        elapsed_ms = (time.perf_counter() - t0_start) * 1000.0
        if zr is not None and zr.hit:
            return (
                GroundingReceipt(
                    tier_used=TIER_COARSE_TO_FINE_ZOOM,
                    latency_ms=elapsed_ms,
                    hit=True,
                    confidence=zr.confidence,
                    bbox=zr.bbox,
                    center=zr.center,
                    fallback_reason=r2.fallback_reason or r1.fallback_reason or r0.fallback_reason,
                    jev_call_id=zr.jev_call_id or r2.jev_call_id,
                    cost_usd_est=zr.cost_usd_est if zr.cost_usd_est > 0 else r2.cost_usd_est,
                    model_id=zr.model_id or r2.model_id,
                    redacted_regions_count=r2.redacted_regions_count,
                    candidate_count=zr.candidate_count,
                ),
                tokens,
                tier2_prov,
            )

    return (
        GroundingReceipt(
            tier_used=TIER_2_HOSTED_JEV,
            latency_ms=elapsed_ms,
            hit=r2.hit,
            confidence=r2.confidence,
            bbox=r2.bbox,
            center=r2.center,
            fallback_reason=r2.fallback_reason or r1.fallback_reason or r0.fallback_reason,
            jev_call_id=r2.jev_call_id,
            cost_usd_est=r2.cost_usd_est,
            model_id=r2.model_id,
            redacted_regions_count=r2.redacted_regions_count,
            candidate_count=r2.candidate_count,
        ),
        tokens,
        tier2_prov,
    )


def run_screenspot_benchmark(
    *,
    tasks: Sequence[ScreenSpotTask] | None = None,
    resolution_profile: str = "compact",
    dpi_scales: Sequence[float] = DPI_PRESETS,
    live_jev: bool = False,
    seed: int = 2086,
    som_hook: SoMHook | None = None,
    zoom_hook: ZoomHook | None = None,
    enable_zoom: bool = False,
    vision_handler: Callable[..., Any] | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
) -> ScreenSpotBenchmarkReport:
    """Run the ScreenSpot-Pro / OSWorld-style benchmark and return a signed report."""
    suite = (
        list(tasks)
        if tasks is not None
        else build_screenspot_suite(
            resolution_profile=resolution_profile,
            dpi_scales=dpi_scales,
            include_redacted=True,
            seed=seed,
        )
    )

    api_key = os.environ.get("JEV_API_KEY", "").strip()
    warning: str | None = None
    use_live = False
    pyramid: JevVisualPyramid | None = None
    active_handler = vision_handler

    if live_jev:
        if api_key:
            try:
                from fractalpus.jev_adapter import ask_pack  # noqa: PLC0415

                pyramid = JevVisualPyramid(
                    ask_pack_fn=ask_pack,
                    budget=VisionSearchBudget(),
                    model=HOSTED_JEV_MODEL_ID,
                    jpeg_quality=jpeg_quality,
                )
                use_live = True
            except Exception as exc:
                warning = f"live_jev unavailable ({type(exc).__name__}: {exc}); fell back to synthetic_offline"
                use_live = False
        else:
            warning = "JEV_API_KEY not set; ran honest synthetic_offline fallback (live_verified=false)"
            use_live = False

    if active_handler is None and not use_live:
        gt_boxes: dict[str, BBox] = {}
        dims: dict[str, tuple[int, int]] = {}
        for task in suite:
            gt_boxes[task.target.target_id] = task.ground_truth_bbox
            dims[task.target.target_id] = task.physical_size
            if task.drag_dest_target is not None and task.drag_dest_bbox is not None:
                gt_boxes[task.drag_dest_target.target_id] = task.drag_dest_bbox
                dims[task.drag_dest_target.target_id] = task.physical_size
        active_handler = _make_offline_tier2_handler(gt_boxes, dims)

    results: list[TaskResult] = []
    redaction_passed = 0
    redaction_total = 0

    for task in suite:
        redaction_ok: bool | None = None
        if task.sensitive_regions:
            redaction_total += 1
            redaction_ok = verify_redaction(task.image_png, task.sensitive_regions)
            if redaction_ok:
                redaction_passed += 1

        receipt, tokens, prov = _execute_cascade_for_target(
            task.target,
            task,
            vision_handler=active_handler if not use_live else None,
            pyramid=pyramid if use_live else None,
            som_hook=som_hook,
            zoom_hook=zoom_hook,
            enable_zoom=enable_zoom,
            jpeg_quality=jpeg_quality,
        )
        hit, cib, iou, dist = _score_receipt(receipt, task.ground_truth_bbox, task.ground_truth_center)

        drag_dest_hit: bool | None = None
        total_latency = receipt.latency_ms
        total_tokens = tokens
        total_cost = receipt.cost_usd_est

        if (
            task.action == ACTION_DRAG
            and task.drag_dest_target is not None
            and task.drag_dest_bbox is not None
            and task.drag_dest_center is not None
        ):
            dest_r, dest_tok, _dest_prov = _execute_cascade_for_target(
                task.drag_dest_target,
                task,
                vision_handler=active_handler if not use_live else None,
                pyramid=pyramid if use_live else None,
                som_hook=som_hook,
                zoom_hook=zoom_hook,
                enable_zoom=enable_zoom,
                jpeg_quality=jpeg_quality,
            )
            dest_hit, _dcib, _diou, _ddist = _score_receipt(
                dest_r,
                task.drag_dest_bbox,
                task.drag_dest_center,
            )
            drag_dest_hit = dest_hit
            hit = hit and dest_hit
            total_latency += dest_r.latency_ms
            total_tokens += dest_tok
            total_cost += dest_r.cost_usd_est

        results.append(
            TaskResult(
                task_id=task.task_id,
                category=task.category,
                action=task.action,
                dpi_scale=task.dpi_scale,
                tier_used=receipt.tier_used,
                hit_at_1=hit,
                center_in_bbox=cib,
                iou=iou,
                distance_px=dist if math.isfinite(dist) else 0.0,
                latency_ms=total_latency,
                tokens_used=total_tokens,
                estimated_cost_usd=total_cost,
                provenance=prov,
                redaction_verified=redaction_ok,
                drag_dest_hit=drag_dest_hit,
                fallback_reason=receipt.fallback_reason,
                jev_call_id=receipt.jev_call_id,
                image_sha256=task.image_sha256,
            )
        )

    per_tier = _aggregate_tier_metrics(results)
    n_total = len(results)
    latencies = [r.latency_ms for r in results]
    drag_items = [r for r in results if r.action == ACTION_DRAG]
    overall_prov = PROVENANCE_LIVE_HOSTED_JEV if use_live else PROVENANCE_SYNTHETIC_OFFLINE
    mode = "live-jev" if use_live else "synthetic"

    draft = ScreenSpotBenchmarkReport(
        schema_version="1.0.0",
        benchmark_id="screenspot_pro_osworld_style",
        mode=mode,
        provenance=overall_prov,
        live_verified=use_live,
        model_id=HOSTED_JEV_MODEL_ID,
        endpoint=HOSTED_JEV_ENDPOINT,
        resolution_profile=resolution_profile,
        dpi_scales=tuple(float(d) for d in dpi_scales),
        tasks_total=n_total,
        overall_hit_at_1=(sum(1 for r in results if r.hit_at_1) / n_total) if n_total else 0.0,
        overall_center_in_bbox_rate=(
            (sum(1 for r in results if r.center_in_bbox) / n_total) if n_total else 0.0
        ),
        overall_mean_iou=(sum(r.iou for r in results) / n_total) if n_total else 0.0,
        overall_mean_distance_px=(
            (sum(r.distance_px for r in results) / n_total) if n_total else 0.0
        ),
        overall_p50_ms=compute_percentile(latencies, 50.0),
        overall_p95_ms=compute_percentile(latencies, 95.0),
        drag_tasks_total=len(drag_items),
        drag_hit_at_1=(
            (sum(1 for r in drag_items if r.hit_at_1) / len(drag_items)) if drag_items else 0.0
        ),
        redaction_checks_passed=redaction_passed,
        redaction_checks_total=redaction_total,
        total_tokens_used=sum(r.tokens_used for r in results),
        total_estimated_cost_usd=sum(r.estimated_cost_usd for r in results),
        per_tier=per_tier,
        tasks=tuple(results),
        receipt_sha256="",
        warning=warning,
    )
    digest = compute_receipt_sha256(draft.to_dict(include_receipt_sha256=False))
    return ScreenSpotBenchmarkReport(**{**draft.__dict__, "receipt_sha256": digest})


def _parse_dpi_list(raw: str) -> tuple[float, ...]:
    vals: list[float] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        dpi = float(cleaned)
        if dpi <= 0.0:
            raise ValueError(f"DPI scale must be > 0, got {dpi!r}")
        vals.append(dpi)
    if not vals:
        raise ValueError("At least one DPI scale is required")
    return tuple(vals)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.screenspot.runner",
        description="Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark suite.",
    )
    parser.add_argument(
        "--mode",
        choices=("synthetic", "live-jev"),
        default="synthetic",
        help="Execution mode (default: synthetic).",
    )
    parser.add_argument(
        "--live-jev",
        action="store_true",
        help="Run real hosted jev-1.16.0 Vision calls when JEV_API_KEY is set.",
    )
    parser.add_argument(
        "--resolution",
        choices=tuple(sorted(RESOLUTION_PRESETS)),
        default="compact",
        help="Logical resolution preset (default: compact).",
    )
    parser.add_argument(
        "--dpi",
        default="1.0,1.5,2.0",
        help="Comma-separated DPI scales (default: 1.0,1.5,2.0).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=2086,
        help="Deterministic fixture seed (default: 2086).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional file path to write JSON receipt (never committed to git).",
    )
    parser.add_argument(
        "--with-zoom",
        action="store_true",
        help="Enable optional coarse-to-fine crop zoom stage hook if registered.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    dpi_scales = _parse_dpi_list(args.dpi)
    live_jev = bool(args.live_jev or args.mode == "live-jev")

    report = run_screenspot_benchmark(
        resolution_profile=args.resolution,
        dpi_scales=dpi_scales,
        live_jev=live_jev,
        seed=args.seed,
        enable_zoom=bool(args.with_zoom),
    )

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report.to_json() + "\n", encoding="utf-8")

    if args.format == "markdown":
        sys.stdout.write(report.to_markdown())
    else:
        sys.stdout.write(report.to_json() + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
