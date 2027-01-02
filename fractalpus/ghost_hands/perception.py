# cli-only-intentional: reason=Wave 2 perception foundation wired via gh-seat-runtime CLI; runner seam lands in Wave 2.2 expiry=2027-06-30
"""Ghost Hands clean-room perception layer.

Provides:
- Pure-Python stdlib 8-bit RGB/RGBA PNG encoder and decoder (scanline filters
  0=None, 1=Sub, 2=Up, 3=Average, 4=Paeth) with optional Pillow fast path.
- Normalized frame capture helper.
- Canon Law 1 read-only accessibility tree extraction.
- Dynamic Set-of-Marks (SoM) indexing from live bounding boxes.
- Hard ``#000000`` pixel-level redaction of sensitive regions.
- Real pixel-by-pixel delta computation (no hardcoded ratios).
- Hosted Jev grounding client wrapper with mandatory pre-transport redaction
  and honest ``execution_kind="hosted_api"`` receipts.
- CLI entrypoint (``status``, ``pixel-delta``).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import struct
import sys
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError,
    CapturedFrame,
    SeatSurface,
)

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_FORBIDDEN_AX_ACTIONS: frozenset[str] = frozenset(
    {
        "write",
        "mutate",
        "set_value",
        "set_text",
        "set_focus",
        "invoke",
        "click",
        "type",
        "ax_write",
        "uia_write",
        "dom_inject",
        "script_inject",
        "wm_settext",
        "runtime_evaluate",
        "cdp_eval",
        "bpy",
        "fluidsynth",
        "renderproject",
        "osc_send",
        "rpc_call",
    }
)
_FORBIDDEN_AX_FLAGS: frozenset[str] = frozenset(
    {
        "allow_write",
        "mutate",
        "write",
        "write_mode",
        "allow_mutation",
        "set_value",
        "set_text",
    }
)
_DEFAULT_JEV_ENDPOINT = HOSTED_JEV_ENDPOINT
_JEV_MIN_SIDE = 280
_JEV_MAX_SIDE = 1568
_JEV_INPUT_USD_PER_1M = 0.021

__all__ = [
    "AxElement",
    "FrameValidationResult",
    "GroundingBroadcastPacket",
    "JevGroundingReceipt",
    "PixelDeltaResult",
    "SomAnnotationResult",
    "SomMark",
    "broadcast_grounding_to_world_state",
    "build_som_index",
    "capture_normalized_frame",
    "compute_pixel_delta",
    "decode_png",
    "detect_focus_loss_signal",
    "dispatch_perception",
    "encode_png",
    "extract_readonly_ax_elements",
    "ground_with_hosted_jev",
    "is_zero_pixel_delta",
    "lookup_reusable_grounding",
    "main",
    "pack_grounding_elements",
    "prepare_png_for_jev_vision",
    "redact_sensitive_regions",
    "unmap_jev_box_to_px",
    "validate_captured_frame",
]


@dataclass(frozen=True)
class FrameValidationResult:
    """Result of fail-closed read-only validation on a captured frame."""

    ok: bool
    reasons: tuple[str, ...]
    width: int = 0
    height: int = 0
    frame_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "ok": self.ok,
            "reasons": list(self.reasons),
            "width": self.width,
            "height": self.height,
            "frame_sha256": self.frame_sha256,
        }


def validate_captured_frame(
    frame: CapturedFrame,
    *,
    now_ns: int | None = None,
    max_age_ns: int | None = None,
    verify_png: bool = True,
) -> FrameValidationResult:
    """Validate a ``CapturedFrame`` fail-closed without mutating state."""
    if not isinstance(frame, CapturedFrame):
        return FrameValidationResult(ok=False, reasons=("invalid_frame_type",))

    reasons: list[str] = []
    raw_png = frame.png_bytes
    has_bytes = isinstance(raw_png, (bytes, bytearray, memoryview)) and len(raw_png) > 0
    actual_sha = ""
    if not has_bytes:
        reasons.append("empty_png_bytes")
    else:
        actual_sha = hashlib.sha256(bytes(raw_png)).hexdigest()

    width = frame.width
    height = frame.height
    if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
        reasons.append("invalid_width")
    if isinstance(height, bool) or not isinstance(height, int) or height <= 0:
        reasons.append("invalid_height")

    dpi_scale = frame.dpi_scale
    if (
        isinstance(dpi_scale, bool)
        or not isinstance(dpi_scale, (int, float))
        or not math.isfinite(float(dpi_scale))
        or float(dpi_scale) <= 0.0
    ):
        reasons.append("invalid_dpi_scale")

    ts = frame.timestamp_ns
    if isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0:
        reasons.append("invalid_timestamp_ns")
    elif now_ns is not None:
        if ts > now_ns:
            reasons.append("future_timestamp")
        elif max_age_ns is not None and max_age_ns >= 0 and (now_ns - ts) > max_age_ns:
            reasons.append("stale_timestamp")

    declared_sha = frame.frame_sha256
    if not isinstance(declared_sha, str) or not declared_sha.strip():
        reasons.append("missing_frame_sha256")
    elif actual_sha and declared_sha != actual_sha:
        reasons.append("sha256_mismatch")

    decoded_w = width if isinstance(width, int) and not isinstance(width, bool) else 0
    decoded_h = height if isinstance(height, int) and not isinstance(height, bool) else 0
    if verify_png and has_bytes:
        try:
            dw, dh, _channels, _pixels = decode_png(bytes(raw_png))
            decoded_w, decoded_h = dw, dh
            if dw != width or dh != height:
                reasons.append("dimension_mismatch")
        except (ValueError, TypeError, zlib.error, struct.error) as exc:
            reasons.append(f"corrupt_png:{type(exc).__name__}")

    return FrameValidationResult(
        ok=not reasons,
        reasons=tuple(reasons),
        width=decoded_w,
        height=decoded_h,
        frame_sha256=actual_sha,
    )


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _validate_finite_float(
    name: str,
    value: Any,
    *,
    min_value: float | None = None,
    max_value: float | None = None,
) -> float:
    """Validate a finite, non-boolean number within optional inclusive bounds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_value is not None and result < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {result!r}")
    if max_value is not None and result > max_value:
        raise ValueError(f"{name} must be <= {max_value}, got {result!r}")
    return result


def _validate_non_bool_int(
    name: str,
    value: Any,
    *,
    min_value: int | None = None,
) -> int:
    """Validate a non-boolean integer with an optional inclusive lower bound."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-bool int, got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value!r}")
    return value


def encode_png(
    width: int,
    height: int,
    pixels: bytes,
    *,
    channels: int = 4,
) -> bytes:
    """Encode raw 8-bit RGB (channels=3) or RGBA (channels=4) bytes into a valid PNG."""
    width = _validate_non_bool_int("width", width)
    height = _validate_non_bool_int("height", height)
    channels = _validate_non_bool_int("channels", channels)
    if width <= 0 or height <= 0:
        raise ValueError(f"PNG dimensions must be positive, got {width}x{height}")
    if channels not in (3, 4):
        raise ValueError(f"Unsupported channel count {channels}; expected 3 or 4")
    expected_len = width * height * channels
    if len(pixels) != expected_len:
        raise ValueError(
            f"Pixel buffer length {len(pixels)} does not match {expected_len} "
            f"({width}x{height}x{channels})"
        )

    color_type = 6 if channels == 4 else 2
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)

    stride = width * channels
    raw_scanlines = bytearray()
    for y in range(height):
        raw_scanlines.append(0)  # Filter type 0 (None)
        start = y * stride
        raw_scanlines.extend(pixels[start : start + stride])

    compressed = zlib.compress(bytes(raw_scanlines))
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _decode_png_pillow(png_bytes: bytes) -> tuple[int, int, int, bytearray] | None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            mode = img.mode
            if mode == "RGBA":
                channels = 4
            elif mode == "RGB":
                channels = 3
            else:
                img = img.convert("RGBA")
                channels = 4
            width, height = img.size
            return width, height, channels, bytearray(img.tobytes())
    except (OSError, ValueError, SyntaxError):
        return None


def _decode_png_pure(png_bytes: bytes) -> tuple[int, int, int, bytearray]:
    if not png_bytes.startswith(_PNG_SIGNATURE):
        raise ValueError("Invalid PNG signature")

    pos = len(_PNG_SIGNATURE)
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    idat_parts: list[bytes] = []
    seen_ihdr = False

    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        chunk_type = png_bytes[pos + 4 : pos + 8]
        data_start = pos + 8
        data_end = data_start + length
        if data_end + 4 > len(png_bytes):
            raise ValueError("Truncated PNG chunk")
        data = png_bytes[data_start:data_end]
        pos = data_end + 4

        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError(f"Invalid IHDR chunk length: {length}")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", data
            )
            if bit_depth != 8:
                raise ValueError(f"Unsupported PNG bit depth: {bit_depth}")
            if color_type not in (2, 6):
                raise ValueError(f"Unsupported PNG color type: {color_type}")
            if comp != 0 or filt != 0 or interlace != 0:
                raise ValueError("Unsupported PNG compression/filter/interlace mode")
            seen_ihdr = True
        elif chunk_type == b"IDAT":
            idat_parts.append(data)
        elif chunk_type == b"IEND":
            break

    if not seen_ihdr or width <= 0 or height <= 0:
        raise ValueError("PNG missing valid IHDR chunk")
    if not idat_parts:
        raise ValueError("PNG missing IDAT image data")

    channels = 4 if color_type == 6 else 3
    stride = width * channels
    decompressed = zlib.decompress(b"".join(idat_parts))
    expected_raw = height * (1 + stride)
    if len(decompressed) < expected_raw:
        raise ValueError("Decompressed PNG data is shorter than expected")

    pixels = bytearray(height * stride)
    prev_row = bytearray(stride)

    offset = 0
    for y in range(height):
        filter_type = decompressed[offset]
        offset += 1
        row_in = decompressed[offset : offset + stride]
        offset += stride
        row_out = bytearray(stride)

        if filter_type == 0:  # None
            row_out[:] = row_in
        elif filter_type == 1:  # Sub
            for i in range(stride):
                left = row_out[i - channels] if i >= channels else 0
                row_out[i] = (row_in[i] + left) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                row_out[i] = (row_in[i] + prev_row[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = row_out[i - channels] if i >= channels else 0
                up = prev_row[i]
                row_out[i] = (row_in[i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = row_out[i - channels] if i >= channels else 0
                up = prev_row[i]
                up_left = prev_row[i - channels] if i >= channels else 0
                row_out[i] = (row_in[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG scanline filter type: {filter_type}")

        dst_start = y * stride
        pixels[dst_start : dst_start + stride] = row_out
        prev_row = row_out

    return width, height, channels, pixels


def decode_png(png_bytes: bytes) -> tuple[int, int, int, bytearray]:
    """Decode an 8-bit RGB or RGBA PNG into ``(width, height, channels, pixels)``."""
    if not isinstance(png_bytes, (bytes, bytearray, memoryview)):
        raise TypeError("png_bytes must be bytes-like")
    data = bytes(png_bytes)
    pil_result = _decode_png_pillow(data)
    if pil_result is not None:
        return pil_result
    return _decode_png_pure(data)


def capture_normalized_frame(surface: SeatSurface) -> CapturedFrame:
    """Capture a frame from ``surface`` and verify PNG dimensions and SHA-256."""
    frame = surface.capture_frame()
    if not frame.png_bytes:
        raise ValueError("Captured frame png_bytes is empty")
    width, height, _channels, _pixels = decode_png(frame.png_bytes)
    digest = hashlib.sha256(frame.png_bytes).hexdigest()
    return CapturedFrame(
        png_bytes=frame.png_bytes,
        width=width,
        height=height,
        seat_id=frame.seat_id,
        surface_kind=frame.surface_kind,
        timestamp_ns=frame.timestamp_ns,
        frame_sha256=digest,
        origin_px=frame.origin_px,
        dpi_scale=frame.dpi_scale,
    )


@dataclass(frozen=True)
class AxElement:
    """Read-only snapshot of an accessibility tree node."""

    element_id: str
    role: str
    name: str
    bbox: tuple[int, int, int, int]
    enabled: bool = True
    focused: bool = False
    readonly: bool = True


def _validate_bbox_coord(name: str, value: Any) -> int:
    """Validate a bounding-box coordinate as a finite, non-boolean number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"bbox coordinate {name!r} must be a finite number, got {type(value).__name__}"
        )
    if not math.isfinite(float(value)):
        raise ValueError(f"bbox coordinate {name!r} must be finite, got {value!r}")
    return int(value)


def _normalize_bbox(raw_bbox: Any) -> tuple[int, int, int, int]:
    if raw_bbox is None:
        return (0, 0, 0, 0)
    if isinstance(raw_bbox, dict):
        x1 = _validate_bbox_coord(
            "x1", raw_bbox.get("x1", raw_bbox.get("left", raw_bbox.get("x", 0)))
        )
        y1 = _validate_bbox_coord(
            "y1", raw_bbox.get("y1", raw_bbox.get("top", raw_bbox.get("y", 0)))
        )
        if "x2" in raw_bbox or "right" in raw_bbox:
            x2 = _validate_bbox_coord("x2", raw_bbox.get("x2", raw_bbox.get("right", x1)))
        else:
            x2 = x1 + _validate_bbox_coord(
                "width", raw_bbox.get("width", raw_bbox.get("w", 0))
            )
        if "y2" in raw_bbox or "bottom" in raw_bbox:
            y2 = _validate_bbox_coord("y2", raw_bbox.get("y2", raw_bbox.get("bottom", y1)))
        else:
            y2 = y1 + _validate_bbox_coord(
                "height", raw_bbox.get("height", raw_bbox.get("h", 0))
            )
        return (x1, y1, x2, y2)
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) == 4:
        return (
            _validate_bbox_coord("x1", raw_bbox[0]),
            _validate_bbox_coord("y1", raw_bbox[1]),
            _validate_bbox_coord("x2", raw_bbox[2]),
            _validate_bbox_coord("y2", raw_bbox[3]),
        )
    return (0, 0, 0, 0)


def _check_ax_node_readonly(node: dict[str, Any]) -> None:
    for key in _FORBIDDEN_AX_FLAGS:
        if node.get(key) is True:
            raise CanonLawViolationError(
                f"Canon Law 1 violation: AX tree contains forbidden flag '{key}=True'"
            )
    action = node.get("action")
    if isinstance(action, str) and action.strip().lower() in _FORBIDDEN_AX_ACTIONS:
        raise CanonLawViolationError(
            f"Canon Law 1 violation: AX tree contains forbidden action '{action}'"
        )
    actions = node.get("actions")
    if isinstance(actions, (list, tuple, set, frozenset)):
        for item in actions:
            if isinstance(item, str) and item.strip().lower() in _FORBIDDEN_AX_ACTIONS:
                raise CanonLawViolationError(
                    f"Canon Law 1 violation: AX tree contains forbidden action '{item}'"
                )
    if node.get("readonly") is False:
        raise CanonLawViolationError(
            "Canon Law 1 violation: AX tree node requested writable mode (readonly=False)"
        )


def extract_readonly_ax_elements(
    ax_tree: dict[str, Any],
    *,
    allow_write: bool = False,
    mutate: bool = False,
) -> list[AxElement]:
    """Flatten an accessibility tree into read-only ``AxElement`` records.

    Raises ``CanonLawViolationError`` if any write/mutation directive is present.
    """
    if allow_write or mutate:
        raise CanonLawViolationError(
            "Canon Law 1 violation: accessibility tree access is strictly read-only"
        )
    if not isinstance(ax_tree, dict):
        raise TypeError("ax_tree must be a dict")

    _check_ax_node_readonly(ax_tree)
    elements: list[AxElement] = []

    def _visit(node: dict[str, Any], path: str) -> None:
        _check_ax_node_readonly(node)
        role = str(node.get("role", "unknown"))
        name = str(node.get("name", ""))
        node_id = str(node.get("element_id") or node.get("id") or path)
        bbox = _normalize_bbox(node.get("bbox") or node.get("bounds") or node.get("rect"))
        if node.get("role") or node.get("name") or node.get("bbox") or node.get("bounds"):
            elements.append(
                AxElement(
                    element_id=node_id,
                    role=role,
                    name=name,
                    bbox=bbox,
                    enabled=bool(node.get("enabled", True)),
                    focused=bool(node.get("focused", False)),
                    readonly=True,
                )
            )
        children = node.get("children") or node.get("elements") or ()
        if isinstance(children, (list, tuple)):
            for idx, child in enumerate(children):
                if isinstance(child, dict):
                    _visit(child, f"{path}.{idx}")

    _visit(ax_tree, "root")
    return elements


@dataclass(frozen=True)
class SomMark:
    """A single dynamically computed Set-of-Marks entry."""

    mark_id: int
    element_id: str
    role: str
    name: str
    bbox: tuple[int, int, int, int]
    center: tuple[int, int]


@dataclass(frozen=True)
class SomAnnotationResult:
    """Indexed Set-of-Marks mapping bound to a specific captured frame."""

    frame_sha256: str
    width: int
    height: int
    marks: list[SomMark]
    lookup: dict[int, SomMark]


def build_som_index(
    frame: CapturedFrame,
    ax_elements: Sequence[AxElement],
) -> SomAnnotationResult:
    """Build a 1-based Set-of-Marks index with live centers derived from bboxes."""
    marks: list[SomMark] = []
    lookup: dict[int, SomMark] = {}
    for idx, elem in enumerate(ax_elements, start=1):
        raw_x1, raw_y1, raw_x2, raw_y2 = elem.bbox
        x1 = _validate_bbox_coord("x1", raw_x1)
        y1 = _validate_bbox_coord("y1", raw_y1)
        x2 = _validate_bbox_coord("x2", raw_x2)
        y2 = _validate_bbox_coord("y2", raw_y2)
        cx = round((x1 + x2) / 2.0)
        cy = round((y1 + y2) / 2.0)
        mark = SomMark(
            mark_id=idx,
            element_id=elem.element_id,
            role=elem.role,
            name=elem.name,
            bbox=(x1, y1, x2, y2),
            center=(cx, cy),
        )
        marks.append(mark)
        lookup[idx] = mark

    return SomAnnotationResult(
        frame_sha256=frame.frame_sha256,
        width=frame.width,
        height=frame.height,
        marks=marks,
        lookup=lookup,
    )


def _normalize_region(
    region: tuple[int, int, int, int] | dict[str, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    x1, y1, x2, y2 = _normalize_bbox(region)
    if x1 > x2:
        x1, x2 = x2, x1
    if y1 > y2:
        y1, y2 = y2, y1
    x1 = max(0, min(width, x1))
    x2 = max(0, min(width, x2))
    y1 = max(0, min(height, y1))
    y2 = max(0, min(height, y2))
    return (x1, y1, x2, y2)


def redact_sensitive_regions(
    png_bytes: bytes,
    regions: Sequence[tuple[int, int, int, int] | dict[str, int]],
) -> bytes:
    """Paint solid ``#000000`` pixels over each sensitive region and re-encode PNG."""
    width, height, channels, pixels = decode_png(png_bytes)
    if not regions:
        return encode_png(width, height, bytes(pixels), channels=channels)

    stride = width * channels
    for region in regions:
        x1, y1, x2, y2 = _normalize_region(region, width, height)
        for y in range(y1, y2):
            row_offset = y * stride
            for x in range(x1, x2):
                px = row_offset + x * channels
                pixels[px] = 0
                pixels[px + 1] = 0
                pixels[px + 2] = 0
                if channels == 4:
                    pixels[px + 3] = 255

    return encode_png(width, height, bytes(pixels), channels=channels)


@dataclass(frozen=True)
class PixelDeltaResult:
    """Exact pixel-level delta between two PNG frames."""

    changed_ratio: float
    changed_pixels: int
    total_pixels: int
    changed_bbox: tuple[int, int, int, int] | None
    before_sha256: str
    after_sha256: str


def compute_pixel_delta(before_png: bytes, after_png: bytes) -> PixelDeltaResult:
    """Compare two PNG frames pixel-by-pixel across RGB channels."""
    w1, h1, c1, p1 = decode_png(before_png)
    w2, h2, c2, p2 = decode_png(after_png)
    if w1 != w2 or h1 != h2:
        raise ValueError(
            f"Frame dimensions do not match for pixel delta: {w1}x{h1} vs {w2}x{h2}"
        )

    before_sha = hashlib.sha256(bytes(before_png)).hexdigest()
    after_sha = hashlib.sha256(bytes(after_png)).hexdigest()
    total_pixels = w1 * h1

    changed_pixels = 0
    min_x = w1
    min_y = h1
    max_x = -1
    max_y = -1

    for y in range(h1):
        row1 = y * w1 * c1
        row2 = y * w2 * c2
        for x in range(w1):
            i1 = row1 + x * c1
            i2 = row2 + x * c2
            if p1[i1] != p2[i2] or p1[i1 + 1] != p2[i2 + 1] or p1[i1 + 2] != p2[i2 + 2]:
                changed_pixels += 1
                min_x = min(min_x, x)
                max_x = max(max_x, x)
                min_y = min(min_y, y)
                max_y = max(max_y, y)

    changed_bbox = (min_x, min_y, max_x, max_y) if changed_pixels > 0 else None
    changed_ratio = changed_pixels / total_pixels if total_pixels > 0 else 0.0

    return PixelDeltaResult(
        changed_ratio=changed_ratio,
        changed_pixels=changed_pixels,
        total_pixels=total_pixels,
        changed_bbox=changed_bbox,
        before_sha256=before_sha,
        after_sha256=after_sha,
    )


def is_zero_pixel_delta(
    before_png: bytes,
    after_png: bytes,
    *,
    min_changed_ratio: float = 0.0,
) -> tuple[bool, float]:
    """Return ``(is_zero_or_below_threshold, changed_ratio)`` using real pixel diff."""
    delta = compute_pixel_delta(before_png, after_png)
    ratio = float(delta.changed_ratio)
    threshold = max(0.0, float(min_changed_ratio))
    is_zero = ratio <= 0.0 if threshold <= 0.0 else ratio < threshold
    return is_zero, ratio


def detect_focus_loss_signal(
    uia_snapshot: dict[str, Any] | None = None,
    *,
    expected_hwnd: int | None = None,
    observed_hwnd: int | None = None,
    expected_title: str = "",
    observed_title: str = "",
) -> tuple[bool, str]:
    """Read-only heuristic detecting transient window focus loss."""
    snap = uia_snapshot or {}
    if snap.get("focus_lost") is True or snap.get("is_focused") is False:
        return True, "uia_reports_focus_lost"
    if expected_hwnd is not None and observed_hwnd is not None and observed_hwnd != expected_hwnd:
        return True, f"hwnd_mismatch:{observed_hwnd}!={expected_hwnd}"
    exp = expected_title.strip().lower()
    obs = observed_title.strip().lower()
    if exp and obs and exp not in obs:
        return True, f"window_title_mismatch:{observed_title}"
    return False, "focused"


def _resize_pixels_pillow(
    pixels: bytearray,
    orig_w: int,
    orig_h: int,
    new_w: int,
    new_h: int,
    channels: int,
) -> bytearray | None:
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    mode = "RGBA" if channels == 4 else "RGB"
    try:
        with Image.frombytes(mode, (orig_w, orig_h), bytes(pixels)) as img:
            resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            return bytearray(resized.tobytes())
    except (OSError, ValueError):
        return None


def _resize_pixels_nearest(
    pixels: bytearray,
    orig_w: int,
    orig_h: int,
    new_w: int,
    new_h: int,
    channels: int,
) -> bytearray:
    out = bytearray(new_w * new_h * channels)
    src_stride = orig_w * channels
    dst_stride = new_w * channels
    for y in range(new_h):
        src_y = min(orig_h - 1, int(y * orig_h / new_h))
        src_row = src_y * src_stride
        dst_row = y * dst_stride
        for x in range(new_w):
            src_x = min(orig_w - 1, int(x * orig_w / new_w))
            si = src_row + src_x * channels
            di = dst_row + x * channels
            out[di : di + channels] = pixels[si : si + channels]
    return out


def prepare_png_for_jev_vision(
    png_bytes: bytes,
) -> tuple[bytes, tuple[float, float, float, float], tuple[int, int]]:
    """Resize/pad a PNG to satisfy Jev Vision's inclusive ``[280, 1568]`` px bounds.

    Returns ``(prepared_png_bytes, content_frame, orig_size)`` where
    ``content_frame = (fx, fy, fw, fh)`` is the normalized rectangle in
    ``[0.0, 1.0]`` occupied by the original content inside the prepared image.
    """
    orig_w, orig_h, channels, pixels = decode_png(png_bytes)
    cur_w, cur_h = orig_w, orig_h
    cur_pixels = pixels
    modified = False

    if max(orig_w, orig_h) > _JEV_MAX_SIDE:
        scale = _JEV_MAX_SIDE / float(max(orig_w, orig_h))
        cur_w = max(1, min(_JEV_MAX_SIDE, round(orig_w * scale)))
        cur_h = max(1, min(_JEV_MAX_SIDE, round(orig_h * scale)))
        resized = _resize_pixels_pillow(pixels, orig_w, orig_h, cur_w, cur_h, channels)
        if resized is None:
            resized = _resize_pixels_nearest(pixels, orig_w, orig_h, cur_w, cur_h, channels)
        cur_pixels = resized
        modified = True

    pad_left = 0
    pad_top = 0
    canvas_w = cur_w
    canvas_h = cur_h

    if min(cur_w, cur_h) < _JEV_MIN_SIDE:
        canvas_w = max(cur_w, _JEV_MIN_SIDE)
        canvas_h = max(cur_h, _JEV_MIN_SIDE)
        pad_left = (canvas_w - cur_w) // 2
        pad_top = (canvas_h - cur_h) // 2
        if channels == 4:
            canvas = bytearray(b"\x00\x00\x00\xff" * (canvas_w * canvas_h))
        else:
            canvas = bytearray(canvas_w * canvas_h * channels)
        src_stride = cur_w * channels
        dst_stride = canvas_w * channels
        left_offset = pad_left * channels
        for y in range(cur_h):
            src_start = y * src_stride
            dst_start = (pad_top + y) * dst_stride + left_offset
            canvas[dst_start : dst_start + src_stride] = cur_pixels[
                src_start : src_start + src_stride
            ]
        cur_pixels = canvas
        modified = True

    content_frame = (
        pad_left / canvas_w,
        pad_top / canvas_h,
        cur_w / canvas_w,
        cur_h / canvas_h,
    )
    prepared_png = (
        encode_png(canvas_w, canvas_h, bytes(cur_pixels), channels=channels)
        if modified
        else bytes(png_bytes)
    )
    return prepared_png, content_frame, (orig_w, orig_h)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _validate_unit_float(name: str, value: Any) -> float:
    """Validate a finite, non-boolean number before clamping to [0.0, 1.0]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite number, got {type(value).__name__}"
        )
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return result


def unmap_jev_box_to_px(
    box: dict[str, Any],
    content_frame: tuple[float, float, float, float],
    orig_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Unmap a normalized TypeSafe ``{top, bottom, left, right}`` box to ``(x, y, w, h)`` px."""
    raw_fx, raw_fy, raw_fw, raw_fh = content_frame
    fx = _validate_finite_float("content_frame.fx", raw_fx)
    fy = _validate_finite_float("content_frame.fy", raw_fy)
    fw = _validate_finite_float("content_frame.fw", raw_fw)
    fh = _validate_finite_float("content_frame.fh", raw_fh)
    raw_orig_w, raw_orig_h = orig_size
    orig_w = _validate_non_bool_int("orig_size.width", raw_orig_w)
    orig_h = _validate_non_bool_int("orig_size.height", raw_orig_h)
    if fw <= 0.0 or fh <= 0.0 or orig_w <= 0 or orig_h <= 0:
        return (0, 0, 0, 0)

    norm_left = _clamp01((_clamp01(_validate_unit_float("box.left", box["left"])) - fx) / fw)
    norm_right = _clamp01((_clamp01(_validate_unit_float("box.right", box["right"])) - fx) / fw)
    norm_top = _clamp01((_clamp01(_validate_unit_float("box.top", box["top"])) - fy) / fh)
    norm_bottom = _clamp01((_clamp01(_validate_unit_float("box.bottom", box["bottom"])) - fy) / fh)

    if norm_right < norm_left:
        norm_left, norm_right = norm_right, norm_left
    if norm_bottom < norm_top:
        norm_top, norm_bottom = norm_bottom, norm_top

    x1 = max(0, min(orig_w, round(norm_left * orig_w)))
    y1 = max(0, min(orig_h, round(norm_top * orig_h)))
    x2 = max(0, min(orig_w, round(norm_right * orig_w)))
    y2 = max(0, min(orig_h, round(norm_bottom * orig_h)))
    return (x1, y1, max(0, x2 - x1), max(0, y2 - y1))


@dataclass(frozen=True)
class JevGroundingReceipt:
    """Honest receipt for a hosted Jev Vision grounding call."""

    model: str
    execution_kind: str
    redaction_applied: bool
    redacted_regions_count: int
    frame_sha256: str
    redacted_frame_sha256: str
    target_mark_id: int | None
    confidence: float
    raw_response: dict[str, Any] = field(default_factory=dict)
    call_id: str = ""
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    noul_probability: float = 0.0
    target_bbox_px: tuple[int, int, int, int] | None = None


def _default_jev_transport(
    payload: dict[str, Any],
    *,
    api_key: str,
    endpoint: str = _DEFAULT_JEV_ENDPOINT,
) -> dict[str, Any]:
    if "assets" in payload and "questions" in payload:
        wire_payload = {
            k: payload[k] for k in ("model", "state", "assets", "questions") if k in payload
        }
    else:
        wire_payload = payload

    body = json.dumps(wire_payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "TypeSafe-Danger-Zone-Images": "true",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw_text = resp.read().decode("utf-8")
            request_id = resp.headers.get("x-typesafe-request-id", "")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Hosted Jev API HTTP {exc.code}: {detail}") from exc
    latency_ms = (time.perf_counter() - t0) * 1000.0
    parsed = json.loads(raw_text)
    if isinstance(parsed, dict):
        parsed["_call_id"] = request_id
        parsed["_latency_ms"] = latency_ms
    return parsed


def ground_with_hosted_jev(
    frame: CapturedFrame,
    prompt: str,
    *,
    sensitive_regions: Sequence[tuple[int, int, int, int] | dict[str, int]] = (),
    ax_elements: Sequence[AxElement] = (),
    transport: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    api_key: str | None = None,
    endpoint: str | None = None,
) -> JevGroundingReceipt:
    """Ground a prompt against ``frame`` via the hosted Jev API.

    Always applies ``#000000`` redaction to ``sensitive_regions`` before
    constructing the outbound payload.
    """
    redacted_png = redact_sensitive_regions(frame.png_bytes, sensitive_regions)
    redacted_sha = hashlib.sha256(redacted_png).hexdigest()
    prepared_png, content_frame, orig_size = prepare_png_for_jev_vision(redacted_png)
    prepared_b64 = base64.b64encode(prepared_png).decode("ascii")
    som = build_som_index(frame, ax_elements) if ax_elements else None

    typesafe_body: dict[str, Any] = {
        "model": MODEL_SLUG_JEV_1_16_0,
        "state": {
            "screenshot": "<img:screen>",
            "prompt": prompt,
            "width": frame.width,
            "height": frame.height,
        },
        "assets": {
            "<img:screen>": {
                "type": "image",
                "format": "png",
                "data_base64": prepared_b64,
            }
        },
        "questions": {
            "present": {
                "type": "noul",
                "instructions": f"Is the UI target '{prompt}' visible in `screenshot`?",
                "criteria": {
                    "true": f"The UI target '{prompt}' is visible in the screenshot",
                    "false": f"The UI target '{prompt}' is not visible in the screenshot",
                },
            },
            "locate": {
                "type": "box",
                "instructions": f"Locate the UI target '{prompt}' in `screenshot`.",
            },
        },
    }

    payload: dict[str, Any] = {
        **typesafe_body,
        "prompt": prompt,
        "image_png_b64": base64.b64encode(redacted_png).decode("ascii"),
        "frame_sha256": frame.frame_sha256,
        "redacted_frame_sha256": redacted_sha,
        "width": frame.width,
        "height": frame.height,
        "marks": [
            {
                "mark_id": m.mark_id,
                "element_id": m.element_id,
                "role": m.role,
                "name": m.name,
                "bbox": list(m.bbox),
                "center": list(m.center),
            }
            for m in (som.marks if som else ())
        ],
    }

    t0 = time.perf_counter()
    if transport is not None:
        raw_response = transport(payload)
    else:
        resolved_key = api_key or os.environ.get("JEV_API_KEY", "")
        resolved_endpoint = endpoint or os.environ.get("JEV_API_ENDPOINT", _DEFAULT_JEV_ENDPOINT)
        if not resolved_key:
            raise RuntimeError(
                "Hosted Jev API key not configured (set JEV_API_KEY or pass api_key/transport)"
            )
        raw_response = _default_jev_transport(
            payload,
            api_key=resolved_key,
            endpoint=resolved_endpoint,
        )
    measured_latency_ms = (time.perf_counter() - t0) * 1000.0

    if not isinstance(raw_response, dict):
        raise TypeError(
            f"Hosted Jev transport response must be a dict, got {type(raw_response).__name__}"
        )

    target_mark_id = raw_response.get("target_mark_id")
    if target_mark_id is not None:
        target_mark_id = _validate_non_bool_int("target_mark_id", target_mark_id)

    noul_probability = 0.0
    target_bbox_px: tuple[int, int, int, int] | None = None
    has_explicit_confidence = "confidence" in raw_response
    confidence = (
        _validate_finite_float("confidence", raw_response["confidence"])
        if has_explicit_confidence
        else 0.0
    )

    answers = raw_response.get("answers")
    if isinstance(answers, dict):
        present_ans = answers.get("present")
        if isinstance(present_ans, dict):
            raw_noul = present_ans.get("noul")
            if raw_noul is None:
                raw_noul = present_ans.get("probability")
            if raw_noul is not None:
                noul_probability = _validate_finite_float("noul_probability", raw_noul)
        if not has_explicit_confidence:
            confidence = noul_probability

        locate_ans = answers.get("locate")
        if isinstance(locate_ans, dict):
            box = locate_ans.get("box")
            if isinstance(box, dict) and all(
                k in box for k in ("top", "bottom", "left", "right")
            ):
                target_bbox_px = unmap_jev_box_to_px(box, content_frame, orig_size)

    usage = raw_response.get("usage")
    input_tokens = 0
    output_tokens = 0
    cost_usd = 0.0
    if isinstance(usage, dict):
        raw_input_tokens = usage.get("input_tokens")
        raw_output_tokens = usage.get("output_tokens")
        input_tokens = (
            _validate_non_bool_int("usage.input_tokens", raw_input_tokens, min_value=0)
            if raw_input_tokens is not None
            else 0
        )
        output_tokens = (
            _validate_non_bool_int("usage.output_tokens", raw_output_tokens, min_value=0)
            if raw_output_tokens is not None
            else 0
        )
        cost_usd = input_tokens * _JEV_INPUT_USD_PER_1M / 1_000_000

    call_id = str(raw_response.get("call_id") or raw_response.get("_call_id") or "")
    raw_latency = raw_response.get("latency_ms")
    if raw_latency is None:
        raw_latency = raw_response.get("_latency_ms")
    latency_ms = (
        _validate_finite_float("latency_ms", raw_latency, min_value=0.0)
        if raw_latency is not None
        else measured_latency_ms
    )

    return JevGroundingReceipt(
        model=MODEL_SLUG_JEV_1_16_0,
        execution_kind="hosted_api",
        redaction_applied=len(sensitive_regions) > 0,
        redacted_regions_count=len(sensitive_regions),
        frame_sha256=frame.frame_sha256,
        redacted_frame_sha256=redacted_sha,
        target_mark_id=target_mark_id,
        confidence=confidence,
        raw_response=dict(raw_response),
        call_id=call_id,
        latency_ms=latency_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        noul_probability=noul_probability,
        target_bbox_px=target_bbox_px,
    )


@dataclass(frozen=True)
class GroundingBroadcastPacket:
    """Packed read-only UIA/Jev Vision grounding snapshot broadcast to concurrent seats."""

    surface_key: str
    frame_sha256: str
    source_gear: str
    elements: tuple[dict[str, Any], ...]
    confidence: float
    pixel_delta: float = 0.0
    model: str = MODEL_SLUG_JEV_1_16_0


def pack_grounding_elements(
    ax_elements: Sequence[AxElement] = (),
    jev_receipt: JevGroundingReceipt | None = None,
) -> list[dict[str, Any]]:
    """Pack read-only AX elements and/or a Jev Vision receipt bbox for broadcast."""
    packed: list[dict[str, Any]] = []
    for elem in ax_elements:
        packed.append(
            {
                "kind": "ax",
                "element_id": elem.element_id,
                "role": elem.role,
                "name": elem.name,
                "bbox": list(elem.bbox),
                "read_only": True,
            }
        )
    if jev_receipt is not None and jev_receipt.target_bbox_px is not None:
        packed.append(
            {
                "kind": "jev_vision",
                "model": jev_receipt.model,
                "target_mark_id": jev_receipt.target_mark_id,
                "bbox": list(jev_receipt.target_bbox_px),
                "confidence": jev_receipt.confidence,
                "frame_sha256": jev_receipt.frame_sha256,
                "read_only": True,
            }
        )
    return packed


def broadcast_grounding_to_world_state(
    world_state: Any,
    surface_key: str,
    frame: CapturedFrame,
    *,
    ax_elements: Sequence[AxElement] = (),
    jev_receipt: JevGroundingReceipt | None = None,
    agent_id: str = "default",
    pixel_delta: float = 0.0,
    ttl_s: float | None = None,
) -> GroundingBroadcastPacket:
    """Pack and broadcast read-only grounding to a shared WorldStateFabric."""
    packed = pack_grounding_elements(ax_elements=ax_elements, jev_receipt=jev_receipt)
    source_gear = "jev_vision" if jev_receipt is not None else "uia_readonly"
    confidence = jev_receipt.confidence if jev_receipt is not None else 1.0
    world_state.broadcast_grounding_snapshot(
        surface_key,
        frame.frame_sha256,
        packed,
        agent_id=agent_id,
        source_gear=source_gear,
        confidence=confidence,
        pixel_delta=pixel_delta,
        metadata={"model": MODEL_SLUG_JEV_1_16_0},
        ttl_s=ttl_s,
    )
    return GroundingBroadcastPacket(
        surface_key=surface_key,
        frame_sha256=frame.frame_sha256,
        source_gear=source_gear,
        elements=tuple(packed),
        confidence=confidence,
        pixel_delta=pixel_delta,
        model=MODEL_SLUG_JEV_1_16_0,
    )


def lookup_reusable_grounding(
    world_state: Any,
    surface_key: str,
    frame_sha256: str | None = None,
    *,
    agent_id: str = "default",
    max_age_s: float | None = None,
    max_pixel_delta: float | None = None,
) -> dict[str, Any] | None:
    """Look up a fresh packed grounding snapshot from a shared WorldStateFabric."""
    return world_state.lookup_grounding_snapshot(
        surface_key,
        frame_hash=frame_sha256,
        agent_id=agent_id,
        max_age_s=max_age_s,
        max_pixel_delta=max_pixel_delta,
    )


def dispatch_perception(action: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch a perception action and return a JSON-serializable dict."""
    if action == "status":
        return {
            "ok": True,
            "module": "fractalpus.ghost_hands.perception",
            "model": MODEL_SLUG_JEV_1_16_0,
            "execution_kind": "hosted_api",
            "png_codec": "pure_python_stdlib",
            "readonly_ax_enforced": True,
        }
    if action == "pixel-delta":
        before_path = kwargs.get("before")
        after_path = kwargs.get("after")
        if not before_path or not after_path:
            raise ValueError("pixel-delta requires 'before' and 'after' PNG file paths")
        before_bytes = Path(before_path).read_bytes()
        after_bytes = Path(after_path).read_bytes()
        delta = compute_pixel_delta(before_bytes, after_bytes)
        return {
            "ok": True,
            "changed_ratio": delta.changed_ratio,
            "changed_pixels": delta.changed_pixels,
            "total_pixels": delta.total_pixels,
            "changed_bbox": list(delta.changed_bbox) if delta.changed_bbox is not None else None,
            "before_sha256": delta.before_sha256,
            "after_sha256": delta.after_sha256,
        }
    if action == "roundtrip-proof":
        from fractalpus.ghost_hands.live_perception_roundtrip_proof import (
            run_perception_roundtrip_proof,
        )

        frame = kwargs.get("before_frame")
        if not isinstance(frame, CapturedFrame):
            raise ValueError("roundtrip-proof requires 'before_frame' CapturedFrame")
        report = run_perception_roundtrip_proof(
            frame,
            after_frame=kwargs.get("after_frame"),
            ax_tree=kwargs.get("ax_tree"),
            prompt=str(kwargs.get("prompt", "Verify target element")),
            sensitive_regions=kwargs.get("sensitive_regions", ()),
            transport=kwargs.get("transport"),
            api_key=kwargs.get("api_key"),
            endpoint=str(kwargs.get("endpoint", _DEFAULT_JEV_ENDPOINT)),
            now_ns=kwargs.get("now_ns"),
            max_age_ns=kwargs.get("max_age_ns"),
            allow_write=bool(kwargs.get("allow_write", False)),
            mutate=bool(kwargs.get("mutate", False)),
        )
        return report.to_dict()
    raise ValueError(f"Unknown perception action: {action!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="perception",
        description="Ghost Hands clean-room perception CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Show perception module status")
    delta_parser = sub.add_parser("pixel-delta", help="Compute real pixel delta between two PNGs")
    delta_parser.add_argument("before", help="Path to before PNG")
    delta_parser.add_argument("after", help="Path to after PNG")

    args = parser.parse_args(argv)
    if args.command == "status":
        result = dispatch_perception("status")
    elif args.command == "pixel-delta":
        result = dispatch_perception("pixel-delta", before=args.before, after=args.after)
    else:
        return 2

    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
