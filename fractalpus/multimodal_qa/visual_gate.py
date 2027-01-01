"""Pure-stdlib PNG/HTML deterministic visual QA gate with optional hosted-Jev scoring."""

from __future__ import annotations

from collections.abc import Mapping
import colorsys
from html.parser import HTMLParser
import math
from pathlib import Path
import re
import struct
import time
from typing import Any, Callable
import zlib

from .frame_delta_confidence_calibrator import (
    DEFAULT_NOISE_FLOOR_MAD,
    DEFAULT_NOISE_FLOOR_RATIO,
    calibrate_frame_delta_confidence,
)
from .types import (
    HOSTED_JEV_ALLOWED_PROVENANCES,
    QADecision,
    QAStatus,
    VisualQAResult,
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
    validate_capture_provenance,
)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_CHANNELS_BY_COLOR_TYPE: dict[int, int] = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_MAX_SAMPLED_PIXELS = 262_144
_MAX_PNG_UNCOMPRESSED_BYTES = 256 * 1024 * 1024

_NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "green": (0, 128, 0),
    "lime": (0, 255, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
    "aqua": (0, 255, 255),
    "magenta": (255, 0, 255),
    "fuchsia": (255, 0, 255),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "darkgray": (169, 169, 169),
    "darkgrey": (169, 169, 169),
    "dimgray": (105, 105, 105),
    "dimgrey": (105, 105, 105),
    "lightgray": (211, 211, 211),
    "lightgrey": (211, 211, 211),
    "silver": (192, 192, 192),
    "gainsboro": (220, 220, 220),
    "whitesmoke": (245, 245, 245),
    "snow": (255, 250, 250),
    "navy": (0, 0, 128),
    "darkblue": (0, 0, 139),
    "royalblue": (65, 105, 225),
    "skyblue": (135, 206, 235),
    "lightblue": (173, 216, 230),
    "maroon": (128, 0, 0),
    "darkred": (139, 0, 0),
    "crimson": (220, 20, 60),
    "purple": (128, 0, 128),
    "indigo": (75, 0, 130),
    "teal": (0, 128, 128),
    "olive": (128, 128, 0),
    "orange": (255, 165, 0),
    "gold": (255, 215, 0),
    "brown": (165, 42, 42),
    "pink": (255, 192, 203),
    "beige": (245, 245, 220),
    "ivory": (255, 255, 240),
    "slategray": (112, 128, 144),
    "slategrey": (112, 128, 144),
    "charcoal": (54, 69, 79),
}

_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_CSS_FUNC_RE = re.compile(r"^(rgba?|hsla?)\(\s*(.+?)\s*\)$", re.IGNORECASE)
_CSS_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$", re.IGNORECASE)
_CSS_HUE_RE = re.compile(
    r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(deg|rad|grad|turn)?$",
    re.IGNORECASE,
)
_CSS_DECL_RE = re.compile(r"([a-zA-Z-]+)\s*:\s*([^;{}]+)")
_CSS_RULE_RE = re.compile(r"\{([^{}]*)\}")
_FIXED_PX_WIDTH_RE = re.compile(r"(?i)(?:^|[;\s])(min-width|width)\s*:\s*(\d+(?:\.\d+)?)\s*px")
_OVERFLOW_VISIBLE_RE = re.compile(r"(?i)\boverflow(?:-[xy])?\s*:\s*visible\b")
_EXEMPT_INPUT_TYPES = frozenset({"hidden", "submit", "button", "reset", "image"})
_EXCLUDED_VISIBLE_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _srgb_to_linear(channel: float) -> float:
    c = max(0.0, min(1.0, channel))
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _relative_luminance(r: float, g: float, b: float) -> float:
    return (
        0.2126 * _srgb_to_linear(r)
        + 0.7152 * _srgb_to_linear(g)
        + 0.0722 * _srgb_to_linear(b)
    )


def _contrast_ratio(lum_a: float, lum_b: float) -> float:
    hi = max(lum_a, lum_b)
    lo = min(lum_a, lum_b)
    return (hi + 0.05) / (lo + 0.05)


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
        dst_start = y * stride
        if filter_type == 0:
            row = bytearray(raw[src_start : src_start + stride])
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


def _sample_luminances(
    pixels: bytes,
    width: int,
    height: int,
    color_type: int,
    bit_depth: int,
    *,
    palette: list[tuple[int, int, int]] | None = None,
    trns_gray: int | None = None,
    trns_rgb: tuple[int, int, int] | None = None,
    trns_palette: bytes | None = None,
) -> list[float]:
    channels = _PNG_CHANNELS_BY_COLOR_TYPE[color_type]
    bits_per_pixel = channels * bit_depth
    stride = (width * bits_per_pixel + 7) // 8
    sample_bytes = bit_depth // 8
    max_val = 65535.0 if bit_depth == 16 else 255.0
    bpp = channels * sample_bytes if bit_depth >= 8 else 1
    total_pixels = width * height
    step = max(1, int(math.sqrt(total_pixels / _MAX_SAMPLED_PIXELS))) if total_pixels > _MAX_SAMPLED_PIXELS else 1

    luminances: list[float] = []
    unpack_16 = bit_depth == 16
    mask_sub = (1 << bit_depth) - 1 if bit_depth < 8 else 0

    for y in range(0, height, step):
        row_off = y * stride
        for x in range(0, width, step):
            if color_type == 3:
                if palette is None:
                    raise ValueError("missing palette for indexed PNG")
                if bit_depth < 8:
                    bit_off = x * bit_depth
                    byte_val = pixels[row_off + (bit_off // 8)]
                    shift = 8 - bit_depth - (bit_off % 8)
                    idx = (byte_val >> shift) & mask_sub
                else:
                    idx = pixels[row_off + x * bpp]
                if idx >= len(palette):
                    raise ValueError(f"palette index {idx} out of range (size {len(palette)})")
                pr, pg, pb = palette[idx]
                alpha = (trns_palette[idx] / 255.0) if (trns_palette is not None and idx < len(trns_palette)) else 1.0
                r = (pr / 255.0) * alpha + (1.0 - alpha)
                g = (pg / 255.0) * alpha + (1.0 - alpha)
                b = (pb / 255.0) * alpha + (1.0 - alpha)
                luminances.append(_relative_luminance(r, g, b))
                continue

            px_off = row_off + x * bpp
            if unpack_16:
                vals = struct.unpack_from(f">{channels}H", pixels, px_off)
            else:
                vals = tuple(pixels[px_off + c] for c in range(channels))

            if color_type == 0:
                alpha = 0.0 if (trns_gray is not None and vals[0] == trns_gray) else 1.0
                gray = vals[0] / max_val
                r = g = b = gray * alpha + (1.0 - alpha)
            elif color_type == 2:
                alpha = 0.0 if (trns_rgb is not None and vals == trns_rgb) else 1.0
                r = (vals[0] / max_val) * alpha + (1.0 - alpha)
                g = (vals[1] / max_val) * alpha + (1.0 - alpha)
                b = (vals[2] / max_val) * alpha + (1.0 - alpha)
            elif color_type == 4:
                gray, alpha = vals[0] / max_val, vals[1] / max_val
                r = g = b = gray * alpha + (1.0 - alpha)
            else:  # color_type == 6 (RGBA)
                alpha = vals[3] / max_val
                r = (vals[0] / max_val) * alpha + (1.0 - alpha)
                g = (vals[1] / max_val) * alpha + (1.0 - alpha)
                b = (vals[2] / max_val) * alpha + (1.0 - alpha)

            luminances.append(_relative_luminance(r, g, b))
    return luminances


def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * max(0.0, min(1.0, q))
    lo = int(math.floor(idx))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def inspect_png_bytes(
    data: bytes,
    *,
    min_width: int = 16,
    min_height: int = 16,
    min_contrast_ratio: float = 3.0,
    min_variance: float = 1e-4,
) -> dict[str, Any]:
    """Inspect PNG bytes purely with Python stdlib and return deterministic QA metrics."""
    issues: list[str] = []
    checks: dict[str, Any] = {
        "signature_valid": False,
        "dimensions_ok": False,
        "contrast_ok": False,
        "variance_ok": False,
        "not_blank": False,
    }

    if (
        not _is_finite_number(min_width)
        or min_width < 0
        or not _is_finite_number(min_height)
        or min_height < 0
        or not _is_finite_number(min_contrast_ratio)
        or min_contrast_ratio <= 0
        or not _is_finite_number(min_variance)
        or min_variance < 0
    ):
        issues.append("invalid_visual_threshold")
        return {
            "ok": False,
            "dimensions": None,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": None,
            "bit_depth": None,
            "issues": issues,
            "checks": checks,
        }

    if not isinstance(data, (bytes, bytearray)) or not data.startswith(_PNG_SIGNATURE):
        issues.append("invalid_png_signature")
        return {
            "ok": False,
            "dimensions": None,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": None,
            "bit_depth": None,
            "issues": issues,
            "checks": checks,
        }

    checks["signature_valid"] = True
    pos = len(_PNG_SIGNATURE)
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    plte_data: bytes | None = None
    trns_data: bytes | None = None
    duplicate_plte = False
    duplicate_trns = False
    idat_parts: list[bytes] = []
    data_len = len(data)

    while pos + 8 <= data_len:
        length = struct.unpack_from(">I", data, pos)[0]
        chunk_type = bytes(data[pos + 4 : pos + 8])
        chunk_start = pos + 8
        chunk_end = chunk_start + length
        next_pos = chunk_end + 4  # skip CRC
        if chunk_end > data_len:
            issues.append("truncated_png_chunk")
            break
        chunk_data = bytes(data[chunk_start:chunk_end])
        if chunk_type == b"IHDR":
            if length != 13:
                issues.append("invalid_png_ihdr_length")
                break
            ihdr = struct.unpack(">IIBBBBB", chunk_data)
        elif chunk_type == b"PLTE":
            if plte_data is not None:
                duplicate_plte = True
            else:
                plte_data = chunk_data
        elif chunk_type == b"tRNS":
            if trns_data is not None:
                duplicate_trns = True
            else:
                trns_data = chunk_data
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break
        pos = next_pos

    if ihdr is None:
        issues.append("missing_png_ihdr")
        return {
            "ok": False,
            "dimensions": None,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": None,
            "bit_depth": None,
            "issues": issues,
            "checks": checks,
        }

    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    dimensions = (int(width), int(height))
    dims_ok = width >= min_width and height >= min_height and width > 0 and height > 0
    checks["dimensions_ok"] = dims_ok
    if not dims_ok:
        issues.append("dimensions_below_minimum")

    if compression != 0 or filter_method != 0:
        issues.append("unsupported_png_encoding")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    if interlace != 0:
        issues.append("unsupported_png_interlace")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    if color_type not in _PNG_CHANNELS_BY_COLOR_TYPE:
        issues.append(f"unsupported_png_color_type_{color_type}")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    valid_bit_depths = (1, 2, 4, 8) if color_type == 3 else (8, 16)
    if bit_depth not in valid_bit_depths:
        issues.append(f"unsupported_png_bit_depth_{bit_depth}")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    palette: list[tuple[int, int, int]] | None = None
    trns_gray: int | None = None
    trns_rgb: tuple[int, int, int] | None = None
    trns_palette: bytes | None = None

    if duplicate_plte:
        issues.append("invalid_png_plte")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    if duplicate_trns:
        issues.append("invalid_png_trns")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    if color_type == 3:
        if plte_data is None:
            issues.append("missing_png_plte")
            return {
                "ok": False,
                "dimensions": dimensions,
                "contrast_ratio": None,
                "luminance_variance": None,
                "luminance_min": None,
                "luminance_max": None,
                "is_blank": None,
                "color_type": color_type,
                "bit_depth": bit_depth,
                "issues": issues,
                "checks": checks,
            }
        if len(plte_data) == 0 or len(plte_data) > 768 or (len(plte_data) % 3) != 0:
            issues.append("invalid_png_plte")
            return {
                "ok": False,
                "dimensions": dimensions,
                "contrast_ratio": None,
                "luminance_variance": None,
                "luminance_min": None,
                "luminance_max": None,
                "is_blank": None,
                "color_type": color_type,
                "bit_depth": bit_depth,
                "issues": issues,
                "checks": checks,
            }
        palette = [
            (plte_data[i], plte_data[i + 1], plte_data[i + 2])
            for i in range(0, len(plte_data), 3)
        ]
        if trns_data is not None:
            if len(trns_data) > len(palette):
                issues.append("invalid_png_trns")
                return {
                    "ok": False,
                    "dimensions": dimensions,
                    "contrast_ratio": None,
                    "luminance_variance": None,
                    "luminance_min": None,
                    "luminance_max": None,
                    "is_blank": None,
                    "color_type": color_type,
                    "bit_depth": bit_depth,
                    "issues": issues,
                    "checks": checks,
                }
            trns_palette = trns_data
    elif trns_data is not None:
        if color_type == 0:
            if len(trns_data) != 2:
                issues.append("invalid_png_trns")
                return {
                    "ok": False,
                    "dimensions": dimensions,
                    "contrast_ratio": None,
                    "luminance_variance": None,
                    "luminance_min": None,
                    "luminance_max": None,
                    "is_blank": None,
                    "color_type": color_type,
                    "bit_depth": bit_depth,
                    "issues": issues,
                    "checks": checks,
                }
            trns_gray = struct.unpack(">H", trns_data)[0]
        elif color_type == 2:
            if len(trns_data) != 6:
                issues.append("invalid_png_trns")
                return {
                    "ok": False,
                    "dimensions": dimensions,
                    "contrast_ratio": None,
                    "luminance_variance": None,
                    "luminance_min": None,
                    "luminance_max": None,
                    "is_blank": None,
                    "color_type": color_type,
                    "bit_depth": bit_depth,
                    "issues": issues,
                    "checks": checks,
                }
            trns_rgb = struct.unpack(">HHH", trns_data)
        else:  # color_type in (4, 6): tRNS is prohibited by PNG spec
            issues.append("invalid_png_trns")
            return {
                "ok": False,
                "dimensions": dimensions,
                "contrast_ratio": None,
                "luminance_variance": None,
                "luminance_min": None,
                "luminance_max": None,
                "is_blank": None,
                "color_type": color_type,
                "bit_depth": bit_depth,
                "issues": issues,
                "checks": checks,
            }

    if not idat_parts:
        issues.append("missing_png_idat")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    channels = _PNG_CHANNELS_BY_COLOR_TYPE[color_type]
    bits_per_pixel = channels * bit_depth
    bpp = channels * (bit_depth // 8) if bit_depth >= 8 else 1
    stride = (width * bits_per_pixel + 7) // 8
    expected_bytes = height * (1 + stride)
    if width <= 0 or height <= 0 or expected_bytes > _MAX_PNG_UNCOMPRESSED_BYTES:
        issues.append("png_dimensions_exceed_safety_limit")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    try:
        decompressor = zlib.decompressobj()
        decompressed = decompressor.decompress(b"".join(idat_parts), expected_bytes + 1)
    except zlib.error:
        issues.append("corrupt_png_idat")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    if len(decompressed) > expected_bytes or decompressor.unconsumed_tail:
        issues.append("png_decompressed_size_exceeds_expected")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    try:
        pixels = _unfilter_scanlines(decompressed, height, stride, bpp)
    except ValueError as exc:
        issues.append(f"png_scanline_error:{exc}")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    try:
        luminances = _sample_luminances(
            pixels,
            width,
            height,
            color_type,
            bit_depth,
            palette=palette,
            trns_gray=trns_gray,
            trns_rgb=trns_rgb,
            trns_palette=trns_palette,
        )
    except ValueError as exc:
        issues.append(f"invalid_png_palette_index:{exc}")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": None,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }
    if not luminances:
        issues.append("empty_png_pixels")
        return {
            "ok": False,
            "dimensions": dimensions,
            "contrast_ratio": None,
            "luminance_variance": None,
            "luminance_min": None,
            "luminance_max": None,
            "is_blank": True,
            "color_type": color_type,
            "bit_depth": bit_depth,
            "issues": issues,
            "checks": checks,
        }

    sorted_lum = sorted(luminances)
    lum_min = sorted_lum[0]
    lum_max = sorted_lum[-1]
    lum_p05 = _percentile(sorted_lum, 0.05)
    lum_p95 = _percentile(sorted_lum, 0.95)
    mean_lum = sum(luminances) / len(luminances)
    variance = sum((l - mean_lum) ** 2 for l in luminances) / len(luminances)
    contrast = _contrast_ratio(lum_max, lum_min)
    is_blank = variance < min_variance
    contrast_ok = contrast >= min_contrast_ratio
    variance_ok = not is_blank

    checks["contrast_ok"] = contrast_ok
    checks["variance_ok"] = variance_ok
    checks["not_blank"] = not is_blank
    checks["luminance_p05"] = round(lum_p05, 6)
    checks["luminance_p95"] = round(lum_p95, 6)
    checks["sampled_pixels"] = len(luminances)

    if is_blank:
        issues.append("blank_or_uniform_image")
    if not contrast_ok:
        issues.append("low_contrast")

    return {
        "ok": len(issues) == 0,
        "dimensions": dimensions,
        "contrast_ratio": round(contrast, 4),
        "luminance_variance": round(variance, 8),
        "luminance_min": round(lum_min, 6),
        "luminance_max": round(lum_max, 6),
        "is_blank": is_blank,
        "color_type": color_type,
        "bit_depth": bit_depth,
        "issues": issues,
        "checks": checks,
    }


def _parse_css_alpha(token: str) -> float | None:
    t = token.strip()
    if not t:
        return None
    is_pct = t.endswith("%")
    num_str = t[:-1].strip() if is_pct else t
    if not _CSS_NUM_RE.match(num_str):
        return None
    try:
        val = float(num_str)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    if is_pct:
        val /= 100.0
    return max(0.0, min(1.0, val))


def _parse_css_rgb_channel(token: str) -> float | None:
    t = token.strip()
    if not t:
        return None
    is_pct = t.endswith("%")
    num_str = t[:-1].strip() if is_pct else t
    if not _CSS_NUM_RE.match(num_str):
        return None
    try:
        val = float(num_str)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    if is_pct:
        val = val * 255.0 / 100.0
    return max(0.0, min(255.0, val))


def _parse_css_percent(token: str) -> float | None:
    t = token.strip()
    if not t.endswith("%"):
        return None
    num_str = t[:-1].strip()
    if not _CSS_NUM_RE.match(num_str):
        return None
    try:
        val = float(num_str)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(100.0, val)) / 100.0


def _parse_css_hue_degrees(token: str) -> float | None:
    m = _CSS_HUE_RE.match(token.strip())
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    unit = (m.group(2) or "deg").lower()
    if unit == "rad":
        deg = math.degrees(val)
    elif unit == "grad":
        deg = val * 0.9
    elif unit == "turn":
        deg = val * 360.0
    else:
        deg = val
    return deg % 360.0


def _split_css_func_args(body: str) -> tuple[list[str], str | None] | None:
    if "," in body:
        if "/" in body:
            return None
        parts = [p.strip() for p in body.split(",")]
        if len(parts) == 3:
            return parts, None
        if len(parts) == 4:
            return parts[:3], parts[3]
        return None
    if "/" in body:
        halves = body.split("/")
        if len(halves) != 2:
            return None
        main_parts = halves[0].split()
        alpha_part = halves[1].strip()
        if len(main_parts) != 3 or not alpha_part:
            return None
        return main_parts, alpha_part
    main_parts = body.split()
    if len(main_parts) != 3:
        return None
    return main_parts, None


def _parse_css_color(value: str) -> tuple[float, float, float, float] | None:
    token = value.strip().lower()
    if not token:
        return None
    # Strip trailing !important if present
    token = re.sub(r"\s*!important\s*$", "", token).strip()
    if token == "transparent":
        return (0.0, 0.0, 0.0, 0.0)
    if token in _NAMED_COLORS:
        r, g, b = _NAMED_COLORS[token]
        return (float(r), float(g), float(b), 1.0)
    hex_match = _HEX_COLOR_RE.match(token)
    if hex_match:
        h = hex_match.group(1)
        if len(h) == 4:
            return (
                float(int(h[0] * 2, 16)),
                float(int(h[1] * 2, 16)),
                float(int(h[2] * 2, 16)),
                int(h[3] * 2, 16) / 255.0,
            )
        if len(h) == 3:
            return (
                float(int(h[0] * 2, 16)),
                float(int(h[1] * 2, 16)),
                float(int(h[2] * 2, 16)),
                1.0,
            )
        if len(h) == 8:
            return (
                float(int(h[0:2], 16)),
                float(int(h[2:4], 16)),
                float(int(h[4:6], 16)),
                int(h[6:8], 16) / 255.0,
            )
        return (
            float(int(h[0:2], 16)),
            float(int(h[2:4], 16)),
            float(int(h[4:6], 16)),
            1.0,
        )
    func_match = _CSS_FUNC_RE.match(token)
    if func_match:
        func_name = func_match.group(1).lower()
        split_args = _split_css_func_args(func_match.group(2))
        if split_args is None:
            return None
        args, alpha_token = split_args
        if alpha_token is None:
            alpha = 1.0
        else:
            parsed_alpha = _parse_css_alpha(alpha_token)
            if parsed_alpha is None:
                return None
            alpha = parsed_alpha
        if func_name in ("rgb", "rgba"):
            r = _parse_css_rgb_channel(args[0])
            g = _parse_css_rgb_channel(args[1])
            b = _parse_css_rgb_channel(args[2])
            if r is None or g is None or b is None:
                return None
            return (r, g, b, alpha)
        # hsl / hsla
        h_deg = _parse_css_hue_degrees(args[0])
        sat = _parse_css_percent(args[1])
        lig = _parse_css_percent(args[2])
        if h_deg is None or sat is None or lig is None:
            return None
        rf, gf, bf = colorsys.hls_to_rgb(h_deg / 360.0, lig, sat)
        return (rf * 255.0, gf * 255.0, bf * 255.0, alpha)
    return None


def _composite_over(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float],
) -> tuple[float, float, float]:
    alpha = max(0.0, min(1.0, fg[3]))
    inv_alpha = 1.0 - alpha
    return (
        fg[0] * alpha + bg[0] * inv_alpha,
        fg[1] * alpha + bg[1] * inv_alpha,
        fg[2] * alpha + bg[2] * inv_alpha,
    )


def _parse_style_declarations(style_text: str) -> dict[str, str]:
    decls: dict[str, str] = {}
    for prop, val in _CSS_DECL_RE.findall(style_text):
        decls[prop.strip().lower()] = val.strip()
    return decls


def _inspect_css_block(
    style_text: str,
    *,
    contrast_ratios: list[float],
    overflow_risks: list[str],
) -> None:
    decls = _parse_style_declarations(style_text)
    fg_raw = decls.get("color")
    bg_raw = decls.get("background-color")
    if bg_raw is None and "background" in decls:
        bg_candidate = decls["background"]
        if len(bg_candidate.split()) == 1 or _parse_css_color(bg_candidate) is not None:
            bg_raw = bg_candidate
    if fg_raw and bg_raw:
        fg = _parse_css_color(fg_raw)
        bg = _parse_css_color(bg_raw)
        if fg is not None and bg is not None:
            bg_eff = _composite_over(bg, (255.0, 255.0, 255.0))
            fg_eff = _composite_over(fg, bg_eff)
            fg_lum = _relative_luminance(fg_eff[0] / 255.0, fg_eff[1] / 255.0, fg_eff[2] / 255.0)
            bg_lum = _relative_luminance(bg_eff[0] / 255.0, bg_eff[1] / 255.0, bg_eff[2] / 255.0)
            contrast_ratios.append(_contrast_ratio(fg_lum, bg_lum))

    has_huge_fixed = False
    for prop, px_str in _FIXED_PX_WIDTH_RE.findall(style_text):
        px = float(px_str)
        prop_l = prop.lower()
        if (prop_l == "width" and px > 2000.0) or (prop_l == "min-width" and px >= 1920.0):
            has_huge_fixed = True
            overflow_risks.append(f"{prop_l}:{int(px) if px.is_integer() else px}px")
    if has_huge_fixed and _OVERFLOW_VISIBLE_RE.search(style_text):
        overflow_risks.append("overflow_visible_fixed_width")


class _HTMLQAInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_html_lang = False
        self.has_viewport = False
        self.in_title = False
        self.title_parts: list[str] = []
        self.in_style = False
        self.style_parts: list[str] = []
        self.in_head = False
        self.saw_body_tag = False
        self.in_body = False
        self.excluded_text_depth = 0
        self.body_text_parts: list[str] = []
        self.images_total = 0
        self.images_missing_alt = 0
        self.label_for_ids: set[str] = set()
        self.label_depth = 0
        self.inputs: list[dict[str, str]] = []
        self.inline_styles: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map: dict[str, str] = {}
        for key, val in attrs:
            key_l = key.lower()
            attr_map[key_l] = "" if val is None else val

        if "style" in attr_map and attr_map["style"].strip():
            self.inline_styles.append(attr_map["style"])

        if tag_l in _EXCLUDED_VISIBLE_TEXT_TAGS:
            self.excluded_text_depth += 1

        if tag_l == "html":
            if attr_map.get("lang", "").strip():
                self.has_html_lang = True
        elif tag_l == "head":
            self.in_head = True
        elif tag_l == "body":
            self.in_head = False
            self.saw_body_tag = True
            self.in_body = True
        elif tag_l == "meta":
            if (
                attr_map.get("name", "").strip().lower() == "viewport"
                and attr_map.get("content", "").strip()
            ):
                self.has_viewport = True
        elif tag_l == "title":
            self.in_title = True
        elif tag_l == "style":
            self.in_style = True
        elif tag_l == "img":
            self.images_total += 1
            if "alt" not in attr_map:
                self.images_missing_alt += 1
        elif tag_l == "label":
            self.label_depth += 1
            target = attr_map.get("for", "").strip()
            if target:
                self.label_for_ids.add(target)
        elif tag_l == "input":
            input_type = attr_map.get("type", "text").strip().lower()
            if input_type not in _EXEMPT_INPUT_TYPES:
                self.inputs.append(
                    {
                        "id": attr_map.get("id", "").strip(),
                        "aria-label": attr_map.get("aria-label", "").strip(),
                        "aria-labelledby": attr_map.get("aria-labelledby", "").strip(),
                        "title": attr_map.get("title", "").strip(),
                        "wrapped_in_label": "1" if self.label_depth > 0 else "",
                    }
                )

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _EXCLUDED_VISIBLE_TEXT_TAGS and self.excluded_text_depth > 0:
            self.excluded_text_depth -= 1
        if tag_l == "head":
            self.in_head = False
        elif tag_l == "body":
            self.in_body = False
        elif tag_l == "title":
            self.in_title = False
        elif tag_l == "style":
            self.in_style = False
        elif tag_l == "label" and self.label_depth > 0:
            self.label_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)
        elif self.in_style:
            self.style_parts.append(data)
        if (
            self.excluded_text_depth == 0
            and not self.in_title
            and not self.in_style
            and (self.in_body if self.saw_body_tag else not self.in_head)
        ):
            self.body_text_parts.append(data)


def inspect_html_text(html_text: str, *, min_contrast_ratio: float = 4.5) -> dict[str, Any]:
    """Inspect HTML text purely with Python stdlib for accessibility, layout, and contrast."""
    if not _is_finite_number(min_contrast_ratio) or min_contrast_ratio <= 0:
        return {
            "ok": False,
            "contrast_ratio": None,
            "is_blank": None,
            "issues": ["invalid_contrast_threshold"],
            "checks": {"contrast_ok": False},
        }

    parser = _HTMLQAInspector()
    parser.feed(html_text or "")
    parser.close()

    title_text = "".join(parser.title_parts).strip()
    has_title = bool(title_text)
    visible_body_text = " ".join("".join(parser.body_text_parts).split())
    has_visible_body = bool(visible_body_text)

    unlabeled_inputs = 0
    for inp in parser.inputs:
        labeled = bool(
            inp["aria-label"]
            or inp["aria-labelledby"]
            or inp["title"]
            or inp["wrapped_in_label"]
            or (inp["id"] and inp["id"] in parser.label_for_ids)
        )
        if not labeled:
            unlabeled_inputs += 1

    contrast_ratios: list[float] = []
    overflow_risks: list[str] = []

    for style_attr in parser.inline_styles:
        _inspect_css_block(
            style_attr,
            contrast_ratios=contrast_ratios,
            overflow_risks=overflow_risks,
        )

    style_blob = "\n".join(parser.style_parts)
    if style_blob:
        for rule_body in _CSS_RULE_RE.findall(style_blob):
            _inspect_css_block(
                rule_body,
                contrast_ratios=contrast_ratios,
                overflow_risks=overflow_risks,
            )

    min_found_contrast = min(contrast_ratios) if contrast_ratios else None
    contrast_ok = True if min_found_contrast is None else (min_found_contrast >= min_contrast_ratio)
    has_overflow_visible = "overflow_visible_fixed_width" in overflow_risks
    has_fixed_width_overflow = any(r != "overflow_visible_fixed_width" for r in overflow_risks)

    issues: list[str] = []
    if not parser.has_viewport:
        issues.append("missing_viewport_meta")
    if not has_title:
        issues.append("missing_title")
    if not parser.has_html_lang:
        issues.append("missing_html_lang")
    if not has_visible_body:
        issues.append("empty_visible_body")
    if parser.images_missing_alt > 0:
        issues.append("img_missing_alt")
    if unlabeled_inputs > 0:
        issues.append("unlabeled_form_input")
    if has_fixed_width_overflow:
        issues.append("overflow_risk_fixed_width")
    if has_overflow_visible:
        issues.append("overflow_visible_fixed_width")
    if not contrast_ok:
        issues.append("low_contrast")

    checks: dict[str, Any] = {
        "has_viewport": parser.has_viewport,
        "has_title": has_title,
        "has_html_lang": parser.has_html_lang,
        "visible_body_chars": len(visible_body_text),
        "is_blank": not has_visible_body,
        "not_blank": has_visible_body,
        "images_total": parser.images_total,
        "images_missing_alt": parser.images_missing_alt,
        "inputs_total": len(parser.inputs),
        "unlabeled_inputs": unlabeled_inputs,
        "overflow_risks": list(overflow_risks),
        "contrast_pairs_checked": len(contrast_ratios),
        "contrast_ok": contrast_ok,
    }

    return {
        "ok": len(issues) == 0,
        "contrast_ratio": round(min_found_contrast, 4) if min_found_contrast is not None else None,
        "is_blank": not has_visible_body,
        "issues": issues,
        "checks": checks,
    }


def _detect_asset_type(path: Path, raw: bytes) -> str:
    if raw.startswith(_PNG_SIGNATURE) or path.suffix.lower() == ".png":
        return "png"
    if path.suffix.lower() in {".html", ".htm"}:
        return "html"
    head = raw[:256].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        return "html"
    return "unknown"


def _extract_decision_and_confidence(
    answer: Mapping[str, Any] | None,
) -> tuple[QADecision | None, float | None]:
    if not isinstance(answer, Mapping):
        return None, None

    decision: QADecision | None = None
    primary_confidence: float | None = None
    fallback_confidence: float | None = None

    raw_triage = answer.get("triage_decision")
    if isinstance(raw_triage, Mapping):
        choice = str(raw_triage.get("choice") or raw_triage.get("value") or "").strip().lower()
        if choice in ("act", "escalate", "hold"):
            decision = choice  # type: ignore[assignment]
        for key in ("confidence", "p", "probability"):
            val = raw_triage.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                primary_confidence = max(0.0, min(1.0, float(val)))
                break
    elif isinstance(raw_triage, str):
        choice = raw_triage.strip().lower()
        if choice in ("act", "escalate", "hold"):
            decision = choice  # type: ignore[assignment]

    if decision is None:
        raw_dec = answer.get("decision")
        if isinstance(raw_dec, str) and raw_dec.strip().lower() in ("act", "escalate", "hold"):
            decision = raw_dec.strip().lower()  # type: ignore[assignment]

    raw_conf = answer.get("confidence")
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool) and math.isfinite(raw_conf):
        c_val = max(0.0, min(1.0, float(raw_conf)))
        primary_confidence = c_val if primary_confidence is None else min(primary_confidence, c_val)

    raw_noul = answer.get("visual_pass")
    if isinstance(raw_noul, Mapping):
        noul_conf = raw_noul.get("confidence")
        if isinstance(noul_conf, (int, float)) and not isinstance(noul_conf, bool) and math.isfinite(noul_conf):
            c_val = max(0.0, min(1.0, float(noul_conf)))
            if primary_confidence is None:
                primary_confidence = c_val
        for key in ("noul", "p", "probability", "value"):
            val = raw_noul.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                p = max(0.0, min(1.0, float(val)))
                if fallback_confidence is None:
                    fallback_confidence = max(p, 1.0 - p)
                if decision is None:
                    decision = "act" if p >= 0.7 else ("hold" if p <= 0.3 else "escalate")
                break
    elif isinstance(raw_noul, (int, float)) and not isinstance(raw_noul, bool) and math.isfinite(raw_noul):
        p = max(0.0, min(1.0, float(raw_noul)))
        if fallback_confidence is None:
            fallback_confidence = max(p, 1.0 - p)
        if decision is None:
            decision = "act" if p >= 0.7 else ("hold" if p <= 0.3 else "escalate")

    raw_score = answer.get("visual_quality")
    if isinstance(raw_score, Mapping):
        score_conf = raw_score.get("confidence")
        if isinstance(score_conf, (int, float)) and not isinstance(score_conf, bool) and math.isfinite(score_conf):
            c_val = max(0.0, min(1.0, float(score_conf)))
            if primary_confidence is None:
                primary_confidence = c_val

    final_conf = primary_confidence if primary_confidence is not None else fallback_confidence
    return decision, final_conf


def _parse_jev_envelope(raw_resp: Any) -> dict[str, Any]:
    if isinstance(raw_resp, Mapping):
        return {
            "status": str(raw_resp.get("status") or "unavailable"),
            "answer": raw_resp.get("answer"),
            "model": raw_resp.get("answered_model") or raw_resp.get("requested_model") or raw_resp.get("model"),
            "call_id": raw_resp.get("call_id"),
            "error": raw_resp.get("error_code") or raw_resp.get("fallback_reason") or raw_resp.get("error"),
        }
    return {
        "status": str(getattr(raw_resp, "status", "unavailable")),
        "answer": getattr(raw_resp, "answer", None),
        "model": getattr(raw_resp, "answered_model", None) or getattr(raw_resp, "requested_model", None),
        "call_id": getattr(raw_resp, "call_id", None),
        "error": getattr(raw_resp, "error_code", None) or getattr(raw_resp, "fallback_reason", None),
    }


def _decision_to_status(decision: QADecision, det_ok: bool) -> QAStatus:
    if not det_ok and decision == "act":
        return "FAIL"
    if decision == "act":
        return "PASS"
    if decision == "escalate":
        return "ESCALATE"
    return "HOLD"


def evaluate_visual_qa(
    path: str | Path,
    *,
    provenance: str = "synthetic_render",
    enable_jev: bool = False,
    jev_caller: Callable[..., Any] | None = None,
    jev_confidence_threshold: float = 0.70,
    jev_model: str | None = None,
    min_width: int = 16,
    min_height: int = 16,
    min_contrast_ratio: float | None = None,
    min_variance: float = 1e-4,
    prompt: str | None = None,
) -> VisualQAResult:
    """Evaluate a PNG or HTML visual asset with Hard Privacy Rail and optional hosted Jev."""
    t0 = time.monotonic()

    # Enforce Hard Privacy Rail FIRST before any disk I/O or Jev egress.
    prov = validate_capture_provenance(provenance)
    assert_privacy_safe_path(path)
    asset_path = Path(path)
    safe_ref = scrub_local_path(str(asset_path))
    safe_asset_key = scrub_local_path(asset_path.name) or "asset"

    if not asset_path.is_file():
        return VisualQAResult(
            status="FAIL",
            decision="hold",
            asset_type="unknown",
            provenance=prov,
            checks={"exists": False},
            contrast_ratio=None,
            dimensions=None,
            jev_used=False,
            jev_provenance="not_requested",
            jev_confidence=None,
            issues=("asset_not_found",),
            summary=f"Visual asset not found: {safe_ref}",
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )

    try:
        raw_bytes = asset_path.read_bytes()
    except OSError as exc:
        err_msg = scrub_local_path(str(exc))
        return VisualQAResult(
            status="FAIL",
            decision="hold",
            asset_type="unknown",
            provenance=prov,
            checks={"exists": True, "readable": False},
            contrast_ratio=None,
            dimensions=None,
            jev_used=False,
            jev_provenance="not_requested",
            jev_confidence=None,
            issues=("asset_read_error",),
            summary=f"Unable to read visual asset {safe_ref}: {err_msg}",
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )

    if len(raw_bytes) == 0:
        return VisualQAResult(
            status="FAIL",
            decision="hold",
            asset_type="unknown",
            provenance=prov,
            checks={"exists": True, "readable": True, "empty": True},
            contrast_ratio=None,
            dimensions=None,
            jev_used=False,
            jev_provenance="not_requested",
            jev_confidence=None,
            issues=("empty_asset_file",),
            summary=f"Visual asset is empty: {safe_ref}",
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )

    asset_type = _detect_asset_type(asset_path, raw_bytes)
    if asset_type == "png":
        eff_contrast = 3.0 if min_contrast_ratio is None else min_contrast_ratio
        det = inspect_png_bytes(
            raw_bytes,
            min_width=min_width,
            min_height=min_height,
            min_contrast_ratio=eff_contrast,
            min_variance=min_variance,
        )
        dimensions = det.get("dimensions")
    elif asset_type == "html":
        eff_contrast = 4.5 if min_contrast_ratio is None else min_contrast_ratio
        html_text = raw_bytes.decode("utf-8", errors="replace")
        det = inspect_html_text(html_text, min_contrast_ratio=eff_contrast)
        dimensions = None
    else:
        return VisualQAResult(
            status="FAIL",
            decision="hold",
            asset_type="unknown",
            provenance=prov,
            checks={"supported_asset_type": False},
            contrast_ratio=None,
            dimensions=None,
            jev_used=False,
            jev_provenance="not_requested",
            jev_confidence=None,
            issues=("unsupported_asset_type",),
            summary=f"Unsupported visual asset type for {safe_ref}",
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )

    det_ok = bool(det.get("ok"))
    issues = list(det.get("issues") or [])
    checks = scrub_value(dict(det.get("checks") or {}))
    contrast_ratio = det.get("contrast_ratio")

    if not enable_jev:
        status: QAStatus = "PASS" if det_ok else "FAIL"
        decision: QADecision = "act" if det_ok else "hold"
        summary = (
            f"Deterministic {asset_type.upper()} visual QA passed for {safe_ref}."
            if det_ok
            else f"Deterministic {asset_type.upper()} visual QA failed for {safe_ref}: {', '.join(issues)}"
        )
        return VisualQAResult(
            status=status,
            decision=decision,
            asset_type=asset_type,
            provenance=prov,
            checks=checks,
            contrast_ratio=contrast_ratio,
            dimensions=dimensions,
            jev_used=False,
            jev_provenance="not_requested",
            jev_confidence=None,
            issues=tuple(scrub_local_path(i) for i in issues),
            summary=scrub_local_path(summary),
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )

    # Hard Privacy Rail: block hosted-Jev egress for local_ephemeral_only captures.
    if prov not in HOSTED_JEV_ALLOWED_PROVENANCES:
        issues.append("jev_egress_blocked_local_ephemeral_only")
        summary = (
            f"Hosted Jev egress blocked for provenance={prov!r} on {safe_ref}; "
            "returning fail-closed HOLD."
        )
        return VisualQAResult(
            status="HOLD",
            decision="hold",
            asset_type=asset_type,
            provenance=prov,
            checks=checks,
            contrast_ratio=contrast_ratio,
            dimensions=dimensions,
            jev_used=False,
            jev_provenance="hosted_jev_blocked",
            jev_confidence=None,
            issues=tuple(scrub_local_path(i) for i in issues),
            summary=scrub_local_path(summary),
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )

    # Fail-closed guard against NaN/Inf/out-of-range jev_confidence_threshold.
    threshold_valid = (
        not isinstance(jev_confidence_threshold, bool)
        and isinstance(jev_confidence_threshold, (int, float))
        and math.isfinite(float(jev_confidence_threshold))
        and 0.0 <= float(jev_confidence_threshold) <= 1.0
    )
    if not threshold_valid:
        issues.append("invalid_jev_confidence_threshold")
        summary = (
            f"Invalid jev_confidence_threshold ({jev_confidence_threshold!r}) for {safe_ref}; "
            "returning fail-closed HOLD."
        )
        return VisualQAResult(
            status="HOLD",
            decision="hold",
            asset_type=asset_type,
            provenance=prov,
            checks=checks,
            contrast_ratio=contrast_ratio,
            dimensions=dimensions,
            jev_used=False,
            jev_provenance="hosted_jev_unavailable",
            jev_confidence=None,
            issues=tuple(scrub_local_path(i) for i in issues),
            summary=scrub_local_path(summary),
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
        )
    eff_threshold = float(jev_confidence_threshold)

    metadata_only_html = asset_type == "html"
    if metadata_only_html:
        checks["visual_confirmation_mode"] = "metadata_only"
        checks["rendered_image_attached"] = False
    else:
        checks["visual_confirmation_mode"] = "rendered_image"
        checks["rendered_image_attached"] = True

    if isinstance(prompt, str) and prompt.strip():
        eff_prompt = scrub_local_path(prompt.strip())
    elif metadata_only_html:
        eff_prompt = (
            "Review this HTML asset metadata and deterministic checks only (no rendered image attached); "
            "flag any structural, accessibility, contrast, or blank-content concerns."
        )
    else:
        eff_prompt = f"Evaluate whether this {asset_type.upper()} visual asset is legible, properly laid out, and free of defects."
    state = scrub_value(
        {
            "task": "multimodal_visual_qa",
            "asset_type": asset_type,
            "asset_ref": safe_ref,
            "provenance": prov,
            "visual_confirmation_mode": "metadata_only" if metadata_only_html else "rendered_image",
            "rendered_image_attached": not metadata_only_html,
            "deterministic_ok": det_ok,
            "deterministic_issues": list(issues),
            "contrast_ratio": contrast_ratio,
            "dimensions": list(dimensions) if dimensions is not None else None,
            "checks": checks,
            "prompt": eff_prompt,
        }
    )
    questions: list[dict[str, Any]] = [
        {"id": "visual_pass", "type": "noul", "instructions": eff_prompt},
        {
            "id": "visual_quality",
            "type": "score",
            "instructions": "Rate overall visual legibility, contrast, and layout quality from 0.0 to 1.0.",
        },
        {
            "id": "triage_decision",
            "type": "choice",
            "instructions": "Choose QA disposition based on the visual evidence and deterministic checks.",
            "criteria": {
                "act": "Asset is legible, high-contrast, and passes visual QA.",
                "escalate": "Asset shows ambiguous or borderline quality requiring review.",
                "hold": "Asset has clear defects, blank content, or failed critical checks.",
            },
        },
    ]
    if asset_type == "png":
        questions.append(
            {
                "id": "primary_region",
                "type": "box",
                "instructions": "Locate the primary visible UI or content region in the image.",
            }
        )

    # Map allowed multimodal_qa provenances to jev_cells.ALLOWED_CAPTURE_PROVENANCES.
    jev_capture_provenance = "repo_static_asset"
    call_kwargs: dict[str, Any] = {
        "capture_provenance": jev_capture_provenance,
        "caller_scope": "fractalpus.multimodal_qa.visual",
    }
    if jev_model is not None:
        call_kwargs["model"] = jev_model
    if asset_type == "png":
        call_kwargs["assets"] = {safe_asset_key: raw_bytes}
        call_kwargs["enable_images"] = True

    caller = jev_caller
    if caller is None:
        try:
            from fractalpus.jev_adapter import ask_pack as _ask_pack

            caller = _ask_pack
        except Exception as exc:
            err_msg = scrub_local_path(f"{type(exc).__name__}: {exc}")
            issues.append("jev_unavailable")
            return VisualQAResult(
                status="HOLD",
                decision="hold",
                asset_type=asset_type,
                provenance=prov,
                checks=checks,
                contrast_ratio=contrast_ratio,
                dimensions=dimensions,
                jev_used=False,
                jev_provenance="hosted_jev_unavailable",
                jev_confidence=None,
                issues=tuple(scrub_local_path(i) for i in issues),
                summary=scrub_local_path(f"Hosted Jev adapter unavailable for {safe_ref}: {err_msg}"),
                latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
                asset_ref=safe_ref,
                jev_model=jev_model,
            )

    try:
        raw_resp = caller(state, questions, **call_kwargs)
    except Exception as exc:
        err_msg = scrub_local_path(f"{type(exc).__name__}: {exc}")
        issues.append("jev_unavailable")
        return VisualQAResult(
            status="HOLD",
            decision="hold",
            asset_type=asset_type,
            provenance=prov,
            checks=checks,
            contrast_ratio=contrast_ratio,
            dimensions=dimensions,
            jev_used=False,
            jev_provenance="hosted_jev_unavailable",
            jev_confidence=None,
            issues=tuple(scrub_local_path(i) for i in issues),
            summary=scrub_local_path(f"Hosted Jev call failed for {safe_ref}: {err_msg}"),
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
            jev_model=jev_model,
        )

    env = _parse_jev_envelope(raw_resp)
    resp_status = env["status"].strip().lower()
    resp_model = scrub_local_path(str(env["model"])) if env["model"] is not None else jev_model
    resp_call_id = scrub_local_path(str(env["call_id"])) if env["call_id"] is not None else None

    if resp_status != "ok":
        issues.append("jev_unavailable")
        err_detail = scrub_local_path(str(env["error"])) if env["error"] else resp_status
        return VisualQAResult(
            status="HOLD",
            decision="hold",
            asset_type=asset_type,
            provenance=prov,
            checks=checks,
            contrast_ratio=contrast_ratio,
            dimensions=dimensions,
            jev_used=False,
            jev_provenance="hosted_jev_unavailable",
            jev_confidence=None,
            issues=tuple(scrub_local_path(i) for i in issues),
            summary=scrub_local_path(
                f"Hosted Jev returned non-ok status ({err_detail}) for {safe_ref}; holding fail-closed."
            ),
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
            jev_model=resp_model,
            jev_call_id=resp_call_id,
        )

    parsed_decision, confidence = _extract_decision_and_confidence(env["answer"])
    if confidence is None or confidence < eff_threshold:
        issues.append("jev_low_confidence")
        if metadata_only_html and "html_metadata_only_no_rendered_image" not in issues:
            issues.append("html_metadata_only_no_rendered_image")
        low_conf_summary = (
            f"Hosted Jev confidence below threshold ({eff_threshold:.2f}) on metadata-only HTML "
            f"(no rendered image attached) for {safe_ref}; escalating."
            if metadata_only_html
            else f"Hosted Jev confidence below threshold ({eff_threshold:.2f}) for {safe_ref}; escalating."
        )
        return VisualQAResult(
            status="ESCALATE",
            decision="escalate",
            asset_type=asset_type,
            provenance=prov,
            checks=checks,
            contrast_ratio=contrast_ratio,
            dimensions=dimensions,
            jev_used=True,
            jev_provenance="hosted_jev",
            jev_confidence=round(confidence, 4) if confidence is not None else None,
            issues=tuple(scrub_local_path(i) for i in issues),
            summary=scrub_local_path(low_conf_summary),
            latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
            asset_ref=safe_ref,
            jev_model=resp_model,
            jev_call_id=resp_call_id,
        )

    eff_decision: QADecision = parsed_decision if parsed_decision is not None else ("act" if det_ok else "hold")
    if not det_ok and eff_decision == "act":
        eff_status: QAStatus = "FAIL"
        eff_decision = "hold"
    elif metadata_only_html and eff_decision == "act":
        # Never treat HTML-only hosted Jev as authoritative visual confirmation without a rendered image.
        eff_status = "ESCALATE"
        eff_decision = "escalate"
        if "html_metadata_only_no_rendered_image" not in issues:
            issues.append("html_metadata_only_no_rendered_image")
    else:
        eff_status = _decision_to_status(eff_decision, det_ok)
        if metadata_only_html and eff_status == "ESCALATE" and "html_metadata_only_no_rendered_image" not in issues:
            issues.append("html_metadata_only_no_rendered_image")

    if metadata_only_html:
        summary = (
            f"Visual QA (HTML, metadata_only, no rendered image attached, hosted_jev) -> "
            f"{eff_status}/{eff_decision} for {safe_ref} (confidence={confidence:.2f})."
        )
    else:
        summary = (
            f"Visual QA ({asset_type.upper()}, hosted_jev) -> {eff_status}/{eff_decision} "
            f"for {safe_ref} (confidence={confidence:.2f})."
        )
    return VisualQAResult(
        status=eff_status,
        decision=eff_decision,
        asset_type=asset_type,
        provenance=prov,
        checks=checks,
        contrast_ratio=contrast_ratio,
        dimensions=dimensions,
        jev_used=True,
        jev_provenance="hosted_jev",
        jev_confidence=round(confidence, 4),
        issues=tuple(scrub_local_path(i) for i in issues),
        summary=scrub_local_path(summary),
        latency_ms=round((time.monotonic() - t0) * 1000.0, 3),
        asset_ref=safe_ref,
        jev_model=resp_model,
        jev_call_id=resp_call_id,
    )


def _decode_png_luminances_raw(data: bytes) -> dict[str, Any]:
    """Decode PNG bytes into sampled luminances and dimensions (pure stdlib)."""
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(_PNG_SIGNATURE):
        return {"ok": False, "issues": ["invalid_png_signature"], "dimensions": None, "luminances": None}

    pos = len(_PNG_SIGNATURE)
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    plte_data: bytes | None = None
    trns_data: bytes | None = None
    idat_parts: list[bytes] = []
    data_len = len(data)

    while pos + 8 <= data_len:
        length = struct.unpack_from(">I", data, pos)[0]
        chunk_type = bytes(data[pos + 4 : pos + 8])
        chunk_start = pos + 8
        chunk_end = chunk_start + length
        next_pos = chunk_end + 4
        if chunk_end > data_len:
            return {"ok": False, "issues": ["truncated_png_chunk"], "dimensions": None, "luminances": None}
        chunk_data = bytes(data[chunk_start:chunk_end])
        if chunk_type == b"IHDR":
            if length != 13:
                return {"ok": False, "issues": ["invalid_png_ihdr_length"], "dimensions": None, "luminances": None}
            ihdr = struct.unpack(">IIBBBBB", chunk_data)
        elif chunk_type == b"PLTE":
            if plte_data is not None:
                return {"ok": False, "issues": ["invalid_png_plte"], "dimensions": None, "luminances": None}
            plte_data = chunk_data
        elif chunk_type == b"tRNS":
            if trns_data is not None:
                return {"ok": False, "issues": ["invalid_png_trns"], "dimensions": None, "luminances": None}
            trns_data = chunk_data
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break
        pos = next_pos

    if ihdr is None:
        return {"ok": False, "issues": ["missing_png_ihdr"], "dimensions": None, "luminances": None}

    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    dimensions = (int(width), int(height))
    if compression != 0 or filter_method != 0:
        return {"ok": False, "issues": ["unsupported_png_encoding"], "dimensions": dimensions, "luminances": None}
    if interlace != 0:
        return {"ok": False, "issues": ["unsupported_png_interlace"], "dimensions": dimensions, "luminances": None}
    if color_type not in _PNG_CHANNELS_BY_COLOR_TYPE:
        return {
            "ok": False,
            "issues": [f"unsupported_png_color_type_{color_type}"],
            "dimensions": dimensions,
            "luminances": None,
        }
    valid_bit_depths = (1, 2, 4, 8) if color_type == 3 else (8, 16)
    if bit_depth not in valid_bit_depths:
        return {
            "ok": False,
            "issues": [f"unsupported_png_bit_depth_{bit_depth}"],
            "dimensions": dimensions,
            "luminances": None,
        }

    palette: list[tuple[int, int, int]] | None = None
    trns_gray: int | None = None
    trns_rgb: tuple[int, int, int] | None = None
    trns_palette: bytes | None = None

    if color_type == 3:
        if plte_data is None or len(plte_data) == 0 or len(plte_data) > 768 or (len(plte_data) % 3) != 0:
            return {"ok": False, "issues": ["invalid_png_plte"], "dimensions": dimensions, "luminances": None}
        palette = [(plte_data[i], plte_data[i + 1], plte_data[i + 2]) for i in range(0, len(plte_data), 3)]
        if trns_data is not None:
            if len(trns_data) > len(palette):
                return {"ok": False, "issues": ["invalid_png_trns"], "dimensions": dimensions, "luminances": None}
            trns_palette = trns_data
    elif trns_data is not None:
        if color_type == 0 and len(trns_data) == 2:
            trns_gray = struct.unpack(">H", trns_data)[0]
        elif color_type == 2 and len(trns_data) == 6:
            trns_rgb = struct.unpack(">HHH", trns_data)
        else:
            return {"ok": False, "issues": ["invalid_png_trns"], "dimensions": dimensions, "luminances": None}

    if not idat_parts:
        return {"ok": False, "issues": ["missing_png_idat"], "dimensions": dimensions, "luminances": None}

    channels = _PNG_CHANNELS_BY_COLOR_TYPE[color_type]
    bpp = channels * (bit_depth // 8) if bit_depth >= 8 else 1
    stride = (width * channels * bit_depth + 7) // 8
    expected_bytes = height * (1 + stride)
    if width <= 0 or height <= 0 or expected_bytes > _MAX_PNG_UNCOMPRESSED_BYTES:
        return {
            "ok": False,
            "issues": ["png_dimensions_exceed_safety_limit"],
            "dimensions": dimensions,
            "luminances": None,
        }

    try:
        decompressor = zlib.decompressobj()
        decompressed = decompressor.decompress(b"".join(idat_parts), expected_bytes + 1)
    except zlib.error:
        return {"ok": False, "issues": ["corrupt_png_idat"], "dimensions": dimensions, "luminances": None}
    if len(decompressed) > expected_bytes or decompressor.unconsumed_tail:
        return {
            "ok": False,
            "issues": ["png_decompressed_size_exceeds_expected"],
            "dimensions": dimensions,
            "luminances": None,
        }

    try:
        pixels = _unfilter_scanlines(decompressed, height, stride, bpp)
        luminances = _sample_luminances(
            pixels,
            width,
            height,
            color_type,
            bit_depth,
            palette=palette,
            trns_gray=trns_gray,
            trns_rgb=trns_rgb,
            trns_palette=trns_palette,
        )
    except ValueError as exc:
        return {"ok": False, "issues": [f"png_decode_error:{exc}"], "dimensions": dimensions, "luminances": None}

    if not luminances:
        return {"ok": False, "issues": ["empty_png_pixels"], "dimensions": dimensions, "luminances": None}
    return {"ok": True, "issues": [], "dimensions": dimensions, "luminances": luminances}


def compute_frame_diff_metrics(
    before_bytes: bytes,
    after_bytes: bytes,
    *,
    min_changed_ratio: float = 0.005,
    min_mean_abs_diff: float = 0.005,
    pixel_diff_threshold: float = 0.02,
    min_variance: float = 1e-4,
) -> dict[str, Any]:
    """Compute fail-closed empirical frame-diff metrics between two PNG frames."""
    issues: list[str] = []
    checks: dict[str, Any] = {
        "before_valid": False,
        "after_valid": False,
        "dimensions_match": False,
        "not_blank": False,
        "diff_ok": False,
    }
    if (
        not _is_finite_number(min_changed_ratio)
        or not (0.0 <= float(min_changed_ratio) <= 1.0)
        or not _is_finite_number(min_mean_abs_diff)
        or float(min_mean_abs_diff) < 0.0
        or not _is_finite_number(pixel_diff_threshold)
        or float(pixel_diff_threshold) < 0.0
        or not _is_finite_number(min_variance)
        or float(min_variance) < 0.0
    ):
        issues.append("invalid_frame_diff_threshold")
        return {
            "ok": False,
            "changed_pixel_ratio": None,
            "mean_abs_diff": None,
            "dimensions": None,
            "before_is_blank": None,
            "after_is_blank": None,
            "issues": issues,
            "checks": checks,
        }

    dec_before = _decode_png_luminances_raw(before_bytes)
    dec_after = _decode_png_luminances_raw(after_bytes)
    checks["before_valid"] = bool(dec_before["ok"])
    checks["after_valid"] = bool(dec_after["ok"])

    if not dec_before["ok"]:
        issues.extend(f"before_{i}" for i in dec_before["issues"])
    if not dec_after["ok"]:
        issues.extend(f"after_{i}" for i in dec_after["issues"])
    if not (dec_before["ok"] and dec_after["ok"]):
        return {
            "ok": False,
            "changed_pixel_ratio": None,
            "mean_abs_diff": None,
            "dimensions": dec_after["dimensions"] or dec_before["dimensions"],
            "before_is_blank": None,
            "after_is_blank": None,
            "issues": issues,
            "checks": checks,
        }

    if dec_before["dimensions"] != dec_after["dimensions"]:
        issues.append("frame_dimensions_mismatch")
        return {
            "ok": False,
            "changed_pixel_ratio": None,
            "mean_abs_diff": None,
            "dimensions": dec_after["dimensions"],
            "before_is_blank": None,
            "after_is_blank": None,
            "issues": issues,
            "checks": checks,
        }
    checks["dimensions_match"] = True

    lum_a: list[float] = dec_before["luminances"]
    lum_b: list[float] = dec_after["luminances"]
    mean_a = sum(lum_a) / len(lum_a)
    mean_b = sum(lum_b) / len(lum_b)
    var_a = sum((v - mean_a) ** 2 for v in lum_a) / len(lum_a)
    var_b = sum((v - mean_b) ** 2 for v in lum_b) / len(lum_b)
    before_blank = var_a < float(min_variance)
    after_blank = var_b < float(min_variance)
    checks["not_blank"] = not (before_blank or after_blank)
    if before_blank:
        issues.append("before_frame_blank")
    if after_blank:
        issues.append("after_frame_blank")

    n = min(len(lum_a), len(lum_b))
    total_abs = 0.0
    changed = 0
    px_thr = float(pixel_diff_threshold)
    for i in range(n):
        d = abs(lum_b[i] - lum_a[i])
        total_abs += d
        if d >= px_thr:
            changed += 1
    mean_abs_diff = total_abs / n if n > 0 else 0.0
    changed_ratio = changed / n if n > 0 else 0.0
    diff_ok = (changed_ratio >= float(min_changed_ratio)) and (mean_abs_diff >= float(min_mean_abs_diff))
    checks["diff_ok"] = diff_ok
    if not diff_ok:
        issues.append("frame_diff_below_minimum")

    return {
        "ok": len(issues) == 0,
        "changed_pixel_ratio": round(changed_ratio, 6),
        "mean_abs_diff": round(mean_abs_diff, 6),
        "dimensions": dec_after["dimensions"],
        "before_is_blank": before_blank,
        "after_is_blank": after_blank,
        "issues": issues,
        "checks": checks,
    }


def grade_visual_frame_pair(
    before_path: str | Path,
    after_path: str | Path,
    *,
    provenance: str = "synthetic_render",
    min_changed_ratio: float = 0.005,
    min_mean_abs_diff: float = 0.005,
    pixel_diff_threshold: float = 0.02,
    min_variance: float = 1e-4,
    noise_floor_ratio: float | None = None,
    noise_floor_mad: float | None = None,
    receipt_path: str | Path | None = None,
) -> dict[str, Any]:
    """Fail-closed frame-pair visual grading gate with strict privacy rails."""
    t0 = time.monotonic()
    prov = validate_capture_provenance(provenance)
    assert_privacy_safe_path(before_path)
    assert_privacy_safe_path(after_path)
    before_ref = scrub_local_path(str(before_path))
    after_ref = scrub_local_path(str(after_path))
    bp = Path(before_path)
    ap = Path(after_path)
    floor_ratio = DEFAULT_NOISE_FLOOR_RATIO if noise_floor_ratio is None else noise_floor_ratio
    floor_mad = DEFAULT_NOISE_FLOOR_MAD if noise_floor_mad is None else noise_floor_mad

    issues: list[str] = []
    if not bp.is_file():
        issues.append("before_file_not_found")
    if not ap.is_file():
        issues.append("after_file_not_found")
    if issues:
        cal = calibrate_frame_delta_confidence(
            None,
            None,
            noise_floor_ratio=floor_ratio,
            noise_floor_mad=floor_mad,
            provenance=prov,
            receipt_path=receipt_path,
        )
        return {
            "ok": False,
            "status": "HOLD",
            "decision": "hold",
            "provenance": prov,
            "before_ref": before_ref,
            "after_ref": after_ref,
            "changed_pixel_ratio": None,
            "mean_abs_diff": None,
            "dimensions": None,
            "issues": tuple(scrub_local_path(i) for i in issues),
            "checks": {"before_valid": bp.is_file(), "after_valid": ap.is_file()},
            "confidence_calibration": cal.to_dict(),
            "summary": scrub_local_path(
                f"HOLD: missing frame(s) for diff gate ({', '.join(issues)})."
            ),
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
        }

    try:
        before_bytes = bp.read_bytes()
        after_bytes = ap.read_bytes()
    except OSError as exc:
        err = scrub_local_path(str(exc))
        cal = calibrate_frame_delta_confidence(
            None,
            None,
            noise_floor_ratio=floor_ratio,
            noise_floor_mad=floor_mad,
            provenance=prov,
            receipt_path=receipt_path,
        )
        return {
            "ok": False,
            "status": "HOLD",
            "decision": "hold",
            "provenance": prov,
            "before_ref": before_ref,
            "after_ref": after_ref,
            "changed_pixel_ratio": None,
            "mean_abs_diff": None,
            "dimensions": None,
            "issues": (f"frame_read_error:{err}",),
            "checks": {"before_valid": False, "after_valid": False},
            "confidence_calibration": cal.to_dict(),
            "summary": scrub_local_path(f"HOLD: unable to read frame pair ({err})."),
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
        }

    metrics = compute_frame_diff_metrics(
        before_bytes,
        after_bytes,
        min_changed_ratio=min_changed_ratio,
        min_mean_abs_diff=min_mean_abs_diff,
        pixel_diff_threshold=pixel_diff_threshold,
        min_variance=min_variance,
    )
    cal = calibrate_frame_delta_confidence(
        metrics["changed_pixel_ratio"],
        metrics["mean_abs_diff"],
        noise_floor_ratio=floor_ratio,
        noise_floor_mad=floor_mad,
        provenance=prov,
        receipt_path=receipt_path,
    )
    ok = bool(metrics["ok"])
    status: QAStatus = "PASS" if ok else "FAIL"
    decision: QADecision = "act" if ok else "hold"
    safe_issues = tuple(scrub_local_path(i) for i in metrics["issues"])
    summary = (
        f"PASS: frame diff verified ({before_ref} -> {after_ref}, "
        f"changed={metrics['changed_pixel_ratio']}, mad={metrics['mean_abs_diff']})."
        if ok
        else f"FAIL: frame diff rejected ({', '.join(safe_issues)})."
    )
    return {
        "ok": ok,
        "status": status,
        "decision": decision,
        "provenance": prov,
        "before_ref": before_ref,
        "after_ref": after_ref,
        "changed_pixel_ratio": metrics["changed_pixel_ratio"],
        "mean_abs_diff": metrics["mean_abs_diff"],
        "dimensions": metrics["dimensions"],
        "before_is_blank": metrics["before_is_blank"],
        "after_is_blank": metrics["after_is_blank"],
        "issues": safe_issues,
        "checks": scrub_value(metrics["checks"]),
        "confidence_calibration": cal.to_dict(),
        "summary": scrub_local_path(summary),
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 3),
    }


def verify_pixel_deliverable_gate(
    path: str | Path,
    *,
    reference_frame: str | Path | bytes | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Verify a rendered PNG deliverable via ``deliverable_pixel_audio_verifier``."""
    from .deliverable_pixel_audio_verifier import verify_pixel_deliverable

    return verify_pixel_deliverable(
        path,
        reference_frame=reference_frame,
        **kwargs,
    ).to_dict()


__all__ = [
    "compute_frame_diff_metrics",
    "evaluate_visual_qa",
    "grade_visual_frame_pair",
    "inspect_html_text",
    "inspect_png_bytes",
    "verify_pixel_deliverable_gate",
]
