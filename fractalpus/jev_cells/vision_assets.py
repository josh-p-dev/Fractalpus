"""Vision asset preparation, provenance validation, masking, and batch planning."""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
import copy
import hashlib
import io
import json
import math
import re
import struct
from typing import Any
import zlib

from .transport_retry import (
    ALLOWED_CAPTURE_PROVENANCES,
    DEFAULT_VISION_MAX_DIM,
    DEFAULT_VISION_MAX_INPUT_TOKENS,
    DEFAULT_VISION_MAX_QUESTIONS_PER_BATCH,
    DEFAULT_VISION_MIN_DIM,
    DEFAULT_WIRE_JPEG_QUALITY,
    _DISALLOWED_CAPTURE_SOURCES,
    _receipts_mod,
    compute_image_digest,
)
from .vision_precrop import (
    CoverageReport,
    NormalizedBox,
    TileSpec,
    generate_multiscale_tiles,
    map_tile_box_to_frame,
    plan_saliency_rois,
    verify_target_coverage,
)

_VALID_IMAGE_FORMATS = frozenset({"png", "jpg", "jpeg", "bmp"})
_BOX_COORD_KEYS = ("top", "bottom", "left", "right")
_SENSITIVE_UI_TEXT_RE = re.compile(r"(?i)\b(?:password|passwd|payment|credit[_\s-]?card|cvv|ssn)\b")
_PAYMENT_TEXT_RE = re.compile(r"(?i)\b(?:payment|credit[_\s-]?card|cvv|ssn)\b")


def validate_capture_provenance(
    capture_provenance: str | None,
    *,
    state: Mapping[str, Any] | None = None,
    assets: Mapping[str, Any] | None = None,
    require_explicit: bool = True,
) -> tuple[bool, str | None, str | None]:
    """Validate outbound capture provenance against ALLOWED_CAPTURE_PROVENANCES.

    Returns ``(ok, error_code, detail)``.
    """
    explicit_values: list[str] = []
    if capture_provenance is not None:
        if not isinstance(capture_provenance, str) or capture_provenance not in ALLOWED_CAPTURE_PROVENANCES:
            return False, "privacy_egress_blocked", f"disallowed capture_provenance: {capture_provenance!r}"
        explicit_values.append(capture_provenance)

    has_image_assets = False
    if isinstance(state, Mapping):
        if "capture_provenance" in state and state["capture_provenance"] is not None:
            st_prov = state["capture_provenance"]
            if not isinstance(st_prov, str) or st_prov not in ALLOWED_CAPTURE_PROVENANCES:
                return False, "privacy_egress_blocked", f"disallowed state capture_provenance: {st_prov!r}"
            explicit_values.append(st_prov)
        for src_key in ("capture_source", "capture_scope"):
            src_val = state.get(src_key)
            if isinstance(src_val, str) and src_val.strip().lower() in _DISALLOWED_CAPTURE_SOURCES:
                return False, "privacy_egress_blocked", f"disallowed {src_key}: {src_val!r}"

    if isinstance(assets, Mapping) and assets:
        for asset_id, spec in assets.items():
            if isinstance(spec, (bytes, bytearray)):
                has_image_assets = True
            elif isinstance(spec, Mapping):
                if spec.get("type") == "image":
                    has_image_assets = True
                if "capture_provenance" in spec and spec["capture_provenance"] is not None:
                    a_prov = spec["capture_provenance"]
                    if not isinstance(a_prov, str) or a_prov not in ALLOWED_CAPTURE_PROVENANCES:
                        return False, "privacy_egress_blocked", f"disallowed asset {asset_id!r} capture_provenance: {a_prov!r}"
                    explicit_values.append(a_prov)

    if require_explicit and has_image_assets and not explicit_values:
        return False, "privacy_egress_blocked", "missing required capture_provenance for image assets"
    return True, None, None


def _detect_image_format(raw_bytes: bytes) -> str:
    """Detect image format from magic bytes, falling back to 'png'."""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if raw_bytes.startswith(b"BM"):
        return "bmp"
    return "png"


def _parse_image_dimensions_stdlib(raw_bytes: bytes) -> tuple[int, int] | None:
    """Inspect image dimensions using stdlib header parsers in jev_receipts."""
    return (
        _receipts_mod._parse_png_dimensions(raw_bytes)
        or _receipts_mod._parse_jpeg_dimensions(raw_bytes)
        or _receipts_mod._parse_bmp_dimensions(raw_bytes)
    )


def _normalize_mask_rects(mask_rects: Sequence[Any] | None) -> list[tuple[int, int, int, int]]:
    """Normalize mask rectangles from tuples, xywh dicts, ltrb dicts, or UI element dicts."""
    if not mask_rects:
        return []
    out: list[tuple[int, int, int, int]] = []
    for item in mask_rects:
        if isinstance(item, (tuple, list)) and len(item) == 4:
            x, y, w, h = (int(item[0]), int(item[1]), int(item[2]), int(item[3]))
            if w > 0 and h > 0:
                out.append((x, y, x + w, y + h))
            continue
        if not isinstance(item, Mapping):
            continue
        has_ui_meta = any(
            k in item for k in ("IsPassword", "is_password", "input_type", "kind", "role", "label", "name", "automation_id")
        )
        if has_ui_meta:
            meta_text = " ".join(
                str(item.get(k, "")) for k in ("kind", "role", "label", "name", "automation_id", "type", "input_type")
            )
            is_pw_flag = item.get("IsPassword") if "IsPassword" in item else item.get("is_password")
            is_pw_type = str(item.get("type", "")).lower() == "password" or str(item.get("input_type", "")).lower() == "password"
            is_payment = bool(_PAYMENT_TEXT_RE.search(meta_text))
            if is_pw_flag is False and not is_payment:
                continue
            if not (is_pw_flag is True or is_pw_type or _SENSITIVE_UI_TEXT_RE.search(meta_text)):
                continue
        if all(k in item for k in ("left", "top", "right", "bottom")):
            x0, y0, x1, y1 = int(item["left"]), int(item["top"]), int(item["right"]), int(item["bottom"])
            if x1 > x0 and y1 > y0:
                out.append((x0, y0, x1, y1))
        elif all(k in item for k in ("x", "y")) and ("w" in item or "width" in item) and ("h" in item or "height" in item):
            x0 = int(item["x"])
            y0 = int(item["y"])
            w = int(item.get("w", item.get("width", 0)))
            h = int(item.get("h", item.get("height", 0)))
            if w > 0 and h > 0:
                out.append((x0, y0, x0 + w, y0 + h))
    return out


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _mask_png_stdlib(raw_bytes: bytes, rects: Sequence[tuple[int, int, int, int]]) -> tuple[bytes, int]:
    """Pure-stdlib PNG RGB/RGBA #000000 rectangle masking fallback."""
    if not raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return raw_bytes, 0
    pos = 8
    width = height = bit_depth = color_type = 0
    idat = bytearray()
    while pos + 8 <= len(raw_bytes):
        length = struct.unpack(">I", raw_bytes[pos : pos + 4])[0]
        ctype = raw_bytes[pos + 4 : pos + 8]
        cdata = raw_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(cdata) >= 13:
            width, height, bit_depth, color_type = struct.unpack(">IIBB", cdata[:10])
        elif ctype == b"IDAT":
            idat.extend(cdata)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or color_type not in (2, 6) or width <= 0 or height <= 0:
        return raw_bytes, 0
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    raw = bytearray(zlib.decompress(bytes(idat)))
    rows: list[bytearray] = []
    idx = 0
    for _y in range(height):
        ftype = raw[idx]
        idx += 1
        if ftype != 0:
            return raw_bytes, 0
        rows.append(raw[idx : idx + stride])
        idx += stride
    masked = 0
    for x0, y0, x1, y1 in rects:
        cx0 = max(0, min(width, x0))
        cx1 = max(0, min(width, x1))
        cy0 = max(0, min(height, y0))
        cy1 = max(0, min(height, y1))
        if cx1 <= cx0 or cy1 <= cy0:
            continue
        masked += 1
        for y in range(cy0, cy1):
            row = rows[y]
            for x in range(cx0, cx1):
                off = x * bpp
                row[off] = 0
                row[off + 1] = 0
                row[off + 2] = 0
    if masked == 0:
        return raw_bytes, 0
    rebuilt = bytearray()
    for row in rows:
        rebuilt.append(0)
        rebuilt.extend(row)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    out = b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(bytes(rebuilt))) + _png_chunk(b"IEND", b"")
    return out, masked


def mask_sensitive_image_rects(
    raw_bytes: bytes,
    mask_rects: Sequence[Any] | None,
) -> tuple[bytes, int]:
    """Fill matched sensitive rectangles with solid #000000 (RGB 0,0,0)."""
    rects = _normalize_mask_rects(mask_rects)
    if not rects:
        return raw_bytes, 0
    try:
        from PIL import Image, ImageDraw  # type: ignore[import-not-found]
    except ImportError:
        return _mask_png_stdlib(raw_bytes, rects)

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            rgb = img.convert("RGB")
            draw = ImageDraw.Draw(rgb)
            w, h = rgb.size
            masked = 0
            for x0, y0, x1, y1 in rects:
                cx0 = max(0, min(w, x0))
                cx1 = max(0, min(w, x1))
                cy0 = max(0, min(h, y0))
                cy1 = max(0, min(h, y1))
                if cx1 <= cx0 or cy1 <= cy0:
                    continue
                draw.rectangle([cx0, cy0, cx1 - 1, cy1 - 1], fill=(0, 0, 0))
                masked += 1
            if masked == 0:
                return raw_bytes, 0
            buf = io.BytesIO()
            rgb.save(buf, format="PNG")
            return buf.getvalue(), masked
    except Exception:
        return _mask_png_stdlib(raw_bytes, rects)


def prepare_vision_image_bytes(
    raw_bytes: bytes,
    *,
    max_width: int = DEFAULT_VISION_MAX_DIM,
    max_height: int = DEFAULT_VISION_MAX_DIM,
    min_dim_after_resize: int = DEFAULT_VISION_MIN_DIM,
    wire_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    mask_rects: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Prepare raw image bytes for vision API calls with masking, downscale, letterboxing & JPEG q80."""
    working_bytes = raw_bytes
    masked_count = 0
    if mask_rects:
        working_bytes, masked_count = mask_sensitive_image_rects(working_bytes, mask_rects)
    want_jpeg = wire_format is not None and wire_format.strip().lower() in ("jpeg", "jpg")
    fmt = _detect_image_format(working_bytes)
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        dims = _parse_image_dimensions_stdlib(working_bytes)
        dims_list = [int(dims[0]), int(dims[1])] if dims is not None else None
        return {
            "wire_bytes": working_bytes,
            "format": fmt,
            "resized": False,
            "masked_rects_count": masked_count,
            "original_dimensions": dims_list,
            "sent_dimensions": list(dims_list) if dims_list is not None else None,
            "transcoded_sha256": hashlib.sha256(working_bytes).hexdigest() if masked_count > 0 else None,
        }

    try:
        with Image.open(io.BytesIO(working_bytes)) as img:
            orig_w, orig_h = int(img.size[0]), int(img.size[1])
            if orig_w <= 0 or orig_h <= 0:
                return {
                    "wire_bytes": working_bytes,
                    "format": fmt,
                    "resized": False,
                    "masked_rects_count": masked_count,
                    "original_dimensions": None,
                    "sent_dimensions": None,
                    "transcoded_sha256": hashlib.sha256(working_bytes).hexdigest() if masked_count > 0 else None,
                }
            needs_resize = orig_w > max_width or orig_h > max_height
            if not needs_resize and not want_jpeg and masked_count == 0:
                return {
                    "wire_bytes": raw_bytes,
                    "format": fmt,
                    "resized": False,
                    "masked_rects_count": 0,
                    "original_dimensions": [orig_w, orig_h],
                    "sent_dimensions": [orig_w, orig_h],
                    "transcoded_sha256": None,
                }

            img.load()
            has_alpha = (
                img.mode in ("RGBA", "LA", "PA", "RGBa", "La")
                or (img.mode == "P" and "transparency" in img.info)
            )
            if has_alpha:
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgb_img = bg
            else:
                rgb_img = img.convert("RGB")

            if needs_resize:
                scale = min(max_width / orig_w, max_height / orig_h)
                scaled_w = max(1, min(max_width, int(round(orig_w * scale))))
                scaled_h = max(1, min(max_height, int(round(orig_h * scale))))
                resampling_ns = getattr(Image, "Resampling", Image)
                resized_img = rgb_img.resize((scaled_w, scaled_h), resampling_ns.LANCZOS)
                if scaled_w < min_dim_after_resize or scaled_h < min_dim_after_resize:
                    final_w = max(scaled_w, min_dim_after_resize)
                    final_h = max(scaled_h, min_dim_after_resize)
                    canvas = Image.new("RGB", (final_w, final_h), (255, 255, 255))
                    canvas.paste(resized_img, (0, 0))
                    out_img = canvas
                else:
                    final_w, final_h = scaled_w, scaled_h
                    out_img = resized_img
            else:
                final_w, final_h = orig_w, orig_h
                out_img = rgb_img

            buf = io.BytesIO()
            if want_jpeg:
                out_img.save(buf, format="JPEG", quality=int(jpeg_quality))
                out_fmt = "jpeg"
            else:
                out_img.save(buf, format="PNG")
                out_fmt = "png"
            wire_bytes = buf.getvalue()
            return {
                "wire_bytes": wire_bytes,
                "format": out_fmt,
                "resized": needs_resize,
                "masked_rects_count": masked_count,
                "original_dimensions": [orig_w, orig_h],
                "sent_dimensions": [final_w, final_h],
                "transcoded_sha256": hashlib.sha256(wire_bytes).hexdigest(),
            }
    except Exception:
        dims = _parse_image_dimensions_stdlib(working_bytes)
        dims_list = [int(dims[0]), int(dims[1])] if dims is not None else None
        return {
            "wire_bytes": working_bytes,
            "format": fmt,
            "resized": False,
            "masked_rects_count": masked_count,
            "original_dimensions": dims_list,
            "sent_dimensions": list(dims_list) if dims_list is not None else None,
            "transcoded_sha256": hashlib.sha256(working_bytes).hexdigest() if masked_count > 0 else None,
        }


def _normalize_assets(
    assets: Mapping[str, Any] | None,
    *,
    wire_image_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    mask_rects: Sequence[Any] | None = None,
) -> tuple[dict[str, Any] | None, tuple[dict[str, Any], ...]]:
    """Normalize raw-bytes or mapping image assets into (wire_assets, image_digests)."""
    if assets is None:
        return None, ()
    if not isinstance(assets, Mapping):
        raise TypeError("assets must be a mapping")
    wire_assets: dict[str, Any] = {}
    digests: list[dict[str, Any]] = []
    for asset_id, asset_val in assets.items():
        if isinstance(asset_val, (bytes, bytearray)):
            raw_bytes = bytes(asset_val)
            digest = compute_image_digest(raw_bytes, str(asset_id))
            prep = prepare_vision_image_bytes(
                raw_bytes,
                wire_format=wire_image_format,
                jpeg_quality=jpeg_quality,
                mask_rects=mask_rects,
            )
            if prep["original_dimensions"] is not None:
                digest["original_dimensions"] = prep["original_dimensions"]
            if prep["sent_dimensions"] is not None:
                digest["sent_dimensions"] = prep["sent_dimensions"]
            if prep.get("masked_rects_count", 0) > 0:
                digest["masked_rects_count"] = prep["masked_rects_count"]
            if prep["transcoded_sha256"] is not None:
                digest["transcoded_sha256"] = prep["transcoded_sha256"]
                wire_fmt = prep["format"]
                wire_b64 = base64.b64encode(prep["wire_bytes"]).decode("ascii")
            else:
                wire_fmt = _detect_image_format(raw_bytes)
                wire_b64 = base64.b64encode(raw_bytes).decode("ascii")
            digests.append(digest)
            wire_assets[asset_id] = {
                "type": "image",
                "format": wire_fmt,
                "data_base64": wire_b64,
            }
        elif isinstance(asset_val, Mapping):
            spec = copy.deepcopy(dict(asset_val))
            wire_assets[asset_id] = spec
            if spec.get("type") == "image":
                data_b64 = spec.get("data_base64")
                if (
                    isinstance(data_b64, str)
                    and data_b64
                    and not data_b64.lstrip().lower().startswith("data:")
                    and not any(ch.isspace() for ch in data_b64)
                ):
                    try:
                        raw_bytes = base64.b64decode(data_b64.encode("ascii"), validate=True)
                    except (UnicodeEncodeError, ValueError, binascii.Error):
                        raw_bytes = None
                    if raw_bytes is not None:
                        digest = compute_image_digest(
                            raw_bytes,
                            str(asset_id),
                            padded_from_px=spec.get("padded_from_px"),
                            tile_bbox_px=spec.get("tile_bbox_px"),
                        )
                        prep = prepare_vision_image_bytes(
                            raw_bytes,
                            wire_format=wire_image_format,
                            jpeg_quality=jpeg_quality,
                            mask_rects=mask_rects,
                        )
                        if prep["original_dimensions"] is not None:
                            digest["original_dimensions"] = prep["original_dimensions"]
                        if prep["sent_dimensions"] is not None:
                            digest["sent_dimensions"] = prep["sent_dimensions"]
                        if prep.get("masked_rects_count", 0) > 0:
                            digest["masked_rects_count"] = prep["masked_rects_count"]
                        if prep["transcoded_sha256"] is not None:
                            digest["transcoded_sha256"] = prep["transcoded_sha256"]
                            spec["format"] = prep["format"]
                            spec["data_base64"] = base64.b64encode(prep["wire_bytes"]).decode("ascii")
                        digests.append(digest)
        else:
            wire_assets[asset_id] = copy.deepcopy(asset_val)
    return wire_assets, tuple(digests)


def estimate_vision_request_tokens(
    state: Mapping[str, Any],
    questions_map: Mapping[str, Mapping[str, Any]],
    image_digests: Sequence[Mapping[str, Any]],
) -> int:
    """Estimate input token count for a vision evaluation request."""
    total = 0
    for digest in image_digests:
        w: Any = None
        h: Any = None
        sent_dims = digest.get("sent_dimensions")
        if (
            isinstance(sent_dims, Sequence)
            and not isinstance(sent_dims, (str, bytes))
            and len(sent_dims) == 2
        ):
            w, h = sent_dims[0], sent_dims[1]
        else:
            w, h = digest.get("width_px"), digest.get("height_px")
        if (
            isinstance(w, int)
            and not isinstance(w, bool)
            and isinstance(h, int)
            and not isinstance(h, bool)
            and w > 0
            and h > 0
        ):
            total += math.ceil((w * h) / 160.0)
    serialized = json.dumps(
        {"state": state, "questions": questions_map},
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    total += math.ceil(len(serialized) / 3.0)
    for q in questions_map.values():
        q_type = q.get("type") if isinstance(q, Mapping) else None
        total += 240 if q_type in ("box", "choice") else 180
    return int(total)


def _to_normalized_box(box: Any) -> NormalizedBox:
    """Coerce a NormalizedBox or 4-tuple/list ``(x1, y1, x2, y2)`` into NormalizedBox."""
    if isinstance(box, NormalizedBox):
        return box
    if isinstance(box, Sequence) and not isinstance(box, (str, bytes)) and len(box) == 4:
        return NormalizedBox(float(box[0]), float(box[1]), float(box[2]), float(box[3]))
    raise ValueError(f"Expected NormalizedBox or 4-element box sequence, got {box!r}")


def plan_vision_roi_tiles(
    saliency_boxes: Sequence[Any] | None = None,
    *,
    scales: Sequence[int] = (1, 2),
    overlap: float = 0.25,
    padding: float = 0.08,
) -> tuple[list[TileSpec], CoverageReport]:
    """Plan multi-scale grid tiles and optional saliency ROI crops with coverage verification.

    Accepts saliency entries as ``(x1, y1, x2, y2, score)`` or ``((x1, y1, x2, y2), score)``
    (where the inner box may also be a ``NormalizedBox``).
    """
    parsed: list[tuple[NormalizedBox, float]] = []
    if saliency_boxes:
        for entry in saliency_boxes:
            if not isinstance(entry, Sequence) or isinstance(entry, (str, bytes)):
                raise TypeError(f"Invalid saliency box entry: {entry!r}")
            if len(entry) == 5:
                box = NormalizedBox(
                    float(entry[0]),
                    float(entry[1]),
                    float(entry[2]),
                    float(entry[3]),
                )
                score = float(entry[4])
            elif len(entry) == 2:
                box = _to_normalized_box(entry[0])
                score = float(entry[1])
            else:
                raise ValueError(
                    "Saliency box entry must be (x1, y1, x2, y2, score) or ((x1, y1, x2, y2), score)"
                )
            parsed.append((box, score))

    if parsed:
        tiles = plan_saliency_rois(
            parsed,
            padding=padding,
            scales=scales,
            overlap=overlap,
        )
        targets = [box for box, _score in parsed]
    else:
        tiles = generate_multiscale_tiles(scales=scales, overlap=overlap)
        targets = []

    coverage_report = verify_target_coverage(targets, tiles)
    return tiles, coverage_report


def project_tile_box_to_frame(
    tile_box: Any,
    tile_bounds: Any,
) -> dict[str, float]:
    """Map a normalized box inside ``tile_bounds`` back to full-frame ``[0, 1]`` coordinates."""
    projected = map_tile_box_to_frame(
        _to_normalized_box(tile_box),
        _to_normalized_box(tile_bounds),
    )
    return projected.to_dict()


def plan_vision_question_batches(
    state: Mapping[str, Any],
    questions_map: Mapping[str, Mapping[str, Any]],
    image_digests: Sequence[Mapping[str, Any]],
    *,
    max_questions_per_batch: int = DEFAULT_VISION_MAX_QUESTIONS_PER_BATCH,
    max_input_tokens: int = DEFAULT_VISION_MAX_INPUT_TOKENS,
) -> list[dict[str, dict[str, Any]]]:
    """Greedily partition ordered questions into token-bounded vision batches."""
    if len(questions_map) <= 1:
        return [copy.deepcopy({str(k): dict(v) for k, v in questions_map.items()})] if questions_map else [{}]
    effective_max_q = max(1, int(max_questions_per_batch))
    effective_max_input_tokens = int(max_input_tokens)
    if isinstance(state, Mapping):
        raw_saliency = state.get("saliency_boxes")
        if raw_saliency:
            planned_tiles, coverage_report = plan_vision_roi_tiles(raw_saliency)
            roi_count = sum(1 for tile in planned_tiles if tile.kind == "roi")
            extra_overhead = max(0, len(planned_tiles) - 1)
            if extra_overhead > 0 or coverage_report.coverage_ratio < 1.0:
                tile_factor = 1.0 + 0.05 * extra_overhead + 0.1 * roi_count
                effective_max_input_tokens = max(
                    1,
                    math.floor(effective_max_input_tokens / tile_factor),
                )
    batches: list[dict[str, dict[str, Any]]] = []
    current: dict[str, dict[str, Any]] = {}
    for qid, q_body in questions_map.items():
        qid_s = str(qid)
        q_copy = copy.deepcopy(dict(q_body))
        if current:
            candidate = dict(current)
            candidate[qid_s] = q_copy
            if (
                len(current) >= effective_max_q
                or estimate_vision_request_tokens(state, candidate, image_digests) > effective_max_input_tokens
            ):
                batches.append(current)
                current = {}
        current[qid_s] = q_copy
    if current:
        batches.append(current)
    return batches


def _validate_assets_mapping(assets: Any) -> None:
    """Validate multimodal image assets mapping without echoing raw base64 payloads."""
    if not isinstance(assets, Mapping):
        raise ValueError("assets must be a mapping")
    for asset_id, asset_spec in assets.items():
        if not isinstance(asset_id, str) or not asset_id.strip():
            raise ValueError("asset id must be a non-empty string")
        if not isinstance(asset_spec, Mapping):
            raise ValueError(f"asset {asset_id!r} must be a mapping")
        if asset_spec.get("type") != "image":
            raise ValueError(f"asset {asset_id!r} must have type 'image'")
        fmt = asset_spec.get("format")
        if not isinstance(fmt, str) or fmt not in _VALID_IMAGE_FORMATS:
            raise ValueError(f"asset {asset_id!r} format must be one of png, jpg, jpeg")
        data_b64 = asset_spec.get("data_base64")
        if not isinstance(data_b64, str) or not data_b64:
            raise ValueError(f"asset {asset_id!r} data_base64 must be a non-empty string")
        if data_b64.lstrip().lower().startswith("data:"):
            raise ValueError(f"asset {asset_id!r} data_base64 must not include a data URI prefix")
        if any(ch.isspace() for ch in data_b64):
            raise ValueError(f"asset {asset_id!r} data_base64 must not contain whitespace")
        try:
            base64.b64decode(data_b64.encode("ascii"), validate=True)
        except (UnicodeEncodeError, ValueError, binascii.Error):
            raise ValueError(f"asset {asset_id!r} data_base64 is not valid base64") from None
