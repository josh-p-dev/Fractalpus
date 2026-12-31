"""Set-of-Mark (SoM) Overlay & Iterative Coarse-to-Fine Visual Crop Zoom Grounder.

Zero-dependency (pure Python stdlib + internal SSOT imports) 2-stage visual
grounding engine for small widgets, dense toolbars, and zero-AXTree
canvas/DirectX/CAD targets:

- **Stage 1 (Local CV SoM Tagging):** Redacts sensitive regions to ``#000000``
  FIRST, detects candidate clickable regions via
  :func:`fractalpus.ghost_hands.grounding_cascade.parse_dense_ui_regions`, applies
  deterministic IoU NMS, assigns compact mark IDs (``1..K`` or alphanumeric),
  and renders crisp high-contrast bounding boxes + numbered badges using a
  built-in 5x7 bitmap font (zero Pillow requirement).
- **Stage 2 (Iterative Coarse-to-Fine Crop Zoom):** Selects a coarse mark or
  focus region (locally or via hosted ``jev-1.16.0`` Vision), crops around it
  with context padding, re-runs SoM/localization at higher effective resolution,
  and projects coordinates back to full-frame pixels and DPI-normalized
  ``roi_norm_milli`` ``(x0, y0, x1, y1)`` in ``[0..1000]``.

Honesty & privacy invariants:
- Imports ``HOSTED_JEV_ENDPOINT``, ``HOSTED_JEV_MODEL_ID``, and
  ``estimate_hosted_jev_cost_usd`` from ``fractalpus.budget.ledger``.
- Redacts sensitive regions to ``#000000`` BEFORE overlay rendering, cropping,
  or wire dispatch.
- Tags ``execution_kind`` honestly: ``"hosted_api"`` vs ``"local_zero_cost"``.
"""

from __future__ import annotations

import base64
import hashlib
import math
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_HOSTED_JEV,
    EXECUTION_KIND_LOCAL,
    VisualRegionCandidate,
    parse_dense_ui_regions,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    VisionSearchBudget,
    compute_iou,
    crop_png_bytes,
    encode_png_rgb,
    load_png_rgb,
    redact_png_regions,
)

__all__ = [
    "SomCandidate",
    "SomOverlayResult",
    "SomGroundResult",
    "SomZoomGrounder",
    "bbox_to_roi_norm_milli",
    "project_crop_bbox_to_frame",
    "compute_zoom_crop_bbox",
    "assign_mark_id",
    "build_som_overlay",
    "render_bitmap_text_rgb",
]

# High-contrast RGB badge palette cycled deterministically by mark index.
_SOM_PALETTE: tuple[tuple[int, int, int], ...] = (
    (230, 57, 70),   # crisp red
    (29, 130, 210),  # bright blue
    (42, 157, 92),   # emerald green
    (244, 162, 30),  # amber
    (155, 77, 202),  # violet
    (0, 168, 179),   # cyan-teal
    (217, 70, 143),  # magenta
    (231, 111, 45),  # orange
)

_ALNUM_CHARS = "123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_MASK_64 = (1 << 64) - 1

# Pure-stdlib 5x7 bitmap font (5 columns wide, 7 rows tall; bit 4 is leftmost).
_FONT_5X7: dict[str, tuple[int, int, int, int, int, int, int]] = {
    "0": (0b01110, 0b10001, 0b10011, 0b10101, 0b11001, 0b10001, 0b01110),
    "1": (0b00100, 0b01100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "2": (0b01110, 0b10001, 0b00001, 0b00110, 0b01000, 0b10000, 0b11111),
    "3": (0b11110, 0b00001, 0b00001, 0b01110, 0b00001, 0b00001, 0b11110),
    "4": (0b00010, 0b00110, 0b01010, 0b10010, 0b11111, 0b00010, 0b00010),
    "5": (0b11111, 0b10000, 0b11110, 0b00001, 0b00001, 0b10001, 0b01110),
    "6": (0b00110, 0b01000, 0b10000, 0b11110, 0b10001, 0b10001, 0b01110),
    "7": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b01000, 0b01000),
    "8": (0b01110, 0b10001, 0b10001, 0b01110, 0b10001, 0b10001, 0b01110),
    "9": (0b01110, 0b10001, 0b10001, 0b01111, 0b00001, 0b00010, 0b01100),
    "A": (0b01110, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "B": (0b11110, 0b10001, 0b10001, 0b11110, 0b10001, 0b10001, 0b11110),
    "C": (0b01110, 0b10001, 0b10000, 0b10000, 0b10000, 0b10001, 0b01110),
    "D": (0b11100, 0b10010, 0b10001, 0b10001, 0b10001, 0b10010, 0b11100),
    "E": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b11111),
    "F": (0b11111, 0b10000, 0b10000, 0b11110, 0b10000, 0b10000, 0b10000),
    "G": (0b01110, 0b10001, 0b10000, 0b10111, 0b10001, 0b10001, 0b01111),
    "H": (0b10001, 0b10001, 0b10001, 0b11111, 0b10001, 0b10001, 0b10001),
    "I": (0b01110, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b01110),
    "J": (0b00111, 0b00010, 0b00010, 0b00010, 0b10010, 0b10010, 0b01100),
    "K": (0b10001, 0b10010, 0b10100, 0b11000, 0b10100, 0b10010, 0b10001),
    "L": (0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b10000, 0b11111),
    "M": (0b10001, 0b11011, 0b10101, 0b10101, 0b10001, 0b10001, 0b10001),
    "N": (0b10001, 0b11001, 0b10101, 0b10011, 0b10001, 0b10001, 0b10001),
    "O": (0b01110, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "P": (0b11110, 0b10001, 0b10001, 0b11110, 0b10000, 0b10000, 0b10000),
    "Q": (0b01110, 0b10001, 0b10001, 0b10001, 0b10101, 0b10010, 0b01101),
    "R": (0b11110, 0b10001, 0b10001, 0b11110, 0b10100, 0b10010, 0b10001),
    "S": (0b01111, 0b10000, 0b10000, 0b01110, 0b00001, 0b00001, 0b11110),
    "T": (0b11111, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100, 0b00100),
    "U": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01110),
    "V": (0b10001, 0b10001, 0b10001, 0b10001, 0b10001, 0b01010, 0b00100),
    "W": (0b10001, 0b10001, 0b10001, 0b10101, 0b10101, 0b11011, 0b10001),
    "X": (0b10001, 0b10001, 0b01010, 0b00100, 0b01010, 0b10001, 0b10001),
    "Y": (0b10001, 0b10001, 0b01010, 0b00100, 0b00100, 0b00100, 0b00100),
    "Z": (0b11111, 0b00001, 0b00010, 0b00100, 0b01000, 0b10000, 0b11111),
    "-": (0b00000, 0b00000, 0b00000, 0b11111, 0b00000, 0b00000, 0b00000),
    "_": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b11111),
    "?": (0b01110, 0b10001, 0b00001, 0b00110, 0b00100, 0b00000, 0b00100),
    " ": (0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000, 0b00000),
}


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SomCandidate:
    """Single Set-of-Mark candidate widget detected on a frame or crop."""

    mark_id: str
    bbox_px: tuple[int, int, int, int]
    center_px: tuple[int, int]
    roi_norm_milli: tuple[int, int, int, int]
    contrast_score: float
    edge_density: float
    kind_hint: str
    dhash_64: int
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "mark_id": self.mark_id,
            "bbox_px": list(self.bbox_px),
            "center_px": list(self.center_px),
            "roi_norm_milli": list(self.roi_norm_milli),
            "contrast_score": float(self.contrast_score),
            "edge_density": float(self.edge_density),
            "kind_hint": self.kind_hint,
            "dhash_64": f"{int(self.dhash_64) & _MASK_64:016x}",
            "score": float(self.score),
        }


@dataclass(frozen=True)
class SomOverlayResult:
    """Outcome of Stage-1 Set-of-Mark overlay generation."""

    overlay_png: bytes
    redacted_png: bytes
    width: int
    height: int
    candidates: tuple[SomCandidate, ...]
    redaction_applied: bool
    redacted_regions_count: int


@dataclass(frozen=True)
class SomGroundResult:
    """Verifiable receipt emitted by :class:`SomZoomGrounder`."""

    hit: bool
    mark_id: str | None
    bbox_px: tuple[int, int, int, int] | None
    click_xy: tuple[int, int] | None
    roi_norm_milli: tuple[int, int, int, int] | None
    zoom_depth: int
    confidence: float
    execution_kind: str
    tokens_used: int
    estimated_cost_usd: float
    redaction_applied: bool
    redacted_regions_count: int = 0
    model_id: str | None = None
    endpoint: str | None = None
    jev_call_id: str | None = None
    latency_ms: float = 0.0
    fallback_reason: str | None = None
    trace: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hit": bool(self.hit),
            "mark_id": self.mark_id,
            "bbox_px": list(self.bbox_px) if self.bbox_px is not None else None,
            "click_xy": list(self.click_xy) if self.click_xy is not None else None,
            "roi_norm_milli": list(self.roi_norm_milli) if self.roi_norm_milli is not None else None,
            "zoom_depth": int(self.zoom_depth),
            "confidence": float(self.confidence),
            "execution_kind": self.execution_kind,
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "redaction_applied": bool(self.redaction_applied),
            "redacted_regions_count": int(self.redacted_regions_count),
            "model_id": self.model_id,
            "endpoint": self.endpoint,
            "jev_call_id": self.jev_call_id,
            "latency_ms": float(self.latency_ms),
            "fallback_reason": self.fallback_reason,
            "trace": [dict(step) for step in self.trace],
        }


# ---------------------------------------------------------------------------
# Coordinate projection & mark ID helpers
# ---------------------------------------------------------------------------


def _bbox_center(bbox_px: tuple[int, int, int, int]) -> tuple[int, int]:
    x, y, w, h = bbox_px
    return (int(x + w // 2), int(y + h // 2))


def bbox_to_roi_norm_milli(
    bbox_px: tuple[int, int, int, int],
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Convert pixel ``(x, y, w, h)`` to DPI-normalized ``(x0, y0, x1, y1)`` in ``[0..1000]``."""
    fw = max(1, int(frame_size[0]))
    fh = max(1, int(frame_size[1]))
    x, y, w, h = int(bbox_px[0]), int(bbox_px[1]), max(0, int(bbox_px[2])), max(0, int(bbox_px[3]))
    x0 = max(0, min(1000, int(round((x * 1000) / fw))))
    y0 = max(0, min(1000, int(round((y * 1000) / fh))))
    x1 = max(x0, min(1000, int(round(((x + w) * 1000) / fw))))
    y1 = max(y0, min(1000, int(round(((y + h) * 1000) / fh))))
    return (x0, y0, x1, y1)


def project_crop_bbox_to_frame(
    local_bbox_px: tuple[int, int, int, int],
    crop_offset_px: tuple[int, int],
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Project crop-local ``(lx, ly, lw, lh)`` back to full-frame ``(x, y, w, h)``."""
    fw = max(1, int(frame_size[0]))
    fh = max(1, int(frame_size[1]))
    ox, oy = int(crop_offset_px[0]), int(crop_offset_px[1])
    lx, ly, lw, lh = (
        int(local_bbox_px[0]),
        int(local_bbox_px[1]),
        max(1, int(local_bbox_px[2])),
        max(1, int(local_bbox_px[3])),
    )
    x0 = max(0, min(fw - 1, ox + lx))
    y0 = max(0, min(fh - 1, oy + ly))
    x1 = max(x0 + 1, min(fw, ox + lx + lw))
    y1 = max(y0 + 1, min(fh, oy + ly + lh))
    return (x0, y0, x1 - x0, y1 - y0)


_ALLOWED_GROUNDING_REASON_CODES: frozenset[str] = frozenset(
    {
        "no_som_candidates",
        "jev_api_key_unset_local_fallback",
        "hosted_jev_unavailable",
        "budget_exhausted",
        "grounding_miss",
        "exception",
    }
)


def _safe_query_digest(query: Any) -> str:
    """Return an opaque 12-hex SHA-256 digest of a grounding query."""
    try:
        raw = str(query).encode("utf-8", errors="surrogateescape")
    except Exception:
        raw = repr(query).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:12]


def _allowlisted_reason_code(reason: str | None) -> str:
    if not reason:
        return "grounding_miss"
    norm = str(reason).strip()
    if norm in _ALLOWED_GROUNDING_REASON_CODES:
        return norm
    if norm.startswith("max_seconds("):
        return "budget_exhausted"
    return "grounding_miss"


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.som_zoom_grounder"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": max(0, int(crash_count)),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def compute_zoom_crop_bbox(
    focus_bbox_px: tuple[int, int, int, int],
    frame_size: tuple[int, int],
    *,
    zoom_factor: float = 2.5,
    padding_ratio: float = 0.35,
    min_crop_px: int = 64,
    prev_crop_size: tuple[int, int] | None = None,
) -> tuple[int, int, int, int]:
    """Compute a context-padded zoom crop window centered on ``focus_bbox_px``."""
    try:
        raw_fw, raw_fh = int(frame_size[0]), int(frame_size[1])
        raw_fx, raw_fy, raw_bw, raw_bh = (
            int(focus_bbox_px[0]),
            int(focus_bbox_px[1]),
            int(focus_bbox_px[2]),
            int(focus_bbox_px[3]),
        )
        fw = max(1, raw_fw)
        fh = max(1, raw_fh)
        fx, fy, fw_box, fh_box = raw_fx, raw_fy, max(1, raw_bw), max(1, raw_bh)
        cx = fx + fw_box / 2.0
        cy = fy + fh_box / 2.0

        pad = max(0.0, float(padding_ratio))
        padded_w = fw_box * (1.0 + 2.0 * pad)
        padded_h = fh_box * (1.0 + 2.0 * pad)

        base_w, base_h = prev_crop_size if prev_crop_size is not None else (fw, fh)
        eff_zoom = max(1.05, float(zoom_factor))
        target_w = max(padded_w, base_w / eff_zoom, float(min_crop_px))
        target_h = max(padded_h, base_h / eff_zoom, float(min_crop_px))

        crop_w = max(1, min(fw, int(round(target_w))))
        crop_h = max(1, min(fh, int(round(target_h))))

        x0 = int(round(cx - crop_w / 2.0))
        y0 = int(round(cy - crop_h / 2.0))
        x0 = max(0, min(fw - crop_w, x0))
        y0 = max(0, min(fh - crop_h, y0))
        result = (x0, y0, crop_w, crop_h)
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="compute_zoom_crop_bbox",
            consumer_id="fractalpus.ghost_hands.som_zoom_grounder.SomZoomGrounder.ground",
            activation_mechanism="zoom_crop_bbox_computation",
            before=focus_bbox_px,
            after=type(exc).__name__,
            receipt_id=f"zoom_crop:error:{type(exc).__name__}",
            effective=False,
            detail={"frame_size": str(frame_size), "error": type(exc).__name__},
        )
        raise

    valid_bbox = raw_fw > 0 and raw_fh > 0 and raw_bw > 0 and raw_bh > 0
    _emit_ghost_hands_decision_effect(
        action="compute_zoom_crop_bbox",
        consumer_id="fractalpus.ghost_hands.som_zoom_grounder.SomZoomGrounder.ground",
        activation_mechanism="zoom_crop_bbox_computation",
        before=list(focus_bbox_px),
        after=list(result),
        receipt_id=f"zoom_crop:{x0},{y0},{crop_w},{crop_h}",
        effective=valid_bbox,
        detail={"frame_size": [raw_fw, raw_fh], "zoom_factor": float(zoom_factor)},
    )
    return result


def assign_mark_id(index_zero_based: int, *, alphanumeric: bool = False) -> str:
    """Assign compact mark IDs (``1..K`` numeric or ``1..9,A..Z,A1..`` alphanumeric)."""
    idx = max(0, int(index_zero_based))
    if not alphanumeric:
        return str(idx + 1)
    base = len(_ALNUM_CHARS)
    if idx < base:
        return _ALNUM_CHARS[idx]
    prefix = _ALNUM_CHARS[((idx // base) - 1) % base]
    suffix = _ALNUM_CHARS[idx % base]
    return f"{prefix}{suffix}"


def _read_image_bytes(image: bytes | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _hamming_distance_64(hash_a: int, hash_b: int) -> int:
    return ((int(hash_a) ^ int(hash_b)) & _MASK_64).bit_count()


def _estimate_tokens_for_image(width: int, height: int, text_tokens: int = 180) -> int:
    return max(1, math.ceil((width * height) / 160.0) + max(0, int(text_tokens)))


def _make_call_id(seed: str) -> str:
    return f"jev_som_{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:16]}"


# ---------------------------------------------------------------------------
# Pure-stdlib RGB drawing & 5x7 bitmap font renderer
# ---------------------------------------------------------------------------


def _contrast_text_rgb(bg_rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    luma = 0.299 * bg_rgb[0] + 0.587 * bg_rgb[1] + 0.114 * bg_rgb[2]
    return (0, 0, 0) if luma >= 150.0 else (255, 255, 255)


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
    row_bytes = bytes((rgb[0] & 0xFF, rgb[1] & 0xFF, rgb[2] & 0xFF)) * (x1 - x0)
    span_len = len(row_bytes)
    for row in range(y0, y1):
        off = row * stride + x0 * 3
        buf[off : off + span_len] = row_bytes


def _draw_rect_outline_rgb(
    buf: bytearray,
    img_w: int,
    img_h: int,
    bbox_px: tuple[int, int, int, int],
    rgb: tuple[int, int, int],
    thickness: int = 2,
) -> None:
    x, y, w, h = int(bbox_px[0]), int(bbox_px[1]), max(1, int(bbox_px[2])), max(1, int(bbox_px[3]))
    t = max(1, int(thickness))
    _fill_rect_rgb(buf, img_w, img_h, x, y, w, t, rgb)
    _fill_rect_rgb(buf, img_w, img_h, x, y + h - t, w, t, rgb)
    _fill_rect_rgb(buf, img_w, img_h, x, y, t, h, rgb)
    _fill_rect_rgb(buf, img_w, img_h, x + w - t, y, t, h, rgb)


def render_bitmap_text_rgb(
    buf: bytearray,
    img_w: int,
    img_h: int,
    text: str,
    x: int,
    y: int,
    fg_rgb: tuple[int, int, int],
    *,
    scale: int = 1,
    char_gap: int = 1,
) -> tuple[int, int]:
    """Render ASCII text into a packed RGB ``bytearray`` using the 5x7 bitmap font.

    Returns ``(drawn_width_px, drawn_height_px)``.
    """
    s = max(1, int(scale))
    gap = max(0, int(char_gap)) * s
    cursor_x = int(x)
    base_y = int(y)
    upper = text.upper()
    stride = img_w * 3
    r_fg, g_fg, b_fg = fg_rgb[0] & 0xFF, fg_rgb[1] & 0xFF, fg_rgb[2] & 0xFF

    for idx, ch in enumerate(upper):
        glyph = _FONT_5X7.get(ch, _FONT_5X7["?"])
        for row_idx, row_bits in enumerate(glyph):
            for col_idx in range(5):
                if row_bits & (1 << (4 - col_idx)):
                    px0 = cursor_x + col_idx * s
                    py0 = base_y + row_idx * s
                    for dy in range(s):
                        py = py0 + dy
                        if py < 0 or py >= img_h:
                            continue
                        row_off = py * stride
                        for dx in range(s):
                            px = px0 + dx
                            if 0 <= px < img_w:
                                off = row_off + px * 3
                                buf[off] = r_fg
                                buf[off + 1] = g_fg
                                buf[off + 2] = b_fg
        cursor_x += 5 * s
        if idx + 1 < len(upper):
            cursor_x += gap

    drawn_w = max(0, cursor_x - int(x))
    drawn_h = 7 * s if upper else 0
    return (drawn_w, drawn_h)


def _draw_mark_badge(
    buf: bytearray,
    img_w: int,
    img_h: int,
    bbox_px: tuple[int, int, int, int],
    mark_id: str,
    color_rgb: tuple[int, int, int],
    *,
    scale: int = 1,
    border_thickness: int = 2,
) -> None:
    _draw_rect_outline_rgb(buf, img_w, img_h, bbox_px, color_rgb, thickness=border_thickness)
    s = max(1, int(scale))
    pad_x = 2 * s
    pad_y = 2 * s
    text_w = len(mark_id) * 5 * s + max(0, len(mark_id) - 1) * s
    text_h = 7 * s
    badge_w = text_w + 2 * pad_x
    badge_h = text_h + 2 * pad_y

    bx = max(0, min(img_w - badge_w, int(bbox_px[0])))
    by = int(bbox_px[1]) - badge_h
    if by < 0:
        by = max(0, min(img_h - badge_h, int(bbox_px[1])))

    _fill_rect_rgb(buf, img_w, img_h, bx, by, badge_w, badge_h, color_rgb)
    fg = _contrast_text_rgb(color_rgb)
    render_bitmap_text_rgb(buf, img_w, img_h, mark_id, bx + pad_x, by + pad_y, fg, scale=s)


# ---------------------------------------------------------------------------
# Stage 1: Set-of-Mark (SoM) Overlay Builder
# ---------------------------------------------------------------------------


def _nms_region_candidates(
    regions: Sequence[VisualRegionCandidate],
    iou_threshold: float,
) -> list[tuple[VisualRegionCandidate, float]]:
    scored = [
        (r, round(0.6 * float(r.contrast_score) + 0.4 * float(r.edge_density), 4))
        for r in regions
    ]
    scored.sort(
        key=lambda item: (
            -item[1],
            -(item[0].bbox[2] * item[0].bbox[3]),
            item[0].bbox,
        )
    )
    kept: list[tuple[VisualRegionCandidate, float]] = []
    for cand, score in scored:
        if all(compute_iou(cand.bbox, prev[0].bbox) < iou_threshold for prev in kept):
            kept.append((cand, score))
    return kept


def build_som_overlay(
    image: bytes | str | Path,
    *,
    sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
    min_box_px: int = 6,
    edge_threshold: int = 28,
    nms_iou_threshold: float = 0.45,
    max_marks: int | None = None,
    alphanumeric: bool = False,
    badge_scale: int = 1,
    border_thickness: int = 2,
    force_stdlib: bool = False,
) -> SomOverlayResult:
    """Detect UI candidates and render a Set-of-Mark (SoM) overlay PNG.

    MANDATORY PRIVACY RAIL: Sensitive regions are painted ``#000000`` BEFORE
    region extraction, overlay rendering, or any downstream wire transmission.
    """
    try:
        raw_png = _read_image_bytes(image)
        redacted_png, redacted_count = redact_png_regions(
            raw_png,
            sensitive_regions,
            fill_rgb=(0, 0, 0),
            force_stdlib=force_stdlib,
        )
        redaction_applied = redacted_count > 0

        width, height, rgb_bytes = load_png_rgb(redacted_png, force_stdlib=force_stdlib)
        regions = parse_dense_ui_regions(
            redacted_png,
            min_box_px=min_box_px,
            edge_threshold=edge_threshold,
        )
        kept = _nms_region_candidates(regions, iou_threshold=nms_iou_threshold)
        if max_marks is not None:
            kept = kept[: max(0, int(max_marks))]

        canvas = bytearray(rgb_bytes)
        candidates: list[SomCandidate] = []
        for idx, (reg, score) in enumerate(kept):
            mark_id = assign_mark_id(idx, alphanumeric=alphanumeric)
            color = _SOM_PALETTE[idx % len(_SOM_PALETTE)]
            _draw_mark_badge(
                canvas,
                width,
                height,
                reg.bbox,
                mark_id,
                color,
                scale=badge_scale,
                border_thickness=border_thickness,
            )
            candidates.append(
                SomCandidate(
                    mark_id=mark_id,
                    bbox_px=reg.bbox,
                    center_px=reg.center,
                    roi_norm_milli=bbox_to_roi_norm_milli(reg.bbox, (width, height)),
                    contrast_score=reg.contrast_score,
                    edge_density=reg.edge_density,
                    kind_hint=reg.kind_hint,
                    dhash_64=reg.dhash_64,
                    score=score,
                )
            )

        overlay_png = encode_png_rgb(width, height, bytes(canvas))
    except Exception as exc:
        _emit_ghost_hands_decision_effect(
            action="build_som_overlay",
            consumer_id="fractalpus.ghost_hands.som_zoom_grounder.SomZoomGrounder.ground",
            activation_mechanism="som_overlay_rendering",
            before="raw_image",
            after=type(exc).__name__,
            receipt_id=f"som_overlay:error:{type(exc).__name__}",
            effective=False,
            detail={"error": type(exc).__name__},
        )
        raise

    valid_overlay = (
        width > 0
        and height > 0
        and bool(overlay_png)
        and all(c.bbox_px[2] > 0 and c.bbox_px[3] > 0 for c in candidates)
    )
    _emit_ghost_hands_decision_effect(
        action="build_som_overlay",
        consumer_id="fractalpus.ghost_hands.som_zoom_grounder.SomZoomGrounder.ground",
        activation_mechanism="som_overlay_rendering",
        before=f"{width}x{height}:redacted={redacted_count}",
        after=f"candidates={len(candidates)}:bytes={len(overlay_png)}",
        receipt_id=f"som_overlay:{hashlib.sha256(overlay_png).hexdigest()[:12]}",
        effective=valid_overlay,
        detail={
            "width": width,
            "height": height,
            "candidate_count": len(candidates),
            "redaction_applied": redaction_applied,
        },
    )
    return SomOverlayResult(
        overlay_png=overlay_png,
        redacted_png=redacted_png,
        width=width,
        height=height,
        candidates=tuple(candidates),
        redaction_applied=redaction_applied,
        redacted_regions_count=redacted_count,
    )


# ---------------------------------------------------------------------------
# Stage 2: Iterative Coarse-to-Fine Visual Crop Zoom Grounder
# ---------------------------------------------------------------------------


def _score_candidate_local(
    cand: SomCandidate,
    frame_size: tuple[int, int],
    *,
    expected_bbox: tuple[int, int, int, int] | None = None,
    expected_dhash: int | None = None,
    relative_anchor: tuple[float, float] | None = None,
) -> float:
    weighted = 0.0
    total_w = 0.0

    if expected_dhash is not None:
        dist = _hamming_distance_64(expected_dhash, cand.dhash_64)
        weighted += 0.55 * max(0.0, 1.0 - dist / 64.0)
        total_w += 0.55

    if expected_bbox is not None and expected_bbox[2] > 0 and expected_bbox[3] > 0:
        iou = compute_iou(cand.bbox_px, expected_bbox)
        cx_e, cy_e = _bbox_center(expected_bbox)
        diag = max(1.0, math.hypot(frame_size[0], frame_size[1]))
        prox = max(0.0, 1.0 - math.hypot(cand.center_px[0] - cx_e, cand.center_px[1] - cy_e) / diag)
        _, _, ew, eh = expected_bbox
        _, _, cw, ch = cand.bbox_px
        size_sim = 0.5 * (min(cw, ew) / max(cw, ew) + min(ch, eh) / max(ch, eh))
        weighted += 0.35 * (0.50 * iou + 0.30 * prox + 0.20 * size_sim)
        total_w += 0.35

    if relative_anchor is not None:
        rx = cand.center_px[0] / max(1, frame_size[0])
        ry = cand.center_px[1] / max(1, frame_size[1])
        dist_norm = math.hypot(rx - relative_anchor[0], ry - relative_anchor[1])
        weighted += 0.15 * max(0.0, 1.0 - dist_norm / 0.75)
        total_w += 0.15

    if total_w <= 0.0:
        return round(min(0.65, max(0.0, cand.score * 0.65)), 4)

    return round(max(0.0, min(1.0, weighted / total_w)), 4)


def _select_candidate_local(
    candidates: Sequence[SomCandidate],
    frame_size: tuple[int, int],
    *,
    expected_bbox: tuple[int, int, int, int] | None = None,
    expected_dhash: int | None = None,
    relative_anchor: tuple[float, float] | None = None,
) -> tuple[SomCandidate | None, float]:
    if not candidates:
        return None, 0.0
    best: SomCandidate | None = None
    best_score = -1.0
    for cand in candidates:
        sc = _score_candidate_local(
            cand,
            frame_size,
            expected_bbox=expected_bbox,
            expected_dhash=expected_dhash,
            relative_anchor=relative_anchor,
        )
        if sc > best_score:
            best_score = sc
            best = cand
    return best, max(0.0, best_score)


def _default_hosted_jev_client(
    *,
    overlay_png: bytes,
    query: str,
    candidates: Sequence[SomCandidate],
    stage: str,
    zoom_depth: int,
    model_id: str,
    endpoint: str,
    capture_provenance: str = "isolated_hdesk_hwnd",
) -> dict[str, Any]:
    """Invoke hosted ``jev-1.16.0`` Vision via ``fractalpus.jev_adapter.ask_pack``."""
    from fractalpus.jev_adapter import ask_pack
    from fractalpus.jev_cells import ALLOWED_CAPTURE_PROVENANCES

    if capture_provenance not in ALLOWED_CAPTURE_PROVENANCES:
        raise ValueError(
            f"capture_provenance must be one of {sorted(ALLOWED_CAPTURE_PROVENANCES)}, "
            f"got {capture_provenance!r}"
        )

    mark_ids = [c.mark_id for c in candidates]
    marks_summary = [
        {
            "mark_id": c.mark_id,
            "bbox_px": list(c.bbox_px),
            "roi_norm_milli": list(c.roi_norm_milli),
            "kind_hint": c.kind_hint,
        }
        for c in candidates
    ]
    asset_key = f"som_{stage}_d{zoom_depth}"
    assets = {
        asset_key: {
            "type": "image",
            "format": "png",
            "data_base64": base64.b64encode(overlay_png).decode("ascii"),
        }
    }
    state = {
        "task": "som_zoom_grounding",
        "stage": stage,
        "zoom_depth": zoom_depth,
        "query": query,
        "marks": marks_summary,
    }
    questions = [
        {
            "id": "som_mark_choice",
            "type": "choice",
            "choices": mark_ids,
            "instructions": (
                f"Select the single Set-of-Mark badge ID on image '{asset_key}' "
                f"that best matches: {query}"
            ),
        },
        {
            "id": "som_box",
            "type": "box",
            "instructions": f"Return a tight bounding box around: {query}",
        },
    ]
    decision = ask_pack(
        state,
        questions,
        model=model_id,
        assets=assets,
        enable_images=True,
        caller_scope="ghost_hands.som_zoom_grounder",
        capture_provenance=capture_provenance,
    )
    ans = getattr(decision, "answer", None)
    if not isinstance(ans, Mapping):
        ans = {}
    chosen = ans.get("som_mark_choice")
    mark_id: str | None = None
    if isinstance(chosen, str) and chosen in mark_ids:
        mark_id = chosen
    elif isinstance(chosen, Mapping):
        raw_choice = chosen.get("choice") or chosen.get("value") or chosen.get("mark_id")
        if raw_choice is not None and str(raw_choice) in mark_ids:
            mark_id = str(raw_choice)

    in_tok = getattr(decision, "input_tokens", None)
    out_tok = getattr(decision, "output_tokens", None)
    cost = getattr(decision, "cost_usd_est", None)
    return {
        "mark_id": mark_id,
        "confidence": float(ans.get("confidence", 0.88 if mark_id else 0.0)),
        "call_id": getattr(decision, "call_id", None),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cost_usd_est": cost,
        "model_id": getattr(decision, "answered_model", None) or model_id,
        "endpoint": endpoint,
    }


def _parse_hosted_response(
    raw: Any,
    candidates: Sequence[SomCandidate],
    image_size: tuple[int, int],
    *,
    query: str,
    model_id: str,
    endpoint: str,
) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        data = dict(raw)
    else:
        data = {
            "mark_id": getattr(raw, "mark_id", None),
            "bbox_px": getattr(raw, "bbox_px", None),
            "confidence": getattr(raw, "confidence", 0.0),
            "call_id": getattr(raw, "call_id", None) or getattr(raw, "jev_call_id", None),
            "input_tokens": getattr(raw, "input_tokens", None),
            "output_tokens": getattr(raw, "output_tokens", None),
            "cost_usd_est": getattr(raw, "cost_usd_est", None),
            "model_id": getattr(raw, "model_id", None),
        }

    mark_id_raw = data.get("mark_id")
    mark_id = str(mark_id_raw) if mark_id_raw is not None else None
    matched_cand = next((c for c in candidates if c.mark_id == mark_id), None)

    raw_bbox = data.get("bbox_px") or data.get("bbox")
    bbox_px: tuple[int, int, int, int] | None = None
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        bbox_px = (
            int(raw_bbox[0]),
            int(raw_bbox[1]),
            max(1, int(raw_bbox[2])),
            max(1, int(raw_bbox[3])),
        )
    elif matched_cand is not None:
        bbox_px = matched_cand.bbox_px

    in_tok_raw = data.get("input_tokens")
    out_tok_raw = data.get("output_tokens")
    if isinstance(in_tok_raw, int) and not isinstance(in_tok_raw, bool) and in_tok_raw >= 0:
        in_tok = in_tok_raw
    else:
        in_tok = _estimate_tokens_for_image(image_size[0], image_size[1])
    if isinstance(out_tok_raw, int) and not isinstance(out_tok_raw, bool) and out_tok_raw >= 0:
        out_tok = out_tok_raw
    else:
        out_tok = 0

    raw_cost = data.get("cost_usd_est")
    if (
        isinstance(raw_cost, (int, float))
        and not isinstance(raw_cost, bool)
        and math.isfinite(raw_cost)
        and raw_cost >= 0.0
    ):
        cost_usd = float(raw_cost)
    else:
        cost_usd = float(estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0)

    call_id = data.get("call_id") or data.get("jev_call_id") or _make_call_id(
        f"{endpoint}:{model_id}:{query}:{mark_id}:{in_tok}"
    )
    confidence = float(data.get("confidence", 0.0 if bbox_px is None else 0.85))
    return {
        "mark_id": matched_cand.mark_id if matched_cand is not None else mark_id,
        "bbox_px": bbox_px,
        "confidence": max(0.0, min(1.0, confidence)),
        "call_id": str(call_id),
        "tokens_used": in_tok + out_tok,
        "cost_usd": cost_usd,
        "model_id": str(data.get("model_id") or model_id),
    }


class SomZoomGrounder:
    """2-stage Set-of-Mark + iterative coarse-to-fine crop zoom visual grounder."""

    def __init__(
        self,
        *,
        vision_client: Callable[..., Any] | None = None,
        budget: VisionSearchBudget | None = None,
        zoom_factor: float = 2.5,
        max_zoom_depth: int = 2,
        padding_ratio: float = 0.35,
        min_crop_px: int = 64,
        min_box_px: int = 6,
        edge_threshold: int = 28,
        nms_iou_threshold: float = 0.45,
        confidence_threshold: float = 0.72,
        alphanumeric: bool = False,
        badge_scale: int = 1,
        border_thickness: int = 2,
        model_id: str = HOSTED_JEV_MODEL_ID,
        endpoint: str = HOSTED_JEV_ENDPOINT,
        force_stdlib: bool = False,
        capture_provenance: str = "isolated_hdesk_hwnd",
    ) -> None:
        self.vision_client = vision_client
        self.budget = budget if budget is not None else VisionSearchBudget()
        self.zoom_factor = max(1.05, float(zoom_factor))
        self.max_zoom_depth = max(0, int(max_zoom_depth))
        self.padding_ratio = max(0.0, float(padding_ratio))
        self.min_crop_px = max(16, int(min_crop_px))
        self.min_box_px = max(2, int(min_box_px))
        self.edge_threshold = max(1, int(edge_threshold))
        self.nms_iou_threshold = float(nms_iou_threshold)
        self.confidence_threshold = float(confidence_threshold)
        self.alphanumeric = bool(alphanumeric)
        self.badge_scale = max(1, int(badge_scale))
        self.border_thickness = max(1, int(border_thickness))
        self.model_id = model_id
        self.endpoint = endpoint
        self.force_stdlib = bool(force_stdlib)
        self.capture_provenance = capture_provenance

    def _hosted_available(self, use_hosted_jev: bool | None) -> bool:
        if use_hosted_jev is False:
            return False
        if self.vision_client is not None:
            return True
        if use_hosted_jev is True:
            return bool(os.environ.get("JEV_API_KEY", "").strip())
        return bool(os.environ.get("JEV_API_KEY", "").strip())

    def _can_spend_request(
        self,
        budget: VisionSearchBudget,
        *,
        requests_made: int,
        spent_usd: float,
        start_mono: float,
    ) -> bool:
        if requests_made + 1 > budget.max_requests:
            return False
        if spent_usd >= budget.max_cost_usd and budget.max_cost_usd >= 0.0:
            return False
        if time.monotonic() - start_mono > budget.max_seconds:
            return False
        return True

    def _invoke_hosted(
        self,
        overlay_png: bytes,
        query: str,
        candidates: Sequence[SomCandidate],
        image_size: tuple[int, int],
        *,
        stage: str,
        zoom_depth: int,
        capture_provenance: str | None = None,
    ) -> dict[str, Any]:
        eff_prov = capture_provenance if capture_provenance is not None else self.capture_provenance
        if self.vision_client is not None:
            raw = self.vision_client(
                overlay_png=overlay_png,
                query=query,
                candidates=list(candidates),
                stage=stage,
                zoom_depth=zoom_depth,
                model_id=self.model_id,
                endpoint=self.endpoint,
            )
        else:
            raw = _default_hosted_jev_client(
                overlay_png=overlay_png,
                query=query,
                candidates=list(candidates),
                stage=stage,
                zoom_depth=zoom_depth,
                model_id=self.model_id,
                endpoint=self.endpoint,
                capture_provenance=eff_prov,
            )
        return _parse_hosted_response(
            raw,
            candidates,
            image_size,
            query=query,
            model_id=self.model_id,
            endpoint=self.endpoint,
        )

    def ground(
        self,
        image: bytes | str | Path,
        query: str = "",
        *,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        expected_bbox: tuple[int, int, int, int] | None = None,
        expected_dhash: int | None = None,
        relative_anchor: tuple[float, float] | None = None,
        budget: VisionSearchBudget | None = None,
        use_hosted_jev: bool | None = None,
        max_marks: int | None = None,
        capture_provenance: str | None = None,
    ) -> SomGroundResult:
        """Run Stage-1 SoM tagging and Stage-2 iterative crop zoom grounding."""
        try:
            t0 = time.perf_counter()
            start_mono = time.monotonic()
            active_budget = budget if budget is not None else self.budget
            hosted_ok = self._hosted_available(use_hosted_jev)

            # Stage 1 (Coarse): Mandatory #000000 redaction happens INSIDE build_som_overlay
            # BEFORE any candidate extraction, badge render, crop, or wire call.
            coarse = build_som_overlay(
                image,
                sensitive_regions=sensitive_regions,
                min_box_px=self.min_box_px,
                edge_threshold=self.edge_threshold,
                nms_iou_threshold=self.nms_iou_threshold,
                max_marks=max_marks,
                alphanumeric=self.alphanumeric,
                badge_scale=self.badge_scale,
                border_thickness=self.border_thickness,
                force_stdlib=self.force_stdlib,
            )
            frame_w, frame_h = coarse.width, coarse.height
            redacted_full_png = coarse.redacted_png
            trace: list[dict[str, Any]] = []

            tokens_used = 0
            cost_usd = 0.0
            requests_made = 0
            used_hosted = False
            last_call_id: str | None = None
            answered_model: str | None = None
            fallback_reason: str | None = None

            best_cand, best_conf = _select_candidate_local(
                coarse.candidates,
                (frame_w, frame_h),
                expected_bbox=expected_bbox,
                expected_dhash=expected_dhash,
                relative_anchor=relative_anchor,
            )
            best_mark_id = best_cand.mark_id if best_cand is not None else None
            best_bbox = best_cand.bbox_px if best_cand is not None else None

            should_call_hosted_coarse = hosted_ok and (
                use_hosted_jev is True or best_conf < self.confidence_threshold
            )
            if should_call_hosted_coarse and self._can_spend_request(
                active_budget,
                requests_made=requests_made,
                spent_usd=cost_usd,
                start_mono=start_mono,
            ):
                parsed = self._invoke_hosted(
                    coarse.overlay_png,
                    query,
                    coarse.candidates,
                    (frame_w, frame_h),
                    stage="coarse",
                    zoom_depth=0,
                    capture_provenance=capture_provenance,
                )
                requests_made += 1
                used_hosted = True
                tokens_used += int(parsed["tokens_used"])
                cost_usd += float(parsed["cost_usd"])
                last_call_id = parsed["call_id"]
                answered_model = parsed["model_id"]
                if parsed["bbox_px"] is not None:
                    best_bbox = parsed["bbox_px"]
                    best_mark_id = parsed["mark_id"]
                    best_conf = float(parsed["confidence"])
            elif not hosted_ok and best_conf < self.confidence_threshold:
                fallback_reason = "jev_api_key_unset_local_fallback"

            trace.append(
                {
                    "stage": "coarse",
                    "zoom_depth": 0,
                    "crop_bbox_px": [0, 0, frame_w, frame_h],
                    "candidate_count": len(coarse.candidates),
                    "selected_mark_id": best_mark_id,
                    "selected_bbox_px": list(best_bbox) if best_bbox is not None else None,
                    "confidence": round(best_conf, 4),
                }
            )

            if best_bbox is None:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                miss_reason = fallback_reason or "no_som_candidates"
                query_digest = _safe_query_digest(query)
                reason_code = _allowlisted_reason_code(miss_reason)
                _emit_ghost_hands_decision_effect(
                    action="ground",
                    consumer_id="fractalpus.ghost_hands.grounding_cascade",
                    activation_mechanism="som_zoom_grounding",
                    before=f"query_sha256={query_digest}:candidates={len(coarse.candidates)}",
                    after=f"hit=False:reason={reason_code}",
                    receipt_id=last_call_id or _make_call_id(f"miss:{query_digest}:{frame_w}x{frame_h}"),
                    effective=False,
                    crash_count=0,
                    detail={
                        "hit": False,
                        "zoom_depth": 0,
                        "candidate_count": len(coarse.candidates),
                        "reason_code": reason_code,
                        "query_sha256": query_digest,
                    },
                )
                return SomGroundResult(
                    hit=False,
                    mark_id=None,
                    bbox_px=None,
                    click_xy=None,
                    roi_norm_milli=None,
                    zoom_depth=0,
                    confidence=0.0,
                    execution_kind=EXECUTION_KIND_HOSTED_JEV if used_hosted else EXECUTION_KIND_LOCAL,
                    tokens_used=tokens_used,
                    estimated_cost_usd=round(cost_usd, 10),
                    redaction_applied=coarse.redaction_applied,
                    redacted_regions_count=coarse.redacted_regions_count,
                    model_id=answered_model if used_hosted else None,
                    endpoint=self.endpoint if used_hosted else None,
                    jev_call_id=last_call_id,
                    latency_ms=round(latency_ms, 3),
                    fallback_reason=miss_reason,
                    trace=tuple(trace),
                )

            # Stage 2: Iterative coarse-to-fine visual crop zoom refinement
            achieved_depth = 0
            prev_crop_size = (frame_w, frame_h)
            for depth in range(1, self.max_zoom_depth + 1):
                if time.monotonic() - start_mono > active_budget.max_seconds:
                    fallback_reason = fallback_reason or f"max_seconds({active_budget.max_seconds})"
                    break

                crop_bbox = compute_zoom_crop_bbox(
                    best_bbox,
                    (frame_w, frame_h),
                    zoom_factor=self.zoom_factor,
                    padding_ratio=self.padding_ratio,
                    min_crop_px=self.min_crop_px,
                    prev_crop_size=prev_crop_size,
                )
                cx, cy, cw, ch = crop_bbox
                if cw >= prev_crop_size[0] and ch >= prev_crop_size[1]:
                    break

                crop_png = crop_png_bytes(
                    redacted_full_png,
                    crop_bbox,
                    force_stdlib=self.force_stdlib,
                )
                fine_min_box = max(3, min(self.min_box_px, 4))
                fine_overlay = build_som_overlay(
                    crop_png,
                    sensitive_regions=None,  # already redacted on full frame before cropping
                    min_box_px=fine_min_box,
                    edge_threshold=self.edge_threshold,
                    nms_iou_threshold=self.nms_iou_threshold,
                    max_marks=max_marks,
                    alphanumeric=self.alphanumeric,
                    badge_scale=self.badge_scale,
                    border_thickness=self.border_thickness,
                    force_stdlib=self.force_stdlib,
                )

                # Project optional expected_bbox into crop-local coordinates for local scoring.
                local_expected_bbox: tuple[int, int, int, int] | None = None
                if expected_bbox is not None:
                    ex, ey, ew, eh = expected_bbox
                    local_expected_bbox = (ex - cx, ey - cy, ew, eh)
                elif best_bbox is not None:
                    bx, by, bw, bh = best_bbox
                    local_expected_bbox = (bx - cx, by - cy, bw, bh)

                fine_cand, fine_conf = _select_candidate_local(
                    fine_overlay.candidates,
                    (cw, ch),
                    expected_bbox=local_expected_bbox,
                    expected_dhash=expected_dhash,
                    relative_anchor=None,
                )
                fine_mark_id = fine_cand.mark_id if fine_cand is not None else None
                fine_local_bbox = fine_cand.bbox_px if fine_cand is not None else None

                if hosted_ok and self._can_spend_request(
                    active_budget,
                    requests_made=requests_made,
                    spent_usd=cost_usd,
                    start_mono=start_mono,
                ):
                    parsed = self._invoke_hosted(
                        fine_overlay.overlay_png,
                        query,
                        fine_overlay.candidates,
                        (cw, ch),
                        stage="zoom",
                        zoom_depth=depth,
                        capture_provenance=capture_provenance,
                    )
                    requests_made += 1
                    used_hosted = True
                    tokens_used += int(parsed["tokens_used"])
                    cost_usd += float(parsed["cost_usd"])
                    last_call_id = parsed["call_id"]
                    answered_model = parsed["model_id"]
                    if parsed["bbox_px"] is not None:
                        fine_local_bbox = parsed["bbox_px"]
                        fine_mark_id = parsed["mark_id"]
                        fine_conf = float(parsed["confidence"])

                if fine_local_bbox is not None:
                    projected = project_crop_bbox_to_frame(
                        fine_local_bbox,
                        (cx, cy),
                        (frame_w, frame_h),
                    )
                    best_bbox = projected
                    best_mark_id = fine_mark_id or best_mark_id
                    best_conf = max(best_conf, fine_conf) if fine_conf >= 0.0 else best_conf
                    achieved_depth = depth

                prev_crop_size = (cw, ch)
                trace.append(
                    {
                        "stage": "zoom",
                        "zoom_depth": depth,
                        "crop_bbox_px": [cx, cy, cw, ch],
                        "candidate_count": len(fine_overlay.candidates),
                        "selected_mark_id": best_mark_id,
                        "selected_bbox_px": list(best_bbox),
                        "confidence": round(best_conf, 4),
                    }
                )

            latency_ms = (time.perf_counter() - t0) * 1000.0
            click_xy = _bbox_center(best_bbox)
            roi_norm_milli = bbox_to_roi_norm_milli(best_bbox, (frame_w, frame_h))
            query_digest = _safe_query_digest(query)
            _emit_ghost_hands_decision_effect(
                action="ground",
                consumer_id="fractalpus.ghost_hands.grounding_cascade",
                activation_mechanism="som_zoom_grounding",
                before=f"query_sha256={query_digest}:candidates={len(coarse.candidates)}",
                after=f"hit=True:mark={best_mark_id}:bbox={list(best_bbox)}:depth={achieved_depth}",
                receipt_id=last_call_id
                or _make_call_id(f"hit:{query_digest}:{best_mark_id}:{best_bbox}:{achieved_depth}"),
                effective=True,
                crash_count=0,
                detail={
                    "hit": True,
                    "zoom_depth": achieved_depth,
                    "confidence": round(best_conf, 4),
                    "execution_kind": EXECUTION_KIND_HOSTED_JEV if used_hosted else EXECUTION_KIND_LOCAL,
                    "query_sha256": query_digest,
                },
            )
            return SomGroundResult(
                hit=True,
                mark_id=best_mark_id,
                bbox_px=best_bbox,
                click_xy=click_xy,
                roi_norm_milli=roi_norm_milli,
                zoom_depth=achieved_depth,
                confidence=round(best_conf, 4),
                execution_kind=EXECUTION_KIND_HOSTED_JEV if used_hosted else EXECUTION_KIND_LOCAL,
                tokens_used=tokens_used,
                estimated_cost_usd=round(cost_usd, 10),
                redaction_applied=coarse.redaction_applied,
                redacted_regions_count=coarse.redacted_regions_count,
                model_id=answered_model if used_hosted else None,
                endpoint=self.endpoint if used_hosted else None,
                jev_call_id=last_call_id,
                latency_ms=round(latency_ms, 3),
                fallback_reason=fallback_reason if not used_hosted else None,
                trace=tuple(trace),
            )
        except Exception as exc:
            query_digest = _safe_query_digest(query)
            _emit_ghost_hands_decision_effect(
                action="ground",
                consumer_id="fractalpus.ghost_hands.grounding_cascade",
                activation_mechanism="som_zoom_grounding",
                before=f"query_sha256={query_digest}",
                after=f"exception:{type(exc).__name__}",
                receipt_id=_make_call_id(f"error:{query_digest}:{type(exc).__name__}"),
                effective=False,
                crash_count=1,
                detail={
                    "reason_code": "exception",
                    "error_type": type(exc).__name__,
                    "query_sha256": query_digest,
                },
            )
            raise
