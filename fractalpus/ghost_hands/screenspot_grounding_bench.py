"""ScreenSpot-Pro-Inspired Pure-Stdlib Grounding Benchmark & Regression Suite.

Evaluates Fractalpus's tiered Ghost Hands grounding cascade (Tier 0 AXTree ->
Tier 1 local visual -> Tier 1.5 SoM+Zoom -> Tier 2 hosted ``jev-1.16.0``) over
deterministically generated synthetic UI scenes spanning IDE, CAD, browser, and
dialog categories across a multi-DPI resolution matrix (1080p @ 1.0x, 1440p @
1.25x, 4K @ 1.5x, 4K @ 2.0x).

Pure Python standard library + internal Fractalpus SSOT imports only (zero
Pillow/numpy/external dependencies).

Key guarantees:
- **Reuses canonical SSOT modules:** ``grounding_cascade``,
  ``gta1_grounding_judge``, ``som_zoom_grounder``, ``jev_vision_pyramid``,
  ``privacy_rail``, and ``fractalpus.budget.ledger``.
- **Hard Privacy Rail:** Validates ``out_dir`` / ``capture_path`` outside all
  git repositories/worktrees before writing anything; redacts sensitive regions
  to ``#000000`` and verifies via ``verify_redacted_regions_black`` before any
  visual grounding call.
- **Honest Cost & Execution Attribution:** Never fabricates hosted Jev API
  execution. Tracks ``execution_kind`` accurately (``local_zero_cost``,
  ``hosted_api``, or ``fail_closed``) and estimates baseline hosted Jev costs
  via ``estimate_hosted_jev_cost_usd`` under TypeSafe Std 2027 pricing.
- **Anytime-Valid Regression Gate:** ``compare_grounding_runs`` uses a Ville
  betting-martingale e-process over paired task outcomes (strictly positive
  ``e_value > 0`` with threshold ``1 / alpha``).
- **Canonical Observability:** Emits fail-open ``DecisionContractV1`` /
  ``DecisionEffectV1`` records via
  ``fractalpus.octopus_ledger.emitter.record_organ_activation``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import struct
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_HOSTED_JEV,
    EXECUTION_KIND_LOCAL,
    TIER_0_AXTREE,
    TIER_1_5_SOM_ZOOM,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    AXNode,
    GroundingTarget,
    TieredGroundingCascade,
    parse_dense_ui_regions,
)
from fractalpus.ghost_hands.gta1_grounding_judge import (
    EXECUTION_KIND_FAIL_CLOSED,
    Gta1Candidate,
    Gta1GroundingJudge,
    Gta1JudgeConfig,
    MonitorDpiGeometry,
    RoiNormMilli,
    px_box_to_roi_norm_milli,
    roi_norm_milli_to_px_box,
    verify_redacted_regions_black,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    compute_dhash_64,
    compute_iou,
    crop_png_bytes,
    encode_png_rgb,
    load_png_rgb,
    redact_png_regions,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
    validate_private_capture_path,
    validate_private_output_dir,
)
from fractalpus.ghost_hands.som_zoom_grounder import (
    SomZoomGrounder,
    bbox_to_roi_norm_milli,
    compute_zoom_crop_bbox,
)

ORGAN_ID: str = "fractalpus.ghost_hands.screenspot_grounding_bench"
SCHEMA_VERSION: str = "fractalpus.screenspot_grounding_bench.v1"

CATEGORIES: tuple[str, ...] = ("ide", "cad", "browser", "dialog")

RESOLUTION_MATRIX: dict[str, MonitorDpiGeometry] = {
    "1080p": MonitorDpiGeometry(
        monitor_id="1080p",
        origin_x=0,
        origin_y=0,
        width_px=1920,
        height_px=1080,
        dpi_scale=1.0,
    ),
    "1440p": MonitorDpiGeometry(
        monitor_id="1440p",
        origin_x=0,
        origin_y=0,
        width_px=2560,
        height_px=1440,
        dpi_scale=1.25,
    ),
    "4K_150": MonitorDpiGeometry(
        monitor_id="4K_150",
        origin_x=0,
        origin_y=0,
        width_px=3840,
        height_px=2160,
        dpi_scale=1.5,
    ),
    "4K_200": MonitorDpiGeometry(
        monitor_id="4K_200",
        origin_x=0,
        origin_y=0,
        width_px=3840,
        height_px=2160,
        dpi_scale=2.0,
    ),
}

SMALL_TARGET_AREA_RATIO: float = 0.01
DEFAULT_ALPHA: float = 0.05
DEFAULT_SUITES: tuple[str, ...] = ("default", "compact", "small-targets", "dpi-matrix")

__all__ = [
    "ORGAN_ID",
    "SCHEMA_VERSION",
    "EXECUTION_KIND_LOCAL",
    "EXECUTION_KIND_HOSTED_JEV",
    "EXECUTION_KIND_FAIL_CLOSED",
    "CATEGORIES",
    "RESOLUTION_MATRIX",
    "SMALL_TARGET_AREA_RATIO",
    "DEFAULT_ALPHA",
    "DEFAULT_SUITES",
    "ScreenSpotBenchTask",
    "ScreenSpotTaskResult",
    "ScreenSpotBenchReport",
    "RegressionComparisonResult",
    "DpiMatrixResult",
    "encode_bmp_24",
    "build_svg_scene_descriptor",
    "compute_percentile",
    "point_in_bbox",
    "point_in_roi",
    "compute_l2_norm_milli",
    "compute_suite_sha256",
    "compute_report_sha256",
    "build_synthetic_task_suite",
    "run_screenspot_bench",
    "compare_grounding_runs",
    "run_dpi_matrix",
    # Re-exported SSOT helpers for convenience
    "PrivatePathViolationError",
    "is_inside_git_repo_or_worktree",
    "SomZoomGrounder",
    "bbox_to_roi_norm_milli",
    "compute_zoom_crop_bbox",
    "compute_iou",
    "load_png_rgb",
    "Gta1Candidate",
    "Gta1GroundingJudge",
    "Gta1JudgeConfig",
    "MonitorDpiGeometry",
    "RoiNormMilli",
]


# ---------------------------------------------------------------------------
# Internal DecisionContractV1 / DecisionEffectV1 emitter (fail-open)
# ---------------------------------------------------------------------------


def _emit_decision_effect(
    *,
    action: str,
    consumer_id: str,
    before: str,
    after: str,
    receipt_id: str,
    effective: bool,
    latency_ms: float = 0.0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": consumer_id,
        "activation_mechanism": f"fractalpus/cul/screenspot_grounding_bench.py:{action}",
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        record_organ_activation(
            ORGAN_ID,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            latency_ms=float(latency_ms),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        pass
    return contract, effect


# ---------------------------------------------------------------------------
# Public dataclasses (frozen, JSON-serializable via .to_dict())
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScreenSpotBenchTask:
    """Single deterministic synthetic ScreenSpot-Pro-inspired benchmark task."""

    task_id: str
    category: str
    action: str
    resolution_preset: str
    monitor: MonitorDpiGeometry
    description: str
    target: GroundingTarget
    ax_nodes: tuple[AXNode, ...]
    ground_truth_bbox_px: tuple[int, int, int, int]
    ground_truth_roi: RoiNormMilli
    is_small_target: bool
    area_ratio: float
    sensitive_regions_px: tuple[tuple[int, int, int, int], ...]
    raster_size: tuple[int, int]
    raster_bbox_px: tuple[int, int, int, int]
    raster_sensitive_regions: tuple[tuple[int, int, int, int], ...]
    canvas_png: bytes
    canvas_bmp: bytes
    svg_descriptor: str
    canvas_sha256: str
    has_axtree: bool
    drag_dest_bbox_px: tuple[int, int, int, int] | None = None
    text_to_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "category": self.category,
            "action": self.action,
            "resolution_preset": self.resolution_preset,
            "monitor": {
                "monitor_id": self.monitor.monitor_id,
                "origin_x": self.monitor.origin_x,
                "origin_y": self.monitor.origin_y,
                "width_px": self.monitor.width_px,
                "height_px": self.monitor.height_px,
                "dpi_scale": float(self.monitor.dpi_scale),
            },
            "description": self.description,
            "target_id": self.target.target_id,
            "has_axtree": bool(self.has_axtree),
            "ax_node_count": len(self.ax_nodes),
            "ground_truth_bbox_px": list(self.ground_truth_bbox_px),
            "ground_truth_roi": list(self.ground_truth_roi.to_tuple()),
            "is_small_target": bool(self.is_small_target),
            "area_ratio": float(self.area_ratio),
            "sensitive_regions_px": [list(r) for r in self.sensitive_regions_px],
            "raster_size": list(self.raster_size),
            "raster_bbox_px": list(self.raster_bbox_px),
            "raster_sensitive_regions": [list(r) for r in self.raster_sensitive_regions],
            "canvas_sha256": self.canvas_sha256,
            "canvas_png_bytes": len(self.canvas_png),
            "canvas_bmp_bytes": len(self.canvas_bmp),
            "svg_bytes": len(self.svg_descriptor.encode("utf-8")),
            "drag_dest_bbox_px": (
                list(self.drag_dest_bbox_px) if self.drag_dest_bbox_px is not None else None
            ),
            "text_to_type": self.text_to_type,
        }


@dataclass(frozen=True)
class ScreenSpotTaskResult:
    """Evaluation outcome for a single :class:`ScreenSpotBenchTask`."""

    task_id: str
    category: str
    action: str
    resolution_preset: str
    dpi_scale: float
    is_small_target: bool
    area_ratio: float
    tier_used: str
    execution_kind: str
    hit_px: bool
    hit_roi: bool
    acc_at_box: bool
    predicted_point_px: tuple[int, int] | None
    predicted_roi: tuple[int, int, int, int] | None
    ground_truth_bbox_px: tuple[int, int, int, int]
    ground_truth_roi: tuple[int, int, int, int]
    l2_norm_milli: float
    latency_ms: float
    cost_usd_est: float
    baseline_hosted_cost_usd_est: float
    usd_saved_est: float
    demoted_to_zero_cost: bool
    redaction_verified: bool
    redacted_regions_count: int
    canvas_sha256: str
    jev_call_id: str | None = None
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "category": self.category,
            "action": self.action,
            "resolution_preset": self.resolution_preset,
            "dpi_scale": float(self.dpi_scale),
            "is_small_target": bool(self.is_small_target),
            "area_ratio": float(self.area_ratio),
            "tier_used": self.tier_used,
            "execution_kind": self.execution_kind,
            "hit_px": bool(self.hit_px),
            "hit_roi": bool(self.hit_roi),
            "acc_at_box": bool(self.acc_at_box),
            "predicted_point_px": (
                list(self.predicted_point_px) if self.predicted_point_px is not None else None
            ),
            "predicted_roi": list(self.predicted_roi) if self.predicted_roi is not None else None,
            "ground_truth_bbox_px": list(self.ground_truth_bbox_px),
            "ground_truth_roi": list(self.ground_truth_roi),
            "l2_norm_milli": float(self.l2_norm_milli),
            "latency_ms": float(self.latency_ms),
            "cost_usd_est": float(self.cost_usd_est),
            "baseline_hosted_cost_usd_est": float(self.baseline_hosted_cost_usd_est),
            "usd_saved_est": float(self.usd_saved_est),
            "demoted_to_zero_cost": bool(self.demoted_to_zero_cost),
            "redaction_verified": bool(self.redaction_verified),
            "redacted_regions_count": int(self.redacted_regions_count),
            "canvas_sha256": self.canvas_sha256,
            "jev_call_id": self.jev_call_id,
            "fallback_reason": self.fallback_reason,
        }


@dataclass(frozen=True)
class ScreenSpotBenchReport:
    """Aggregated benchmark report produced by :func:`run_screenspot_bench`."""

    schema_version: str
    suite: str
    suite_sha256: str
    report_sha256: str
    resolutions: tuple[str, ...]
    categories: tuple[str, ...]
    seed: int
    tasks_total: int
    acc_at_box: float
    l2_norm_milli_mean: float
    l2_norm_milli_p95: float
    small_target_count: int
    small_target_recall: float
    modality_demotion_rate: float
    total_cost_usd_est: float
    baseline_hosted_cost_usd_est: float
    usd_saved_est: float
    latency_p50_ms: float
    latency_p95_ms: float
    redaction_checks_passed: int
    redaction_checks_total: int
    execution_kind_counts: dict[str, int]
    tier_counts: dict[str, int]
    per_category: dict[str, dict[str, Any]]
    per_resolution: dict[str, dict[str, Any]]
    hosted_jev_model: str
    hosted_jev_endpoint: str
    tasks: tuple[ScreenSpotTaskResult, ...]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "suite": self.suite,
            "suite_sha256": self.suite_sha256,
            "report_sha256": self.report_sha256,
            "resolutions": list(self.resolutions),
            "categories": list(self.categories),
            "seed": int(self.seed),
            "tasks_total": int(self.tasks_total),
            "acc_at_box": float(self.acc_at_box),
            "l2_norm_milli_mean": float(self.l2_norm_milli_mean),
            "l2_norm_milli_p95": float(self.l2_norm_milli_p95),
            "small_target_count": int(self.small_target_count),
            "small_target_recall": float(self.small_target_recall),
            "modality_demotion_rate": float(self.modality_demotion_rate),
            "total_cost_usd_est": float(self.total_cost_usd_est),
            "baseline_hosted_cost_usd_est": float(self.baseline_hosted_cost_usd_est),
            "usd_saved_est": float(self.usd_saved_est),
            "latency_p50_ms": float(self.latency_p50_ms),
            "latency_p95_ms": float(self.latency_p95_ms),
            "redaction_checks_passed": int(self.redaction_checks_passed),
            "redaction_checks_total": int(self.redaction_checks_total),
            "execution_kind_counts": dict(self.execution_kind_counts),
            "tier_counts": dict(self.tier_counts),
            "per_category": {k: dict(v) for k, v in self.per_category.items()},
            "per_resolution": {k: dict(v) for k, v in self.per_resolution.items()},
            "hosted_jev_model": self.hosted_jev_model,
            "hosted_jev_endpoint": self.hosted_jev_endpoint,
            "tasks": [t.to_dict() for t in self.tasks],
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "ok": bool(self.ok),
        }


@dataclass(frozen=True)
class RegressionComparisonResult:
    """Anytime-valid Ville betting-martingale regression gate outcome."""

    decision: str
    e_value: float
    alpha: float
    threshold: float
    paired_tasks: int
    acc_delta: float
    small_target_delta: float
    latency_p95_delta_ms: float
    e_process_trace: tuple[float, ...]
    regressions_detected: int
    improvements_detected: int
    baseline_report_sha256: str
    candidate_report_sha256: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "e_value": float(self.e_value),
            "alpha": float(self.alpha),
            "threshold": float(self.threshold),
            "paired_tasks": int(self.paired_tasks),
            "acc_delta": float(self.acc_delta),
            "small_target_delta": float(self.small_target_delta),
            "latency_p95_delta_ms": float(self.latency_p95_delta_ms),
            "e_process_trace": list(self.e_process_trace),
            "regressions_detected": int(self.regressions_detected),
            "improvements_detected": int(self.improvements_detected),
            "baseline_report_sha256": self.baseline_report_sha256,
            "candidate_report_sha256": self.candidate_report_sha256,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
        }


@dataclass(frozen=True)
class DpiMatrixResult:
    """Multi-DPI coordinate round-trip & grounding spread report."""

    scales: tuple[str, ...]
    entries: tuple[dict[str, Any], ...]
    max_round_trip_px_error: int
    max_round_trip_milli_error: int
    acc_at_box_by_preset: dict[str, float]
    acc_at_box_spread: float
    round_trip_all_bounded: bool
    report_sha256: str
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "scales": list(self.scales),
            "entries": [dict(e) for e in self.entries],
            "max_round_trip_px_error": int(self.max_round_trip_px_error),
            "max_round_trip_milli_error": int(self.max_round_trip_milli_error),
            "acc_at_box_by_preset": dict(self.acc_at_box_by_preset),
            "acc_at_box_spread": float(self.acc_at_box_spread),
            "round_trip_all_bounded": bool(self.round_trip_all_bounded),
            "report_sha256": self.report_sha256,
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "ok": bool(self.ok),
        }


# ---------------------------------------------------------------------------
# Pure-stdlib image encoders & geometry / hashing helpers
# ---------------------------------------------------------------------------


def encode_bmp_24(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Encode packed 8-bit RGB bytes into an uncompressed 24-bit bottom-up BMP.

    Rows are BGR-ordered and padded to 4-byte boundaries, compatible with
    ``fractalpus.ghost_hands.grounding_cascade.decode_image_rgb``.
    """
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid BMP dimensions: {width}x{height}")
    expected = width * height * 3
    if len(rgb_bytes) != expected:
        raise ValueError(f"Expected {expected} RGB bytes for {width}x{height}, got {len(rgb_bytes)}")

    row_stride = ((width * 3) + 3) & ~3
    pixel_array_size = row_stride * height
    pixel_offset = 54
    file_size = pixel_offset + pixel_array_size

    file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, pixel_offset)
    dib_header = struct.pack(
        "<IIIHHIIIIII",
        40,  # BITMAPINFOHEADER size
        width,
        height,  # positive => bottom-up
        1,  # planes
        24,  # bpp
        0,  # BI_RGB uncompressed
        pixel_array_size,
        2835,  # ~72 DPI X
        2835,  # ~72 DPI Y
        0,
        0,
    )

    out = bytearray(file_size)
    out[0:14] = file_header
    out[14:54] = dib_header

    src_stride = width * 3
    for y in range(height):
        src_row_start = (height - 1 - y) * src_stride
        dst_row_start = pixel_offset + y * row_stride
        dst_pos = dst_row_start
        for x in range(width):
            s = src_row_start + x * 3
            out[dst_pos] = rgb_bytes[s + 2]  # B
            out[dst_pos + 1] = rgb_bytes[s + 1]  # G
            out[dst_pos + 2] = rgb_bytes[s]  # R
            dst_pos += 3

    return bytes(out)


def build_svg_scene_descriptor(
    width: int,
    height: int,
    elements: Sequence[dict[str, Any]],
    *,
    sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
) -> str:
    """Build a valid escaped SVG XML descriptor of a synthetic UI scene."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid SVG dimensions: {width}x{height}")

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{int(width)}" '
        f'height="{int(height)}" viewBox="0 0 {int(width)} {int(height)}">'
    ]
    for el in elements:
        x, y, w, h = el.get("bbox", (0, 0, 1, 1))
        fill = el.get("fill", (45, 55, 72))
        fill_hex = f"#{int(fill[0]) & 0xFF:02x}{int(fill[1]) & 0xFF:02x}{int(fill[2]) & 0xFF:02x}"
        el_id = xml_escape(str(el.get("id", "elem")))
        role = xml_escape(str(el.get("role", "control")))
        label = xml_escape(str(el.get("label", "")))
        is_target = "true" if el.get("is_target") else "false"
        parts.append(
            f'  <rect id="{el_id}" x="{int(x)}" y="{int(y)}" width="{int(w)}" '
            f'height="{int(h)}" fill="{fill_hex}" data-role="{role}" '
            f'data-label="{label}" data-target="{is_target}" />'
        )
    for idx, region in enumerate(sensitive_regions):
        rx, ry, rw, rh = region
        parts.append(
            f'  <rect id="sensitive_{idx}" x="{int(rx)}" y="{int(ry)}" '
            f'width="{int(rw)}" height="{int(rh)}" fill="#eb4034" '
            f'data-sensitive="true" />'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def compute_percentile(values: Sequence[float], pct: float) -> float:
    """Compute a linear-interpolated percentile in ``[0, 100]`` over ``values``."""
    if not values:
        return 0.0
    p = max(0.0, min(100.0, float(pct)))
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (p / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def point_in_bbox(
    point: tuple[int, int] | None,
    bbox_xywh: tuple[int, int, int, int],
) -> bool:
    """Return True iff ``point`` lies inside half-open ``bbox_xywh``."""
    if point is None:
        return False
    px, py = int(point[0]), int(point[1])
    x, y, w, h = (int(bbox_xywh[0]), int(bbox_xywh[1]), int(bbox_xywh[2]), int(bbox_xywh[3]))
    if w <= 0 or h <= 0:
        return False
    return x <= px < x + w and y <= py < y + h


def point_in_roi(
    point_milli: tuple[int, int] | None,
    roi: RoiNormMilli,
) -> bool:
    """Return True iff ``point_milli`` lies inside half-open ``roi`` bounds."""
    if point_milli is None:
        return False
    mx, my = int(point_milli[0]), int(point_milli[1])
    x_ok = (roi.x0 <= mx <= roi.x1) if roi.x1 == 1000 else (roi.x0 <= mx < roi.x1)
    y_ok = (roi.y0 <= my <= roi.y1) if roi.y1 == 1000 else (roi.y0 <= my < roi.y1)
    return x_ok and y_ok


def compute_l2_norm_milli(
    pred_center_milli: tuple[int, int] | None,
    gt_roi: RoiNormMilli,
) -> float:
    """Compute Euclidean distance in ``[0..1000]`` milli space to ``gt_roi.center``."""
    if pred_center_milli is None:
        return round(math.hypot(1000.0, 1000.0), 4)
    gx, gy = gt_roi.center
    dx = float(pred_center_milli[0]) - float(gx)
    dy = float(pred_center_milli[1]) - float(gy)
    return round(math.hypot(dx, dy), 4)


def _canonical_json_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def compute_suite_sha256(tasks: Sequence[ScreenSpotBenchTask]) -> str:
    """Compute deterministic SHA-256 digest of a benchmark task suite."""
    summary = [
        {
            "task_id": t.task_id,
            "category": t.category,
            "action": t.action,
            "resolution_preset": t.resolution_preset,
            "ground_truth_bbox_px": list(t.ground_truth_bbox_px),
            "ground_truth_roi": list(t.ground_truth_roi.to_tuple()),
            "has_axtree": bool(t.has_axtree),
            "canvas_sha256": t.canvas_sha256,
        }
        for t in tasks
    ]
    return _canonical_json_sha256(summary)


_VOLATILE_REPORT_HASH_KEYS: frozenset[str] = frozenset(
    {
        "report_sha256",
        "latency_ms",
        "latency_p50_ms",
        "latency_p95_ms",
        "decision_contract",
        "decision_effect",
    }
)


def _strip_volatile_hash_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _strip_volatile_hash_keys(v)
            for k, v in value.items()
            if str(k) not in _VOLATILE_REPORT_HASH_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_strip_volatile_hash_keys(item) for item in value]
    return value


def compute_report_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical JSON SHA-256 digest excluding volatile timing/envelope fields.

    Recursively omits ``report_sha256``, ``latency_ms``, ``latency_p50_ms``,
    ``latency_p95_ms``, ``decision_contract``, and ``decision_effect`` so
    identical back-to-back runs yield the exact same digest while remaining
    tamper-sensitive across all accuracy, task, tier, cost, and redaction fields.
    """
    return _canonical_json_sha256(_strip_volatile_hash_keys(payload))


# ---------------------------------------------------------------------------
# Pure-stdlib synthetic canvas rendering
# ---------------------------------------------------------------------------


def _fill_rect_rgb(
    buf: bytearray,
    img_w: int,
    img_h: int,
    x: int,
    y: int,
    w: int,
    h: int,
    rgb: tuple[int, int, int],
) -> None:
    x0 = max(0, min(img_w, int(x)))
    y0 = max(0, min(img_h, int(y)))
    x1 = max(0, min(img_w, int(x + w)))
    y1 = max(0, min(img_h, int(y + h)))
    if x1 <= x0 or y1 <= y0:
        return
    stride = img_w * 3
    row = bytes((rgb[0] & 0xFF, rgb[1] & 0xFF, rgb[2] & 0xFF)) * (x1 - x0)
    span_len = len(row)
    for py in range(y0, y1):
        off = py * stride + x0 * 3
        buf[off : off + span_len] = row


def _draw_border_rgb(
    buf: bytearray,
    img_w: int,
    img_h: int,
    x: int,
    y: int,
    w: int,
    h: int,
    rgb: tuple[int, int, int],
    thickness: int = 1,
) -> None:
    t = max(1, min(thickness, max(1, min(w, h) // 2)))
    _fill_rect_rgb(buf, img_w, img_h, x, y, w, t, rgb)
    _fill_rect_rgb(buf, img_w, img_h, x, y + h - t, w, t, rgb)
    _fill_rect_rgb(buf, img_w, img_h, x, y, t, h, rgb)
    _fill_rect_rgb(buf, img_w, img_h, x + w - t, y, t, h, rgb)


def _draw_target_pattern(
    buf: bytearray,
    img_w: int,
    img_h: int,
    bbox: tuple[int, int, int, int],
    accent_rgb: tuple[int, int, int],
    variant: int,
) -> None:
    """Paint a crisp asymmetric glyph inside ``bbox`` for stable 64-bit dHash."""
    x, y, w, h = bbox
    _fill_rect_rgb(buf, img_w, img_h, x, y, w, h, (240, 244, 248))
    _draw_border_rgb(buf, img_w, img_h, x, y, w, h, accent_rgb, thickness=1)
    if w >= 6 and h >= 6:
        inner_x = x + max(1, w // 5)
        inner_y = y + max(1, h // 5)
        inner_w = max(2, w // 2)
        inner_h = max(2, h // 2)
        if variant % 4 == 0:
            _fill_rect_rgb(buf, img_w, img_h, inner_x, inner_y, inner_w, inner_h, accent_rgb)
            _fill_rect_rgb(
                buf,
                img_w,
                img_h,
                x + w - max(2, w // 3),
                y + h - max(2, h // 3),
                max(1, w // 4),
                max(1, h // 4),
                (20, 28, 38),
            )
        elif variant % 4 == 1:
            _fill_rect_rgb(buf, img_w, img_h, x + 2, inner_y, max(2, w - 4), max(2, h // 4), accent_rgb)
            _fill_rect_rgb(
                buf, img_w, img_h, inner_x, y + h // 2, max(2, w // 3), max(2, h // 3), (30, 41, 59)
            )
        elif variant % 4 == 2:
            _fill_rect_rgb(
                buf, img_w, img_h, x + w // 2, y + 2, max(2, w // 3), max(2, h - 4), accent_rgb
            )
            _fill_rect_rgb(
                buf, img_w, img_h, x + 2, y + h // 3, max(2, w // 3), max(2, h // 4), (15, 23, 42)
            )
        else:
            _fill_rect_rgb(
                buf, img_w, img_h, x + 2, y + 2, max(2, w // 3), max(2, h // 3), (15, 23, 42)
            )
            _fill_rect_rgb(
                buf,
                img_w,
                img_h,
                x + w // 2,
                y + h // 2,
                max(2, w // 2 - 1),
                max(2, h // 2 - 1),
                accent_rgb,
            )


def _frac_box_to_px(
    frac: tuple[float, float, float, float],
    width: int,
    height: int,
    *,
    min_side: int = 8,
) -> tuple[int, int, int, int]:
    fx, fy, fw, fh = frac
    bw = max(min_side, min(width - 4, int(round(fw * width))))
    bh = max(min_side, min(height - 4, int(round(fh * height))))
    bx = max(2, min(width - bw - 2, int(round(fx * width))))
    by = max(2, min(height - bh - 2, int(round(fy * height))))
    return (bx, by, bw, bh)


def _compute_raster_size(
    monitor: MonitorDpiGeometry,
    *,
    max_raster_width: int = 480,
    full_resolution: bool = False,
) -> tuple[int, int]:
    if full_resolution or monitor.width_px <= max_raster_width:
        return (monitor.width_px, monitor.height_px)
    rw = max(160, int(max_raster_width))
    rh = max(90, int(round(monitor.height_px * (rw / monitor.width_px))))
    return (rw, rh)


def _estimate_baseline_hosted_cost_usd(monitor: MonitorDpiGeometry) -> float:
    """Estimate single-call hosted Jev Vision cost for full native monitor pixels."""
    img_tokens = max(1, math.ceil((monitor.width_px * monitor.height_px) / 160.0) + 180)
    return float(estimate_hosted_jev_cost_usd(img_tokens, 0) or 0.0)


def _estimate_tokens_for_image(width: int, height: int, text_tokens: int = 180) -> int:
    return max(1, math.ceil((width * height) / 160.0) + max(0, int(text_tokens)))


def _task_templates(category: str, suite: str) -> list[dict[str, Any]]:
    """Return deterministic UI task templates for ``category`` and ``suite``."""
    base_templates: dict[str, list[dict[str, Any]]] = {
        "ide": [
            {
                "slug": "run_button",
                "action": "click",
                "description": "Click the primary Run button in the IDE top toolbar",
                "role": "button",
                "name": "Run",
                "structural_path": "window/toolbar/run",
                "has_axtree": True,
                "target_frac": (0.70, 0.04, 0.10, 0.06),
                "accent": (34, 197, 94),
                "sensitive_fracs": [(0.04, 0.80, 0.16, 0.10)],
                "distractors": [
                    (0.05, 0.04, 0.12, 0.06, (59, 130, 246), "Explorer"),
                    (0.22, 0.04, 0.12, 0.06, (100, 116, 139), "Search"),
                    (0.05, 0.22, 0.18, 0.45, (51, 65, 85), "Sidebar"),
                ],
                "variant": 0,
            },
            {
                "slug": "breakpoint_pin",
                "action": "click",
                "description": "Toggle the tiny gutter breakpoint pin icon (small target, visual only)",
                "role": "icon",
                "name": "BreakpointPin",
                "structural_path": "",
                "has_axtree": False,
                "target_frac": (0.28, 0.40, 0.045, 0.07),
                "accent": (220, 38, 38),
                "sensitive_fracs": [(0.74, 0.78, 0.18, 0.12)],
                "distractors": [
                    (0.05, 0.22, 0.16, 0.40, (51, 65, 85), "FileTree"),
                    (0.55, 0.18, 0.30, 0.16, (71, 85, 105), "EditorTab"),
                ],
                "variant": 1,
            },
        ],
        "cad": [
            {
                "slug": "snap_pin",
                "action": "click",
                "description": "Click the small CAD grid snap pin on the zero-AXTree viewport",
                "role": "icon",
                "name": "GridSnap",
                "structural_path": "",
                "has_axtree": False,
                "target_frac": (0.84, 0.14, 0.045, 0.075),
                "accent": (245, 158, 11),
                "sensitive_fracs": [(0.04, 0.78, 0.18, 0.12)],
                "distractors": [
                    (0.20, 0.28, 0.34, 0.26, (56, 189, 248), "ViewportMesh"),
                    (0.04, 0.14, 0.10, 0.35, (71, 85, 105), "LayerStack"),
                ],
                "variant": 2,
            },
            {
                "slug": "extrude_handle",
                "action": "drag",
                "description": "Drag the CAD extrude gizmo handle to resize the solid block",
                "role": "handle",
                "name": "ExtrudeHandle",
                "structural_path": "",
                "has_axtree": False,
                "target_frac": (0.58, 0.50, 0.05, 0.08),
                "drag_dest_frac": (0.72, 0.34, 0.05, 0.08),
                "accent": (168, 85, 247),
                "sensitive_fracs": [(0.04, 0.80, 0.14, 0.10)],
                "distractors": [
                    (0.18, 0.18, 0.22, 0.24, (71, 85, 105), "OrthoView"),
                    (0.76, 0.62, 0.18, 0.18, (51, 65, 85), "Inspector"),
                ],
                "variant": 3,
            },
        ],
        "browser": [
            {
                "slug": "search_input",
                "action": "type",
                "description": "Focus the browser address/search input and type a query",
                "role": "textbox",
                "name": "AddressBar",
                "structural_path": "window/chrome/addressbar",
                "has_axtree": True,
                "target_frac": (0.24, 0.06, 0.42, 0.075),
                "text_to_type": "https://example.invalid/docs",
                "accent": (14, 165, 233),
                "sensitive_fracs": [(0.74, 0.78, 0.20, 0.12)],
                "distractors": [
                    (0.04, 0.06, 0.12, 0.075, (71, 85, 105), "NavButtons"),
                    (0.12, 0.30, 0.50, 0.30, (51, 65, 85), "ContentCard"),
                ],
                "variant": 0,
            },
            {
                "slug": "tab_close_icon",
                "action": "click",
                "description": "Click the small browser tab close icon without AXTree metadata",
                "role": "icon",
                "name": "CloseTab",
                "structural_path": "",
                "has_axtree": False,
                "target_frac": (0.42, 0.05, 0.042, 0.072),
                "accent": (244, 63, 94),
                "sensitive_fracs": [(0.05, 0.76, 0.22, 0.14)],
                "distractors": [
                    (0.06, 0.24, 0.28, 0.30, (71, 85, 105), "FeedPanel"),
                    (0.62, 0.24, 0.28, 0.30, (51, 65, 85), "SideWidget"),
                ],
                "variant": 1,
            },
        ],
        "dialog": [
            {
                "slug": "confirm_ok",
                "action": "click",
                "description": "Click Confirm in the security settings dialog (sensitive fields redacted)",
                "role": "button",
                "name": "Confirm",
                "structural_path": "dialog/footer/confirm",
                "has_axtree": True,
                "target_frac": (0.58, 0.72, 0.12, 0.085),
                "accent": (16, 185, 129),
                "sensitive_fracs": [(0.24, 0.36, 0.52, 0.12)],
                "distractors": [
                    (0.24, 0.72, 0.14, 0.085, (100, 116, 139), "Cancel"),
                    (0.24, 0.18, 0.42, 0.10, (51, 65, 85), "Header"),
                ],
                "variant": 2,
            },
            {
                "slug": "dismiss_badge",
                "action": "click",
                "description": "Click the small modal dismiss icon with redaction over API token field",
                "role": "icon",
                "name": "Dismiss",
                "structural_path": "",
                "has_axtree": False,
                "target_frac": (0.76, 0.18, 0.045, 0.075),
                "accent": (239, 68, 68),
                "sensitive_fracs": [(0.22, 0.42, 0.54, 0.14)],
                "distractors": [
                    (0.22, 0.70, 0.22, 0.10, (71, 85, 105), "SecondaryAction"),
                ],
                "variant": 3,
            },
        ],
    }

    items = list(base_templates[category])
    if suite == "compact":
        # Pick 1 representative visual/small task per category for fast runs.
        return [items[1]] if category in ("ide", "cad", "browser") else [items[0]]
    if suite == "small-targets":
        # Keep only the small-target templates (area_ratio < 0.01).
        return [items[1]]
    return items


def _resolve_resolutions(
    resolutions: Sequence[str] | None,
    suite: str,
) -> tuple[str, ...]:
    if resolutions:
        return tuple(str(r) for r in resolutions)
    if suite == "compact":
        return ("1080p",)
    if suite == "small-targets":
        return ("1080p", "4K_200")
    return tuple(RESOLUTION_MATRIX.keys())


def _resolve_categories(categories: Sequence[str] | None) -> tuple[str, ...]:
    if not categories:
        return CATEGORIES
    out: list[str] = []
    for c in categories:
        name = str(c).strip().lower()
        if name not in CATEGORIES:
            raise ValueError(f"Unsupported category {c!r}; expected one of {CATEGORIES}")
        out.append(name)
    return tuple(out)


def _lookup_monitor(preset: str) -> MonitorDpiGeometry:
    if preset in RESOLUTION_MATRIX:
        return RESOLUTION_MATRIX[preset]
    try:
        scale = float(preset)
    except ValueError as exc:
        raise ValueError(
            f"Unknown resolution preset or DPI scale {preset!r}; expected one of "
            f"{tuple(RESOLUTION_MATRIX.keys())} or a positive float scale"
        ) from exc
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError(f"DPI scale must be finite and > 0, got {preset!r}")
    for known_key, geom in RESOLUTION_MATRIX.items():
        if math.isclose(geom.dpi_scale, scale, rel_tol=1e-9, abs_tol=1e-9):
            return geom
    return MonitorDpiGeometry(
        monitor_id=f"scale_{scale:g}",
        origin_x=0,
        origin_y=0,
        width_px=max(640, int(round(1920 * scale))),
        height_px=max(360, int(round(1080 * scale))),
        dpi_scale=scale,
    )


# ---------------------------------------------------------------------------
# Public API: Suite builder
# ---------------------------------------------------------------------------


def build_synthetic_task_suite(
    *,
    suite: str = "default",
    resolutions: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    seed: int = 2086,
    max_raster_width: int = 480,
    full_resolution: bool = False,
) -> tuple[ScreenSpotBenchTask, ...]:
    """Generate a deterministic suite of synthetic ScreenSpot-Pro-inspired tasks."""
    if suite not in DEFAULT_SUITES:
        raise ValueError(f"Unsupported suite {suite!r}; expected one of {DEFAULT_SUITES}")
    res_list = _resolve_resolutions(resolutions, suite)
    cat_list = _resolve_categories(categories)
    rng = random.Random(int(seed))

    bg_by_category: dict[str, tuple[int, int, int]] = {
        "ide": (24, 28, 36),
        "cad": (20, 24, 30),
        "browser": (28, 34, 44),
        "dialog": (32, 36, 46),
    }

    tasks: list[ScreenSpotBenchTask] = []
    for res_key in res_list:
        monitor = _lookup_monitor(res_key)
        rw, rh = _compute_raster_size(
            monitor,
            max_raster_width=max_raster_width,
            full_resolution=full_resolution,
        )
        screen_area = float(monitor.width_px * monitor.height_px)

        for cat in cat_list:
            bg_base = bg_by_category[cat]
            jitter = rng.randint(-3, 3)
            bg_rgb = (
                max(0, min(255, bg_base[0] + jitter)),
                max(0, min(255, bg_base[1] + jitter)),
                max(0, min(255, bg_base[2] + jitter)),
            )
            for tpl in _task_templates(cat, suite):
                task_id = f"{suite}:{cat}:{tpl['slug']}:{res_key}"
                gt_bbox_px = _frac_box_to_px(
                    tpl["target_frac"],
                    monitor.width_px,
                    monitor.height_px,
                    min_side=16,
                )
                raster_bbox_px = _frac_box_to_px(
                    tpl["target_frac"],
                    rw,
                    rh,
                    min_side=10,
                )
                gt_roi = px_box_to_roi_norm_milli(
                    gt_bbox_px, monitor, space="physical", box_format="xywh"
                )
                area_ratio = round((gt_bbox_px[2] * gt_bbox_px[3]) / screen_area, 6)
                is_small = area_ratio < SMALL_TARGET_AREA_RATIO

                sensitive_px: list[tuple[int, int, int, int]] = []
                raster_sensitive: list[tuple[int, int, int, int]] = []
                for sfrac in tpl.get("sensitive_fracs", ()):
                    sensitive_px.append(
                        _frac_box_to_px(sfrac, monitor.width_px, monitor.height_px, min_side=16)
                    )
                    raster_sensitive.append(_frac_box_to_px(sfrac, rw, rh, min_side=10))

                drag_dest_px: tuple[int, int, int, int] | None = None
                if "drag_dest_frac" in tpl:
                    drag_dest_px = _frac_box_to_px(
                        tpl["drag_dest_frac"], monitor.width_px, monitor.height_px, min_side=16
                    )

                # Render raster RGB canvas (pure stdlib).
                buf = bytearray(bytes(bg_rgb) * (rw * rh))
                svg_elements: list[dict[str, Any]] = []

                for d_idx, (dfx, dfy, dfw, dfh, dfill, dlabel) in enumerate(tpl.get("distractors", ())):
                    dr = _frac_box_to_px((dfx, dfy, dfw, dfh), rw, rh, min_side=8)
                    _fill_rect_rgb(buf, rw, rh, dr[0], dr[1], dr[2], dr[3], dfill)
                    _draw_border_rgb(buf, rw, rh, dr[0], dr[1], dr[2], dr[3], (148, 163, 184), 1)
                    d_mon = _frac_box_to_px(
                        (dfx, dfy, dfw, dfh), monitor.width_px, monitor.height_px, min_side=12
                    )
                    svg_elements.append(
                        {
                            "id": f"distractor_{d_idx}",
                            "bbox": d_mon,
                            "fill": dfill,
                            "role": "panel",
                            "label": dlabel,
                            "is_target": False,
                        }
                    )

                # Paint bright non-black sensitive regions so #000000 redaction is genuinely tested.
                for sr in raster_sensitive:
                    _fill_rect_rgb(buf, rw, rh, sr[0], sr[1], sr[2], sr[3], (235, 64, 52))
                    _draw_border_rgb(buf, rw, rh, sr[0], sr[1], sr[2], sr[3], (245, 190, 40), 1)

                # Paint target widget with crisp asymmetric glyph pattern.
                _draw_target_pattern(
                    buf,
                    rw,
                    rh,
                    raster_bbox_px,
                    tpl["accent"],
                    variant=int(tpl.get("variant", 0)),
                )
                svg_elements.append(
                    {
                        "id": tpl["slug"],
                        "bbox": gt_bbox_px,
                        "fill": tpl["accent"],
                        "role": tpl["role"],
                        "label": tpl["name"],
                        "is_target": True,
                    }
                )

                rgb_bytes = bytes(buf)
                canvas_png = encode_png_rgb(rw, rh, rgb_bytes)
                canvas_bmp = encode_bmp_24(rw, rh, rgb_bytes)
                canvas_sha256 = hashlib.sha256(canvas_png).hexdigest()
                svg_descriptor = build_svg_scene_descriptor(
                    monitor.width_px,
                    monitor.height_px,
                    svg_elements,
                    sensitive_regions=sensitive_px,
                )

                # Compute expected 64-bit dHash directly from the rendered target crop.
                target_crop_png = crop_png_bytes(canvas_png, raster_bbox_px, force_stdlib=True)
                expected_dhash = int(compute_dhash_64(target_crop_png, force_stdlib=True), 16)
                anchor_x = (raster_bbox_px[0] + raster_bbox_px[2] / 2.0) / float(rw)
                anchor_y = (raster_bbox_px[1] + raster_bbox_px[3] / 2.0) / float(rh)

                has_axtree = bool(tpl["has_axtree"])
                ax_nodes: tuple[AXNode, ...] = ()
                if has_axtree:
                    ax_nodes = (
                        AXNode(
                            node_id=f"ax_{tpl['slug']}",
                            role=tpl["role"],
                            name=tpl["name"],
                            structural_path=tpl["structural_path"],
                            bbox=raster_bbox_px,
                            enabled=True,
                        ),
                    )

                target = GroundingTarget(
                    target_id=task_id,
                    role=tpl["role"],
                    name=tpl["name"],
                    structural_path=tpl["structural_path"],
                    expected_bbox=raster_bbox_px,
                    expected_dhash=expected_dhash,
                    relative_anchor=(round(anchor_x, 4), round(anchor_y, 4)),
                    visual_hint=tpl["description"],
                    sensitive_regions=tuple(raster_sensitive),
                )

                tasks.append(
                    ScreenSpotBenchTask(
                        task_id=task_id,
                        category=cat,
                        action=str(tpl["action"]),
                        resolution_preset=res_key,
                        monitor=monitor,
                        description=str(tpl["description"]),
                        target=target,
                        ax_nodes=ax_nodes,
                        ground_truth_bbox_px=gt_bbox_px,
                        ground_truth_roi=gt_roi,
                        is_small_target=is_small,
                        area_ratio=area_ratio,
                        sensitive_regions_px=tuple(sensitive_px),
                        raster_size=(rw, rh),
                        raster_bbox_px=raster_bbox_px,
                        raster_sensitive_regions=tuple(raster_sensitive),
                        canvas_png=canvas_png,
                        canvas_bmp=canvas_bmp,
                        svg_descriptor=svg_descriptor,
                        canvas_sha256=canvas_sha256,
                        has_axtree=has_axtree,
                        drag_dest_bbox_px=drag_dest_px,
                        text_to_type=tpl.get("text_to_type"),
                    )
                )

    return tuple(tasks)


# ---------------------------------------------------------------------------
# Default evaluator reusing TieredGroundingCascade + #000000 privacy rail
# ---------------------------------------------------------------------------


def _raster_point_to_monitor_px(
    point: tuple[int, int] | None,
    raster_size: tuple[int, int],
    monitor: MonitorDpiGeometry,
) -> tuple[int, int] | None:
    if point is None:
        return None
    rw, rh = max(1, int(raster_size[0])), max(1, int(raster_size[1]))
    rx, ry = float(point[0]), float(point[1])
    mx = int(round((rx * monitor.width_px) / rw))
    my = int(round((ry * monitor.height_px) / rh))
    mx = max(monitor.origin_x, min(monitor.origin_x + monitor.width_px - 1, mx))
    my = max(monitor.origin_y, min(monitor.origin_y + monitor.height_px - 1, my))
    return (mx, my)


def _raster_bbox_to_monitor_px(
    bbox: tuple[int, int, int, int] | None,
    raster_size: tuple[int, int],
    monitor: MonitorDpiGeometry,
) -> tuple[int, int, int, int] | None:
    if bbox is None:
        return None
    rw, rh = max(1, int(raster_size[0])), max(1, int(raster_size[1]))
    x, y, w, h = bbox
    x0 = int(round((x * monitor.width_px) / rw))
    y0 = int(round((y * monitor.height_px) / rh))
    x1 = int(round(((x + max(1, w)) * monitor.width_px) / rw))
    y1 = int(round(((y + max(1, h)) * monitor.height_px) / rh))
    x0 = max(monitor.origin_x, min(monitor.origin_x + monitor.width_px - 1, x0))
    y0 = max(monitor.origin_y, min(monitor.origin_y + monitor.height_px - 1, y0))
    x1 = max(x0 + 1, min(monitor.origin_x + monitor.width_px, x1))
    y1 = max(y0 + 1, min(monitor.origin_y + monitor.height_px, y1))
    return (x0, y0, x1 - x0, y1 - y0)


def _evaluate_task_default(
    task: ScreenSpotBenchTask,
    cascade: TieredGroundingCascade,
    gta1_judge: Gta1GroundingJudge | None,
) -> ScreenSpotTaskResult:
    t0 = time.perf_counter()

    # Mandatory Hard Privacy Rail: redact sensitive regions to #000000 BEFORE any visual call.
    redacted_png = task.canvas_png
    redacted_count = 0
    redaction_verified = True
    if task.raster_sensitive_regions:
        redacted_png, redacted_count = redact_png_regions(
            task.canvas_png,
            task.raster_sensitive_regions,
            fill_rgb=(0, 0, 0),
            force_stdlib=True,
        )
        redaction_verified = verify_redacted_regions_black(
            redacted_png,
            task.raster_sensitive_regions,
        )

    # Clear target.sensitive_regions when passing already-redacted image? Keep them attached
    # so downstream Tier 1.5/2 remain safe, while preserving redacted_count.
    receipt = cascade.ground(
        task.target,
        ax_nodes=task.ax_nodes if task.has_axtree else None,
        image_bytes=redacted_png,
    )

    tier_used = receipt.tier_used
    exec_kind = receipt.execution_kind
    pred_center_raster = receipt.center
    pred_bbox_raster = receipt.bbox
    fallback_reason = receipt.fallback_reason
    jev_call_id = receipt.jev_call_id
    cost_usd = float(receipt.cost_usd_est)

    # Optional GTA1 K-candidate disambiguation hook when explicitly supplied.
    if not receipt.hit and gta1_judge is not None and exec_kind != EXECUTION_KIND_HOSTED_JEV:
        regions = parse_dense_ui_regions(redacted_png, min_box_px=6, edge_threshold=28)
        candidates = [
            Gta1Candidate(
                candidate_id=r.region_id,
                bbox_px=r.bbox,
                label=r.kind_hint,
                source_tier=TIER_1_VISUAL_LOCAL,
                prior_score=round(0.6 * r.contrast_score + 0.4 * r.edge_density, 4),
            )
            for r in regions[:3]
        ]
        if candidates:
            judge_res = gta1_judge.judge(
                task.description,
                candidates,
                image_bytes=redacted_png,
                sensitive_regions=task.raster_sensitive_regions or None,
                monitor=task.monitor,
            )
            exec_kind = judge_res.execution_kind
            jev_call_id = judge_res.jev_call_id or jev_call_id
            cost_usd = float(judge_res.cost_usd_est)
            fallback_reason = judge_res.reason
            if judge_res.selected_candidate is not None and not judge_res.abstained:
                bx, by, bw, bh = judge_res.selected_candidate.bbox_px
                pred_bbox_raster = judge_res.selected_candidate.bbox_px
                pred_center_raster = (bx + bw // 2, by + bh // 2)

    # Fail closed honestly if Tier 2 ran without a hosted Jev handler/key.
    if (
        tier_used == TIER_2_HOSTED_JEV
        and not receipt.hit
        and exec_kind != EXECUTION_KIND_HOSTED_JEV
    ):
        exec_kind = EXECUTION_KIND_FAIL_CLOSED
        cost_usd = 0.0

    pred_point_px = _raster_point_to_monitor_px(pred_center_raster, task.raster_size, task.monitor)
    pred_bbox_px = _raster_bbox_to_monitor_px(pred_bbox_raster, task.raster_size, task.monitor)

    pred_roi_obj: RoiNormMilli | None = None
    pred_center_milli: tuple[int, int] | None = None
    if pred_bbox_px is not None:
        pred_roi_obj = px_box_to_roi_norm_milli(
            pred_bbox_px, task.monitor, space="physical", box_format="xywh"
        )
    if pred_point_px is not None:
        point_box = (pred_point_px[0], pred_point_px[1], 1, 1)
        pt_roi = px_box_to_roi_norm_milli(
            point_box, task.monitor, space="physical", box_format="xywh"
        )
        pred_center_milli = (pt_roi.x0, pt_roi.y0)

    hit_px = point_in_bbox(pred_point_px, task.ground_truth_bbox_px)
    hit_roi = point_in_roi(pred_center_milli, task.ground_truth_roi)
    acc_at_box = bool(hit_px and hit_roi)
    l2_milli = compute_l2_norm_milli(pred_center_milli, task.ground_truth_roi)

    baseline_cost = _estimate_baseline_hosted_cost_usd(task.monitor)
    usd_saved = round(max(0.0, baseline_cost - cost_usd), 10)
    # ``demoted_to_zero_cost`` / ``modality_demotion_rate`` measures tasks resolved at
    # $0 via ANY local tier (``tier0_axtree``, ``tier1_visual_local``, or
    # ``tier1_5_som_zoom``) without escalating to hosted Jev Vision.
    demoted_to_zero = bool(
        exec_kind == EXECUTION_KIND_LOCAL
        and tier_used in (TIER_0_AXTREE, TIER_1_VISUAL_LOCAL, TIER_1_5_SOM_ZOOM)
        and cost_usd == 0.0
    )

    latency_ms = round(max(receipt.latency_ms, (time.perf_counter() - t0) * 1000.0), 4)
    return ScreenSpotTaskResult(
        task_id=task.task_id,
        category=task.category,
        action=task.action,
        resolution_preset=task.resolution_preset,
        dpi_scale=float(task.monitor.dpi_scale),
        is_small_target=task.is_small_target,
        area_ratio=task.area_ratio,
        tier_used=tier_used,
        execution_kind=exec_kind,
        hit_px=hit_px,
        hit_roi=hit_roi,
        acc_at_box=acc_at_box,
        predicted_point_px=pred_point_px,
        predicted_roi=pred_roi_obj.to_tuple() if pred_roi_obj is not None else None,
        ground_truth_bbox_px=task.ground_truth_bbox_px,
        ground_truth_roi=task.ground_truth_roi.to_tuple(),
        l2_norm_milli=l2_milli,
        latency_ms=latency_ms,
        cost_usd_est=round(cost_usd, 10),
        baseline_hosted_cost_usd_est=round(baseline_cost, 10),
        usd_saved_est=usd_saved,
        demoted_to_zero_cost=demoted_to_zero,
        redaction_verified=redaction_verified,
        redacted_regions_count=max(redacted_count, receipt.redacted_regions_count),
        canvas_sha256=task.canvas_sha256,
        jev_call_id=jev_call_id,
        fallback_reason=fallback_reason,
    )


# ---------------------------------------------------------------------------
# Public API: Benchmark runner
# ---------------------------------------------------------------------------


def _aggregate_group(results: Sequence[ScreenSpotTaskResult]) -> dict[str, Any]:
    total = len(results)
    if total == 0:
        return {
            "tasks_total": 0,
            "acc_at_box": 0.0,
            "small_target_count": 0,
            "small_target_recall": 0.0,
            "l2_norm_milli_mean": 0.0,
            "modality_demotion_rate": 0.0,
            "latency_p95_ms": 0.0,
            "total_cost_usd_est": 0.0,
        }
    hits = sum(1 for r in results if r.acc_at_box)
    small = [r for r in results if r.is_small_target]
    small_hits = sum(1 for r in small if r.acc_at_box)
    demoted = sum(1 for r in results if r.demoted_to_zero_cost)
    return {
        "tasks_total": total,
        "acc_at_box": round(hits / total, 6),
        "small_target_count": len(small),
        "small_target_recall": round(small_hits / len(small), 6) if small else 1.0,
        "l2_norm_milli_mean": round(sum(r.l2_norm_milli for r in results) / total, 4),
        "modality_demotion_rate": round(demoted / total, 6),
        "latency_p95_ms": round(compute_percentile([r.latency_ms for r in results], 95.0), 4),
        "total_cost_usd_est": round(sum(r.cost_usd_est for r in results), 10),
    }


def run_screenspot_bench(
    *,
    suite: str = "default",
    resolutions: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    seed: int = 2086,
    evaluator: Callable[[ScreenSpotBenchTask], ScreenSpotTaskResult] | None = None,
    cascade: TieredGroundingCascade | None = None,
    gta1_judge: Gta1GroundingJudge | None = None,
    out_dir: str | Path | None = None,
    capture_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    max_raster_width: int = 480,
    full_resolution: bool = False,
    ops_dir: str | Path | None = None,
) -> ScreenSpotBenchReport:
    """Run the synthetic ScreenSpot-Pro-inspired grounding benchmark.

    Enforces the Hard Privacy Rail FIRST when ``out_dir`` or ``capture_path`` is
    provided, letting :class:`PrivatePathViolationError` propagate.
    """
    t0 = time.perf_counter()

    validated_out_dir: Path | None = None
    if out_dir is not None:
        validated_out_dir = validate_private_output_dir(out_dir, repo_root=repo_root, create=True)
    if capture_path is not None:
        validate_private_capture_path(capture_path, repo_root=repo_root)

    res_list = _resolve_resolutions(resolutions, suite)
    cat_list = _resolve_categories(categories)
    tasks = build_synthetic_task_suite(
        suite=suite,
        resolutions=res_list,
        categories=cat_list,
        seed=seed,
        max_raster_width=max_raster_width,
        full_resolution=full_resolution,
    )
    suite_sha256 = compute_suite_sha256(tasks)
    active_cascade = cascade if cascade is not None else TieredGroundingCascade()

    results: list[ScreenSpotTaskResult] = []
    for task in tasks:
        if evaluator is not None:
            results.append(evaluator(task))
        else:
            results.append(_evaluate_task_default(task, active_cascade, gta1_judge))

    total = len(results)
    hits = sum(1 for r in results if r.acc_at_box)
    small = [r for r in results if r.is_small_target]
    small_hits = sum(1 for r in small if r.acc_at_box)
    demoted = sum(1 for r in results if r.demoted_to_zero_cost)
    latencies = [r.latency_ms for r in results]
    l2_values = [r.l2_norm_milli for r in results]

    total_cost = round(sum(r.cost_usd_est for r in results), 10)
    baseline_cost = round(sum(r.baseline_hosted_cost_usd_est for r in results), 10)
    usd_saved = round(sum(r.usd_saved_est for r in results), 10)

    redaction_tasks = [r for r in results if r.redacted_regions_count > 0]
    redaction_passed = sum(1 for r in redaction_tasks if r.redaction_verified)
    redaction_total = len(redaction_tasks)

    exec_counts: dict[str, int] = {}
    tier_counts: dict[str, int] = {}
    for r in results:
        exec_counts[r.execution_kind] = exec_counts.get(r.execution_kind, 0) + 1
        tier_counts[r.tier_used] = tier_counts.get(r.tier_used, 0) + 1

    per_category = {
        cat: _aggregate_group([r for r in results if r.category == cat]) for cat in cat_list
    }
    per_resolution = {
        res: _aggregate_group([r for r in results if r.resolution_preset == res])
        for res in res_list
    }

    acc_at_box = round(hits / total, 6) if total > 0 else 0.0
    small_recall = round(small_hits / len(small), 6) if small else 1.0
    demotion_rate = round(demoted / total, 6) if total > 0 else 0.0
    l2_mean = round(sum(l2_values) / total, 4) if total > 0 else 0.0
    l2_p95 = round(compute_percentile(l2_values, 95.0), 4)
    lat_p50 = round(compute_percentile(latencies, 50.0), 4)
    lat_p95 = round(compute_percentile(latencies, 95.0), 4)
    all_redacted_ok = redaction_passed == redaction_total
    ok = bool(total > 0 and all_redacted_ok and acc_at_box >= 0.0)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    contract, effect = _emit_decision_effect(
        action="run_screenspot_bench",
        consumer_id="cul.screenspot_grounding_bench.report",
        before=f"suite:{suite}:tasks={total}",
        after=f"acc={acc_at_box:.4f}:demotion={demotion_rate:.4f}:redacted={redaction_passed}/{redaction_total}",
        receipt_id=f"bench:{suite}:{suite_sha256[:12]}",
        effective=ok,
        latency_ms=elapsed_ms,
        ops_dir=ops_dir,
        detail={
            "suite": suite,
            "tasks_total": total,
            "acc_at_box": acc_at_box,
            "small_target_recall": small_recall,
            "modality_demotion_rate": demotion_rate,
        },
    )

    preliminary = {
        "schema_version": SCHEMA_VERSION,
        "suite": suite,
        "suite_sha256": suite_sha256,
        "resolutions": list(res_list),
        "categories": list(cat_list),
        "seed": int(seed),
        "tasks_total": total,
        "acc_at_box": acc_at_box,
        "l2_norm_milli_mean": l2_mean,
        "l2_norm_milli_p95": l2_p95,
        "small_target_count": len(small),
        "small_target_recall": small_recall,
        "modality_demotion_rate": demotion_rate,
        "total_cost_usd_est": total_cost,
        "baseline_hosted_cost_usd_est": baseline_cost,
        "usd_saved_est": usd_saved,
        "latency_p50_ms": lat_p50,
        "latency_p95_ms": lat_p95,
        "redaction_checks_passed": redaction_passed,
        "redaction_checks_total": redaction_total,
        "execution_kind_counts": exec_counts,
        "tier_counts": tier_counts,
        "per_category": per_category,
        "per_resolution": per_resolution,
        "hosted_jev_model": HOSTED_JEV_MODEL_ID,
        "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
        "tasks": [r.to_dict() for r in results],
        "ok": ok,
    }
    report_sha256 = compute_report_sha256(preliminary)

    report = ScreenSpotBenchReport(
        schema_version=SCHEMA_VERSION,
        suite=suite,
        suite_sha256=suite_sha256,
        report_sha256=report_sha256,
        resolutions=res_list,
        categories=cat_list,
        seed=int(seed),
        tasks_total=total,
        acc_at_box=acc_at_box,
        l2_norm_milli_mean=l2_mean,
        l2_norm_milli_p95=l2_p95,
        small_target_count=len(small),
        small_target_recall=small_recall,
        modality_demotion_rate=demotion_rate,
        total_cost_usd_est=total_cost,
        baseline_hosted_cost_usd_est=baseline_cost,
        usd_saved_est=usd_saved,
        latency_p50_ms=lat_p50,
        latency_p95_ms=lat_p95,
        redaction_checks_passed=redaction_passed,
        redaction_checks_total=redaction_total,
        execution_kind_counts=exec_counts,
        tier_counts=tier_counts,
        per_category=per_category,
        per_resolution=per_resolution,
        hosted_jev_model=HOSTED_JEV_MODEL_ID,
        hosted_jev_endpoint=HOSTED_JEV_ENDPOINT,
        tasks=tuple(results),
        decision_contract=contract,
        decision_effect=effect,
        ok=ok,
    )

    if validated_out_dir is not None:
        report_file = validated_out_dir / "report.json"
        report_file.write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True),
            encoding="utf-8",
        )

    return report


# ---------------------------------------------------------------------------
# Public API: Anytime-valid Ville betting-martingale regression comparison
# ---------------------------------------------------------------------------


def _extract_report_dict(report: ScreenSpotBenchReport | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(report, ScreenSpotBenchReport):
        return report.to_dict()
    if isinstance(report, Mapping):
        return dict(report)
    raise ValueError(f"Expected ScreenSpotBenchReport or Mapping, got {type(report).__name__}")


def _validate_open_unit_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a float in (0.0, 1.0), got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or not (0.0 < fval < 1.0):
        raise ValueError(f"{name} must be finite and strictly in (0.0, 1.0), got {value!r}")
    return fval


def compare_grounding_runs(
    baseline: ScreenSpotBenchReport | Mapping[str, Any],
    candidate: ScreenSpotBenchReport | Mapping[str, Any],
    *,
    alpha: float = DEFAULT_ALPHA,
    bet_lambda: float = 0.5,
    ops_dir: str | Path | None = None,
) -> RegressionComparisonResult:
    """Compare two benchmark reports via an anytime-valid Ville e-process.

    Tests ``H0``: candidate does not regress relative to baseline
    (``E[X_i] <= 0`` where ``X_i = hit_base_i - hit_cand_i in {-1, 0, +1}``).
    Updates ``E_t = E_{t-1} * (1 + bet_lambda * X_t)`` over sorted paired tasks.
    Rejects (``decision="regress"``) whenever ``max(E_t) >= 1 / alpha``.
    """
    t0 = time.perf_counter()
    alpha_f = _validate_open_unit_float(alpha, "alpha")
    lam = _validate_open_unit_float(bet_lambda, "bet_lambda")
    threshold = 1.0 / alpha_f

    base_d = _extract_report_dict(baseline)
    cand_d = _extract_report_dict(candidate)
    base_sha = str(base_d.get("report_sha256") or compute_report_sha256(base_d))
    cand_sha = str(cand_d.get("report_sha256") or compute_report_sha256(cand_d))

    base_map = {str(t["task_id"]): t for t in base_d.get("tasks", ())}
    cand_map = {str(t["task_id"]): t for t in cand_d.get("tasks", ())}
    shared_ids = sorted(set(base_map) & set(cand_map))

    e_curr = 1.0
    peak_e = 1.0
    trace: list[float] = []
    regressions = 0
    improvements = 0

    base_hits = 0
    cand_hits = 0
    base_small_total = 0
    base_small_hits = 0
    cand_small_hits = 0
    base_latencies: list[float] = []
    cand_latencies: list[float] = []

    for tid in shared_ids:
        bt = base_map[tid]
        ct = cand_map[tid]
        bh = 1 if bt.get("acc_at_box") else 0
        ch = 1 if ct.get("acc_at_box") else 0
        base_hits += bh
        cand_hits += ch

        if bt.get("is_small_target") or ct.get("is_small_target"):
            base_small_total += 1
            base_small_hits += bh
            cand_small_hits += ch

        base_latencies.append(float(bt.get("latency_ms", 0.0)))
        cand_latencies.append(float(ct.get("latency_ms", 0.0)))

        x_i = bh - ch  # +1 regression, 0 tie, -1 improvement
        if x_i > 0:
            regressions += 1
        elif x_i < 0:
            improvements += 1

        e_curr = max(1e-12, e_curr * (1.0 + lam * x_i))
        if e_curr > peak_e:
            peak_e = e_curr
        trace.append(round(e_curr, 6))

    paired = len(shared_ids)
    e_value = round(max(1e-12, peak_e), 6)

    if paired > 0:
        acc_delta = round((cand_hits - base_hits) / paired, 6)
        small_delta = (
            round((cand_small_hits - base_small_hits) / base_small_total, 6)
            if base_small_total > 0
            else 0.0
        )
        lat_p95_delta = round(
            compute_percentile(cand_latencies, 95.0) - compute_percentile(base_latencies, 95.0),
            4,
        )
    else:
        acc_delta = 0.0
        small_delta = 0.0
        lat_p95_delta = 0.0

    if e_value >= threshold:
        decision = "regress"
    elif paired > 0 and acc_delta >= 0.0 and small_delta >= 0.0 and e_value <= 1.0:
        decision = "pass"
    else:
        decision = "inconclusive"

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    contract, effect = _emit_decision_effect(
        action="compare_grounding_runs",
        consumer_id="cul.screenspot_grounding_bench.regression_gate",
        before=f"baseline:{base_sha[:10]}",
        after=f"decision={decision}:e_value={e_value:.4f}:thr={threshold:.2f}",
        receipt_id=f"compare:{base_sha[:8]}:{cand_sha[:8]}",
        effective=(decision != "inconclusive"),
        latency_ms=elapsed_ms,
        ops_dir=ops_dir,
        detail={
            "decision": decision,
            "e_value": e_value,
            "alpha": alpha_f,
            "paired_tasks": paired,
            "acc_delta": acc_delta,
        },
    )

    return RegressionComparisonResult(
        decision=decision,
        e_value=e_value,
        alpha=alpha_f,
        threshold=round(threshold, 6),
        paired_tasks=paired,
        acc_delta=acc_delta,
        small_target_delta=small_delta,
        latency_p95_delta_ms=lat_p95_delta,
        e_process_trace=tuple(trace),
        regressions_detected=regressions,
        improvements_detected=improvements,
        baseline_report_sha256=base_sha,
        candidate_report_sha256=cand_sha,
        decision_contract=contract,
        decision_effect=effect,
    )


# ---------------------------------------------------------------------------
# Public API: Multi-DPI coordinate round-trip & grounding spread matrix
# ---------------------------------------------------------------------------


def run_dpi_matrix(
    *,
    scales: Sequence[str] | None = None,
    categories: Sequence[str] | None = None,
    seed: int = 2086,
    max_raster_width: int = 480,
    ops_dir: str | Path | None = None,
) -> DpiMatrixResult:
    """Validate DPI coordinate round-trips and grounding spread across scales."""
    t0 = time.perf_counter()
    scale_keys = tuple(str(s) for s in scales) if scales else tuple(RESOLUTION_MATRIX.keys())
    cat_list = _resolve_categories(categories)

    # Probe boxes (fractional x, y, w, h) including small <1% corner/toolbar icons.
    probe_fracs: tuple[tuple[float, float, float, float], ...] = (
        (0.02, 0.03, 0.04, 0.06),   # small top-left toolbar icon (<1%)
        (0.45, 0.42, 0.12, 0.08),   # centered button
        (0.84, 0.14, 0.045, 0.075), # small CAD snap pin (<1%)
        (0.58, 0.72, 0.14, 0.09),   # dialog footer confirm
    )

    entries: list[dict[str, Any]] = []
    acc_by_preset: dict[str, float] = {}
    max_px_err = 0
    max_milli_err = 0
    all_bounded = True

    for key in scale_keys:
        monitor = _lookup_monitor(key)
        px_bound = math.ceil(max(monitor.width_px, monitor.height_px) / 1000.0) + 1
        preset_max_px_err = 0
        preset_max_milli_err = 0

        for space in ("physical", "logical"):
            dim_w = monitor.width_px if space == "physical" else monitor.logical_width
            dim_h = monitor.height_px if space == "physical" else monitor.logical_height
            for frac in probe_fracs:
                orig_box = _frac_box_to_px(frac, dim_w, dim_h, min_side=12)
                roi1 = px_box_to_roi_norm_milli(
                    orig_box, monitor, space=space, box_format="xywh"
                )
                rt_box = roi_norm_milli_to_px_box(
                    roi1, monitor, space=space, box_format="xywh"
                )
                roi2 = px_box_to_roi_norm_milli(
                    rt_box, monitor, space=space, box_format="xywh"
                )
                px_err = max(abs(a - b) for a, b in zip(orig_box, rt_box, strict=True))
                milli_err = max(
                    abs(a - b) for a, b in zip(roi1.to_tuple(), roi2.to_tuple(), strict=True)
                )
                preset_max_px_err = max(preset_max_px_err, px_err)
                preset_max_milli_err = max(preset_max_milli_err, milli_err)
                if px_err > px_bound or milli_err > 1:
                    all_bounded = False

        max_px_err = max(max_px_err, preset_max_px_err)
        max_milli_err = max(max_milli_err, preset_max_milli_err)

        bench_report = run_screenspot_bench(
            suite="compact",
            resolutions=(key,),
            categories=cat_list,
            seed=seed,
            max_raster_width=max_raster_width,
            ops_dir=ops_dir,
        )
        acc_by_preset[key] = bench_report.acc_at_box
        entries.append(
            {
                "scale_key": key,
                "monitor_id": monitor.monitor_id,
                "width_px": monitor.width_px,
                "height_px": monitor.height_px,
                "dpi_scale": float(monitor.dpi_scale),
                "px_error_bound": int(px_bound),
                "max_round_trip_px_error": int(preset_max_px_err),
                "max_round_trip_milli_error": int(preset_max_milli_err),
                "acc_at_box": bench_report.acc_at_box,
                "small_target_recall": bench_report.small_target_recall,
                "modality_demotion_rate": bench_report.modality_demotion_rate,
                "tasks_total": bench_report.tasks_total,
            }
        )

    acc_values = list(acc_by_preset.values())
    spread = round(max(acc_values) - min(acc_values), 6) if acc_values else 0.0
    ok = bool(all_bounded and len(entries) > 0)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    contract, effect = _emit_decision_effect(
        action="run_dpi_matrix",
        consumer_id="cul.screenspot_grounding_bench.dpi_matrix",
        before=f"scales={list(scale_keys)}",
        after=f"bounded={all_bounded}:max_px_err={max_px_err}:spread={spread:.4f}",
        receipt_id=f"dpi_matrix:{len(scale_keys)}:{max_px_err}",
        effective=ok,
        latency_ms=elapsed_ms,
        ops_dir=ops_dir,
        detail={
            "scales": list(scale_keys),
            "max_round_trip_px_error": max_px_err,
            "max_round_trip_milli_error": max_milli_err,
            "acc_at_box_spread": spread,
        },
    )

    prelim = {
        "scales": list(scale_keys),
        "entries": entries,
        "max_round_trip_px_error": int(max_px_err),
        "max_round_trip_milli_error": int(max_milli_err),
        "acc_at_box_by_preset": acc_by_preset,
        "acc_at_box_spread": spread,
        "round_trip_all_bounded": bool(all_bounded),
        "ok": ok,
    }
    report_sha256 = compute_report_sha256(prelim)

    return DpiMatrixResult(
        scales=scale_keys,
        entries=tuple(entries),
        max_round_trip_px_error=int(max_px_err),
        max_round_trip_milli_error=int(max_milli_err),
        acc_at_box_by_preset=acc_by_preset,
        acc_at_box_spread=spread,
        round_trip_all_bounded=bool(all_bounded),
        report_sha256=report_sha256,
        decision_contract=contract,
        decision_effect=effect,
        ok=ok,
    )
