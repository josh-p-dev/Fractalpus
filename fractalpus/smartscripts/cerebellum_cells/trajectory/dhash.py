"""Perceptual dHash and multi-scale visual-anchor ring fingerprinting."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

try:
    from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb as _load_png_rgb
except Exception:  # pragma: no cover - optional fallback to grounding_cascade
    _load_png_rgb = None

from ._facade import _facade_attr
from .anchors import DesktopAnchor
from .constants import _HEX_RE
from .validation import _validate_sibling_offsets

__all__ = [
    "compute_dhash_hamming",
    "_clamp_bbox_px",
    "_expand_outer_ring_bbox",
    "_MASK_64",
    "_dhash_64_int_from_rgb_fast",
    "_dhash_64_coarse_match_fast",
    "_dhash_64_hex_from_rgb",
    "_bbox_to_roi_norm_milli",
    "_roi_norm_milli_to_bbox",
    "_compute_sibling_offset_entry",
    "_decode_frame_to_rgb",
    "compute_anchor_ring_fingerprints",
    "populate_desktop_anchor_ring",
]


def compute_dhash_hamming(hash_a: str, hash_b: str) -> int:
    """Compute exact bitwise Hamming distance between two hex perceptual hashes.

    If both inputs are non-empty hex strings of equal length <= 32, returns the
    XOR popcount. Otherwise returns 0 when equal or 64 (fail-closed max drift).
    """
    a = str(hash_a).strip().lower()
    b = str(hash_b).strip().lower()
    if (
        a
        and b
        and len(a) == len(b)
        and len(a) <= 32
        and _HEX_RE.fullmatch(a) is not None
        and _HEX_RE.fullmatch(b) is not None
    ):
        return (int(a, 16) ^ int(b, 16)).bit_count()
    return 0 if a == b else 64


def _clamp_bbox_px(
    bbox: Sequence[int | float],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    x0 = max(0, min(width - 1, int(round(float(bbox[0])))))
    y0 = max(0, min(height - 1, int(round(float(bbox[1])))))
    x1 = max(x0 + 1, min(width, int(round(float(bbox[0]) + float(bbox[2])))))
    y1 = max(y0 + 1, min(height, int(round(float(bbox[1]) + float(bbox[3])))))
    return (x0, y0, x1 - x0, y1 - y0)


def _expand_outer_ring_bbox(
    bbox: tuple[int, int, int, int],
    width: int,
    height: int,
    outer_scale: float = 2.0,
) -> tuple[int, int, int, int]:
    x, y, w, h = bbox
    cx = x + w * 0.5
    cy = y + h * 0.5
    ow = max(w + 2, int(round(w * max(1.2, float(outer_scale)))))
    oh = max(h + 2, int(round(h * max(1.2, float(outer_scale)))))
    ox = int(round(cx - ow * 0.5))
    oy = int(round(cy - oh * 0.5))
    return _clamp_bbox_px((ox, oy, ow, oh), width, height)


_MASK_64: int = (1 << 64) - 1


def _dhash_64_int_from_rgb_fast(
    stride: int,
    rgb: bytes,
    x0: int,
    y0: int,
    cw: int,
    ch: int,
) -> int:
    """Zero-allocation integer 64-bit dHash over a clamped RGB rectangle."""
    hash_val = 0
    bit = 0
    # Precompute 9 column offsets (integer math, zero floats).
    x_offs = [((x0 + (2 * c + 1) * cw // 18) * 3) for c in range(9)]
    for r in range(8):
        py = y0 + (2 * r + 1) * ch // 16
        row_off = py * stride
        off = row_off + x_offs[0]
        prev = rgb[off] * 77 + rgb[off + 1] * 150 + rgb[off + 2] * 29
        for c in range(1, 9):
            off = row_off + x_offs[c]
            lum = rgb[off] * 77 + rgb[off + 1] * 150 + rgb[off + 2] * 29
            if prev > lum + 256:
                hash_val |= 1 << bit
            bit += 1
            prev = lum
    return hash_val


def _dhash_64_coarse_match_fast(
    rgb: bytes,
    base_off: int,
    dx_offs: tuple[int, ...],
    dy_offs: tuple[int, ...],
    target_rows: tuple[int, ...],
    max_hamming: int,
) -> tuple[int, int]:
    """Row-wise early-exit 64-bit dHash matcher for <40ms sliding-window scans."""
    dx0, dx1, dx2, dx3, dx4, dx5, dx6, dx7, dx8 = dx_offs
    hash_val = 0
    err = 0
    for r in range(8):
        rb = base_off + dy_offs[r]
        o = rb + dx0
        l0 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx1
        l1 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx2
        l2 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx3
        l3 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx4
        l4 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx5
        l5 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx6
        l6 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx7
        l7 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        o = rb + dx8
        l8 = rgb[o] * 77 + rgb[o + 1] * 150 + rgb[o + 2] * 29
        row_bits = (
            (1 if l0 > l1 + 256 else 0)
            | (2 if l1 > l2 + 256 else 0)
            | (4 if l2 > l3 + 256 else 0)
            | (8 if l3 > l4 + 256 else 0)
            | (16 if l4 > l5 + 256 else 0)
            | (32 if l5 > l6 + 256 else 0)
            | (64 if l6 > l7 + 256 else 0)
            | (128 if l7 > l8 + 256 else 0)
        )
        err += (row_bits ^ target_rows[r]).bit_count()
        if err > max_hamming:
            return (err, 0)
        hash_val |= row_bits << (r * 8)
    return (err, hash_val)


def _dhash_64_hex_from_rgb(
    width: int,
    height: int,
    rgb: bytes,
    bbox: Sequence[int | float],
    *,
    fast_point_sample: bool = False,
) -> str:
    """Compute a 64-bit horizontal-gradient dHash hex string over ``bbox``."""
    x0, y0, cw, ch = _clamp_bbox_px(bbox, width, height)
    stride = width * 3
    target_w, target_h = 9, 8
    hash_val = 0
    bit = 0

    if fast_point_sample:
        for r in range(target_h):
            py = y0 + min(ch - 1, int((r + 0.5) * ch / target_h))
            row_off = py * stride
            prev = 0.0
            for c in range(target_w):
                px = x0 + min(cw - 1, int((c + 0.5) * cw / target_w))
                off = row_off + px * 3
                lum = 0.299 * rgb[off] + 0.587 * rgb[off + 1] + 0.114 * rgb[off + 2]
                if c > 0:
                    if prev > lum + 1.0:
                        hash_val |= 1 << bit
                    bit += 1
                prev = lum
        return f"{hash_val:016x}"

    scale_x = cw / target_w
    scale_y = ch / target_h
    for r in range(target_h):
        iy0 = y0 + int(math.floor(r * scale_y))
        iy1 = min(y0 + ch, max(iy0 + 1, y0 + int(math.ceil((r + 1) * scale_y))))
        prev = 0.0
        for c in range(target_w):
            ix0 = x0 + int(math.floor(c * scale_x))
            ix1 = min(x0 + cw, max(ix0 + 1, x0 + int(math.ceil((c + 1) * scale_x))))
            acc = 0.0
            cnt = 0
            for py in range(iy0, iy1):
                row_off = py * stride
                for px in range(ix0, ix1):
                    off = row_off + px * 3
                    acc += 0.299 * rgb[off] + 0.587 * rgb[off + 1] + 0.114 * rgb[off + 2]
                    cnt += 1
            lum = acc / cnt if cnt else 0.0
            if c > 0:
                if prev > lum + 1.0:
                    hash_val |= 1 << bit
                bit += 1
            prev = lum
    return f"{hash_val:016x}"


def _bbox_to_roi_norm_milli(
    bbox: Sequence[int | float],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    x, y, w, h = _clamp_bbox_px(bbox, width, height)
    nx = max(0, min(1000, int(round(x * 1000.0 / max(1, width)))))
    ny = max(0, min(1000, int(round(y * 1000.0 / max(1, height)))))
    nw = max(1, min(1000, int(round(w * 1000.0 / max(1, width)))))
    nh = max(1, min(1000, int(round(h * 1000.0 / max(1, height)))))
    return (nx, ny, nw, nh)


def _roi_norm_milli_to_bbox(
    roi: Sequence[int],
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    nx, ny, nw, nh = int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])
    x = int(round(nx * width / 1000.0))
    y = int(round(ny * height / 1000.0))
    w = max(4, int(round(nw * width / 1000.0)))
    h = max(4, int(round(nh * height / 1000.0)))
    return _clamp_bbox_px((x, y, w, h), width, height)


def _compute_sibling_offset_entry(
    target_roi: Sequence[int],
    sib_roi: Sequence[int],
    *,
    role: str = "",
    label: str = "",
    dhash: str = "",
) -> dict[str, Any]:
    tcx = target_roi[0] + target_roi[2] * 0.5
    tcy = target_roi[1] + target_roi[3] * 0.5
    scx = sib_roi[0] + sib_roi[2] * 0.5
    scy = sib_roi[1] + sib_roi[3] * 0.5
    entry: dict[str, Any] = {
        "dx_milli": max(-1000, min(1000, int(round(scx - tcx)))),
        "dy_milli": max(-1000, min(1000, int(round(scy - tcy)))),
    }
    if role:
        entry["role"] = str(role)
    if label:
        entry["label"] = str(label)
    if dhash:
        entry["dhash"] = str(dhash)
    return entry


def _decode_frame_to_rgb(
    *,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
) -> tuple[int, int, bytes] | None:
    if (
        frame_rgb is not None
        and isinstance(frame_rgb, (tuple, list))
        and len(frame_rgb) == 3
        and type(frame_rgb[0]) is int
        and type(frame_rgb[1]) is int
        and isinstance(frame_rgb[2], (bytes, bytearray))
    ):
        w, h, raw = int(frame_rgb[0]), int(frame_rgb[1]), bytes(frame_rgb[2])
        if w > 0 and h > 0 and len(raw) == w * h * 3:
            return (w, h, raw)
    if isinstance(image_bytes, (bytes, bytearray)) and len(image_bytes) > 0:
        raw_bytes = bytes(image_bytes)
        load_png_rgb_fn = _facade_attr("_load_png_rgb", _load_png_rgb)
        if load_png_rgb_fn is not None and raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            try:
                try:
                    decoded = load_png_rgb_fn(raw_bytes, force_stdlib=True)
                except Exception:
                    decoded = load_png_rgb_fn(raw_bytes)
                if (
                    isinstance(decoded, (tuple, list))
                    and len(decoded) == 3
                    and int(decoded[0]) > 0
                    and int(decoded[1]) > 0
                ):
                    return (int(decoded[0]), int(decoded[1]), bytes(decoded[2]))
            except Exception:
                return None
        try:
            from fractalpus.ghost_hands import grounding_cascade as _gc

            decode_fn = getattr(_gc, "decode_image_rgb", None)
            if callable(decode_fn):
                decoded = decode_fn(raw_bytes)
                if (
                    isinstance(decoded, (tuple, list))
                    and len(decoded) == 3
                    and int(decoded[0]) > 0
                    and int(decoded[1]) > 0
                ):
                    return (int(decoded[0]), int(decoded[1]), bytes(decoded[2]))
        except Exception:
            return None
    return None


def compute_anchor_ring_fingerprints(
    bbox: Sequence[int | float],
    *,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    siblings: Sequence[Mapping[str, Any]] | None = None,
    outer_scale: float = 2.0,
) -> dict[str, Any]:
    """Compute multi-scale inner+outer 64-bit dHash ring & normalized sibling offsets."""
    decoded = _decode_frame_to_rgb(frame_rgb=frame_rgb, image_bytes=image_bytes)
    if decoded is None:
        return {}
    width, height, rgb = decoded
    inner_bbox = _clamp_bbox_px(bbox, width, height)
    outer_bbox = _expand_outer_ring_bbox(inner_bbox, width, height, outer_scale=outer_scale)
    inner_hash = _dhash_64_hex_from_rgb(width, height, rgb, inner_bbox)
    outer_hash = _dhash_64_hex_from_rgb(width, height, rgb, outer_bbox)
    roi_norm = _bbox_to_roi_norm_milli(inner_bbox, width, height)

    sib_offsets: list[dict[str, Any]] = []
    for sib in (siblings or ()):
        if not isinstance(sib, Mapping):
            continue
        sib_bbox = sib.get("bbox")
        sib_roi = sib.get("roi_norm_milli")
        if isinstance(sib_bbox, (list, tuple)) and len(sib_bbox) == 4:
            sib_roi_norm = _bbox_to_roi_norm_milli(sib_bbox, width, height)
            sib_hash = _dhash_64_hex_from_rgb(width, height, rgb, sib_bbox)
        elif isinstance(sib_roi, (list, tuple)) and len(sib_roi) == 4:
            sib_roi_norm = tuple(int(v) for v in sib_roi)  # type: ignore[assignment]
            sib_hash = str(sib.get("dhash") or "")
        else:
            continue
        sib_offsets.append(
            _compute_sibling_offset_entry(
                roi_norm,
                sib_roi_norm,
                role=str(sib.get("role") or ""),
                label=str(sib.get("label") or sib.get("name") or ""),
                dhash=sib_hash,
            )
        )

    return {
        "inner_ring_dhash": inner_hash,
        "outer_ring_dhash": outer_hash,
        "pixel_hash_anchor": inner_hash,
        "roi_norm_milli": roi_norm,
        "sibling_offsets": _validate_sibling_offsets(sib_offsets),
    }


def populate_desktop_anchor_ring(
    anchor: DesktopAnchor,
    *,
    bbox: Sequence[int | float] | None = None,
    frame_rgb: tuple[int, int, bytes] | None = None,
    image_bytes: bytes | None = None,
    siblings: Sequence[Mapping[str, Any]] | None = None,
    outer_scale: float = 2.0,
    overwrite: bool = False,
) -> bool:
    """Populate multi-scale visual-anchor ring fields on ``anchor`` in-place.

    Returns True if any ring field was populated or updated.
    """
    decoded = _decode_frame_to_rgb(frame_rgb=frame_rgb, image_bytes=image_bytes)
    if decoded is None:
        return False
    width, height, _rgb = decoded
    resolved_bbox: Sequence[int | float] | None = bbox
    if resolved_bbox is None and anchor.roi_norm_milli is not None:
        resolved_bbox = _roi_norm_milli_to_bbox(anchor.roi_norm_milli, width, height)
    if resolved_bbox is None or len(resolved_bbox) != 4:
        return False

    fp = compute_anchor_ring_fingerprints(
        resolved_bbox,
        frame_rgb=decoded,
        siblings=siblings,
        outer_scale=outer_scale,
    )
    if not fp:
        return False

    changed = False
    if overwrite or not anchor.inner_ring_dhash:
        anchor.inner_ring_dhash = fp["inner_ring_dhash"]
        changed = True
    if overwrite or not anchor.outer_ring_dhash:
        anchor.outer_ring_dhash = fp["outer_ring_dhash"]
        changed = True
    if overwrite or not anchor.pixel_hash_anchor:
        anchor.pixel_hash_anchor = fp["pixel_hash_anchor"]
        changed = True
    if overwrite or anchor.roi_norm_milli is None:
        anchor.roi_norm_milli = fp["roi_norm_milli"]
        changed = True
    if fp["sibling_offsets"] and (overwrite or not anchor.sibling_offsets):
        anchor.sibling_offsets = fp["sibling_offsets"]
        changed = True
    return changed
