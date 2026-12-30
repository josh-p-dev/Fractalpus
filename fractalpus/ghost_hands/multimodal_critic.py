"""Universal Multi-Seat Audio/Video Capture & Multimodal S2 Frame-Diff Critic.

Pure-stdlib deterministic visual/audio forensics (Stage 1) paired with honest
hosted Jev Vision metadata and OpenRouter System-2 multimodal critique (Stage 2).
Enforces the Hard Privacy Rail, anti-hollowing SHA-256 evidence verification,
and fail-closed mutation/audio gating.
"""

from __future__ import annotations

import cmath
import dataclasses
import datetime as _dt
import hashlib
import json
import math
import os
import re
import struct
import wave
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_PRICING_BASIS,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.input_purity_gate import _scan_banned_shortcuts
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
)
from fractalpus.ghost_hands.temporal_ring import (
    TemporalRingContainmentError,
    validate_ops_capture_file,
)
from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    build_image_url_block,
    build_input_audio_block,
    build_multimodal_message,
)

__all__ = [
    "HOLLOW_WINDOW_CLASSES",
    "MODEL_SLUG_JEV_1_16_0",
    "AdversarialCriticVerdict",
    "AntiHollowingError",
    "AudioForensicsMetrics",
    "DeltaCritique",
    "DirectorTakeInput",
    "DirectorTakeRecord",
    "FrameDiffMetrics",
    "FrameSequenceMetrics",
    "MultiTakeDirectorCriticResult",
    "MultimodalCriticReport",
    "analyze_frame_pair",
    "analyze_frame_sequence",
    "analyze_wav_audio",
    "build_s2_critic_request",
    "compute_png_shannon_entropy",
    "detect_splash_or_overlay_occlusion",
    "detect_tkinter_standin",
    "evaluate_multimodal_av",
    "reject_hollow_payload",
    "run_adversarial_anti_hollowing_critic",
    "run_multitake_director_critic_loop",
    "validate_capture_path_local",
    "verify_mp4_or_frame_sequence",
]

HOLLOW_WINDOW_CLASSES: frozenset[str] = frozenset(
    {"tk", "toplevel", "tkinter", "tkchild", "tkdialog", "wish", "tcl/tk"}
)
_WINDOW_CLASS_KEYS: tuple[str, ...] = (
    "wm_class",
    "WM_CLASS",
    "window_class",
    "class_name",
    "app_class",
)
_NESTED_WINDOW_META_KEYS: tuple[str, ...] = ("window_meta", "target_window")
_WINDOW_CLASS_SPLIT_RE = re.compile(r"[\s.:,/]+")

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SILENCE_THRESHOLD_DBFS = -60.0
_SILENCE_FLOOR_DBFS = -120.0
_SILENCE_RMS_LINEAR_THRESHOLD = 0.01
_CLIP_THRESHOLD_LINEAR = 0.999
_HOLLOW_ONLY_KEYS = frozenset({"ok", "status", "message", "verdict"})
_AUDIO_FORENSIC_BANDS_HZ: tuple[float, ...] = (
    60.0,
    150.0,
    350.0,
    750.0,
    1500.0,
    3200.0,
    6400.0,
)
_MIN_ACTIVE_FREQUENCY_BANDS = 3
_MIN_DYNAMIC_RANGE_DB = 3.0
_OVERLAY_OCCLUSION_META_KEYS: tuple[str, ...] = (
    "splash_screen",
    "splash_occluded",
    "file_view_overlay",
    "file_view_occluded",
    "modal_overlay",
    "overlay_occluded",
    "blender_file_view",
)
_OVERLAY_OCCLUSION_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "SPLASH_SCREEN_OCCLUSION",
        re.compile(r"\bsplash[_\s-]?screen\b", re.IGNORECASE),
        "splash_screen",
    ),
    (
        "FILE_VIEW_OVERLAY_OCCLUSION",
        re.compile(r"\b(?:file[_\s-]?view[_\s-]?overlay|blender[_\s-]?file[_\s-]?view|file[_\s-]?browser[_\s-]?overlay)\b", re.IGNORECASE),
        "file_view_overlay",
    ),
    (
        "MODAL_OVERLAY_OCCLUSION",
        re.compile(r"\bmodal[_\s-]?overlay\b", re.IGNORECASE),
        "modal_overlay",
    ),
)


class AntiHollowingError(ValueError):
    """Raised when a critic payload is a hollow stub or lacks real SHA-256 evidence."""


@dataclasses.dataclass
class FrameDiffMetrics:
    """Deterministic pixel-level diff metrics between before and after PNG frames."""

    before_sha256: str
    after_sha256: str
    width: int
    height: int
    changed_pixel_count: int
    total_pixel_count: int
    diff_ratio: float
    mean_abs_diff: float
    is_frozen: bool
    is_blank_after: bool
    heatmap_grid: list[list[float]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "before_sha256": str(self.before_sha256),
            "after_sha256": str(self.after_sha256),
            "width": int(self.width),
            "height": int(self.height),
            "changed_pixel_count": int(self.changed_pixel_count),
            "total_pixel_count": int(self.total_pixel_count),
            "diff_ratio": float(self.diff_ratio),
            "mean_abs_diff": float(self.mean_abs_diff),
            "is_frozen": bool(self.is_frozen),
            "is_blank_after": bool(self.is_blank_after),
            "heatmap_grid": [[float(v) for v in row] for row in self.heatmap_grid],
        }


@dataclasses.dataclass
class AudioForensicsMetrics:
    """Deterministic PCM WAV audio forensics metrics."""

    audio_sha256: str
    sample_rate_hz: int
    channels: int
    sample_width_bytes: int
    duration_s: float
    rms_linear: float
    rms_dbfs: float
    peak_dbfs: float
    zero_crossing_rate: float
    is_silent: bool
    clipping_detected: bool
    active_frequency_bands: int = 0
    dynamic_range_db: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "audio_sha256": str(self.audio_sha256),
            "sample_rate_hz": int(self.sample_rate_hz),
            "channels": int(self.channels),
            "sample_width_bytes": int(self.sample_width_bytes),
            "duration_s": float(self.duration_s),
            "rms_linear": float(self.rms_linear),
            "rms_dbfs": float(self.rms_dbfs),
            "peak_dbfs": float(self.peak_dbfs),
            "zero_crossing_rate": float(self.zero_crossing_rate),
            "is_silent": bool(self.is_silent),
            "clipping_detected": bool(self.clipping_detected),
            "active_frequency_bands": int(self.active_frequency_bands),
            "dynamic_range_db": float(self.dynamic_range_db),
        }


@dataclasses.dataclass
class FrameSequenceMetrics:
    """Deterministic multi-frame PNG sequence forensics metrics."""

    frame_count: int
    frame_sha256s: tuple[str, ...]
    changed_pair_count: int
    total_pair_count: int
    max_diff_ratio: float
    mean_diff_ratio: float
    min_entropy_bits: float
    is_single_frame: bool
    is_static: bool
    has_blank_frame: bool
    has_overlay_occlusion: bool
    overlay_defects: tuple[str, ...] = ()
    overlay_reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_count": int(self.frame_count),
            "frame_sha256s": list(self.frame_sha256s),
            "changed_pair_count": int(self.changed_pair_count),
            "total_pair_count": int(self.total_pair_count),
            "max_diff_ratio": float(self.max_diff_ratio),
            "mean_diff_ratio": float(self.mean_diff_ratio),
            "min_entropy_bits": float(self.min_entropy_bits),
            "is_single_frame": bool(self.is_single_frame),
            "is_static": bool(self.is_static),
            "has_blank_frame": bool(self.has_blank_frame),
            "has_overlay_occlusion": bool(self.has_overlay_occlusion),
            "overlay_defects": list(self.overlay_defects),
            "overlay_reasons": list(self.overlay_reasons),
        }


@dataclasses.dataclass
class MultimodalCriticReport:
    """Complete fail-closed multimodal A/V critic evaluation report."""

    verdict: str
    visual_score: float
    audio_score: float
    motion_delta_score: float
    defects: list[str]
    evidence_hashes: dict[str, str]
    frame_diff: FrameDiffMetrics | None
    audio_forensics: AudioForensicsMetrics | None
    stage1_jev: dict[str, Any]
    stage2_s2: dict[str, Any]
    receipt_sha256: str
    receipt_path: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": str(self.verdict),
            "visual_score": float(self.visual_score),
            "audio_score": float(self.audio_score),
            "motion_delta_score": float(self.motion_delta_score),
            "defects": [str(d) for d in self.defects],
            "evidence_hashes": {str(k): str(v) for k, v in self.evidence_hashes.items()},
            "frame_diff": self.frame_diff.to_dict() if self.frame_diff is not None else None,
            "audio_forensics": (
                self.audio_forensics.to_dict() if self.audio_forensics is not None else None
            ),
            "stage1_jev": dict(self.stage1_jev),
            "stage2_s2": dict(self.stage2_s2),
            "receipt_sha256": str(self.receipt_sha256),
            "receipt_path": str(self.receipt_path) if self.receipt_path is not None else None,
        }


def _find_git_root_for_path(path: Path) -> Path | None:
    """Walk ancestors of `path` to locate the enclosing git repo or worktree root."""
    for candidate in (path, *path.parents):
        marker = candidate / ".git"
        try:
            if marker.exists() or os.path.lexists(marker):
                return candidate
        except OSError:
            continue
    return None


def _check_raw_capture_hazards(raw_value: str | Path) -> str:
    if not isinstance(raw_value, (str, Path)):
        raise PrivatePathViolationError(
            f"Capture path must be str or Path (got {type(raw_value).__name__})"
        )
    raw = str(raw_value)
    if not raw.strip():
        raise PrivatePathViolationError("Capture path must not be empty.")
    if "\x00" in raw:
        raise PrivatePathViolationError("Capture path must not contain NUL bytes.")
    if raw.startswith(("\\\\?\\", "\\\\.\\", "\\\\", "//")):
        raise PrivatePathViolationError(f"UNC or device capture path rejected: {raw!r}")
    if any(seg == ".." for seg in raw.replace("\\", "/").split("/")):
        raise PrivatePathViolationError(f"Path traversal '..' rejected: {raw!r}")
    return raw


def validate_capture_path_local(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture path obeys the Hard Privacy Rail.

    Rejects paths inside any git repo/worktree unless strictly inside
    ``<repo_root>/.ops/captures/`` (verified via ``validate_ops_capture_file``).
    Allows external local paths (e.g. temp dirs outside git repos) after
    rejecting NUL bytes, UNC/device prefixes, and ``..`` traversal.
    """
    raw = _check_raw_capture_hazards(path)
    expanded = os.path.expanduser(raw)
    _check_raw_capture_hazards(expanded)

    candidate = Path(os.path.abspath(expanded))
    resolved = candidate.resolve(strict=False)

    inside_git = is_inside_git_repo_or_worktree(candidate) or is_inside_git_repo_or_worktree(
        resolved
    )

    if repo_root is not None:
        rr = Path(repo_root).resolve(strict=False)
        norm_rr = os.path.normcase(os.path.normpath(str(rr)))
        norm_res = os.path.normcase(os.path.normpath(str(resolved)))
        prefix = norm_rr if norm_rr.endswith(os.sep) else norm_rr + os.sep
        if norm_res == norm_rr or norm_res.startswith(prefix):
            inside_git = True

    if inside_git:
        effective_root = (
            Path(repo_root).resolve(strict=False)
            if repo_root is not None
            else (_find_git_root_for_path(resolved) or _find_git_root_for_path(candidate))
        )
        if effective_root is None:
            raise PrivatePathViolationError(
                f"Capture path lies inside a git repo/worktree without a resolvable root: {path}"
            )
        try:
            return validate_ops_capture_file(resolved, repo_root=effective_root)
        except TemporalRingContainmentError as exc:
            raise PrivatePathViolationError(
                f"Git-tracked or non-ops capture path rejected: {path} ({exc})"
            ) from exc

    return resolved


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


def _decode_png_rgb_or_rgba(raw_bytes: bytes) -> tuple[int, int, int, bytes]:
    """Pure-stdlib PNG decoder for 8-bit RGB/RGBA (and grayscale) with all 5 filters.

    Returns ``(width, height, channels, pixel_bytes)``.
    """
    if len(raw_bytes) < 8 or raw_bytes[:8] != _PNG_SIGNATURE:
        raise ValueError("Invalid PNG signature.")

    pos = 8
    width: int | None = None
    height: int | None = None
    bit_depth: int | None = None
    color_type: int | None = None
    idat_chunks: list[bytes] = []

    while pos + 8 <= len(raw_bytes):
        chunk_len, chunk_type = struct.unpack(">I4s", raw_bytes[pos : pos + 8])
        pos += 8
        if pos + chunk_len + 4 > len(raw_bytes):
            raise ValueError("Truncated PNG chunk.")
        chunk_data = raw_bytes[pos : pos + chunk_len]
        pos += chunk_len + 4  # skip data + CRC

        if chunk_type == b"IHDR":
            if chunk_len != 13:
                raise ValueError("Invalid IHDR chunk length.")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if bit_depth != 8:
                raise ValueError(f"Unsupported PNG bit depth: {bit_depth} (expected 8).")
            if comp != 0 or filt != 0 or interlace != 0:
                raise ValueError("Unsupported PNG compression/filter/interlace method.")
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width is None or height is None or color_type is None:
        raise ValueError("Missing PNG IHDR chunk.")
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid PNG dimensions: {width}x{height}.")

    channels_by_type = {0: 1, 2: 3, 4: 2, 6: 4}
    if color_type not in channels_by_type:
        raise ValueError(f"Unsupported PNG color type: {color_type}.")
    bpp = channels_by_type[color_type]

    decompressed = zlib.decompress(b"".join(idat_chunks))
    stride = width * bpp
    expected_len = height * (1 + stride)
    if len(decompressed) < expected_len:
        raise ValueError(
            f"Truncated PNG image data: got {len(decompressed)} bytes, expected {expected_len}."
        )

    out = bytearray(height * stride)
    prior = bytearray(stride)
    src_offset = 0

    for y in range(height):
        filter_type = decompressed[src_offset]
        src_offset += 1
        scanline = decompressed[src_offset : src_offset + stride]
        src_offset += stride
        recon = bytearray(stride)

        if filter_type == 0:  # None
            recon[:] = scanline
        elif filter_type == 1:  # Sub
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                recon[i] = (scanline[i] + left) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                recon[i] = (scanline[i] + prior[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                up = prior[i]
                recon[i] = (scanline[i] + ((left + up) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = recon[i - bpp] if i >= bpp else 0
                up = prior[i]
                up_left = prior[i - bpp] if i >= bpp else 0
                recon[i] = (scanline[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {filter_type}.")

        row_start = y * stride
        out[row_start : row_start + stride] = recon
        prior = recon

    return width, height, bpp, bytes(out)


def analyze_frame_pair(
    before_frame: str | Path,
    after_frame: str | Path,
    *,
    repo_root: str | Path | None = None,
    enforce_privacy_rail: bool = True,
) -> FrameDiffMetrics:
    """Decode two 8-bit PNG frames and compute deterministic pixel-diff forensics."""
    if enforce_privacy_rail:
        before_path = validate_capture_path_local(before_frame, repo_root=repo_root)
        after_path = validate_capture_path_local(after_frame, repo_root=repo_root)
    else:
        before_path = Path(before_frame)
        after_path = Path(after_frame)

    before_bytes = before_path.read_bytes()
    after_bytes = after_path.read_bytes()
    before_sha256 = hashlib.sha256(before_bytes).hexdigest()
    after_sha256 = hashlib.sha256(after_bytes).hexdigest()

    bw, bh, b_ch, b_pixels = _decode_png_rgb_or_rgba(before_bytes)
    aw, ah, a_ch, a_pixels = _decode_png_rgb_or_rgba(after_bytes)

    if bw != aw or bh != ah:
        raise ValueError(
            f"Frame dimensions do not match: before={bw}x{bh}, after={aw}x{ah}."
        )

    width, height = bw, bh
    total_pixels = width * height
    cmp_channels = min(b_ch, a_ch, 3)

    changed_pixels = 0
    total_abs_diff = 0
    grid_changed = [[0] * 4 for _ in range(4)]
    grid_total = [[0] * 4 for _ in range(4)]

    first_after_rgb = tuple(a_pixels[c] for c in range(min(a_ch, 3)))
    all_after_uniform = True

    for y in range(height):
        gy = min(3, (y * 4) // height)
        for x in range(width):
            gx = min(3, (x * 4) // width)
            grid_total[gy][gx] += 1

            idx = y * width + x
            b_off = idx * b_ch
            a_off = idx * a_ch

            pixel_changed = False
            for c in range(cmp_channels):
                bv = b_pixels[b_off + c]
                av = a_pixels[a_off + c]
                if bv != av:
                    pixel_changed = True
                    total_abs_diff += abs(bv - av)

            if all_after_uniform:
                for c in range(len(first_after_rgb)):
                    if a_pixels[a_off + c] != first_after_rgb[c]:
                        all_after_uniform = False
                        break

            if pixel_changed:
                changed_pixels += 1
                grid_changed[gy][gx] += 1

    diff_ratio = changed_pixels / total_pixels if total_pixels > 0 else 0.0
    mean_abs_diff = (
        total_abs_diff / (total_pixels * cmp_channels)
        if total_pixels > 0 and cmp_channels > 0
        else 0.0
    )
    heatmap_grid = [
        [
            round(grid_changed[r][c] / grid_total[r][c], 6) if grid_total[r][c] > 0 else 0.0
            for c in range(4)
        ]
        for r in range(4)
    ]

    return FrameDiffMetrics(
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        width=width,
        height=height,
        changed_pixel_count=changed_pixels,
        total_pixel_count=total_pixels,
        diff_ratio=round(diff_ratio, 6),
        mean_abs_diff=round(mean_abs_diff, 6),
        is_frozen=(diff_ratio == 0.0),
        is_blank_after=all_after_uniform,
        heatmap_grid=heatmap_grid,
    )


def analyze_wav_audio(
    audio_clip: str | Path,
    *,
    repo_root: str | Path | None = None,
    enforce_privacy_rail: bool = True,
) -> AudioForensicsMetrics:
    """Analyze a PCM WAV file using pure-stdlib `wave` + `struct`."""
    if enforce_privacy_rail:
        audio_path = validate_capture_path_local(audio_clip, repo_root=repo_root)
    else:
        audio_path = Path(audio_clip)

    raw_bytes = audio_path.read_bytes()
    audio_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    with wave.open(str(audio_path), "rb") as wf:
        channels = wf.getnchannels()
        sample_width = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()
        frames_bytes = wf.readframes(nframes)

    if sample_rate <= 0:
        raise ValueError(f"Invalid WAV sample rate: {sample_rate}.")
    if channels <= 0:
        raise ValueError(f"Invalid WAV channel count: {channels}.")

    duration_s = nframes / float(sample_rate)
    total_samples = nframes * channels

    if total_samples == 0 or not frames_bytes:
        return AudioForensicsMetrics(
            audio_sha256=audio_sha256,
            sample_rate_hz=sample_rate,
            channels=channels,
            sample_width_bytes=sample_width,
            duration_s=round(duration_s, 6),
            rms_linear=0.0,
            rms_dbfs=_SILENCE_FLOOR_DBFS,
            peak_dbfs=_SILENCE_FLOOR_DBFS,
            zero_crossing_rate=0.0,
            is_silent=True,
            clipping_detected=False,
        )

    samples: list[float] = []
    if sample_width == 1:
        for b in frames_bytes:
            samples.append((b - 128) / 128.0)
    elif sample_width == 2:
        count = len(frames_bytes) // 2
        ints = struct.unpack(f"<{count}h", frames_bytes[: count * 2])
        samples = [v / 32768.0 for v in ints]
    elif sample_width == 3:
        count = len(frames_bytes) // 3
        for i in range(count):
            chunk = frames_bytes[i * 3 : i * 3 + 3]
            val = int.from_bytes(chunk, byteorder="little", signed=True)
            samples.append(val / 8388608.0)
    elif sample_width == 4:
        count = len(frames_bytes) // 4
        ints = struct.unpack(f"<{count}i", frames_bytes[: count * 4])
        samples = [v / 2147483648.0 for v in ints]
    else:
        raise ValueError(f"Unsupported WAV sample width: {sample_width} bytes.")

    sum_sq = 0.0
    peak_linear = 0.0
    for s in samples:
        sum_sq += s * s
        a = abs(s)
        peak_linear = max(peak_linear, a)

    rms_linear = math.sqrt(sum_sq / len(samples)) if samples else 0.0
    rms_dbfs = 20.0 * math.log10(rms_linear) if rms_linear > 0.0 else _SILENCE_FLOOR_DBFS
    peak_dbfs = 20.0 * math.log10(peak_linear) if peak_linear > 0.0 else _SILENCE_FLOOR_DBFS

    # Zero-crossing rate computed along channel 0
    ch0_count = len(samples) // channels
    ch0_samples = [samples[i * channels] for i in range(ch0_count)]
    crossings = 0
    if ch0_count > 1:
        prev = ch0_samples[0]
        for i in range(1, ch0_count):
            curr = ch0_samples[i]
            if (prev < 0.0 <= curr) or (prev >= 0.0 > curr):
                crossings += 1
            prev = curr
        zcr = crossings / float(ch0_count - 1)
    else:
        zcr = 0.0

    is_silent = rms_dbfs <= _SILENCE_THRESHOLD_DBFS or rms_linear <= _SILENCE_RMS_LINEAR_THRESHOLD
    active_bands = (
        0
        if is_silent
        else _compute_active_frequency_bands(ch0_samples, sample_rate, rms_linear)
    )
    dynamic_range_db = 0.0 if is_silent else _compute_dynamic_range_db(ch0_samples, sample_rate)

    return AudioForensicsMetrics(
        audio_sha256=audio_sha256,
        sample_rate_hz=sample_rate,
        channels=channels,
        sample_width_bytes=sample_width,
        duration_s=round(duration_s, 6),
        rms_linear=round(rms_linear, 6),
        rms_dbfs=round(rms_dbfs, 4),
        peak_dbfs=round(peak_dbfs, 4),
        zero_crossing_rate=round(zcr, 6),
        is_silent=is_silent,
        clipping_detected=(peak_linear >= _CLIP_THRESHOLD_LINEAR),
        active_frequency_bands=active_bands,
        dynamic_range_db=round(dynamic_range_db, 4),
    )


def _radix2_fft(samples: Sequence[float]) -> list[complex]:
    """Iterative radix-2 Cooley-Tukey FFT (pure stdlib, len(samples) must be power of 2)."""
    n = len(samples)
    a = [complex(x, 0.0) for x in samples]
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]

    length = 2
    while length <= n:
        half = length >> 1
        angle = -2.0 * math.pi / float(length)
        wlen = cmath.exp(complex(0.0, angle))
        for start in range(0, n, length):
            w = 1.0 + 0.0j
            for k in range(half):
                u = a[start + k]
                v = a[start + k + half] * w
                a[start + k] = u + v
                a[start + k + half] = u - v
                w *= wlen
        length <<= 1
    return a


def _octave_band_edges_hz(centers_hz: Sequence[float]) -> list[tuple[float, float]]:
    """Derive contiguous geometric octave-band edges around band center frequencies."""
    if not centers_hz:
        return []
    edges: list[tuple[float, float]] = []
    for idx, center in enumerate(centers_hz):
        lo = center * 0.5 if idx == 0 else math.sqrt(centers_hz[idx - 1] * center)
        hi = center * 2.0 if idx == len(centers_hz) - 1 else math.sqrt(center * centers_hz[idx + 1])
        edges.append((lo, hi))
    return edges


def _compute_active_frequency_bands(
    ch0_samples: Sequence[float],
    sample_rate: int,
    rms_linear: float,
) -> int:
    """Count active octave bands via Hann-windowed radix-2 FFT over active frames (pure stdlib).

    Evaluates contiguous native-sample-rate frames sampled across non-silent regions
    of the audio so that:
    - high-frequency bands are never destroyed by naive decimation/aliasing,
    - leading or trailing silence never dilutes the active spectrum,
    - musical notes anywhere within an octave band register energy (not just 0.1 Hz point bins),
    - genuine silence returns 0 bands and single-tone sine waves return 1 band.
    """
    n_total = len(ch0_samples)
    if n_total < 16 or sample_rate <= 0 or rms_linear <= 0.0:
        return 0

    # Choose largest power-of-2 frame size <= min(1024, n_total)
    frame_n = 1024
    while frame_n > n_total and frame_n > 16:
        frame_n >>= 1
    if frame_n < 16:
        return 0

    # Sample up to 32 candidate frame offsets across the full clip, keeping non-silent frames
    max_candidates = 32
    if n_total <= frame_n:
        offsets = [0]
    else:
        span = n_total - frame_n
        step = max(1, span // max(1, max_candidates - 1))
        offsets = list(range(0, span + 1, step))[:max_candidates]

    active_frames: list[tuple[int, float]] = []
    for off in offsets:
        seg = ch0_samples[off : off + frame_n]
        seg_rms = math.sqrt(sum(s * s for s in seg) / float(frame_n))
        if seg_rms > _SILENCE_RMS_LINEAR_THRESHOLD:
            active_frames.append((off, seg_rms))

    if not active_frames:
        return 0

    # Cap to at most 16 evenly spaced active frames for fast deterministic runtime
    max_eval = 16
    if len(active_frames) > max_eval:
        pick_step = len(active_frames) / float(max_eval)
        active_frames = [active_frames[int(i * pick_step)] for i in range(max_eval)]

    denom = float(frame_n - 1)
    hann = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / denom) for i in range(frame_n)]
    norm = max(1.0, frame_n * 0.25)
    bin_hz = float(sample_rate) / float(frame_n)
    half_bins = frame_n // 2
    nyquist = float(sample_rate) * 0.5

    band_edges = _octave_band_edges_hz(_AUDIO_FORENSIC_BANDS_HZ)
    band_bin_ranges: list[tuple[int, int]] = []
    for lo_hz, hi_hz in band_edges:
        if lo_hz >= nyquist:
            band_bin_ranges.append((0, 0))
            continue
        k_lo = max(1, math.ceil(lo_hz / bin_hz))
        k_hi = min(half_bins, math.floor(min(hi_hz, nyquist) / bin_hz) + 1)
        band_bin_ranges.append((k_lo, max(k_lo, k_hi)))

    band_energy_sq_sum = [0.0] * len(band_bin_ranges)
    active_rms_sq_sum = 0.0

    for off, seg_rms in active_frames:
        active_rms_sq_sum += seg_rms * seg_rms
        windowed = [ch0_samples[off + i] * hann[i] for i in range(frame_n)]
        spectrum = _radix2_fft(windowed)
        for b_idx, (k_lo, k_hi) in enumerate(band_bin_ranges):
            if k_hi <= k_lo:
                continue
            power = 0.0
            for k in range(k_lo, k_hi):
                c = spectrum[k]
                power += c.real * c.real + c.imag * c.imag
            amp = math.sqrt(power) / norm
            band_energy_sq_sum[b_idx] += amp * amp

    n_eval = float(len(active_frames))
    active_rms = math.sqrt(active_rms_sq_sum / n_eval)
    threshold = max(0.015, max(rms_linear, active_rms) * 0.08)

    active = 0
    for sq_sum in band_energy_sq_sum:
        band_rms_amp = math.sqrt(sq_sum / n_eval)
        if band_rms_amp >= threshold:
            active += 1

    return active


def _compute_dynamic_range_db(
    ch0_samples: Sequence[float],
    sample_rate: int,
) -> float:
    """Compute windowed RMS dynamic range (dB) across sub-frames (pure stdlib)."""
    n = len(ch0_samples)
    if n < 16 or sample_rate <= 0:
        return 0.0

    num_windows = min(20, max(8, n // max(1, int(sample_rate * 0.025))))
    win_len = n // num_windows
    if win_len < 4:
        return 0.0

    window_dbs: list[float] = []
    for w in range(num_windows):
        start = w * win_len
        end = start + win_len
        sq = 0.0
        for s in ch0_samples[start:end]:
            sq += s * s
        w_rms = math.sqrt(sq / float(win_len))
        w_db = 20.0 * math.log10(w_rms) if w_rms > 1e-6 else _SILENCE_FLOOR_DBFS
        window_dbs.append(w_db)

    if len(window_dbs) < 2:
        return 0.0
    return max(0.0, max(window_dbs) - min(window_dbs))


def reject_hollow_payload(payload: Mapping[str, Any]) -> None:
    """Reject hollow stubs (e.g. `{"ok": true}`) lacking real 64-hex SHA-256 hashes."""
    if not isinstance(payload, Mapping) or not payload:
        raise AntiHollowingError("Critic payload must be a non-empty mapping.")

    if set(payload.keys()).issubset(_HOLLOW_ONLY_KEYS):
        raise AntiHollowingError(
            f"Hollow stub payload rejected (keys={sorted(payload.keys())})."
        )

    evidence = payload.get("evidence_hashes")
    if not isinstance(evidence, Mapping) or not evidence:
        raise AntiHollowingError(
            "Critic payload missing non-empty 'evidence_hashes' mapping."
        )

    for key, digest in evidence.items():
        if not isinstance(digest, str) or not _SHA256_HEX_RE.match(digest):
            raise AntiHollowingError(
                f"Invalid SHA-256 digest for evidence key {key!r}: {digest!r}"
            )


def _ensure_floor_model(model: str | None) -> str:
    base = (model or OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    if not base:
        base = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    if base.endswith(":floor"):
        return base
    if ":" in base:
        base = base.split(":", 1)[0]
    return f"{base}:floor"


def build_s2_critic_request(
    rubric: str,
    *,
    before_frame: str | Path | None = None,
    after_frame: str | Path | None = None,
    audio_clip: str | Path | None = None,
    frame_diff: FrameDiffMetrics | None = None,
    audio_forensics: AudioForensicsMetrics | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    """Build an OpenRouter System-2 multimodal critic request with `:floor` routing.

    Explicitly omits `max_tokens`, `max_completion_tokens`, and any USD/RPM spend caps.
    """
    routed_model = _ensure_floor_model(model)

    summary_lines = [f"Rubric: {rubric}"]
    if frame_diff is not None:
        summary_lines.append(
            "FrameDiff: "
            + json.dumps(frame_diff.to_dict(), sort_keys=True, separators=(",", ":"))
        )
    if audio_forensics is not None:
        summary_lines.append(
            "AudioForensics: "
            + json.dumps(audio_forensics.to_dict(), sort_keys=True, separators=(",", ":"))
        )

    images: list[dict[str, Any]] = []
    if before_frame is not None:
        images.append(build_image_url_block(Path(before_frame)))
    if after_frame is not None:
        images.append(build_image_url_block(Path(after_frame)))

    audios: list[dict[str, Any]] = []
    if audio_clip is not None:
        audios.append(build_input_audio_block(Path(audio_clip), audio_format="wav"))

    user_message = build_multimodal_message(
        "user",
        "\n".join(summary_lines),
        images=images,
        audios=audios,
    )

    return {
        "model": routed_model,
        "provider": {"sort": "price"},
        "temperature": 0.0,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are the Fractalpus Multimodal System-2 A/V Critic. "
                    "Evaluate visual mutation, frame integrity, and audio presence "
                    "strictly against the provided evidence and rubric."
                ),
            },
            user_message,
        ],
    }


def _discover_ring_media(
    ring_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> tuple[Path | None, Path | None, Path | None]:
    """Discover the latest PNG pair and WAV clip inside `ring_dir`."""
    raw = _check_raw_capture_hazards(ring_dir)
    dir_path = Path(os.path.abspath(os.path.expanduser(raw))).resolve(strict=False)
    if not dir_path.is_dir():
        return None, None, None

    pngs: list[Path] = []
    wavs: list[Path] = []
    for entry in dir_path.iterdir():
        if not entry.is_file():
            continue
        suffix = entry.suffix.lower()
        if suffix == ".png":
            pngs.append(validate_capture_path_local(entry, repo_root=repo_root))
        elif suffix == ".wav":
            wavs.append(validate_capture_path_local(entry, repo_root=repo_root))

    pngs.sort(key=lambda p: (p.stat().st_mtime, p.name))
    wavs.sort(key=lambda p: (p.stat().st_mtime, p.name))

    before = pngs[-2] if len(pngs) >= 2 else None
    after = pngs[-1] if len(pngs) >= 2 else None
    audio = wavs[-1] if wavs else None
    return before, after, audio


def evaluate_multimodal_av(
    *,
    before_frame: str | Path | None = None,
    after_frame: str | Path | None = None,
    audio_clip: str | Path | None = None,
    ring_dir: str | Path | None = None,
    rubric: str = "Verify visual mutation and non-silent audio output",
    require_visual_mutation: bool = True,
    require_audio: bool = False,
    live_jev: bool = False,
    live_s2: bool = False,
    repo_root: str | Path | None = None,
    output_path: str | Path | None = None,
) -> MultimodalCriticReport:
    """Run Stage 1 deterministic A/V forensics + Stage 2 S2 critic evaluation."""
    if ring_dir is not None:
        disc_before, disc_after, disc_audio = _discover_ring_media(
            ring_dir, repo_root=repo_root
        )
        if before_frame is None:
            before_frame = disc_before
        if after_frame is None:
            after_frame = disc_after
        if audio_clip is None:
            audio_clip = disc_audio

    frame_diff: FrameDiffMetrics | None = None
    audio_forensics: AudioForensicsMetrics | None = None
    evidence_hashes: dict[str, str] = {}

    if before_frame is not None and after_frame is not None:
        frame_diff = analyze_frame_pair(
            before_frame,
            after_frame,
            repo_root=repo_root,
            enforce_privacy_rail=True,
        )
        evidence_hashes["before_frame_sha256"] = frame_diff.before_sha256
        evidence_hashes["after_frame_sha256"] = frame_diff.after_sha256

    if audio_clip is not None:
        audio_forensics = analyze_wav_audio(
            audio_clip,
            repo_root=repo_root,
            enforce_privacy_rail=True,
        )
        evidence_hashes["audio_clip_sha256"] = audio_forensics.audio_sha256

    # Stage 1: Honest hosted Jev Vision metadata (never claim local or $0 execution)
    stage1_jev: dict[str, Any] = {
        "model": MODEL_SLUG_JEV_1_16_0,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "hosted": True,
        "local_execution": False,
        "zero_cost_claim": False,
        "live_requested": bool(live_jev),
        "live_invoked": False,
        "mode": "hosted_metadata_only" if not live_jev else "hosted_live_unavailable",
        "evaluated_at_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }

    # Stage 2: OpenRouter S2 request construction (and optional live call)
    s2_request = build_s2_critic_request(
        rubric,
        before_frame=before_frame,
        after_frame=after_frame,
        audio_clip=audio_clip,
        frame_diff=frame_diff,
        audio_forensics=audio_forensics,
    )
    stage2_s2: dict[str, Any] = {
        "model": s2_request["model"],
        "provider": s2_request["provider"],
        "mode": "offline_preview",
        "live_requested": bool(live_s2),
        "live_invoked": False,
        "response_text": None,
    }
    if live_s2:
        client = OpenRouterClient()
        if client.has_api_key():
            res, _meta = client._execute_completion(
                s2_request["messages"],
                model=s2_request["model"],
                temperature=0.0,
                provider=s2_request["provider"],
            )
            stage2_s2["mode"] = "live"
            stage2_s2["live_invoked"] = True
            stage2_s2["response_text"] = getattr(res, "text", None)
        else:
            stage2_s2["skip_reason"] = "missing_openrouter_api_key"

    # Fail-closed defect evaluation
    defects: list[str] = []
    if require_visual_mutation:
        if frame_diff is None:
            defects.append("missing_visual_frames")
        else:
            if frame_diff.is_frozen:
                defects.append("frozen_visual_frame")
            if frame_diff.is_blank_after:
                defects.append("blank_after_frame")

    if require_audio:
        if audio_forensics is None:
            defects.append("missing_audio_clip")
        elif audio_forensics.is_silent:
            defects.append("silent_audio_clip")

    # Deterministic scores
    if frame_diff is None:
        visual_score = 0.0
        motion_delta_score = 0.0
    else:
        motion_delta_score = round(min(1.0, frame_diff.diff_ratio), 6)
        visual_score = (
            0.0
            if (frame_diff.is_frozen or frame_diff.is_blank_after)
            else round(min(1.0, 0.5 + 0.5 * frame_diff.diff_ratio), 6)
        )

    if audio_forensics is None or audio_forensics.is_silent:
        audio_score = 0.0
    else:
        audio_score = 0.75 if audio_forensics.clipping_detected else 1.0

    verdict = "fail" if defects else "pass"

    # Compute deterministic receipt SHA-256
    report_body = {
        "verdict": verdict,
        "visual_score": visual_score,
        "audio_score": audio_score,
        "motion_delta_score": motion_delta_score,
        "defects": defects,
        "evidence_hashes": evidence_hashes,
        "frame_diff": frame_diff.to_dict() if frame_diff is not None else None,
        "audio_forensics": (
            audio_forensics.to_dict() if audio_forensics is not None else None
        ),
        "stage1_jev": stage1_jev,
        "stage2_s2": stage2_s2,
    }
    canonical_body = json.dumps(report_body, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    receipt_sha256 = hashlib.sha256(canonical_body).hexdigest()

    if output_path is not None:
        resolved_out = Path(output_path)
    else:
        base_root = Path(repo_root) if repo_root is not None else Path.cwd()
        resolved_out = base_root / ".ops" / "receipts" / "multimodal_critic_receipt.json"

    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    report = MultimodalCriticReport(
        verdict=verdict,
        visual_score=visual_score,
        audio_score=audio_score,
        motion_delta_score=motion_delta_score,
        defects=defects,
        evidence_hashes=evidence_hashes,
        frame_diff=frame_diff,
        audio_forensics=audio_forensics,
        stage1_jev=stage1_jev,
        stage2_s2=stage2_s2,
        receipt_sha256=receipt_sha256,
        receipt_path=str(resolved_out),
    )
    resolved_out.write_text(
        json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return report


def _check_window_class_value(raw_val: Any) -> tuple[bool, str | None]:
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if not stripped:
            return False, None
        lowered = stripped.lower()
        if lowered in HOLLOW_WINDOW_CLASSES:
            return True, f"Tkinter/hollow stand-in window class detected: {raw_val!r}"
        for token in _WINDOW_CLASS_SPLIT_RE.split(lowered):
            if token and token in HOLLOW_WINDOW_CLASSES:
                return True, f"Tkinter/hollow stand-in window class detected: {raw_val!r}"
        return False, None
    if isinstance(raw_val, (list, tuple)):
        for item in raw_val:
            detected, reason = _check_window_class_value(item)
            if detected:
                return detected, reason
    return False, None


def detect_tkinter_standin(
    window_meta: Mapping[str, Any] | str | None,
) -> tuple[bool, str | None]:
    """Detect hollow Tkinter/Tcl-Tk stand-in windows from window metadata or class string."""
    if window_meta is None:
        return False, None
    if isinstance(window_meta, str):
        return _check_window_class_value(window_meta)
    if not isinstance(window_meta, Mapping):
        return False, None

    for key in _WINDOW_CLASS_KEYS:
        if key in window_meta:
            detected, reason = _check_window_class_value(window_meta[key])
            if detected:
                return detected, reason

    for nested_key in _NESTED_WINDOW_META_KEYS:
        nested = window_meta.get(nested_key)
        if isinstance(nested, (Mapping, str)):
            detected, reason = detect_tkinter_standin(nested)
            if detected:
                return detected, reason

    return False, None


def compute_png_shannon_entropy(
    png_path: str | Path,
    *,
    repo_root: str | Path | None = None,
    enforce_privacy_rail: bool = True,
) -> float:
    """Compute Shannon entropy in bits (0.0 to 8.0) over the RGB pixel byte histogram."""
    if enforce_privacy_rail:
        resolved = validate_capture_path_local(png_path, repo_root=repo_root)
    else:
        resolved = Path(png_path)

    raw_bytes = resolved.read_bytes()
    width, height, channels, pixels = _decode_png_rgb_or_rgba(raw_bytes)
    total_pixels = width * height
    if total_pixels <= 0 or not pixels:
        return 0.0

    counts = [0] * 256
    rgb_channels = min(channels, 3)
    if channels == 2:
        rgb_channels = 1

    if channels == rgb_channels:
        for b in pixels:
            counts[b] += 1
        total_samples = len(pixels)
    else:
        total_samples = total_pixels * rgb_channels
        for idx in range(total_pixels):
            base = idx * channels
            for c in range(rgb_channels):
                counts[pixels[base + c]] += 1

    if total_samples <= 0:
        return 0.0

    entropy = 0.0
    inv_total = 1.0 / float(total_samples)
    for count in counts:
        if count > 0:
            p = count * inv_total
            entropy -= p * math.log2(p)

    return 0.0 if entropy <= 0.0 else round(entropy, 6)


def _check_overlay_metadata(
    meta: Mapping[str, Any] | str | None,
) -> tuple[bool, str | None, str | None]:
    if meta is None:
        return False, None, None
    if isinstance(meta, str):
        for code, pattern, label in _OVERLAY_OCCLUSION_PATTERNS:
            if pattern.search(meta):
                return True, code, f"Explicit overlay occlusion label detected: '{label}'"
        return False, None, None
    if not isinstance(meta, Mapping):
        return False, None, None

    for key in _OVERLAY_OCCLUSION_META_KEYS:
        val = meta.get(key)
        if val is True:
            if "file_view" in key or "file_browser" in key:
                return True, "FILE_VIEW_OVERLAY_OCCLUSION", f"Metadata flag '{key}' is True."
            if "modal" in key:
                return True, "MODAL_OVERLAY_OCCLUSION", f"Metadata flag '{key}' is True."
            return True, "SPLASH_SCREEN_OCCLUSION", f"Metadata flag '{key}' is True."

    for key in (
        "overlay",
        "overlay_type",
        "window_title",
        "title",
        "active_dialog",
        "dialog",
        "label",
        "scene_state",
        "ui_state",
        "notes",
    ):
        val = meta.get(key)
        if isinstance(val, str):
            detected, code, reason = _check_overlay_metadata(val)
            if detected:
                return detected, code, reason

    for nested_key in _NESTED_WINDOW_META_KEYS:
        nested = meta.get(nested_key)
        if isinstance(nested, (Mapping, str)):
            detected, code, reason = _check_overlay_metadata(nested)
            if detected:
                return detected, code, reason

    return False, None, None


def _check_png_grey_overlay_heuristic(raw_bytes: bytes) -> tuple[bool, str | None, str | None]:
    """Deterministic pixel heuristic for blank-grey / dark-grey Blender splash/File-View occlusion."""
    width, height, channels, pixels = _decode_png_rgb_or_rgba(raw_bytes)
    total_pixels = width * height
    if total_pixels <= 0 or not pixels:
        return False, None, None

    grey_ui_pixels = 0
    lum_sum = 0.0
    lum_sq_sum = 0.0
    rgb_ch = 1 if channels == 2 else min(channels, 3)

    for idx in range(total_pixels):
        base = idx * channels
        if rgb_ch == 1:
            r = g = b = pixels[base]
        else:
            r = pixels[base]
            g = pixels[base + 1]
            b = pixels[base + 2]
        lum = (r + g + b) / 3.0
        lum_sum += lum
        lum_sq_sum += lum * lum
        if (max(r, g, b) - min(r, g, b)) <= 12 and 25.0 <= lum <= 115.0:
            grey_ui_pixels += 1

    grey_ratio = grey_ui_pixels / float(total_pixels)
    mean_lum = lum_sum / float(total_pixels)
    variance = max(0.0, (lum_sq_sum / float(total_pixels)) - (mean_lum * mean_lum))
    std_dev = math.sqrt(variance)

    if grey_ratio >= 0.85 and std_dev < 12.0:
        return (
            True,
            "BLANK_GREY_FRAME",
            (
                f"Uniform dark-grey/splash/File-View occlusion detected "
                f"(grey_ratio={grey_ratio:.3f}, lum_std={std_dev:.2f})."
            ),
        )
    return False, None, None


def detect_splash_or_overlay_occlusion(
    frame: str | Path | bytes | None = None,
    *,
    window_meta: Mapping[str, Any] | str | None = None,
    payload: Mapping[str, Any] | None = None,
    repo_root: str | Path | None = None,
    enforce_privacy_rail: bool = True,
) -> tuple[bool, str | None, str | None]:
    """Detect splash-screen, File-View-overlay, or blank-grey viewport occlusion."""
    for meta in (window_meta, payload):
        detected, code, reason = _check_overlay_metadata(meta)
        if detected:
            return detected, code, reason

    if frame is not None:
        if isinstance(frame, (bytes, bytearray)):
            raw_bytes = bytes(frame)
        else:
            resolved = (
                validate_capture_path_local(frame, repo_root=repo_root)
                if enforce_privacy_rail
                else Path(frame)
            )
            raw_bytes = resolved.read_bytes()
        return _check_png_grey_overlay_heuristic(raw_bytes)

    return False, None, None


def analyze_frame_sequence(
    frames: Sequence[str | Path | bytes],
    *,
    repo_root: str | Path | None = None,
    enforce_privacy_rail: bool = True,
    min_entropy_bits: float = 0.05,
) -> FrameSequenceMetrics:
    """Analyze a sequence of PNG frames for single-frame, static, blank, or occluded renders."""
    frame_list = list(frames)
    if not frame_list:
        return FrameSequenceMetrics(
            frame_count=0,
            frame_sha256s=(),
            changed_pair_count=0,
            total_pair_count=0,
            max_diff_ratio=0.0,
            mean_diff_ratio=0.0,
            min_entropy_bits=0.0,
            is_single_frame=True,
            is_static=True,
            has_blank_frame=False,
            has_overlay_occlusion=False,
        )

    raw_frames: list[bytes] = []
    sha256s: list[str] = []
    entropies: list[float] = []
    has_blank = False
    overlay_defects: list[str] = []
    overlay_reasons: list[str] = []

    for item in frame_list:
        if isinstance(item, (bytes, bytearray)):
            raw = bytes(item)
        else:
            resolved = (
                validate_capture_path_local(item, repo_root=repo_root)
                if enforce_privacy_rail
                else Path(item)
            )
            raw = resolved.read_bytes()
        raw_frames.append(raw)
        sha256s.append(hashlib.sha256(raw).hexdigest())

        width, height, channels, pixels = _decode_png_rgb_or_rgba(raw)
        total_pixels = width * height
        counts = [0] * 256
        rgb_ch = 1 if channels == 2 else min(channels, 3)
        first_rgb = tuple(pixels[c] for c in range(min(channels, 3))) if pixels else ()
        all_uniform = True
        for idx in range(total_pixels):
            base = idx * channels
            for c in range(rgb_ch):
                counts[pixels[base + c]] += 1
            if all_uniform:
                for c in range(len(first_rgb)):
                    if pixels[base + c] != first_rgb[c]:
                        all_uniform = False
                        break
        if all_uniform:
            has_blank = True

        total_samples = total_pixels * rgb_ch
        ent = 0.0
        if total_samples > 0:
            inv_total = 1.0 / float(total_samples)
            for count in counts:
                if count > 0:
                    p = count * inv_total
                    ent -= p * math.log2(p)
        entropies.append(0.0 if ent <= 0.0 else round(ent, 6))

        occ, occ_code, occ_reason = _check_png_grey_overlay_heuristic(raw)
        if occ and occ_code:
            overlay_defects.append(occ_code)
            if occ_reason:
                overlay_reasons.append(occ_reason)

    is_single = len(raw_frames) < 2
    diff_ratios: list[float] = []
    changed_pairs = 0
    for i in range(1, len(raw_frames)):
        diff, _ = _analyze_png_bytes_pair(raw_frames[i - 1], raw_frames[i])
        diff_ratios.append(diff.diff_ratio)
        if not diff.is_frozen:
            changed_pairs += 1

    max_diff = max(diff_ratios) if diff_ratios else 0.0
    mean_diff = (sum(diff_ratios) / len(diff_ratios)) if diff_ratios else 0.0
    is_static = is_single or changed_pairs == 0
    min_ent = min(entropies) if entropies else 0.0
    if min_ent < min_entropy_bits:
        has_blank = has_blank or (min_ent == 0.0)

    return FrameSequenceMetrics(
        frame_count=len(raw_frames),
        frame_sha256s=tuple(sha256s),
        changed_pair_count=changed_pairs,
        total_pair_count=len(diff_ratios),
        max_diff_ratio=round(max_diff, 6),
        mean_diff_ratio=round(mean_diff, 6),
        min_entropy_bits=round(min_ent, 6),
        is_single_frame=is_single,
        is_static=is_static,
        has_blank_frame=has_blank,
        has_overlay_occlusion=bool(overlay_defects),
        overlay_defects=tuple(dict.fromkeys(overlay_defects)),
        overlay_reasons=tuple(dict.fromkeys(overlay_reasons)),
    )


def _validate_mp4_artifact(
    mp4_path: str | Path,
    *,
    repo_root: str | Path | None = None,
    enforce_privacy_rail: bool = True,
) -> tuple[bool, str | None, str | None, str | None]:
    """Pure-stdlib structural check for an MP4 (ISO BMFF `ftyp` box + non-empty payload)."""
    resolved = (
        validate_capture_path_local(mp4_path, repo_root=repo_root)
        if enforce_privacy_rail
        else Path(mp4_path)
    )
    if not resolved.is_file():
        return False, "INVALID_MP4_ARTIFACT", f"MP4 artifact not found: {resolved}", None
    raw = resolved.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) < 16 or raw[4:8] != b"ftyp":
        return (
            False,
            "INVALID_MP4_ARTIFACT",
            f"MP4 artifact '{resolved.name}' lacks a valid ISO BMFF 'ftyp' header.",
            digest,
        )
    return True, None, None, digest


def verify_mp4_or_frame_sequence(
    *,
    frames: Sequence[str | Path | bytes] | None = None,
    mp4_path: str | Path | None = None,
    audio_clip: str | Path | None = None,
    window_meta: Mapping[str, Any] | str | None = None,
    payload: Mapping[str, Any] | None = None,
    require_audio: bool = False,
    require_audio_richness: bool | None = None,
    min_entropy_bits: float = 0.05,
    reject_clipping: bool = True,
    enforce_privacy_rail: bool = True,
    repo_root: str | Path | None = None,
) -> AdversarialCriticVerdict:
    """Verify a multi-frame PNG sequence and/or MP4 artifact (plus optional WAV audio)."""
    return run_adversarial_anti_hollowing_critic(
        frames=frames,
        mp4_path=mp4_path,
        audio_clip=audio_clip,
        window_meta=window_meta,
        payload=payload,
        min_entropy_bits=min_entropy_bits,
        reject_clipping=reject_clipping,
        require_visual_mutation=True,
        require_audio=require_audio,
        require_audio_richness=require_audio_richness,
        enforce_privacy_rail=enforce_privacy_rail,
        repo_root=repo_root,
    )


@dataclasses.dataclass
class AdversarialCriticVerdict:
    """Fail-closed verdict from the Cross-Family Adversarial Anti-Hollowing Critic."""

    ok: bool
    verdict: str
    defects: tuple[str, ...]
    reasons: tuple[str, ...]
    frame_diff: FrameDiffMetrics | None
    after_entropy_bits: float | None
    audio_forensics: AudioForensicsMetrics | None
    tkinter_standin_detected: bool
    shortcut_bypass_detected: bool
    stage1_jev: dict[str, Any]
    stage2_s2: dict[str, Any]
    evidence_hashes: dict[str, str]
    frame_sequence: FrameSequenceMetrics | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "verdict": str(self.verdict),
            "defects": [str(d) for d in self.defects],
            "reasons": [str(r) for r in self.reasons],
            "frame_diff": self.frame_diff.to_dict() if self.frame_diff is not None else None,
            "frame_sequence": (
                self.frame_sequence.to_dict() if self.frame_sequence is not None else None
            ),
            "after_entropy_bits": (
                float(self.after_entropy_bits)
                if self.after_entropy_bits is not None
                else None
            ),
            "audio_forensics": (
                self.audio_forensics.to_dict() if self.audio_forensics is not None else None
            ),
            "tkinter_standin_detected": bool(self.tkinter_standin_detected),
            "shortcut_bypass_detected": bool(self.shortcut_bypass_detected),
            "stage1_jev": dict(self.stage1_jev),
            "stage2_s2": dict(self.stage2_s2),
            "evidence_hashes": {str(k): str(v) for k, v in self.evidence_hashes.items()},
        }


def run_adversarial_anti_hollowing_critic(
    *,
    before_frame: str | Path | None = None,
    after_frame: str | Path | None = None,
    frames: Sequence[str | Path | bytes] | None = None,
    mp4_path: str | Path | None = None,
    audio_clip: str | Path | None = None,
    window_meta: Mapping[str, Any] | str | None = None,
    payload: Mapping[str, Any] | None = None,
    rubric: str = "Verify genuine hardware-driven visual/audio output with zero hollowing",
    min_entropy_bits: float = 0.05,
    reject_clipping: bool = True,
    require_visual_mutation: bool = False,
    require_audio: bool = False,
    require_audio_richness: bool | None = None,
    min_active_frequency_bands: int = _MIN_ACTIVE_FREQUENCY_BANDS,
    min_dynamic_range_db: float = _MIN_DYNAMIC_RANGE_DB,
    enforce_privacy_rail: bool = True,
    repo_root: str | Path | None = None,
) -> AdversarialCriticVerdict:
    """Run the Phase 33 Cross-Family Adversarial Anti-Hollowing Critic."""
    defects: list[str] = []
    reasons: list[str] = []
    evidence_hashes: dict[str, str] = {}

    # 1. Tkinter / hollow stand-in window class check
    tk_detected, tk_reason = detect_tkinter_standin(
        window_meta if window_meta is not None else payload
    )
    if tk_detected:
        defects.append("TKINTER_STANDIN_DETECTED")
        reasons.append(tk_reason or "Tkinter/hollow stand-in window class detected")

    # 1b. Explicit splash-screen / File-View / modal overlay metadata check
    occ_meta, occ_code, occ_reason = detect_splash_or_overlay_occlusion(
        None,
        window_meta=window_meta,
        payload=payload,
        repo_root=repo_root,
        enforce_privacy_rail=enforce_privacy_rail,
    )
    if occ_meta and occ_code:
        defects.append(occ_code)
        reasons.append(occ_reason or "Splash-screen or File-View overlay occlusion detected.")

    # 2. Visual frame-diff, sequence, MP4 & Shannon entropy forensics
    frame_diff: FrameDiffMetrics | None = None
    frame_sequence: FrameSequenceMetrics | None = None
    after_entropy_bits: float | None = None
    has_visual_evidence = False

    if before_frame is not None and after_frame is not None:
        has_visual_evidence = True
        frame_diff = analyze_frame_pair(
            before_frame,
            after_frame,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
        )
        evidence_hashes["before_frame_sha256"] = frame_diff.before_sha256
        evidence_hashes["after_frame_sha256"] = frame_diff.after_sha256
        after_entropy_bits = compute_png_shannon_entropy(
            after_frame,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
        )
        if frame_diff.is_frozen:
            defects.append("FROZEN_VISUAL_FRAME")
            reasons.append("Before and after frames are identical (frozen visual frame).")
        if frame_diff.is_blank_after:
            defects.append("FLAT_COLOR_FRAME")
            reasons.append("After frame is a uniform flat/solid color.")
        if after_entropy_bits < min_entropy_bits:
            defects.append("LOW_ENTROPY_RENDER")
            reasons.append(
                f"After-frame Shannon entropy {after_entropy_bits:.6f} bits is below "
                f"minimum threshold {min_entropy_bits:.6f} bits."
            )
        occ_px, occ_px_code, occ_px_reason = detect_splash_or_overlay_occlusion(
            after_frame,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
        )
        if occ_px and occ_px_code:
            defects.append(occ_px_code)
            reasons.append(occ_px_reason or "Blank-grey/overlay occlusion detected in after frame.")

    if frames is not None:
        has_visual_evidence = True
        frame_sequence = analyze_frame_sequence(
            frames,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
            min_entropy_bits=min_entropy_bits,
        )
        for idx, digest in enumerate(frame_sequence.frame_sha256s):
            evidence_hashes[f"frame_{idx}_sha256"] = digest
        if frame_sequence.is_single_frame:
            defects.append("SINGLE_FRAME_SEQUENCE")
            reasons.append(
                f"Frame sequence has only {frame_sequence.frame_count} frame(s); "
                "at least 2 distinct frames are required."
            )
        elif frame_sequence.is_static:
            defects.append("STATIC_FRAME_SEQUENCE")
            reasons.append("All consecutive frames in sequence are identical (static render).")
        if frame_sequence.has_blank_frame:
            defects.append("FLAT_COLOR_FRAME")
            reasons.append("One or more frames in sequence are blank/solid-color.")
        if frame_sequence.frame_count > 0 and frame_sequence.min_entropy_bits < min_entropy_bits:
            defects.append("LOW_ENTROPY_RENDER")
            reasons.append(
                f"Minimum frame sequence entropy {frame_sequence.min_entropy_bits:.6f} bits "
                f"is below threshold {min_entropy_bits:.6f} bits."
            )
        if frame_sequence.has_overlay_occlusion:
            defects.extend(frame_sequence.overlay_defects)
            reasons.extend(frame_sequence.overlay_reasons)

    if mp4_path is not None:
        has_visual_evidence = True
        mp4_ok, mp4_code, mp4_reason, mp4_sha = _validate_mp4_artifact(
            mp4_path,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
        )
        if mp4_sha:
            evidence_hashes["mp4_sha256"] = mp4_sha
        if not mp4_ok and mp4_code:
            defects.append(mp4_code)
            reasons.append(mp4_reason or "Invalid or empty MP4 artifact.")

    if require_visual_mutation and not has_visual_evidence:
        defects.append("MISSING_VISUAL_FRAMES")
        reasons.append("Visual mutation required but before_frame/after_frame not provided.")

    # 3. Audio forensics
    audio_forensics: AudioForensicsMetrics | None = None
    effective_require_richness = (
        bool(require_audio) if require_audio_richness is None else bool(require_audio_richness)
    )
    if audio_clip is not None:
        audio_forensics = analyze_wav_audio(
            audio_clip,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
        )
        evidence_hashes["audio_clip_sha256"] = audio_forensics.audio_sha256
        if audio_forensics.is_silent or audio_forensics.rms_linear <= _SILENCE_RMS_LINEAR_THRESHOLD:
            defects.append("SILENT_AUDIO_CLIP")
            reasons.append(
                f"Audio clip is silent (rms_linear={audio_forensics.rms_linear:.6f}, "
                f"rms_dbfs={audio_forensics.rms_dbfs:.2f})."
            )
        if reject_clipping and audio_forensics.clipping_detected:
            defects.append("CLIPPED_AUDIO_CLIP")
            reasons.append(
                f"Audio clip exhibits digital clipping (peak_dbfs={audio_forensics.peak_dbfs:.2f})."
            )
        if effective_require_richness and not audio_forensics.is_silent:
            if audio_forensics.active_frequency_bands < min_active_frequency_bands:
                defects.append("FLAT_SINGLE_TONE_AUDIO")
                reasons.append(
                    f"Audio clip has only {audio_forensics.active_frequency_bands} active "
                    f"frequency band(s) (minimum {min_active_frequency_bands} required)."
                )
            if audio_forensics.dynamic_range_db < min_dynamic_range_db:
                defects.append("LOW_DYNAMIC_RANGE_AUDIO")
                reasons.append(
                    f"Audio clip dynamic range {audio_forensics.dynamic_range_db:.2f} dB "
                    f"is below minimum {min_dynamic_range_db:.2f} dB."
                )
    elif require_audio:
        defects.append("MISSING_AUDIO_CLIP")
        reasons.append("Audio verification required but audio_clip not provided.")

    # 4. Banned hollowing shortcut scan
    shortcut_bypass_detected = False
    if payload is not None:
        shortcut_hits = list(_scan_banned_shortcuts(payload))
        seen_msgs = {msg for _, msg in shortcut_hits}
        _extra_shortcut_patterns = (
            ("SHORTCUT_CDP_EVAL", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE), "cdp_evaluate"),
            ("SHORTCUT_CDP_EVAL", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE), "page.evaluate"),
            ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessageW\b", re.IGNORECASE), "SendMessageW"),
            ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessageW\b", re.IGNORECASE), "PostMessageW"),
            ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
            ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
            ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
        )
        payload_blob = json.dumps(payload, default=str)
        for code, pat, label in _extra_shortcut_patterns:
            msg = f"banned hollowing shortcut detected: '{label}'"
            if msg not in seen_msgs and pat.search(payload_blob):
                seen_msgs.add(msg)
                shortcut_hits.append((code, msg))
        if shortcut_hits:
            shortcut_bypass_detected = True
            for code, msg in shortcut_hits:
                defects.append(code)
                reasons.append(msg)

    # 5. Stage 1 (Honest hosted Jev Vision metadata) & Stage 2 (OpenRouter S2 :floor)
    stage1_jev: dict[str, Any] = {
        "model": MODEL_SLUG_JEV_1_16_0,
        "endpoint": HOSTED_JEV_ENDPOINT,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "hosted": True,
        "local_execution": False,
        "zero_cost_claim": False,
        "evaluated_at_utc": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }
    stage2_s2 = build_s2_critic_request(
        rubric,
        before_frame=before_frame,
        after_frame=after_frame,
        audio_clip=audio_clip,
        frame_diff=frame_diff,
        audio_forensics=audio_forensics,
    )

    unique_defects = tuple(dict.fromkeys(defects))
    ok = len(unique_defects) == 0
    return AdversarialCriticVerdict(
        ok=ok,
        verdict="pass" if ok else "fail",
        defects=unique_defects,
        reasons=tuple(reasons),
        frame_diff=frame_diff,
        after_entropy_bits=after_entropy_bits,
        audio_forensics=audio_forensics,
        tkinter_standin_detected=tk_detected,
        shortcut_bypass_detected=shortcut_bypass_detected,
        stage1_jev=stage1_jev,
        stage2_s2=stage2_s2,
        evidence_hashes=evidence_hashes,
        frame_sequence=frame_sequence,
    )


# ---------------------------------------------------------------------------
# Phase 44-3: Live Visual & Auditory Multi-Take Director-Critic Loop
# ---------------------------------------------------------------------------

_EXTRA_DIRECTOR_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE), "cdp_evaluate"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE), "page.evaluate"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessageW\b", re.IGNORECASE), "SendMessageW"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessageW\b", re.IGNORECASE), "PostMessageW"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
)


@dataclasses.dataclass(frozen=True)
class DirectorTakeInput:
    """Domain-agnostic input bundle for a single take in the director-critic loop."""

    take_index: int = 0
    domain: str = "general"
    before_frame: str | Path | None = None
    after_frame: str | Path | None = None
    before_png: bytes | None = None
    after_png: bytes | None = None
    audio_clip: str | Path | None = None
    window_meta: Mapping[str, Any] | str | None = None
    payload: Mapping[str, Any] | None = None
    text_snapshot: str = ""
    capture_provenance: str = "repo_static_asset"
    sensitive_rois: tuple[tuple[int, int, int, int], ...] = ()
    stop_requested: bool = False


@dataclasses.dataclass(frozen=True)
class DeltaCritique:
    """Structured visual + auditory delta critique for a single take."""

    take_index: int
    visual_score: float
    audio_score: float
    combined_score: float
    score_delta: float
    visual_delta: float
    audio_delta: float
    directives: tuple[str, ...]
    defects: tuple[str, ...]
    purity_violations: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "take_index": int(self.take_index),
            "visual_score": float(self.visual_score),
            "audio_score": float(self.audio_score),
            "combined_score": float(self.combined_score),
            "score_delta": float(self.score_delta),
            "visual_delta": float(self.visual_delta),
            "audio_delta": float(self.audio_delta),
            "directives": list(self.directives),
            "defects": list(self.defects),
            "purity_violations": list(self.purity_violations),
            "summary": str(self.summary),
        }


@dataclasses.dataclass(frozen=True)
class DirectorTakeRecord:
    """Complete per-take record emitted by the multi-take director-critic loop."""

    take_index: int
    domain: str
    visual_score: float
    audio_score: float
    combined_score: float
    score_delta: float
    delta_critique: DeltaCritique
    purity_ok: bool
    purity_violations: tuple[str, ...]
    evidence_hashes: dict[str, str]
    frame_diff: FrameDiffMetrics | None
    audio_forensics: AudioForensicsMetrics | None
    after_entropy_bits: float | None
    ux_verdict: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "take_index": int(self.take_index),
            "domain": str(self.domain),
            "visual_score": float(self.visual_score),
            "audio_score": float(self.audio_score),
            "combined_score": float(self.combined_score),
            "score_delta": float(self.score_delta),
            "delta_critique": self.delta_critique.to_dict(),
            "purity_ok": bool(self.purity_ok),
            "purity_violations": list(self.purity_violations),
            "evidence_hashes": {str(k): str(v) for k, v in self.evidence_hashes.items()},
            "frame_diff": self.frame_diff.to_dict() if self.frame_diff is not None else None,
            "audio_forensics": (
                self.audio_forensics.to_dict() if self.audio_forensics is not None else None
            ),
            "after_entropy_bits": (
                float(self.after_entropy_bits)
                if self.after_entropy_bits is not None
                else None
            ),
            "ux_verdict": dict(self.ux_verdict) if self.ux_verdict is not None else None,
        }


@dataclasses.dataclass(frozen=True)
class MultiTakeDirectorCriticResult:
    """Aggregated result of a live visual & auditory multi-take director-critic loop."""

    converged: bool
    stop_reason: str
    purity_ok: bool
    purity_violations: tuple[str, ...]
    take_count: int
    best_take_index: int | None
    best_combined_score: float
    final_combined_score: float
    score_progression: tuple[float, ...]
    takes: tuple[DirectorTakeRecord, ...]
    final_directives: tuple[str, ...]
    model_slug: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "converged": bool(self.converged),
            "stop_reason": str(self.stop_reason),
            "purity_ok": bool(self.purity_ok),
            "purity_violations": list(self.purity_violations),
            "take_count": int(self.take_count),
            "best_take_index": self.best_take_index,
            "best_combined_score": float(self.best_combined_score),
            "final_combined_score": float(self.final_combined_score),
            "score_progression": [float(s) for s in self.score_progression],
            "takes": [t.to_dict() for t in self.takes],
            "final_directives": list(self.final_directives),
            "model_slug": str(self.model_slug),
            "receipt_sha256": str(self.receipt_sha256),
        }


def _analyze_png_bytes_pair(
    before_bytes: bytes,
    after_bytes: bytes,
) -> tuple[FrameDiffMetrics, float]:
    """Pure-stdlib in-memory pixel-diff + Shannon entropy for PNG byte pairs."""
    before_sha256 = hashlib.sha256(before_bytes).hexdigest()
    after_sha256 = hashlib.sha256(after_bytes).hexdigest()
    bw, bh, b_ch, b_pixels = _decode_png_rgb_or_rgba(before_bytes)
    aw, ah, a_ch, a_pixels = _decode_png_rgb_or_rgba(after_bytes)
    if bw != aw or bh != ah:
        raise ValueError(
            f"Frame dimensions do not match: before={bw}x{bh}, after={aw}x{ah}."
        )
    width, height = bw, bh
    total_pixels = width * height
    cmp_channels = min(b_ch, a_ch, 3)
    changed_pixels = 0
    total_abs_diff = 0
    grid_changed = [[0] * 4 for _ in range(4)]
    grid_total = [[0] * 4 for _ in range(4)]
    first_after_rgb = tuple(a_pixels[c] for c in range(min(a_ch, 3)))
    all_after_uniform = True
    counts = [0] * 256
    rgb_ch = 1 if a_ch == 2 else min(a_ch, 3)

    for y in range(height):
        gy = min(3, (y * 4) // height)
        for x in range(width):
            gx = min(3, (x * 4) // width)
            grid_total[gy][gx] += 1
            idx = y * width + x
            b_off = idx * b_ch
            a_off = idx * a_ch
            pixel_changed = False
            for c in range(cmp_channels):
                bv = b_pixels[b_off + c]
                av = a_pixels[a_off + c]
                if bv != av:
                    pixel_changed = True
                    total_abs_diff += abs(bv - av)
            for c in range(rgb_ch):
                counts[a_pixels[a_off + c]] += 1
            if all_after_uniform:
                for c in range(len(first_after_rgb)):
                    if a_pixels[a_off + c] != first_after_rgb[c]:
                        all_after_uniform = False
                        break
            if pixel_changed:
                changed_pixels += 1
                grid_changed[gy][gx] += 1

    diff_ratio = changed_pixels / total_pixels if total_pixels > 0 else 0.0
    mean_abs_diff = (
        total_abs_diff / (total_pixels * cmp_channels)
        if total_pixels > 0 and cmp_channels > 0
        else 0.0
    )
    heatmap_grid = [
        [
            round(grid_changed[r][c] / grid_total[r][c], 6) if grid_total[r][c] > 0 else 0.0
            for c in range(4)
        ]
        for r in range(4)
    ]
    total_samples = total_pixels * rgb_ch
    entropy = 0.0
    if total_samples > 0:
        inv_total = 1.0 / float(total_samples)
        for count in counts:
            if count > 0:
                p = count * inv_total
                entropy -= p * math.log2(p)
    after_entropy = 0.0 if entropy <= 0.0 else round(entropy, 6)

    diff_metrics = FrameDiffMetrics(
        before_sha256=before_sha256,
        after_sha256=after_sha256,
        width=width,
        height=height,
        changed_pixel_count=changed_pixels,
        total_pixel_count=total_pixels,
        diff_ratio=round(diff_ratio, 6),
        mean_abs_diff=round(mean_abs_diff, 6),
        is_frozen=(diff_ratio == 0.0),
        is_blank_after=all_after_uniform,
        heatmap_grid=heatmap_grid,
    )
    return diff_metrics, after_entropy


def _coerce_take_input(raw: DirectorTakeInput | Mapping[str, Any], idx: int) -> DirectorTakeInput:
    if isinstance(raw, DirectorTakeInput):
        return raw
    if isinstance(raw, Mapping):
        rois = raw.get("sensitive_rois", ())
        return DirectorTakeInput(
            take_index=int(raw.get("take_index", idx)),
            domain=str(raw.get("domain", "general")),
            before_frame=raw.get("before_frame"),
            after_frame=raw.get("after_frame"),
            before_png=raw.get("before_png"),
            after_png=raw.get("after_png"),
            audio_clip=raw.get("audio_clip"),
            window_meta=raw.get("window_meta"),
            payload=raw.get("payload"),
            text_snapshot=str(raw.get("text_snapshot", "")),
            capture_provenance=str(raw.get("capture_provenance", "repo_static_asset")),
            sensitive_rois=tuple(tuple(r) for r in rois),
            stop_requested=bool(raw.get("stop_requested", False)),
        )
    raise TypeError(f"Unsupported take input type: {type(raw).__name__}")


def _check_take_purity(take: DirectorTakeInput) -> tuple[list[str], bool]:
    """Enforce Canon Law 1 hardware-input purity & anti-hollowing on a single take.

    Returns ``(violations, is_hollow_payload_abort)``.
    """
    violations: list[str] = []
    hollow_abort = False

    tk_detected, tk_reason = detect_tkinter_standin(
        take.window_meta if take.window_meta is not None else take.payload
    )
    if tk_detected:
        violations.append(f"TKINTER_STANDIN_DETECTED:{tk_reason or 'hollow_window'}")

    if take.payload is not None and isinstance(take.payload, Mapping):
        # Reject hollow stub payloads like {"ok": true} or malformed evidence_hashes.
        if (
            not take.payload
            or set(take.payload.keys()).issubset(_HOLLOW_ONLY_KEYS)
            or "evidence_hashes" in take.payload
        ):
            try:
                reject_hollow_payload(take.payload)
            except AntiHollowingError as exc:
                violations.append(f"HOLLOW_PAYLOAD_REJECTED:{exc}")
                hollow_abort = True

        shortcut_hits = list(_scan_banned_shortcuts(take.payload))
        seen_msgs = {msg for _, msg in shortcut_hits}
        payload_blob = json.dumps(take.payload, default=str)
        for code, pat, label in _EXTRA_DIRECTOR_SHORTCUT_PATTERNS:
            msg = f"banned hollowing shortcut detected: '{label}'"
            if msg not in seen_msgs and pat.search(payload_blob):
                seen_msgs.add(msg)
                shortcut_hits.append((code, msg))
        for code, msg in shortcut_hits:
            violations.append(f"{code}:{msg}")

    return list(dict.fromkeys(violations)), hollow_abort


def run_multitake_director_critic_loop(
    takes: Iterable[DirectorTakeInput | Mapping[str, Any]],
    *,
    target_quality: float = 0.85,
    min_improvement_delta: float = 0.01,
    plateau_patience: int = 2,
    require_visual: bool = True,
    require_audio: bool = False,
    visual_weight: float = 0.6,
    audio_weight: float = 0.4,
    min_entropy_bits: float = 0.05,
    reject_clipping: bool = True,
    enforce_privacy_rail: bool = True,
    repo_root: str | Path | None = None,
    ux_judge: Any | None = None,
    expected_delta: Any | None = None,
    stop_signal: Callable[[], bool] | None = None,
) -> MultiTakeDirectorCriticResult:
    """Run a live visual & auditory multi-take director-critic loop.

    Grounded in live PNG pixels, WAV audio forensics, and optional hosted
    ``MODEL_SLUG_JEV_1_16_0`` escalation via ``ux_judge``. Enforces Canon Law 1
    hardware-input purity and anti-hollowing rejection on every take, and
    converges dynamically via target-quality, plateau, or external stop-signal
    rules without invented hard take caps.
    """
    records: list[DirectorTakeRecord] = []
    score_progression: list[float] = []
    all_purity_violations: list[str] = []

    prev_combined = 0.0
    prev_visual = 0.0
    prev_audio = 0.0
    plateau_streak = 0
    best_take_index: int | None = None
    best_combined_score = -1.0
    converged = False
    stop_reason = "takes_exhausted"
    purity_ok = True

    for idx, raw_take in enumerate(takes):
        take = _coerce_take_input(raw_take, idx)
        violations, hollow_abort = _check_take_purity(take)
        if violations:
            purity_ok = False
            all_purity_violations.extend(violations)
            critique = DeltaCritique(
                take_index=take.take_index,
                visual_score=0.0,
                audio_score=0.0,
                combined_score=0.0,
                score_delta=round(0.0 - prev_combined, 6) if idx > 0 else 0.0,
                visual_delta=round(0.0 - prev_visual, 6) if idx > 0 else 0.0,
                audio_delta=round(0.0 - prev_audio, 6) if idx > 0 else 0.0,
                directives=("abort_hollow_input",),
                defects=tuple(violations),
                purity_violations=tuple(violations),
                summary=f"Take {take.take_index} aborted: Canon Law 1 / anti-hollowing violation.",
            )
            records.append(
                DirectorTakeRecord(
                    take_index=take.take_index,
                    domain=take.domain,
                    visual_score=0.0,
                    audio_score=0.0,
                    combined_score=0.0,
                    score_delta=critique.score_delta,
                    delta_critique=critique,
                    purity_ok=False,
                    purity_violations=tuple(violations),
                    evidence_hashes={},
                    frame_diff=None,
                    audio_forensics=None,
                    after_entropy_bits=None,
                    ux_verdict=None,
                )
            )
            score_progression.append(0.0)
            stop_reason = (
                "aborted_hollow_payload"
                if hollow_abort
                else "aborted_canon_law_1_violation"
            )
            converged = False
            break

        evidence_hashes: dict[str, str] = {}
        defects: list[str] = []
        directives: list[str] = []
        frame_diff: FrameDiffMetrics | None = None
        after_entropy: float | None = None
        before_bytes_for_ux: bytes | None = take.before_png
        after_bytes_for_ux: bytes | None = take.after_png

        if take.before_frame is not None and take.after_frame is not None:
            frame_diff = analyze_frame_pair(
                take.before_frame,
                take.after_frame,
                repo_root=repo_root,
                enforce_privacy_rail=enforce_privacy_rail,
            )
            after_entropy = compute_png_shannon_entropy(
                take.after_frame,
                repo_root=repo_root,
                enforce_privacy_rail=enforce_privacy_rail,
            )
            evidence_hashes["before_frame_sha256"] = frame_diff.before_sha256
            evidence_hashes["after_frame_sha256"] = frame_diff.after_sha256
            if ux_judge is not None and before_bytes_for_ux is None:
                before_bytes_for_ux = Path(take.before_frame).read_bytes()
                after_bytes_for_ux = Path(take.after_frame).read_bytes()
        elif take.before_png is not None and take.after_png is not None:
            frame_diff, after_entropy = _analyze_png_bytes_pair(
                take.before_png, take.after_png
            )
            evidence_hashes["before_frame_sha256"] = frame_diff.before_sha256
            evidence_hashes["after_frame_sha256"] = frame_diff.after_sha256

        if frame_diff is not None:
            if frame_diff.is_frozen:
                defects.append("FROZEN_VISUAL_FRAME")
                directives.append("increase_visual_contrast_or_mutation")
            if frame_diff.is_blank_after:
                defects.append("FLAT_COLOR_FRAME")
                directives.append("increase_visual_contrast_or_mutation")
            if after_entropy is not None and after_entropy < min_entropy_bits:
                defects.append("LOW_ENTROPY_RENDER")
                directives.append("increase_visual_contrast_or_mutation")
            if frame_diff.is_frozen or frame_diff.is_blank_after:
                visual_score = 0.0
            else:
                entropy_factor = (
                    min(1.0, (after_entropy or 0.0) / 4.0)
                    if after_entropy is not None
                    else 0.5
                )
                visual_score = round(
                    min(1.0, 0.35 + 0.45 * min(1.0, frame_diff.diff_ratio * 2.0) + 0.20 * entropy_factor),
                    6,
                )
        else:
            visual_score = 0.0
            if require_visual:
                defects.append("MISSING_VISUAL_FRAMES")
                directives.append("reobserve_or_zoom")

        audio_forensics: AudioForensicsMetrics | None = None
        if take.audio_clip is not None:
            audio_forensics = analyze_wav_audio(
                take.audio_clip,
                repo_root=repo_root,
                enforce_privacy_rail=enforce_privacy_rail,
            )
            evidence_hashes["audio_clip_sha256"] = audio_forensics.audio_sha256
            if audio_forensics.is_silent:
                defects.append("SILENT_AUDIO_CLIP")
                directives.append("resolve_audio_silence")
                audio_score = 0.0
            elif reject_clipping and audio_forensics.clipping_detected:
                defects.append("CLIPPED_AUDIO_CLIP")
                directives.append("reduce_audio_clipping")
                audio_score = 0.65
            else:
                audio_score = 1.0 if audio_forensics.duration_s > 0.0 else 0.0
                if audio_score == 0.0:
                    defects.append("ZERO_DURATION_AUDIO")
                    directives.append("resolve_audio_silence")
        else:
            audio_score = 0.0
            if require_audio:
                defects.append("MISSING_AUDIO_CLIP")
                directives.append("resolve_audio_silence")

        ux_verdict_dict: dict[str, Any] | None = None
        if (
            ux_judge is not None
            and expected_delta is not None
            and before_bytes_for_ux is not None
            and after_bytes_for_ux is not None
        ):
            verdict = ux_judge.evaluate_still(
                before_bytes_for_ux,
                after_bytes_for_ux,
                expected_delta,
                capture_provenance=take.capture_provenance,
                sensitive_rois=take.sensitive_rois,
                text_snapshot=take.text_snapshot,
            )
            ux_verdict_dict = verdict.to_dict()
            if not verdict.passed:
                defects.append(f"UX_JUDGE_{verdict.status.upper()}")
                if verdict.replan.action in ("zoom_bbox", "reobserve"):
                    directives.append("reobserve_or_zoom")
                elif verdict.replan.action == "rollback":
                    directives.append("increase_visual_contrast_or_mutation")
            visual_score = round(0.5 * visual_score + 0.5 * float(verdict.confidence), 6)

        has_visual = frame_diff is not None or require_visual
        has_audio = audio_forensics is not None or require_audio
        if has_visual and has_audio:
            w_sum = max(1e-9, float(visual_weight) + float(audio_weight))
            combined_score = round(
                (float(visual_weight) * visual_score + float(audio_weight) * audio_score) / w_sum,
                6,
            )
        elif has_audio:
            combined_score = round(audio_score, 6)
        else:
            combined_score = round(visual_score, 6)

        score_delta = round(combined_score - prev_combined, 6) if idx > 0 else 0.0
        visual_delta = round(visual_score - prev_visual, 6) if idx > 0 else 0.0
        audio_delta = round(audio_score - prev_audio, 6) if idx > 0 else 0.0

        unique_defects = tuple(dict.fromkeys(defects))
        if combined_score >= target_quality and not unique_defects:
            directives.append("converged")
        elif not directives and combined_score < target_quality:
            directives.append("increase_visual_contrast_or_mutation")

        unique_directives = tuple(dict.fromkeys(directives))
        critique = DeltaCritique(
            take_index=take.take_index,
            visual_score=visual_score,
            audio_score=audio_score,
            combined_score=combined_score,
            score_delta=score_delta,
            visual_delta=visual_delta,
            audio_delta=audio_delta,
            directives=unique_directives,
            defects=unique_defects,
            purity_violations=(),
            summary=(
                f"Take {take.take_index} ({take.domain}): combined={combined_score:.3f} "
                f"(delta={score_delta:+.3f}, visual={visual_score:.3f}, audio={audio_score:.3f})."
            ),
        )
        record = DirectorTakeRecord(
            take_index=take.take_index,
            domain=take.domain,
            visual_score=visual_score,
            audio_score=audio_score,
            combined_score=combined_score,
            score_delta=score_delta,
            delta_critique=critique,
            purity_ok=True,
            purity_violations=(),
            evidence_hashes=evidence_hashes,
            frame_diff=frame_diff,
            audio_forensics=audio_forensics,
            after_entropy_bits=after_entropy,
            ux_verdict=ux_verdict_dict,
        )
        records.append(record)
        score_progression.append(combined_score)

        if combined_score > best_combined_score:
            best_combined_score = combined_score
            best_take_index = take.take_index

        if take.stop_requested or (stop_signal is not None and stop_signal()):
            stop_reason = "external_stop_signal"
            converged = combined_score >= target_quality and not unique_defects
            break

        if combined_score >= target_quality and not unique_defects:
            converged = True
            stop_reason = "target_quality_met"
            break

        if idx > 0:
            if score_delta < min_improvement_delta:
                plateau_streak += 1
            else:
                plateau_streak = 0
            if plateau_patience > 0 and plateau_streak >= plateau_patience:
                converged = True
                stop_reason = "score_plateau"
                break

        prev_combined = combined_score
        prev_visual = visual_score
        prev_audio = audio_score

    final_score = score_progression[-1] if score_progression else 0.0
    final_directives = (
        records[-1].delta_critique.directives if records else ("reobserve_or_zoom",)
    )
    receipt_body = {
        "converged": converged,
        "stop_reason": stop_reason,
        "purity_ok": purity_ok,
        "purity_violations": list(dict.fromkeys(all_purity_violations)),
        "take_count": len(records),
        "best_take_index": best_take_index,
        "best_combined_score": max(0.0, best_combined_score),
        "final_combined_score": final_score,
        "score_progression": score_progression,
        "final_directives": list(final_directives),
        "model_slug": MODEL_SLUG_JEV_1_16_0,
    }
    receipt_sha256 = hashlib.sha256(
        json.dumps(receipt_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return MultiTakeDirectorCriticResult(
        converged=converged,
        stop_reason=stop_reason,
        purity_ok=purity_ok,
        purity_violations=tuple(dict.fromkeys(all_purity_violations)),
        take_count=len(records),
        best_take_index=best_take_index,
        best_combined_score=round(max(0.0, best_combined_score), 6),
        final_combined_score=round(final_score, 6),
        score_progression=tuple(score_progression),
        takes=tuple(records),
        final_directives=final_directives,
        model_slug=MODEL_SLUG_JEV_1_16_0,
        receipt_sha256=receipt_sha256,
    )
