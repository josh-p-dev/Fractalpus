"""Universal Multi-Seat Audio/Video Capture & Multimodal S2 Frame-Diff Critic.

Pure-stdlib deterministic visual/audio forensics (Stage 1) paired with honest
hosted Jev Vision metadata and OpenRouter System-2 multimodal critique (Stage 2).
Enforces the Hard Privacy Rail, anti-hollowing SHA-256 evidence verification,
and fail-closed mutation/audio gating.
"""

from __future__ import annotations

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
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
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

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID

__all__ = [
    "HOLLOW_WINDOW_CLASSES",
    "AdversarialCriticVerdict",
    "AntiHollowingError",
    "AudioForensicsMetrics",
    "FrameDiffMetrics",
    "MultimodalCriticReport",
    "analyze_frame_pair",
    "analyze_wav_audio",
    "build_s2_critic_request",
    "compute_png_shannon_entropy",
    "detect_tkinter_standin",
    "evaluate_multimodal_av",
    "reject_hollow_payload",
    "run_adversarial_anti_hollowing_critic",
    "validate_capture_path_local",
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
_CLIP_THRESHOLD_LINEAR = 0.999
_HOLLOW_ONLY_KEYS = frozenset({"ok", "status", "message", "verdict"})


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
    crossings = 0
    if ch0_count > 1:
        prev = samples[0]
        for i in range(1, ch0_count):
            curr = samples[i * channels]
            if (prev < 0.0 <= curr) or (prev >= 0.0 > curr):
                crossings += 1
            prev = curr
        zcr = crossings / float(ch0_count - 1)
    else:
        zcr = 0.0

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
        is_silent=(rms_dbfs <= _SILENCE_THRESHOLD_DBFS),
        clipping_detected=(peak_linear >= _CLIP_THRESHOLD_LINEAR),
    )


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "verdict": str(self.verdict),
            "defects": [str(d) for d in self.defects],
            "reasons": [str(r) for r in self.reasons],
            "frame_diff": self.frame_diff.to_dict() if self.frame_diff is not None else None,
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
    audio_clip: str | Path | None = None,
    window_meta: Mapping[str, Any] | str | None = None,
    payload: Mapping[str, Any] | None = None,
    rubric: str = "Verify genuine hardware-driven visual/audio output with zero hollowing",
    min_entropy_bits: float = 0.05,
    reject_clipping: bool = True,
    require_visual_mutation: bool = False,
    require_audio: bool = False,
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

    # 2. Visual frame-diff & Shannon entropy forensics
    frame_diff: FrameDiffMetrics | None = None
    after_entropy_bits: float | None = None
    if before_frame is not None and after_frame is not None:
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
    elif require_visual_mutation:
        defects.append("MISSING_VISUAL_FRAMES")
        reasons.append("Visual mutation required but before_frame/after_frame not provided.")

    # 3. Audio forensics
    audio_forensics: AudioForensicsMetrics | None = None
    if audio_clip is not None:
        audio_forensics = analyze_wav_audio(
            audio_clip,
            repo_root=repo_root,
            enforce_privacy_rail=enforce_privacy_rail,
        )
        evidence_hashes["audio_clip_sha256"] = audio_forensics.audio_sha256
        if audio_forensics.is_silent:
            defects.append("SILENT_AUDIO_CLIP")
            reasons.append(
                f"Audio clip is silent (rms_dbfs={audio_forensics.rms_dbfs:.2f})."
            )
        if reject_clipping and audio_forensics.clipping_detected:
            defects.append("CLIPPED_AUDIO_CLIP")
            reasons.append(
                f"Audio clip exhibits digital clipping (peak_dbfs={audio_forensics.peak_dbfs:.2f})."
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
    )
