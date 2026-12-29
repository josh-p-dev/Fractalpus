"""Cellular CLI command: ``fractalpus gh-screenspot``."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.grounding_cascade import (
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    AXNode,
    GroundingTarget,
    decode_image_rgb,
    redact_sensitive_regions,
    resolve_tier0_axtree,
    resolve_tier1_visual_local,
)
from fractalpus.ghost_hands.jev_vision_pyramid import compute_iou, encode_png_rgb

_PACKAGED_SCHEMA_VERSION = "fractalpus.screenspot_bench.v1"
_PACKAGED_RUNNER_ORIGIN = "packaged_minimal_fallback"
_PROVENANCE_SYNTHETIC_OFFLINE = "synthetic_offline"
_PROVENANCE_LIVE_HOSTED_JEV = "live_hosted_jev"
_RESOLUTION_SIZES: dict[str, tuple[int, int]] = {
    "compact": (320, 200),
    "1080p": (640, 360),
    "4k": (960, 540),
}


def _parse_dpi_list_minimal(raw: str) -> tuple[float, ...]:
    vals: list[float] = []
    for part in str(raw).split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        dpi = float(cleaned)
        if not math.isfinite(dpi) or dpi <= 0.0:
            raise ValueError(f"DPI scale must be > 0, got {dpi!r}")
        vals.append(dpi)
    if not vals:
        raise ValueError("At least one DPI scale is required")
    return tuple(vals)


def _compute_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if pct <= 0.0:
        return ordered[0]
    if pct >= 100.0:
        return ordered[-1]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def _render_synthetic_widget_png(
    width: int,
    height: int,
    widget_bbox: tuple[int, int, int, int],
    *,
    sensitive_bbox: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Render a deterministic pure-stdlib RGB PNG with a high-contrast widget."""
    buf = bytearray([28, 32, 40] * (width * height))
    wx, wy, ww, wh = widget_bbox
    for y in range(max(0, wy), min(height, wy + wh)):
        for x in range(max(0, wx), min(width, wx + ww)):
            idx = (y * width + x) * 3
            border = x in (wx, wx + ww - 1) or y in (wy, wy + wh - 1)
            if border:
                buf[idx : idx + 3] = bytes((255, 255, 255))
            else:
                buf[idx : idx + 3] = bytes((240, 120, 40))
    if sensitive_bbox is not None:
        sx, sy, sw, sh = sensitive_bbox
        for y in range(max(0, sy), min(height, sy + sh)):
            for x in range(max(0, sx), min(width, sx + sw)):
                idx = (y * width + x) * 3
                buf[idx : idx + 3] = bytes((200, 40, 40))
    return encode_png_rgb(width, height, bytes(buf))


def _verify_redaction_black(
    image_bytes: bytes,
    regions: tuple[tuple[int, int, int, int], ...],
) -> bool:
    if not regions:
        return True
    redacted_bytes, _ = redact_sensitive_regions(image_bytes, regions)
    w, h, rgb = decode_image_rgb(redacted_bytes)
    for rx, ry, rw, rh in regions:
        if rw <= 0 or rh <= 0:
            return False
        for y in range(max(0, ry), min(h, ry + rh)):
            for x in range(max(0, rx), min(w, rx + rw)):
                idx = (y * w + x) * 3
                if rgb[idx] != 0 or rgb[idx + 1] != 0 or rgb[idx + 2] != 0:
                    return False
    return True


@dataclass(frozen=True)
class _PackagedScreenSpotReport:
    """Self-contained ScreenSpot report used when ``benchmarks`` is absent in wheel installs."""

    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.payload)

    def to_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.payload, indent=indent, sort_keys=True)

    def to_markdown(self) -> str:
        p = self.payload
        lines = [
            f"# ScreenSpot-Pro / OSWorld Benchmark Report (`{p['benchmark_id']}`)",
            "",
            f"- **Runner Origin:** `{p['runner_origin']}`",
            f"- **Mode:** `{p['mode']}`",
            f"- **Provenance:** `{p['provenance']}` (`live_verified={str(p['live_verified']).lower()}`)",
            f"- **Model:** `{p['hosted_jev_model']}` (`{p['hosted_jev_endpoint']}`)",
            f"- **Resolution Profile:** `{p['resolution_profile']}` | **DPI:** `{p['dpi_scales']}`",
            f"- **Tasks:** `{p['tasks_total']}` | **Hit@1:** `{p['overall_hit_at_1']:.3f}` | **Center-in-BBox:** `{p['overall_center_in_bbox_rate']:.3f}` | **Mean IoU:** `{p['overall_mean_iou']:.3f}`",
            f"- **Latency:** `p50={p['overall_p50_ms']:.2f}ms` | `p95={p['overall_p95_ms']:.2f}ms`",
            f"- **Redaction Checks:** `{p['redaction_checks_passed']}/{p['redaction_checks_total']}` (`#000000`)",
            f"- **Tokens Used:** `{p['total_tokens_used']}` | **Est. Cost USD:** `${p['total_estimated_cost_usd']:.8f}`",
            f"- **Receipt SHA-256:** `{p['receipt_sha256']}`",
        ]
        if p.get("warning"):
            lines.append(f"- **Warning:** {p['warning']}")
        return "\n".join(lines) + "\n"


def _run_packaged_minimal_screenspot(
    *,
    resolution_profile: str,
    dpi_scales: tuple[float, ...],
    live_jev: bool,
    seed: int,
    enable_zoom: bool,
) -> _PackagedScreenSpotReport:
    """Execute deterministic minimal ScreenSpot grounding tasks without ``benchmarks``."""
    base_w, base_h = _RESOLUTION_SIZES.get(resolution_profile, (320, 200))
    has_jev_key = bool(os.environ.get("JEV_API_KEY", "").strip())
    provenance = _PROVENANCE_SYNTHETIC_OFFLINE
    live_verified = False
    warnings: list[str] = [
        "Packaged minimal ScreenSpot fallback active (top-level 'benchmarks' package not bundled in installed wheel)."
    ]
    if live_jev and not has_jev_key:
        warnings.append("JEV_API_KEY unset; falling back honestly to synthetic_offline (live_verified=false).")
    elif live_jev and has_jev_key:
        # Packaged minimal runner exercises local deterministic tiers without claiming unexecuted live verification.
        warnings.append("Packaged minimal runner executes deterministic local grounding tiers (live_verified=false).")

    tasks_out: list[dict[str, Any]] = []
    per_tier_raw: dict[str, list[dict[str, Any]]] = {}
    redaction_passed = 0
    redaction_total = 0

    for dpi in dpi_scales:
        phys_w = max(120, int(round(base_w * min(dpi, 2.0))))
        phys_h = max(80, int(round(base_h * min(dpi, 2.0))))
        dpi_tag = f"{dpi:.2f}".replace(".", "p")

        # Task 1: Tier 0 AXTree toolbar button
        ax_bbox = (
            max(8, int(round(24 * dpi))),
            max(8, int(round(18 * dpi))),
            max(16, int(round(22 * dpi))),
            max(14, int(round(18 * dpi))),
        )
        t0 = time.perf_counter()
        ax_target = GroundingTarget(
            target_id=f"pkg_ax_{dpi_tag}",
            role="button",
            name="Run Build",
            structural_path="toolbar/run_build",
            expected_bbox=ax_bbox,
        )
        ax_node = AXNode(
            node_id="btn_run_build",
            role="button",
            name="Run Build",
            structural_path="toolbar/run_build",
            bbox=ax_bbox,
            enabled=True,
        )
        ax_receipt = resolve_tier0_axtree(ax_target, [ax_node])
        ax_ms = (time.perf_counter() - t0) * 1000.0
        ax_pred_bbox = ax_receipt.bbox if ax_receipt.bbox is not None else (0, 0, 0, 0)
        ax_iou = compute_iou(ax_pred_bbox, ax_bbox) if ax_receipt.hit else 0.0
        ax_rec = {
            "task_id": f"packaged-ide-toolbar-dpi{dpi_tag}-s{seed}",
            "category": "ide_toolbar",
            "action": "click",
            "dpi_scale": float(dpi),
            "tier_used": TIER_0_AXTREE,
            "hit_at_1": bool(ax_receipt.hit and ax_iou >= 0.5),
            "center_in_bbox": bool(ax_receipt.hit),
            "iou": round(float(ax_iou), 6),
            "distance_px": 0.0 if ax_receipt.hit else float(phys_w),
            "latency_ms": round(ax_ms, 4),
            "tokens_used": 0,
            "estimated_cost_usd": 0.0,
            "provenance": provenance,
            "redaction_verified": None,
            "drag_dest_hit": None,
            "fallback_reason": None,
            "jev_call_id": None,
            "image_sha256": hashlib.sha256(f"ax:{dpi}:{seed}".encode("utf-8")).hexdigest(),
        }
        tasks_out.append(ax_rec)
        per_tier_raw.setdefault(TIER_0_AXTREE, []).append(ax_rec)

        # Task 2: Tier 1 Local Visual zero-AXTree widget
        vis_bbox = (
            max(16, int(round(phys_w * 0.42))),
            max(16, int(round(phys_h * 0.38))),
            max(18, int(round(24 * min(dpi, 2.0)))),
            max(16, int(round(20 * min(dpi, 2.0)))),
        )
        vis_png = _render_synthetic_widget_png(phys_w, phys_h, vis_bbox)
        t1 = time.perf_counter()
        vis_target = GroundingTarget(
            target_id=f"pkg_vis_{dpi_tag}",
            name="Canvas Action Swatch",
            expected_bbox=vis_bbox,
            relative_anchor=(
                (vis_bbox[0] + vis_bbox[2] / 2.0) / float(phys_w),
                (vis_bbox[1] + vis_bbox[3] / 2.0) / float(phys_h),
            ),
        )
        vis_receipt = resolve_tier1_visual_local(vis_target, vis_png)
        vis_ms = (time.perf_counter() - t1) * 1000.0
        vis_pred_bbox = vis_receipt.bbox if vis_receipt.bbox is not None else (0, 0, 0, 0)
        vis_iou = compute_iou(vis_pred_bbox, vis_bbox) if vis_receipt.hit else 0.0
        vis_center_ok = False
        if vis_receipt.center is not None:
            px, py = vis_receipt.center
            vis_center_ok = (
                vis_bbox[0] <= px < vis_bbox[0] + vis_bbox[2]
                and vis_bbox[1] <= py < vis_bbox[1] + vis_bbox[3]
            )
        vis_rec = {
            "task_id": f"packaged-zero-axtree-dpi{dpi_tag}-s{seed}",
            "category": "zero_axtree",
            "action": "click",
            "dpi_scale": float(dpi),
            "tier_used": TIER_1_VISUAL_LOCAL,
            "hit_at_1": bool(vis_receipt.hit and (vis_center_ok or vis_iou >= 0.3)),
            "center_in_bbox": bool(vis_center_ok),
            "iou": round(float(vis_iou), 6),
            "distance_px": 0.0 if vis_center_ok else round(math.hypot(vis_bbox[2], vis_bbox[3]), 4),
            "latency_ms": round(vis_ms, 4),
            "tokens_used": 0,
            "estimated_cost_usd": 0.0,
            "provenance": provenance,
            "redaction_verified": None,
            "drag_dest_hit": None,
            "fallback_reason": None,
            "jev_call_id": None,
            "image_sha256": hashlib.sha256(vis_png).hexdigest(),
        }
        tasks_out.append(vis_rec)
        per_tier_raw.setdefault(TIER_1_VISUAL_LOCAL, []).append(vis_rec)

        # Task 3: Sensitive-region redaction verification
        sens_bbox = (8, 8, min(40, phys_w // 4), min(20, phys_h // 5))
        red_png = _render_synthetic_widget_png(phys_w, phys_h, vis_bbox, sensitive_bbox=sens_bbox)
        t2 = time.perf_counter()
        red_ok = _verify_redaction_black(red_png, (sens_bbox,))
        red_ms = (time.perf_counter() - t2) * 1000.0
        redaction_total += 1
        if red_ok:
            redaction_passed += 1
        red_rec = {
            "task_id": f"packaged-redacted-dialog-dpi{dpi_tag}-s{seed}",
            "category": "redacted_dialog",
            "action": "click",
            "dpi_scale": float(dpi),
            "tier_used": TIER_2_HOSTED_JEV,
            "hit_at_1": bool(red_ok),
            "center_in_bbox": bool(red_ok),
            "iou": 1.0 if red_ok else 0.0,
            "distance_px": 0.0 if red_ok else float(phys_w),
            "latency_ms": round(red_ms, 4),
            "tokens_used": 0,
            "estimated_cost_usd": float(estimate_hosted_jev_cost_usd(0, 0) or 0.0),
            "provenance": provenance,
            "redaction_verified": bool(red_ok),
            "drag_dest_hit": None,
            "fallback_reason": "packaged_minimal_offline_fallback",
            "jev_call_id": None,
            "image_sha256": hashlib.sha256(red_png).hexdigest(),
        }
        tasks_out.append(red_rec)
        per_tier_raw.setdefault(TIER_2_HOSTED_JEV, []).append(red_rec)

    n_total = len(tasks_out)
    latencies = [float(t["latency_ms"]) for t in tasks_out]
    per_tier: dict[str, dict[str, Any]] = {}
    for tier_name, items in sorted(per_tier_raw.items()):
        t_lats = [float(i["latency_ms"]) for i in items]
        hits = sum(1 for i in items if i["hit_at_1"])
        per_tier[tier_name] = {
            "tier": tier_name,
            "attempts": len(items),
            "hits": hits,
            "hit_at_1": round(hits / len(items), 6) if items else 0.0,
            "center_in_bbox_rate": round(
                sum(1 for i in items if i["center_in_bbox"]) / len(items), 6
            )
            if items
            else 0.0,
            "mean_iou": round(sum(float(i["iou"]) for i in items) / len(items), 6) if items else 0.0,
            "mean_distance_px": round(
                sum(float(i["distance_px"]) for i in items) / len(items), 4
            )
            if items
            else 0.0,
            "p50_ms": round(_compute_percentile(t_lats, 50.0), 4),
            "p95_ms": round(_compute_percentile(t_lats, 95.0), 4),
            "tokens_used": sum(int(i["tokens_used"]) for i in items),
            "estimated_cost_usd": round(sum(float(i["estimated_cost_usd"]) for i in items), 10),
            "provenance": provenance,
        }

    total_tokens = sum(int(t["tokens_used"]) for t in tasks_out)
    total_cost = float(estimate_hosted_jev_cost_usd(total_tokens, 0) or 0.0)
    payload: dict[str, Any] = {
        "schema_version": _PACKAGED_SCHEMA_VERSION,
        "benchmark_id": f"screenspot-packaged-{resolution_profile}-s{seed}",
        "runner_origin": _PACKAGED_RUNNER_ORIGIN,
        "mode": "live-jev" if live_jev else "synthetic",
        "provenance": provenance,
        "live_verified": live_verified,
        "model_id": HOSTED_JEV_MODEL_ID,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "hosted_jev_model": HOSTED_JEV_MODEL_ID,
        "hosted_jev_endpoint": HOSTED_JEV_ENDPOINT,
        "resolution_profile": resolution_profile,
        "dpi_scales": [float(d) for d in dpi_scales],
        "enable_zoom": bool(enable_zoom),
        "tasks_total": n_total,
        "overall_hit_at_1": round(sum(1 for t in tasks_out if t["hit_at_1"]) / n_total, 6)
        if n_total
        else 0.0,
        "overall_center_in_bbox_rate": round(
            sum(1 for t in tasks_out if t["center_in_bbox"]) / n_total, 6
        )
        if n_total
        else 0.0,
        "overall_mean_iou": round(sum(float(t["iou"]) for t in tasks_out) / n_total, 6)
        if n_total
        else 0.0,
        "overall_mean_distance_px": round(
            sum(float(t["distance_px"]) for t in tasks_out) / n_total, 4
        )
        if n_total
        else 0.0,
        "overall_p50_ms": round(_compute_percentile(latencies, 50.0), 4),
        "overall_p95_ms": round(_compute_percentile(latencies, 95.0), 4),
        "drag_tasks_total": 0,
        "drag_hit_at_1": 0.0,
        "redaction_checks_passed": redaction_passed,
        "redaction_checks_total": redaction_total,
        "total_tokens_used": total_tokens,
        "total_estimated_cost_usd": round(total_cost, 10),
        "per_tier": per_tier,
        "tasks": tasks_out,
        "warning": " ".join(warnings),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload["receipt_sha256"] = hashlib.sha256(canonical).hexdigest()
    return _PackagedScreenSpotReport(payload=payload)


def cmd_gh_screenspot(args: argparse.Namespace) -> int:
    """Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark."""
    use_fallback = False
    parse_dpi_fn = _parse_dpi_list_minimal
    run_bench_fn: Any = None
    try:
        from benchmarks.screenspot.runner import (
            _parse_dpi_list,
            run_screenspot_benchmark,
        )

        parse_dpi_fn = _parse_dpi_list
        run_bench_fn = run_screenspot_benchmark
    except ModuleNotFoundError as exc:
        if exc.name not in {"benchmarks", "benchmarks.screenspot", "benchmarks.screenspot.runner"}:
            raise
        use_fallback = True

    try:
        dpi_scales = parse_dpi_fn(args.dpi)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    live_jev = bool(args.live_jev or args.mode == "live-jev")
    if use_fallback:
        report: Any = _run_packaged_minimal_screenspot(
            resolution_profile=args.resolution,
            dpi_scales=dpi_scales,
            live_jev=live_jev,
            seed=args.seed,
            enable_zoom=bool(args.with_zoom),
        )
    else:
        report = run_bench_fn(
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


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-screenspot",
        help="Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark suite.",
    )
    p.add_argument(
        "--mode",
        choices=("synthetic", "live-jev"),
        default="synthetic",
        help="Execution mode (default: synthetic).",
    )
    p.add_argument(
        "--live-jev",
        action="store_true",
        help="Run real hosted jev-1.16.0 Vision calls when JEV_API_KEY is set.",
    )
    p.add_argument(
        "--resolution",
        choices=("compact", "1080p", "4k"),
        default="compact",
        help="Logical resolution preset (default: compact).",
    )
    p.add_argument(
        "--dpi",
        default="1.0,1.5,2.0",
        help="Comma-separated DPI scales (default: 1.0,1.5,2.0).",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=2086,
        help="Deterministic fixture seed (default: 2086).",
    )
    p.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    p.add_argument(
        "--output",
        default=None,
        help="Optional file path to write JSON receipt (never committed to git).",
    )
    p.add_argument(
        "--with-zoom",
        action="store_true",
        help="Enable optional coarse-to-fine crop zoom stage hook.",
    )
    p.set_defaults(func=cmd_gh_screenspot)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-screenspot",
    help="Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark suite.",
    register_parser=register_parser,
    handler=cmd_gh_screenspot,
    group="ghost_hands",
)
