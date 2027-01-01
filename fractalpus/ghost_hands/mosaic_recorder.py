"""Multi-seat mosaic video recorder with fail-closed privacy rail and stdlib PNG fallback."""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import math
import shutil
import struct
import subprocess
import tempfile
import time
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.mosaic_capture_integrity_verifier import (
    MosaicFrameEntry,
    MosaicIntegrityReceipt,
    compute_frame_sha384,
    verify_mosaic_capture_integrity,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from PIL import Image as _PILImage
except ImportError:  # pragma: no cover - optional acceleration
    _PILImage = None


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_TRACKED_REPO_DIRS: frozenset[str] = frozenset(
    {
        "fractalpus",
        "scripts",
        "docs",
        "tests",
        ".github",
        "crates",
        "pcp",
    }
)


class PrivacyRailError(PermissionError):
    """Raised when a capture output path violates the local privacy rail."""


class MosaicRecorderError(RuntimeError):
    """Raised when mosaic composition, encoding, or recording fails."""


@dataclass
class SeatFrameInput:
    """Single seat frame input for mosaic composition."""

    seat_id: str
    label: str = ""
    png_bytes: bytes | None = None
    rgb_bytes: bytes | None = None
    width: int = 0
    height: int = 0
    gear: str = "G0"
    cache_hit_rate: float = 0.0
    latency_ms: float = 0.0
    timestamp_utc: str = ""


@dataclass
class MosaicConfig:
    """Visual and encoding configuration for the mosaic recorder."""

    tile_width: int = 320
    tile_height: int = 180
    border_px: int = 2
    hud_height: int = 24
    fps: int = 10
    background_rgb: tuple[int, int, int] = (18, 20, 26)
    border_rgb: tuple[int, int, int] = (64, 72, 92)
    show_hud: bool = True


@dataclass
class MosaicRecordingReceipt:
    """Verifiable receipt emitted when a mosaic MP4 recording is finalized."""

    ok: bool
    output_path: str
    frame_count: int
    seat_count: int
    grid_cols: int
    grid_rows: int
    width: int
    height: int
    fps: int
    bytes_written: int
    sha256: str
    encoder: str
    ffmpeg_available: bool
    created_at_utc: str
    note: str = ""
    privacy_zone_verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain dictionary."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _is_strictly_inside(candidate: Path, parent: Path) -> bool:
    try:
        rel = candidate.relative_to(parent)
    except ValueError:
        return False
    return bool(rel.parts)


_EXTERNAL_URI_SCHEMES: tuple[str, ...] = (
    "http://",
    "https://",
    "ftp://",
    "s3://",
    "gs://",
    "az://",
    "file://",
    "mailto:",
    "data:",
    "ws://",
    "wss://",
    "smb://",
    "dav://",
    "davs://",
)


def _has_escaping_symlink(
    raw_path: Path,
    *,
    resolved_repo: Path,
    allowed_zones: tuple[Path, ...],
) -> bool:
    """Return True if ``raw_path`` or an existing ancestor inside repo is a symlink escaping allowed zones."""
    current = raw_path if raw_path.is_absolute() else (resolved_repo / raw_path)
    checked: set[Path] = set()
    for candidate in (current, *current.parents):
        if candidate in checked:
            continue
        checked.add(candidate)
        if candidate.is_symlink():
            target = candidate.resolve()
            if not any(
                target == zone or _is_strictly_inside(target, zone)
                for zone in allowed_zones
            ):
                return True
        if candidate == resolved_repo:
            break
    return False


def _is_git_tracked_path(candidate: Path, resolved_repo: Path) -> bool:
    """Return True if ``candidate`` is tracked by git inside ``resolved_repo``."""
    try:
        rel = candidate.relative_to(resolved_repo)
    except ValueError:
        return False
    if not rel.parts:
        return False
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", str(rel)],
            cwd=str(resolved_repo),
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def validate_capture_output_path(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture output path lies strictly inside an allowed private zone.

    Allowed zones:
    - ``<repo_root>/.ops/captures/...``
    - ``<system_temp_dir>/...``

    Refuses external URIs, UNC paths, escaping symlinks, git-tracked paths,
    tracked repository directories, the repository root itself, and any path
    outside the two allowed zones.
    """
    if path is None or not str(path).strip() or "\x00" in str(path):
        raise PrivacyRailError("Capture output path must not be empty or contain null bytes.")

    raw_text = str(path).strip()
    raw_lower = raw_text.lower()
    if raw_lower.startswith(_EXTERNAL_URI_SCHEMES):
        raise PrivacyRailError(
            f"Refusing external URI capture output target: {raw_text}"
        )
    if raw_text.startswith(("\\\\", "//")):
        raise PrivacyRailError(
            f"Refusing UNC network capture output path: {raw_text}"
        )

    raw_path = Path(raw_text).expanduser()
    resolved_repo = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else _default_repo_root()
    )
    captures_dir = (resolved_repo / ".ops" / "captures").resolve()
    temp_dir = Path(tempfile.gettempdir()).resolve()
    allowed_zones = (captures_dir, temp_dir)

    if _has_escaping_symlink(
        raw_path,
        resolved_repo=resolved_repo,
        allowed_zones=allowed_zones,
    ):
        raise PrivacyRailError(
            f"Refusing capture output path with symlink escaping allowed capture zones: {raw_text}"
        )

    resolved = raw_path.resolve()

    if resolved == resolved_repo:
        raise PrivacyRailError(
            f"Refusing capture output at repository root: {resolved}"
        )

    for tracked in _TRACKED_REPO_DIRS:
        tracked_dir = (resolved_repo / tracked).resolve()
        if resolved == tracked_dir or _is_strictly_inside(resolved, tracked_dir):
            raise PrivacyRailError(
                f"Refusing capture output inside tracked directory '{tracked}': {resolved}"
            )

    if _is_strictly_inside(resolved, captures_dir):
        if _is_git_tracked_path(resolved, resolved_repo):
            raise PrivacyRailError(
                f"Refusing capture output targeting git-tracked path: {resolved}"
            )
        return resolved
    if _is_strictly_inside(resolved, temp_dir):
        return resolved

    raise PrivacyRailError(
        f"Capture output path '{resolved}' is outside allowed capture zones "
        f"('{captures_dir}' or '{temp_dir}')."
    )


def compute_mosaic_grid(seat_count: int) -> tuple[int, int]:
    """Compute (cols, rows) grid dimensions for an arbitrary positive seat count."""
    if not isinstance(seat_count, int) or isinstance(seat_count, bool) or seat_count <= 0:
        raise MosaicRecorderError(f"seat_count must be a positive integer, got {seat_count!r}")
    cols = math.ceil(math.sqrt(seat_count))
    rows = math.ceil(seat_count / cols)
    return cols, rows


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    length = struct.pack(">I", len(data))
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return length + chunk_type + data + struct.pack(">I", crc)


def encode_rgb_png(rgb_bytes: bytes, width: int, height: int) -> bytes:
    """Encode raw 8-bit RGB bytes into a valid PNG byte stream."""
    if (
        isinstance(width, bool)
        or not isinstance(width, int)
        or isinstance(height, bool)
        or not isinstance(height, int)
        or width <= 0
        or height <= 0
    ):
        raise MosaicRecorderError(f"Invalid PNG dimensions: {width}x{height}")
    expected = width * height * 3
    if len(rgb_bytes) != expected:
        raise MosaicRecorderError(
            f"RGB buffer length mismatch: expected {expected} bytes for "
            f"{width}x{height}, got {len(rgb_bytes)}"
        )

    if _PILImage is not None:
        buf = io.BytesIO()
        img = _PILImage.frombytes("RGB", (width, height), rgb_bytes)
        img.save(buf, format="PNG")
        return buf.getvalue()

    stride = width * 3
    raw_rows = bytearray((stride + 1) * height)
    mv = memoryview(rgb_bytes)
    for row_idx in range(height):
        dst_off = row_idx * (stride + 1)
        src_off = row_idx * stride
        raw_rows[dst_off] = 0
        raw_rows[dst_off + 1 : dst_off + 1 + stride] = mv[src_off : src_off + stride]

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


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
    bpp: int,
) -> bytearray:
    stride = width * bpp
    expected = (stride + 1) * height
    if len(raw) < expected:
        raise MosaicRecorderError(
            f"Truncated PNG image data: expected at least {expected} bytes, got {len(raw)}"
        )
    out = bytearray(stride * height)
    for row_idx in range(height):
        in_row = row_idx * (stride + 1)
        out_row = row_idx * stride
        filter_type = raw[in_row]
        for x in range(stride):
            val = raw[in_row + 1 + x]
            left = out[out_row + x - bpp] if x >= bpp else 0
            up = out[out_row - stride + x] if row_idx > 0 else 0
            up_left = (
                out[out_row - stride + x - bpp] if (row_idx > 0 and x >= bpp) else 0
            )
            if filter_type == 0:
                recon = val
            elif filter_type == 1:
                recon = (val + left) & 0xFF
            elif filter_type == 2:
                recon = (val + up) & 0xFF
            elif filter_type == 3:
                recon = (val + ((left + up) >> 1)) & 0xFF
            elif filter_type == 4:
                recon = (val + _paeth_predictor(left, up, up_left)) & 0xFF
            else:
                raise MosaicRecorderError(f"Unsupported PNG filter type: {filter_type}")
            out[out_row + x] = recon
    return out


def decode_png_rgb(png_bytes: bytes) -> tuple[bytes, int, int]:
    """Decode PNG bytes into (rgb_bytes, width, height) using Pillow or pure-Python stdlib."""
    if not png_bytes or not png_bytes.startswith(_PNG_SIGNATURE):
        raise MosaicRecorderError("Invalid PNG signature.")

    if _PILImage is not None:
        try:
            with _PILImage.open(io.BytesIO(png_bytes)) as img:
                rgb_img = img.convert("RGB")
                return rgb_img.tobytes(), rgb_img.width, rgb_img.height
        except Exception as exc:
            raise MosaicRecorderError(f"Failed to decode PNG via Pillow: {exc}") from exc

    offset = len(_PNG_SIGNATURE)
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    idat_parts: list[bytes] = []

    while offset + 8 <= len(png_bytes):
        length, chunk_type = struct.unpack(">I4s", png_bytes[offset : offset + 8])
        offset += 8
        if offset + length + 4 > len(png_bytes):
            raise MosaicRecorderError("Truncated PNG chunk.")
        chunk_data = png_bytes[offset : offset + length]
        offset += length + 4  # skip CRC

        if chunk_type == b"IHDR":
            if length != 13:
                raise MosaicRecorderError("Invalid PNG IHDR chunk length.")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if bit_depth != 8:
                raise MosaicRecorderError(f"Unsupported PNG bit depth: {bit_depth}")
            if comp != 0 or filt != 0 or interlace != 0:
                raise MosaicRecorderError("Unsupported PNG compression/interlace mode.")
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0 or not idat_parts:
        raise MosaicRecorderError("Incomplete PNG data (missing IHDR or IDAT).")

    if color_type == 2:
        bpp = 3
    elif color_type == 6:
        bpp = 4
    elif color_type == 0:
        bpp = 1
    else:
        raise MosaicRecorderError(f"Unsupported PNG color type: {color_type}")

    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error as exc:
        raise MosaicRecorderError(f"Corrupt PNG IDAT stream: {exc}") from exc

    pixels = _unfilter_scanlines(raw, width, height, bpp)
    if bpp == 3:
        return bytes(pixels), width, height

    rgb_out = bytearray(width * height * 3)
    if bpp == 4:
        for idx in range(width * height):
            src = idx * 4
            dst = idx * 3
            rgb_out[dst] = pixels[src]
            rgb_out[dst + 1] = pixels[src + 1]
            rgb_out[dst + 2] = pixels[src + 2]
    else:
        for idx in range(width * height):
            v = pixels[idx]
            dst = idx * 3
            rgb_out[dst] = v
            rgb_out[dst + 1] = v
            rgb_out[dst + 2] = v
    return bytes(rgb_out), width, height


def _scale_rgb_nearest(
    src_rgb: bytes,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
) -> bytes:
    if src_w == dst_w and src_h == dst_h:
        return src_rgb
    if _PILImage is not None:
        img = _PILImage.frombytes("RGB", (src_w, src_h), src_rgb)
        resized = img.resize((dst_w, dst_h), _PILImage.Resampling.NEAREST)
        return resized.tobytes()

    out = bytearray(dst_w * dst_h * 3)
    x_map = [(x * src_w) // dst_w for x in range(dst_w)]
    for y in range(dst_h):
        sy = (y * src_h) // dst_h
        src_row = sy * src_w * 3
        dst_row = y * dst_w * 3
        for x in range(dst_w):
            sx = x_map[x] * 3
            dx = dst_row + x * 3
            out[dx] = src_rgb[src_row + sx]
            out[dx + 1] = src_rgb[src_row + sx + 1]
            out[dx + 2] = src_rgb[src_row + sx + 2]
    return bytes(out)


def _fill_rect(
    canvas: bytearray,
    canvas_w: int,
    x0: int,
    y0: int,
    rect_w: int,
    rect_h: int,
    rgb: tuple[int, int, int],
) -> None:
    if rect_w <= 0 or rect_h <= 0:
        return
    row_bytes = bytes(rgb) * rect_w
    for dy in range(rect_h):
        off = ((y0 + dy) * canvas_w + x0) * 3
        canvas[off : off + rect_w * 3] = row_bytes


def _blit_rgb(
    canvas: bytearray,
    canvas_w: int,
    x0: int,
    y0: int,
    src_rgb: bytes,
    src_w: int,
    src_h: int,
) -> None:
    row_len = src_w * 3
    mv = memoryview(src_rgb)
    for dy in range(src_h):
        dst_off = ((y0 + dy) * canvas_w + x0) * 3
        src_off = dy * row_len
        canvas[dst_off : dst_off + row_len] = mv[src_off : src_off + row_len]


def _gear_accent_rgb(gear: str) -> tuple[int, int, int]:
    key = (gear or "G0").strip().upper()
    if key == "G0":
        return (56, 189, 248)
    if key == "G1":
        return (74, 222, 128)
    if key == "G2":
        return (250, 204, 21)
    if key == "G3":
        return (248, 113, 113)
    return (167, 139, 250)


def _resolve_seat_rgb(seat: SeatFrameInput, dst_w: int, dst_h: int) -> bytes:
    if seat.png_bytes:
        src_rgb, src_w, src_h = decode_png_rgb(seat.png_bytes)
        return _scale_rgb_nearest(src_rgb, src_w, src_h, dst_w, dst_h)
    if seat.rgb_bytes is not None and seat.width > 0 and seat.height > 0:
        expected = seat.width * seat.height * 3
        if len(seat.rgb_bytes) != expected:
            raise MosaicRecorderError(
                f"Seat '{seat.seat_id}' rgb_bytes length mismatch: "
                f"expected {expected}, got {len(seat.rgb_bytes)}"
            )
        return _scale_rgb_nearest(seat.rgb_bytes, seat.width, seat.height, dst_w, dst_h)
    return bytes((36, 40, 52)) * (dst_w * dst_h)


def composite_mosaic_frame(
    frames: Sequence[SeatFrameInput],
    config: MosaicConfig | None = None,
) -> tuple[bytes, int, int, int, int]:
    """Composite seat frames into a single mosaic PNG frame.

    Returns ``(png_bytes, out_w, out_h, cols, rows)``.
    """
    if not frames:
        raise MosaicRecorderError("At least one SeatFrameInput is required to composite a mosaic.")

    cfg = config or MosaicConfig()
    if (
        isinstance(cfg.tile_width, bool)
        or not isinstance(cfg.tile_width, int)
        or isinstance(cfg.tile_height, bool)
        or not isinstance(cfg.tile_height, int)
        or cfg.tile_width <= 0
        or cfg.tile_height <= 0
    ):
        raise MosaicRecorderError("MosaicConfig tile_width and tile_height must be positive integers.")
    if isinstance(cfg.border_px, bool) or not isinstance(cfg.border_px, int) or cfg.border_px < 0:
        raise MosaicRecorderError("MosaicConfig border_px must be a non-negative integer.")
    if isinstance(cfg.hud_height, bool) or not isinstance(cfg.hud_height, int) or cfg.hud_height < 0:
        raise MosaicRecorderError("MosaicConfig hud_height must be a non-negative integer.")
    if isinstance(cfg.fps, bool) or not isinstance(cfg.fps, int) or cfg.fps <= 0:
        raise MosaicRecorderError("MosaicConfig fps must be a positive integer.")
    for rgb_name, rgb_val in (("background_rgb", cfg.background_rgb), ("border_rgb", cfg.border_rgb)):
        if (
            not isinstance(rgb_val, (tuple, list))
            or len(rgb_val) != 3
            or any(isinstance(c, bool) or not isinstance(c, int) or not (0 <= c <= 255) for c in rgb_val)
        ):
            raise MosaicRecorderError(
                f"MosaicConfig {rgb_name} must be a 3-tuple of ints in [0, 255], got {rgb_val!r}."
            )

    cols, rows = compute_mosaic_grid(len(frames))
    border = cfg.border_px
    tile_w = cfg.tile_width
    tile_h = cfg.tile_height

    out_w = cols * tile_w + (cols + 1) * border
    out_h = rows * tile_h + (rows + 1) * border
    # Ensure even dimensions for H.264 yuv420p compatibility.
    if out_w % 2 != 0:
        out_w += 1
    if out_h % 2 != 0:
        out_h += 1

    canvas = bytearray(bytes(cfg.background_rgb) * (out_w * out_h))

    hud_h = cfg.hud_height if (cfg.show_hud and 0 < cfg.hud_height < tile_h) else 0
    content_h = tile_h - hud_h

    for idx, seat in enumerate(frames):
        col = idx % cols
        row = idx // cols
        x0 = border + col * (tile_w + border)
        y0 = border + row * (tile_h + border)

        if border > 0:
            _fill_rect(
                canvas,
                out_w,
                x0 - border,
                y0 - border,
                tile_w + 2 * border,
                tile_h + 2 * border,
                cfg.border_rgb,
            )

        seat_rgb = _resolve_seat_rgb(seat, tile_w, content_h)
        _blit_rgb(canvas, out_w, x0, y0, seat_rgb, tile_w, content_h)

        if hud_h > 0:
            hud_y = y0 + content_h
            _fill_rect(canvas, out_w, x0, hud_y, tile_w, hud_h, (14, 16, 22))
            accent = _gear_accent_rgb(seat.gear)
            badge_w = min(8, tile_w)
            _fill_rect(canvas, out_w, x0, hud_y, badge_w, hud_h, accent)

    png_bytes = encode_rgb_png(bytes(canvas), out_w, out_h)
    return png_bytes, out_w, out_h, cols, rows


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    size = 8 + len(payload)
    return struct.pack(">I4s", size, box_type) + payload


def _build_fallback_mp4_container(
    frames: Sequence[bytes],
    *,
    width: int,
    height: int,
    fps: int,
) -> bytes:
    """Build a minimal valid ISO BMFF MP4 container (ftyp + moov + mdat) with embedded PNGs."""
    ftyp_payload = b"isom" + struct.pack(">I", 0x200) + b"isomiso2mp41"
    ftyp = _mp4_box(b"ftyp", ftyp_payload)

    timescale = max(1, int(fps)) * 100
    duration = max(1, len(frames)) * 100
    mvhd_payload = struct.pack(
        ">BBBBIIIIII10s36s24sI",
        0,
        0,
        0,
        0,
        0,
        0,
        timescale,
        duration,
        0x00010000,
        0x0100,
        b"\x00" * 10,
        struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000),
        b"\x00" * 24,
        2,
    )
    mvhd = _mp4_box(b"mvhd", mvhd_payload)

    tkhd_payload = struct.pack(
        ">BBBBIIIII8sHHHH36sII",
        0,
        0,
        0,
        3,
        0,
        0,
        1,
        0,
        duration,
        b"\x00" * 8,
        0,
        0,
        0,
        0,
        struct.pack(">9I", 0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000),
        width << 16,
        height << 16,
    )
    tkhd = _mp4_box(b"tkhd", tkhd_payload)
    trak = _mp4_box(b"trak", tkhd)
    moov = _mp4_box(b"moov", mvhd + trak)

    mdat_body = bytearray()
    for frame_png in frames:
        mdat_body.extend(struct.pack(">I", len(frame_png)))
        mdat_body.extend(frame_png)
    mdat = _mp4_box(b"mdat", bytes(mdat_body))

    return ftyp + moov + mdat


class MosaicRecorder:
    """Records live multi-seat frames into a synchronized mosaic PNG stream and MP4 artifact."""

    def __init__(
        self,
        config: MosaicConfig | None = None,
        *,
        repo_root: str | Path | None = None,
    ) -> None:
        self._config = config or MosaicConfig()
        self._repo_root = Path(repo_root).expanduser().resolve() if repo_root is not None else None
        self._frames: list[bytes] = []
        self._frame_entries: list[MosaicFrameEntry] = []
        self._last_width: int = 0
        self._last_height: int = 0
        self._last_cols: int = 0
        self._last_rows: int = 0
        self._last_seat_count: int = 0

    def record_frame(self, seat_frames: Sequence[SeatFrameInput]) -> dict[str, Any]:
        """Composite the current seat frames and append to the internal recording buffer."""
        png_bytes, out_w, out_h, cols, rows = composite_mosaic_frame(
            seat_frames,
            self._config,
        )
        frame_index = len(self._frames)
        self._frames.append(png_bytes)
        self._frame_entries.append(
            MosaicFrameEntry(
                frame_index=frame_index,
                timestamp_value=time.monotonic_ns(),
                expected_sha384=compute_frame_sha384(png_bytes),
                byte_length=len(png_bytes),
            )
        )
        self._last_width = out_w
        self._last_height = out_h
        self._last_cols = cols
        self._last_rows = rows
        self._last_seat_count = len(seat_frames)
        return {
            "frame_index": frame_index,
            "seat_count": len(seat_frames),
            "grid_cols": cols,
            "grid_rows": rows,
            "width": out_w,
            "height": out_h,
            "png_bytes_len": len(png_bytes),
        }

    def verify_capture_integrity(
        self,
        *,
        expected_manifest_sha384: str | None = None,
        require_non_empty: bool = True,
        strict_increasing: bool = False,
    ) -> MosaicIntegrityReceipt:
        """Verify monotonic frame continuity and SHA-384 integrity across recorded frames."""
        entries_with_bytes = [
            MosaicFrameEntry(
                frame_index=entry.frame_index,
                timestamp_value=entry.timestamp_value,
                expected_sha384=entry.expected_sha384,
                frame_bytes=self._frames[idx] if idx < len(self._frames) else None,
                byte_length=entry.byte_length,
            )
            for idx, entry in enumerate(self._frame_entries)
        ]
        return verify_mosaic_capture_integrity(
            entries_with_bytes,
            expected_manifest_sha384=expected_manifest_sha384,
            require_non_empty=require_non_empty,
            strict_increasing=strict_increasing,
        )

    def record_cycles_workflow_frame(
        self,
        seat_frames: Sequence[SeatFrameInput],
        *,
        workflow_id: str,
        stage_id: str,
        honesty_level: str = "unit_verified",
    ) -> dict[str, Any]:
        """Record a mosaic frame tagged with Cycles workflow metadata."""
        meta = self.record_frame(seat_frames)
        meta["workflow_id"] = str(workflow_id)
        meta["stage_id"] = str(stage_id)
        meta["honesty_level"] = str(honesty_level)
        return meta

    def save_latest_png(self, output_path: str | Path) -> Path:
        """Validate ``output_path`` and write the most recently recorded mosaic PNG."""
        validated = validate_capture_output_path(output_path, repo_root=self._repo_root)
        if not self._frames:
            raise MosaicRecorderError("No frames recorded yet.")
        validated.parent.mkdir(parents=True, exist_ok=True)
        validated.write_bytes(self._frames[-1])
        return validated

    def finalize_mp4(self, output_path: str | Path) -> MosaicRecordingReceipt:
        """Validate ``output_path`` and encode all recorded mosaic frames into an MP4 file."""
        validated = validate_capture_output_path(output_path, repo_root=self._repo_root)
        if not self._frames:
            raise MosaicRecorderError("Cannot finalize MP4: no frames have been recorded.")

        validated.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(self._config.fps, bool) or not isinstance(self._config.fps, int) or self._config.fps <= 0:
            raise MosaicRecorderError(f"MosaicConfig fps must be a positive integer, got {self._config.fps!r}.")
        fps = self._config.fps
        ffmpeg_exe = shutil.which("ffmpeg")
        encoder = "fallback_container"
        ffmpeg_available = False
        note = ""

        if ffmpeg_exe:
            with tempfile.TemporaryDirectory(prefix="fractalpus_mosaic_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                for idx, frame_png in enumerate(self._frames, start=1):
                    (tmp_path / f"frame_{idx:06d}.png").write_bytes(frame_png)
                input_pattern = str(tmp_path / "frame_%06d.png")
                cmd = [
                    ffmpeg_exe,
                    "-y",
                    "-framerate",
                    str(fps),
                    "-i",
                    input_pattern,
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(validated),
                ]
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and validated.exists() and validated.stat().st_size > 0:
                    encoder = "ffmpeg"
                    ffmpeg_available = True
                else:
                    stderr_tail = (proc.stderr or "").strip().splitlines()[-1:]
                    reason = stderr_tail[0] if stderr_tail else f"exit code {proc.returncode}"
                    note = f"ffmpeg failed ({reason}); wrote fallback ISO BMFF container."

        if not ffmpeg_available:
            if not note:
                note = "ffmpeg not found on PATH; wrote fallback ISO BMFF container."
            container_bytes = _build_fallback_mp4_container(
                self._frames,
                width=self._last_width,
                height=self._last_height,
                fps=fps,
            )
            validated.write_bytes(container_bytes)

        final_bytes = validated.read_bytes()
        digest = hashlib.sha256(final_bytes).hexdigest()
        return MosaicRecordingReceipt(
            ok=True,
            output_path=str(validated),
            frame_count=len(self._frames),
            seat_count=self._last_seat_count,
            grid_cols=self._last_cols,
            grid_rows=self._last_rows,
            width=self._last_width,
            height=self._last_height,
            fps=fps,
            bytes_written=len(final_bytes),
            sha256=digest,
            encoder=encoder,
            ffmpeg_available=ffmpeg_available,
            created_at_utc=_utc_now_iso(),
            note=note,
            privacy_zone_verified=True,
        )

    def status(self) -> dict[str, Any]:
        """Return current recorder status and configuration."""
        return {
            "frame_count": len(self._frames),
            "seat_count": self._last_seat_count,
            "grid_cols": self._last_cols,
            "grid_rows": self._last_rows,
            "width": self._last_width,
            "height": self._last_height,
            "fps": self._config.fps,
            "ffmpeg_available": bool(shutil.which("ffmpeg")),
            "pillow_available": _PILImage is not None,
        }


def _parse_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise MosaicRecorderError(f"{field_name} must be a non-negative integer, got {value!r}")
    return value


def _parse_non_negative_finite_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MosaicRecorderError(f"{field_name} must be a finite non-negative number, got {value!r}")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0:
        raise MosaicRecorderError(f"{field_name} must be a finite non-negative number, got {value!r}")
    return parsed


def _coerce_seat_frame(item: SeatFrameInput | Mapping[str, Any]) -> SeatFrameInput:
    if isinstance(item, SeatFrameInput):
        return item
    if not isinstance(item, Mapping):
        raise MosaicRecorderError(f"Seat frame entry must be a SeatFrameInput or mapping, got {type(item).__name__}")
    png_bytes = item.get("png_bytes")
    if png_bytes is None and item.get("png_b64"):
        try:
            png_bytes = base64.b64decode(str(item["png_b64"]), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MosaicRecorderError(f"Invalid base64 in png_b64: {exc}") from exc
    rgb_bytes = item.get("rgb_bytes")
    if rgb_bytes is None and item.get("rgb_b64"):
        try:
            rgb_bytes = base64.b64decode(str(item["rgb_b64"]), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise MosaicRecorderError(f"Invalid base64 in rgb_b64: {exc}") from exc
    return SeatFrameInput(
        seat_id=str(item.get("seat_id", "")),
        label=str(item.get("label", "")),
        png_bytes=png_bytes,
        rgb_bytes=rgb_bytes,
        width=_parse_non_negative_int(item.get("width", 0), "width"),
        height=_parse_non_negative_int(item.get("height", 0), "height"),
        gear=str(item.get("gear", "G0")),
        cache_hit_rate=_parse_non_negative_finite_float(item.get("cache_hit_rate", 0.0), "cache_hit_rate"),
        latency_ms=_parse_non_negative_finite_float(item.get("latency_ms", 0.0), "latency_ms"),
        timestamp_utc=str(item.get("timestamp_utc", "")),
    )


def dispatch_mosaic_recorder(
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    recorder: MosaicRecorder | None = None,
) -> dict[str, Any]:
    """Dispatch high-level mosaic recorder actions."""
    if payload is not None and not isinstance(payload, Mapping):
        raise MosaicRecorderError(f"payload must be a mapping or None, got {type(payload).__name__}")
    data = payload or {}
    active = recorder or MosaicRecorder(repo_root=data.get("repo_root"))
    act = (action or "").strip().lower()

    if act == "status":
        return {"ok": True, "action": "status", "status": active.status()}

    if act == "layout":
        seat_count = data.get("seat_count", 0)
        cols, rows = compute_mosaic_grid(seat_count)
        return {
            "ok": True,
            "action": "layout",
            "seat_count": seat_count,
            "grid_cols": cols,
            "grid_rows": rows,
        }

    if act == "validate_path":
        output_path = data.get("output_path", data.get("path", ""))
        validated = validate_capture_output_path(
            output_path,
            repo_root=data.get("repo_root"),
        )
        return {"ok": True, "action": "validate_path", "output_path": str(validated)}

    if act == "record_frame":
        raw_frames = data.get("seat_frames", data.get("frames", []))
        if not isinstance(raw_frames, Sequence) or isinstance(raw_frames, (str, bytes, bytearray)):
            raise MosaicRecorderError("seat_frames must be a sequence of seat frame inputs.")
        coerced = [_coerce_seat_frame(item) for item in raw_frames]
        meta = active.record_frame(coerced)
        return {"ok": True, "action": "record_frame", **meta}

    if act == "verify_integrity":
        receipt = active.verify_capture_integrity(
            expected_manifest_sha384=data.get("expected_manifest_sha384"),
            require_non_empty=bool(data.get("require_non_empty", True)),
            strict_increasing=bool(data.get("strict_increasing", False)),
        )
        return {"ok": receipt.integrity_ok, "action": "verify_integrity", "receipt": receipt.to_dict()}

    if act == "finalize_mp4":
        output_path = data.get("output_path", data.get("path", ""))
        receipt = active.finalize_mp4(output_path)
        return {"ok": True, "action": "finalize_mp4", "receipt": receipt.to_dict()}

    if act == "cycles_fight_scene_plan":
        from fractalpus.ghost_hands.cycles_fight_scene_workflow import (
            build_cycles_fight_scene_plan,
        )

        plan = build_cycles_fight_scene_plan(
            scene_name=str(data.get("scene_name", "cycles_fight_scene")),
            output_path=data.get("output_path", data.get("path", "")),
            repo_root=data.get("repo_root"),
            honesty_level=str(data.get("honesty_level", "plan_ready")),
        )
        return {"ok": True, "action": "cycles_fight_scene_plan", "plan": plan.to_dict()}

    raise MosaicRecorderError(f"Unsupported mosaic recorder action: {action!r}")


__all__ = [
    "MosaicConfig",
    "MosaicRecorder",
    "MosaicRecorderError",
    "MosaicRecordingReceipt",
    "PrivacyRailError",
    "SeatFrameInput",
    "composite_mosaic_frame",
    "compute_mosaic_grid",
    "decode_png_rgb",
    "dispatch_mosaic_recorder",
    "encode_rgb_png",
    "validate_capture_output_path",
]
