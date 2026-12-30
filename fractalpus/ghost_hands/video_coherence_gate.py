"""Deterministic $0 frame-by-frame visual continuity analysis gate.

Analyzes GUI, browser, or 3D viewport screen recordings (frame-sequence
directories or video files) for:
  1. Black / blank frame detection (luminance mean & variance).
  2. Frozen-frame / stall detection (MAD / L1 delta + 8x8 dHash Hamming distance).
  3. Motion-energy & continuity scoring plus isolated tear-spike detection.
  4. Optional Cursor-HUD trajectory smoothness and visual-delta correlation.

Canon Law 1: strictly read-only analysis; zero external render/bypass hooks.
Hard Privacy Rail: receipts never embed raw pixels or local filesystem paths.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "fractalpus.video_coherence_receipt.v1"

FRAME_EXTENSIONS: frozenset[str] = frozenset({".png", ".ppm", ".raw", ".rgb"})
VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mkv", ".webm", ".mov", ".avi"})

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_RAW_DIM_RE = re.compile(r"(\d+)x(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class VideoCoherenceConfig:
    """Thresholds governing the video coherence gate."""

    min_frame_count: int = 2
    black_luminance_threshold: float = 12.0
    blank_variance_threshold: float = 1.0
    max_black_frame_ratio: float = 0.25
    max_black_run: int = 3
    frozen_mad_threshold: float = 0.5
    frozen_dhash_threshold: int = 1
    max_frozen_frame_ratio: float = 0.60
    max_frozen_run: int = 5
    tear_spike_min_delta: float = 25.0
    tear_spike_bridge_max_delta: float = 45.0
    tear_spike_ratio: float = 2.5
    max_tear_spikes: int = 0
    min_motion_continuity_score: float = 0.50
    max_cursor_step_px: float = 250.0
    max_cursor_teleports: int = 0
    ffmpeg_timeout_seconds: float = 120.0


@dataclass(frozen=True)
class FrameMetric:
    """Per-frame visual continuity metrics (never contains raw pixel data)."""

    frame_index: int
    filename: str
    width: int
    height: int
    mean_luminance: float
    luminance_variance: float
    is_black: bool
    dhash: str
    mad_from_prev: float | None
    dhash_distance_from_prev: int | None
    is_frozen: bool
    is_tear_spike: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_index": self.frame_index,
            "filename": self.filename,
            "width": self.width,
            "height": self.height,
            "mean_luminance": round(self.mean_luminance, 4),
            "luminance_variance": round(self.luminance_variance, 4),
            "is_black": self.is_black,
            "dhash": self.dhash,
            "mad_from_prev": (
                None if self.mad_from_prev is None else round(self.mad_from_prev, 4)
            ),
            "dhash_distance_from_prev": self.dhash_distance_from_prev,
            "is_frozen": self.is_frozen,
            "is_tear_spike": self.is_tear_spike,
        }


@dataclass(frozen=True)
class CursorHudReport:
    """Cursor-HUD trajectory verification summary."""

    points_checked: int
    max_step_px: float
    teleport_anomalies: list[dict[str, Any]] = field(default_factory=list)
    cursor_visual_correlation: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "points_checked": self.points_checked,
            "max_step_px": round(self.max_step_px, 4),
            "teleport_anomalies": list(self.teleport_anomalies),
            "cursor_visual_correlation": round(self.cursor_visual_correlation, 4),
        }


@dataclass(frozen=True)
class VideoCoherenceReceipt:
    """Structured receipt emitted by `analyze_video_coherence`."""

    schema_version: str
    source_name: str
    source_kind: str
    frame_count: int
    passed: bool
    verdict: str
    failure_reasons: list[str]
    black_frame_ratio: float
    longest_black_run: int
    blank_frame_indices: list[int]
    frozen_frame_ratio: float
    longest_frozen_run: int
    frozen_frame_indices: list[int]
    mean_motion_energy: float
    max_motion_energy: float
    motion_continuity_score: float
    tear_spike_indices: list[int]
    cursor_hud: CursorHudReport | None
    frames: list[FrameMetric] = field(default_factory=list)

    def to_dict(self, include_frames: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "source_name": self.source_name,
            "source_kind": self.source_kind,
            "frame_count": self.frame_count,
            "passed": self.passed,
            "verdict": self.verdict,
            "failure_reasons": list(self.failure_reasons),
            "black_frame_ratio": round(self.black_frame_ratio, 4),
            "longest_black_run": self.longest_black_run,
            "blank_frame_indices": list(self.blank_frame_indices),
            "frozen_frame_ratio": round(self.frozen_frame_ratio, 4),
            "longest_frozen_run": self.longest_frozen_run,
            "frozen_frame_indices": list(self.frozen_frame_indices),
            "mean_motion_energy": round(self.mean_motion_energy, 4),
            "max_motion_energy": round(self.max_motion_energy, 4),
            "motion_continuity_score": round(self.motion_continuity_score, 4),
            "tear_spike_indices": list(self.tear_spike_indices),
            "cursor_hud": None if self.cursor_hud is None else self.cursor_hud.to_dict(),
        }
        if include_frames:
            payload["frames"] = [frame.to_dict() for frame in self.frames]
        return payload


def sanitize_source_path(path: Path | str) -> str:
    """Return only the sanitized basename (never leak usernames, home dirs, or drives)."""
    raw = str(path).strip().rstrip("/\\")
    if not raw:
        return "unknown"
    parts = re.split(r"[/\\]+", raw)
    basename = parts[-1] if parts else raw
    if not basename or basename in {".", ".."} or basename.endswith(":"):
        return "unknown"
    return basename


# ---------------------------------------------------------------------------
# Pure-Python stdlib image decoders (PPM P6/P3, PNG 8-bit filters 0-4, RAW)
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


def _decode_png_stdlib(data: bytes) -> tuple[int, int, bytes]:
    """Decode an 8-bit PNG (Grayscale, RGB, Grayscale+Alpha, RGBA; filters 0-4)."""
    if len(data) < 8 or data[:8] != _PNG_SIGNATURE:
        raise ValueError("Invalid PNG signature")

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    interlace = 0
    ihdr_seen = False
    idat_chunks: list[bytes] = []

    while pos + 8 <= len(data):
        length, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        if pos + length + 4 > len(data):
            raise ValueError("Truncated PNG chunk")
        chunk_data = data[pos : pos + length]
        pos += length + 4  # skip CRC

        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError("Invalid IHDR chunk length")
            width, height, bit_depth, color_type, compression, filter_method, interlace = (
                struct.unpack(">IIBBBBB", chunk_data)
            )
            if compression != 0 or filter_method != 0:
                raise ValueError("Unsupported PNG compression or filter method")
            ihdr_seen = True
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if not ihdr_seen or width <= 0 or height <= 0:
        raise ValueError("Missing or invalid PNG IHDR")
    if bit_depth != 8:
        raise ValueError(f"Unsupported PNG bit depth: {bit_depth}")
    if interlace != 0:
        raise ValueError("Interlaced PNG is not supported by stdlib decoder")

    channels_by_type = {0: 1, 2: 3, 4: 2, 6: 4}
    if color_type not in channels_by_type:
        raise ValueError(f"Unsupported PNG color type: {color_type}")
    bpp = channels_by_type[color_type]

    raw = zlib.decompress(b"".join(idat_chunks))
    stride = width * bpp
    expected_len = height * (stride + 1)
    if len(raw) < expected_len:
        raise ValueError("Decompressed PNG data is shorter than expected")

    prev_row = bytearray(stride)
    rgb_out = bytearray(width * height * 3)
    out_offset = 0
    in_offset = 0

    for _ in range(height):
        filter_type = raw[in_offset]
        in_offset += 1
        scanline = raw[in_offset : in_offset + stride]
        in_offset += stride
        recon = bytearray(stride)

        if filter_type == 0:
            recon[:] = scanline
        elif filter_type == 1:
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                recon[i] = (scanline[i] + left) & 0xFF
        elif filter_type == 2:
            for i in range(stride):
                recon[i] = (scanline[i] + prev_row[i]) & 0xFF
        elif filter_type == 3:
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                recon[i] = (scanline[i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                recon[i] = (scanline[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {filter_type}")

        if color_type == 2:
            rgb_out[out_offset : out_offset + stride] = recon
            out_offset += stride
        elif color_type == 6:
            for x in range(0, stride, 4):
                rgb_out[out_offset] = recon[x]
                rgb_out[out_offset + 1] = recon[x + 1]
                rgb_out[out_offset + 2] = recon[x + 2]
                out_offset += 3
        elif color_type == 0:
            for x in range(stride):
                v = recon[x]
                rgb_out[out_offset] = v
                rgb_out[out_offset + 1] = v
                rgb_out[out_offset + 2] = v
                out_offset += 3
        elif color_type == 4:
            for x in range(0, stride, 2):
                v = recon[x]
                rgb_out[out_offset] = v
                rgb_out[out_offset + 1] = v
                rgb_out[out_offset + 2] = v
                out_offset += 3

        prev_row = recon

    return width, height, bytes(rgb_out)


def _decode_ppm_stdlib(data: bytes) -> tuple[int, int, bytes]:
    """Decode a PPM image in P6 (binary) or P3 (ASCII) format."""
    n = len(data)
    idx = 0

    def _next_token() -> bytes:
        nonlocal idx
        while idx < n:
            b = data[idx]
            if b in (9, 10, 13, 32):
                idx += 1
            elif b == 35:  # '#' comment
                while idx < n and data[idx] not in (10, 13):
                    idx += 1
            else:
                break
        if idx >= n:
            raise ValueError("Unexpected EOF while parsing PPM header")
        start = idx
        while idx < n and data[idx] not in (9, 10, 13, 32, 35):
            idx += 1
        return data[start:idx]

    magic = _next_token()
    if magic not in (b"P6", b"P3"):
        raise ValueError(f"Unsupported PPM magic: {magic!r}")

    width = int(_next_token())
    height = int(_next_token())
    maxval = int(_next_token())
    if width <= 0 or height <= 0 or maxval <= 0:
        raise ValueError("Invalid PPM dimensions or maxval")

    expected_samples = width * height * 3
    if magic == b"P6":
        if idx < n and data[idx] in (9, 10, 13, 32):
            idx += 1
        if maxval > 255:
            raise ValueError("16-bit P6 PPM is not supported")
        pixel_bytes = data[idx : idx + expected_samples]
        if len(pixel_bytes) < expected_samples:
            raise ValueError("Truncated P6 PPM pixel payload")
        if maxval == 255:
            return width, height, pixel_bytes
        scaled = bytes((b * 255) // maxval for b in pixel_bytes)
        return width, height, scaled

    # P3 ASCII
    values = bytearray(expected_samples)
    for i in range(expected_samples):
        val = int(_next_token())
        if maxval != 255:
            val = (val * 255) // maxval
        values[i] = max(0, min(255, val))
    return width, height, bytes(values)


def _decode_raw_rgb(path: Path, data: bytes) -> tuple[int, int, bytes]:
    """Decode raw 8-bit RGB bytes, inferring dimensions from filename or size."""
    if not data or len(data) % 3 != 0:
        raise ValueError("Raw RGB buffer length must be a non-zero multiple of 3")

    match = _RAW_DIM_RE.search(path.stem)
    if match:
        w, h = int(match.group(1)), int(match.group(2))
        if w > 0 and h > 0 and w * h * 3 == len(data):
            return w, h, data

    n_pixels = len(data) // 3
    side = math.isqrt(n_pixels)
    if side * side == n_pixels:
        return side, side, data
    return n_pixels, 1, data


def load_frame_rgb(path: Path) -> tuple[int, int, bytes]:
    """Load a frame as `(width, height, rgb_bytes)`.

    Uses Pillow (`PIL.Image`) when installed for PNG/PPM, with a deterministic
    pure-Python stdlib fallback for PNG, PPM (P6/P3), and raw RGB buffers.
    """
    frame_path = Path(path)
    ext = frame_path.suffix.lower()
    if ext in {".raw", ".rgb"}:
        return _decode_raw_rgb(frame_path, frame_path.read_bytes())

    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        Image = None

    if Image is not None and ext in {".png", ".ppm"}:
        try:
            with Image.open(frame_path) as img:
                rgb_img = img.convert("RGB")
                width, height = rgb_img.size
                return width, height, rgb_img.tobytes()
        except (OSError, ValueError):
            Image = None

    data = frame_path.read_bytes()
    if ext == ".png" or data[:8] == _PNG_SIGNATURE:
        return _decode_png_stdlib(data)
    if ext == ".ppm" or data[:2] in (b"P6", b"P3"):
        return _decode_ppm_stdlib(data)

    raise ValueError(f"Unsupported frame format: {ext or 'unknown'}")


# ---------------------------------------------------------------------------
# Visual metrics: luminance, 8x8 dHash, MAD / L1 delta
# ---------------------------------------------------------------------------


def _compute_luminance_stats(rgb: bytes) -> tuple[float, float]:
    """Compute `(mean_luminance, luminance_variance)` in 0..255 scale."""
    n_pixels = len(rgb) // 3
    if n_pixels == 0:
        return 0.0, 0.0

    total = 0.0
    total_sq = 0.0
    for i in range(0, n_pixels * 3, 3):
        luma = 0.299 * rgb[i] + 0.587 * rgb[i + 1] + 0.114 * rgb[i + 2]
        total += luma
        total_sq += luma * luma

    mean = total / n_pixels
    variance = max(0.0, (total_sq / n_pixels) - (mean * mean))
    return mean, variance


def _compute_dhash_64(width: int, height: int, rgb: bytes) -> str:
    """Compute an 8x8 difference hash (64-bit) as a 16-char lowercase hex string."""
    cols = 9
    rows = 8
    grid: list[list[float]] = []

    for gy in range(rows):
        y0 = (gy * height) // rows
        y1 = max(y0 + 1, ((gy + 1) * height) // rows)
        row_vals: list[float] = []
        for gx in range(cols):
            x0 = (gx * width) // cols
            x1 = max(x0 + 1, ((gx + 1) * width) // cols)
            acc = 0.0
            count = 0
            for y in range(y0, min(y1, height)):
                row_base = y * width * 3
                for x in range(x0, min(x1, width)):
                    idx = row_base + x * 3
                    acc += 0.299 * rgb[idx] + 0.587 * rgb[idx + 1] + 0.114 * rgb[idx + 2]
                    count += 1
            row_vals.append(acc / count if count else 0.0)
        grid.append(row_vals)

    bits = 0
    for gy in range(rows):
        row = grid[gy]
        for gx in range(8):
            bits = (bits << 1) | (1 if row[gx] > row[gx + 1] else 0)
    return f"{bits:016x}"


def _dhash_hamming(h1: str, h2: str) -> int:
    return (int(h1, 16) ^ int(h2, 16)).bit_count()


def _downsample_rgb(
    width: int, height: int, rgb: bytes, target_w: int, target_h: int
) -> bytes:
    """Nearest-neighbor downsample RGB buffer for mismatched frame sizes."""
    out = bytearray(target_w * target_h * 3)
    pos = 0
    for ty in range(target_h):
        sy = min(height - 1, (ty * height) // target_h)
        row_base = sy * width * 3
        for tx in range(target_w):
            sx = min(width - 1, (tx * width) // target_w)
            idx = row_base + sx * 3
            out[pos] = rgb[idx]
            out[pos + 1] = rgb[idx + 1]
            out[pos + 2] = rgb[idx + 2]
            pos += 3
    return bytes(out)


def _compute_mad_rgb(
    frame_a: tuple[int, int, bytes],
    frame_b: tuple[int, int, bytes],
) -> float:
    """Compute Mean Absolute Difference (MAD / L1) across RGB channels (0..255)."""
    wa, ha, buf_a = frame_a
    wb, hb, buf_b = frame_b
    if wa != wb or ha != hb:
        grid_w = min(32, max(1, min(wa, wb)))
        grid_h = min(32, max(1, min(ha, hb)))
        buf_a = _downsample_rgb(wa, ha, buf_a, grid_w, grid_h)
        buf_b = _downsample_rgb(wb, hb, buf_b, grid_w, grid_h)

    n = len(buf_a)
    if n == 0:
        return 0.0
    total_diff = sum(abs(a - b) for a, b in zip(buf_a, buf_b))
    return total_diff / n


def _longest_consecutive_run(indices: Sequence[int]) -> int:
    if not indices:
        return 0
    longest = 1
    current = 1
    for prev, curr in itertools.pairwise(indices):
        if curr == prev + 1:
            current += 1
            longest = max(longest, current)
        else:
            current = 1
    return longest


# ---------------------------------------------------------------------------
# Cursor-HUD trajectory verification
# ---------------------------------------------------------------------------


def _pearson_correlation(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = min(len(xs), len(ys))
    if n < 2:
        return 0.0
    mean_x = sum(xs[:n]) / n
    mean_y = sum(ys[:n]) / n
    num = 0.0
    den_x = 0.0
    den_y = 0.0
    for x, y in zip(xs[:n], ys[:n]):
        dx = x - mean_x
        dy = y - mean_y
        num += dx * dy
        den_x += dx * dx
        den_y += dy * dy
    if den_x <= 0.0 or den_y <= 0.0:
        return 0.0
    corr = num / math.sqrt(den_x * den_y)
    return max(-1.0, min(1.0, corr))


def _load_cursor_hud_points(
    cursor_hud_path: Path | str | None,
    cursor_hud_points: Sequence[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    if cursor_hud_points is not None:
        return [dict(pt) for pt in cursor_hud_points], None
    if cursor_hud_path is None:
        return None, None

    try:
        raw = json.loads(Path(cursor_hud_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None, "cursor_hud_load_failed"

    if isinstance(raw, list):
        return [dict(pt) for pt in raw if isinstance(pt, Mapping)], None
    if isinstance(raw, Mapping):
        for key in ("points", "cursor_hud_points", "trajectory"):
            val = raw.get(key)
            if isinstance(val, list):
                return [dict(pt) for pt in val if isinstance(pt, Mapping)], None
    return None, "cursor_hud_load_failed"


def _analyze_cursor_hud(
    points: Sequence[Mapping[str, Any]],
    mad_by_frame: Mapping[int, float],
    config: VideoCoherenceConfig,
) -> CursorHudReport:
    parsed: list[tuple[int, float, float, float]] = []
    for pt in points:
        try:
            fi = int(pt["frame_index"])
            x = float(pt["x"])
            y = float(pt["y"])
            ts = float(pt.get("timestamp_ms", fi * 33.333))
        except (KeyError, TypeError, ValueError):
            continue
        parsed.append((fi, x, y, ts))

    parsed.sort(key=lambda item: (item[0], item[3]))
    if len(parsed) < 2:
        return CursorHudReport(
            points_checked=len(parsed),
            max_step_px=0.0,
            teleport_anomalies=[],
            cursor_visual_correlation=0.0,
        )

    max_step_px = 0.0
    anomalies: list[dict[str, Any]] = []
    cursor_steps: list[float] = []
    visual_deltas: list[float] = []

    for prev, curr in itertools.pairwise(parsed):
        f0, x0, y0, t0 = prev
        f1, x1, y1, t1 = curr
        step_px = math.hypot(x1 - x0, y1 - y0)
        max_step_px = max(max_step_px, step_px)

        frame_gap = max(1, abs(f1 - f0))
        allowed_step = config.max_cursor_step_px * frame_gap
        if step_px > allowed_step:
            anomalies.append(
                {
                    "from_frame": f0,
                    "to_frame": f1,
                    "step_px": round(step_px, 4),
                    "allowed_step_px": round(allowed_step, 4),
                    "dt_ms": round(t1 - t0, 4),
                }
            )

        if f1 in mad_by_frame:
            cursor_steps.append(step_px)
            visual_deltas.append(mad_by_frame[f1])

    correlation = _pearson_correlation(cursor_steps, visual_deltas)
    return CursorHudReport(
        points_checked=len(parsed),
        max_step_px=max_step_px,
        teleport_anomalies=anomalies,
        cursor_visual_correlation=correlation,
    )


# ---------------------------------------------------------------------------
# Main analysis entry point
# ---------------------------------------------------------------------------


def _fail_receipt(
    source_name: str,
    source_kind: str,
    reasons: list[str],
    cursor_hud: CursorHudReport | None = None,
) -> VideoCoherenceReceipt:
    return VideoCoherenceReceipt(
        schema_version=SCHEMA_VERSION,
        source_name=source_name,
        source_kind=source_kind,
        frame_count=0,
        passed=False,
        verdict="FAIL",
        failure_reasons=reasons,
        black_frame_ratio=0.0,
        longest_black_run=0,
        blank_frame_indices=[],
        frozen_frame_ratio=0.0,
        longest_frozen_run=0,
        frozen_frame_indices=[],
        mean_motion_energy=0.0,
        max_motion_energy=0.0,
        motion_continuity_score=0.0,
        tear_spike_indices=[],
        cursor_hud=cursor_hud,
        frames=[],
    )


def _list_frame_files(directory: Path) -> list[Path]:
    return sorted(
        (
            p
            for p in directory.iterdir()
            if p.is_file() and p.suffix.lower() in FRAME_EXTENSIONS
        ),
        key=lambda p: p.name,
    )


def _analyze_frame_paths(
    frame_paths: Sequence[Path],
    source_name: str,
    source_kind: str,
    cursor_points: Sequence[Mapping[str, Any]] | None,
    cursor_error: str | None,
    config: VideoCoherenceConfig,
) -> VideoCoherenceReceipt:
    if not frame_paths:
        reasons = ["no_frames_found"]
        if cursor_error:
            reasons.append(cursor_error)
        return _fail_receipt(source_name, source_kind, reasons)

    loaded_frames: list[tuple[str, int, int, bytes]] = []
    for fp in frame_paths:
        try:
            w, h, rgb = load_frame_rgb(fp)
        except (OSError, ValueError, struct.error, zlib.error):
            reasons = ["frame_decode_failed"]
            if cursor_error:
                reasons.append(cursor_error)
            return _fail_receipt(source_name, source_kind, reasons)
        loaded_frames.append((fp.name, w, h, rgb))

    frame_count = len(loaded_frames)
    luminances: list[tuple[float, float]] = []
    dhashes: list[str] = []
    mads: list[float | None] = [None] * frame_count
    dhash_dists: list[int | None] = [None] * frame_count

    for i, (_, w, h, rgb) in enumerate(loaded_frames):
        luminances.append(_compute_luminance_stats(rgb))
        dhashes.append(_compute_dhash_64(w, h, rgb))
        if i > 0:
            _, pw, ph, prgb = loaded_frames[i - 1]
            mads[i] = _compute_mad_rgb((pw, ph, prgb), (w, h, rgb))
            dhash_dists[i] = _dhash_hamming(dhashes[i - 1], dhashes[i])

    # Isolated single-frame tear-spike detection
    tear_spike_set: set[int] = set()
    for i in range(1, frame_count - 1):
        d_prev = mads[i]
        d_next = mads[i + 1]
        if d_prev is None or d_next is None:
            continue
        if d_prev >= config.tear_spike_min_delta and d_next >= config.tear_spike_min_delta:
            _, w0, h0, rgb0 = loaded_frames[i - 1]
            _, w2, h2, rgb2 = loaded_frames[i + 1]
            d_bridge = _compute_mad_rgb((w0, h0, rgb0), (w2, h2, rgb2))
            if (
                d_bridge <= config.tear_spike_bridge_max_delta
                and min(d_prev, d_next) >= config.tear_spike_ratio * max(d_bridge, 1.0)
            ):
                tear_spike_set.add(i)

    frame_metrics: list[FrameMetric] = []
    blank_frame_indices: list[int] = []
    frozen_frame_indices: list[int] = []
    mad_by_frame: dict[int, float] = {}

    for i, (fname, w, h, _) in enumerate(loaded_frames):
        mean_luma, var_luma = luminances[i]
        is_black = (
            mean_luma <= config.black_luminance_threshold
            or var_luma <= config.blank_variance_threshold
        )
        if is_black:
            blank_frame_indices.append(i)

        mad_val = mads[i]
        dhash_dist = dhash_dists[i]
        if mad_val is not None:
            mad_by_frame[i] = mad_val

        is_frozen = (
            i > 0
            and mad_val is not None
            and dhash_dist is not None
            and mad_val <= config.frozen_mad_threshold
            and dhash_dist <= config.frozen_dhash_threshold
        )
        if is_frozen:
            frozen_frame_indices.append(i)

        frame_metrics.append(
            FrameMetric(
                frame_index=i,
                filename=fname,
                width=w,
                height=h,
                mean_luminance=mean_luma,
                luminance_variance=var_luma,
                is_black=is_black,
                dhash=dhashes[i],
                mad_from_prev=mad_val,
                dhash_distance_from_prev=dhash_dist,
                is_frozen=is_frozen,
                is_tear_spike=i in tear_spike_set,
            )
        )

    tear_spike_indices = sorted(tear_spike_set)
    black_frame_ratio = len(blank_frame_indices) / frame_count
    longest_black_run = _longest_consecutive_run(blank_frame_indices)

    transitions = [m for m in mads if m is not None]
    if transitions:
        frozen_frame_ratio = len(frozen_frame_indices) / len(transitions)
        mean_motion_energy = sum(transitions) / len(transitions)
        max_motion_energy = max(transitions)
    else:
        frozen_frame_ratio = 0.0
        mean_motion_energy = 0.0
        max_motion_energy = 0.0
    longest_frozen_run = _longest_consecutive_run(frozen_frame_indices)

    # Motion continuity score in [0.0, 1.0]
    tear_ratio = len(tear_spike_indices) / frame_count
    jerk_penalty = 0.0
    if len(transitions) >= 2 and mean_motion_energy > 0.0:
        diffs = [abs(b - a) for a, b in itertools.pairwise(transitions)]
        mean_jerk = sum(diffs) / len(diffs)
        jerk_penalty = min(0.35, (mean_jerk / (mean_motion_energy + 10.0)) * 0.15)

    raw_continuity = (
        1.0
        - (0.50 * black_frame_ratio)
        - (0.40 * frozen_frame_ratio)
        - (0.60 * tear_ratio)
        - jerk_penalty
    )
    motion_continuity_score = max(0.0, min(1.0, raw_continuity))

    cursor_hud_report: CursorHudReport | None = None
    if cursor_points is not None:
        cursor_hud_report = _analyze_cursor_hud(cursor_points, mad_by_frame, config)

    failure_reasons: list[str] = []
    if frame_count < config.min_frame_count:
        failure_reasons.append("insufficient_frames")
    if black_frame_ratio > config.max_black_frame_ratio:
        failure_reasons.append("excessive_black_frames")
    if longest_black_run > config.max_black_run:
        failure_reasons.append("black_run_exceeded")
    if frozen_frame_ratio > config.max_frozen_frame_ratio:
        failure_reasons.append("excessive_frozen_frames")
    if longest_frozen_run > config.max_frozen_run:
        failure_reasons.append("frozen_run_exceeded")
    if len(tear_spike_indices) > config.max_tear_spikes:
        failure_reasons.append("tear_spike_detected")
    if motion_continuity_score < config.min_motion_continuity_score:
        failure_reasons.append("low_motion_continuity")
    if cursor_error:
        failure_reasons.append(cursor_error)
    if (
        cursor_hud_report is not None
        and len(cursor_hud_report.teleport_anomalies) > config.max_cursor_teleports
    ):
        failure_reasons.append("cursor_teleport_anomaly")

    passed = len(failure_reasons) == 0
    return VideoCoherenceReceipt(
        schema_version=SCHEMA_VERSION,
        source_name=source_name,
        source_kind=source_kind,
        frame_count=frame_count,
        passed=passed,
        verdict="PASS" if passed else "FAIL",
        failure_reasons=failure_reasons,
        black_frame_ratio=black_frame_ratio,
        longest_black_run=longest_black_run,
        blank_frame_indices=blank_frame_indices,
        frozen_frame_ratio=frozen_frame_ratio,
        longest_frozen_run=longest_frozen_run,
        frozen_frame_indices=frozen_frame_indices,
        mean_motion_energy=mean_motion_energy,
        max_motion_energy=max_motion_energy,
        motion_continuity_score=motion_continuity_score,
        tear_spike_indices=tear_spike_indices,
        cursor_hud=cursor_hud_report,
        frames=frame_metrics,
    )


def analyze_video_coherence(
    target: Path | str,
    *,
    cursor_hud_path: Path | str | None = None,
    cursor_hud_points: Sequence[dict[str, Any]] | None = None,
    config: VideoCoherenceConfig | None = None,
) -> VideoCoherenceReceipt:
    """Analyze a frame-sequence directory or video file for visual continuity."""
    cfg = config or VideoCoherenceConfig()
    target_path = Path(target)
    source_name = sanitize_source_path(target_path)

    cursor_points, cursor_error = _load_cursor_hud_points(
        cursor_hud_path, cursor_hud_points
    )

    if not target_path.exists():
        reasons = ["source_not_found"]
        if cursor_error:
            reasons.append(cursor_error)
        return _fail_receipt(source_name, "missing", reasons)

    if target_path.is_dir():
        frame_paths = _list_frame_files(target_path)
        return _analyze_frame_paths(
            frame_paths,
            source_name=source_name,
            source_kind="frame_directory",
            cursor_points=cursor_points,
            cursor_error=cursor_error,
            config=cfg,
        )

    ext = target_path.suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            reasons = ["ffmpeg_unavailable"]
            if cursor_error:
                reasons.append(cursor_error)
            return _fail_receipt(source_name, "video_file", reasons)

        with tempfile.TemporaryDirectory(prefix="video_coherence_") as tmp_dir:
            out_pattern = str(Path(tmp_dir) / "frame_%06d.png")
            try:
                proc = subprocess.run(
                    [ffmpeg_bin, "-v", "error", "-i", str(target_path), out_pattern],
                    capture_output=True,
                    check=False,
                    timeout=cfg.ffmpeg_timeout_seconds,
                )
            except (OSError, subprocess.SubprocessError):
                reasons = ["ffmpeg_extraction_failed"]
                if cursor_error:
                    reasons.append(cursor_error)
                return _fail_receipt(source_name, "video_file", reasons)

            if proc.returncode != 0:
                reasons = ["ffmpeg_extraction_failed"]
                if cursor_error:
                    reasons.append(cursor_error)
                return _fail_receipt(source_name, "video_file", reasons)

            extracted = _list_frame_files(Path(tmp_dir))
            if not extracted:
                reasons = ["ffmpeg_extraction_failed"]
                if cursor_error:
                    reasons.append(cursor_error)
                return _fail_receipt(source_name, "video_file", reasons)

            return _analyze_frame_paths(
                extracted,
                source_name=source_name,
                source_kind="video_file",
                cursor_points=cursor_points,
                cursor_error=cursor_error,
                config=cfg,
            )

    reasons = ["unsupported_source_format"]
    if cursor_error:
        reasons.append(cursor_error)
    return _fail_receipt(source_name, "unsupported", reasons)
