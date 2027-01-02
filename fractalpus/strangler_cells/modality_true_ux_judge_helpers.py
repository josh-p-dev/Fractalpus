"""Cohesive pure helper cells extracted from ``modality_true_ux_judge.py``.

Strangler-Fig cellular extraction (#9361).
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.multimodal_qa.modality_true_ux_judge``
  at module load time.
- Pure-stdlib 8-bit RGB/RGBA PNG decode, RGB encode, and verified ``#000000``
  ROI redaction helpers (zero Pillow/PIL/numpy).
- Uses ``datetime.timezone.utc`` if timestamps are ever added (zero ``UTC`` alias).
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import hashlib
import json
import math
import struct
import time
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from fractalpus.ghost_hands.safety_walls import verify_redacted_regions_black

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

__all__ = [
    "HOSTED_VISION_ALLOWED_PROVENANCES",
    "_CANON_LAW_1_HARDWARE_INPUT_KINDS",
    "_CANON_LAW_1_HOLLOW_BYPASS_TOKENS",
    "_FLICKER_EPS",
    "_MAX_DIFF_PIXELS",
    "_MAX_PNG_UNCOMPRESSED_BYTES",
    "_MIN_MOTION_DELTA_DEFAULT",
    "_PIXEL_DIFF_THRESHOLD",
    "_PNG_SIGNATURE",
    "_PROXY_METADATA_KEYS",
    "_VALID_REPLAN_ACTIONS",
    "_VALID_VERDICT_STATUSES",
    "ExecutionKind",
    "ExpectedVisualDelta",
    "HardwareTraceReceipt",
    "Modality",
    "ModalityTrueUXVerdict",
    "ReplanAction",
    "ReplanRecommendation",
    "VerdictStatus",
    "_check_canonical_provenance",
    "_check_text_markers",
    "_clamp01",
    "_clamp_roi_norm_milli",
    "_compute_receipt_hash",
    "_compute_step_stride",
    "_detect_proxy_metadata_keys",
    "_diff_regions",
    "_hash_audio_prefix",
    "_hash_still_prefix",
    "_hash_video_prefix",
    "_make_verdict",
    "_norm_milli_to_px_xywh",
    "_paeth_predictor",
    "_png_chunk",
    "_roi_to_px_bounds",
    "_unfilter_scanlines",
    "decode_png_rgb",
    "encode_png_rgb",
    "redact_png_regions_black",
    "validate_canon_law_1_trace",
    "verify_verdict_receipt",
]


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
        from fractalpus.multimodal_qa.types import scrub_value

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
        from fractalpus.multimodal_qa.types import scrub_value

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
    from fractalpus.multimodal_qa.types import validate_capture_provenance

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
