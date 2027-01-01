"""Pure-stdlib closed-loop post-action modality-true UX judge.

Provides:
- Frozen contract dataclasses (:class:`ExpectedVisualDelta`,
  :class:`ReplanRecommendation`, :class:`ModalityTrueUXVerdict`).
- Pure-stdlib 8-bit RGB/RGBA PNG decode, RGB encode, and verified ``#000000``
  ROI redaction helpers (zero Pillow/PIL/numpy).
- :class:`HostedJevVisionBoundary` enforcing the Hard Privacy Rail, mandatory
  pre-egress redaction, deterministic SHA-256 caching, per-call timeouts,
  circuit breaking, and honest fail-closed behavior.
- :class:`ModalityTrueUXJudge` supporting ``still``, strictly causal ``video``,
  and ``audio`` evaluation with metadata-invariance guarantees.
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import threading
import time
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.safety_walls import verify_redacted_regions_black

# Legacy gta1_grounding_judge / multimodal_critic modules were retired in the
# ghost_hands 8-module core reset.
MonitorDpiGeometry: Any = Any
RoiNormMilli: Any = Any
roi_norm_milli_to_px_box: Any = None
DeltaCritique: Any = Any
DirectorTakeInput: Any = Any
DirectorTakeRecord: Any = Any
MultiTakeDirectorCriticResult: Any = Any
run_multitake_director_critic_loop: Any = None
from fractalpus.multimodal_qa.audio_gate import evaluate_audio_qa
from fractalpus.multimodal_qa.types import (
    HOSTED_JEV_ALLOWED_PROVENANCES,
    scrub_local_path,
    scrub_value,
    validate_capture_provenance,
)
from fractalpus.multimodal_qa.visual_gate import inspect_png_bytes

HOSTED_VISION_ALLOWED_PROVENANCES: frozenset[str] = frozenset(
    {"isolated_hdesk_hwnd", "sandbox_browser_tab", "repo_static_asset"}
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_PNG_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
_PIXEL_DIFF_THRESHOLD = 8
_MAX_DIFF_PIXELS = 16_384
_MIN_MOTION_DELTA_DEFAULT = 0.005
_FLICKER_EPS = 1e-4

Modality = Literal["still", "video", "audio"]
VerdictStatus = Literal[
    "verified",
    "mismatch",
    "ambiguous_escalated",
    "blocked_privacy",
    "needs_reobserve",
]
ExecutionKind = Literal["local_zero_cost", "hosted_api"]
ReplanAction = Literal[
    "none",
    "zoom_bbox",
    "reobserve",
    "rollback",
    "escalate_authority",
]

_VALID_VERDICT_STATUSES: frozenset[str] = frozenset(
    {"verified", "mismatch", "ambiguous_escalated", "blocked_privacy", "needs_reobserve"}
)
_VALID_REPLAN_ACTIONS: frozenset[str] = frozenset(
    {"none", "zoom_bbox", "reobserve", "rollback", "escalate_authority"}
)

_CANON_LAW_1_HARDWARE_INPUT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "keyboard_input",
        "hardware_composite",
    }
)
_CANON_LAW_1_HOLLOW_BYPASS_TOKENS: tuple[str, ...] = (
    "--background",
    "bpy",
    "fluidsynth",
    "-renderproject",
    "runtime.evaluate",
    "cdp",
    "wm_settext",
    "urllib",
    "curl",
    "osc_bypass",
    "rpc_bypass",
    "headless_script",
)
_PROXY_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "proxy_pass",
        "claimed_passed",
        "exit_code",
        "log_pass",
        "text_only_ok",
        "mock_verdict",
        "skip_pixels",
    }
)


def _clamp_roi_norm_milli(
    roi_tuple: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    """Validate and normalize a ``(x, y, w, h)`` ROI in ``[0, 1000]`` milli-units."""
    if len(roi_tuple) != 4:
        raise ValueError(f"ROI must have 4 elements (x, y, w, h), got {len(roi_tuple)}")
    rx, ry, rw, rh = (int(v) for v in roi_tuple)
    rx = max(0, min(1000, rx))
    ry = max(0, min(1000, ry))
    rw = max(0, min(1000 - rx, rw))
    rh = max(0, min(1000 - ry, rh))
    return rx, ry, rw, rh


def _norm_milli_to_px_xywh(
    roi_tuple: tuple[int, int, int, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """Convert normalized ``(x, y, w, h)`` in ``[0, 1000]`` to pixel ``(rx, ry, rw, rh)``."""
    nx, ny, nw, nh = _clamp_roi_norm_milli(roi_tuple)
    rx = (nx * width) // 1000
    ry = (ny * height) // 1000
    rw = (nw * width) // 1000
    rh = (nh * height) // 1000
    if nw > 0 and rw == 0:
        rw = 1
    if nh > 0 and rh == 0:
        rh = 1
    return rx, ry, rw, rh


@dataclass(frozen=True)
class HardwareTraceReceipt:
    """Verifiable OS hardware-input trace receipt required by Canon Law 1."""

    input_kind: str
    event_count: int
    trace_sha256: str
    hollow_bypass_detected: bool = False
    bypass_driver: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> HardwareTraceReceipt:
        return cls(
            input_kind=str(data.get("input_kind", "")).strip().lower(),
            event_count=int(data.get("event_count", 0) or 0),
            trace_sha256=str(data.get("trace_sha256", "")).strip(),
            hollow_bypass_detected=bool(data.get("hollow_bypass_detected", False)),
            bypass_driver=(
                str(data["bypass_driver"]).strip()
                if data.get("bypass_driver") is not None
                else None
            ),
        )


def validate_canon_law_1_trace(
    hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None,
    *,
    require_hardware_trace: bool = False,
) -> tuple[bool, str | None]:
    """Check whether a hardware-input trace satisfies Canon Law 1.

    Returns ``(ok, reason)`` where ``reason`` is ``None`` when compliant.
    """
    if hardware_trace is None:
        if require_hardware_trace:
            return False, "missing_hardware_trace_receipt"
        return True, None
    receipt = (
        hardware_trace
        if isinstance(hardware_trace, HardwareTraceReceipt)
        else HardwareTraceReceipt.from_mapping(hardware_trace)
    )
    if receipt.hollow_bypass_detected:
        return False, f"canon_law_1_violation:hollow_bypass_detected:{receipt.bypass_driver or 'unknown'}"
    driver_lower = (receipt.bypass_driver or "").lower()
    if driver_lower:
        for tok in _CANON_LAW_1_HOLLOW_BYPASS_TOKENS:
            if tok in driver_lower:
                return False, f"canon_law_1_violation:bypass_driver:{tok}"
    kind_lower = receipt.input_kind.strip().lower()
    if kind_lower not in _CANON_LAW_1_HARDWARE_INPUT_KINDS:
        return False, f"canon_law_1_violation:non_hardware_input_kind:{kind_lower or 'empty'}"
    if receipt.event_count <= 0:
        return False, "missing_hardware_trace_receipt:empty_event_count"
    if not receipt.trace_sha256 or len(receipt.trace_sha256) < 16:
        return False, "missing_hardware_trace_receipt:invalid_trace_sha256"
    return True, None


def verify_verdict_receipt(verdict: ModalityTrueUXVerdict) -> bool:
    """Independently verify that a verdict's SHA-256 ``receipt_hash`` matches its contents."""
    expected = _compute_receipt_hash(
        status=verdict.status,
        passed=verdict.passed,
        modality=verdict.modality,
        confidence=verdict.confidence,
        execution_kind=verdict.execution_kind,
        causal_prefix_hash=verdict.causal_prefix_hash,
        frame_scores=verdict.frame_scores,
        model_slug=verdict.model_slug,
    )
    return verdict.receipt_hash == expected


def _detect_proxy_metadata_keys(metadata: Mapping[str, Any] | None) -> list[str]:
    if not metadata:
        return []
    return sorted(k for k in metadata if str(k).lower() in _PROXY_METADATA_KEYS)


# ---------------------------------------------------------------------------
# Frozen contract dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpectedVisualDelta:
    """Expected post-action UX contract for still, video, or audio verification."""

    action_id: str
    modality: Modality = "still"
    target_roi_norm_milli: tuple[int, int, int, int] = (0, 0, 1000, 1000)
    min_target_change_ratio: float = 0.02
    max_unrelated_drift_ratio: float = 0.50
    expected_text_markers: tuple[str, ...] = ()
    forbidden_error_markers: tuple[str, ...] = (
        "error",
        "exception",
        "failed",
        "access denied",
        "crash",
    )
    min_motion_frames: int = 2
    monotonic_checkpoints: tuple[float, ...] = ()
    max_flicker_ratio: float = 0.45
    max_freeze_run: int = 3
    expected_audio_min_duration_s: float = 0.0
    rollback_id: str | None = None


@dataclass(frozen=True)
class ReplanRecommendation:
    """Concrete next-step recovery or escalation directive after UX judging."""

    action: ReplanAction
    zoom_bbox_norm_milli: tuple[int, int, int, int] | None = None
    rollback_id: str | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "action": self.action,
                "zoom_bbox_norm_milli": (
                    list(self.zoom_bbox_norm_milli)
                    if self.zoom_bbox_norm_milli is not None
                    else None
                ),
                "rollback_id": self.rollback_id,
                "reason": self.reason,
            }
        )


@dataclass(frozen=True)
class ModalityTrueUXVerdict:
    """Structured closed-loop verdict emitted by :class:`ModalityTrueUXJudge`."""

    status: VerdictStatus
    passed: bool
    modality: Modality
    confidence: float
    execution_kind: ExecutionKind
    replan: ReplanRecommendation
    metrics: dict[str, Any]
    frame_scores: list[float]
    causal_prefix_hash: str
    latency_ms: float
    receipt_hash: str
    model_slug: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "passed": bool(self.passed),
                "modality": self.modality,
                "confidence": float(self.confidence),
                "execution_kind": self.execution_kind,
                "replan": self.replan.to_dict(),
                "metrics": dict(self.metrics),
                "frame_scores": [float(s) for s in self.frame_scores],
                "causal_prefix_hash": self.causal_prefix_hash,
                "latency_ms": float(self.latency_ms),
                "receipt_hash": self.receipt_hash,
                "model_slug": self.model_slug,
            }
        )


# ---------------------------------------------------------------------------
# Pure-stdlib PNG helpers (zero Pillow/PIL/numpy)
# ---------------------------------------------------------------------------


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


def _unfilter_scanlines(raw: bytes, height: int, stride: int, bpp: int) -> bytes:
    row_size = 1 + stride
    expected = height * row_size
    if len(raw) < expected:
        raise ValueError(f"truncated PNG scanlines: got {len(raw)} bytes, expected {expected}")
    out = bytearray(height * stride)
    prev_row = bytearray(stride)
    for y in range(height):
        offset = y * row_size
        filter_type = raw[offset]
        src_start = offset + 1
        src_end = src_start + stride
        dst_start = y * stride
        if filter_type == 0:
            row = bytearray(raw[src_start:src_end])
        elif filter_type == 1:
            row = bytearray(stride)
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                row[i] = (raw[src_start + i] + left) & 0xFF
        elif filter_type == 2:
            row = bytearray(stride)
            for i in range(stride):
                row[i] = (raw[src_start + i] + prev_row[i]) & 0xFF
        elif filter_type == 3:
            row = bytearray(stride)
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                row[i] = (raw[src_start + i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:
            row = bytearray(stride)
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (raw[src_start + i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"unsupported PNG filter type: {filter_type}")
        out[dst_start : dst_start + stride] = row
        prev_row = row
    return bytes(out)


def decode_png_rgb(png_bytes: bytes) -> tuple[int, int, bytes]:
    """Decode an 8-bit RGB or RGBA PNG into ``(width, height, rgb_bytes)``.

    Handles all five PNG scanline filter types (0..4). RGBA images are
    alpha-composited over black so redacted ``(0, 0, 0, 255)`` pixels remain
    strictly ``(0, 0, 0)``.
    """
    if not isinstance(png_bytes, (bytes, bytearray)) or not bytes(png_bytes).startswith(_PNG_SIGNATURE):
        raise ValueError("invalid PNG signature")

    data = bytes(png_bytes)
    data_len = len(data)
    pos = len(_PNG_SIGNATURE)
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    idat_parts: list[bytes] = []
    seen_iend = False

    while pos < data_len:
        if pos + 8 > data_len:
            raise ValueError("truncated PNG chunk header")
        length = struct.unpack_from(">I", data, pos)[0]
        chunk_type = data[pos + 4 : pos + 8]
        chunk_start = pos + 8
        chunk_end = chunk_start + length
        next_pos = chunk_end + 4
        if next_pos > data_len:
            raise ValueError("truncated PNG chunk body or CRC")
        chunk_data = data[chunk_start:chunk_end]
        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError(f"invalid IHDR length: {length}")
            ihdr = struct.unpack(">IIBBBBB", chunk_data)
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            seen_iend = True
            break
        pos = next_pos

    if ihdr is None:
        raise ValueError("missing PNG IHDR chunk")
    if not idat_parts:
        raise ValueError("missing PNG IDAT chunk")
    if not seen_iend:
        raise ValueError("missing PNG IEND chunk")

    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid PNG dimensions: {width}x{height}")
    if compression != 0 or filter_method != 0:
        raise ValueError("unsupported PNG compression or filter method")
    if interlace != 0:
        raise ValueError("unsupported PNG interlacing")
    if bit_depth != 8:
        raise ValueError(f"unsupported PNG bit depth: {bit_depth}")
    if color_type not in (2, 6):
        raise ValueError(f"unsupported PNG color type: {color_type}")

    channels = 3 if color_type == 2 else 4
    stride = width * channels
    expected_raw = height * (1 + stride)
    if expected_raw > _MAX_PNG_UNCOMPRESSED_BYTES:
        raise ValueError("PNG uncompressed size exceeds safety limit")

    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error as exc:
        raise ValueError(f"corrupt PNG IDAT stream: {exc}") from exc

    pixels = _unfilter_scanlines(raw, height, stride, channels)
    if color_type == 2:
        return width, height, pixels

    # Composite RGBA over black: (c * a + 127) // 255 keeps (0, 0, 0, 255) == (0, 0, 0).
    rgb = bytearray(width * height * 3)
    src_idx = 0
    dst_idx = 0
    total_pixels = width * height
    for _ in range(total_pixels):
        a = pixels[src_idx + 3]
        if a == 255:
            rgb[dst_idx] = pixels[src_idx]
            rgb[dst_idx + 1] = pixels[src_idx + 1]
            rgb[dst_idx + 2] = pixels[src_idx + 2]
        elif a == 0:
            rgb[dst_idx] = 0
            rgb[dst_idx + 1] = 0
            rgb[dst_idx + 2] = 0
        else:
            rgb[dst_idx] = (pixels[src_idx] * a + 127) // 255
            rgb[dst_idx + 1] = (pixels[src_idx + 1] * a + 127) // 255
            rgb[dst_idx + 2] = (pixels[src_idx + 2] * a + 127) // 255
        src_idx += 4
        dst_idx += 3
    return width, height, bytes(rgb)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png_rgb(width: int, height: int, rgb: bytes) -> bytes:
    """Encode raw 8-bit RGB bytes into a valid uncompressed-filter PNG."""
    if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
        raise ValueError(f"width must be positive int, got {width!r}")
    if isinstance(height, bool) or not isinstance(height, int) or height <= 0:
        raise ValueError(f"height must be positive int, got {height!r}")
    if not isinstance(rgb, (bytes, bytearray)):
        raise ValueError("rgb must be bytes or bytearray")  # noqa: TRY004
    expected_len = width * height * 3
    if len(rgb) != expected_len:
        raise ValueError(f"rgb length mismatch: got {len(rgb)}, expected {expected_len}")

    stride = width * 3
    raw = bytearray(height * (1 + stride))
    src = memoryview(rgb)
    for y in range(height):
        dst_off = y * (1 + stride)
        raw[dst_off] = 0  # filter type None
        src_off = y * stride
        raw[dst_off + 1 : dst_off + 1 + stride] = src[src_off : src_off + stride]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=6)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def redact_png_regions_black(
    png_bytes: bytes,
    sensitive_rois_norm_milli: Sequence[tuple[int, int, int, int]],
) -> bytes:
    """Paint all normalized sensitive ROIs strictly ``#000000`` and verify."""
    width, height, rgb = decode_png_rgb(png_bytes)
    buf = bytearray(rgb)
    stride = width * 3
    px_boxes: list[tuple[int, int, int, int]] = []

    for raw_roi in sensitive_rois_norm_milli:
        rx, ry, rw, rh = _norm_milli_to_px_xywh(raw_roi, width, height)
        px_boxes.append((rx, ry, rw, rh))
        x0 = max(0, min(width, rx))
        y0 = max(0, min(height, ry))
        x1 = max(0, min(width, rx + rw))
        y1 = max(0, min(height, ry + rh))
        if x1 <= x0 or y1 <= y0:
            continue
        zeros = b"\x00" * ((x1 - x0) * 3)
        span = len(zeros)
        for y in range(y0, y1):
            off = y * stride + x0 * 3
            buf[off : off + span] = zeros

    redacted_bytes = encode_png_rgb(width, height, bytes(buf))
    if px_boxes and not verify_redacted_regions_black(redacted_bytes, px_boxes):
        raise ValueError("redacted PNG failed strict #000000 verification")
    return redacted_bytes


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _clamp01(value: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, float(value)))


def _compute_receipt_hash(
    *,
    status: str,
    passed: bool,
    modality: str,
    confidence: float,
    execution_kind: str,
    causal_prefix_hash: str,
    frame_scores: Sequence[float],
    model_slug: str | None,
) -> str:
    payload = json.dumps(
        {
            "status": status,
            "passed": bool(passed),
            "modality": modality,
            "confidence": round(float(confidence), 6),
            "execution_kind": execution_kind,
            "causal_prefix_hash": causal_prefix_hash,
            "frame_scores": [round(float(s), 6) for s in frame_scores],
            "model_slug": model_slug,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _make_verdict(
    *,
    status: VerdictStatus,
    passed: bool,
    modality: Modality,
    confidence: float,
    execution_kind: ExecutionKind,
    replan: ReplanRecommendation,
    metrics: dict[str, Any],
    frame_scores: list[float],
    causal_prefix_hash: str,
    t0: float,
    model_slug: str | None = None,
) -> ModalityTrueUXVerdict:
    conf = round(_clamp01(confidence), 6)
    scores = [round(_clamp01(s), 6) for s in frame_scores]
    receipt_hash = _compute_receipt_hash(
        status=status,
        passed=passed,
        modality=modality,
        confidence=conf,
        execution_kind=execution_kind,
        causal_prefix_hash=causal_prefix_hash,
        frame_scores=scores,
        model_slug=model_slug,
    )
    latency_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 3)
    return ModalityTrueUXVerdict(
        status=status,
        passed=passed,
        modality=modality,
        confidence=conf,
        execution_kind=execution_kind,
        replan=replan,
        metrics=metrics,
        frame_scores=scores,
        causal_prefix_hash=causal_prefix_hash,
        latency_ms=latency_ms,
        receipt_hash=receipt_hash,
        model_slug=model_slug,
    )


def _roi_to_px_bounds(
    roi_tuple: tuple[int, int, int, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """Return clamped ``(x0, y0, x1, y1)`` pixel bounds for a normalized ROI."""
    rx, ry, rw, rh = _norm_milli_to_px_xywh(roi_tuple, width, height)
    x0 = max(0, min(width - 1, rx))
    y0 = max(0, min(height - 1, ry))
    x1 = max(x0 + 1, min(width, rx + rw))
    y1 = max(y0 + 1, min(height, ry + rh))
    return x0, y0, x1, y1


def _compute_step_stride(width: int, height: int) -> int:
    total = width * height
    if total <= _MAX_DIFF_PIXELS:
        return 1
    return max(1, int(math.sqrt(total / _MAX_DIFF_PIXELS)))


def _diff_regions(
    before_rgb: bytes,
    after_rgb: bytes,
    width: int,
    height: int,
    roi_bounds: tuple[int, int, int, int],
) -> tuple[float, float, float]:
    """Return ``(target_change_ratio, unrelated_drift_ratio, mean_roi_lum_delta)``.

    Uses deterministic stride sampling on large images so latency remains low.
    """
    x0, y0, x1, y1 = roi_bounds
    stride = width * 3
    step = _compute_step_stride(width, height)
    thresh = _PIXEL_DIFF_THRESHOLD

    target_total = 0
    target_changed = 0
    outside_total = 0
    outside_changed = 0
    lum_delta_sum = 0.0

    for y in range(0, height, step):
        in_y = y0 <= y < y1
        row_off = y * stride
        for x in range(0, width, step):
            off = row_off + x * 3
            dr = after_rgb[off] - before_rgb[off]
            dg = after_rgb[off + 1] - before_rgb[off + 1]
            db = after_rgb[off + 2] - before_rgb[off + 2]
            max_diff = max(abs(dr), abs(dg), abs(db))
            changed = max_diff > thresh
            if in_y and x0 <= x < x1:
                target_total += 1
                if changed:
                    target_changed += 1
                lum_delta_sum += (0.2126 * dr + 0.7152 * dg + 0.0722 * db) / 255.0
            else:
                outside_total += 1
                if changed:
                    outside_changed += 1

    # Ensure tiny ROIs still get measured even if step skipped over them.
    if target_total == 0:
        for y in range(y0, y1):
            row_off = y * stride
            for x in range(x0, x1):
                off = row_off + x * 3
                dr = after_rgb[off] - before_rgb[off]
                dg = after_rgb[off + 1] - before_rgb[off + 1]
                db = after_rgb[off + 2] - before_rgb[off + 2]
                target_total += 1
                if max(abs(dr), abs(dg), abs(db)) > thresh:
                    target_changed += 1
                lum_delta_sum += (0.2126 * dr + 0.7152 * dg + 0.0722 * db) / 255.0

    target_ratio = (target_changed / target_total) if target_total > 0 else 0.0
    outside_ratio = (outside_changed / outside_total) if outside_total > 0 else 0.0
    mean_lum_delta = (lum_delta_sum / target_total) if target_total > 0 else 0.0
    return target_ratio, outside_ratio, mean_lum_delta


def _check_text_markers(
    text_snapshot: str,
    expected: ExpectedVisualDelta,
) -> tuple[list[str], list[str]]:
    lower = (text_snapshot or "").lower()
    forbidden_hits = [m for m in expected.forbidden_error_markers if m and m.lower() in lower]
    missing_expected = [m for m in expected.expected_text_markers if m and m.lower() not in lower]
    return forbidden_hits, missing_expected


def _check_canonical_provenance(provenance: str) -> bool:
    try:
        validate_capture_provenance(provenance)
        return True
    except ValueError:
        return False


def _hash_still_prefix(before_png: bytes, after_png: bytes, expected: ExpectedVisualDelta) -> str:
    h = hashlib.sha256()
    h.update(before_png)
    h.update(b"|")
    h.update(after_png)
    h.update(b"|")
    h.update(expected.action_id.encode("utf-8"))
    h.update(b"|")
    h.update(",".join(str(v) for v in expected.target_roi_norm_milli).encode("utf-8"))
    return h.hexdigest()


def _hash_video_prefix(prefix: Sequence[bytes], expected: ExpectedVisualDelta) -> str:
    h = hashlib.sha256()
    for frame in prefix:
        h.update(hashlib.sha256(frame).digest())
        h.update(b"|")
    h.update(expected.action_id.encode("utf-8"))
    h.update(b"|")
    h.update(",".join(str(v) for v in expected.target_roi_norm_milli).encode("utf-8"))
    return h.hexdigest()


def _hash_audio_prefix(audio_bytes: bytes | None, asset_ref: str, expected: ExpectedVisualDelta) -> str:
    h = hashlib.sha256()
    if audio_bytes is not None:
        h.update(hashlib.sha256(audio_bytes).digest())
    else:
        h.update(asset_ref.encode("utf-8"))
    h.update(b"|")
    h.update(expected.action_id.encode("utf-8"))
    h.update(b"|")
    h.update(f"{expected.expected_audio_min_duration_s:.6f}".encode())
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Hosted Jev vision escalation boundary
# ---------------------------------------------------------------------------


class HostedJevVisionBoundary:
    """Privacy-walled, cached, circuit-broken boundary for hosted vision checks."""

    def __init__(
        self,
        *,
        ambiguity_low: float = 0.35,
        ambiguity_high: float = 0.75,
        transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        timeout_s: float = 5.0,
        max_failures: int = 3,
        cache_dir: str | Path | None = None,
    ) -> None:
        self.ambiguity_low = float(ambiguity_low)
        self.ambiguity_high = float(ambiguity_high)
        self._transport = transport
        self.timeout_s = max(0.01, float(timeout_s))
        self.max_failures = max(1, int(max_failures))
        self.cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._lock = threading.Lock()
        self._memory_cache: dict[str, dict[str, Any]] = {}
        self._call_count = 0
        self._cache_hits = 0
        self._consecutive_failures = 0

    @property
    def call_count(self) -> int:
        with self._lock:
            return self._call_count

    @property
    def cache_hits(self) -> int:
        with self._lock:
            return self._cache_hits

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._consecutive_failures

    @property
    def circuit_open(self) -> bool:
        with self._lock:
            return self._consecutive_failures >= self.max_failures

    def _build_cache_key(
        self,
        redacted_bytes: bytes,
        expected: ExpectedVisualDelta,
    ) -> str:
        payload = json.dumps(
            {
                "model": MODEL_SLUG_JEV_1_16_0,
                "image_sha256": hashlib.sha256(redacted_bytes).hexdigest(),
                "action_id": expected.action_id,
                "modality": expected.modality,
                "target_roi_norm_milli": list(expected.target_roi_norm_milli),
                "min_target_change_ratio": expected.min_target_change_ratio,
                "max_unrelated_drift_ratio": expected.max_unrelated_drift_ratio,
                "expected_text_markers": list(expected.expected_text_markers),
                "forbidden_error_markers": list(expected.forbidden_error_markers),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _load_cache(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            if cache_key in self._memory_cache:
                return dict(self._memory_cache[cache_key])
        if self.cache_dir is None:
            return None
        cache_path = self.cache_dir / f"{cache_key}.json"
        if not cache_path.is_file():
            return None
        try:
            loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(loaded, dict):
            return None
        with self._lock:
            self._memory_cache[cache_key] = dict(loaded)
        return dict(loaded)

    def _store_cache(self, cache_key: str, entry: dict[str, Any]) -> None:
        with self._lock:
            self._memory_cache[cache_key] = dict(entry)
        if self.cache_dir is None:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = self.cache_dir / f"{cache_key}.json"
            cache_path.write_text(json.dumps(entry, sort_keys=True), encoding="utf-8")
        except OSError:
            pass

    def _record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1

    def _record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0

    def _invoke_transport_with_timeout(self, payload: dict[str, Any]) -> Mapping[str, Any]:
        assert self._transport is not None
        executor = ThreadPoolExecutor(max_workers=1)
        future = executor.submit(self._transport, payload)
        try:
            return future.result(timeout=self.timeout_s)
        except FuturesTimeoutError as exc:
            executor.shutdown(wait=False, cancel_futures=True)
            raise TimeoutError(f"hosted transport timed out after {self.timeout_s:.2f}s") from exc
        except Exception:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        else:
            executor.shutdown(wait=True)

    def _build_hosted_verdict(
        self,
        response: Mapping[str, Any],
        expected: ExpectedVisualDelta,
        *,
        cache_hit: bool,
        capture_provenance: str,
        causal_prefix_hash: str,
        frame_scores: list[float],
        local_confidence: float,
        t0: float,
    ) -> ModalityTrueUXVerdict:
        raw_passed = response.get("passed")
        passed = bool(raw_passed) if isinstance(raw_passed, bool) else False
        raw_conf = response.get("confidence", local_confidence)
        try:
            confidence = _clamp01(float(raw_conf))
        except (TypeError, ValueError):
            confidence = _clamp01(local_confidence)

        raw_status = response.get("status")
        if isinstance(raw_status, str) and raw_status in _VALID_VERDICT_STATUSES:
            status: VerdictStatus = raw_status  # type: ignore[assignment]
        else:
            status = "verified" if passed else "mismatch"

        replan_raw = response.get("replan")
        if isinstance(replan_raw, Mapping):
            action_raw = replan_raw.get("action", "none" if passed else "reobserve")
            action: ReplanAction = (
                action_raw if action_raw in _VALID_REPLAN_ACTIONS else ("none" if passed else "reobserve")  # type: ignore[assignment]
            )
            zoom_raw = replan_raw.get("zoom_bbox_norm_milli")
            zoom_bbox = (
                tuple(int(v) for v in zoom_raw)
                if isinstance(zoom_raw, (list, tuple)) and len(zoom_raw) == 4
                else None
            )
            replan = ReplanRecommendation(
                action=action,
                zoom_bbox_norm_milli=zoom_bbox,  # type: ignore[arg-type]
                rollback_id=(
                    str(replan_raw["rollback_id"])
                    if replan_raw.get("rollback_id") is not None
                    else (expected.rollback_id if action == "rollback" else None)
                ),
                reason=scrub_local_path(str(replan_raw.get("reason", ""))),
            )
        else:
            replan = (
                ReplanRecommendation(action="none")
                if passed
                else ReplanRecommendation(
                    action="reobserve",
                    reason=scrub_local_path(str(response.get("reason", "hosted_mismatch"))),
                )
            )

        return _make_verdict(
            status=status,
            passed=passed,
            modality=expected.modality,
            confidence=confidence,
            execution_kind="hosted_api",
            replan=replan,
            metrics={
                "cache_hit": cache_hit,
                "capture_provenance": capture_provenance,
                "base_provenance_allowed": capture_provenance in HOSTED_JEV_ALLOWED_PROVENANCES,
                "local_confidence": round(_clamp01(local_confidence), 6),
                "hosted_reason": scrub_local_path(str(response.get("reason", ""))),
            },
            frame_scores=frame_scores,
            causal_prefix_hash=causal_prefix_hash,
            t0=t0,
            model_slug=MODEL_SLUG_JEV_1_16_0,
        )

    def evaluate_ambiguous(
        self,
        image_bytes: bytes,
        expected: ExpectedVisualDelta,
        *,
        capture_provenance: str,
        sensitive_rois: Sequence[tuple[int, int, int, int]] = (),
        local_confidence: float = 0.5,
        causal_prefix_hash: str = "",
        frame_scores: Sequence[float] = (),
        t0: float | None = None,
    ) -> ModalityTrueUXVerdict:
        """Evaluate an ambiguous image via the hosted vision boundary with strict rails."""
        start_t = time.perf_counter() if t0 is None else t0
        prefix_hash = causal_prefix_hash or hashlib.sha256(image_bytes).hexdigest()
        scores = list(frame_scores)

        # 1. Hard privacy wall before any redaction/cache/egress.
        if capture_provenance not in HOSTED_VISION_ALLOWED_PROVENANCES:
            return _make_verdict(
                status="blocked_privacy",
                passed=False,
                modality=expected.modality,
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="escalate_authority",
                    reason=f"disallowed_capture_provenance:{capture_provenance}",
                ),
                metrics={
                    "capture_provenance": capture_provenance,
                    "blocked_reason": "provenance_not_allowed",
                },
                frame_scores=scores,
                causal_prefix_hash=prefix_hash,
                t0=start_t,
                model_slug=None,
            )

        # 2. Mandatory redaction + strict #000000 verification before egress.
        redacted_bytes = image_bytes
        if sensitive_rois:
            try:
                redacted_bytes = redact_png_regions_black(image_bytes, sensitive_rois)
                w, h, _ = decode_png_rgb(redacted_bytes)
                px_boxes = [
                    _norm_milli_to_px_xywh(r, w, h)
                    for r in sensitive_rois
                ]
                if not verify_redacted_regions_black(redacted_bytes, px_boxes):
                    raise ValueError("post_redaction_verification_failed")
            except Exception as exc:  # noqa: BLE001
                return _make_verdict(
                    status="blocked_privacy",
                    passed=False,
                    modality=expected.modality,
                    confidence=0.0,
                    execution_kind="local_zero_cost",
                    replan=ReplanRecommendation(
                        action="escalate_authority",
                        reason=f"redaction_failed:{scrub_local_path(str(exc))}",
                    ),
                    metrics={
                        "capture_provenance": capture_provenance,
                        "blocked_reason": "redaction_verification_failed",
                    },
                    frame_scores=scores,
                    causal_prefix_hash=prefix_hash,
                    t0=start_t,
                    model_slug=None,
                )

        # 3. Deterministic SHA-256 cache lookup.
        cache_key = self._build_cache_key(redacted_bytes, expected)
        cached = self._load_cache(cache_key)
        if cached is not None:
            with self._lock:
                self._cache_hits += 1
            return self._build_hosted_verdict(
                cached,
                expected,
                cache_hit=True,
                capture_provenance=capture_provenance,
                causal_prefix_hash=prefix_hash,
                frame_scores=scores,
                local_confidence=local_confidence,
                t0=start_t,
            )

        # 4. Circuit breaker check.
        if self.circuit_open:
            return _make_verdict(
                status="needs_reobserve",
                passed=False,
                modality=expected.modality,
                confidence=_clamp01(local_confidence),
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason="circuit_breaker_open",
                ),
                metrics={
                    "capture_provenance": capture_provenance,
                    "circuit_open": True,
                    "consecutive_failures": self.consecutive_failures,
                },
                frame_scores=scores,
                causal_prefix_hash=prefix_hash,
                t0=start_t,
                model_slug=None,
            )

        # 5. Honest failure if no transport is configured.
        if self._transport is None:
            self._record_failure()
            return _make_verdict(
                status="needs_reobserve",
                passed=False,
                modality=expected.modality,
                confidence=_clamp01(local_confidence),
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason="hosted_transport_unavailable",
                ),
                metrics={
                    "capture_provenance": capture_provenance,
                    "consecutive_failures": self.consecutive_failures,
                },
                frame_scores=scores,
                causal_prefix_hash=prefix_hash,
                t0=start_t,
                model_slug=None,
            )

        # 6. Execute hosted transport with real per-call timeout.
        payload: dict[str, Any] = {
            "model": MODEL_SLUG_JEV_1_16_0,
            "image_bytes": redacted_bytes,
            "action_id": expected.action_id,
            "modality": expected.modality,
            "target_roi_norm_milli": expected.target_roi_norm_milli,
            "capture_provenance": capture_provenance,
            "local_confidence": local_confidence,
        }
        with self._lock:
            self._call_count += 1
        try:
            response = self._invoke_transport_with_timeout(payload)
        except Exception as exc:  # noqa: BLE001
            self._record_failure()
            return _make_verdict(
                status="needs_reobserve",
                passed=False,
                modality=expected.modality,
                confidence=_clamp01(local_confidence),
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason=f"hosted_transport_error:{scrub_local_path(str(exc))}",
                ),
                metrics={
                    "capture_provenance": capture_provenance,
                    "consecutive_failures": self.consecutive_failures,
                },
                frame_scores=scores,
                causal_prefix_hash=prefix_hash,
                t0=start_t,
                model_slug=None,
            )

        if not isinstance(response, Mapping):
            self._record_failure()
            return _make_verdict(
                status="needs_reobserve",
                passed=False,
                modality=expected.modality,
                confidence=_clamp01(local_confidence),
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason="hosted_transport_invalid_response",
                ),
                metrics={
                    "capture_provenance": capture_provenance,
                    "consecutive_failures": self.consecutive_failures,
                },
                frame_scores=scores,
                causal_prefix_hash=prefix_hash,
                t0=start_t,
                model_slug=None,
            )

        self._record_success()
        cacheable = {
            "passed": bool(response.get("passed", False)),
            "confidence": float(response.get("confidence", local_confidence))
            if isinstance(response.get("confidence"), (int, float))
            and not isinstance(response.get("confidence"), bool)
            else _clamp01(local_confidence),
            "status": response.get("status"),
            "reason": scrub_local_path(str(response.get("reason", ""))),
            "replan": dict(response["replan"]) if isinstance(response.get("replan"), Mapping) else None,
        }
        self._store_cache(cache_key, cacheable)
        return self._build_hosted_verdict(
            cacheable,
            expected,
            cache_hit=False,
            capture_provenance=capture_provenance,
            causal_prefix_hash=prefix_hash,
            frame_scores=scores,
            local_confidence=local_confidence,
            t0=start_t,
        )


# ---------------------------------------------------------------------------
# Closed-loop modality-true UX judge
# ---------------------------------------------------------------------------


class ModalityTrueUXJudge:
    """Closed-loop post-action UX judge for still, video, and audio modalities."""

    def __init__(self, hosted_boundary: HostedJevVisionBoundary | None = None) -> None:
        self._hosted_boundary = hosted_boundary

    def _should_escalate(self, confidence: float) -> bool:
        if self._hosted_boundary is None:
            return False
        return self._hosted_boundary.ambiguity_low < confidence < self._hosted_boundary.ambiguity_high

    def evaluate_still(
        self,
        before_png: bytes,
        after_png: bytes,
        expected: ExpectedVisualDelta,
        *,
        capture_provenance: str = "repo_static_asset",
        sensitive_rois: Sequence[tuple[int, int, int, int]] = (),
        text_snapshot: str = "",
        metadata: Mapping[str, Any] | None = None,
        hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None = None,
        require_hardware_trace: bool = False,
    ) -> ModalityTrueUXVerdict:
        """Evaluate a before/after PNG pair against ``expected`` (metadata-invariant)."""
        proxy_keys = _detect_proxy_metadata_keys(metadata)
        t0 = time.perf_counter()
        prefix_hash = _hash_still_prefix(before_png, after_png, expected)

        trace_ok, trace_reason = validate_canon_law_1_trace(
            hardware_trace,
            require_hardware_trace=require_hardware_trace,
        )
        if not trace_ok:
            is_violation = bool(trace_reason and trace_reason.startswith("canon_law_1_violation"))
            return _make_verdict(
                status="mismatch" if is_violation else "needs_reobserve",
                passed=False,
                modality="still",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="escalate_authority" if is_violation else "reobserve",
                    reason=trace_reason or "canon_law_1_violation",
                ),
                metrics={
                    "canon_law_1_ok": False,
                    "canon_law_1_reason": trace_reason,
                    "proxy_claims_ignored": bool(proxy_keys),
                    "ignored_proxy_keys": proxy_keys,
                    "canonical_provenance": _check_canonical_provenance(capture_provenance),
                },
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        forbidden_hits, missing_expected = _check_text_markers(text_snapshot, expected)
        if forbidden_hits:
            action: ReplanAction = "rollback" if expected.rollback_id else "reobserve"
            return _make_verdict(
                status="mismatch",
                passed=False,
                modality="still",
                confidence=0.05,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action=action,
                    rollback_id=expected.rollback_id if action == "rollback" else None,
                    reason=f"forbidden_error_marker:{','.join(forbidden_hits)}",
                ),
                metrics={
                    "forbidden_error_hits": forbidden_hits,
                    "missing_expected_markers": missing_expected,
                    "canonical_provenance": _check_canonical_provenance(capture_provenance),
                },
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        after_qa = inspect_png_bytes(after_png, min_width=1, min_height=1)
        before_qa = inspect_png_bytes(before_png, min_width=1, min_height=1)
        try:
            bw, bh, b_rgb = decode_png_rgb(before_png)
            aw, ah, a_rgb = decode_png_rgb(after_png)
        except ValueError as exc:
            return _make_verdict(
                status="mismatch",
                passed=False,
                modality="still",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason=f"corrupt_png:{exc}",
                ),
                metrics={"issues": [str(exc)], "after_qa_ok": bool(after_qa.get("ok"))},
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        if (bw, bh) != (aw, ah):
            return _make_verdict(
                status="mismatch",
                passed=False,
                modality="still",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason=f"dimension_mismatch:{bw}x{bh}!={aw}x{ah}",
                ),
                metrics={"before_dimensions": [bw, bh], "after_dimensions": [aw, ah]},
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        if after_qa.get("is_blank") is True:
            return _make_verdict(
                status="mismatch",
                passed=False,
                modality="still",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason="blank_after_frame",
                ),
                metrics={
                    "after_is_blank": True,
                    "after_luminance_variance": after_qa.get("luminance_variance"),
                },
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        roi_bounds = _roi_to_px_bounds(expected.target_roi_norm_milli, aw, ah)
        target_ratio, drift_ratio, mean_lum_delta = _diff_regions(b_rgb, a_rgb, aw, ah, roi_bounds)

        target_ok = target_ratio >= expected.min_target_change_ratio
        drift_ok = drift_ratio <= expected.max_unrelated_drift_ratio
        text_ok = not missing_expected
        passed = target_ok and drift_ok and text_ok

        # Compute smooth local confidence in [0, 1].
        if expected.min_target_change_ratio > 0.0:
            delta_score = min(1.0, target_ratio / max(expected.min_target_change_ratio * 2.0, 1e-6))
        else:
            delta_score = 1.0
        drift_penalty = (
            max(0.0, (drift_ratio - expected.max_unrelated_drift_ratio) / max(1.0 - expected.max_unrelated_drift_ratio, 1e-6))
            if drift_ratio > expected.max_unrelated_drift_ratio
            else 0.0
        )
        if passed:
            confidence = max(0.76, min(0.99, 0.55 + 0.45 * delta_score - 0.15 * drift_ratio))
        else:
            raw_conf = 0.45 * delta_score - 0.35 * drift_penalty - (0.20 if not text_ok else 0.0)
            if not target_ok and target_ratio == 0.0:
                confidence = 0.10
            else:
                confidence = _clamp01(raw_conf)

        if passed:
            status: VerdictStatus = "verified"
            replan = ReplanRecommendation(action="none")
        elif not target_ok:
            status = "mismatch"
            replan = ReplanRecommendation(
                action="zoom_bbox",
                zoom_bbox_norm_milli=expected.target_roi_norm_milli,
                reason=f"target_change_below_min:{target_ratio:.4f}<{expected.min_target_change_ratio:.4f}",
            )
        elif not drift_ok:
            status = "mismatch"
            replan = ReplanRecommendation(
                action="reobserve",
                reason=f"unrelated_drift_exceeded:{drift_ratio:.4f}>{expected.max_unrelated_drift_ratio:.4f}",
            )
        else:
            status = "mismatch"
            replan = ReplanRecommendation(
                action="reobserve",
                reason=f"missing_expected_markers:{','.join(missing_expected)}",
            )

        frame_scores = [round(_clamp01(target_ratio), 6)]
        if self._should_escalate(confidence):
            assert self._hosted_boundary is not None
            return self._hosted_boundary.evaluate_ambiguous(
                after_png,
                expected,
                capture_provenance=capture_provenance,
                sensitive_rois=sensitive_rois,
                local_confidence=confidence,
                causal_prefix_hash=prefix_hash,
                frame_scores=frame_scores,
                t0=t0,
            )

        return _make_verdict(
            status=status,
            passed=passed,
            modality="still",
            confidence=confidence,
            execution_kind="local_zero_cost",
            replan=replan,
            metrics={
                "target_change_ratio": round(target_ratio, 6),
                "unrelated_drift_ratio": round(drift_ratio, 6),
                "mean_roi_luminance_delta": round(mean_lum_delta, 6),
                "dimensions": [aw, ah],
                "before_is_blank": before_qa.get("is_blank"),
                "after_is_blank": after_qa.get("is_blank"),
                "missing_expected_markers": missing_expected,
                "forbidden_error_hits": forbidden_hits,
                "canonical_provenance": _check_canonical_provenance(capture_provenance),
                "proxy_claims_ignored": bool(proxy_keys),
                "ignored_proxy_keys": proxy_keys,
                "canon_law_1_ok": True,
            },
            frame_scores=frame_scores,
            causal_prefix_hash=prefix_hash,
            t0=t0,
        )

    def evaluate_video(
        self,
        frames_png: Sequence[bytes],
        expected: ExpectedVisualDelta,
        *,
        step_index: int | None = None,
        capture_provenance: str = "repo_static_asset",
        sensitive_rois: Sequence[tuple[int, int, int, int]] = (),
        text_snapshot: str = "",
        metadata: Mapping[str, Any] | None = None,
        hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None = None,
        require_hardware_trace: bool = False,
    ) -> ModalityTrueUXVerdict:
        """Strictly causal video evaluation using only frames ``[:step_index + 1]``."""
        proxy_keys = _detect_proxy_metadata_keys(metadata)
        t0 = time.perf_counter()

        trace_ok, trace_reason = validate_canon_law_1_trace(
            hardware_trace,
            require_hardware_trace=require_hardware_trace,
        )
        if not trace_ok:
            is_violation = bool(trace_reason and trace_reason.startswith("canon_law_1_violation"))
            return _make_verdict(
                status="mismatch" if is_violation else "needs_reobserve",
                passed=False,
                modality="video",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="escalate_authority" if is_violation else "reobserve",
                    reason=trace_reason or "canon_law_1_violation",
                ),
                metrics={
                    "canon_law_1_ok": False,
                    "canon_law_1_reason": trace_reason,
                    "proxy_claims_ignored": bool(proxy_keys),
                    "ignored_proxy_keys": proxy_keys,
                    "canonical_provenance": _check_canonical_provenance(capture_provenance),
                },
                frame_scores=[0.0],
                causal_prefix_hash=_hash_video_prefix(frames_png, expected),
                t0=t0,
            )

        total_len = len(frames_png)
        if step_index is not None:
            if not (0 <= step_index < total_len):
                return _make_verdict(
                    status="needs_reobserve",
                    passed=False,
                    modality="video",
                    confidence=0.0,
                    execution_kind="local_zero_cost",
                    replan=ReplanRecommendation(
                        action="reobserve",
                        reason=f"invalid_step_index:{step_index}_for_len_{total_len}",
                    ),
                    metrics={"frame_count": total_len, "step_index": step_index},
                    frame_scores=[],
                    causal_prefix_hash=hashlib.sha256(b"invalid_step_index").hexdigest(),
                    t0=t0,
                )
            prefix: list[bytes] = list(frames_png[: step_index + 1])
        else:
            prefix = list(frames_png)

        prefix_hash = _hash_video_prefix(prefix, expected)

        forbidden_hits, missing_expected = _check_text_markers(text_snapshot, expected)
        if forbidden_hits:
            action: ReplanAction = "rollback" if expected.rollback_id else "reobserve"
            return _make_verdict(
                status="mismatch",
                passed=False,
                modality="video",
                confidence=0.05,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action=action,
                    rollback_id=expected.rollback_id if action == "rollback" else None,
                    reason=f"forbidden_error_marker:{','.join(forbidden_hits)}",
                ),
                metrics={
                    "prefix_length": len(prefix),
                    "forbidden_error_hits": forbidden_hits,
                    "missing_expected_markers": missing_expected,
                },
                frame_scores=[0.0 for _ in prefix],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        if len(prefix) < 2:
            return _make_verdict(
                status="mismatch",
                passed=False,
                modality="video",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="reobserve",
                    reason="insufficient_video_frames",
                ),
                metrics={"prefix_length": len(prefix)},
                frame_scores=[0.0 for _ in prefix],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        decoded: list[tuple[int, int, bytes]] = []
        for idx, frame in enumerate(prefix):
            qa = inspect_png_bytes(frame, min_width=1, min_height=1)
            if qa.get("is_blank") is True:
                return _make_verdict(
                    status="mismatch",
                    passed=False,
                    modality="video",
                    confidence=0.0,
                    execution_kind="local_zero_cost",
                    replan=ReplanRecommendation(
                        action="reobserve",
                        reason=f"blank_video_frame:{idx}",
                    ),
                    metrics={"prefix_length": len(prefix), "blank_frame_index": idx},
                    frame_scores=[0.0 for _ in range(idx + 1)],
                    causal_prefix_hash=prefix_hash,
                    t0=t0,
                )
            try:
                decoded.append(decode_png_rgb(frame))
            except ValueError as exc:
                return _make_verdict(
                    status="mismatch",
                    passed=False,
                    modality="video",
                    confidence=0.0,
                    execution_kind="local_zero_cost",
                    replan=ReplanRecommendation(
                        action="reobserve",
                        reason=f"corrupt_video_frame:{idx}:{exc}",
                    ),
                    metrics={"prefix_length": len(prefix), "corrupt_frame_index": idx},
                    frame_scores=[0.0 for _ in range(idx + 1)],
                    causal_prefix_hash=prefix_hash,
                    t0=t0,
                )

        base_w, base_h, base_rgb = decoded[0]
        for idx, (fw, fh, _) in enumerate(decoded[1:], start=1):
            if (fw, fh) != (base_w, base_h):
                return _make_verdict(
                    status="mismatch",
                    passed=False,
                    modality="video",
                    confidence=0.0,
                    execution_kind="local_zero_cost",
                    replan=ReplanRecommendation(
                        action="reobserve",
                        reason=f"video_dimension_mismatch:{idx}",
                    ),
                    metrics={"prefix_length": len(prefix), "mismatch_frame_index": idx},
                    frame_scores=[0.0 for _ in range(idx + 1)],
                    causal_prefix_hash=prefix_hash,
                    t0=t0,
                )

        roi_bounds = _roi_to_px_bounds(expected.target_roi_norm_milli, base_w, base_h)
        motion_thresh = max(_MIN_MOTION_DELTA_DEFAULT, expected.min_target_change_ratio)

        # Strictly causal per-frame scoring: frame_scores[t] depends only on prefix[:t+1].
        frame_scores: list[float] = [0.0]
        step_deltas: list[float] = []
        signed_lum_deltas: list[float] = []
        cumulative_progress: list[float] = [0.0]
        active_transitions = 0
        current_freeze_run = 0
        longest_freeze_run = 0

        for t in range(1, len(decoded)):
            prev_rgb = decoded[t - 1][2]
            curr_rgb = decoded[t][2]
            delta_ratio, _drift, lum_delta = _diff_regions(
                prev_rgb, curr_rgb, base_w, base_h, roi_bounds
            )
            _, _, prog_from_zero = _diff_regions(base_rgb, curr_rgb, base_w, base_h, roi_bounds)
            step_deltas.append(delta_ratio)
            signed_lum_deltas.append(lum_delta)
            cumulative_progress.append(prog_from_zero)
            frame_scores.append(round(_clamp01(delta_ratio), 6))
            if delta_ratio >= motion_thresh:
                active_transitions += 1
                current_freeze_run = 0
            else:
                current_freeze_run += 1
                longest_freeze_run = max(longest_freeze_run, current_freeze_run)

        # Flicker detection: sign reversals across consecutive non-trivial luminance deltas.
        nonzero_signs: list[int] = []
        for ld in signed_lum_deltas:
            if ld > _FLICKER_EPS:
                nonzero_signs.append(1)
            elif ld < -_FLICKER_EPS:
                nonzero_signs.append(-1)
        reversals = 0
        for i in range(1, len(nonzero_signs)):
            if nonzero_signs[i] != nonzero_signs[i - 1]:
                reversals += 1
        flicker_ratio = (
            reversals / max(1, len(nonzero_signs) - 1) if len(nonzero_signs) >= 2 else 0.0
        )

        # Strictly causal monotonic regression check.
        monotonic_ok = True
        monotonic_regressions = 0
        if expected.monotonic_checkpoints:
            prior_peak = cumulative_progress[0]
            for val in cumulative_progress[1:]:
                if val + 1e-4 < prior_peak * 0.90:
                    monotonic_regressions += 1
                prior_peak = max(prior_peak, val)
            if monotonic_regressions > 0:
                monotonic_ok = False

        motion_ok = active_transitions >= expected.min_motion_frames
        freeze_ok = longest_freeze_run <= expected.max_freeze_run
        flicker_ok = flicker_ratio <= expected.max_flicker_ratio
        text_ok = not missing_expected

        passed = motion_ok and freeze_ok and flicker_ok and monotonic_ok and text_ok

        if passed:
            confidence = max(
                0.76,
                min(0.99, 0.70 + 0.20 * (1.0 - flicker_ratio) + 0.09 * min(1.0, active_transitions / max(1, expected.min_motion_frames))),
            )
            status: VerdictStatus = "verified"
            replan = ReplanRecommendation(action="none")
        else:
            motion_frac = min(1.0, active_transitions / max(1, expected.min_motion_frames))
            confidence = _clamp01(0.40 * motion_frac - 0.25 * flicker_ratio)
            status = "mismatch"
            if not motion_ok:
                replan = ReplanRecommendation(
                    action="zoom_bbox",
                    zoom_bbox_norm_milli=expected.target_roi_norm_milli,
                    reason=f"insufficient_motion_frames:{active_transitions}<{expected.min_motion_frames}",
                )
            elif not freeze_ok:
                replan = ReplanRecommendation(
                    action="reobserve",
                    reason=f"freeze_run_exceeded:{longest_freeze_run}>{expected.max_freeze_run}",
                )
            elif not flicker_ok:
                replan = ReplanRecommendation(
                    action="reobserve",
                    reason=f"flicker_ratio_exceeded:{flicker_ratio:.4f}>{expected.max_flicker_ratio:.4f}",
                )
            elif not monotonic_ok:
                replan = ReplanRecommendation(
                    action="rollback" if expected.rollback_id else "reobserve",
                    rollback_id=expected.rollback_id,
                    reason=f"monotonic_regression_count:{monotonic_regressions}",
                )
            else:
                replan = ReplanRecommendation(
                    action="reobserve",
                    reason=f"missing_expected_markers:{','.join(missing_expected)}",
                )

        if self._should_escalate(confidence):
            assert self._hosted_boundary is not None
            return self._hosted_boundary.evaluate_ambiguous(
                prefix[-1],
                expected,
                capture_provenance=capture_provenance,
                sensitive_rois=sensitive_rois,
                local_confidence=confidence,
                causal_prefix_hash=prefix_hash,
                frame_scores=frame_scores,
                t0=t0,
            )

        return _make_verdict(
            status=status,
            passed=passed,
            modality="video",
            confidence=confidence,
            execution_kind="local_zero_cost",
            replan=replan,
            metrics={
                "prefix_length": len(prefix),
                "step_index": step_index,
                "active_transitions": active_transitions,
                "longest_freeze_run": longest_freeze_run,
                "flicker_ratio": round(flicker_ratio, 6),
                "reversals": reversals,
                "monotonic_ok": monotonic_ok,
                "monotonic_regressions": monotonic_regressions,
                "step_deltas": [round(d, 6) for d in step_deltas],
                "missing_expected_markers": missing_expected,
                "canonical_provenance": _check_canonical_provenance(capture_provenance),
                "proxy_claims_ignored": bool(proxy_keys),
                "ignored_proxy_keys": proxy_keys,
                "canon_law_1_ok": True,
            },
            frame_scores=frame_scores,
            causal_prefix_hash=prefix_hash,
            t0=t0,
        )

    def evaluate_audio(
        self,
        audio_path: str | Path,
        expected: ExpectedVisualDelta,
        *,
        capture_provenance: str = "repo_static_asset",
        metadata: Mapping[str, Any] | None = None,
        hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None = None,
        require_hardware_trace: bool = False,
    ) -> ModalityTrueUXVerdict:
        """Delegate audio evaluation to :func:`evaluate_audio_qa`."""
        proxy_keys = _detect_proxy_metadata_keys(metadata)
        t0 = time.perf_counter()
        path_obj = Path(audio_path)
        asset_ref = scrub_local_path(str(path_obj))
        audio_bytes: bytes | None = None
        try:
            if path_obj.is_file():
                audio_bytes = path_obj.read_bytes()
        except OSError:
            audio_bytes = None
        prefix_hash = _hash_audio_prefix(audio_bytes, asset_ref, expected)

        trace_ok, trace_reason = validate_canon_law_1_trace(
            hardware_trace,
            require_hardware_trace=require_hardware_trace,
        )
        if not trace_ok:
            is_violation = bool(trace_reason and trace_reason.startswith("canon_law_1_violation"))
            return _make_verdict(
                status="mismatch" if is_violation else "needs_reobserve",
                passed=False,
                modality="audio",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="escalate_authority" if is_violation else "reobserve",
                    reason=trace_reason or "canon_law_1_violation",
                ),
                metrics={
                    "canon_law_1_ok": False,
                    "canon_law_1_reason": trace_reason,
                    "proxy_claims_ignored": bool(proxy_keys),
                    "ignored_proxy_keys": proxy_keys,
                    "asset_ref": asset_ref,
                    "capture_provenance": capture_provenance,
                },
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        try:
            audio_res = evaluate_audio_qa(
                path_obj,
                min_duration_s=max(0.0, expected.expected_audio_min_duration_s),
                # fractalpus-native podcast verify validates minute-scale podcasts and
                # rejects short UI clips with blood_duration_verification_failed.
                prefer_native=expected.expected_audio_min_duration_s >= 60.0,
            )
        except ValueError as exc:
            return _make_verdict(
                status="blocked_privacy",
                passed=False,
                modality="audio",
                confidence=0.0,
                execution_kind="local_zero_cost",
                replan=ReplanRecommendation(
                    action="escalate_authority",
                    reason=f"audio_privacy_rail:{scrub_local_path(str(exc))}",
                ),
                metrics={"asset_ref": asset_ref, "capture_provenance": capture_provenance},
                frame_scores=[0.0],
                causal_prefix_hash=prefix_hash,
                t0=t0,
            )

        duration_s = float(audio_res.duration_s or 0.0)
        passed = (
            audio_res.status == "PASS"
            and duration_s >= expected.expected_audio_min_duration_s
        )
        status: VerdictStatus = "verified" if passed else "mismatch"
        confidence = 0.92 if passed else 0.15
        replan = (
            ReplanRecommendation(action="none")
            if passed
            else ReplanRecommendation(
                action="reobserve",
                reason=scrub_local_path(
                    ",".join(audio_res.issues) if audio_res.issues else f"audio_status:{audio_res.status}"
                ),
            )
        )
        return _make_verdict(
            status=status,
            passed=passed,
            modality="audio",
            confidence=confidence,
            execution_kind="local_zero_cost",
            replan=replan,
            metrics={
                "audio_status": audio_res.status,
                "duration_s": duration_s,
                "peak_dbfs": audio_res.peak_dbfs,
                "integrated_lufs": audio_res.integrated_lufs,
                "clipped_sample_ratio": audio_res.clipped_sample_ratio,
                "backend": audio_res.backend,
                "issues": list(audio_res.issues),
                "asset_ref": asset_ref,
                "capture_provenance": capture_provenance,
                "proxy_claims_ignored": bool(proxy_keys),
                "ignored_proxy_keys": proxy_keys,
                "canon_law_1_ok": True,
            },
            frame_scores=[1.0 if passed else 0.0],
            causal_prefix_hash=prefix_hash,
            t0=t0,
        )

    def evaluate(
        self,
        expected: ExpectedVisualDelta,
        *,
        before_png: bytes | None = None,
        after_png: bytes | None = None,
        frames_png: Sequence[bytes] | None = None,
        audio_path: str | Path | None = None,
        step_index: int | None = None,
        capture_provenance: str = "repo_static_asset",
        sensitive_rois: Sequence[tuple[int, int, int, int]] = (),
        text_snapshot: str = "",
        metadata: Mapping[str, Any] | None = None,
        hardware_trace: HardwareTraceReceipt | Mapping[str, Any] | None = None,
        require_hardware_trace: bool = False,
    ) -> ModalityTrueUXVerdict:
        """Dispatch post-action UX judging by ``expected.modality``."""
        if expected.modality == "still":
            if before_png is None or after_png is None:
                raise ValueError("before_png and after_png are required for modality='still'")
            return self.evaluate_still(
                before_png,
                after_png,
                expected,
                capture_provenance=capture_provenance,
                sensitive_rois=sensitive_rois,
                text_snapshot=text_snapshot,
                metadata=metadata,
                hardware_trace=hardware_trace,
                require_hardware_trace=require_hardware_trace,
            )
        if expected.modality == "video":
            if frames_png is None:
                raise ValueError("frames_png is required for modality='video'")
            return self.evaluate_video(
                frames_png,
                expected,
                step_index=step_index,
                capture_provenance=capture_provenance,
                sensitive_rois=sensitive_rois,
                text_snapshot=text_snapshot,
                metadata=metadata,
                hardware_trace=hardware_trace,
                require_hardware_trace=require_hardware_trace,
            )
        if expected.modality == "audio":
            if audio_path is None:
                raise ValueError("audio_path is required for modality='audio'")
            return self.evaluate_audio(
                audio_path,
                expected,
                capture_provenance=capture_provenance,
                metadata=metadata,
                hardware_trace=hardware_trace,
                require_hardware_trace=require_hardware_trace,
            )
        raise ValueError(f"unsupported modality: {expected.modality!r}")

    def evaluate_multitake_loop(
        self,
        takes: Iterable[DirectorTakeInput | Mapping[str, Any]],
        *,
        expected: ExpectedVisualDelta | None = None,
        target_quality: float = 0.85,
        min_improvement_delta: float = 0.01,
        plateau_patience: int = 2,
        require_visual: bool = True,
        require_audio: bool = False,
        visual_weight: float = 0.6,
        audio_weight: float = 0.4,
        min_entropy_bits: float = 0.05,
        reject_clipping: bool = True,
        enforce_privacy_rail: bool = True,
        repo_root: str | Path | None = None,
        stop_signal: Callable[[], bool] | None = None,
    ) -> MultiTakeDirectorCriticResult:
        """Run the live visual & auditory multi-take director-critic loop with this UX judge."""
        return run_multitake_director_critic_loop(
            takes,
            target_quality=target_quality,
            min_improvement_delta=min_improvement_delta,
            plateau_patience=plateau_patience,
            require_visual=require_visual,
            require_audio=require_audio,
            visual_weight=visual_weight,
            audio_weight=audio_weight,
            min_entropy_bits=min_entropy_bits,
            reject_clipping=reject_clipping,
            enforce_privacy_rail=enforce_privacy_rail,
            repo_root=repo_root,
            ux_judge=self,
            expected_delta=expected,
            stop_signal=stop_signal,
        )

    def evaluate_four_gear(
        self,
        before_png: bytes,
        after_png: bytes,
        *,
        action_id: str,
        capture_provenance: str,
        **kwargs: Any,
    ) -> Any:
        """Lazily delegate to ``four_gear_ux_verifier.verify_ux_four_gear``."""
        from fractalpus.multimodal_qa.four_gear_ux_verifier import verify_ux_four_gear

        return verify_ux_four_gear(
            before_png,
            after_png,
            action_id=action_id,
            capture_provenance=capture_provenance,
            **kwargs,
        )


__all__ = [
    "HOSTED_VISION_ALLOWED_PROVENANCES",
    "MODEL_SLUG_JEV_1_16_0",
    "DeltaCritique",
    "DirectorTakeInput",
    "DirectorTakeRecord",
    "ExpectedVisualDelta",
    "HardwareTraceReceipt",
    "HostedJevVisionBoundary",
    "ModalityTrueUXJudge",
    "ModalityTrueUXVerdict",
    "MultiTakeDirectorCriticResult",
    "ReplanRecommendation",
    "decode_png_rgb",
    "encode_png_rgb",
    "redact_png_regions_black",
    "run_multitake_director_critic_loop",
    "validate_canon_law_1_trace",
    "verify_verdict_receipt",
]
