"""Fast image decoding (PNG/JPEG/PPM/SVG) and raw RGB buffer helpers."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

try:
    import numpy as _np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional fast-path
    _np = None

try:
    from PIL import Image as _PILImage  # type: ignore[import-not-found]
    from PIL import ImageChops as _PILImageChops
    from PIL import ImageStat as _PILImageStat
    from PIL import PngImagePlugin as _PILPngImagePlugin
except Exception:  # pragma: no cover - optional fast-path
    _PILImage = None
    _PILImageChops = None
    _PILImageStat = None
    _PILPngImagePlugin = None

from fractalpus.ghost_hands.jev_vision_pyramid import load_png_rgb
from fractalpus.ghost_hands.visual_cells.models import (
    _JPEG_MAGIC,
    _PNG_MAGIC,
)
from fractalpus.ghost_hands.visual_cells.svg_and_dom import rasterize_svg_to_rgb


def _read_raw_bytes(source: bytes | str | Path) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    return Path(source).read_bytes()


def _decode_pil_rgb(raw: bytes, fmt: str, *, as_np: bool = False) -> tuple[int, int, Any]:
    """Decode PNG/JPEG bytes via Pillow into ``(width, height, rgb_bytes_or_ndarray)``."""
    im_ctx = None
    if fmt == "PNG" and _PILPngImagePlugin is not None:
        try:
            im_ctx = _PILPngImagePlugin.PngImageFile(io.BytesIO(raw))
        except Exception:
            im_ctx = None
    if im_ctx is None:
        im_ctx = _PILImage.open(io.BytesIO(raw), formats=(fmt,))
    with im_ctx as im:
        im_rgb = im if im.mode == "RGB" else im.convert("RGB")
        w, h = im_rgb.size
        if as_np and _np is not None:
            return w, h, _np.asarray(im_rgb, dtype=_np.uint8)
        return w, h, im_rgb.tobytes()


def _decode_image_rgb_fast(raw: bytes) -> tuple[int, int, Any]:
    """Decode PNG/JPEG/PPM/SVG bytes into ``(width, height, rgb_bytes_or_ndarray)``."""
    if raw.startswith(_PNG_MAGIC):
        if _PILImage is not None:
            try:
                return _decode_pil_rgb(raw, "PNG", as_np=True)
            except Exception:
                pass
        return load_png_rgb(raw)
    if raw.startswith(_JPEG_MAGIC):
        if _PILImage is None:
            raise ValueError("JPEG decoding requires Pillow")
        try:
            return _decode_pil_rgb(raw, "JPEG", as_np=True)
        except Exception as exc:
            raise ValueError(f"Failed to decode JPEG image: {exc}") from exc
    if raw[:2] in (b"P6", b"P3"):
        return load_ppm_rgb(raw)
    text = raw.decode("utf-8", errors="replace")
    if "<svg" in text.lower():
        return rasterize_svg_to_rgb(text)
    raise ValueError("Unsupported image format; expected PNG, JPEG, PPM (P6/P3), or SVG")


def _decode_image_rgb_from_bytes(raw: bytes) -> tuple[int, int, bytes]:
    """Decode PNG, JPEG, PPM, or SVG bytes into ``(width, height, rgb_bytes)``."""
    w, h, rgb = _decode_image_rgb_fast(raw)
    if _np is not None and isinstance(rgb, _np.ndarray):
        return w, h, rgb.tobytes()
    return w, h, rgb


def _rgb_buffers_equal(a: Any, b: Any) -> bool:
    """Compare two RGB buffers (bytes or uint8 ndarrays) for exact equality."""
    if a is b:
        return True
    if _np is not None and (isinstance(a, _np.ndarray) or isinstance(b, _np.ndarray)):
        arr_a = a if isinstance(a, _np.ndarray) else _np.frombuffer(a, dtype=_np.uint8)
        arr_b = b if isinstance(b, _np.ndarray) else _np.frombuffer(b, dtype=_np.uint8)
        if arr_a.shape != arr_b.shape:
            if arr_a.size != arr_b.size:
                return False
            arr_a = arr_a.reshape(-1)
            arr_b = arr_b.reshape(-1)
        return bool(_np.array_equal(arr_a, arr_b))
    return bool(a == b)


def _is_uniform_rgb(rgb: Any) -> bool:
    """Return True if all RGB pixels in ``rgb`` (bytes or ndarray) are identical."""
    if _np is not None:
        if isinstance(rgb, _np.ndarray):
            if rgb.size < 3 or (rgb.size % 3) != 0:
                return False
            flat = rgb.reshape((-1, 3))
        else:
            if len(rgb) < 3 or (len(rgb) % 3) != 0:
                return False
            flat = _np.frombuffer(rgb, dtype=_np.uint8).reshape((-1, 3))
        p0 = flat[0]
        if not (
            _np.array_equal(flat[-1], p0)
            and _np.array_equal(flat[flat.shape[0] // 2], p0)
        ):
            return False
        return bool(_np.all(flat == p0))
    if len(rgb) < 3:
        return False
    first_px = rgb[:3]
    return bool(rgb == first_px * (len(rgb) // 3))


def load_ppm_rgb(source: bytes | str | Path) -> tuple[int, int, bytes]:
    """Parse a binary P6 or ASCII P3 PPM image into ``(width, height, rgb_bytes)``."""
    data = _read_raw_bytes(source)
    if len(data) < 3 or data[:2] not in (b"P6", b"P3"):
        raise ValueError("Not a valid P6 or P3 PPM image")

    magic = data[:2].decode("ascii")
    idx = 2
    n = len(data)
    tokens: list[bytes] = []

    while len(tokens) < 3 and idx < n:
        ch = data[idx : idx + 1]
        if ch in (b" ", b"\t", b"\r", b"\n"):
            idx += 1
            continue
        if ch == b"#":
            nl = data.find(b"\n", idx)
            idx = n if nl == -1 else nl + 1
            continue
        start = idx
        while idx < n and data[idx : idx + 1] not in (b" ", b"\t", b"\r", b"\n", b"#"):
            idx += 1
        tokens.append(data[start:idx])

    if len(tokens) < 3:
        raise ValueError("Truncated PPM header")

    width = int(tokens[0])
    height = int(tokens[1])
    maxval = int(tokens[2])
    if width <= 0 or height <= 0 or maxval <= 0 or maxval > 65535:
        raise ValueError(f"Invalid PPM dimensions or maxval: {width}x{height} max={maxval}")

    # Skip single whitespace byte after maxval
    if idx < n and data[idx : idx + 1] in (b" ", b"\t", b"\r", b"\n"):
        idx += 1

    expected = width * height * 3
    if magic == "P6":
        pixel_bytes = data[idx:]
        if maxval != 255:
            scale = 255.0 / maxval
            pixel_bytes = bytes(min(255, int(round(b * scale))) for b in pixel_bytes[:expected])
        if len(pixel_bytes) < expected:
            raise ValueError(f"Truncated P6 pixel data: got {len(pixel_bytes)}, expected {expected}")
        return width, height, pixel_bytes[:expected]

    # P3 ASCII
    text_tokens = data[idx:].decode("ascii", errors="replace").split()
    if len(text_tokens) < expected:
        raise ValueError(f"Truncated P3 pixel data: got {len(text_tokens)}, expected {expected}")
    scale = 255.0 / maxval if maxval != 255 else 1.0
    rgb = bytes(min(255, max(0, int(round(int(tok) * scale)))) for tok in text_tokens[:expected])
    return width, height, rgb


def _rgb_to_rgba_bytes(rgb: Any, w: int, h: int) -> bytes:
    """Convert raw RGB bytes or ``(H, W, 3)`` uint8 ndarray to tightly packed RGBA bytes."""
    if _np is not None:
        if isinstance(rgb, _np.ndarray):
            arr = (
                rgb
                if rgb.shape == (h, w, 3) and rgb.dtype == _np.uint8
                else _np.asarray(rgb, dtype=_np.uint8).reshape((h, w, 3))
            )
        else:
            arr = _np.frombuffer(rgb, dtype=_np.uint8).reshape((h, w, 3))
        rgba = _np.empty((h, w, 4), dtype=_np.uint8)
        rgba[:, :, :3] = arr
        rgba[:, :, 3] = 255
        return rgba.tobytes()

    raw = bytes(rgb)
    out = bytearray(w * h * 4)
    src_i = 0
    dst_i = 0
    total = w * h
    for _ in range(total):
        out[dst_i] = raw[src_i]
        out[dst_i + 1] = raw[src_i + 1]
        out[dst_i + 2] = raw[src_i + 2]
        out[dst_i + 3] = 255
        src_i += 3
        dst_i += 4
    return bytes(out)


def _load_image_rgb_any(source: bytes | str | Path) -> tuple[int, int, bytes, bytes]:
    """Load PNG, PPM, or SVG into ``(width, height, rgb_bytes, raw_bytes)``."""
    raw = _read_raw_bytes(source)
    w, h, rgb = _decode_image_rgb_from_bytes(raw)
    return w, h, rgb, raw
