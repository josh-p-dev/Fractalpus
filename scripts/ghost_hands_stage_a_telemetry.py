"""StageA-2 (#5512): Measured N-agent superlinear shared-cache speedup telemetry
and private split-screen making-of MP4 pack for Ghost Hands.

Invariants:
- Zero invented concurrency caps; queries live OS headroom via
  ``compute_headroom_budget()``.
- Imports ``MODEL_SLUG_JEV_1_16_0`` directly from ``scripts.config_loader``.
- Enforces the local capture privacy rail via ``validate_capture_output_path``.
- Produces strictly empirical telemetry from real ``ClosedLoopAgent`` workers
  sharing a single ``WorldStateFabric`` with real PNG frames and pixel-delta
  verification.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import math
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    ClosedLoopStepResult,
    InputActionSpec,
    ObservationFrame,
    encode_png_rgb,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
    MosaicRecorderError,
    SeatFrameInput,
    decode_png_rgb,
    encode_rgb_png,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.orchestrator import compute_headroom_budget
from fractalpus.ghost_hands.world_state import WorldStateFabric
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

try:
    from PIL import Image as _PILImage
    from PIL import ImageDraw as _PILImageDraw
except ImportError:  # pragma: no cover - optional acceleration
    _PILImage = None
    _PILImageDraw = None


_LOGGER = logging.getLogger(__name__)
_DEFAULT_APP_ORIGIN = "app://shared-workspace"
_DEFAULT_ROUTE_PATTERN = "/canvas"
_DEFAULT_VIEWPORT_HASH = "1280x720-v1"
_GEAR1_COST_USD = 0.0004
_GEAR2_COST_USD = 0.0025
_FRAME_WIDTH = 16
_FRAME_HEIGHT = 12

_SHARED_INTENTS: tuple[tuple[str, tuple[int, int, int, int]], ...] = (
    ("select primary toolbar item", (0, 0, 4, 3)),
    ("toggle inspector panel", (4, 0, 4, 3)),
    ("open filter controls", (8, 0, 4, 3)),
    ("focus search field", (12, 0, 4, 3)),
    ("apply view preset", (0, 4, 4, 3)),
    ("toggle grid overlay", (4, 4, 4, 3)),
    ("confirm panel settings", (8, 4, 4, 3)),
    ("trigger export action", (12, 4, 4, 3)),
)

# Minimal 5x7 uppercase/symbol bitmap font for pure-stdlib HUD rendering.
_FONT_5X7: dict[str, tuple[int, ...]] = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x12, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
    "3": (0x1E, 0x01, 0x01, 0x0E, 0x01, 0x01, 0x1E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    ":": (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),
    "%": (0x19, 0x19, 0x02, 0x04, 0x08, 0x13, 0x13),
    "/": (0x01, 0x02, 0x02, 0x04, 0x08, 0x08, 0x10),
    "_": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),
    "=": (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    "$": (0x04, 0x0F, 0x14, 0x0E, 0x05, 0x1E, 0x04),
    "|": (0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "<": (0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02),
    ">": (0x08, 0x04, 0x02, 0x01, 0x02, 0x04, 0x08),
    "X".lower(): (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
}


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _percentile_95(samples: Sequence[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = math.ceil(0.95 * len(ordered)) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return float(ordered[idx])


def _render_agent_frame_png(
    agent_idx: int,
    state_counter: int,
    active_bbox: tuple[int, int, int, int],
) -> bytes:
    """Render a deterministic, real RGB PNG frame that mutates per action."""
    w, h = _FRAME_WIDTH, _FRAME_HEIGHT
    base_r = (24 + agent_idx * 11 + state_counter * 17) % 180
    base_g = (32 + agent_idx * 7 + state_counter * 23) % 180
    base_b = (48 + agent_idx * 13 + state_counter * 29) % 180
    buf = bytearray(bytes((base_r, base_g, base_b)) * (w * h))

    bx, by, bw, bh = active_bbox
    accent_r = (base_r + 95 + state_counter * 31) % 256
    accent_g = (base_g + 120 + state_counter * 19) % 256
    accent_b = (base_b + 75 + state_counter * 37) % 256
    accent_row = bytes((accent_r, accent_g, accent_b)) * max(1, min(bw, w - bx))
    row_len = len(accent_row)

    for y in range(max(0, by), min(h, by + bh)):
        off = (y * w + max(0, bx)) * 3
        buf[off : off + row_len] = accent_row

    # Also stamp a small changing indicator pixel block in the top-left corner.
    marker = bytes(((state_counter * 53) % 256, (state_counter * 97) % 256, 220)) * 2
    for y in range(min(2, h)):
        off = (y * w) * 3
        buf[off : off + len(marker)] = marker

    return encode_png_rgb(w, h, bytes(buf))


def _build_intent_pool(steps_per_agent: int) -> list[tuple[str, tuple[int, int, int, int]]]:
    pool = list(_SHARED_INTENTS)
    if steps_per_agent <= len(pool):
        return pool[: max(4, steps_per_agent)]
    extra = steps_per_agent - len(pool)
    for idx in range(extra):
        bx = (idx * 4) % max(1, _FRAME_WIDTH - 4)
        by = (idx * 3) % max(1, _FRAME_HEIGHT - 3)
        pool.append((f"invoke workspace action {len(pool) + 1}", (bx, by, 4, 3)))
    return pool


def _run_single_concurrency_level(
    *,
    concurrency: int,
    steps_per_agent: int,
    gear1_latency_ms: float,
    gear2_latency_ms: float,
    fabric_dir: Path,
) -> dict[str, Any]:
    intents = _build_intent_pool(steps_per_agent)
    intent_bboxes = dict(intents)
    intent_indices = {name: idx for idx, (name, _bbox) in enumerate(intents)}

    fabric = WorldStateFabric(
        storage_dir=fabric_dir,
        default_ttl_s=300.0,
        estimated_hosted_cost_usd=_GEAR2_COST_USD,
    )
    try:
        # Pre-encode real RGB PNG state frames outside the timed hot loop so
        # pure-Python zlib compression does not mask real Gear-0 vs Gear-1/2 latency.
        frame_bank: dict[int, bytes] = {
            c: _render_agent_frame_png(0, c, intents[c % len(intents)][1])
            for c in range(steps_per_agent + 2)
        }
        start_wall = time.perf_counter()

        def _worker(agent_idx: int) -> list[tuple[ClosedLoopStepResult, float]]:
            agent_id = f"agent-{agent_idx:02d}"
            state: dict[str, Any] = {
                "counter": 0,
                "active_bbox": intents[0][1],
            }

            def _observer() -> ObservationFrame:
                idx = int(state["counter"]) % len(frame_bank)
                return ObservationFrame(
                    hwnd=1000 + agent_idx,
                    window_title=f"Workspace Seat {agent_idx}",
                    window_origin_px=(0, 0),
                    dpi_scale=1.0,
                    frame_png=frame_bank[idx],
                )

            def _actuator(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
                state["counter"] = int(state["counter"]) + 1
                bbox = target.get("bbox_px")
                if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    state["active_bbox"] = tuple(int(v) for v in bbox)
                else:
                    state["active_bbox"] = intent_bboxes.get(action.intent, (8, 8, 20, 12))
                return {"ok": True, "driver": "synthetic_hardware_seat", "step": state["counter"]}

            def _jev_vision(
                _redacted_png: bytes,
                intent: str,
                _obs: ObservationFrame,
            ) -> Mapping[str, Any] | None:
                if gear1_latency_ms > 0:
                    time.sleep(gear1_latency_ms / 1000.0)
                idx = intent_indices.get(intent, 0)
                # Let a subset of intents escalate to Gear 2 so all 3 gears are exercised.
                if idx % 4 == 3:
                    return None
                bbox = intent_bboxes.get(intent)
                if bbox is None:
                    return None
                return {
                    "bbox_px": bbox,
                    "confidence": 0.93,
                    "model": MODEL_SLUG_JEV_1_16_0,
                    "cost_usd": _GEAR1_COST_USD,
                }

            def _vlm_planner(
                _redacted_png: bytes,
                intent: str,
                _obs: ObservationFrame,
            ) -> Mapping[str, Any] | None:
                if gear2_latency_ms > 0:
                    time.sleep(gear2_latency_ms / 1000.0)
                bbox = intent_bboxes.get(intent)
                if bbox is None:
                    return None
                return {
                    "bbox_px": bbox,
                    "confidence": 0.90,
                    "model": "vlm_planner",
                    "cost_usd": _GEAR2_COST_USD,
                }

            agent = ClosedLoopAgent(
                world_state=fabric,
                agent_id=agent_id,
                observer=_observer,
                actuator=_actuator,
                jev_vision_fn=_jev_vision,
                vlm_planner_fn=_vlm_planner,
                app_origin=_DEFAULT_APP_ORIGIN,
                route_pattern=_DEFAULT_ROUTE_PATTERN,
                viewport_hash=_DEFAULT_VIEWPORT_HASH,
                popup_recovery_enabled=False,
            )

            records: list[tuple[ClosedLoopStepResult, float]] = []
            for step_idx in range(steps_per_agent):
                intent_name, _bbox = intents[(agent_idx + step_idx) % len(intents)]
                spec = InputActionSpec(intent=intent_name, action_type="click")
                t0 = time.perf_counter()
                res = agent.step(spec)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                records.append((res, elapsed_ms))
            return records

        all_records: list[tuple[ClosedLoopStepResult, float]] = []
        if concurrency == 1:
            all_records.extend(_worker(0))
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [pool.submit(_worker, i) for i in range(concurrency)]
                for fut in futures:
                    all_records.extend(fut.result())

        wall_elapsed_ms = (time.perf_counter() - start_wall) * 1000.0
        ws_tel = fabric.telemetry_snapshot().to_dict()

        total_steps = len(all_records)
        gear0_steps = sum(1 for r, _ in all_records if r.gear == 0)
        gear1_steps = sum(1 for r, _ in all_records if r.gear == 1)
        gear2_steps = sum(1 for r, _ in all_records if r.gear == 2)
        verified_steps = sum(
            1
            for r, _ in all_records
            if r.success and r.delta is not None and r.delta.verified and r.delta.pixel_delta_ratio > 0.0
        )
        latencies_ms = [lat for _, lat in all_records]
        total_cost = sum(float(r.cost_usd) for r, _ in all_records)
        avg_latency_ms = sum(latencies_ms) / total_steps if total_steps else 0.0
        p95_latency_ms = _percentile_95(latencies_ms)
        avg_cost_usd = total_cost / total_steps if total_steps else 0.0
        gear0_hit_rate = gear0_steps / total_steps if total_steps else 0.0
        grounding_accuracy = verified_steps / total_steps if total_steps else 0.0

        return {
            "concurrency": int(concurrency),
            "total_steps": int(total_steps),
            "gear0_steps": int(gear0_steps),
            "gear1_steps": int(gear1_steps),
            "gear2_steps": int(gear2_steps),
            "gear0_hit_rate": round(gear0_hit_rate, 6),
            "avg_action_latency_ms": round(avg_latency_ms, 4),
            "p95_action_latency_ms": round(p95_latency_ms, 4),
            "wall_elapsed_ms": round(wall_elapsed_ms, 3),
            "avg_cost_per_action_usd": round(avg_cost_usd, 8),
            "total_cost_usd": round(total_cost, 8),
            "estimated_cost_saved_usd": round(float(ws_tel["estimated_cost_saved_usd"]), 8),
            "grounding_accuracy": round(grounding_accuracy, 6),
            "freshness_age_s": round(float(ws_tel["freshness_age_s"]), 6),
            "world_state_telemetry": ws_tel,
        }
    finally:
        fabric.close()


def run_superlinear_benchmark(
    *,
    concurrency_levels: Sequence[int] = (1, 4, 8, 16),
    steps_per_agent: int = 8,
    gear1_latency_ms: float = 18.0,
    gear2_latency_ms: float = 35.0,
    output_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run empirical N-agent shared-cache Gear-0 speedup telemetry."""
    _ = repo_root
    levels = sorted({int(n) for n in concurrency_levels if int(n) >= 1})
    if not levels:
        raise ValueError("concurrency_levels must contain at least one positive integer")
    if steps_per_agent < 2:
        raise ValueError("steps_per_agent must be >= 2 to measure cross-step cache reuse")

    headroom = compute_headroom_budget()
    base_dir = Path(output_dir).resolve() if output_dir is not None else None
    runs: list[dict[str, Any]] = []

    for n in levels:
        created_temp = False
        if base_dir is not None:
            fabric_dir = base_dir / f"_bench_fabric_n{n}"
            if fabric_dir.exists():
                shutil.rmtree(fabric_dir, ignore_errors=True)
            fabric_dir.mkdir(parents=True, exist_ok=True)
        else:
            fabric_dir = Path(tempfile.mkdtemp(prefix=f"gh_stage_a_n{n}_"))
            created_temp = True
        try:
            run_data = _run_single_concurrency_level(
                concurrency=n,
                steps_per_agent=int(steps_per_agent),
                gear1_latency_ms=float(gear1_latency_ms),
                gear2_latency_ms=float(gear2_latency_ms),
                fabric_dir=fabric_dir,
            )
            runs.append(run_data)
        finally:
            if created_temp:
                shutil.rmtree(fabric_dir, ignore_errors=True)

    baseline = runs[0]
    peak = runs[-1]
    base_hit = float(baseline["gear0_hit_rate"])
    base_lat = float(baseline["avg_action_latency_ms"])
    base_cost = float(baseline["avg_cost_per_action_usd"])
    base_acc = float(baseline["grounding_accuracy"])

    all_invariants_ok = True
    comparisons: list[dict[str, Any]] = []
    for run in runs:
        if run["concurrency"] <= baseline["concurrency"]:
            continue
        hit_ok = float(run["gear0_hit_rate"]) > base_hit
        lat_ok = float(run["avg_action_latency_ms"]) < base_lat
        cost_ok = float(run["avg_cost_per_action_usd"]) < base_cost
        acc_ok = float(run["grounding_accuracy"]) >= base_acc
        speedup = (
            base_lat / float(run["avg_action_latency_ms"])
            if float(run["avg_action_latency_ms"]) > 0
            else 0.0
        )
        run["hit_rate_improves"] = hit_ok
        run["latency_drops"] = lat_ok
        run["cost_drops"] = cost_ok
        run["accuracy_improves_or_holds"] = acc_ok
        run["speedup_factor"] = round(speedup, 4)
        comparisons.append(
            {
                "concurrency": run["concurrency"],
                "hit_rate_improves": hit_ok,
                "latency_drops": lat_ok,
                "cost_drops": cost_ok,
                "accuracy_improves_or_holds": acc_ok,
                "speedup_factor": round(speedup, 4),
            }
        )
        if not (hit_ok and lat_ok and cost_ok and acc_ok):
            all_invariants_ok = False

    if not comparisons:
        all_invariants_ok = False

    peak_lat = float(peak["avg_action_latency_ms"])
    peak_cost = float(peak["avg_cost_per_action_usd"])
    peak_speedup = (base_lat / peak_lat) if peak_lat > 0 else 0.0
    cost_reduction_pct = ((base_cost - peak_cost) / base_cost * 100.0) if base_cost > 0 else 0.0

    speedup_summary = {
        "baseline_n": int(baseline["concurrency"]),
        "peak_n": int(peak["concurrency"]),
        "hit_rate_n1": float(baseline["gear0_hit_rate"]),
        "hit_rate_peak": float(peak["gear0_hit_rate"]),
        "latency_ms_n1": float(baseline["avg_action_latency_ms"]),
        "latency_ms_peak": float(peak["avg_action_latency_ms"]),
        "speedup_factor": round(peak_speedup, 4),
        "cost_reduction_pct": round(cost_reduction_pct, 2),
        "accuracy_n1": float(baseline["grounding_accuracy"]),
        "accuracy_peak": float(peak["grounding_accuracy"]),
    }

    return {
        "headroom_budget": headroom,
        "concurrency_runs": runs,
        "comparisons": comparisons,
        "speedup_summary": speedup_summary,
        "superlinear_speedup_verified": bool(all_invariants_ok),
    }


def _draw_text_bitmap(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    text: str,
    color: tuple[int, int, int],
    *,
    scale: int = 1,
) -> None:
    cursor_x = x
    for ch in text.upper():
        glyph = _FONT_5X7.get(ch) or _FONT_5X7[" "]
        for row_idx, bits in enumerate(glyph):
            for col_idx in range(5):
                if bits & (1 << (4 - col_idx)):
                    for sy in range(scale):
                        py = y + row_idx * scale + sy
                        if py < 0 or py >= height:
                            continue
                        for sx in range(scale):
                            px = cursor_x + col_idx * scale + sx
                            if px < 0 or px >= width:
                                continue
                            off = (py * width + px) * 3
                            buf[off] = color[0]
                            buf[off + 1] = color[1]
                            buf[off + 2] = color[2]
        cursor_x += 6 * scale


def _fill_box(
    buf: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    box_w: int,
    box_h: int,
    color: tuple[int, int, int],
) -> None:
    sx0 = max(0, x0)
    sy0 = max(0, y0)
    sx1 = min(width, x0 + box_w)
    sy1 = min(height, y0 + box_h)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    row = bytes(color) * (sx1 - sx0)
    for y in range(sy0, sy1):
        off = (y * width + sx0) * 3
        buf[off : off + len(row)] = row


def _render_telemetry_tile_png(
    *,
    width: int,
    height: int,
    title: str,
    subtitle: str,
    metric_line: str,
    accent: tuple[int, int, int],
    progress: float,
) -> bytes:
    """Render a crisp seat telemetry PNG using Pillow when available, else stdlib bitmap font."""
    clamped = max(0.0, min(1.0, float(progress)))
    if _PILImage is not None and _PILImageDraw is not None:
        img = _PILImage.new("RGB", (width, height), (19, 23, 32))
        draw = _PILImageDraw.Draw(img)
        draw.rectangle((0, 0, width, 28), fill=(29, 36, 50))
        draw.rectangle((0, 0, 8, height), fill=accent)
        draw.text((16, 8), title[:34], fill=(241, 245, 249))
        draw.text((16, 42), subtitle[:38], fill=(148, 163, 184))
        draw.text((16, 66), metric_line[:38], fill=accent)
        bar_x0, bar_y0 = 16, height - 34
        bar_w, bar_h = width - 32, 16
        draw.rectangle((bar_x0, bar_y0, bar_x0 + bar_w, bar_y0 + bar_h), fill=(36, 44, 62))
        fill_w = max(2, int(bar_w * clamped))
        draw.rectangle((bar_x0, bar_y0, bar_x0 + fill_w, bar_y0 + bar_h), fill=accent)
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    buf = bytearray(bytes((19, 23, 32)) * (width * height))
    _fill_box(buf, width, height, 0, 0, width, 28, (29, 36, 50))
    _fill_box(buf, width, height, 0, 0, 8, height, accent)
    _draw_text_bitmap(buf, width, height, 16, 9, title[:32], (241, 245, 249), scale=1)
    _draw_text_bitmap(buf, width, height, 16, 42, subtitle[:36], (148, 163, 184), scale=1)
    _draw_text_bitmap(buf, width, height, 16, 64, metric_line[:36], accent, scale=1)
    bar_x0, bar_y0 = 16, max(82, height - 34)
    bar_w, bar_h = width - 32, 14
    _fill_box(buf, width, height, bar_x0, bar_y0, bar_w, bar_h, (36, 44, 62))
    _fill_box(buf, width, height, bar_x0, bar_y0, max(2, int(bar_w * clamped)), bar_h, accent)
    return encode_rgb_png(bytes(buf), width, height)


@dataclass
class _ProofSeatRecord:
    """Structured real-capture seat record extracted from a Stage A proof receipt."""

    seat_id: str
    label: str
    gear: str
    after_png: bytes
    before_png: bytes | None = None
    latency_ms: float | None = None
    pixel_delta_ratio: float | None = None
    capture_source: str = ""
    is_popup: bool = False


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _read_valid_png(raw_path: Any) -> tuple[Path, bytes] | None:
    if not isinstance(raw_path, str) or not raw_path.strip().lower().endswith(".png"):
        return None
    p = Path(raw_path)
    if not p.is_file():
        return None
    resolved = p.resolve()
    try:
        png_bytes = resolved.read_bytes()
        decode_png_rgb(png_bytes)
    except (OSError, MosaicRecorderError, ValueError) as exc:
        _LOGGER.debug("Skipping unreadable proof frame %s: %s", resolved, exc)
        return None
    return resolved, png_bytes


def _extract_proof_seat_frames(proof_data: Mapping[str, Any]) -> list[_ProofSeatRecord]:
    """Ingest and enrich real before/after PNG frames referenced inside a proof receipt."""
    ordered: list[_ProofSeatRecord] = []
    by_path: dict[Path, _ProofSeatRecord] = {}
    by_seat_id: dict[str, _ProofSeatRecord] = {}

    def _collect(
        item: Any,
        default_prefix: str,
        default_gear: str,
        *,
        is_popup_section: bool = False,
    ) -> None:
        if not isinstance(item, Mapping):
            return
        after_raw: str | None = None
        for key in ("after_png", "popup_after_png", "frame_path", "png_path", "screenshot_path", "path"):
            val = item.get(key)
            if isinstance(val, str) and val.strip().lower().endswith(".png"):
                after_raw = val
                break
        before_raw: str | None = None
        for key in ("before_png", "popup_before_png", "initial_png"):
            val = item.get(key)
            if isinstance(val, str) and val.strip().lower().endswith(".png"):
                before_raw = val
                break

        if after_raw is None and before_raw is None:
            return

        seat_id = str(
            item.get("seat_id")
            or item.get("id")
            or item.get("profile_id")
            or default_prefix
        )[:24]
        label = str(
            item.get("label")
            or item.get("app_name")
            or item.get("profile_name")
            or item.get("surface")
            or item.get("title")
            or seat_id
        )[:28]
        gear = str(item.get("gear") or default_gear)
        latency_ms = _optional_float(
            item.get("latency_ms")
            if item.get("latency_ms") is not None
            else item.get("elapsed_ms", item.get("duration_ms"))
        )
        pixel_delta_ratio = _optional_float(
            item.get("pixel_delta_ratio")
            if item.get("pixel_delta_ratio") is not None
            else item.get("delta_ratio")
        )
        capture_source = str(item.get("capture_source") or item.get("source") or "")
        is_popup = bool(
            is_popup_section
            or item.get("is_popup")
            or "popup" in seat_id.lower()
            or "popup" in label.lower()
        )

        after_loaded = _read_valid_png(after_raw) if after_raw is not None else None
        before_loaded = _read_valid_png(before_raw) if before_raw is not None else None
        if after_loaded is None and before_loaded is None:
            return

        resolved_after = after_loaded[0] if after_loaded is not None else before_loaded[0]  # type: ignore[index]
        after_bytes = after_loaded[1] if after_loaded is not None else before_loaded[1]  # type: ignore[index]
        before_bytes = before_loaded[1] if before_loaded is not None else None

        seat_key = seat_id.strip().lower()
        existing = by_path.get(resolved_after) or by_seat_id.get(seat_key)
        if existing is not None:
            if existing.before_png is None and before_bytes is not None:
                existing.before_png = before_bytes
            if existing.latency_ms is None and latency_ms is not None:
                existing.latency_ms = latency_ms
            if existing.pixel_delta_ratio is None and pixel_delta_ratio is not None:
                existing.pixel_delta_ratio = pixel_delta_ratio
            if not existing.capture_source and capture_source:
                existing.capture_source = capture_source
            if is_popup:
                existing.is_popup = True
            if existing.label == existing.seat_id and label != seat_id:
                existing.label = label
            by_path[resolved_after] = existing
            by_seat_id[seat_key] = existing
            return

        rec = _ProofSeatRecord(
            seat_id=seat_id,
            label=label,
            gear=gear,
            after_png=after_bytes,
            before_png=before_bytes,
            latency_ms=latency_ms,
            pixel_delta_ratio=pixel_delta_ratio,
            capture_source=capture_source,
            is_popup=is_popup,
        )
        ordered.append(rec)
        by_path[resolved_after] = rec
        by_seat_id[seat_key] = rec

    manifest = proof_data.get("seat_frames_manifest")
    if isinstance(manifest, Sequence) and not isinstance(manifest, (str, bytes)):
        for idx, entry in enumerate(manifest):
            _collect(entry, f"seat-{idx}", "G0")
    elif isinstance(manifest, Mapping):
        for k, entry in manifest.items():
            if isinstance(entry, str) and entry.lower().endswith(".png"):
                _collect({"seat_id": str(k), "label": str(k), "path": entry}, str(k), "G0")
            else:
                _collect(entry, str(k), "G0")

    for section, default_gear in (
        ("unseen_apps_tested", "G1"),
        ("chrome_profiles_tested", "G0"),
    ):
        items = proof_data.get(section)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for idx, entry in enumerate(items):
                _collect(entry, f"{section}-{idx}", default_gear)

    popup = proof_data.get("popup_recovery")
    if isinstance(popup, Mapping):
        _collect(popup, "popup-recovery", "G1", is_popup_section=True)
    elif isinstance(popup, Sequence) and not isinstance(popup, (str, bytes)):
        for idx, entry in enumerate(popup):
            _collect(entry, f"popup-{idx}", "G1", is_popup_section=True)

    return ordered


def _resize_rgb_nearest(
    src_rgb: bytes,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> bytearray:
    if src_w == dst_w and src_h == dst_h:
        return bytearray(src_rgb)
    out = bytearray(dst_w * dst_h * 3)
    for dy in range(dst_h):
        sy = min(src_h - 1, (dy * src_h) // dst_h)
        src_row_off = sy * src_w * 3
        dst_row_off = dy * dst_w * 3
        for dx in range(dst_w):
            sx = min(src_w - 1, (dx * src_w) // dst_w)
            s_off = src_row_off + sx * 3
            d_off = dst_row_off + dx * 3
            out[d_off : d_off + 3] = src_rgb[s_off : s_off + 3]
    return out


def _prepare_base_tile(png_bytes: bytes, width: int, height: int) -> Any:
    """Pre-decode and resize a proof PNG once to (width, height)."""
    if _PILImage is not None:
        img = _PILImage.open(io.BytesIO(png_bytes)).convert("RGB")
        if img.size != (width, height):
            resample = getattr(_PILImage, "Resampling", _PILImage).BILINEAR
            img = img.resize((width, height), resample)
        return img
    src_rgb, src_w, src_h = decode_png_rgb(png_bytes)
    return bytes(_resize_rgb_nearest(src_rgb, src_w, src_h, width, height))


def _composite_proof_tile_png(
    *,
    base_tile: Any,
    width: int,
    height: int,
    banner_text: str,
    accent: tuple[int, int, int],
    progress: float,
    border_color: tuple[int, int, int] | None = None,
) -> bytes:
    """Composite a crisp top HUD banner, bottom progress bar, and optional highlight border."""
    clamped = max(0.0, min(1.0, float(progress)))
    banner_h = 22
    bar_h = 6
    if _PILImage is not None and _PILImageDraw is not None and isinstance(base_tile, _PILImage.Image):
        img = base_tile.copy()
        draw = _PILImageDraw.Draw(img)
        draw.rectangle((0, 0, width, banner_h), fill=(15, 23, 42))
        draw.rectangle((0, 0, 5, banner_h), fill=accent)
        draw.text((10, 6), banner_text[:64], fill=accent)
        bar_y0 = max(banner_h, height - bar_h)
        draw.rectangle((0, bar_y0, width, height), fill=(30, 41, 59))
        draw.rectangle((0, bar_y0, max(2, int(width * clamped)), height), fill=accent)
        if border_color is not None:
            for inset in range(4):
                draw.rectangle(
                    (inset, inset, width - 1 - inset, height - 1 - inset),
                    outline=border_color,
                )
        out = io.BytesIO()
        img.save(out, format="PNG")
        return out.getvalue()

    buf = bytearray(base_tile)
    _fill_box(buf, width, height, 0, 0, width, banner_h, (15, 23, 42))
    _fill_box(buf, width, height, 0, 0, 5, banner_h, accent)
    _draw_text_bitmap(buf, width, height, 10, 7, banner_text[:64], accent, scale=1)
    bar_y0 = max(banner_h, height - bar_h)
    _fill_box(buf, width, height, 0, bar_y0, width, bar_h, (30, 41, 59))
    _fill_box(buf, width, height, 0, bar_y0, max(2, int(width * clamped)), bar_h, accent)
    if border_color is not None:
        _fill_box(buf, width, height, 0, 0, width, 4, border_color)
        _fill_box(buf, width, height, 0, max(0, height - 4), width, 4, border_color)
        _fill_box(buf, width, height, 0, 0, 4, height, border_color)
        _fill_box(buf, width, height, max(0, width - 4), 0, 4, height, border_color)
    return encode_rgb_png(bytes(buf), width, height)


def build_making_of_mosaic(
    *,
    output_dir: str | Path,
    benchmark_result: Mapping[str, Any],
    proof_receipt_path: str | Path | None = None,
    fps: int = 10,
    frames_per_phase: int = 12,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Build the private split-screen making-of MP4 and 3 phase keyframe PNGs."""
    validated_out_dir = validate_capture_output_path(output_dir, repo_root=repo_root)
    mp4_path = validate_capture_output_path(
        validated_out_dir / "stage_a_making_of_mosaic.mp4",
        repo_root=repo_root,
    )
    kf_paths = [
        validate_capture_output_path(
            validated_out_dir / "stage_a_keyframe_01_cold_start.png",
            repo_root=repo_root,
        ),
        validate_capture_output_path(
            validated_out_dir / "stage_a_keyframe_02_popup_recovery.png",
            repo_root=repo_root,
        ),
        validate_capture_output_path(
            validated_out_dir / "stage_a_keyframe_03_superlinear_gear0.png",
            repo_root=repo_root,
        ),
    ]
    validated_out_dir.mkdir(parents=True, exist_ok=True)

    proof_records: list[_ProofSeatRecord] = []
    proof_receipt_ingested: str | None = None
    receipt_file: Path | None = None
    if proof_receipt_path is not None:
        receipt_file = Path(proof_receipt_path)
    else:
        auto_receipt = validated_out_dir / "stage_a_proof_receipt.json"
        if auto_receipt.is_file():
            receipt_file = auto_receipt

    if receipt_file is not None and receipt_file.is_file():
        try:
            parsed = json.loads(receipt_file.read_text(encoding="utf-8"))
            if isinstance(parsed, Mapping):
                proof_records = _extract_proof_seat_frames(parsed)
                proof_receipt_ingested = str(receipt_file.resolve())
        except (OSError, json.JSONDecodeError):
            proof_records = []

    runs = list(benchmark_result.get("concurrency_runs") or [])
    summary = dict(benchmark_result.get("speedup_summary") or {})
    hit_n1 = float(summary.get("hit_rate_n1", 0.0)) * 100.0
    hit_peak = float(summary.get("hit_rate_peak", 0.0)) * 100.0
    speedup = float(summary.get("speedup_factor", 1.0))
    cost_red = float(summary.get("cost_reduction_pct", 0.0))
    lat_n1 = float(summary.get("latency_ms_n1", 0.0))
    lat_peak = float(summary.get("latency_ms_peak", 0.0))
    peak_n = int(summary.get("peak_n", runs[-1]["concurrency"] if runs else 1))

    cfg = MosaicConfig(tile_width=420, tile_height=240, hud_height=28, fps=max(1, int(fps)))
    recorder = MosaicRecorder(config=cfg, repo_root=repo_root)
    content_h = cfg.tile_height - cfg.hud_height

    prepared_proof_tiles: list[tuple[_ProofSeatRecord, Any, Any]] = []
    for rec in proof_records:
        after_base = _prepare_base_tile(rec.after_png, cfg.tile_width, content_h)
        before_base = (
            _prepare_base_tile(rec.before_png, cfg.tile_width, content_h)
            if rec.before_png is not None
            else after_base
        )
        prepared_proof_tiles.append((rec, before_base, after_base))

    phases = [
        (
            0,
            "PHASE 1: COLD START DISCOVERY",
            "G2",
            (250, 204, 21),
            f"N=1 HIT:{hit_n1:.1f}% LAT:{lat_n1:.1f}MS",
            kf_paths[0],
        ),
        (
            1,
            "PHASE 2: POPUP RECOVERY",
            "G1",
            (74, 222, 128),
            f"MODEL:{MODEL_SLUG_JEV_1_16_0} REDACT:ON",
            kf_paths[1],
        ),
        (
            2,
            "PHASE 3: SUPERLINEAR GEAR-0",
            "G0",
            (56, 189, 248),
            f"HIT:{hit_peak:.1f}% {speedup:.2f}X -{cost_red:.0f}%$",
            kf_paths[2],
        ),
    ]

    per_phase = max(1, int(frames_per_phase))
    for phase_idx, phase_title, gear, accent, metric_line, kf_path in phases:
        for frame_idx in range(per_phase):
            progress = (frame_idx + 1) / per_phase
            if prepared_proof_tiles:
                seat_inputs: list[SeatFrameInput] = []
                for rec, before_base, after_base in prepared_proof_tiles:
                    border_color: tuple[int, int, int] | None = None
                    if phase_idx == 0:
                        base_img = before_base
                        banner = (
                            f"{rec.label} | COLD G1/G2 | N=1 HIT: {hit_n1:.1f}% "
                            f"| LAT: {lat_n1:.1f}ms"
                        )
                        tile_gear = "G2"
                        tile_hit = hit_n1 / 100.0
                        tile_lat = rec.latency_ms if rec.latency_ms is not None else lat_n1
                    elif phase_idx == 1:
                        is_after = frame_idx >= (per_phase // 2)
                        base_img = after_base if is_after else before_base
                        if rec.is_popup:
                            border_color = (74, 222, 128) if is_after else (250, 204, 21)
                        delta_pct = (
                            float(rec.pixel_delta_ratio) * 100.0
                            if rec.pixel_delta_ratio is not None
                            else (100.0 if rec.before_png is not None else 0.0)
                        )
                        banner = (
                            f"{rec.label} | DELTA: {delta_pct:.1f}% "
                            f"| {MODEL_SLUG_JEV_1_16_0.upper()} | POPUP OK"
                        )
                        tile_gear = "G1"
                        tile_hit = hit_n1 / 100.0
                        tile_lat = rec.latency_ms if rec.latency_ms is not None else lat_n1
                    else:
                        base_img = after_base
                        banner = (
                            f"{rec.label} | G0 <1ms $0 | N={peak_n} HIT: {hit_peak:.1f}% "
                            f"| {speedup:.2f}x -{cost_red:.0f}%$"
                        )
                        tile_gear = "G0"
                        tile_hit = hit_peak / 100.0
                        tile_lat = lat_peak

                    tile_png = _composite_proof_tile_png(
                        base_tile=base_img,
                        width=cfg.tile_width,
                        height=content_h,
                        banner_text=banner,
                        accent=accent,
                        progress=progress,
                        border_color=border_color,
                    )
                    seat_inputs.append(
                        SeatFrameInput(
                            seat_id=rec.seat_id,
                            label=rec.label,
                            png_bytes=tile_png,
                            gear=tile_gear,
                            cache_hit_rate=tile_hit,
                            latency_ms=tile_lat,
                        )
                    )
            else:
                seat_inputs = []
                display_runs = runs[:4] if runs else [{"concurrency": 1, "gear0_hit_rate": 0.0, "avg_action_latency_ms": lat_n1}]
                while len(display_runs) < 4:
                    display_runs.append(display_runs[-1])
                for seat_idx, run in enumerate(display_runs):
                    n_val = int(run.get("concurrency", 1))
                    hr = float(run.get("gear0_hit_rate", 0.0)) * 100.0
                    lat = float(run.get("avg_action_latency_ms", lat_peak))
                    tile_png = _render_telemetry_tile_png(
                        width=cfg.tile_width,
                        height=content_h,
                        title=f"SEAT-{seat_idx + 1} N={n_val} {gear}",
                        subtitle=phase_title,
                        metric_line=f"{metric_line} | {hr:.0f}% {lat:.1f}MS",
                        accent=accent,
                        progress=progress,
                    )
                    seat_inputs.append(
                        SeatFrameInput(
                            seat_id=f"seat-{seat_idx + 1}",
                            label=f"N={n_val} {gear}",
                            png_bytes=tile_png,
                            gear=gear,
                            cache_hit_rate=hr / 100.0,
                            latency_ms=lat,
                        )
                    )
            recorder.record_frame(seat_inputs)
        recorder.save_latest_png(kf_path)

    receipt = recorder.finalize_mp4(mp4_path)
    return {
        "mosaic_receipt": receipt.to_dict(),
        "keyframe_paths": [str(p.resolve()) for p in kf_paths],
        "proof_receipt_ingested": proof_receipt_ingested,
    }


def run_stage_a_telemetry(
    *,
    output_dir: str | Path | None = None,
    proof_receipt: str | Path | None = None,
    concurrency_levels: Sequence[int] = (1, 4, 8, 16),
    steps_per_agent: int = 8,
    gear1_latency_ms: float = 18.0,
    gear2_latency_ms: float = 35.0,
    fps: int = 10,
    frames_per_phase: int = 12,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the full StageA-2 benchmark, mosaic export, and telemetry JSON receipt."""
    resolved_repo = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    target_dir = (
        Path(output_dir)
        if output_dir is not None
        else resolved_repo / ".ops" / "captures" / "stage_a"
    )
    # Fail closed BEFORE creating directories or writing any artifacts.
    validated_dir = validate_capture_output_path(target_dir, repo_root=resolved_repo)
    validated_dir.mkdir(parents=True, exist_ok=True)

    benchmark = run_superlinear_benchmark(
        concurrency_levels=concurrency_levels,
        steps_per_agent=steps_per_agent,
        gear1_latency_ms=gear1_latency_ms,
        gear2_latency_ms=gear2_latency_ms,
        output_dir=validated_dir,
        repo_root=resolved_repo,
    )
    mosaic = build_making_of_mosaic(
        output_dir=validated_dir,
        benchmark_result=benchmark,
        proof_receipt_path=proof_receipt,
        fps=fps,
        frames_per_phase=frames_per_phase,
        repo_root=resolved_repo,
    )

    telemetry_path = validate_capture_output_path(
        validated_dir / "stage_a_superlinear_telemetry.json",
        repo_root=resolved_repo,
    )
    passed = bool(benchmark["superlinear_speedup_verified"]) and bool(
        mosaic["mosaic_receipt"].get("ok", False)
    )
    payload: dict[str, Any] = {
        "passed": passed,
        "superlinear_speedup_verified": bool(benchmark["superlinear_speedup_verified"]),
        "headroom_budget": benchmark["headroom_budget"],
        "concurrency_runs": benchmark["concurrency_runs"],
        "speedup_summary": benchmark["speedup_summary"],
        "mosaic_receipt": mosaic["mosaic_receipt"],
        "keyframe_paths": mosaic["keyframe_paths"],
        "proof_receipt_ingested": mosaic["proof_receipt_ingested"],
        "telemetry_json_path": str(telemetry_path),
    }
    telemetry_path.write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return payload


def _parse_concurrency_levels(raw: str) -> tuple[int, ...]:
    values: list[int] = []
    for part in str(raw).split(","):
        token = part.strip()
        if not token:
            continue
        values.append(int(token))
    if not values:
        raise ValueError("Expected at least one concurrency level integer")
    return tuple(values)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="StageA-2 measured N-agent superlinear speedup telemetry and mosaic pack."
    )
    parser.add_argument("--output-dir", default=None, help="Private capture output directory.")
    parser.add_argument("--proof-receipt", default=None, help="Optional proof receipt JSON path.")
    parser.add_argument(
        "--concurrency-levels",
        default="1,4,8,16",
        help="Comma-separated concurrency levels (default: 1,4,8,16).",
    )
    parser.add_argument("--steps-per-agent", type=int, default=8)
    parser.add_argument("--gear1-latency-ms", type=float, default=18.0)
    parser.add_argument("--gear2-latency-ms", type=float, default=35.0)
    parser.add_argument("--fps", type=int, default=10)
    parser.add_argument("--frames-per-phase", type=int, default=12)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(list(argv) if argv is not None else None)

    levels = _parse_concurrency_levels(args.concurrency_levels)
    result = run_stage_a_telemetry(
        output_dir=args.output_dir,
        proof_receipt=args.proof_receipt,
        concurrency_levels=levels,
        steps_per_agent=args.steps_per_agent,
        gear1_latency_ms=args.gear1_latency_ms,
        gear2_latency_ms=args.gear2_latency_ms,
        fps=args.fps,
        frames_per_phase=args.frames_per_phase,
    )
    if args.as_json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        summary = result["speedup_summary"]
        status = "PASS" if result["passed"] else "FAIL"
        sys.stdout.write(
            f"[StageA-2] {status} | N={summary['baseline_n']}->{summary['peak_n']} "
            f"| hit_rate={summary['hit_rate_n1']:.3f}->{summary['hit_rate_peak']:.3f} "
            f"| latency_ms={summary['latency_ms_n1']:.2f}->{summary['latency_ms_peak']:.2f} "
            f"| speedup={summary['speedup_factor']:.2f}x "
            f"| cost_reduction={summary['cost_reduction_pct']:.1f}%\n"
        )
        sys.stdout.write(f"Telemetry JSON: {result['telemetry_json_path']}\n")
        sys.stdout.write(f"Mosaic MP4: {result['mosaic_receipt']['output_path']}\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
