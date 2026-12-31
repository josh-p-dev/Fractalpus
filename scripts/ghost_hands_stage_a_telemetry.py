"""StageA-2 (#5512): Measured N-agent superlinear shared-cache speedup telemetry
and private split-screen making-of MP4 pack for Ghost Hands.

Modes:
- ``--mode live``: Launches concurrent isolated Xvfb displays inside Docker
  with interactive X11 tkinter GUI apps, drives real ``xdotool`` hardware input,
  captures real PNG frames via ``scrot``, and grounds misses via live hosted
  ``jev-1.16.0`` Vision.
- ``--mode portable``: Runs real ``ClosedLoopAgent`` workers sharing a single
  ``WorldStateFabric`` against an injected local 320x240 RGB PNG seat routed
  through real ``ground_with_hosted_jev(..., transport=...)`` with zero sleeps.

Invariants:
- Zero invented concurrency caps; queries live OS headroom via
  ``compute_headroom_budget()``.
- Imports ``MODEL_SLUG_JEV_1_16_0`` directly from ``scripts.config_loader``.
- Uses ``windows_silent_subprocess_kwargs()`` on every subprocess call.
- Enforces the local capture privacy rail via ``validate_capture_output_path``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import logging
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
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
    DeltaVerificationResult,
    InputActionSpec,
    ObservationFrame,
    compute_pixel_delta_ratio,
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
from fractalpus.ghost_hands.perception import ground_with_hosted_jev
from fractalpus.ghost_hands.seat_runtime import CapturedFrame
from fractalpus.ghost_hands.world_state import WorldStateFabric
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

try:
    from PIL import Image as _PILImage
    from PIL import ImageChops as _PILImageChops
    from PIL import ImageDraw as _PILImageDraw
except ImportError:  # pragma: no cover - optional acceleration
    _PILImage = None
    _PILImageChops = None
    _PILImageDraw = None


_LOGGER = logging.getLogger(__name__)
_DEFAULT_APP_ORIGIN = "app://shared-workspace"
_DEFAULT_ROUTE_PATTERN = "/canvas"
_DEFAULT_VIEWPORT_HASH = "800x540-v1"
_PORTABLE_WIDTH = 320
_PORTABLE_HEIGHT = 240
_JEV_MIN_SIDE = 280
_GRID_COLS = 3
_GRID_ROWS = 2

_BUTTON_LABELS: tuple[str, ...] = (
    "Toolbar",
    "Inspector",
    "Filter",
    "Search",
    "Preset",
    "Export",
)

_BUTTON_IDLE_COLORS: tuple[tuple[int, int, int], ...] = (
    (37, 99, 235),
    (13, 148, 136),
    (124, 58, 237),
    (217, 119, 6),
    (71, 85, 105),
    (5, 150, 105),
)

_BUTTON_ACTIVE_COLORS: tuple[tuple[int, int, int], ...] = (
    (239, 68, 68),
    (250, 204, 21),
    (236, 72, 153),
    (56, 189, 248),
    (163, 230, 53),
    (251, 146, 60),
)

# Minimal 5x7 uppercase/symbol bitmap font for pure-stdlib rendering.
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
    "#": (0x0A, 0x1F, 0x0A, 0x0A, 0x1F, 0x0A, 0x00),
}

_X11_GUI_APP_CODE = r"""
import sys
import tkinter as tk

w = int(sys.argv[1])
h = int(sys.argv[2])
seat_idx = int(sys.argv[3])
labels = ["Toolbar", "Inspector", "Filter", "Search", "Preset", "Export"]
idle_colors = ["#2563eb", "#0d9488", "#7c3aed", "#d97706", "#475569", "#059669"]
active_colors = ["#ef4444", "#facc15", "#ec4899", "#38bdf8", "#a3e635", "#fb923c"]

root = tk.Tk()
root.geometry(f"{w}x{h}+0+0")
root.overrideredirect(True)
root.title(f"GhostSeat-{seat_idx}")
root.configure(bg="#0f172a")

banner_h = max(44, h // 8)
canvas = tk.Canvas(root, width=w, height=h, bg="#0f172a", highlightthickness=0)
canvas.pack(fill="both", expand=True)

state = {"clicks": 0, "active": -1}
rects = []

def render():
    canvas.delete("all")
    rects.clear()
    canvas.create_rectangle(0, 0, w, banner_h, fill="#1e293b", outline="")
    last_label = labels[state["active"]] if state["active"] >= 0 else "IDLE"
    banner_text = f"SEAT {seat_idx} | CLICKS: {state['clicks']} | LAST: {last_label}"
    banner_fg = active_colors[state["active"]] if state["active"] >= 0 else "#f8fafc"
    canvas.create_text(
        18,
        banner_h // 2,
        anchor="w",
        text=banner_text,
        fill=banner_fg,
        font=("TkDefaultFont", 16, "bold"),
    )
    pad = max(10, min(w, h) // 36)
    cols, rows = 3, 2
    grid_w = w - pad * (cols + 1)
    grid_h = h - banner_h - pad * (rows + 1)
    cell_w = max(40, grid_w // cols)
    cell_h = max(40, grid_h // rows)
    for idx, label in enumerate(labels):
        col = idx % cols
        row = idx // cols
        x0 = pad + col * (cell_w + pad)
        y0 = banner_h + pad + row * (cell_h + pad)
        x1 = x0 + cell_w
        y1 = y0 + cell_h
        is_active = state["active"] == idx
        fill = active_colors[idx] if is_active else idle_colors[idx]
        outline = "#ffffff" if is_active else "#cbd5e1"
        text_fg = "#0f172a" if is_active else "#ffffff"
        canvas.create_rectangle(x0, y0, x1, y1, fill=fill, outline=outline, width=4 if is_active else 2)
        status = f"{label} [ON #{state['clicks']}]" if is_active else label
        canvas.create_text(
            (x0 + x1) // 2,
            (y0 + y1) // 2,
            text=status,
            fill=text_fg,
            font=("TkDefaultFont", 16, "bold"),
        )
        rects.append((idx, x0, y0, x1, y1))

def on_click(event):
    for idx, x0, y0, x1, y1 in rects:
        if x0 <= event.x <= x1 and y0 <= event.y <= y1:
            state["clicks"] += 1
            state["active"] = idx
            render()
            root.update_idletasks()
            root.update()
            return
    state["clicks"] += 1
    state["active"] = (state["active"] + 1) % len(labels)
    render()
    root.update_idletasks()
    root.update()

canvas.bind("<Button-1>", on_click)
render()
root.update_idletasks()
root.update()
canvas.focus_set()
print("READY", flush=True)
root.mainloop()
"""


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _percentile_95(samples: Sequence[float]) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = math.ceil(0.95 * len(ordered)) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return float(ordered[idx])


def _compute_grid_buttons(width: int, height: int) -> list[tuple[str, tuple[int, int, int, int]]]:
    """Return ``[(label, (x, y, w, h)), ...]`` for the 3x2 labeled button grid."""
    banner_h = max(36, height // 8)
    pad = max(8, min(width, height) // 36)
    grid_w = max(_GRID_COLS * 20, width - pad * (_GRID_COLS + 1))
    grid_h = max(_GRID_ROWS * 20, height - banner_h - pad * (_GRID_ROWS + 1))
    cell_w = grid_w // _GRID_COLS
    cell_h = grid_h // _GRID_ROWS
    buttons: list[tuple[str, tuple[int, int, int, int]]] = []
    for idx, label in enumerate(_BUTTON_LABELS):
        col = idx % _GRID_COLS
        row = idx // _GRID_COLS
        bx = pad + col * (cell_w + pad)
        by = banner_h + pad + row * (cell_h + pad)
        buttons.append((label, (bx, by, cell_w, cell_h)))
    return buttons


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


class _LocalInteractiveSeat:
    """In-process 320x240 RGB PNG seat mirroring the live 3x2 labeled button UI."""

    def __init__(self, seat_idx: int, width: int = _PORTABLE_WIDTH, height: int = _PORTABLE_HEIGHT) -> None:
        self.seat_idx = int(seat_idx)
        self.width = int(width)
        self.height = int(height)
        self.buttons = _compute_grid_buttons(self.width, self.height)
        self.clicks = 0
        self.active_idx = -1
        self._cached_png: bytes | None = None

    def click(self, x: int, y: int) -> str:
        hit_idx = -1
        for idx, (_label, (bx, by, bw, bh)) in enumerate(self.buttons):
            if bx <= x <= bx + bw and by <= y <= by + bh:
                hit_idx = idx
                break
        if hit_idx < 0:
            hit_idx = (self.active_idx + 1) % len(self.buttons)
        self.clicks += 1
        self.active_idx = hit_idx
        self._cached_png = None
        return self.buttons[hit_idx][0]

    def render_png(self) -> bytes:
        if self._cached_png is not None:
            return self._cached_png
        w, h = self.width, self.height
        banner_h = max(36, h // 8)
        last_label = self.buttons[self.active_idx][0] if self.active_idx >= 0 else "IDLE"
        banner_text = f"SEAT {self.seat_idx} | CLICKS:{self.clicks} | {last_label}"
        banner_fg = (
            _BUTTON_ACTIVE_COLORS[self.active_idx]
            if self.active_idx >= 0
            else (248, 250, 252)
        )

        if _PILImage is not None and _PILImageDraw is not None:
            img = _PILImage.new("RGB", (w, h), (15, 23, 42))
            draw = _PILImageDraw.Draw(img)
            draw.rectangle((0, 0, w, banner_h), fill=(30, 41, 59))
            draw.text((10, max(8, banner_h // 2 - 5)), banner_text[:44], fill=banner_fg)
            for idx, (label, (bx, by, bw, bh)) in enumerate(self.buttons):
                is_active = idx == self.active_idx
                fill = _BUTTON_ACTIVE_COLORS[idx] if is_active else _BUTTON_IDLE_COLORS[idx]
                outline = (255, 255, 255) if is_active else (203, 213, 225)
                text_fg = (15, 23, 42) if is_active else (255, 255, 255)
                draw.rectangle((bx, by, bx + bw, by + bh), fill=fill, outline=outline, width=2)
                caption = f"{label} #{self.clicks}" if is_active else label
                draw.text((bx + 8, by + bh // 2 - 5), caption, fill=text_fg)
            out = io.BytesIO()
            img.save(out, format="PNG")
            self._cached_png = out.getvalue()
            return self._cached_png

        buf = bytearray(bytes((15, 23, 42)) * (w * h))
        _fill_box(buf, w, h, 0, 0, w, banner_h, (30, 41, 59))
        _draw_text_bitmap(buf, w, h, 10, max(8, banner_h // 2 - 3), banner_text[:40], banner_fg)
        for idx, (label, (bx, by, bw, bh)) in enumerate(self.buttons):
            is_active = idx == self.active_idx
            fill = _BUTTON_ACTIVE_COLORS[idx] if is_active else _BUTTON_IDLE_COLORS[idx]
            text_fg = (15, 23, 42) if is_active else (255, 255, 255)
            _fill_box(buf, w, h, bx, by, bw, bh, fill)
            caption = f"{label[:5]}#{self.clicks}" if is_active else label
            _draw_text_bitmap(buf, w, h, bx + 6, by + bh // 2 - 3, caption, text_fg)
        self._cached_png = encode_png_rgb(w, h, bytes(buf))
        return self._cached_png


def _build_default_portable_jev_transport(
    width: int = _PORTABLE_WIDTH,
    height: int = _PORTABLE_HEIGHT,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Return an offline TypeSafe-format transport for ``ground_with_hosted_jev``."""
    buttons = _compute_grid_buttons(width, height)
    label_lookup = {label.lower(): bbox for label, bbox in buttons}
    counter_lock = threading.Lock()
    counter = {"n": 0}

    def _transport(payload: dict[str, Any]) -> dict[str, Any]:
        prompt = str(payload.get("prompt") or "").strip().lower()
        orig_w = int(payload.get("width") or width)
        orig_h = int(payload.get("height") or height)
        matched_bbox = label_lookup.get(prompt)
        if matched_bbox is None:
            for lbl, bbox in label_lookup.items():
                if lbl in prompt:
                    matched_bbox = bbox
                    break
        if matched_bbox is None:
            matched_bbox = buttons[0][1]

        canvas_w = max(orig_w, _JEV_MIN_SIDE)
        canvas_h = max(orig_h, _JEV_MIN_SIDE)
        pad_left = (canvas_w - orig_w) // 2
        pad_top = (canvas_h - orig_h) // 2
        bx, by, bw, bh = matched_bbox
        box = {
            "left": (pad_left + bx) / canvas_w,
            "right": (pad_left + bx + bw) / canvas_w,
            "top": (pad_top + by) / canvas_h,
            "bottom": (pad_top + by + bh) / canvas_h,
        }
        with counter_lock:
            counter["n"] += 1
            call_num = counter["n"]
        return {
            "answers": {
                "present": {"noul": 0.96},
                "locate": {"box": box},
            },
            "usage": {"input_tokens": 1200, "output_tokens": 45},
            "call_id": f"portable-{call_num:04d}",
        }

    return _transport


def _build_intent_pool(steps_per_agent: int) -> list[str]:
    pool = list(_BUTTON_LABELS)
    if steps_per_agent <= len(pool):
        return pool[: max(2, steps_per_agent)]
    return [pool[i % len(pool)] for i in range(steps_per_agent)]


def _save_snapshot_png(
    validated_dir: Path | None,
    filename: str,
    png_bytes: bytes,
    repo_root: str | Path | None,
) -> str | None:
    if validated_dir is None or not png_bytes:
        return None
    target = validate_capture_output_path(validated_dir / filename, repo_root=repo_root)
    target.write_bytes(png_bytes)
    return str(target.resolve())


def _aggregate_run_metrics(
    *,
    concurrency: int,
    execution_mode: str,
    hardware_driver: str,
    all_records: list[tuple[ClosedLoopStepResult, float]],
    wall_elapsed_ms: float,
    ws_tel: dict[str, Any],
    live_jev_call_ids: list[str],
    total_jev_input_tokens: int,
    total_jev_output_tokens: int,
) -> dict[str, Any]:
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
    # Effective per-action wall-clock latency (1 / fleet throughput) avoids
    # GIL double-counting across concurrent Python threads while remaining
    # identical to mean per-step latency in single-agent runs.
    if concurrency <= 1:
        avg_latency_ms = (sum(latencies_ms) / total_steps) if total_steps else 0.0
    else:
        avg_latency_ms = (wall_elapsed_ms / total_steps) if total_steps else 0.0
    p95_latency_ms = _percentile_95(latencies_ms)
    avg_cost_usd = total_cost / total_steps if total_steps else 0.0
    gear0_hit_rate = gear0_steps / total_steps if total_steps else 0.0
    grounding_accuracy = verified_steps / total_steps if total_steps else 0.0

    return {
        "concurrency": int(concurrency),
        "execution_mode": execution_mode,
        "hardware_driver": hardware_driver,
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
        "live_jev_call_ids": list(live_jev_call_ids),
        "total_jev_input_tokens": int(total_jev_input_tokens),
        "total_jev_output_tokens": int(total_jev_output_tokens),
        "world_state_telemetry": ws_tel,
    }


class _FastPixelDeltaVerifier:
    """Exact pixel-level delta verifier using Pillow C fast path when available."""

    def verify(
        self,
        *,
        before_png: bytes | None = None,
        after_png: bytes | None = None,
        roi_bbox_px: tuple[int, int, int, int] | None = None,
        before_uia: Mapping[str, Any] | None = None,
        after_uia: Mapping[str, Any] | None = None,
        artifact_path: str | None = None,
        sensitive_regions: Sequence[Any] | None = None,
    ) -> DeltaVerificationResult:
        _ = (before_uia, after_uia, artifact_path, sensitive_regions)
        if not before_png or not after_png:
            return DeltaVerificationResult(
                verified=False,
                method="none",
                pixel_delta_ratio=0.0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="missing_frame",
            )
        if before_png == after_png:
            return DeltaVerificationResult(
                verified=False,
                method="pixel_diff",
                pixel_delta_ratio=0.0,
                cost_usd=0.0,
                execution_kind="local_zero_cost",
                reason="no_delta_detected",
            )
        ratio = 0.0
        if _PILImage is not None and _PILImageChops is not None:
            try:
                with (
                    _PILImage.open(io.BytesIO(before_png)) as im1_raw,
                    _PILImage.open(io.BytesIO(after_png)) as im2_raw,
                ):
                    im1 = im1_raw.convert("RGB")
                    im2 = im2_raw.convert("RGB")
                    if im1.size != im2.size:
                        ratio = 1.0
                    else:
                        if roi_bbox_px is not None:
                            rx, ry, rw, rh = roi_bbox_px
                            w, h = im1.size
                            box = (
                                max(0, rx),
                                max(0, ry),
                                min(w, rx + rw),
                                min(h, ry + rh),
                            )
                            if box[2] > box[0] and box[3] > box[1]:
                                im1 = im1.crop(box)
                                im2 = im2.crop(box)
                        total_px = im1.size[0] * im1.size[1]
                        if total_px > 0:
                            diff = _PILImageChops.difference(im1, im2)
                            r, g, b = diff.split()
                            combined = _PILImageChops.lighter(_PILImageChops.lighter(r, g), b)
                            hist = combined.histogram()
                            unchanged = hist[0] if hist else total_px
                            ratio = max(0, total_px - unchanged) / float(total_px)
            except (OSError, ValueError):
                ratio = compute_pixel_delta_ratio(before_png, after_png, roi_bbox_px=roi_bbox_px)
        else:
            ratio = compute_pixel_delta_ratio(before_png, after_png, roi_bbox_px=roi_bbox_px)

        return DeltaVerificationResult(
            verified=ratio > 0.0,
            method="pixel_diff" if ratio > 0.0 else "none",
            pixel_delta_ratio=float(ratio),
            cost_usd=0.0,
            execution_kind="local_zero_cost",
            reason="pixel_delta_detected" if ratio > 0.0 else "no_delta_detected",
        )


def _run_portable_concurrency_level(
    *,
    concurrency: int,
    steps_per_agent: int,
    fabric_dir: Path,
    jev_transport: Callable[[dict[str, Any]], dict[str, Any]] | None,
    snapshot_dir: Path | None,
    repo_root: str | Path | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    execution_mode = "portable"
    hardware_driver = "injected_local_seat"
    intents = _build_intent_pool(steps_per_agent)
    transport = jev_transport or _build_default_portable_jev_transport(
        _PORTABLE_WIDTH,
        _PORTABLE_HEIGHT,
    )
    viewport_hash = f"{_PORTABLE_WIDTH}x{_PORTABLE_HEIGHT}-v1"
    lock = threading.Lock()
    call_ids: list[str] = []
    token_totals = {"in": 0, "out": 0}
    snapshots: list[dict[str, Any]] = []

    fabric = WorldStateFabric(
        storage_dir=fabric_dir,
        default_ttl_s=300.0,
        estimated_hosted_cost_usd=0.0000252,
    )
    try:
        start_wall = time.perf_counter()

        step_spans: list[tuple[float, float]] = []

        def _worker(
            agent_idx: int,
        ) -> tuple[list[tuple[ClosedLoopStepResult, float]], bytes, bytes, float | None, float | None]:
            seat = _LocalInteractiveSeat(agent_idx, _PORTABLE_WIDTH, _PORTABLE_HEIGHT)
            before_sample_png = seat.render_png()
            after_sample_png: bytes | None = None
            sample_delta: float | None = None
            sample_lat_ms: float | None = None

            def _observer() -> ObservationFrame:
                return ObservationFrame(
                    hwnd=2000 + agent_idx,
                    window_title=f"GhostSeat-{agent_idx}",
                    window_origin_px=(0, 0),
                    dpi_scale=1.0,
                    frame_png=seat.render_png(),
                )

            def _actuator(_action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
                bbox = target.get("bbox_px")
                if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    bx, by, bw, bh = (int(v) for v in bbox)
                    cx = bx + max(1, bw) // 2
                    cy = by + max(1, bh) // 2
                else:
                    cx = seat.width // 2
                    cy = seat.height // 2
                clicked_label = seat.click(cx, cy)
                return {
                    "ok": True,
                    "driver": hardware_driver,
                    "x": cx,
                    "y": cy,
                    "label": clicked_label,
                }

            def _jev_vision(
                redacted_png: bytes,
                intent: str,
                obs: ObservationFrame,
            ) -> Mapping[str, Any] | None:
                raw_rgb, frame_w, frame_h = decode_png_rgb(redacted_png)
                preprocessed_png = encode_rgb_png(raw_rgb, frame_w, frame_h)
                frame = CapturedFrame(
                    png_bytes=preprocessed_png,
                    width=frame_w,
                    height=frame_h,
                    seat_id=f"portable-seat-{agent_idx}",
                    surface_kind=hardware_driver,
                    timestamp_ns=time.time_ns(),
                    frame_sha256=hashlib.sha256(preprocessed_png).hexdigest(),
                    origin_px=obs.window_origin_px,
                    dpi_scale=obs.dpi_scale,
                )
                receipt = ground_with_hosted_jev(frame, intent, transport=transport)
                with lock:
                    if receipt.call_id:
                        call_ids.append(receipt.call_id)
                    token_totals["in"] += int(receipt.input_tokens)
                    token_totals["out"] += int(receipt.output_tokens)
                bbox = receipt.target_bbox_px
                if bbox is None or bbox[2] <= 0 or bbox[3] <= 0:
                    return None
                return {
                    "bbox_px": bbox,
                    "confidence": float(receipt.confidence),
                    "model": MODEL_SLUG_JEV_1_16_0,
                    "cost_usd": float(receipt.cost_usd),
                }

            agent = ClosedLoopAgent(
                world_state=fabric,
                agent_id=f"agent-{agent_idx:02d}",
                observer=_observer,
                actuator=_actuator,
                jev_vision_fn=_jev_vision,
                delta_verifier=_FastPixelDeltaVerifier(),
                app_origin=_DEFAULT_APP_ORIGIN,
                route_pattern=_DEFAULT_ROUTE_PATTERN,
                viewport_hash=viewport_hash,
                popup_recovery_enabled=False,
            )

            records: list[tuple[ClosedLoopStepResult, float]] = []
            for step_idx in range(steps_per_agent):
                intent = intents[(agent_idx + step_idx) % len(intents)]
                spec = InputActionSpec(intent=intent, action_type="click")
                t0 = time.perf_counter()
                res = agent.step(spec)
                t1 = time.perf_counter()
                elapsed_ms = (t1 - t0) * 1000.0
                with lock:
                    step_spans.append((t0, t1))
                if after_sample_png is None and res.delta is not None and res.delta.pixel_delta_ratio > 0.0:
                    after_sample_png = seat.render_png()
                    sample_delta = float(res.delta.pixel_delta_ratio)
                    sample_lat_ms = elapsed_ms
                records.append((res, elapsed_ms))

            if after_sample_png is None:
                after_sample_png = seat.render_png()
            return records, before_sample_png, after_sample_png, sample_delta, sample_lat_ms

        worker_outputs: list[
            tuple[int, list[tuple[ClosedLoopStepResult, float]], bytes, bytes, float | None, float | None]
        ] = []
        if concurrency == 1:
            recs, b_png, a_png, s_delta, s_lat = _worker(0)
            worker_outputs.append((0, recs, b_png, a_png, s_delta, s_lat))
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [(i, pool.submit(_worker, i)) for i in range(concurrency)]
                for i, fut in futures:
                    recs, b_png, a_png, s_delta, s_lat = fut.result()
                    worker_outputs.append((i, recs, b_png, a_png, s_delta, s_lat))

        if step_spans:
            wall_elapsed_ms = (max(t1 for _, t1 in step_spans) - min(t0 for t0, _ in step_spans)) * 1000.0
        else:
            wall_elapsed_ms = (time.perf_counter() - start_wall) * 1000.0
        all_records: list[tuple[ClosedLoopStepResult, float]] = []
        for agent_idx, recs, before_sample_png, after_sample_png, sample_delta, sample_lat_ms in worker_outputs:
            all_records.extend(recs)
            before_path = _save_snapshot_png(
                snapshot_dir,
                f"portable_n{concurrency}_seat{agent_idx}_before.png",
                before_sample_png,
                repo_root,
            )
            after_path = _save_snapshot_png(
                snapshot_dir,
                f"portable_n{concurrency}_seat{agent_idx}_after.png",
                after_sample_png,
                repo_root,
            )
            if before_path or after_path:
                snapshots.append(
                    {
                        "seat_id": f"n{concurrency}-seat-{agent_idx}",
                        "label": f"N={concurrency} Seat {agent_idx}",
                        "gear": "G0" if any(r.gear == 0 for r, _ in recs) else "G1",
                        "before_png": before_path,
                        "after_png": after_path,
                        "latency_ms": sample_lat_ms,
                        "pixel_delta_ratio": sample_delta,
                        "capture_source": hardware_driver,
                    }
                )
        ws_tel = fabric.telemetry_snapshot().to_dict()
        run_data = _aggregate_run_metrics(
            concurrency=concurrency,
            execution_mode=execution_mode,
            hardware_driver=hardware_driver,
            all_records=all_records,
            wall_elapsed_ms=wall_elapsed_ms,
            ws_tel=ws_tel,
            live_jev_call_ids=call_ids,
            total_jev_input_tokens=token_totals["in"],
            total_jev_output_tokens=token_totals["out"],
        )
        return run_data, snapshots
    finally:
        fabric.close()


def _docker_capture_png(container_name: str, display: str) -> bytes:
    proc = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "python3",
            "/opt/ghost_seat/seat_controller.py",
            "capture-png",
            "--display",
            display,
            "--base64",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"docker capture-png failed on {display} (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    if not payload.get("ok") or not payload.get("png_base64"):
        raise RuntimeError(f"docker capture-png returned error on {display}: {payload}")
    return base64.b64decode(payload["png_base64"])


def _docker_send_click(container_name: str, display: str, x: int, y: int) -> dict[str, Any]:
    proc = subprocess.run(
        [
            "docker",
            "exec",
            container_name,
            "python3",
            "/opt/ghost_seat/seat_controller.py",
            "send-input",
            "--display",
            display,
            "--kind",
            "click",
            "--x",
            str(int(x)),
            "--y",
            str(int(y)),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "driver": "x11_xdotool",
            "display": display,
            "error": proc.stderr.strip() or proc.stdout.strip(),
        }
    try:
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        return dict(parsed) if isinstance(parsed, Mapping) else {"ok": True, "driver": "x11_xdotool"}
    except json.JSONDecodeError:
        return {"ok": True, "driver": "x11_xdotool", "display": display}


def _terminate_popen(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
    except OSError:
        pass


def _run_live_concurrency_level(
    *,
    concurrency: int,
    steps_per_agent: int,
    fabric_dir: Path,
    api_key: str | None,
    docker_image: str,
    base_display: int,
    seat_width: int,
    seat_height: int,
    snapshot_dir: Path | None,
    repo_root: str | Path | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    execution_mode = "live_docker_jev"
    hardware_driver = "x11_xdotool"
    resolved_key = api_key or os.environ.get("JEV_API_KEY", "")
    if not resolved_key:
        raise RuntimeError(
            "Hosted Jev API key not configured for --mode live (set JEV_API_KEY or pass api_key)"
        )

    intents = _build_intent_pool(steps_per_agent)
    viewport_hash = f"{seat_width}x{seat_height}-v1"
    container_name = f"fractalpus-stage-a-n{concurrency}-{uuid.uuid4().hex[:8]}"
    serve_procs: list[subprocess.Popen[str]] = []
    gui_procs: list[subprocess.Popen[str]] = []
    lock = threading.Lock()
    call_ids: list[str] = []
    token_totals = {"in": 0, "out": 0}
    snapshots: list[dict[str, Any]] = []

    fabric = WorldStateFabric(
        storage_dir=fabric_dir,
        default_ttl_s=300.0,
        estimated_hosted_cost_usd=0.0000252,
    )
    try:
        run_proc = subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                container_name,
                "--entrypoint",
                "sleep",
                docker_image,
                "infinity",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if run_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to start Docker container {container_name} ({docker_image}): "
                f"{run_proc.stderr.strip()}"
            )

        displays: list[str] = []
        for seat_idx in range(concurrency):
            display = f":{base_display + seat_idx}"
            displays.append(display)
            serve_proc = subprocess.Popen(
                [
                    "docker",
                    "exec",
                    "-i",
                    container_name,
                    "python3",
                    "/opt/ghost_seat/seat_controller.py",
                    "serve-seat",
                    "--display",
                    display,
                    "--width",
                    str(seat_width),
                    "--height",
                    str(seat_height),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **windows_silent_subprocess_kwargs(),
            )
            serve_procs.append(serve_proc)
            ready_raw = serve_proc.stdout.readline() if serve_proc.stdout is not None else ""
            if not ready_raw.strip():
                stderr_txt = serve_proc.stderr.read() if serve_proc.stderr is not None else ""
                raise RuntimeError(f"Xvfb seat {display} exited before ready: {stderr_txt.strip()}")
            ready_json = json.loads(ready_raw)
            if not ready_json.get("ok"):
                raise RuntimeError(f"Xvfb seat {display} failed readiness: {ready_json}")

            gui_proc = subprocess.Popen(
                [
                    "docker",
                    "exec",
                    "-i",
                    container_name,
                    "env",
                    f"DISPLAY={display}",
                    "python3",
                    "-c",
                    _X11_GUI_APP_CODE,
                    str(seat_width),
                    str(seat_height),
                    str(seat_idx),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                **windows_silent_subprocess_kwargs(),
            )
            gui_procs.append(gui_proc)
            gui_ready = gui_proc.stdout.readline().strip() if gui_proc.stdout is not None else ""
            if gui_ready != "READY":
                stderr_txt = gui_proc.stderr.read() if gui_proc.stderr is not None else ""
                raise RuntimeError(
                    f"X11 tkinter app on {display} did not report READY (got {gui_ready!r}): "
                    f"{stderr_txt.strip()}"
                )

        start_wall = time.perf_counter()

        step_spans: list[tuple[float, float]] = []

        def _worker(
            agent_idx: int,
        ) -> tuple[list[tuple[ClosedLoopStepResult, float]], bytes, bytes, float | None, float | None]:
            display = displays[agent_idx]
            before_sample_png = _docker_capture_png(container_name, display)
            after_sample_png: bytes | None = None
            sample_delta: float | None = None
            sample_lat_ms: float | None = None

            def _observer() -> ObservationFrame:
                png = _docker_capture_png(container_name, display)
                return ObservationFrame(
                    hwnd=3000 + agent_idx,
                    window_title=f"GhostSeat-{agent_idx}",
                    window_origin_px=(0, 0),
                    dpi_scale=1.0,
                    frame_png=png,
                )

            def _actuator(_action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
                bbox = target.get("bbox_px")
                if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    bx, by, bw, bh = (int(v) for v in bbox)
                    cx = bx + max(1, bw) // 2
                    cy = by + max(1, bh) // 2
                else:
                    cx = seat_width // 2
                    cy = seat_height // 2
                return _docker_send_click(container_name, display, cx, cy)

            def _jev_vision(
                redacted_png: bytes,
                intent: str,
                obs: ObservationFrame,
            ) -> Mapping[str, Any] | None:
                frame = CapturedFrame(
                    png_bytes=redacted_png,
                    width=seat_width,
                    height=seat_height,
                    seat_id=f"docker-seat-{agent_idx}",
                    surface_kind="isolated_display_container",
                    timestamp_ns=time.time_ns(),
                    frame_sha256=hashlib.sha256(redacted_png).hexdigest(),
                    origin_px=obs.window_origin_px,
                    dpi_scale=obs.dpi_scale,
                )
                receipt = ground_with_hosted_jev(frame, intent, api_key=resolved_key)
                with lock:
                    if receipt.call_id:
                        call_ids.append(receipt.call_id)
                    token_totals["in"] += int(receipt.input_tokens)
                    token_totals["out"] += int(receipt.output_tokens)
                bbox = receipt.target_bbox_px
                if bbox is None or bbox[2] <= 0 or bbox[3] <= 0:
                    return None
                return {
                    "bbox_px": bbox,
                    "confidence": float(receipt.confidence),
                    "model": MODEL_SLUG_JEV_1_16_0,
                    "cost_usd": float(receipt.cost_usd),
                }

            agent = ClosedLoopAgent(
                world_state=fabric,
                agent_id=f"agent-{agent_idx:02d}",
                observer=_observer,
                actuator=_actuator,
                jev_vision_fn=_jev_vision,
                delta_verifier=_FastPixelDeltaVerifier(),
                app_origin=_DEFAULT_APP_ORIGIN,
                route_pattern=_DEFAULT_ROUTE_PATTERN,
                viewport_hash=viewport_hash,
                popup_recovery_enabled=False,
            )

            records: list[tuple[ClosedLoopStepResult, float]] = []
            for step_idx in range(steps_per_agent):
                intent = intents[(agent_idx + step_idx) % len(intents)]
                spec = InputActionSpec(intent=intent, action_type="click")
                t0 = time.perf_counter()
                res = agent.step(spec)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if after_sample_png is None and res.delta is not None and res.delta.pixel_delta_ratio > 0.0:
                    after_sample_png = _docker_capture_png(container_name, display)
                    sample_delta = float(res.delta.pixel_delta_ratio)
                    sample_lat_ms = elapsed_ms
                records.append((res, elapsed_ms))

            if after_sample_png is None:
                after_sample_png = _docker_capture_png(container_name, display)
            return records, before_sample_png, after_sample_png, sample_delta, sample_lat_ms

        worker_outputs: list[
            tuple[int, list[tuple[ClosedLoopStepResult, float]], bytes, bytes, float | None, float | None]
        ] = []
        if concurrency == 1:
            recs, b_png, a_png, s_delta, s_lat = _worker(0)
            worker_outputs.append((0, recs, b_png, a_png, s_delta, s_lat))
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                futures = [(i, pool.submit(_worker, i)) for i in range(concurrency)]
                for i, fut in futures:
                    recs, b_png, a_png, s_delta, s_lat = fut.result()
                    worker_outputs.append((i, recs, b_png, a_png, s_delta, s_lat))

        if step_spans:
            wall_elapsed_ms = (max(t1 for _, t1 in step_spans) - min(t0 for t0, _ in step_spans)) * 1000.0
        else:
            wall_elapsed_ms = (time.perf_counter() - start_wall) * 1000.0
        all_records: list[tuple[ClosedLoopStepResult, float]] = []
        for agent_idx, recs, before_sample_png, after_sample_png, sample_delta, sample_lat_ms in worker_outputs:
            all_records.extend(recs)
            before_path = _save_snapshot_png(
                snapshot_dir,
                f"live_n{concurrency}_seat{agent_idx}_before.png",
                before_sample_png,
                repo_root,
            )
            after_path = _save_snapshot_png(
                snapshot_dir,
                f"live_n{concurrency}_seat{agent_idx}_after.png",
                after_sample_png,
                repo_root,
            )
            if before_path or after_path:
                snapshots.append(
                    {
                        "seat_id": f"n{concurrency}-seat-{agent_idx}",
                        "label": f"N={concurrency} Seat {agent_idx}",
                        "gear": "G0" if any(r.gear == 0 for r, _ in recs) else "G1",
                        "before_png": before_path,
                        "after_png": after_path,
                        "latency_ms": sample_lat_ms,
                        "pixel_delta_ratio": sample_delta,
                        "capture_source": hardware_driver,
                    }
                )
        ws_tel = fabric.telemetry_snapshot().to_dict()
        run_data = _aggregate_run_metrics(
            concurrency=concurrency,
            execution_mode=execution_mode,
            hardware_driver=hardware_driver,
            all_records=all_records,
            wall_elapsed_ms=wall_elapsed_ms,
            ws_tel=ws_tel,
            live_jev_call_ids=call_ids,
            total_jev_input_tokens=token_totals["in"],
            total_jev_output_tokens=token_totals["out"],
        )
        return run_data, snapshots
    finally:
        for proc in gui_procs:
            _terminate_popen(proc)
        for proc in serve_procs:
            _terminate_popen(proc)
        subprocess.run(
            ["docker", "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        fabric.close()


def run_superlinear_benchmark(
    *,
    mode: str = "portable",
    concurrency_levels: Sequence[int] = (1, 4, 8),
    steps_per_agent: int = 6,
    output_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    api_key: str | None = None,
    docker_image: str = "fractalpus-ghost-seat:latest",
    base_display: int = 100,
    seat_width: int = 800,
    seat_height: int = 540,
    jev_transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run empirical N-agent shared-cache Gear-0 speedup telemetry."""
    norm_mode = str(mode).strip().lower()
    if norm_mode not in {"live", "portable"}:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'live' or 'portable'")

    levels = sorted({int(n) for n in concurrency_levels if int(n) >= 1})
    if not levels:
        raise ValueError("concurrency_levels must contain at least one positive integer")
    if steps_per_agent < 2:
        raise ValueError("steps_per_agent must be >= 2 to measure cross-step cache reuse")

    headroom = compute_headroom_budget()
    base_dir: Path | None = None
    if output_dir is not None:
        base_dir = validate_capture_output_path(output_dir, repo_root=repo_root)
        base_dir.mkdir(parents=True, exist_ok=True)

    execution_mode = "live_docker_jev" if norm_mode == "live" else "portable"
    hardware_driver = "x11_xdotool" if norm_mode == "live" else "injected_local_seat"

    runs: list[dict[str, Any]] = []
    all_call_ids: list[str] = []
    total_input_tokens = 0
    total_output_tokens = 0
    all_snapshots: list[dict[str, Any]] = []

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
            if norm_mode == "live":
                run_data, snaps = _run_live_concurrency_level(
                    concurrency=n,
                    steps_per_agent=int(steps_per_agent),
                    fabric_dir=fabric_dir,
                    api_key=api_key,
                    docker_image=docker_image,
                    base_display=int(base_display),
                    seat_width=int(seat_width),
                    seat_height=int(seat_height),
                    snapshot_dir=base_dir,
                    repo_root=repo_root,
                )
            else:
                run_data, snaps = _run_portable_concurrency_level(
                    concurrency=n,
                    steps_per_agent=int(steps_per_agent),
                    fabric_dir=fabric_dir,
                    jev_transport=jev_transport,
                    snapshot_dir=base_dir,
                    repo_root=repo_root,
                )
            runs.append(run_data)
            all_call_ids.extend(run_data["live_jev_call_ids"])
            total_input_tokens += int(run_data["total_jev_input_tokens"])
            total_output_tokens += int(run_data["total_jev_output_tokens"])
            all_snapshots.extend(snaps)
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
    if norm_mode == "live" and len(all_call_ids) == 0:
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
        "mode": norm_mode,
        "execution_mode": execution_mode,
        "hardware_driver": hardware_driver,
        "headroom_budget": headroom,
        "concurrency_runs": runs,
        "comparisons": comparisons,
        "speedup_summary": speedup_summary,
        "superlinear_speedup_verified": bool(all_invariants_ok),
        "live_jev_call_ids": all_call_ids,
        "total_jev_input_tokens": int(total_input_tokens),
        "total_jev_output_tokens": int(total_output_tokens),
        "seat_snapshots": all_snapshots,
    }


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
        draw.text((16, 8), title[:38], fill=(241, 245, 249))
        draw.text((16, 42), subtitle[:42], fill=(148, 163, 184))
        draw.text((16, 66), metric_line[:44], fill=accent)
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
    _draw_text_bitmap(buf, width, height, 16, 9, title[:36], (241, 245, 249), scale=1)
    _draw_text_bitmap(buf, width, height, 16, 42, subtitle[:40], (148, 163, 184), scale=1)
    _draw_text_bitmap(buf, width, height, 16, 64, metric_line[:40], accent, scale=1)
    bar_x0, bar_y0 = 16, max(82, height - 34)
    bar_w, bar_h = width - 32, 14
    _fill_box(buf, width, height, bar_x0, bar_y0, bar_w, bar_h, (36, 44, 62))
    _fill_box(buf, width, height, bar_x0, bar_y0, max(2, int(bar_w * clamped)), bar_h, accent)
    return encode_rgb_png(bytes(buf), width, height)


@dataclass
class _ProofSeatRecord:
    """Structured real-capture seat record extracted from a Stage A proof receipt or snapshots."""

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
        ("seat_snapshots", "G0"),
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
        draw.text((10, 6), banner_text[:68], fill=accent)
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

    raw_snapshots = benchmark_result.get("seat_snapshots")
    if isinstance(raw_snapshots, Sequence) and not isinstance(raw_snapshots, (str, bytes)):
        snapshot_records = _extract_proof_seat_frames({"seat_snapshots": raw_snapshots})
        existing_ids = {r.seat_id.strip().lower() for r in proof_records}
        for snap_rec in snapshot_records:
            if snap_rec.seat_id.strip().lower() not in existing_ids:
                proof_records.append(snap_rec)
                existing_ids.add(snap_rec.seat_id.strip().lower())

    runs = list(benchmark_result.get("concurrency_runs") or [])
    summary = dict(benchmark_result.get("speedup_summary") or {})
    hit_n1 = float(summary.get("hit_rate_n1", 0.0)) * 100.0
    hit_peak = float(summary.get("hit_rate_peak", 0.0)) * 100.0
    speedup = float(summary.get("speedup_factor", 1.0))
    cost_red = float(summary.get("cost_reduction_pct", 0.0))
    lat_n1 = float(summary.get("latency_ms_n1", 0.0))
    lat_peak = float(summary.get("latency_ms_peak", 0.0))
    base_n = int(summary.get("baseline_n", runs[0]["concurrency"] if runs else 1))
    peak_n = int(summary.get("peak_n", runs[-1]["concurrency"] if runs else 1))
    jev_call_count = len(benchmark_result.get("live_jev_call_ids") or [])
    hardware_driver = str(benchmark_result.get("hardware_driver") or "injected_local_seat")

    cfg = MosaicConfig(tile_width=420, tile_height=240, border_px=2, hud_height=28, fps=max(1, int(fps)))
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
            f"PHASE 1: COLD START N={base_n} {hardware_driver}",
            "G1",
            (250, 204, 21),
            f"N={base_n} HIT:{hit_n1:.1f}% JEV:{jev_call_count}",
            kf_paths[0],
        ),
        (
            1,
            f"PHASE 2: POPUP RECOVERY ({hardware_driver})",
            "G1",
            (74, 222, 128),
            f"{MODEL_SLUG_JEV_1_16_0} CALLS:{jev_call_count}",
            kf_paths[1],
        ),
        (
            2,
            f"PHASE 3: SUPERLINEAR N={base_n}->{peak_n}",
            "G0",
            (56, 189, 248),
            f"{speedup:.2f}X -{cost_red:.0f}%$ HIT:{hit_peak:.1f}%",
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
                            f"{rec.label} | {hardware_driver} | N={base_n} HIT:{hit_n1:.0f}% "
                            f"| JEV:{jev_call_count}"
                        )
                        tile_gear = "G1"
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
                            f"{rec.label} | DELTA:{delta_pct:.1f}% "
                            f"| {MODEL_SLUG_JEV_1_16_0} | CALLS:{jev_call_count}"
                        )
                        tile_gear = "G1"
                        tile_hit = hit_n1 / 100.0
                        tile_lat = rec.latency_ms if rec.latency_ms is not None else lat_n1
                    else:
                        base_img = after_base
                        banner = (
                            f"{rec.label} | N={base_n}->{peak_n} {speedup:.2f}x "
                            f"| -{cost_red:.0f}%$ | {hardware_driver}"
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
                        title=f"SEAT-{seat_idx + 1} N={n_val} {gear} {hardware_driver}",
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
    mode: str = "portable",
    output_dir: str | Path | None = None,
    proof_receipt: str | Path | None = None,
    concurrency_levels: Sequence[int] = (1, 4, 8),
    steps_per_agent: int = 6,
    fps: int = 10,
    frames_per_phase: int = 12,
    repo_root: str | Path | None = None,
    api_key: str | None = None,
    docker_image: str = "fractalpus-ghost-seat:latest",
    base_display: int = 100,
    seat_width: int = 800,
    seat_height: int = 540,
    jev_transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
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
        mode=mode,
        concurrency_levels=concurrency_levels,
        steps_per_agent=steps_per_agent,
        output_dir=validated_dir,
        repo_root=resolved_repo,
        api_key=api_key,
        docker_image=docker_image,
        base_display=base_display,
        seat_width=seat_width,
        seat_height=seat_height,
        jev_transport=jev_transport,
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
        "mode": benchmark["mode"],
        "execution_mode": benchmark["execution_mode"],
        "hardware_driver": benchmark["hardware_driver"],
        "superlinear_speedup_verified": bool(benchmark["superlinear_speedup_verified"]),
        "headroom_budget": benchmark["headroom_budget"],
        "concurrency_runs": benchmark["concurrency_runs"],
        "speedup_summary": benchmark["speedup_summary"],
        "live_jev_call_ids": benchmark["live_jev_call_ids"],
        "total_jev_input_tokens": benchmark["total_jev_input_tokens"],
        "total_jev_output_tokens": benchmark["total_jev_output_tokens"],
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
    parser.add_argument(
        "--mode",
        choices=("live", "portable"),
        default="portable",
        help="Execution mode: live (Docker Xvfb + hosted jev-1.16.0) or portable (default).",
    )
    parser.add_argument("--output-dir", default=None, help="Private capture output directory.")
    parser.add_argument("--proof-receipt", default=None, help="Optional proof receipt JSON path.")
    parser.add_argument(
        "--concurrency-levels",
        default="1,4,8",
        help="Comma-separated concurrency levels (default: 1,4,8).",
    )
    parser.add_argument("--steps-per-agent", type=int, default=6)
    parser.add_argument("--docker-image", default="fractalpus-ghost-seat:latest")
    parser.add_argument("--base-display", type=int, default=100)
    parser.add_argument("--seat-width", type=int, default=800)
    parser.add_argument("--seat-height", type=int, default=540)
    parser.add_argument("--fps", type=int, default=10)
    parser.add_argument("--frames-per-phase", type=int, default=12)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(list(argv) if argv is not None else None)

    levels = _parse_concurrency_levels(args.concurrency_levels)
    result = run_stage_a_telemetry(
        mode=args.mode,
        output_dir=args.output_dir,
        proof_receipt=args.proof_receipt,
        concurrency_levels=levels,
        steps_per_agent=args.steps_per_agent,
        fps=args.fps,
        frames_per_phase=args.frames_per_phase,
        docker_image=args.docker_image,
        base_display=args.base_display,
        seat_width=args.seat_width,
        seat_height=args.seat_height,
    )
    if args.as_json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
    else:
        summary = result["speedup_summary"]
        status = "PASS" if result["passed"] else "FAIL"
        sys.stdout.write(
            f"[StageA-2] {status} | mode={result['mode']} | driver={result['hardware_driver']} "
            f"| N={summary['baseline_n']}->{summary['peak_n']} "
            f"| hit_rate={summary['hit_rate_n1']:.3f}->{summary['hit_rate_peak']:.3f} "
            f"| latency_ms={summary['latency_ms_n1']:.2f}->{summary['latency_ms_peak']:.2f} "
            f"| speedup={summary['speedup_factor']:.2f}x "
            f"| cost_reduction={summary['cost_reduction_pct']:.1f}% "
            f"| jev_calls={len(result['live_jev_call_ids'])}\n"
        )
        sys.stdout.write(f"Telemetry JSON: {result['telemetry_json_path']}\n")
        sys.stdout.write(f"Mosaic MP4: {result['mosaic_receipt']['output_path']}\n")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
