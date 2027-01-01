"""Cohesive pure-stdlib PNG, CSS, HTML & Jev-envelope helpers extracted from ``visual_gate.py``.

GU-3 #9202 (Epic #9193) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.multimodal_qa.visual_gate``.
- Pure Python 3.10+ stdlib only (zero external dependencies).
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import colorsys
import math
import re
import struct
import zlib
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_CHANNELS_BY_COLOR_TYPE: dict[int, int] = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
MAX_SAMPLED_PIXELS = 262_144
MAX_PNG_UNCOMPRESSED_BYTES = 256 * 1024 * 1024

NAMED_COLORS: dict[str, tuple[int, int, int]] = {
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

HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
CSS_FUNC_RE = re.compile(r"^(rgba?|hsla?)\(\s*(.+?)\s*\)$", re.IGNORECASE)
CSS_NUM_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?$", re.IGNORECASE)
CSS_HUE_RE = re.compile(
    r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(deg|rad|grad|turn)?$",
    re.IGNORECASE,
)
CSS_DECL_RE = re.compile(r"([a-zA-Z-]+)\s*:\s*([^;{}]+)")
CSS_RULE_RE = re.compile(r"\{([^{}]*)\}")
FIXED_PX_WIDTH_RE = re.compile(r"(?i)(?:^|[;\s])(min-width|width)\s*:\s*(\d+(?:\.\d+)?)\s*px")
OVERFLOW_VISIBLE_RE = re.compile(r"(?i)\boverflow(?:-[xy])?\s*:\s*visible\b")
EXEMPT_INPUT_TYPES = frozenset({"hidden", "submit", "button", "reset", "image"})
EXCLUDED_VISIBLE_TEXT_TAGS = frozenset({"script", "style", "noscript", "template"})

__all__ = [
    "CSS_DECL_RE",
    "CSS_FUNC_RE",
    "CSS_HUE_RE",
    "CSS_NUM_RE",
    "CSS_RULE_RE",
    "EXCLUDED_VISIBLE_TEXT_TAGS",
    "EXEMPT_INPUT_TYPES",
    "FIXED_PX_WIDTH_RE",
    "HEX_COLOR_RE",
    "MAX_PNG_UNCOMPRESSED_BYTES",
    "MAX_SAMPLED_PIXELS",
    "NAMED_COLORS",
    "OVERFLOW_VISIBLE_RE",
    "PNG_CHANNELS_BY_COLOR_TYPE",
    "PNG_SIGNATURE",
    "HTMLQAInspector",
    "composite_over",
    "contrast_ratio",
    "decode_png_luminances_raw",
    "detect_asset_type",
    "inspect_css_block",
    "is_finite_number",
    "paeth_predictor",
    "parse_css_alpha",
    "parse_css_color",
    "parse_css_hue_degrees",
    "parse_css_percent",
    "parse_css_rgb_channel",
    "parse_style_declarations",
    "percentile",
    "relative_luminance",
    "sample_luminances",
    "split_css_func_args",
    "srgb_to_linear",
    "unfilter_scanlines",
]


def is_finite_number(value: Any) -> bool:
    """Return True if ``value`` is a non-bool finite int or float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def srgb_to_linear(channel: float) -> float:
    """Convert normalized sRGB channel value in [0, 1] to linear light."""
    c = max(0.0, min(1.0, channel))
    if c <= 0.04045:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def relative_luminance(r: float, g: float, b: float) -> float:
    """Compute WCAG relative luminance from normalized sRGB channels."""
    return (
        0.2126 * srgb_to_linear(r)
        + 0.7152 * srgb_to_linear(g)
        + 0.0722 * srgb_to_linear(b)
    )


def contrast_ratio(lum_a: float, lum_b: float) -> float:
    """Compute WCAG contrast ratio between two relative luminances."""
    hi = max(lum_a, lum_b)
    lo = min(lum_a, lum_b)
    return (hi + 0.05) / (lo + 0.05)


def paeth_predictor(a: int, b: int, c: int) -> int:
    """Compute the PNG Paeth predictor byte value."""
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def unfilter_scanlines(raw: bytes, height: int, stride: int, bpp: int) -> bytes:
    """Reverse PNG scanline filtering for filter types 0..4."""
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
                row[i] = (raw[src_start + i] + paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"unsupported PNG filter type: {filter_type}")
        out[dst_start : dst_start + stride] = row
        prev_row = row
    return bytes(out)


def sample_luminances(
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
    """Sample relative luminances from unfiltered PNG pixel bytes."""
    channels = PNG_CHANNELS_BY_COLOR_TYPE[color_type]
    bits_per_pixel = channels * bit_depth
    stride = (width * bits_per_pixel + 7) // 8
    sample_bytes = bit_depth // 8
    max_val = 65535.0 if bit_depth == 16 else 255.0
    bpp = channels * sample_bytes if bit_depth >= 8 else 1
    total_pixels = width * height
    step = max(1, int(math.sqrt(total_pixels / MAX_SAMPLED_PIXELS))) if total_pixels > MAX_SAMPLED_PIXELS else 1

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
                luminances.append(relative_luminance(r, g, b))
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
            else:
                alpha = vals[3] / max_val
                r = (vals[0] / max_val) * alpha + (1.0 - alpha)
                g = (vals[1] / max_val) * alpha + (1.0 - alpha)
                b = (vals[2] / max_val) * alpha + (1.0 - alpha)

            luminances.append(relative_luminance(r, g, b))
    return luminances


def percentile(sorted_vals: list[float], q: float) -> float:
    """Compute linear-interpolated percentile ``q`` in [0, 1] from a sorted list."""
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * max(0.0, min(1.0, q))
    lo = math.floor(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def decode_png_luminances_raw(data: bytes) -> dict[str, Any]:
    """Decode PNG bytes into sampled luminances and dimensions (pure stdlib)."""
    if not isinstance(data, (bytes, bytearray)) or not data.startswith(PNG_SIGNATURE):
        return {"ok": False, "issues": ["invalid_png_signature"], "dimensions": None, "luminances": None}

    pos = len(PNG_SIGNATURE)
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
    if color_type not in PNG_CHANNELS_BY_COLOR_TYPE:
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

    channels = PNG_CHANNELS_BY_COLOR_TYPE[color_type]
    bpp = channels * (bit_depth // 8) if bit_depth >= 8 else 1
    stride = (width * channels * bit_depth + 7) // 8
    expected_bytes = height * (1 + stride)
    if width <= 0 or height <= 0 or expected_bytes > MAX_PNG_UNCOMPRESSED_BYTES:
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
        pixels = unfilter_scanlines(decompressed, height, stride, bpp)
        luminances = sample_luminances(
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


def parse_css_alpha(token: str) -> float | None:
    """Parse a CSS alpha value (number or percentage) clamped to [0, 1]."""
    t = token.strip()
    if not t:
        return None
    is_pct = t.endswith("%")
    num_str = t[:-1].strip() if is_pct else t
    if not CSS_NUM_RE.match(num_str):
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


def parse_css_rgb_channel(token: str) -> float | None:
    """Parse a CSS RGB channel (0..255 or percentage) clamped to [0, 255]."""
    t = token.strip()
    if not t:
        return None
    is_pct = t.endswith("%")
    num_str = t[:-1].strip() if is_pct else t
    if not CSS_NUM_RE.match(num_str):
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


def parse_css_percent(token: str) -> float | None:
    """Parse a CSS percentage token into [0, 1]."""
    t = token.strip()
    if not t.endswith("%"):
        return None
    num_str = t[:-1].strip()
    if not CSS_NUM_RE.match(num_str):
        return None
    try:
        val = float(num_str)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return max(0.0, min(100.0, val)) / 100.0


def parse_css_hue_degrees(token: str) -> float | None:
    """Parse a CSS hue token (deg, rad, grad, turn) into [0, 360)."""
    m = CSS_HUE_RE.match(token.strip())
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


def split_css_func_args(body: str) -> tuple[list[str], str | None] | None:
    """Split CSS color function arguments supporting comma and space/slash syntax."""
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


def parse_css_color(value: str) -> tuple[float, float, float, float] | None:
    """Parse CSS named, hex, rgb/rgba, or hsl/hsla color into (r, g, b, a)."""
    token = value.strip().lower()
    if not token:
        return None
    token = re.sub(r"\s*!important\s*$", "", token).strip()
    if token == "transparent":
        return (0.0, 0.0, 0.0, 0.0)
    if token in NAMED_COLORS:
        r, g, b = NAMED_COLORS[token]
        return (float(r), float(g), float(b), 1.0)
    hex_match = HEX_COLOR_RE.match(token)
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
    func_match = CSS_FUNC_RE.match(token)
    if func_match:
        func_name = func_match.group(1).lower()
        split_args = split_css_func_args(func_match.group(2))
        if split_args is None:
            return None
        args, alpha_token = split_args
        if alpha_token is None:
            alpha = 1.0
        else:
            parsed_alpha = parse_css_alpha(alpha_token)
            if parsed_alpha is None:
                return None
            alpha = parsed_alpha
        if func_name in ("rgb", "rgba"):
            r = parse_css_rgb_channel(args[0])
            g = parse_css_rgb_channel(args[1])
            b = parse_css_rgb_channel(args[2])
            if r is None or g is None or b is None:
                return None
            return (r, g, b, alpha)
        h_deg = parse_css_hue_degrees(args[0])
        sat = parse_css_percent(args[1])
        lig = parse_css_percent(args[2])
        if h_deg is None or sat is None or lig is None:
            return None
        rf, gf, bf = colorsys.hls_to_rgb(h_deg / 360.0, lig, sat)
        return (rf * 255.0, gf * 255.0, bf * 255.0, alpha)
    return None


def composite_over(
    fg: tuple[float, float, float, float],
    bg: tuple[float, float, float],
) -> tuple[float, float, float]:
    """Alpha-composite foreground RGBA over opaque background RGB."""
    alpha = max(0.0, min(1.0, fg[3]))
    inv_alpha = 1.0 - alpha
    return (
        fg[0] * alpha + bg[0] * inv_alpha,
        fg[1] * alpha + bg[1] * inv_alpha,
        fg[2] * alpha + bg[2] * inv_alpha,
    )


def parse_style_declarations(style_text: str) -> dict[str, str]:
    """Parse CSS ``property: value`` declarations into a lowercased mapping."""
    decls: dict[str, str] = {}
    for prop, val in CSS_DECL_RE.findall(style_text):
        decls[prop.strip().lower()] = val.strip()
    return decls


def inspect_css_block(
    style_text: str,
    *,
    contrast_ratios: list[float],
    overflow_risks: list[str],
) -> None:
    """Inspect a CSS declaration block for contrast ratios and overflow risks."""
    decls = parse_style_declarations(style_text)
    fg_raw = decls.get("color")
    bg_raw = decls.get("background-color")
    if bg_raw is None and "background" in decls:
        bg_candidate = decls["background"]
        if len(bg_candidate.split()) == 1 or parse_css_color(bg_candidate) is not None:
            bg_raw = bg_candidate
    if fg_raw and bg_raw:
        fg = parse_css_color(fg_raw)
        bg = parse_css_color(bg_raw)
        if fg is not None and bg is not None:
            bg_eff = composite_over(bg, (255.0, 255.0, 255.0))
            fg_eff = composite_over(fg, bg_eff)
            fg_lum = relative_luminance(fg_eff[0] / 255.0, fg_eff[1] / 255.0, fg_eff[2] / 255.0)
            bg_lum = relative_luminance(bg_eff[0] / 255.0, bg_eff[1] / 255.0, bg_eff[2] / 255.0)
            contrast_ratios.append(contrast_ratio(fg_lum, bg_lum))

    has_huge_fixed = False
    for prop, px_str in FIXED_PX_WIDTH_RE.findall(style_text):
        px = float(px_str)
        prop_l = prop.lower()
        if (prop_l == "width" and px > 2000.0) or (prop_l == "min-width" and px >= 1920.0):
            has_huge_fixed = True
            overflow_risks.append(f"{prop_l}:{int(px) if px.is_integer() else px}px")
    if has_huge_fixed and OVERFLOW_VISIBLE_RE.search(style_text):
        overflow_risks.append("overflow_visible_fixed_width")


class HTMLQAInspector(HTMLParser):
    """Stdlib HTMLParser collecting accessibility, contrast, and layout signals."""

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

        if tag_l in EXCLUDED_VISIBLE_TEXT_TAGS:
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
            if input_type not in EXEMPT_INPUT_TYPES:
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
        if tag_l in EXCLUDED_VISIBLE_TEXT_TAGS and self.excluded_text_depth > 0:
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


def detect_asset_type(path: Path, raw: bytes) -> str:
    """Detect whether an asset is ``'png'``, ``'html'``, or ``'unknown'``."""
    if raw.startswith(PNG_SIGNATURE) or path.suffix.lower() == ".png":
        return "png"
    if path.suffix.lower() in {".html", ".htm"}:
        return "html"
    head = raw[:256].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html")):
        return "html"
    return "unknown"
