# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Frame delta hashing, pure-stdlib PNG decoding, and ROI diff verification.

Pure Python 3.10+ standard library with an optional Pillow fast-path when installed.
Never writes raw image bytes or screenshots into receipts.
"""

from __future__ import annotations

import hashlib
import io
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = ["FrameDelta", "compute_frame_delta"]

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional fast-path
    _PILImage = None


@dataclass(frozen=True)
class FrameDelta:
    """Privacy-safe summary of visual delta between two frames."""

    before_hash: str
    after_hash: str
    before_phash: str | None
    after_phash: str | None
    phash_hamming_distance: int | None
    changed_ratio: float
    roi_delta: dict[str, Any]
    is_zero_change: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize this FrameDelta to a JSON-safe dictionary."""
        return {
            "before_hash": self.before_hash,
            "after_hash": self.after_hash,
            "before_phash": self.before_phash,
            "after_phash": self.after_phash,
            "phash_hamming_distance": self.phash_hamming_distance,
            "changed_ratio": self.changed_ratio,
            "roi_delta": dict(self.roi_delta),
            "is_zero_change": self.is_zero_change,
        }


def _read_bytes(source: Path | str | bytes) -> bytes:
    if isinstance(source, (bytes, bytearray, memoryview)):
        return bytes(source)
    return Path(source).read_bytes()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_png_dimensions(data: bytes) -> tuple[int, int] | None:
    """Cheaply parse (width, height) from a PNG IHDR chunk without decoding pixels."""
    if len(data) < 24 or data[:8] != _PNG_SIGNATURE:
        return None
    length, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_type != b"IHDR" or length < 8 or len(data) < 24:
        return None
    width, height = struct.unpack(">II", data[16:24])
    if width <= 0 or height <= 0:
        return None
    return width, height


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


def _decode_png_stdlib(data: bytes) -> tuple[int, int, int, bytes] | None:
    """Decode an 8-bit RGB (type 2) or RGBA (type 6) non-interlaced PNG using stdlib only.

    Supports all 5 PNG scanline filters: 0 None, 1 Sub, 2 Up, 3 Average, 4 Paeth.
    Returns (width, height, channels, raw_pixels) or None on unsupported/invalid input.
    """
    if len(data) < 33 or data[:8] != _PNG_SIGNATURE:
        return None

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    compression = 0
    filter_method = 0
    interlace = 0
    ihdr_seen = False
    idat_parts: list[bytes] = []

    data_len = len(data)
    while pos + 8 <= data_len:
        length, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        chunk_end = pos + length
        if chunk_end + 4 > data_len:
            return None
        chunk_data = data[pos:chunk_end]
        pos = chunk_end + 4  # skip CRC

        if chunk_type == b"IHDR":
            if length < 13:
                return None
            (
                width,
                height,
                bit_depth,
                color_type,
                compression,
                filter_method,
                interlace,
            ) = struct.unpack(">IIBBBBB", chunk_data[:13])
            ihdr_seen = True
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if not ihdr_seen or not idat_parts:
        return None
    if width <= 0 or height <= 0:
        return None
    if bit_depth != 8 or compression != 0 or filter_method != 0 or interlace != 0:
        return None
    if color_type == 2:
        channels = 3
    elif color_type == 6:
        channels = 4
    else:
        return None

    try:
        raw_scanlines = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return None

    stride = width * channels
    expected_len = height * (stride + 1)
    if len(raw_scanlines) != expected_len:
        return None

    out = bytearray(height * stride)
    prev_row = bytearray(stride)
    bpp = channels
    in_pos = 0
    out_pos = 0

    for _ in range(height):
        filter_type = raw_scanlines[in_pos]
        in_pos += 1
        row = bytearray(raw_scanlines[in_pos : in_pos + stride])
        in_pos += stride

        if filter_type == 0:
            pass
        elif filter_type == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif filter_type == 2:
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif filter_type == 3:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                row[i] = (row[i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:
            for i in range(stride):
                left = row[i - bpp] if i >= bpp else 0
                up = prev_row[i]
                up_left = prev_row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            return None

        out[out_pos : out_pos + stride] = row
        prev_row = row
        out_pos += stride

    return width, height, channels, bytes(out)


def _decode_image(data: bytes) -> tuple[int, int, int, bytes] | None:
    """Decode PNG/image bytes using Pillow if available, else pure-stdlib PNG decoder."""
    if _PILImage is not None:
        try:
            with _PILImage.open(io.BytesIO(data)) as img:
                mode = img.mode
                if mode not in ("RGB", "RGBA"):
                    img = img.convert("RGBA" if "A" in mode else "RGB")
                channels = 4 if img.mode == "RGBA" else 3
                width, height = img.size
                if width <= 0 or height <= 0:
                    return None
                return width, height, channels, img.tobytes()
        except Exception:  # noqa: BLE001, S110 - fall back cleanly to stdlib PNG decoder
            pass
    return _decode_png_stdlib(data)


def _compute_dhash(width: int, height: int, channels: int, pixels: bytes) -> str:
    """Compute a 64-bit hex dHash via 9x8 grayscale box-average downsample."""
    tw, th = 9, 8
    gray = [[0] * tw for _ in range(th)]
    stride = width * channels

    for ty in range(th):
        y0 = (ty * height) // th
        y1 = max(y0 + 1, ((ty + 1) * height) // th)
        y1 = min(y1, height)
        for tx in range(tw):
            x0 = (tx * width) // tw
            x1 = max(x0 + 1, ((tx + 1) * width) // tw)
            x1 = min(x1, width)
            total = 0
            count = 0
            for y in range(y0, y1):
                row_off = y * stride
                for x in range(x0, x1):
                    idx = row_off + x * channels
                    r = pixels[idx]
                    g = pixels[idx + 1]
                    b = pixels[idx + 2]
                    total += (299 * r + 587 * g + 114 * b) // 1000
                    count += 1
            gray[ty][tx] = total // count if count else 0

    bits = 0
    for ty in range(th):
        row = gray[ty]
        for tx in range(tw - 1):
            bits = (bits << 1) | (1 if row[tx] > row[tx + 1] else 0)
    return f"{bits:016x}"


def _clamp_roi(
    roi: tuple[int, int, int, int], width: int, height: int
) -> tuple[int, int, int, int]:
    x, y, w, h = roi
    x0 = max(0, min(int(x), width))
    y0 = max(0, min(int(y), height))
    x1 = max(x0, min(int(x) + int(w), width))
    y1 = max(y0, min(int(y) + int(h), height))
    return x0, y0, x1 - x0, y1 - y0


def _crop_pixels(
    pixels: bytes, width: int, channels: int, box: tuple[int, int, int, int]
) -> bytes:
    x, y, w, h = box
    if w <= 0 or h <= 0:
        return b""
    stride = width * channels
    row_bytes = w * channels
    buf = bytearray(h * row_bytes)
    dst = 0
    for row in range(y, y + h):
        src = row * stride + x * channels
        buf[dst : dst + row_bytes] = pixels[src : src + row_bytes]
        dst += row_bytes
    return bytes(buf)


def _changed_pixel_ratio(
    pixels_a: bytes,
    channels_a: int,
    pixels_b: bytes,
    channels_b: int,
    pixel_count: int,
    pixel_tolerance: int,
) -> float:
    if pixel_count <= 0:
        return 0.0
    if channels_a == channels_b and pixel_tolerance == 0 and pixels_a == pixels_b:
        return 0.0

    tol = max(0, int(pixel_tolerance))
    changed = 0
    if channels_a == channels_b:
        ch = channels_a
        if ch == 3:
            for i in range(0, pixel_count * 3, 3):
                if (
                    abs(pixels_a[i] - pixels_b[i]) > tol
                    or abs(pixels_a[i + 1] - pixels_b[i + 1]) > tol
                    or abs(pixels_a[i + 2] - pixels_b[i + 2]) > tol
                ):
                    changed += 1
        else:
            for i in range(0, pixel_count * 4, 4):
                if (
                    abs(pixels_a[i] - pixels_b[i]) > tol
                    or abs(pixels_a[i + 1] - pixels_b[i + 1]) > tol
                    or abs(pixels_a[i + 2] - pixels_b[i + 2]) > tol
                    or abs(pixels_a[i + 3] - pixels_b[i + 3]) > tol
                ):
                    changed += 1
    else:
        for p in range(pixel_count):
            ia = p * channels_a
            ib = p * channels_b
            aa = pixels_a[ia + 3] if channels_a == 4 else 255
            ab = pixels_b[ib + 3] if channels_b == 4 else 255
            if (
                abs(pixels_a[ia] - pixels_b[ib]) > tol
                or abs(pixels_a[ia + 1] - pixels_b[ib + 1]) > tol
                or abs(pixels_a[ia + 2] - pixels_b[ib + 2]) > tol
                or abs(aa - ab) > tol
            ):
                changed += 1

    return changed / pixel_count


def compute_frame_delta(
    before: Path | str | bytes,
    after: Path | str | bytes,
    *,
    roi: tuple[int, int, int, int] | None = None,
    pixel_tolerance: int = 0,
    zero_change_threshold: float = 0.0005,
) -> FrameDelta:
    """Compute privacy-safe visual delta metrics between two frames."""
    before_bytes = _read_bytes(before)
    after_bytes = _read_bytes(after)
    before_hash = _sha256_hex(before_bytes)
    after_hash = _sha256_hex(after_bytes)

    # Fast short-circuit for byte-identical payloads without full pixel decode.
    if before_bytes == after_bytes:
        dims = _parse_png_dimensions(before_bytes)
        dim_list = [dims[0], dims[1]] if dims is not None else None
        if roi is not None:
            if dims is not None:
                cx, cy, cw, ch = _clamp_roi(roi, dims[0], dims[1])
                roi_box: list[int] | None = [cx, cy, cw, ch]
            else:
                roi_box = [int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])]
        else:
            roi_box = None
        return FrameDelta(
            before_hash=before_hash,
            after_hash=after_hash,
            before_phash=None,
            after_phash=None,
            phash_hamming_distance=0,
            changed_ratio=0.0,
            roi_delta={
                "roi_box": roi_box,
                "roi_changed_ratio": 0.0,
                "roi_before_hash": before_hash,
                "roi_after_hash": after_hash,
                "dimensions_before": dim_list,
                "dimensions_after": dim_list,
            },
            is_zero_change=True,
        )

    decoded_before = _decode_image(before_bytes)
    decoded_after = _decode_image(after_bytes)

    if decoded_before is None or decoded_after is None:
        dim_before = (
            [decoded_before[0], decoded_before[1]]
            if decoded_before is not None
            else (_list_dims(_parse_png_dimensions(before_bytes)))
        )
        dim_after = (
            [decoded_after[0], decoded_after[1]]
            if decoded_after is not None
            else (_list_dims(_parse_png_dimensions(after_bytes)))
        )
        roi_box = (
            [int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])]
            if roi is not None
            else None
        )
        fallback_ratio = 0.0 if before_bytes == after_bytes else 1.0
        before_phash = (
            _compute_dhash(*decoded_before) if decoded_before is not None else None
        )
        after_phash = (
            _compute_dhash(*decoded_after) if decoded_after is not None else None
        )
        phash_dist = (
            (int(before_phash, 16) ^ int(after_phash, 16)).bit_count()
            if before_phash is not None and after_phash is not None
            else None
        )
        return FrameDelta(
            before_hash=before_hash,
            after_hash=after_hash,
            before_phash=before_phash,
            after_phash=after_phash,
            phash_hamming_distance=phash_dist,
            changed_ratio=fallback_ratio,
            roi_delta={
                "roi_box": roi_box,
                "roi_changed_ratio": fallback_ratio,
                "roi_before_hash": before_hash,
                "roi_after_hash": after_hash,
                "dimensions_before": dim_before,
                "dimensions_after": dim_after,
            },
            is_zero_change=fallback_ratio <= zero_change_threshold,
        )

    w1, h1, ch1, px1 = decoded_before
    w2, h2, ch2, px2 = decoded_after
    before_phash = _compute_dhash(w1, h1, ch1, px1)
    after_phash = _compute_dhash(w2, h2, ch2, px2)
    phash_dist = (int(before_phash, 16) ^ int(after_phash, 16)).bit_count()

    if (w1, h1) != (w2, h2):
        roi_box = (
            [int(roi[0]), int(roi[1]), int(roi[2]), int(roi[3])]
            if roi is not None
            else None
        )
        return FrameDelta(
            before_hash=before_hash,
            after_hash=after_hash,
            before_phash=before_phash,
            after_phash=after_phash,
            phash_hamming_distance=phash_dist,
            changed_ratio=1.0,
            roi_delta={
                "roi_box": roi_box,
                "roi_changed_ratio": 1.0,
                "roi_before_hash": before_hash,
                "roi_after_hash": after_hash,
                "dimensions_before": [w1, h1],
                "dimensions_after": [w2, h2],
            },
            is_zero_change=False,
        )

    changed_ratio = _changed_pixel_ratio(
        px1, ch1, px2, ch2, w1 * h1, pixel_tolerance
    )

    if roi is not None:
        clamped = _clamp_roi(roi, w1, h1)
        cx, cy, cw, ch = clamped
        roi_px1 = _crop_pixels(px1, w1, ch1, clamped)
        roi_px2 = _crop_pixels(px2, w2, ch2, clamped)
        roi_changed_ratio = _changed_pixel_ratio(
            roi_px1, ch1, roi_px2, ch2, cw * ch, pixel_tolerance
        )
        roi_before_hash = _sha256_hex(roi_px1)
        roi_after_hash = _sha256_hex(roi_px2)
        roi_box = [cx, cy, cw, ch]
        effective_ratio = roi_changed_ratio
    else:
        roi_changed_ratio = changed_ratio
        roi_before_hash = None
        roi_after_hash = None
        roi_box = None
        effective_ratio = changed_ratio

    return FrameDelta(
        before_hash=before_hash,
        after_hash=after_hash,
        before_phash=before_phash,
        after_phash=after_phash,
        phash_hamming_distance=phash_dist,
        changed_ratio=changed_ratio,
        roi_delta={
            "roi_box": roi_box,
            "roi_changed_ratio": roi_changed_ratio,
            "roi_before_hash": roi_before_hash,
            "roi_after_hash": roi_after_hash,
            "dimensions_before": [w1, h1],
            "dimensions_after": [w2, h2],
        },
        is_zero_change=effective_ratio <= zero_change_threshold,
    )


def _list_dims(dims: tuple[int, int] | None) -> list[int] | None:
    return [dims[0], dims[1]] if dims is not None else None
