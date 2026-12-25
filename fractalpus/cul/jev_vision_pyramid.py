"""Jev Visual Pyramid — Hierarchical coarse-to-fine vision search & Tier-0 write-back.

Implements a budget-gated, fail-closed visual localization and defect-inspection
pipeline with zero hard third-party dependencies:

- Pure-stdlib PNG reader/cropper/writer (8-bit RGB & RGBA, all 5 PNG scanline filters)
  with an automatic Pillow (``PIL.Image``) fast-path when installed.
- Stage 0: Dirty-tile awareness (skip unchanged tiles at $0.00).
- Stage 1: Overlapping coarse tile sweep batched into a single ``noul`` request
  (or bounded chunks respecting ``MAX_BODY_BYTES`` and ``VisionSearchBudget``).
- Stage 2: Targeted high-res zoom with ``box`` localization + companion ``noul``
  abstention, full-frame projection, and deterministic IoU NMS.
- Stage 3: Automatic Tier-3 -> Tier-0 compounding write-back into ``ElementStore``.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import inspect
import io
import json
import math
import struct
import sys
import time
import zlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

from fractalpus.cul.errors import BudgetExhaustedError, KillSwitchError
from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

MAX_BODY_BYTES: int = 32 * 1024 * 1024
DEFAULT_INPUT_USD_PER_MTOK: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M
DEFAULT_OUTPUT_USD_PER_MTOK: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
_parsed_jev_endpoint = urlsplit(HOSTED_JEV_ENDPOINT)
_DEFAULT_JEV_BASE_URL: str = f"{_parsed_jev_endpoint.scheme}://{_parsed_jev_endpoint.netloc}"
ALLOWED_CAPTURE_PROVENANCES: frozenset[str] = frozenset(
    {"isolated_hdesk_hwnd", "sandbox_browser_tab", "repo_static_asset"}
)
DEFAULT_WIRE_JPEG_QUALITY: int = 80
BORDERLINE_CONF_LOW: float = 0.45
BORDERLINE_CONF_HIGH: float = 0.75
DEFAULT_RECURSIVE_ZOOM_LEVELS: int = 2
DEFAULT_CANDIDATE_JUDGE_K: int = 3
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional fast-path
    _PILImage = None


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VisionSearchBudget:
    """Resource and cost bounds for a single visual pyramid search."""

    max_requests: int = 8
    max_tiles: int = 32
    max_cost_usd: float = 0.25
    max_seconds: float = 30.0


@dataclass(frozen=True)
class VisualMatch:
    """A localized visual match projected into full-frame coordinates."""

    query: str
    bbox_px: tuple[int, int, int, int]
    bbox_norm: tuple[float, float, float, float]
    confidence: float
    noul: float
    tile_id: str
    severity: str | None = None
    label: str | None = None
    roi_norm_milli: tuple[int, int, int, int] | None = None
    zoom_level: int = 0
    judge_score: float | None = None
    judge_method: str | None = None
    candidate_count: int = 1


@dataclass(frozen=True)
class VisualPyramidResult:
    """Outcome and telemetry of a :class:`JevVisualPyramid` run."""

    matches: list[VisualMatch]
    abstained: bool
    abstain_reason: str | None
    tiles_total: int
    tiles_pruned: int
    prune_ratio: float
    requests_made: int
    latency_ms: float
    estimated_cost_usd: float
    answered_model: str | None
    cache_written: bool
    vision_receipts: list[dict[str, Any]] = field(default_factory=list)
    image_digests: list[dict[str, Any]] = field(default_factory=list)
    call_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd_est: float | None = None


@dataclass(frozen=True)
class _TileSpec:
    tile_id: str
    x: int
    y: int
    w: int
    h: int


# ---------------------------------------------------------------------------
# Pure-stdlib PNG reader / cropper / writer (+ optional Pillow fast-path)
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


def _unfilter_scanlines(
    raw: bytes,
    width: int,
    height: int,
    channels: int,
) -> bytearray:
    """Undo PNG scanline filters (0=None, 1=Sub, 2=Up, 3=Average, 4=Paeth)."""
    stride = width * channels
    expected_len = height * (stride + 1)
    if len(raw) < expected_len:
        raise ValueError(
            f"Truncated PNG image data: got {len(raw)} bytes, expected at least {expected_len}"
        )

    out = bytearray(height * stride)
    bpp = channels
    src_pos = 0

    for row in range(height):
        filter_type = raw[src_pos]
        src_pos += 1
        row_start = row * stride
        prev_start = (row - 1) * stride

        if filter_type == 0:  # None
            out[row_start : row_start + stride] = raw[src_pos : src_pos + stride]
        elif filter_type == 1:  # Sub
            for i in range(stride):
                left = out[row_start + i - bpp] if i >= bpp else 0
                out[row_start + i] = (raw[src_pos + i] + left) & 0xFF
        elif filter_type == 2:  # Up
            if row == 0:
                out[row_start : row_start + stride] = raw[src_pos : src_pos + stride]
            else:
                for i in range(stride):
                    up = out[prev_start + i]
                    out[row_start + i] = (raw[src_pos + i] + up) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = out[row_start + i - bpp] if i >= bpp else 0
                up = out[prev_start + i] if row > 0 else 0
                out[row_start + i] = (raw[src_pos + i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = out[row_start + i - bpp] if i >= bpp else 0
                up = out[prev_start + i] if row > 0 else 0
                up_left = out[prev_start + i - bpp] if (row > 0 and i >= bpp) else 0
                pred = _paeth_predictor(left, up, up_left)
                out[row_start + i] = (raw[src_pos + i] + pred) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {filter_type}")

        src_pos += stride

    return out


def _read_png_bytes(image: bytes | str | Path) -> bytes:
    if isinstance(image, (bytes, bytearray)):
        return bytes(image)
    return Path(image).read_bytes()


def _load_png_rgb_stdlib(data: bytes) -> tuple[int, int, bytes]:
    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("Invalid PNG signature")

    pos = len(_PNG_SIGNATURE)
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    interlace = 0
    idat_parts: list[bytes] = []

    while pos + 8 <= len(data):
        length, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        if pos + length + 4 > len(data):
            raise ValueError(f"Truncated PNG chunk {chunk_type!r}")
        chunk_data = data[pos : pos + length]
        pos += length + 4  # skip CRC

        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError(f"Invalid IHDR length: {length}")
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise ValueError("PNG missing valid IHDR chunk")
    if bit_depth != 8:
        raise ValueError(f"Unsupported PNG bit_depth={bit_depth}; only 8-bit is supported")
    if color_type not in (2, 6):
        raise ValueError(
            f"Unsupported PNG color_type={color_type}; only RGB (2) and RGBA (6) are supported"
        )
    if interlace != 0:
        raise ValueError("Interlaced PNGs are not supported by the pure-stdlib decoder")

    channels = 3 if color_type == 2 else 4
    raw = zlib.decompress(b"".join(idat_parts))
    pixels = _unfilter_scanlines(raw, width, height, channels)

    if channels == 3:
        return width, height, bytes(pixels)

    # Strip alpha channel (RGBA -> RGB)
    rgb = bytearray(width * height * 3)
    src = 0
    dst = 0
    total = width * height
    for _ in range(total):
        rgb[dst] = pixels[src]
        rgb[dst + 1] = pixels[src + 1]
        rgb[dst + 2] = pixels[src + 2]
        src += 4
        dst += 3
    return width, height, bytes(rgb)


def load_png_rgb(
    image: bytes | str | Path,
    *,
    force_stdlib: bool = False,
) -> tuple[int, int, bytes]:
    """Load a PNG from path or bytes and return ``(width, height, rgb_bytes)``.

    Uses Pillow when installed unless ``force_stdlib=True``.
    """
    data = _read_png_bytes(image)
    if not force_stdlib and _PILImage is not None:
        with _PILImage.open(io.BytesIO(data)) as im:
            rgb_im = im.convert("RGB")
            w, h = rgb_im.size
            return w, h, rgb_im.tobytes()
    return _load_png_rgb_stdlib(data)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_png_rgb(width: int, height: int, rgb_bytes: bytes) -> bytes:
    """Encode packed 8-bit RGB bytes into a valid PNG byte string (pure stdlib)."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid PNG dimensions: {width}x{height}")
    stride = width * 3
    expected = height * stride
    if len(rgb_bytes) != expected:
        raise ValueError(f"Expected {expected} RGB bytes for {width}x{height}, got {len(rgb_bytes)}")

    raw_rows = bytearray(height * (stride + 1))
    dst = 0
    for y in range(height):
        raw_rows[dst] = 0  # Filter type 0 (None)
        src = y * stride
        raw_rows[dst + 1 : dst + 1 + stride] = rgb_bytes[src : src + stride]
        dst += stride + 1

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def crop_png_bytes(
    image: bytes | str | Path,
    bbox_px: tuple[int, int, int, int],
    *,
    force_stdlib: bool = False,
) -> bytes:
    """Crop ``(x, y, w, h)`` from a PNG and return the cropped PNG bytes."""
    x, y, w, h = bbox_px
    data = _read_png_bytes(image)
    if not force_stdlib and _PILImage is not None:
        with _PILImage.open(io.BytesIO(data)) as im:
            rgb_im = im.convert("RGB")
            img_w, img_h = rgb_im.size
            x0 = max(0, min(img_w - 1, int(x)))
            y0 = max(0, min(img_h - 1, int(y)))
            x1 = max(x0 + 1, min(img_w, int(x + w)))
            y1 = max(y0 + 1, min(img_h, int(y + h)))
            cropped = rgb_im.crop((x0, y0, x1, y1))
            buf = io.BytesIO()
            cropped.save(buf, format="PNG")
            return buf.getvalue()

    img_w, img_h, rgb = _load_png_rgb_stdlib(data)
    x0 = max(0, min(img_w - 1, int(x)))
    y0 = max(0, min(img_h - 1, int(y)))
    x1 = max(x0 + 1, min(img_w, int(x + w)))
    y1 = max(y0 + 1, min(img_h, int(y + h)))
    crop_w = x1 - x0
    crop_h = y1 - y0
    src_stride = img_w * 3
    dst_stride = crop_w * 3
    out = bytearray(crop_h * dst_stride)
    for row in range(crop_h):
        src_start = (y0 + row) * src_stride + x0 * 3
        dst_start = row * dst_stride
        out[dst_start : dst_start + dst_stride] = rgb[src_start : src_start + dst_stride]
    return encode_png_rgb(crop_w, crop_h, bytes(out))


def pad_png_min_size(
    png_bytes: bytes,
    min_side: int = 512,
    *,
    fill_rgb: tuple[int, int, int] = (18, 22, 28),
    force_stdlib: bool = False,
) -> tuple[bytes, int, int]:
    """Pad right/bottom edges of a PNG so both dimensions are at least ``min_side``.

    Returns ``(padded_png_bytes, padded_width, padded_height)``.
    """
    w, h, rgb = load_png_rgb(png_bytes, force_stdlib=force_stdlib)
    if min_side <= 0 or (w >= min_side and h >= min_side):
        return png_bytes, w, h

    new_w = max(w, int(min_side))
    new_h = max(h, int(min_side))
    r_fill, g_fill, b_fill = fill_rgb
    row_pad = bytes((r_fill, g_fill, b_fill)) * (new_w - w)
    full_pad_row = bytes((r_fill, g_fill, b_fill)) * new_w

    src_stride = w * 3
    out = bytearray(new_h * new_w * 3)
    dst_stride = new_w * 3
    for y in range(h):
        src_start = y * src_stride
        dst_start = y * dst_stride
        out[dst_start : dst_start + src_stride] = rgb[src_start : src_start + src_stride]
        if new_w > w:
            out[dst_start + src_stride : dst_start + dst_stride] = row_pad
    for y in range(h, new_h):
        dst_start = y * dst_stride
        out[dst_start : dst_start + dst_stride] = full_pad_row

    return encode_png_rgb(new_w, new_h, bytes(out)), new_w, new_h


# ---------------------------------------------------------------------------
# Perceptual hashing (64-bit dHash) & frame short-circuit
# ---------------------------------------------------------------------------


def _resample_gray_9x8_stdlib(width: int, height: int, rgb: bytes) -> list[list[float]]:
    """Resample packed RGB bytes to a 9x8 grayscale luma grid using box/area averaging."""
    target_w, target_h = 9, 8
    gray = [
        0.299 * rgb[i] + 0.587 * rgb[i + 1] + 0.114 * rgb[i + 2]
        for i in range(0, width * height * 3, 3)
    ]
    scale_x = width / target_w
    scale_y = height / target_h
    grid: list[list[float]] = []
    for r in range(target_h):
        y0 = r * scale_y
        y1 = (r + 1) * scale_y
        iy0 = int(math.floor(y0))
        iy1 = min(height, int(math.ceil(y1)))
        row_vals: list[float] = []
        for c in range(target_w):
            x0 = c * scale_x
            x1 = (c + 1) * scale_x
            ix0 = int(math.floor(x0))
            ix1 = min(width, int(math.ceil(x1)))
            total = 0.0
            weight_sum = 0.0
            for sy in range(iy0, iy1):
                wy = min(y1, sy + 1.0) - max(y0, float(sy))
                if wy <= 0.0:
                    continue
                row_off = sy * width
                for sx in range(ix0, ix1):
                    wx = min(x1, sx + 1.0) - max(x0, float(sx))
                    if wx <= 0.0:
                        continue
                    w = wx * wy
                    total += gray[row_off + sx] * w
                    weight_sum += w
            row_vals.append(total / weight_sum if weight_sum > 0.0 else 0.0)
        grid.append(row_vals)
    return grid


def compute_dhash_64(
    image: bytes | str | Path,
    *,
    force_stdlib: bool = False,
) -> str:
    """Compute a 64-bit horizontal gradient difference hash (dHash) as 16-char lowercase hex.

    Converts the PNG to grayscale luma (``0.299*R + 0.587*G + 0.114*B``), resamples to a
    ``9x8`` grid via box/area averaging (pure stdlib with optional Pillow fast-path), and
    sets bit ``r*8 + c`` to ``1`` when ``gray[r, c] > gray[r, c+1]`` else ``0``.
    """
    if not force_stdlib and _PILImage is not None:
        data = _read_png_bytes(image)
        with _PILImage.open(io.BytesIO(data)) as im:
            gray_im = im.convert("L")
            resample = getattr(getattr(_PILImage, "Resampling", _PILImage), "BOX", 4)
            small = gray_im.resize((9, 8), resample=resample)
            px = list(small.tobytes())
            grid = [px[r * 9 : (r + 1) * 9] for r in range(8)]
    else:
        w, h, rgb = load_png_rgb(image, force_stdlib=True)
        grid = _resample_gray_9x8_stdlib(w, h, rgb)

    bits = 0
    for r in range(8):
        row = grid[r]
        for c in range(8):
            if row[c] > row[c + 1]:
                bits |= 1 << (r * 8 + c)
    return f"{bits:016x}"


def dhash_hamming_distance(hash_a: str, hash_b: str) -> int:
    """Return the Hamming distance between two 16-char hex 64-bit dHash strings."""
    for name, value in (("hash_a", hash_a), ("hash_b", hash_b)):
        if (
            not isinstance(value, str)
            or len(value) != 16
            or not all(ch in _HEX_CHARS for ch in value)
        ):
            raise ValueError(f"{name} must be a 16-character hexadecimal string, got {value!r}")
    return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()


def should_short_circuit_frames(
    prev_png: bytes | str | Path,
    curr_png: bytes | str | Path,
    *,
    dhash_max_hamming: int = 4,
    force_stdlib: bool = False,
) -> tuple[bool, str, dict[str, Any]]:
    """Decide whether two frames are unchanged (exact SHA-256 or dHash near-match).

    Returns ``(short_circuit, reason, metadata)``.
    """
    prev_bytes = _read_png_bytes(prev_png)
    curr_bytes = _read_png_bytes(curr_png)
    prev_sha = hashlib.sha256(prev_bytes).hexdigest()
    curr_sha = hashlib.sha256(curr_bytes).hexdigest()
    if prev_sha == curr_sha:
        try:
            dhash: str | None = compute_dhash_64(curr_bytes, force_stdlib=force_stdlib)
        except (ValueError, OSError):
            dhash = None
        return (
            True,
            "exact_sha256_match",
            {
                "prev_sha256": prev_sha,
                "curr_sha256": curr_sha,
                "prev_dhash": dhash,
                "curr_dhash": dhash,
                "dhash_hamming": 0,
            },
        )

    prev_dhash = compute_dhash_64(prev_bytes, force_stdlib=force_stdlib)
    curr_dhash = compute_dhash_64(curr_bytes, force_stdlib=force_stdlib)
    hamming = dhash_hamming_distance(prev_dhash, curr_dhash)
    meta: dict[str, Any] = {
        "prev_sha256": prev_sha,
        "curr_sha256": curr_sha,
        "prev_dhash": prev_dhash,
        "curr_dhash": curr_dhash,
        "dhash_hamming": hamming,
    }
    if hamming <= dhash_max_hamming:
        return True, "dhash_near_match", meta
    return False, "frame_changed", meta


# ---------------------------------------------------------------------------
# Geometry, tiling, projection, IoU NMS
# ---------------------------------------------------------------------------


def _adaptive_coarse_grid(width: int, height: int) -> tuple[int, int]:
    max_dim = max(width, height)
    if max_dim <= 640:
        return (2, 2)
    if width >= height * 1.35:
        return (2, 3)
    return (3, 3)


def generate_overlapping_tiles(
    width: int,
    height: int,
    grid: tuple[int, int] | None = None,
    overlap_ratio: float = 0.20,
) -> list[tuple[str, int, int, int, int]]:
    """Generate overlapping ``(tile_id, x, y, w, h)`` tiles covering ``width x height``."""
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {width}x{height}")
    rows, cols = grid if grid is not None else _adaptive_coarse_grid(width, height)
    rows = max(1, int(rows))
    cols = max(1, int(cols))
    overlap = max(0.0, min(0.49, float(overlap_ratio)))

    base_w = width / cols
    base_h = height / rows
    pad_w = base_w * overlap
    pad_h = base_h * overlap

    tiles: list[tuple[str, int, int, int, int]] = []
    for r in range(rows):
        y0 = max(0, int(math.floor(r * base_h - pad_h)))
        y1 = min(height, int(math.ceil((r + 1) * base_h + pad_h)))
        for c in range(cols):
            x0 = max(0, int(math.floor(c * base_w - pad_w)))
            x1 = min(width, int(math.ceil((c + 1) * base_w + pad_w)))
            tw = max(1, x1 - x0)
            th = max(1, y1 - y0)
            tile_id = f"r{r}c{c}"
            tiles.append((tile_id, x0, y0, tw, th))
    return tiles


def _rects_intersect(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return False
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


def project_bbox_to_full_frame(
    local_box_norm: tuple[float, float, float, float],
    tile_bbox_px: tuple[int, int, int, int],
    frame_size: tuple[int, int],
    *,
    padded_size: tuple[int, int] | None = None,
) -> tuple[tuple[int, int, int, int], tuple[float, float, float, float]]:
    """Project tile-local normalized ``(top, bottom, left, right)`` to full-frame.

    When ``padded_size=(padded_w, padded_h)`` is provided (because a tile was
    padded on the right/bottom before dispatch), normalized coordinates are
    scaled by ``(padded_w, padded_h)`` and clamped to the tile's actual
    unpadded ``(tx, ty, tx + tw, ty + th)`` region as well as ``frame_size``.

    Returns ``(bbox_px, bbox_norm)`` where ``bbox_px`` is ``(x, y, w, h)`` clamped
    to ``frame_size=(width, height)`` and ``bbox_norm`` is ``(top, bottom, left, right)``
    in ``[0.0, 1.0]``.
    """
    top, bottom, left, right = local_box_norm
    tx, ty, tw, th = tile_bbox_px
    fw, fh = frame_size
    scale_w, scale_h = padded_size if padded_size is not None else (tw, th)

    t = max(0.0, min(1.0, float(top)))
    b = max(0.0, min(1.0, float(bottom)))
    lft = max(0.0, min(1.0, float(left)))
    r = max(0.0, min(1.0, float(right)))
    if b < t:
        t, b = b, t
    if r < lft:
        lft, r = r, lft

    min_x = max(0, tx) if padded_size is not None else 0
    min_y = max(0, ty) if padded_size is not None else 0
    max_x = min(fw, tx + tw) if padded_size is not None else fw
    max_y = min(fh, ty + th) if padded_size is not None else fh

    x0 = max(min_x, min(max_x - 1, int(round(tx + lft * scale_w))))
    y0 = max(min_y, min(max_y - 1, int(round(ty + t * scale_h))))
    x1 = max(x0 + 1, min(max_x, int(round(tx + r * scale_w))))
    y1 = max(y0 + 1, min(max_y, int(round(ty + b * scale_h))))

    bbox_px = (x0, y0, x1 - x0, y1 - y0)
    bbox_norm = (
        max(0.0, min(1.0, y0 / fh)),
        max(0.0, min(1.0, y1 / fh)),
        max(0.0, min(1.0, x0 / fw)),
        max(0.0, min(1.0, x1 / fw)),
    )
    return bbox_px, bbox_norm


def compute_iou(
    box_a: tuple[int, int, int, int],
    box_b: tuple[int, int, int, int],
) -> float:
    """Compute IoU between two ``(x, y, w, h)`` pixel boxes."""
    ax, ay, aw, ah = box_a
    bx, by, bw, bh = box_b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return 0.0
    ix0 = max(ax, bx)
    iy0 = max(ay, by)
    ix1 = min(ax + aw, bx + bw)
    iy1 = min(ay + ah, by + bh)
    iw = max(0, ix1 - ix0)
    ih = max(0, iy1 - iy0)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    union = aw * ah + bw * bh - inter
    if union <= 0:
        return 0.0
    return inter / union


def normalize_roi_milli(
    bbox_px: tuple[int, int, int, int],
    frame_size: tuple[int, int],
    *,
    dpi_scale: float = 1.0,
) -> tuple[int, int, int, int]:
    """Project pixel bbox ``(x, y, w, h)`` to DPI-independent ``(x0, y0, x1, y1)`` in ``0..1000``.

    Both ``bbox_px`` and ``frame_size`` should be in the same pixel space (e.g. physical
    pixels at ``dpi_scale``). When ``dpi_scale`` differs from ``1.0``, the scale ratio
    cancels out cleanly so equivalent UI controls at 100%/125%/150%/200% Windows DPI
    yield identical ``roi_norm_milli`` coordinates.
    """
    fw, fh = int(frame_size[0]), int(frame_size[1])
    if fw <= 0 or fh <= 0:
        return (0, 0, 0, 0)
    scale = float(dpi_scale) if dpi_scale and dpi_scale > 0 else 1.0
    x, y, w, h = bbox_px
    eff_fw = fw / scale
    eff_fh = fh / scale
    lx0 = float(x) / scale
    ly0 = float(y) / scale
    lx1 = float(x + w) / scale
    ly1 = float(y + h) / scale
    x0_m = max(0, min(1000, int(round((lx0 / eff_fw) * 1000.0))))
    y0_m = max(0, min(1000, int(round((ly0 / eff_fh) * 1000.0))))
    x1_m = max(x0_m, min(1000, int(round((lx1 / eff_fw) * 1000.0))))
    y1_m = max(y0_m, min(1000, int(round((ly1 / eff_fh) * 1000.0))))
    return (x0_m, y0_m, x1_m, y1_m)


def denormalize_roi_milli(
    roi_norm_milli: tuple[int, int, int, int],
    frame_size: tuple[int, int],
) -> tuple[int, int, int, int]:
    """Convert ``(x0, y0, x1, y1)`` milliratio coords back to ``(x, y, w, h)`` pixels."""
    fw, fh = int(frame_size[0]), int(frame_size[1])
    if fw <= 0 or fh <= 0:
        return (0, 0, 0, 0)
    x0_m, y0_m, x1_m, y1_m = roi_norm_milli
    x0 = max(0, min(fw - 1, int(round((x0_m / 1000.0) * fw))))
    y0 = max(0, min(fh - 1, int(round((y0_m / 1000.0) * fh))))
    x1 = max(x0 + 1, min(fw, int(round((x1_m / 1000.0) * fw))))
    y1 = max(y0 + 1, min(fh, int(round((y1_m / 1000.0) * fh))))
    return (x0, y0, x1 - x0, y1 - y0)


def scale_bbox_for_dpi(
    bbox_px: tuple[int, int, int, int],
    src_dpi_scale: float,
    dst_dpi_scale: float,
) -> tuple[int, int, int, int]:
    """Convert ``(x, y, w, h)`` pixel bbox from ``src_dpi_scale`` to ``dst_dpi_scale``."""
    src = float(src_dpi_scale) if src_dpi_scale and src_dpi_scale > 0 else 1.0
    dst = float(dst_dpi_scale) if dst_dpi_scale and dst_dpi_scale > 0 else 1.0
    ratio = dst / src
    x, y, w, h = bbox_px
    nx = int(round(x * ratio))
    ny = int(round(y * ratio))
    nw = max(1, int(round(w * ratio)))
    nh = max(1, int(round(h * ratio)))
    return (nx, ny, nw, nh)


def compute_zoom_crop_bbox(
    bbox_px: tuple[int, int, int, int],
    frame_size: tuple[int, int],
    *,
    pad_ratio: float = 0.65,
    min_side: int = 32,
    parent_crop_bbox: tuple[int, int, int, int] | None = None,
) -> tuple[int, int, int, int]:
    """Compute a tight ScreenSeekeR crop window centered on ``bbox_px``.

    Expands ``bbox_px`` by ``pad_ratio`` on each side for local context while
    staying strictly within ``frame_size`` (and ``parent_crop_bbox`` if given).
    """
    fw, fh = max(1, int(frame_size[0])), max(1, int(frame_size[1]))
    x, y, w, h = bbox_px
    cx = x + w / 2.0
    cy = y + h / 2.0
    pad = max(0.15, float(pad_ratio))
    target_w = max(int(min_side), int(round(w * (1.0 + 2.0 * pad))))
    target_h = max(int(min_side), int(round(h * (1.0 + 2.0 * pad))))

    if parent_crop_bbox is not None:
        px, py, pw, ph = parent_crop_bbox
        min_x, min_y = max(0, px), max(0, py)
        max_x, max_y = min(fw, px + pw), min(fh, py + ph)
        avail_w = max(1, max_x - min_x)
        avail_h = max(1, max_y - min_y)
        # Ensure recursive zoom actually narrows when possible.
        if avail_w > int(min_side) and target_w >= avail_w:
            target_w = max(int(min_side), int(round(avail_w * 0.72)))
        if avail_h > int(min_side) and target_h >= avail_h:
            target_h = max(int(min_side), int(round(avail_h * 0.72)))
        target_w = min(target_w, avail_w)
        target_h = min(target_h, avail_h)
    else:
        min_x, min_y, max_x, max_y = 0, 0, fw, fh
        target_w = min(target_w, fw)
        target_h = min(target_h, fh)

    x0 = int(round(cx - target_w / 2.0))
    y0 = int(round(cy - target_h / 2.0))
    x0 = max(min_x, min(max_x - target_w, x0))
    y0 = max(min_y, min(max_y - target_h, y0))
    return (x0, y0, max(1, target_w), max(1, target_h))


def is_borderline_confidence(
    confidence: float,
    *,
    low: float = BORDERLINE_CONF_LOW,
    high: float = BORDERLINE_CONF_HIGH,
) -> bool:
    """Return True when ``confidence`` sits in the ScreenSeekeR crop-zoom band."""
    return float(low) <= float(confidence) <= float(high)


def score_proposal_local(
    proposal: VisualMatch,
    *,
    rgb: bytes | None = None,
    frame_size: tuple[int, int] | None = None,
) -> float:
    """Deterministic local visual/structural verification scorer for GTA1 candidate judging."""
    base = 0.50 * max(0.0, min(1.0, proposal.confidence)) + 0.30 * max(0.0, min(1.0, proposal.noul))
    zoom_bonus = min(0.08, 0.04 * max(0, int(proposal.zoom_level)))
    struct_score = 0.5
    if rgb is not None and frame_size is not None:
        fw, fh = frame_size
        x, y, w, h = proposal.bbox_px
        x0 = max(0, min(fw - 1, int(x)))
        y0 = max(0, min(fh - 1, int(y)))
        x1 = max(x0 + 1, min(fw, int(x + w)))
        y1 = max(y0 + 1, min(fh, int(y + h)))
        stride = fw * 3
        min_luma = 255
        max_luma = 0
        edge_hits = 0
        samples = 0
        step_x = max(1, (x1 - x0) // 16)
        step_y = max(1, (y1 - y0) // 16)
        for py in range(y0, y1, step_y):
            row_off = py * stride
            prev_luma: int | None = None
            for px in range(x0, x1, step_x):
                idx = row_off + px * 3
                luma = (77 * rgb[idx] + 150 * rgb[idx + 1] + 29 * rgb[idx + 2]) >> 8
                if luma < min_luma:
                    min_luma = luma
                if luma > max_luma:
                    max_luma = luma
                if prev_luma is not None and abs(luma - prev_luma) >= 24:
                    edge_hits += 1
                prev_luma = luma
                samples += 1
        if samples > 0:
            contrast = (max_luma - min_luma) / 255.0
            edge_density = min(1.0, edge_hits / samples)
            struct_score = 0.65 * contrast + 0.35 * edge_density
    return round(min(1.0, base + zoom_bonus + 0.12 * struct_score), 6)


def generate_candidate_proposals(
    matches: Sequence[VisualMatch],
    *,
    frame_size: tuple[int, int],
    k: int = DEFAULT_CANDIDATE_JUDGE_K,
    jitter_px: int = 2,
    nms_iou_threshold: float = 0.50,
    dpi_scale: float = 1.0,
) -> list[VisualMatch]:
    """Generate up to ``K`` deduplicated candidate proposals (top-K + bounded jitter)."""
    target_k = max(1, int(k))
    ordered = nms_matches(matches, iou_threshold=nms_iou_threshold)
    if not ordered:
        return []
    proposals: list[VisualMatch] = []
    for m in ordered[:target_k]:
        roi = m.roi_norm_milli or normalize_roi_milli(m.bbox_px, frame_size, dpi_scale=dpi_scale)
        proposals.append(
            VisualMatch(
                query=m.query,
                bbox_px=m.bbox_px,
                bbox_norm=m.bbox_norm,
                confidence=m.confidence,
                noul=m.noul,
                tile_id=m.tile_id,
                severity=m.severity,
                label=m.label,
                roi_norm_milli=roi,
                zoom_level=m.zoom_level,
                judge_score=m.judge_score,
                judge_method=m.judge_method,
                candidate_count=m.candidate_count,
            )
        )
    if len(proposals) < target_k and jitter_px > 0:
        fw, fh = max(1, int(frame_size[0])), max(1, int(frame_size[1]))
        seed = proposals[0]
        sx, sy, sw, sh = seed.bbox_px
        offsets = ((jitter_px, 0), (-jitter_px, 0), (0, jitter_px), (0, -jitter_px))
        for jidx, (dx, dy) in enumerate(offsets):
            if len(proposals) >= target_k:
                break
            jx = max(0, min(fw - max(1, sw), sx + dx))
            jy = max(0, min(fh - max(1, sh), sy + dy))
            if (jx, jy) == (sx, sy):
                continue
            jbox = (jx, jy, sw, sh)
            jnorm = (
                max(0.0, min(1.0, jy / fh)),
                max(0.0, min(1.0, (jy + sh) / fh)),
                max(0.0, min(1.0, jx / fw)),
                max(0.0, min(1.0, (jx + sw) / fw)),
            )
            proposals.append(
                VisualMatch(
                    query=seed.query,
                    bbox_px=jbox,
                    bbox_norm=jnorm,
                    confidence=max(0.0, round(seed.confidence - 0.02 * (jidx + 1), 6)),
                    noul=seed.noul,
                    tile_id=f"{seed.tile_id}_j{jidx}",
                    severity=seed.severity,
                    label=seed.label,
                    roi_norm_milli=normalize_roi_milli(jbox, frame_size, dpi_scale=dpi_scale),
                    zoom_level=seed.zoom_level,
                )
            )
    return proposals[:target_k]


def nms_matches(
    matches: Sequence[VisualMatch],
    iou_threshold: float = 0.50,
) -> list[VisualMatch]:
    """Deterministic IoU NMS sorted by ``(-confidence, -noul, tile_id, bbox_px)``."""
    ordered = sorted(
        matches,
        key=lambda m: (-m.confidence, -m.noul, m.tile_id, m.bbox_px),
    )
    kept: list[VisualMatch] = []
    for candidate in ordered:
        if all(compute_iou(candidate.bbox_px, existing.bbox_px) < iou_threshold for existing in kept):
            kept.append(candidate)
    return kept


# ---------------------------------------------------------------------------
# Defensive Jev response parsing
# ---------------------------------------------------------------------------


def _extract_noul(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, min(1.0, float(value)))
    if isinstance(value, dict):
        if "noul" in value:
            return _extract_noul(value["noul"])
        if "score" in value:
            return _extract_noul(value["score"])
        if "probability" in value:
            return _extract_noul(value["probability"])
    return None


def _extract_box_dict(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    if all(k in value for k in ("top", "bottom", "left", "right")):
        return dict(value)
    if "box" in value and isinstance(value["box"], dict):
        inner = _extract_box_dict(value["box"])
        if inner is None:
            return None
        for sibling_key in ("confidence", "severity", "label"):
            if sibling_key not in inner and sibling_key in value:
                inner[sibling_key] = value[sibling_key]
        return inner
    if "boxes" in value and isinstance(value["boxes"], list) and value["boxes"]:
        # Pick highest-confidence box when a list is returned.
        candidates = [b for b in value["boxes"] if isinstance(b, dict)]
        if candidates:
            candidates.sort(key=lambda b: float(b.get("confidence", 0.0)), reverse=True)
            inner = _extract_box_dict(candidates[0])
            if inner is None:
                return None
            for sibling_key in ("confidence", "severity", "label"):
                if sibling_key not in inner and sibling_key in value:
                    inner[sibling_key] = value[sibling_key]
            return inner
    return None


def _estimate_cost_usd(
    raw_cost: Any,
    input_tokens: Any,
    output_tokens: Any,
    fallback_per_req: float | None,
) -> float | None:
    """Resolve request cost honestly without fabricating a hardcoded flat rate."""
    if (
        isinstance(raw_cost, (int, float))
        and not isinstance(raw_cost, bool)
        and math.isfinite(raw_cost)
        and raw_cost >= 0.0
    ):
        return float(raw_cost)

    in_tok = (
        input_tokens
        if isinstance(input_tokens, int) and not isinstance(input_tokens, bool) and input_tokens >= 0
        else None
    )
    out_tok = (
        output_tokens
        if isinstance(output_tokens, int) and not isinstance(output_tokens, bool) and output_tokens >= 0
        else None
    )
    if in_tok is not None or out_tok is not None:
        return estimate_hosted_jev_cost_usd(in_tok, out_tok)

    if fallback_per_req is not None:
        return float(fallback_per_req)

    return None


def _extract_provenance(raw: Any) -> dict[str, Any]:
    """Extract JevDecision provenance fields from an object or dict."""
    keys = (
        "call_id",
        "parent_event_id",
        "input_tokens",
        "output_tokens",
        "latency_ms",
        "cost_usd_est",
        "state_digest",
        "judgment_key",
        "cache_hit",
        "fallback_reason",
        "error_code",
    )
    is_dict = isinstance(raw, dict)
    prov: dict[str, Any] = {}
    for k in keys:
        val = raw.get(k) if is_dict else getattr(raw, k, None)
        prov[k] = val
    return prov


def _lazy_default_ask_pack(*args: Any, **kwargs: Any) -> Any:
    from fractalpus.jev_adapter import ask_pack

    return ask_pack(*args, **kwargs)


def _derive_element_key(query: str, app_origin: str, route_pattern: str) -> str:
    digest = hashlib.sha256(f"{app_origin}|{route_pattern}|{query}".encode("utf-8")).hexdigest()[:12]
    slug = "".join(ch if ch.isalnum() else "_" for ch in query.lower()).strip("_")[:24] or "target"
    return f"vis_{slug}_{digest}"


_SENSITIVE_FIELD_TOKENS = ("password", "payment", "credit_card", "credit card", "cvv", "ssn")


def _extract_rect_xywh(item: Any) -> tuple[int, int, int, int] | None:
    """Extract an ``(x, y, w, h)`` rect from a tuple/list/dict/UI element dict."""
    if isinstance(item, (tuple, list)) and len(item) == 4:
        try:
            x, y, w, h = int(item[0]), int(item[1]), int(item[2]), int(item[3])
            return (x, y, w, h) if w > 0 and h > 0 else None
        except (TypeError, ValueError):
            return None

    if not isinstance(item, dict):
        return None

    # UI element sensitivity check when element metadata keys are present.
    has_meta = any(
        k in item
        for k in ("IsPassword", "is_password", "type", "input_type", "kind", "role", "label")
    )
    if has_meta:
        is_pw_flag = item.get("IsPassword") if "IsPassword" in item else item.get("is_password")
        in_type = str(item.get("type") or item.get("input_type") or "").strip().lower()
        desc = " ".join(
            str(item.get(k) or "") for k in ("kind", "role", "label")
        ).strip().lower()
        is_payment_or_sensitive = any(
            tok in desc for tok in ("payment", "credit_card", "credit card", "cvv", "ssn")
        )
        is_password = (is_pw_flag is True) or (in_type == "password") or ("password" in desc)
        if is_pw_flag is False and not is_payment_or_sensitive and in_type != "password":
            return None
        if not (is_password or is_payment_or_sensitive):
            return None

    # Extract geometry from bbox / rect / direct coordinates.
    geom = item.get("bbox") or item.get("rect") or item
    if isinstance(geom, (tuple, list)) and len(geom) == 4:
        return _extract_rect_xywh(geom)
    if not isinstance(geom, dict):
        return None

    if all(k in geom for k in ("left", "top", "right", "bottom")):
        try:
            left = int(geom["left"])
            top = int(geom["top"])
            right = int(geom["right"])
            bottom = int(geom["bottom"])
            w, h = right - left, bottom - top
            return (left, top, w, h) if w > 0 and h > 0 else None
        except (TypeError, ValueError):
            return None

    w_val = geom.get("w") if "w" in geom else geom.get("width")
    h_val = geom.get("h") if "h" in geom else geom.get("height")
    if "x" in geom and "y" in geom and w_val is not None and h_val is not None:
        try:
            x, y, w, h = int(geom["x"]), int(geom["y"]), int(w_val), int(h_val)
            return (x, y, w, h) if w > 0 and h > 0 else None
        except (TypeError, ValueError):
            return None
    return None


def redact_png_regions(
    png_bytes: bytes,
    sensitive_regions: Sequence[tuple[int, int, int, int]] | None,
    fill_rgb: tuple[int, int, int] = (0, 0, 0),
    *,
    force_stdlib: bool = False,
) -> tuple[bytes, int]:
    """Paint solid ``fill_rgb`` (default ``#000000``) over valid ``(x, y, w, h)`` regions.

    Returns ``(redacted_png_bytes, redacted_count)``. When ``sensitive_regions`` is
    empty or ``None``, returns ``(png_bytes, 0)``.
    """
    if not sensitive_regions:
        return png_bytes, 0

    rects: list[tuple[int, int, int, int]] = []
    for item in sensitive_regions:
        if isinstance(item, (tuple, list)) and len(item) == 4:
            try:
                x, y, w, h = int(item[0]), int(item[1]), int(item[2]), int(item[3])
            except (TypeError, ValueError):
                continue
            if w > 0 and h > 0:
                rects.append((x, y, w, h))
    if not rects:
        return png_bytes, 0

    color = (
        max(0, min(255, int(fill_rgb[0]))),
        max(0, min(255, int(fill_rgb[1]))),
        max(0, min(255, int(fill_rgb[2]))),
    )

    if not force_stdlib and _PILImage is not None:
        with _PILImage.open(io.BytesIO(png_bytes)) as im:
            rgb_im = im.convert("RGB")
            img_w, img_h = rgb_im.size
            redacted_count = 0
            for x, y, w, h in rects:
                x0 = max(0, min(img_w, x))
                y0 = max(0, min(img_h, y))
                x1 = max(0, min(img_w, x + w))
                y1 = max(0, min(img_h, y + h))
                if x1 > x0 and y1 > y0:
                    rgb_im.paste(color, (x0, y0, x1, y1))
                    redacted_count += 1
            if redacted_count == 0:
                return png_bytes, 0
            buf = io.BytesIO()
            rgb_im.save(buf, format="PNG")
            return buf.getvalue(), redacted_count

    img_w, img_h, rgb = _load_png_rgb_stdlib(png_bytes)
    out = bytearray(rgb)
    stride = img_w * 3
    redacted_count = 0
    for x, y, w, h in rects:
        x0 = max(0, min(img_w, x))
        y0 = max(0, min(img_h, y))
        x1 = max(0, min(img_w, x + w))
        y1 = max(0, min(img_h, y + h))
        if x1 > x0 and y1 > y0:
            fill_row = bytes(color) * (x1 - x0)
            for row in range(y0, y1):
                off = row * stride + x0 * 3
                out[off : off + len(fill_row)] = fill_row
            redacted_count += 1
    if redacted_count == 0:
        return png_bytes, 0
    return encode_png_rgb(img_w, img_h, bytes(out)), redacted_count


def _mask_image_rects(
    raw_png: bytes,
    mask_rects: Sequence[Any] | None,
    *,
    force_stdlib: bool = False,
) -> bytes:
    """Paint ``#000000`` over sensitive rects BEFORE cropping tiles."""
    if not mask_rects:
        return raw_png

    rects: list[tuple[int, int, int, int]] = []
    for item in mask_rects:
        parsed = _extract_rect_xywh(item)
        if parsed is not None:
            rects.append(parsed)
    if not rects:
        return raw_png

    redacted, _count = redact_png_regions(
        raw_png, rects, fill_rgb=(0, 0, 0), force_stdlib=force_stdlib
    )
    return redacted


def _encode_asset(
    tile_bytes: bytes,
    *,
    wire_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    force_stdlib: bool = False,
) -> tuple[dict[str, str], bytes]:
    fmt = (wire_format or "png").strip().lower()
    if fmt in ("jpeg", "jpg") and not force_stdlib and _PILImage is not None:
        q = max(1, min(95, int(jpeg_quality)))
        with _PILImage.open(io.BytesIO(tile_bytes)) as im:
            rgb_im = im.convert("RGB")
            buf = io.BytesIO()
            rgb_im.save(buf, format="JPEG", quality=q)
            jpeg_bytes = buf.getvalue()
        return (
            {
                "type": "image",
                "format": "jpeg",
                "data_base64": base64.b64encode(jpeg_bytes).decode("ascii"),
            },
            jpeg_bytes,
        )
    return (
        {
            "type": "image",
            "format": "png",
            "data_base64": base64.b64encode(tile_bytes).decode("ascii"),
        },
        tile_bytes,
    )


def _estimate_assets_bytes(assets: Sequence[dict[str, str]]) -> int:
    return sum(len(a.get("data_base64", "")) + 64 for a in assets)


# ---------------------------------------------------------------------------
# JevVisualPyramid
# ---------------------------------------------------------------------------


class JevVisualPyramid:
    """Hierarchical coarse-to-fine Jev vision search with Tier-0 write-back."""

    def __init__(
        self,
        *,
        model: str = HOSTED_JEV_MODEL_ID,
        base_url: str = _DEFAULT_JEV_BASE_URL,
        coarse_grid: tuple[int, int] | None = None,
        overlap_ratio: float = 0.20,
        coarse_threshold: float = 0.35,
        top_k: int = 3,
        confirm_threshold: float = 0.50,
        min_box_confidence: float = 0.40,
        nms_iou_threshold: float = 0.50,
        cost_per_request_usd: float | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        kill_switch_fn: Callable[[], bool] | None = None,
        default_budget: VisionSearchBudget | None = None,
        budget: VisionSearchBudget | None = None,
        raise_on_budget: bool = False,
        min_tile_side: int | None = None,
        capture_provenance: str | None = None,
        mask_rects: Sequence[Any] | None = None,
        wire_format: str | None = None,
        jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
        borderline_conf_low: float = BORDERLINE_CONF_LOW,
        borderline_conf_high: float = BORDERLINE_CONF_HIGH,
        recursive_zoom_levels: int = DEFAULT_RECURSIVE_ZOOM_LEVELS,
        zoom_pad_ratio: float = 0.65,
        candidate_judge_k: int = DEFAULT_CANDIDATE_JUDGE_K,
        enable_candidate_judge: bool = True,
        dpi_scale: float = 1.0,
    ) -> None:
        self.model = model
        self.base_url = base_url
        self.coarse_grid = coarse_grid
        self.overlap_ratio = overlap_ratio
        self.coarse_threshold = coarse_threshold
        self.top_k = max(1, int(top_k))
        self.confirm_threshold = confirm_threshold
        self.min_box_confidence = min_box_confidence
        self.nms_iou_threshold = nms_iou_threshold
        self.cost_per_request_usd = cost_per_request_usd
        self._ask_pack_fn = ask_pack_fn if ask_pack_fn is not None else _lazy_default_ask_pack
        self._kill_switch_fn = kill_switch_fn
        resolved_budget = default_budget if default_budget is not None else budget
        self.default_budget = resolved_budget if resolved_budget is not None else VisionSearchBudget()
        self.raise_on_budget = raise_on_budget
        if min_tile_side is not None:
            self.min_tile_side = max(0, int(min_tile_side))
        else:
            self.min_tile_side = 512
        self.capture_provenance = capture_provenance
        self.mask_rects = mask_rects
        self.wire_format = wire_format
        self.jpeg_quality = max(1, min(95, int(jpeg_quality)))
        self.borderline_conf_low = float(borderline_conf_low)
        self.borderline_conf_high = float(borderline_conf_high)
        self.recursive_zoom_levels = max(0, int(recursive_zoom_levels))
        self.zoom_pad_ratio = max(0.15, float(zoom_pad_ratio))
        self.candidate_judge_k = max(1, int(candidate_judge_k))
        self.enable_candidate_judge = bool(enable_candidate_judge)
        self.dpi_scale = float(dpi_scale) if dpi_scale and dpi_scale > 0 else 1.0

    def _check_kill_switch(self) -> None:
        if self._kill_switch_fn is not None and bool(self._kill_switch_fn()):
            raise KillSwitchError("Visual pyramid halted by kill switch")

    def _check_budget(
        self,
        budget: VisionSearchBudget,
        *,
        requests_made: int,
        tiles_processed: int,
        estimated_cost_usd: float,
        start_time: float,
        next_requests: int = 1,
        next_tiles: int = 0,
        next_image_sizes: Sequence[tuple[int, int]] | None = None,
        next_text_tokens: int = 180,
    ) -> str | None:
        elapsed = time.monotonic() - start_time
        if elapsed > budget.max_seconds:
            return f"max_seconds({budget.max_seconds})"
        if requests_made + next_requests > budget.max_requests:
            return f"max_requests({budget.max_requests})"
        if tiles_processed + next_tiles > budget.max_tiles:
            return f"max_tiles({budget.max_tiles})"
        if self.cost_per_request_usd is not None:
            if estimated_cost_usd + next_requests * self.cost_per_request_usd > budget.max_cost_usd + 1e-12:
                return f"max_cost_usd({budget.max_cost_usd})"
        else:
            est_tokens = sum(
                math.ceil(pw * ph / 160.0) for pw, ph in (next_image_sizes or ())
            ) + max(0, int(next_text_tokens))
            est_req_cost = est_tokens * DEFAULT_INPUT_USD_PER_MTOK / 1_000_000.0
            if next_requests > 0 and est_req_cost == 0.0:
                est_req_cost = 1e-8
            if (
                budget.max_cost_usd <= 0.0
                or estimated_cost_usd + est_req_cost > budget.max_cost_usd + 1e-12
            ):
                return f"max_cost_usd({budget.max_cost_usd})"
        return None

    def _call_ask_pack(
        self,
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        assets: dict[str, dict[str, str]],
        *,
        timeout_s: float | None = None,
        caller_scope: str = "cul.visual_qa",
        parent_event_id: str | None = None,
        conversation_id: str | None = None,
        capture_provenance: str | None = None,
    ) -> dict[str, Any]:
        self._check_kill_switch()

        params: dict[str, inspect.Parameter] = {}
        has_var_kw = False
        try:
            sig = inspect.signature(self._ask_pack_fn)
            params = dict(sig.parameters)
            has_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            has_var_kw = False

        def _accepts(name: str) -> bool:
            return has_var_kw or name in params

        call_kwargs: dict[str, Any] = {}
        for name, value in (
            ("model", self.model),
            ("base_url", self.base_url),
            ("assets", assets),
            ("enable_images", True),
            ("max_retries", 0),
        ):
            if _accepts(name):
                call_kwargs[name] = value
        if timeout_s is not None and _accepts("timeout_s"):
            call_kwargs["timeout_s"] = timeout_s
        if _accepts("caller_scope"):
            call_kwargs["caller_scope"] = caller_scope
        if parent_event_id is not None and _accepts("parent_event_id"):
            call_kwargs["parent_event_id"] = parent_event_id
        if conversation_id is not None and _accepts("conversation_id"):
            call_kwargs["conversation_id"] = conversation_id
        if capture_provenance is not None and _accepts("capture_provenance"):
            call_kwargs["capture_provenance"] = capture_provenance

        raw = self._ask_pack_fn(
            state,
            questions,
            **call_kwargs,
        )
        prov = _extract_provenance(raw)
        prov["resolved_cost_usd"] = _estimate_cost_usd(
            prov.get("cost_usd_est"),
            prov.get("input_tokens"),
            prov.get("output_tokens"),
            self.cost_per_request_usd,
        )

        # Unpack JevDecision objects returned by fractalpus.jev_adapter.ask_pack
        if hasattr(raw, "answer") and hasattr(raw, "status"):
            status = getattr(raw, "status", None)
            answered_model = getattr(raw, "answered_model", None)
            if status == "ok":
                ans = getattr(raw, "answer", None)
                if isinstance(ans, dict) and "answers" in ans:
                    out = dict(ans)
                    if answered_model is not None and not out.get("model"):
                        out["model"] = answered_model
                    out["status"] = status
                    out["_provenance"] = prov
                    return out
                return {
                    "answers": dict(ans) if isinstance(ans, dict) else {},
                    "model": answered_model,
                    "status": status,
                    "_provenance": prov,
                }
            return {
                "answers": {},
                "model": answered_model,
                "status": status,
                "fallback_reason": getattr(raw, "fallback_reason", None),
                "_provenance": prov,
            }
        if isinstance(raw, dict):
            out = dict(raw)
            out["_provenance"] = prov
            return out
        return {"answers": raw, "_provenance": prov}

    def _extract_answers_and_model(self, resp: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        answered_model = resp.get("model") or resp.get("answered_model")
        if isinstance(answered_model, str):
            model_out: str | None = answered_model
        else:
            model_out = None
        if isinstance(resp.get("answers"), dict):
            return resp["answers"], model_out
        return resp, model_out

    def _budget_fail_result(
        self,
        reason: str,
        *,
        tiles_total: int,
        tiles_pruned: int,
        requests_made: int,
        start_time: float,
        estimated_cost_usd: float,
        answered_model: str | None,
        raise_on_budget: bool,
        vision_receipts: list[dict[str, Any]] | None = None,
        image_digests: list[dict[str, Any]] | None = None,
        call_id: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd_est: float | None = None,
    ) -> VisualPyramidResult:
        full_reason = f"budget_exhausted:{reason}"
        if raise_on_budget:
            raise BudgetExhaustedError(full_reason, details={"reason": reason})
        prune_ratio = (tiles_pruned / tiles_total) if tiles_total > 0 else 0.0
        resolved_cost_est = (
            0.0 if requests_made == 0 else cost_usd_est
        )
        return VisualPyramidResult(
            matches=[],
            abstained=True,
            abstain_reason=full_reason,
            tiles_total=tiles_total,
            tiles_pruned=tiles_pruned,
            prune_ratio=prune_ratio,
            requests_made=requests_made,
            latency_ms=(time.monotonic() - start_time) * 1000.0,
            estimated_cost_usd=estimated_cost_usd,
            answered_model=answered_model,
            cache_written=False,
            vision_receipts=list(vision_receipts or ()),
            image_digests=list(image_digests or ()),
            call_id=call_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd_est=resolved_cost_est,
        )

    def _run_pipeline(
        self,
        image: bytes | str | Path,
        query: str,
        *,
        mode: str,
        dirty_rects: Sequence[tuple[int, int, int, int]] | None = None,
        budget: VisionSearchBudget | None = None,
        coarse_grid: tuple[int, int] | None = None,
        force_stdlib: bool = False,
        raise_on_budget: bool | None = None,
        element_store: Any | None = None,
        app_origin: str = "local://visual",
        route_pattern: str = "/",
        viewport_hash: str = "",
        element_key: str | None = None,
        prev_image: bytes | str | Path | None = None,
        dhash_max_hamming: int = 4,
        caller_scope: str = "cul.visual_qa",
        parent_event_id: str | None = None,
        conversation_id: str | None = None,
        capture_provenance: str | None = None,
        mask_rects: Sequence[Any] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        wire_format: str | None = None,
        jpeg_quality: int | None = None,
    ) -> VisualPyramidResult:
        start_time = time.monotonic()
        active_budget = budget if budget is not None else self.default_budget
        should_raise = self.raise_on_budget if raise_on_budget is None else raise_on_budget
        active_provenance = (
            capture_provenance if capture_provenance is not None else self.capture_provenance
        )
        if active_provenance is not None and (
            not isinstance(active_provenance, str)
            or active_provenance.strip() not in ALLOWED_CAPTURE_PROVENANCES
        ):
            return VisualPyramidResult(
                matches=[],
                abstained=True,
                abstain_reason="privacy_egress_blocked",
                tiles_total=0,
                tiles_pruned=0,
                prune_ratio=0.0,
                requests_made=0,
                latency_ms=(time.monotonic() - start_time) * 1000.0,
                estimated_cost_usd=0.0,
                answered_model=None,
                cache_written=False,
                cost_usd_est=0.0,
            )

        active_mask_rects = mask_rects if mask_rects is not None else self.mask_rects
        explicit_wire_format = wire_format if wire_format is not None else self.wire_format
        if explicit_wire_format is not None:
            active_wire_format = str(explicit_wire_format).strip().lower()
        elif self._ask_pack_fn is _lazy_default_ask_pack and not force_stdlib:
            active_wire_format = "jpeg"
        else:
            active_wire_format = "png"
        active_jpeg_quality = (
            max(1, min(95, int(jpeg_quality)))
            if jpeg_quality is not None
            else self.jpeg_quality
        )

        self._check_kill_switch()

        raw_png = _read_png_bytes(image)
        if active_mask_rects:
            raw_png = _mask_image_rects(
                raw_png, active_mask_rects, force_stdlib=force_stdlib
            )
        if sensitive_regions:
            raw_png, _redacted_count = redact_png_regions(
                raw_png, sensitive_regions, force_stdlib=force_stdlib
            )
        if prev_image is not None:
            skip, skip_reason, skip_meta = should_short_circuit_frames(
                prev_image,
                raw_png,
                dhash_max_hamming=dhash_max_hamming,
                force_stdlib=force_stdlib,
            )
            if skip:
                return VisualPyramidResult(
                    matches=[],
                    abstained=True,
                    abstain_reason=skip_reason,
                    tiles_total=0,
                    tiles_pruned=0,
                    prune_ratio=1.0,
                    requests_made=0,
                    latency_ms=(time.monotonic() - start_time) * 1000.0,
                    estimated_cost_usd=0.0,
                    answered_model=None,
                    cache_written=False,
                    vision_receipts=[
                        {
                            "stage": "short_circuit",
                            "reason": skip_reason,
                            "cost_usd_est": 0.0,
                            **skip_meta,
                        }
                    ],
                    image_digests=[],
                    call_id=None,
                    input_tokens=0,
                    output_tokens=0,
                    cost_usd_est=0.0,
                )

        width, height, rgb_full = load_png_rgb(raw_png, force_stdlib=force_stdlib)
        grid = coarse_grid if coarse_grid is not None else self.coarse_grid
        raw_tiles = generate_overlapping_tiles(width, height, grid=grid, overlap_ratio=self.overlap_ratio)
        all_tiles = [_TileSpec(*t) for t in raw_tiles]
        tiles_total = len(all_tiles)

        # Stage 0: Dirty-tile awareness
        if dirty_rects is not None:
            active_tiles = [
                t for t in all_tiles if any(_rects_intersect((t.x, t.y, t.w, t.h), dr) for dr in dirty_rects)
            ]
        else:
            active_tiles = list(all_tiles)

        tiles_pruned = tiles_total - len(active_tiles)
        if not active_tiles:
            return VisualPyramidResult(
                matches=[],
                abstained=True,
                abstain_reason="no_dirty_tiles",
                tiles_total=tiles_total,
                tiles_pruned=tiles_pruned,
                prune_ratio=(tiles_pruned / tiles_total) if tiles_total > 0 else 0.0,
                requests_made=0,
                latency_ms=(time.monotonic() - start_time) * 1000.0,
                estimated_cost_usd=0.0,
                answered_model=None,
                cache_written=False,
                cost_usd_est=0.0,
            )

        requests_made = 0
        tiles_processed = 0
        estimated_cost_usd = 0.0
        has_unknown_cost = False
        total_input_tokens = 0
        total_output_tokens = 0
        latest_call_id: str | None = None
        answered_model: str | None = None
        vision_receipts: list[dict[str, Any]] = []
        image_digests: list[dict[str, Any]] = []

        def _record_call(
            stage: str,
            resp: dict[str, Any],
            m_name: str | None,
            asset_keys: list[str],
        ) -> None:
            nonlocal estimated_cost_usd, has_unknown_cost
            nonlocal total_input_tokens, total_output_tokens, latest_call_id
            prov = resp.get("_provenance") if isinstance(resp.get("_provenance"), dict) else {}
            cid = prov.get("call_id")
            if cid is not None:
                latest_call_id = str(cid)
            in_tok = prov.get("input_tokens")
            if isinstance(in_tok, int) and not isinstance(in_tok, bool) and in_tok >= 0:
                total_input_tokens += in_tok
            out_tok = prov.get("output_tokens")
            if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0:
                total_output_tokens += out_tok
            req_cost = prov.get("resolved_cost_usd")
            if req_cost is None:
                has_unknown_cost = True
            else:
                estimated_cost_usd += float(req_cost)
            vision_receipts.append(
                {
                    "stage": stage,
                    "call_id": cid,
                    "parent_event_id": prov.get("parent_event_id"),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "latency_ms": prov.get("latency_ms"),
                    "cost_usd_est": req_cost,
                    "state_digest": prov.get("state_digest"),
                    "judgment_key": prov.get("judgment_key"),
                    "cache_hit": prov.get("cache_hit"),
                    "fallback_reason": prov.get("fallback_reason"),
                    "error_code": prov.get("error_code"),
                    "answered_model": m_name,
                    "asset_keys": asset_keys,
                }
            )

        def _final_cost_usd_est() -> float | None:
            if requests_made == 0:
                return 0.0
            if has_unknown_cost:
                return None
            return estimated_cost_usd

        # Crop active tiles once so Stage 1 and Stage 2 share PNG bytes.
        # Optionally pad right/bottom edges to satisfy live API min dimensions.
        tile_crops: dict[str, tuple[bytes, int, int]] = {}
        for t in active_tiles:
            cropped = crop_png_bytes(raw_png, (t.x, t.y, t.w, t.h), force_stdlib=force_stdlib)
            if self.min_tile_side > 0:
                padded, pw, ph = pad_png_min_size(
                    cropped,
                    min_side=self.min_tile_side,
                    force_stdlib=force_stdlib,
                )
                tile_crops[t.tile_id] = (padded, pw, ph)
            else:
                tile_crops[t.tile_id] = (cropped, t.w, t.h)

        # Stage 1: Overlapping coarse tile sweep (batched into minimal requests <= MAX_BODY_BYTES)
        chunks: list[list[_TileSpec]] = []
        current_chunk: list[_TileSpec] = []
        current_bytes = 0
        for t in active_tiles:
            est_size = int(len(tile_crops[t.tile_id][0]) * 4 / 3) + 128
            if current_chunk and current_bytes + est_size > MAX_BODY_BYTES:
                chunks.append(current_chunk)
                current_chunk = []
                current_bytes = 0
            current_chunk.append(t)
            current_bytes += est_size
        if current_chunk:
            chunks.append(current_chunk)

        hot_candidates: list[tuple[float, _TileSpec]] = []
        for chunk in chunks:
            reason = self._check_budget(
                active_budget,
                requests_made=requests_made,
                tiles_processed=tiles_processed,
                estimated_cost_usd=estimated_cost_usd,
                start_time=start_time,
                next_requests=1,
                next_tiles=len(chunk),
                next_image_sizes=[
                    (tile_crops[t.tile_id][1], tile_crops[t.tile_id][2]) for t in chunk
                ],
                next_text_tokens=math.ceil(len(query) / 3.0) + 180 * max(1, len(chunk)),
            )
            if reason is not None:
                return self._budget_fail_result(
                    reason,
                    tiles_total=tiles_total,
                    tiles_pruned=tiles_pruned,
                    requests_made=requests_made,
                    start_time=start_time,
                    estimated_cost_usd=estimated_cost_usd,
                    answered_model=answered_model,
                    raise_on_budget=should_raise,
                    vision_receipts=vision_receipts,
                    image_digests=image_digests,
                    call_id=latest_call_id,
                    input_tokens=total_input_tokens,
                    output_tokens=total_output_tokens,
                    cost_usd_est=_final_cost_usd_est(),
                )

            assets: dict[str, dict[str, str]] = {}
            questions: list[dict[str, Any]] = []
            for t in chunk:
                asset_key = f"tile_{t.tile_id}"
                png_bytes, pw, ph = tile_crops[t.tile_id]
                asset_dict, wire_bytes = _encode_asset(
                    png_bytes,
                    wire_format=active_wire_format,
                    jpeg_quality=active_jpeg_quality,
                    force_stdlib=force_stdlib,
                )
                assets[asset_key] = asset_dict
                digest_entry: dict[str, Any] = {
                    "path_or_label": asset_key,
                    "sha256": hashlib.sha256(wire_bytes).hexdigest(),
                    "width_px": pw,
                    "height_px": ph,
                    "bytes": len(wire_bytes),
                    "padded_from_px": [t.w, t.h] if (pw != t.w or ph != t.h) else None,
                    "tile_bbox_px": [t.x, t.y, t.w, t.h],
                }
                if wire_bytes != png_bytes:
                    digest_entry["raw_sha256"] = hashlib.sha256(png_bytes).hexdigest()
                image_digests.append(digest_entry)
                if mode == "defect":
                    q_text = f"Does image {asset_key} contain a visual defect matching: {query}?"
                else:
                    q_text = f"Does image {asset_key} contain the target: {query}?"
                questions.append(
                    {
                        "id": f"coarse_{t.tile_id}",
                        "type": "noul",
                        "instructions": q_text,
                    }
                )

            state = {
                "description": f"Coarse tile sweep for: {query}",
                "images": list(assets.keys()),
            }
            remaining_s = max(0.001, active_budget.max_seconds - (time.monotonic() - start_time))
            resp = self._call_ask_pack(
                state,
                questions,
                assets,
                timeout_s=remaining_s,
                caller_scope=caller_scope,
                parent_event_id=parent_event_id,
                conversation_id=conversation_id,
                capture_provenance=active_provenance,
            )
            requests_made += 1
            tiles_processed += len(chunk)
            self._check_kill_switch()
            answers, m_name = self._extract_answers_and_model(resp)
            if m_name is not None:
                answered_model = m_name
            _record_call("coarse", resp, m_name, list(assets.keys()))

            for t in chunk:
                q_key = f"coarse_{t.tile_id}"
                score = _extract_noul(answers.get(q_key))
                if score is not None and score >= self.coarse_threshold:
                    hot_candidates.append((score, t))
                else:
                    tiles_pruned += 1

        if not hot_candidates:
            prune_ratio = (tiles_pruned / tiles_total) if tiles_total > 0 else 0.0
            return VisualPyramidResult(
                matches=[],
                abstained=True,
                abstain_reason="no_hot_tiles",
                tiles_total=tiles_total,
                tiles_pruned=tiles_pruned,
                prune_ratio=prune_ratio,
                requests_made=requests_made,
                latency_ms=(time.monotonic() - start_time) * 1000.0,
                estimated_cost_usd=estimated_cost_usd,
                answered_model=answered_model,
                cache_written=False,
                vision_receipts=vision_receipts,
                image_digests=image_digests,
                call_id=latest_call_id,
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                cost_usd_est=_final_cost_usd_est(),
            )

        # Stage 2: Targeted high-res zoom + box localization + companion noul
        hot_candidates.sort(key=lambda pair: (-pair[0], pair[1].tile_id))
        top_tiles = hot_candidates[: self.top_k]
        tiles_pruned += max(0, len(hot_candidates) - len(top_tiles))

        raw_matches: list[VisualMatch] = []
        last_abstain_reason: str | None = None

        for _coarse_score, t in top_tiles:
            reason = self._check_budget(
                active_budget,
                requests_made=requests_made,
                tiles_processed=tiles_processed,
                estimated_cost_usd=estimated_cost_usd,
                start_time=start_time,
                next_requests=1,
                next_tiles=1,
                next_image_sizes=[
                    (tile_crops[t.tile_id][1], tile_crops[t.tile_id][2])
                ],
                next_text_tokens=math.ceil(len(query) / 3.0) + 360,
            )
            if reason is not None:
                return self._budget_fail_result(
                    reason,
                    tiles_total=tiles_total,
                    tiles_pruned=tiles_pruned,
                    requests_made=requests_made,
                    start_time=start_time,
                    estimated_cost_usd=estimated_cost_usd,
                    answered_model=answered_model,
                    raise_on_budget=should_raise,
                    vision_receipts=vision_receipts,
                    image_digests=image_digests,
                    call_id=latest_call_id,
                    input_tokens=total_input_tokens,
                    output_tokens=total_output_tokens,
                    cost_usd_est=_final_cost_usd_est(),
                )

            asset_key = f"zoom_{t.tile_id}"
            crop_bytes, padded_w, padded_h = tile_crops[t.tile_id]
            zoom_asset_dict, zoom_wire_bytes = _encode_asset(
                crop_bytes,
                wire_format=active_wire_format,
                jpeg_quality=active_jpeg_quality,
                force_stdlib=force_stdlib,
            )
            zoom_assets = {asset_key: zoom_asset_dict}
            zoom_digest_entry: dict[str, Any] = {
                "path_or_label": asset_key,
                "sha256": hashlib.sha256(zoom_wire_bytes).hexdigest(),
                "width_px": padded_w,
                "height_px": padded_h,
                "bytes": len(zoom_wire_bytes),
                "padded_from_px": [t.w, t.h] if (padded_w != t.w or padded_h != t.h) else None,
                "tile_bbox_px": [t.x, t.y, t.w, t.h],
            }
            if zoom_wire_bytes != crop_bytes:
                zoom_digest_entry["raw_sha256"] = hashlib.sha256(crop_bytes).hexdigest()
            image_digests.append(zoom_digest_entry)
            box_key = f"box_{t.tile_id}"
            noul_key = f"confirm_{t.tile_id}"
            questions = [
                {
                    "id": box_key,
                    "type": "box",
                    "instructions": (
                        f"Locate the visual defect matching: {query} in image {asset_key}."
                        if mode == "defect"
                        else f"Locate the bounding box for: {query} in image {asset_key}."
                    ),
                },
                {
                    "id": noul_key,
                    "type": "noul",
                    "instructions": (
                        f"Is there a confirmed visual defect matching: {query} in image {asset_key}?"
                        if mode == "defect"
                        else f"Is '{query}' clearly visible in image {asset_key}?"
                    ),
                },
            ]
            state = {
                "description": f"Targeted zoom localization for: {query}",
                "image": asset_key,
            }

            remaining_s = max(0.001, active_budget.max_seconds - (time.monotonic() - start_time))
            resp = self._call_ask_pack(
                state,
                questions,
                zoom_assets,
                timeout_s=remaining_s,
                caller_scope=caller_scope,
                parent_event_id=parent_event_id,
                conversation_id=conversation_id,
                capture_provenance=active_provenance,
            )
            requests_made += 1
            tiles_processed += 1
            self._check_kill_switch()
            answers, m_name = self._extract_answers_and_model(resp)
            if m_name is not None:
                answered_model = m_name
            _record_call("zoom", resp, m_name, [asset_key])
            if time.monotonic() - start_time > active_budget.max_seconds:
                return self._budget_fail_result(
                    f"max_seconds({active_budget.max_seconds})",
                    tiles_total=tiles_total,
                    tiles_pruned=tiles_pruned,
                    requests_made=requests_made,
                    start_time=start_time,
                    estimated_cost_usd=estimated_cost_usd,
                    answered_model=answered_model,
                    raise_on_budget=should_raise,
                    vision_receipts=vision_receipts,
                    image_digests=image_digests,
                    call_id=latest_call_id,
                    input_tokens=total_input_tokens,
                    output_tokens=total_output_tokens,
                    cost_usd_est=_final_cost_usd_est(),
                )

            confirm_noul = _extract_noul(answers.get(noul_key))
            if confirm_noul is None or confirm_noul < self.confirm_threshold:
                last_abstain_reason = "confirm_noul_below_threshold"
                continue

            box_dict = _extract_box_dict(answers.get(box_key))
            if box_dict is None:
                last_abstain_reason = "missing_box"
                continue

            raw_conf = box_dict.get("confidence")
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                box_conf = max(0.0, min(1.0, float(raw_conf)))
            else:
                box_conf = confirm_noul

            if box_conf < self.min_box_confidence:
                last_abstain_reason = "box_confidence_below_threshold"
                continue

            local_norm = (
                float(box_dict["top"]),
                float(box_dict["bottom"]),
                float(box_dict["left"]),
                float(box_dict["right"]),
            )
            # Intersect un-clamped projected coordinates with unpadded tile bounds and full frame
            top_n = max(0.0, min(1.0, local_norm[0]))
            bot_n = max(0.0, min(1.0, local_norm[1]))
            left_n = max(0.0, min(1.0, local_norm[2]))
            right_n = max(0.0, min(1.0, local_norm[3]))
            if bot_n < top_n:
                top_n, bot_n = bot_n, top_n
            if right_n < left_n:
                left_n, right_n = right_n, left_n
            rx0 = int(round(t.x + left_n * padded_w))
            ry0 = int(round(t.y + top_n * padded_h))
            rx1 = int(round(t.x + right_n * padded_w))
            ry1 = int(round(t.y + bot_n * padded_h))
            tile_x0 = max(0, t.x)
            tile_y0 = max(0, t.y)
            tile_x1 = min(width, t.x + t.w)
            tile_y1 = min(height, t.y + t.h)
            cx0 = max(tile_x0, rx0)
            cy0 = max(tile_y0, ry0)
            cx1 = min(tile_x1, rx1)
            cy1 = min(tile_y1, ry1)
            if cx1 <= cx0 or cy1 <= cy0:
                last_abstain_reason = "bbox_outside_tile"
                continue
            bbox_px = (cx0, cy0, cx1 - cx0, cy1 - cy0)
            bbox_norm = (
                max(0.0, min(1.0, cy0 / height)),
                max(0.0, min(1.0, (cy0 + bbox_px[3]) / height)),
                max(0.0, min(1.0, cx0 / width)),
                max(0.0, min(1.0, (cx0 + bbox_px[2]) / width)),
            )
            severity = box_dict.get("severity")
            label = box_dict.get("label")
            zoom_level_used = 0
            cur_parent_crop = (t.x, t.y, t.w, t.h)

            # ScreenSeekeR 2-level recursive crop-zoom for borderline detections (0.45..0.75)
            for zlevel in range(1, self.recursive_zoom_levels + 1):
                if not is_borderline_confidence(
                    box_conf,
                    low=self.borderline_conf_low,
                    high=self.borderline_conf_high,
                ):
                    break
                reason = self._check_budget(
                    active_budget,
                    requests_made=requests_made,
                    tiles_processed=tiles_processed,
                    estimated_cost_usd=estimated_cost_usd,
                    start_time=start_time,
                    next_requests=1,
                    next_tiles=1,
                    next_image_sizes=[(max(32, bbox_px[2]), max(32, bbox_px[3]))],
                    next_text_tokens=math.ceil(len(query) / 3.0) + 320,
                )
                if reason is not None:
                    break

                rcrop_box = compute_zoom_crop_bbox(
                    bbox_px,
                    (width, height),
                    pad_ratio=self.zoom_pad_ratio,
                    min_side=32,
                    parent_crop_bbox=cur_parent_crop,
                )
                rcx, rcy, rcw, rch = rcrop_box
                rcrop_raw = crop_png_bytes(raw_png, rcrop_box, force_stdlib=force_stdlib)
                if self.min_tile_side > 0:
                    rcrop_bytes, rpw, rph = pad_png_min_size(
                        rcrop_raw,
                        min_side=self.min_tile_side,
                        force_stdlib=force_stdlib,
                    )
                else:
                    rcrop_bytes, rpw, rph = rcrop_raw, rcw, rch

                r_asset_key = f"zoom_l{zlevel}_{t.tile_id}"
                r_asset_dict, r_wire_bytes = _encode_asset(
                    rcrop_bytes,
                    wire_format=active_wire_format,
                    jpeg_quality=active_jpeg_quality,
                    force_stdlib=force_stdlib,
                )
                r_digest_entry: dict[str, Any] = {
                    "path_or_label": r_asset_key,
                    "sha256": hashlib.sha256(r_wire_bytes).hexdigest(),
                    "width_px": rpw,
                    "height_px": rph,
                    "bytes": len(r_wire_bytes),
                    "padded_from_px": [rcw, rch] if (rpw != rcw or rph != rch) else None,
                    "tile_bbox_px": [rcx, rcy, rcw, rch],
                    "zoom_level": zlevel,
                }
                if r_wire_bytes != rcrop_bytes:
                    r_digest_entry["raw_sha256"] = hashlib.sha256(rcrop_bytes).hexdigest()
                image_digests.append(r_digest_entry)

                r_box_key = f"box_l{zlevel}_{t.tile_id}"
                r_noul_key = f"confirm_l{zlevel}_{t.tile_id}"
                r_questions = [
                    {
                        "id": r_box_key,
                        "type": "box",
                        "instructions": (
                            f"Tightly localize the visual defect matching: {query} in zoomed image {r_asset_key}."
                            if mode == "defect"
                            else f"Tightly localize the bounding box for: {query} in zoomed image {r_asset_key}."
                        ),
                    },
                    {
                        "id": r_noul_key,
                        "type": "noul",
                        "instructions": (
                            f"Is the visual defect '{query}' confirmed in zoomed image {r_asset_key}?"
                            if mode == "defect"
                            else f"Is '{query}' confirmed in zoomed image {r_asset_key}?"
                        ),
                    },
                ]
                r_state = {
                    "description": f"Recursive zoom level {zlevel} refinement for: {query}",
                    "image": r_asset_key,
                    "zoom_level": zlevel,
                }
                remaining_s = max(0.001, active_budget.max_seconds - (time.monotonic() - start_time))
                r_resp = self._call_ask_pack(
                    r_state,
                    r_questions,
                    {r_asset_key: r_asset_dict},
                    timeout_s=remaining_s,
                    caller_scope=caller_scope,
                    parent_event_id=parent_event_id,
                    conversation_id=conversation_id,
                    capture_provenance=active_provenance,
                )
                requests_made += 1
                tiles_processed += 1
                self._check_kill_switch()
                r_answers, r_m_name = self._extract_answers_and_model(r_resp)
                if r_m_name is not None:
                    answered_model = r_m_name
                _record_call(f"zoom_l{zlevel}", r_resp, r_m_name, [r_asset_key])

                r_noul = _extract_noul(r_answers.get(r_noul_key))
                r_box_dict = _extract_box_dict(r_answers.get(r_box_key))
                if r_box_dict is None or (r_noul is not None and r_noul < self.confirm_threshold):
                    break
                r_raw_conf = r_box_dict.get("confidence")
                r_conf = (
                    max(0.0, min(1.0, float(r_raw_conf)))
                    if isinstance(r_raw_conf, (int, float)) and not isinstance(r_raw_conf, bool)
                    else (r_noul if r_noul is not None else box_conf)
                )
                if r_conf < self.min_box_confidence:
                    break
                r_top = max(0.0, min(1.0, float(r_box_dict["top"])))
                r_bot = max(0.0, min(1.0, float(r_box_dict["bottom"])))
                r_left = max(0.0, min(1.0, float(r_box_dict["left"])))
                r_right = max(0.0, min(1.0, float(r_box_dict["right"])))
                if r_bot < r_top:
                    r_top, r_bot = r_bot, r_top
                if r_right < r_left:
                    r_left, r_right = r_right, r_left
                nx0 = max(max(0, rcx), int(round(rcx + r_left * rpw)))
                ny0 = max(max(0, rcy), int(round(rcy + r_top * rph)))
                nx1 = min(min(width, rcx + rcw), int(round(rcx + r_right * rpw)))
                ny1 = min(min(height, rcy + rch), int(round(rcy + r_bot * rph)))
                if nx1 <= nx0 or ny1 <= ny0:
                    break
                if r_conf >= box_conf or (r_noul is not None and r_noul > confirm_noul):
                    bbox_px = (nx0, ny0, nx1 - nx0, ny1 - ny0)
                    bbox_norm = (
                        max(0.0, min(1.0, ny0 / height)),
                        max(0.0, min(1.0, ny1 / height)),
                        max(0.0, min(1.0, nx0 / width)),
                        max(0.0, min(1.0, nx1 / width)),
                    )
                    box_conf = r_conf
                    if r_noul is not None:
                        confirm_noul = r_noul
                    if r_box_dict.get("severity") is not None:
                        severity = r_box_dict.get("severity")
                    if r_box_dict.get("label") is not None:
                        label = r_box_dict.get("label")
                    zoom_level_used = zlevel
                    cur_parent_crop = rcrop_box
                else:
                    break

            roi_milli = normalize_roi_milli(
                bbox_px, (width, height), dpi_scale=self.dpi_scale
            )
            raw_matches.append(
                VisualMatch(
                    query=query,
                    bbox_px=bbox_px,
                    bbox_norm=bbox_norm,
                    confidence=box_conf,
                    noul=confirm_noul,
                    tile_id=t.tile_id,
                    severity=str(severity) if severity is not None else None,
                    label=str(label) if label is not None else None,
                    roi_norm_milli=roi_milli,
                    zoom_level=zoom_level_used,
                )
            )

        self._check_kill_switch()
        if time.monotonic() - start_time > active_budget.max_seconds:
            return self._budget_fail_result(
                f"max_seconds({active_budget.max_seconds})",
                tiles_total=tiles_total,
                tiles_pruned=tiles_pruned,
                requests_made=requests_made,
                start_time=start_time,
                estimated_cost_usd=estimated_cost_usd,
                answered_model=answered_model,
                raise_on_budget=should_raise,
                vision_receipts=vision_receipts,
                image_digests=image_digests,
                call_id=latest_call_id,
                input_tokens=total_input_tokens,
                output_tokens=total_output_tokens,
                cost_usd_est=_final_cost_usd_est(),
            )

        final_matches = nms_matches(raw_matches, iou_threshold=self.nms_iou_threshold)

        # GTA1-style K-candidate test-time verification judge
        if self.enable_candidate_judge and final_matches and len(final_matches) > 1:
            proposals = generate_candidate_proposals(
                final_matches,
                frame_size=(width, height),
                k=self.candidate_judge_k,
                dpi_scale=self.dpi_scale,
            )
            scored: list[tuple[float, VisualMatch]] = []
            for p in proposals:
                j_score = score_proposal_local(p, rgb=rgb_full, frame_size=(width, height))
                scored.append((j_score, p))
            judge_method = "local_deterministic"
            judge_budget_ok = (
                self._check_budget(
                    active_budget,
                    requests_made=requests_made,
                    tiles_processed=tiles_processed,
                    estimated_cost_usd=estimated_cost_usd,
                    start_time=start_time,
                    next_requests=1,
                    next_tiles=len(proposals),
                    next_image_sizes=[(max(32, p.bbox_px[2]), max(32, p.bbox_px[3])) for p in proposals],
                    next_text_tokens=math.ceil(len(query) / 3.0) + 200,
                )
                is None
            )
            if judge_budget_ok and self._ask_pack_fn is not _lazy_default_ask_pack:
                j_assets: dict[str, dict[str, str]] = {}
                j_options: list[str] = []
                for idx, p in enumerate(proposals):
                    j_key = f"cand_{idx}"
                    j_crop_box = compute_zoom_crop_bbox(p.bbox_px, (width, height), pad_ratio=0.35, min_side=32)
                    j_crop = crop_png_bytes(raw_png, j_crop_box, force_stdlib=force_stdlib)
                    if self.min_tile_side > 0:
                        j_crop, _, _ = pad_png_min_size(j_crop, min_side=self.min_tile_side, force_stdlib=force_stdlib)
                    j_dict, _j_wire = _encode_asset(
                        j_crop,
                        wire_format=active_wire_format,
                        jpeg_quality=active_jpeg_quality,
                        force_stdlib=force_stdlib,
                    )
                    j_assets[j_key] = j_dict
                    j_options.append(j_key)
                j_state = {
                    "description": f"GTA1 K={len(proposals)} candidate verification judge for: {query}",
                    "candidates": [
                        {
                            "id": f"cand_{idx}",
                            "bbox_px": list(p.bbox_px),
                            "roi_norm_milli": list(p.roi_norm_milli or (0, 0, 0, 0)),
                            "confidence": p.confidence,
                            "zoom_level": p.zoom_level,
                        }
                        for idx, p in enumerate(proposals)
                    ],
                }
                j_questions = [
                    {
                        "id": "gta1_winner",
                        "type": "choice",
                        "options": j_options,
                        "instructions": f"Select the highest-precision candidate crop matching: {query}.",
                    }
                ]
                remaining_s = max(0.001, active_budget.max_seconds - (time.monotonic() - start_time))
                j_resp = self._call_ask_pack(
                    j_state,
                    j_questions,
                    j_assets,
                    timeout_s=remaining_s,
                    caller_scope=caller_scope,
                    parent_event_id=parent_event_id,
                    conversation_id=conversation_id,
                    capture_provenance=active_provenance,
                )
                requests_made += 1
                self._check_kill_switch()
                j_answers, j_m_name = self._extract_answers_and_model(j_resp)
                if j_m_name is not None:
                    answered_model = j_m_name
                _record_call("gta1_judge", j_resp, j_m_name, list(j_assets.keys()))
                raw_winner = j_answers.get("gta1_winner")
                winner_id = (
                    raw_winner.get("choice") or raw_winner.get("answer")
                    if isinstance(raw_winner, dict)
                    else (str(raw_winner) if raw_winner is not None else None)
                )
                if winner_id in j_options:
                    w_idx = j_options.index(winner_id)
                    scored = [
                        (min(1.0, s + (0.25 if idx == w_idx else 0.0)), p)
                        for idx, (s, p) in enumerate(scored)
                    ]
                    judge_method = "hosted_jev"

            scored.sort(key=lambda pair: (-pair[0], -pair[1].confidence, -pair[1].noul, pair[1].tile_id))
            judged_matches: list[VisualMatch] = []
            seen_ids: set[tuple[str, tuple[int, int, int, int]]] = set()
            for j_score, p in scored:
                seen_ids.add((p.tile_id, p.bbox_px))
                judged_matches.append(
                    VisualMatch(
                        query=p.query,
                        bbox_px=p.bbox_px,
                        bbox_norm=p.bbox_norm,
                        confidence=p.confidence,
                        noul=p.noul,
                        tile_id=p.tile_id,
                        severity=p.severity,
                        label=p.label,
                        roi_norm_milli=p.roi_norm_milli,
                        zoom_level=p.zoom_level,
                        judge_score=round(j_score, 6),
                        judge_method=judge_method,
                        candidate_count=len(proposals),
                    )
                )
            for m in final_matches:
                if (m.tile_id, m.bbox_px) not in seen_ids:
                    judged_matches.append(m)
            final_matches = judged_matches

        abstained = len(final_matches) == 0
        abstain_reason = None if not abstained else (last_abstain_reason or "no_confirmed_matches")

        # Stage 3: Automatic Tier-3 -> Tier-0 compounding write-back
        cache_written = False
        if element_store is not None and not abstained and final_matches and mode == "find":
            top_match = final_matches[0]
            key = element_key or _derive_element_key(query, app_origin, route_pattern)
            attrs_payload = json.dumps(
                {
                    "source": "jev_visual_pyramid",
                    "query": query,
                    "tile_id": top_match.tile_id,
                    "confidence": top_match.confidence,
                    "noul": top_match.noul,
                    "model": answered_model or self.model,
                },
                sort_keys=True,
            )
            locator_payload = {
                "source": "jev_visual_pyramid",
                "bbox_px": list(top_match.bbox_px),
                "bbox_norm": list(top_match.bbox_norm),
                "roi_norm_milli": list(top_match.roi_norm_milli) if top_match.roi_norm_milli else None,
                "zoom_level": top_match.zoom_level,
                "tile_id": top_match.tile_id,
            }
            element_store.upsert(
                app_origin,
                route_pattern,
                key,
                role_tag="visual_target",
                attrs=attrs_payload,
                visible_text=query,
                bbox=top_match.bbox_px,
                viewport_hash=viewport_hash,
                locator=locator_payload,
            )
            cache_written = True

        prune_ratio = (tiles_pruned / tiles_total) if tiles_total > 0 else 0.0
        return VisualPyramidResult(
            matches=final_matches,
            abstained=abstained,
            abstain_reason=abstain_reason,
            tiles_total=tiles_total,
            tiles_pruned=tiles_pruned,
            prune_ratio=prune_ratio,
            requests_made=requests_made,
            latency_ms=(time.monotonic() - start_time) * 1000.0,
            estimated_cost_usd=estimated_cost_usd,
            answered_model=answered_model,
            cache_written=cache_written,
            vision_receipts=vision_receipts,
            image_digests=image_digests,
            call_id=latest_call_id,
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            cost_usd_est=_final_cost_usd_est(),
        )

    def find_target(
        self,
        image_path: bytes | str | Path,
        query: str,
        *,
        element_store: Any | None = None,
        app_origin: str = "local://visual",
        route_pattern: str = "/",
        viewport_hash: str = "",
        dirty_rects: Sequence[tuple[int, int, int, int]] | None = None,
        budget: VisionSearchBudget | None = None,
        element_key: str | None = None,
        coarse_grid: tuple[int, int] | None = None,
        force_stdlib: bool = False,
        raise_on_budget: bool | None = None,
        prev_image: bytes | str | Path | None = None,
        dhash_max_hamming: int = 4,
        caller_scope: str = "cul.visual_qa",
        parent_event_id: str | None = None,
        conversation_id: str | None = None,
        capture_provenance: str | None = None,
        mask_rects: Sequence[Any] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        wire_format: str | None = None,
        jpeg_quality: int | None = None,
    ) -> VisualPyramidResult:
        """Locate ``query`` inside ``image_path`` using the 3-stage visual pyramid."""
        return self._run_pipeline(
            image_path,
            query,
            mode="find",
            dirty_rects=dirty_rects,
            budget=budget,
            coarse_grid=coarse_grid,
            force_stdlib=force_stdlib,
            raise_on_budget=raise_on_budget,
            element_store=element_store,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            element_key=element_key,
            prev_image=prev_image,
            dhash_max_hamming=dhash_max_hamming,
            caller_scope=caller_scope,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            capture_provenance=capture_provenance,
            mask_rects=mask_rects,
            sensitive_regions=sensitive_regions,
            wire_format=wire_format,
            jpeg_quality=jpeg_quality,
        )

    def locate(
        self,
        image_path: bytes | str | Path,
        query: str,
        *,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        **kwargs: Any,
    ) -> VisualPyramidResult:
        """Locate ``query`` inside ``image_path`` with optional ``#000000`` redaction."""
        return self.find_target(
            image_path,
            query,
            sensitive_regions=sensitive_regions,
            **kwargs,
        )

    def inspect_visual_defects(
        self,
        image_path: bytes | str | Path,
        rubric: str,
        *,
        dirty_rects: Sequence[tuple[int, int, int, int]] | None = None,
        budget: VisionSearchBudget | None = None,
        coarse_grid: tuple[int, int] | None = None,
        force_stdlib: bool = False,
        raise_on_budget: bool | None = None,
        prev_image: bytes | str | Path | None = None,
        dhash_max_hamming: int = 4,
        caller_scope: str = "cul.visual_qa",
        parent_event_id: str | None = None,
        conversation_id: str | None = None,
        capture_provenance: str | None = None,
        mask_rects: Sequence[Any] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
        wire_format: str | None = None,
        jpeg_quality: int | None = None,
    ) -> VisualPyramidResult:
        """Inspect ``image_path`` for visual defects described by ``rubric``."""
        return self._run_pipeline(
            image_path,
            rubric,
            mode="defect",
            dirty_rects=dirty_rects,
            budget=budget,
            coarse_grid=coarse_grid,
            force_stdlib=force_stdlib,
            raise_on_budget=raise_on_budget,
            prev_image=prev_image,
            dhash_max_hamming=dhash_max_hamming,
            caller_scope=caller_scope,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            capture_provenance=capture_provenance,
            mask_rects=mask_rects,
            sensitive_regions=sensitive_regions,
            wire_format=wire_format,
            jpeg_quality=jpeg_quality,
        )

    def escalate_changed_rois(
        self,
        image: bytes | str | Path,
        mutated_tiles: Sequence[dict[str, Any] | Any],
        *,
        rubric: str = "Inspect mutated ROI tiles for visual regressions, clipping, or broken layout.",
        paid_budget_usd: float = 0.0,
        allow_tier3_vlm: bool = False,
        confidence_threshold: float = 0.85,
        local_confidence: float = 1.0,
        force_stdlib: bool = False,
        caller_scope: str = "cul.visual_qa",
        parent_event_id: str | None = None,
        conversation_id: str | None = None,
        capture_provenance: str | None = None,
    ) -> dict[str, Any]:
        """Selectively escalate ONLY mutated ROI tiles to Tier-3 VLM when budget-gated.

        Fail-closed on kill switch; returns ``$0.00`` without calling Tier-3 when
        ``mutated_tiles`` is empty, ``paid_budget_usd <= 0``, or ``allow_tier3_vlm`` is False.
        """
        self._check_kill_switch()

        if not allow_tier3_vlm or paid_budget_usd <= 0.0 or not mutated_tiles:
            verdict_hint = "PASS"
            if mutated_tiles and local_confidence < confidence_threshold:
                verdict_hint = "WARN"
            return {
                "escalated": False,
                "rois_evaluated": 0,
                "cost_usd": 0.0,
                "findings": [],
                "verdict_hint": verdict_hint,
            }

        dirty_rects: list[tuple[int, int, int, int]] = []
        for tile in mutated_tiles:
            bbox = tile.get("bbox_px") if isinstance(tile, dict) else getattr(tile, "bbox_px", tile)
            if isinstance(bbox, (tuple, list)) and len(bbox) == 4:
                x, y, w, h = int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3])
                if w > 0 and h > 0:
                    dirty_rects.append((x, y, w, h))

        if not dirty_rects:
            return {
                "escalated": False,
                "rois_evaluated": 0,
                "cost_usd": 0.0,
                "findings": [],
                "verdict_hint": "PASS",
            }

        budget = VisionSearchBudget(
            max_cost_usd=float(paid_budget_usd),
            max_tiles=max(4, len(dirty_rects) * 4),
            max_requests=max(2, len(dirty_rects) * 2),
        )
        result = self.inspect_visual_defects(
            image,
            rubric,
            dirty_rects=dirty_rects,
            budget=budget,
            force_stdlib=force_stdlib,
            raise_on_budget=False,
            caller_scope=caller_scope,
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
        )

        findings = [
            {
                "query": m.query,
                "bbox_px": list(m.bbox_px),
                "confidence": m.confidence,
                "noul": m.noul,
                "tile_id": m.tile_id,
                "severity": m.severity,
                "label": m.label,
            }
            for m in result.matches
        ]

        if findings:
            verdict_hint = "FAIL"
        elif result.abstained:
            verdict_hint = "WARN"
        else:
            verdict_hint = "PASS"

        return {
            "escalated": result.requests_made > 0,
            "rois_evaluated": len(dirty_rects),
            "cost_usd": round(float(result.estimated_cost_usd), 6),
            "findings": findings,
            "verdict_hint": verdict_hint,
        }


# ---------------------------------------------------------------------------
# CulModalityRouter handler factory
# ---------------------------------------------------------------------------


def make_jev_vision_handler(
    pyramid: JevVisualPyramid,
    *,
    element_store: Any | None = None,
    default_image_path: bytes | str | Path | None = None,
    raise_on_budget: bool = True,
    writeback_tier0: bool = True,
) -> Callable[[str, str, str, str, dict[str, Any]], dict[str, Any]]:
    """Build a ``vision_handler`` callable compatible with ``CulModalityRouter``."""

    def _handler(
        query: str,
        app_origin: str,
        route_pattern: str,
        viewport_hash: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        image_path = (
            params.get("image_path")
            or params.get("screenshot_path")
            or default_image_path
        )
        if image_path is None:
            raise ValueError("vision_handler requires image_path or screenshot_path")

        dirty_rects = params.get("dirty_rects")
        budget = params.get("budget")
        element_key = params.get("element_key")
        store = element_store if writeback_tier0 else None

        result = pyramid.find_target(
            image_path,
            query,
            element_store=store,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            dirty_rects=dirty_rects,
            budget=budget,
            element_key=element_key,
            raise_on_budget=raise_on_budget,
        )
        return {
            "matches": [asdict(m) for m in result.matches],
            "bbox": list(result.matches[0].bbox_px) if result.matches else None,
            "abstained": result.abstained,
            "abstain_reason": result.abstain_reason,
            "tiles_total": result.tiles_total,
            "tiles_pruned": result.tiles_pruned,
            "prune_ratio": result.prune_ratio,
            "requests_made": result.requests_made,
            "latency_ms": result.latency_ms,
            "estimated_cost_usd": result.estimated_cost_usd,
            "answered_model": result.answered_model,
            "cache_written": result.cache_written,
        }

    return _handler


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus.cul.jev_vision_pyramid",
        description="Hierarchical Jev Visual Pyramid CLI (dry-run by default).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_find = sub.add_parser("find", help="Find a visual target in a PNG screenshot.")
    p_find.add_argument("--image", required=True, help="Path to PNG image.")
    p_find.add_argument("--query", required=True, help="Target description to locate.")
    p_find.add_argument("--db", default=None, help="Optional ElementStore SQLite path for Tier-0 write-back.")
    p_find.add_argument("--app-origin", default="local://visual")
    p_find.add_argument("--route", default="/")
    p_find.add_argument("--viewport-hash", default="")
    p_find.add_argument("--live", action="store_true", help="Send live Jev API requests (otherwise dry-run).")

    p_inspect = sub.add_parser("inspect", help="Inspect a PNG screenshot for visual defects.")
    p_inspect.add_argument("--image", required=True, help="Path to PNG image.")
    p_inspect.add_argument(
        "--rubric",
        default="layout overlap, clipped text, broken alignment, or visual corruption",
        help="Defect rubric to check.",
    )
    p_inspect.add_argument("--live", action="store_true", help="Send live Jev API requests (otherwise dry-run).")
    return parser


def _classify_cli_error(exc: BaseException) -> str:
    if isinstance(exc, FileNotFoundError):
        return "file_not_found"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, IsADirectoryError):
        return "is_a_directory"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, OSError):
        return "os_error"
    if isinstance(exc, (json.JSONDecodeError, ValueError)):
        return "invalid_input"
    return "runtime_error"


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)

    def _dry_run_ask_pack(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "model": "dry-run",
            "answers": {q["id"]: {"noul": 0.0} for q in questions},
        }

    pyramid = JevVisualPyramid(ask_pack_fn=None if args.live else _dry_run_ask_pack)

    try:
        if args.command == "find":
            store = None
            if args.db:
                from fractalpus.cul.element_store import ElementStore

                store = ElementStore(args.db)
            try:
                result = pyramid.find_target(
                    args.image,
                    args.query,
                    element_store=store,
                    app_origin=args.app_origin,
                    route_pattern=args.route,
                    viewport_hash=args.viewport_hash,
                )
            finally:
                if store is not None:
                    store.close()
        else:
            result = pyramid.inspect_visual_defects(args.image, args.rubric)
    except Exception as exc:
        err_payload = {
            "ok": False,
            "verdict": "FAIL",
            "error": _classify_cli_error(exc),
            "detail": str(exc),
        }
        sys.stdout.write(json.dumps(err_payload) + "\n")
        return 1

    payload = asdict(result)
    payload["dry_run"] = not args.live
    sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    return 0


__all__ = [
    "MAX_BODY_BYTES",
    "DEFAULT_INPUT_USD_PER_MTOK",
    "DEFAULT_OUTPUT_USD_PER_MTOK",
    "ALLOWED_CAPTURE_PROVENANCES",
    "DEFAULT_WIRE_JPEG_QUALITY",
    "BORDERLINE_CONF_LOW",
    "BORDERLINE_CONF_HIGH",
    "DEFAULT_RECURSIVE_ZOOM_LEVELS",
    "DEFAULT_CANDIDATE_JUDGE_K",
    "VisionSearchBudget",
    "VisualMatch",
    "VisualPyramidResult",
    "JevVisualPyramid",
    "make_jev_vision_handler",
    "compute_dhash_64",
    "dhash_hamming_distance",
    "should_short_circuit_frames",
    "compute_iou",
    "nms_matches",
    "normalize_roi_milli",
    "denormalize_roi_milli",
    "scale_bbox_for_dpi",
    "compute_zoom_crop_bbox",
    "is_borderline_confidence",
    "score_proposal_local",
    "generate_candidate_proposals",
    "load_png_rgb",
    "crop_png_bytes",
    "pad_png_min_size",
    "encode_png_rgb",
    "redact_png_regions",
    "generate_overlapping_tiles",
    "project_bbox_to_full_frame",
]

if __name__ == "__main__":
    raise SystemExit(main())
