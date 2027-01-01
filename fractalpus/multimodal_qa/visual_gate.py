"""Pure-stdlib PNG/HTML deterministic visual QA gate with optional hosted-Jev scoring."""

from __future__ import annotations

import math
import struct
import time
import zlib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.strangler_cells.visual_gate_helpers import CSS_DECL_RE as _CSS_DECL_RE  # noqa: F401
from fractalpus.strangler_cells.visual_gate_helpers import CSS_FUNC_RE as _CSS_FUNC_RE  # noqa: F401
from fractalpus.strangler_cells.visual_gate_helpers import CSS_HUE_RE as _CSS_HUE_RE  # noqa: F401
from fractalpus.strangler_cells.visual_gate_helpers import CSS_NUM_RE as _CSS_NUM_RE  # noqa: F401
from fractalpus.strangler_cells.visual_gate_helpers import CSS_RULE_RE as _CSS_RULE_RE
from fractalpus.strangler_cells.visual_gate_helpers import (
    EXCLUDED_VISIBLE_TEXT_TAGS as _EXCLUDED_VISIBLE_TEXT_TAGS,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    EXEMPT_INPUT_TYPES as _EXEMPT_INPUT_TYPES,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    FIXED_PX_WIDTH_RE as _FIXED_PX_WIDTH_RE,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import HEX_COLOR_RE as _HEX_COLOR_RE  # noqa: F401
from fractalpus.strangler_cells.visual_gate_helpers import (
    MAX_PNG_UNCOMPRESSED_BYTES as _MAX_PNG_UNCOMPRESSED_BYTES,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    MAX_SAMPLED_PIXELS as _MAX_SAMPLED_PIXELS,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import NAMED_COLORS as _NAMED_COLORS  # noqa: F401
from fractalpus.strangler_cells.visual_gate_helpers import (
    OVERFLOW_VISIBLE_RE as _OVERFLOW_VISIBLE_RE,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    PNG_CHANNELS_BY_COLOR_TYPE as _PNG_CHANNELS_BY_COLOR_TYPE,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    PNG_SIGNATURE as _PNG_SIGNATURE,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    HTMLQAInspector as _HTMLQAInspector,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    composite_over as _composite_over,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    contrast_ratio as _contrast_ratio,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    decode_png_luminances_raw as _decode_png_luminances_raw,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    detect_asset_type as _detect_asset_type,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    inspect_css_block as _inspect_css_block,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    is_finite_number as _is_finite_number,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    paeth_predictor as _paeth_predictor,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    parse_css_alpha as _parse_css_alpha,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    parse_css_color as _parse_css_color,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    parse_css_hue_degrees as _parse_css_hue_degrees,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    parse_css_percent as _parse_css_percent,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    parse_css_rgb_channel as _parse_css_rgb_channel,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    parse_style_declarations as _parse_style_declarations,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import percentile as _percentile
from fractalpus.strangler_cells.visual_gate_helpers import (
    relative_luminance as _relative_luminance,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    sample_luminances as _sample_luminances,
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    split_css_func_args as _split_css_func_args,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    srgb_to_linear as _srgb_to_linear,  # noqa: F401
)
from fractalpus.strangler_cells.visual_gate_helpers import (
    unfilter_scanlines as _unfilter_scanlines,
)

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
