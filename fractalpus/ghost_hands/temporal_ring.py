"""In-RAM temporal A/V ring buffer, signal analysis, and contained MP4 clip capture."""

from __future__ import annotations

import array
import collections
import dataclasses
import datetime as _dt
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_MAX_RAM_BYTES = 512 * 1024 * 1024
DEFAULT_WINDOW_SECONDS = 30.0
DEFAULT_CLIP_TTL_HOURS = 24.0
DEFAULT_SAMPLE_RATE_HZ = 48000
DEFAULT_CHANNELS = 2
_SILENCE_DBFS = -120.0
_CLIP_AMPLITUDE_THRESHOLD = 0.9999

_PIXEL_FORMAT_MAP: dict[str, tuple[str, int]] = {
    "bgra": ("bgra", 4),
    "rgba": ("rgba", 4),
    "rgb24": ("rgb24", 3),
    "bgr24": ("bgr24", 3),
    "gray8": ("gray", 1),
}

_DEFAULT_RING_LOCK = threading.Lock()
_DEFAULT_RING: TemporalAVRingBuffer | None = None


class TemporalRingContainmentError(ValueError):
    """Raised when a capture path violates `<repo_root>/.ops/captures/` containment."""


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if `path` is a symlink or Windows junction/reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(path):
                return True
        except OSError:
            return True
    if os.name == "nt":
        try:
            st = os.lstat(path)
            file_attr = getattr(st, "st_file_attributes", 0)
            if file_attr & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
                return True
        except OSError:
            pass
    return False


def _reject_raw_path_hazards(raw_value: str | Path) -> str:
    """Reject NUL bytes, `..` traversal segments, and UNC/device prefixes."""
    raw = str(raw_value)
    if not raw or not raw.strip():
        raise TemporalRingContainmentError("Capture path must not be empty.")
    if "\x00" in raw:
        raise TemporalRingContainmentError("Capture path contains NUL byte.")
    if raw.startswith(("\\\\?\\", "\\\\.\\", "\\\\", "//")):
        raise TemporalRingContainmentError(f"UNC or device path prefix rejected: {raw!r}")
    normalized_slashes = raw.replace("\\", "/")
    segments = normalized_slashes.split("/")
    if any(seg == ".." for seg in segments):
        raise TemporalRingContainmentError(f"Path traversal segment '..' rejected: {raw!r}")
    return raw


def _canonical_captures_root(repo_root: str | Path | None) -> Path:
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return (base.resolve(strict=False) / ".ops" / "captures").resolve(strict=False)


def _is_within_root(path: Path, root: Path, *, allow_same: bool) -> bool:
    norm_path = os.path.normcase(os.path.normpath(str(path)))
    norm_root = os.path.normcase(os.path.normpath(str(root)))
    if norm_path == norm_root:
        return allow_same
    prefix = norm_root if norm_root.endswith(os.sep) else norm_root + os.sep
    return norm_path.startswith(prefix)


def _check_symlinks_under_root(candidate: Path, canonical_root: Path) -> None:
    """Reject any symlink or junction along `candidate` resolving outside `canonical_root`."""
    norm_cand = os.path.normcase(os.path.normpath(str(candidate)))
    norm_root = os.path.normcase(os.path.normpath(str(canonical_root)))

    # If the candidate itself is the root (or lexically outside), check the candidate node directly.
    if norm_cand == norm_root:
        if (candidate.exists() or _is_reparse_or_symlink(candidate)) and _is_reparse_or_symlink(candidate):
            resolved = candidate.resolve(strict=False)
            if not _is_within_root(resolved, canonical_root, allow_same=True):
                raise TemporalRingContainmentError(
                    f"Captures root link escapes containment: {candidate} -> {resolved}"
                )
        return

    prefix = norm_root if norm_root.endswith(os.sep) else norm_root + os.sep
    if not norm_cand.startswith(prefix):
        # Still check whether it's a symlink/junction escaping outside.
        resolved = candidate.resolve(strict=False)
        if not _is_within_root(resolved, canonical_root, allow_same=True):
            raise TemporalRingContainmentError(
                f"Path escapes containment root {canonical_root}: {candidate}"
            )
        return

    rel_part = os.path.normpath(str(candidate))[len(os.path.normpath(str(canonical_root))) :].lstrip("\\/")
    current = canonical_root
    if _is_reparse_or_symlink(current):
        resolved_root = current.resolve(strict=False)
        if not _is_within_root(resolved_root, canonical_root, allow_same=True):
            raise TemporalRingContainmentError(
                f"Captures root link escapes containment: {current} -> {resolved_root}"
            )
    for part in Path(rel_part).parts:
        current = current / part
        if _is_reparse_or_symlink(current):
            resolved_link = current.resolve(strict=False)
            if not _is_within_root(resolved_link, canonical_root, allow_same=True):
                raise TemporalRingContainmentError(
                    f"Symlink/junction escapes containment root {canonical_root}: {current} -> {resolved_link}"
                )


def _to_candidate_path(raw: str, repo_root: str | Path | None) -> Path:
    base = (Path(repo_root) if repo_root is not None else Path.cwd()).resolve(strict=False)
    raw_path = Path(raw)
    if raw_path.is_absolute():
        return Path(os.path.abspath(str(raw_path)))
    return Path(os.path.abspath(str(base / raw_path)))


def validate_ops_captures_dir(
    output_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that `output_dir` stays strictly within `<repo_root>/.ops/captures/`.

    Raises `TemporalRingContainmentError` (fail-closed) on any traversal, UNC/device
    prefix, NUL byte, symlink/junction escape, or path outside the captures directory.
    """
    raw = _reject_raw_path_hazards(output_dir)
    canonical_root = _canonical_captures_root(repo_root)
    candidate = _to_candidate_path(raw, repo_root)

    if not _is_within_root(candidate, canonical_root, allow_same=True):
        raise TemporalRingContainmentError(
            f"Capture directory must be within {canonical_root}: {candidate}"
        )

    _check_symlinks_under_root(candidate, canonical_root)
    resolved = candidate.resolve(strict=False)
    if not _is_within_root(resolved, canonical_root, allow_same=True):
        raise TemporalRingContainmentError(
            f"Resolved capture directory escapes {canonical_root}: {resolved}"
        )
    return resolved


def validate_ops_capture_file(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture file target lies strictly inside `<repo_root>/.ops/captures/`.

    The file path must not equal `<repo_root>/.ops/captures/` itself, and any
    symlink/junction along its path or at the target must resolve inside that directory.
    """
    raw = _reject_raw_path_hazards(path)
    canonical_root = _canonical_captures_root(repo_root)
    candidate = _to_candidate_path(raw, repo_root)

    if not _is_within_root(candidate, canonical_root, allow_same=False):
        raise TemporalRingContainmentError(
            f"Capture file must be strictly inside {canonical_root}: {candidate}"
        )

    validate_ops_captures_dir(candidate.parent, repo_root=repo_root)
    _check_symlinks_under_root(candidate, canonical_root)

    resolved = candidate.resolve(strict=False)
    if not _is_within_root(resolved, canonical_root, allow_same=False):
        raise TemporalRingContainmentError(
            f"Resolved capture file escapes {canonical_root}: {resolved}"
        )
    return resolved


@dataclasses.dataclass
class TemporalClipReceipt:
    """JSON-safe receipt describing a captured temporal A/V clip."""

    clip_path: str
    clip_sha256: str
    size_bytes: int
    duration_s: float
    fps: float
    sample_rate_hz: int
    channels: int
    include_audio: bool
    pid: int | None
    t_onset_ms: list[float]
    t_motion_onset_ms: list[float]
    rms_dbfs: float
    peak_dbfs: float
    lufs_approx: float
    clipping_detected: bool
    codec_video: str
    codec_audio: str | None
    ram_bytes_used: int
    source: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe dict with zero `bytes`/`bytearray` values."""
        return {
            "clip_path": str(self.clip_path),
            "clip_sha256": str(self.clip_sha256),
            "size_bytes": int(self.size_bytes),
            "duration_s": float(self.duration_s),
            "fps": float(self.fps),
            "sample_rate_hz": int(self.sample_rate_hz),
            "channels": int(self.channels),
            "include_audio": bool(self.include_audio),
            "pid": int(self.pid) if self.pid is not None else None,
            "t_onset_ms": [float(v) for v in self.t_onset_ms],
            "t_motion_onset_ms": [float(v) for v in self.t_motion_onset_ms],
            "rms_dbfs": float(self.rms_dbfs),
            "peak_dbfs": float(self.peak_dbfs),
            "lufs_approx": float(self.lufs_approx),
            "clipping_detected": bool(self.clipping_detected),
            "codec_video": str(self.codec_video),
            "codec_audio": str(self.codec_audio) if self.codec_audio is not None else None,
            "ram_bytes_used": int(self.ram_bytes_used),
            "source": str(self.source),
        }


def _to_f32_array(samples: Sequence[float] | bytes | bytearray | memoryview) -> array.array:
    """Convert f32le bytes or float sequence into an `array('f')`."""
    if isinstance(samples, (bytes, bytearray, memoryview)):
        raw = bytes(samples)
        usable = len(raw) - (len(raw) % 4)
        arr = array.array("f")
        if usable:
            arr.frombytes(raw[:usable])
            if sys.byteorder != "little":
                arr.byteswap()
        return arr
    return array.array("f", (float(x) for x in samples))


def _to_f32_bytes(samples: Sequence[float] | bytes | bytearray | memoryview) -> bytes:
    """Convert f32le bytes or float sequence into little-endian float32 PCM bytes."""
    if isinstance(samples, (bytes, bytearray, memoryview)):
        raw = bytes(samples)
        usable = len(raw) - (len(raw) % 4)
        return raw[:usable]
    arr = array.array("f", (float(x) for x in samples))
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def _amp_to_dbfs(amp: float) -> float:
    if amp <= 0.0:
        return _SILENCE_DBFS
    return max(_SILENCE_DBFS, 20.0 * math.log10(amp))


def detect_audio_onsets(
    samples: Sequence[float] | bytes | bytearray | memoryview,
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    channels: int = DEFAULT_CHANNELS,
    hop_ms: float = 1.0,
    window_ms: float = 4.0,
    threshold_ratio: float = 2.5,
    min_gap_ms: float = 60.0,
    energy_floor_dbfs: float = -45.0,
) -> dict[str, Any]:
    """Detect rising-edge audio onsets and loudness metrics in pure Python.

    Accepts interleaved f32le bytes or a sequence of floats. Refines each rising
    hop to the first frame exceeding the onset amplitude threshold for accurate
    leading-edge timing.
    """
    if sample_rate_hz <= 0:
        raise ValueError("sample_rate_hz must be positive.")
    if channels <= 0:
        raise ValueError("channels must be positive.")

    arr = _to_f32_array(samples)
    total_samples = len(arr)
    num_frames = total_samples // channels

    if num_frames == 0:
        return {
            "t_onset_ms": [],
            "rms_dbfs": _SILENCE_DBFS,
            "peak_dbfs": _SILENCE_DBFS,
            "lufs_approx": _SILENCE_DBFS,
            "clipping_detected": False,
            "clipped_samples": 0,
            "duration_ms": 0.0,
        }

    sum_sq_all = 0.0
    peak_amp = 0.0
    clipped_samples = 0
    for s in arr:
        a = abs(s)
        peak_amp = max(peak_amp, a)
        if a >= _CLIP_AMPLITUDE_THRESHOLD:
            clipped_samples += 1
        sum_sq_all += s * s

    rms_all = math.sqrt(sum_sq_all / total_samples)
    rms_dbfs = _amp_to_dbfs(rms_all)
    peak_dbfs = _amp_to_dbfs(peak_amp)
    lufs_approx = max(_SILENCE_DBFS, rms_dbfs - 0.691) if rms_all > 0.0 else _SILENCE_DBFS
    duration_ms = (num_frames / sample_rate_hz) * 1000.0

    # Per-frame mono power and prefix sums for O(N) windowed RMS.
    frame_energy = [0.0] * num_frames
    prefix = [0.0] * (num_frames + 1)
    if channels == 1:
        for i in range(num_frames):
            v = arr[i]
            e = v * v
            frame_energy[i] = e
            prefix[i + 1] = prefix[i] + e
    else:
        idx = 0
        inv_ch = 1.0 / channels
        for i in range(num_frames):
            e = 0.0
            for _ in range(channels):
                v = arr[idx]
                e += v * v
                idx += 1
            e *= inv_ch
            frame_energy[i] = e
            prefix[i + 1] = prefix[i] + e

    hop_frames = max(1, round(sample_rate_hz * hop_ms / 1000.0))
    win_frames = max(1, round(sample_rate_hz * window_ms / 1000.0))
    floor_amp = 10.0 ** (energy_floor_dbfs / 20.0)

    t_onset_ms: list[float] = []
    last_onset_ms = -1e12
    prev_rms = 0.0
    baseline_rms = 0.0
    in_event = False
    event_peak_rms = 0.0

    for h_start in range(0, num_frames, hop_frames):
        h_end = min(num_frames, h_start + win_frames)
        span = h_end - h_start
        cur_rms = math.sqrt((prefix[h_end] - prefix[h_start]) / span) if span > 0 else 0.0
        hop_ms_pos = (h_start / sample_rate_hz) * 1000.0

        if in_event:
            if cur_rms > event_peak_rms:
                event_peak_rms = cur_rms
            elif cur_rms < max(floor_amp * 0.7, event_peak_rms * 0.35):
                in_event = False
                event_peak_rms = 0.0

        ref_rms = max(baseline_rms, prev_rms)
        above_floor = cur_rms >= floor_amp
        rising = cur_rms >= max(floor_amp, prev_rms * threshold_ratio)
        if not in_event and above_floor and (rising or (baseline_rms < floor_amp and prev_rms < floor_amp)):
            # Refine to the first frame inside the rising window that exceeds the sample threshold.
            sample_thresh = max(floor_amp, min(cur_rms * 0.5, ref_rms * threshold_ratio if ref_rms > 0 else floor_amp))
            sample_thresh_sq = sample_thresh * sample_thresh
            search_start = max(0, h_start - hop_frames)
            search_end = min(num_frames, h_start + win_frames)
            refined_frame = h_start
            for f_idx in range(search_start, search_end):
                if frame_energy[f_idx] >= sample_thresh_sq:
                    refined_frame = f_idx
                    break
            onset_ms = (refined_frame / sample_rate_hz) * 1000.0
            if onset_ms - last_onset_ms >= min_gap_ms:
                t_onset_ms.append(round(onset_ms, 3))
                last_onset_ms = onset_ms
                in_event = True
                event_peak_rms = cur_rms
        elif (
            in_event
            and above_floor
            and cur_rms >= prev_rms * threshold_ratio
            and cur_rms >= floor_amp * 1.5
            and hop_ms_pos - last_onset_ms >= min_gap_ms
        ):
            # Allow a sharp secondary transient if past min_gap_ms.
            sample_thresh = max(floor_amp, prev_rms * threshold_ratio)
            sample_thresh_sq = sample_thresh * sample_thresh
            search_start = max(0, h_start - hop_frames)
            search_end = min(num_frames, h_start + win_frames)
            refined_frame = h_start
            for f_idx in range(search_start, search_end):
                if frame_energy[f_idx] >= sample_thresh_sq:
                    refined_frame = f_idx
                    break
            onset_ms = (refined_frame / sample_rate_hz) * 1000.0
            if onset_ms - last_onset_ms >= min_gap_ms:
                t_onset_ms.append(round(onset_ms, 3))
                last_onset_ms = onset_ms
                event_peak_rms = cur_rms

        # Track slow background floor without pulling it up immediately on short impulses.
        if cur_rms < floor_amp:
            baseline_rms = 0.9 * baseline_rms + 0.1 * cur_rms
        else:
            baseline_rms = 0.98 * baseline_rms + 0.02 * cur_rms
        prev_rms = cur_rms

    return {
        "t_onset_ms": t_onset_ms,
        "rms_dbfs": round(rms_dbfs, 3),
        "peak_dbfs": round(peak_dbfs, 3),
        "lufs_approx": round(lufs_approx, 3),
        "clipping_detected": clipped_samples > 0,
        "clipped_samples": int(clipped_samples),
        "duration_ms": round(duration_ms, 3),
    }


def _mean_luma(frame_bytes: bytes, width: int, height: int, pixel_format: str) -> float:
    """Compute average Rec.601 luma for a raw video frame."""
    fmt = pixel_format.lower()
    if fmt not in _PIXEL_FORMAT_MAP:
        raise ValueError(f"Unsupported pixel format: {pixel_format!r}")
    _, bpp = _PIXEL_FORMAT_MAP[fmt]
    expected = width * height * bpp
    if len(frame_bytes) < expected or width <= 0 or height <= 0:
        return 0.0

    total_pixels = width * height
    stride_px = max(1, total_pixels // 4096)
    step = stride_px * bpp
    limit = expected

    total = 0.0
    count = 0
    if fmt == "gray8":
        for offset in range(0, limit, step):
            total += frame_bytes[offset]
            count += 1
    elif fmt in ("bgra", "bgr24"):
        for offset in range(0, limit, step):
            b = frame_bytes[offset]
            g = frame_bytes[offset + 1]
            r = frame_bytes[offset + 2]
            total += 0.299 * r + 0.587 * g + 0.114 * b
            count += 1
    else:  # rgba, rgb24
        for offset in range(0, limit, step):
            r = frame_bytes[offset]
            g = frame_bytes[offset + 1]
            b = frame_bytes[offset + 2]
            total += 0.299 * r + 0.587 * g + 0.114 * b
            count += 1

    return total / count if count else 0.0


def detect_visual_flash_onsets(
    frames: Sequence[tuple[int, bytes, int, int]],
    *,
    pixel_format: str = "bgra",
    luma_delta_threshold: float = 40.0,
    min_gap_ms: float = 60.0,
) -> list[float]:
    """Detect rising-edge visual luminance flash onsets in milliseconds relative to `frames[0][0]`."""
    if len(frames) < 2:
        return []
    fmt = pixel_format.lower()
    if fmt not in _PIXEL_FORMAT_MAP:
        raise ValueError(f"Unsupported pixel format: {pixel_format!r}")

    t0_us = int(frames[0][0])
    onsets_ms: list[float] = []
    last_onset_ms = -1e12
    prev_luma = _mean_luma(frames[0][1], frames[0][2], frames[0][3], fmt)

    for ts_us, data, width, height in frames[1:]:
        cur_luma = _mean_luma(data, width, height, fmt)
        delta = cur_luma - prev_luma
        if delta >= luma_delta_threshold:
            rel_ms = (int(ts_us) - t0_us) / 1000.0
            if rel_ms - last_onset_ms >= min_gap_ms:
                onsets_ms.append(round(rel_ms, 3))
                last_onset_ms = rel_ms
        prev_luma = cur_luma

    return onsets_ms


def _goertzel_power(mono: Sequence[float], sample_rate_hz: int, freq_hz: float) -> float:
    """Compute Hann-windowed Goertzel tone power normalized by coherent window gain."""
    n = len(mono)
    if n < 2 or sample_rate_hz <= 0:
        return 0.0
    omega = (2.0 * math.pi * freq_hz) / sample_rate_hz
    coeff = 2.0 * math.cos(omega)
    s_prev = 0.0
    s_prev2 = 0.0
    win_sum = 0.0
    denom = float(n - 1)
    for i, sample in enumerate(mono):
        w = 0.5 * (1.0 - math.cos((2.0 * math.pi * i) / denom))
        win_sum += w
        s = sample * w + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s
    power_raw = s_prev2 * s_prev2 + s_prev * s_prev - coeff * s_prev * s_prev2
    if win_sum <= 0.0 or power_raw <= 0.0:
        return 0.0
    # Convert to equivalent RMS^2 amplitude power for a pure sinusoid.
    return (2.0 * power_raw) / (win_sum * win_sum)


def measure_tone_isolation_db(
    samples: Sequence[float],
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    channels: int = DEFAULT_CHANNELS,
    target_hz: float = 440.0,
    interferer_hz: float = 1000.0,
) -> dict[str, float]:
    """Measure Hann-windowed Goertzel tone SNR and interferer attenuation in dB."""
    if sample_rate_hz <= 0:
        raise ValueError("sample_rate_hz must be positive.")
    if channels <= 0:
        raise ValueError("channels must be positive.")

    arr = _to_f32_array(samples)
    num_frames = len(arr) // channels
    if num_frames < 2:
        return {
            "target_hz": float(target_hz),
            "interferer_hz": float(interferer_hz),
            "target_dbfs": _SILENCE_DBFS,
            "interferer_dbfs": _SILENCE_DBFS,
            "snr_db": 0.0,
            "isolation_db": 0.0,
            "interferer_attenuation_db": 0.0,
        }

    if channels == 1:
        mono: list[float] = list(arr[:num_frames])
    else:
        inv_ch = 1.0 / channels
        mono = []
        idx = 0
        for _ in range(num_frames):
            acc = 0.0
            for _ in range(channels):
                acc += arr[idx]
                idx += 1
            mono.append(acc * inv_ch)

    target_power = _goertzel_power(mono, sample_rate_hz, target_hz)
    interferer_power = _goertzel_power(mono, sample_rate_hz, interferer_hz)

    target_db = _amp_to_dbfs(math.sqrt(target_power)) if target_power > 0.0 else _SILENCE_DBFS
    interferer_db = _amp_to_dbfs(math.sqrt(interferer_power)) if interferer_power > 0.0 else _SILENCE_DBFS
    isolation_db = target_db - interferer_db

    return {
        "target_hz": float(target_hz),
        "interferer_hz": float(interferer_hz),
        "target_dbfs": round(target_db, 3),
        "interferer_dbfs": round(interferer_db, 3),
        "snr_db": round(isolation_db, 3),
        "isolation_db": round(isolation_db, 3),
        "interferer_attenuation_db": round(isolation_db, 3),
    }


@dataclasses.dataclass
class _VideoFrame:
    timestamp_us: int
    data: bytes
    width: int
    height: int
    pixel_format: str

    @property
    def nbytes(self) -> int:
        return len(self.data)


@dataclasses.dataclass
class _AudioChunk:
    timestamp_us: int
    pcm_f32: bytes
    sample_rate_hz: int
    channels: int

    @property
    def nbytes(self) -> int:
        return len(self.pcm_f32)


class TemporalAVRingBuffer:
    """Thread-safe in-RAM rolling A/V buffer governed by RAM budget and time window."""

    def __init__(
        self,
        *,
        max_ram_bytes: int = DEFAULT_MAX_RAM_BYTES,
        window_seconds: float = DEFAULT_WINDOW_SECONDS,
    ) -> None:
        if max_ram_bytes <= 0:
            raise ValueError("max_ram_bytes must be positive.")
        if window_seconds <= 0.0:
            raise ValueError("window_seconds must be positive.")
        self.max_ram_bytes = int(max_ram_bytes)
        self.window_seconds = float(window_seconds)
        self._lock = threading.Lock()
        self._video: collections.deque[_VideoFrame] = collections.deque()
        self._audio: collections.deque[_AudioChunk] = collections.deque()
        self._ram_bytes_used = 0
        self._video_frames_pushed = 0
        self._audio_chunks_pushed = 0
        self._evicted_video_frames = 0
        self._evicted_audio_chunks = 0

    def _evict_locked(self) -> None:
        window_us = int(self.window_seconds * 1_000_000.0)
        latest_ts: int | None = None
        if self._video:
            latest_ts = self._video[-1].timestamp_us
        if self._audio:
            a_ts = self._audio[-1].timestamp_us
            latest_ts = a_ts if latest_ts is None else max(latest_ts, a_ts)

        if latest_ts is not None:
            cutoff_us = latest_ts - window_us
            while self._video and self._video[0].timestamp_us < cutoff_us:
                dropped = self._video.popleft()
                self._ram_bytes_used -= dropped.nbytes
                self._evicted_video_frames += 1
            while self._audio and self._audio[0].timestamp_us < cutoff_us:
                dropped_a = self._audio.popleft()
                self._ram_bytes_used -= dropped_a.nbytes
                self._evicted_audio_chunks += 1

        while self._ram_bytes_used > self.max_ram_bytes and (self._video or self._audio):
            if self._video and self._audio:
                if self._video[0].timestamp_us <= self._audio[0].timestamp_us:
                    dropped = self._video.popleft()
                    self._ram_bytes_used -= dropped.nbytes
                    self._evicted_video_frames += 1
                else:
                    dropped_a = self._audio.popleft()
                    self._ram_bytes_used -= dropped_a.nbytes
                    self._evicted_audio_chunks += 1
            elif self._video:
                dropped = self._video.popleft()
                self._ram_bytes_used -= dropped.nbytes
                self._evicted_video_frames += 1
            else:
                dropped_a = self._audio.popleft()
                self._ram_bytes_used -= dropped_a.nbytes
                self._evicted_audio_chunks += 1

        self._ram_bytes_used = max(self._ram_bytes_used, 0)

    def push_video_frame(
        self,
        frame_bytes: bytes,
        width: int,
        height: int,
        timestamp_us: int,
        pixel_format: str = "bgra",
    ) -> None:
        """Append a raw video frame to the in-RAM ring (zero disk I/O)."""
        fmt = pixel_format.lower()
        if fmt not in _PIXEL_FORMAT_MAP:
            raise ValueError(f"Unsupported pixel format: {pixel_format!r}")
        if width <= 0 or height <= 0:
            raise ValueError("Frame width and height must be positive.")
        data = bytes(frame_bytes)
        frame = _VideoFrame(
            timestamp_us=int(timestamp_us),
            data=data,
            width=int(width),
            height=int(height),
            pixel_format=fmt,
        )
        with self._lock:
            self._video.append(frame)
            self._ram_bytes_used += frame.nbytes
            self._video_frames_pushed += 1
            self._evict_locked()

    def push_audio_chunk(
        self,
        pcm_f32: Sequence[float] | bytes | bytearray | memoryview,
        *,
        sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
        channels: int = DEFAULT_CHANNELS,
        timestamp_us: int,
    ) -> None:
        """Append an interleaved float32 PCM audio chunk to the in-RAM ring (zero disk I/O)."""
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive.")
        if channels <= 0:
            raise ValueError("channels must be positive.")
        raw = _to_f32_bytes(pcm_f32)
        chunk = _AudioChunk(
            timestamp_us=int(timestamp_us),
            pcm_f32=raw,
            sample_rate_hz=int(sample_rate_hz),
            channels=int(channels),
        )
        with self._lock:
            self._audio.append(chunk)
            self._ram_bytes_used += chunk.nbytes
            self._audio_chunks_pushed += 1
            self._evict_locked()

    def stats(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of ring buffer utilization."""
        with self._lock:
            v_span_s = 0.0
            if len(self._video) >= 2:
                v_span_s = max(0.0, (self._video[-1].timestamp_us - self._video[0].timestamp_us) / 1_000_000.0)
            a_span_s = 0.0
            if len(self._audio) >= 2:
                a_span_s = max(0.0, (self._audio[-1].timestamp_us - self._audio[0].timestamp_us) / 1_000_000.0)
            return {
                "max_ram_bytes": self.max_ram_bytes,
                "window_seconds": self.window_seconds,
                "ram_bytes_used": self._ram_bytes_used,
                "video_frames": len(self._video),
                "audio_chunks": len(self._audio),
                "video_frame_count": len(self._video),
                "audio_chunk_count": len(self._audio),
                "video_span_s": round(v_span_s, 4),
                "audio_span_s": round(a_span_s, 4),
                "video_frames_pushed": self._video_frames_pushed,
                "audio_chunks_pushed": self._audio_chunks_pushed,
                "evicted_video_frames": self._evicted_video_frames,
                "evicted_audio_chunks": self._evicted_audio_chunks,
            }

    def _snapshot_trailing(
        self,
        seconds: float,
    ) -> tuple[list[_VideoFrame], list[_AudioChunk], int]:
        span_us = int(seconds * 1_000_000.0)
        with self._lock:
            ram_used = self._ram_bytes_used
            latest_ts: int | None = None
            if self._video:
                latest_ts = self._video[-1].timestamp_us
            if self._audio:
                a_ts = self._audio[-1].timestamp_us
                latest_ts = a_ts if latest_ts is None else max(latest_ts, a_ts)
            if latest_ts is None:
                return [], [], ram_used
            cutoff_us = latest_ts - span_us
            videos = [f for f in self._video if f.timestamp_us >= cutoff_us]
            audios = [c for c in self._audio if c.timestamp_us >= cutoff_us]
            return videos, audios, ram_used

    def capture_clip(
        self,
        seconds: float = 10.0,
        *,
        pid: int | None = None,
        include_audio: bool = True,
        output_dir: str | Path | None = None,
        filename: str | None = None,
        repo_root: str | Path | None = None,
        daemon_client: Any = None,
        auto_prune: bool = True,
    ) -> TemporalClipReceipt:
        """Capture the trailing `seconds` of A/V into a contained `.mp4` clip and receipt."""
        if seconds <= 0.0:
            raise ValueError("seconds must be positive.")

        resolved_repo_root = (
            Path(repo_root).resolve(strict=False) if repo_root is not None else Path.cwd().resolve(strict=False)
        )
        raw_dir: str | Path = output_dir if output_dir is not None else (resolved_repo_root / ".ops" / "captures")
        validated_dir = validate_ops_captures_dir(raw_dir, repo_root=resolved_repo_root)

        if filename is None:
            clip_name = f"temporal_clip_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}.mp4"
        else:
            clip_name = _reject_raw_path_hazards(filename)
            if "/" in clip_name or "\\" in clip_name:
                raise TemporalRingContainmentError(f"filename must be a bare file name: {clip_name!r}")
            if not clip_name.lower().endswith(".mp4"):
                clip_name = f"{clip_name}.mp4"

        clip_path = validate_ops_capture_file(validated_dir / clip_name, repo_root=resolved_repo_root)
        clip_path.parent.mkdir(parents=True, exist_ok=True)

        if daemon_client is not None:
            receipt = self._capture_via_daemon(
                daemon_client=daemon_client,
                clip_path=clip_path,
                seconds=seconds,
                pid=pid,
                include_audio=include_audio,
            )
            if auto_prune:
                _maybe_prune_temporal_clips(validated_dir, resolved_repo_root)
            return receipt

        videos, audios, ram_used = self._snapshot_trailing(seconds)
        if not videos:
            raise ValueError("No video frames available in temporal ring buffer.")

        first_frame = videos[0]
        width = first_frame.width
        height = first_frame.height
        pix_fmt = first_frame.pixel_format
        ff_pix_fmt, _ = _PIXEL_FORMAT_MAP[pix_fmt]

        aligned_videos = [
            f for f in videos if f.width == width and f.height == height and f.pixel_format == pix_fmt
        ]
        if len(aligned_videos) >= 2:
            span_s = max(1e-3, (aligned_videos[-1].timestamp_us - aligned_videos[0].timestamp_us) / 1_000_000.0)
            fps = (len(aligned_videos) - 1) / span_s
            duration_s = span_s + (1.0 / fps if fps > 0.0 else 0.0)
        else:
            fps = 30.0
            duration_s = 1.0 / fps

        motion_onsets = detect_visual_flash_onsets(
            [(f.timestamp_us, f.data, f.width, f.height) for f in aligned_videos],
            pixel_format=pix_fmt,
        )

        audio_bytes = b""
        sample_rate_hz = DEFAULT_SAMPLE_RATE_HZ
        channels = DEFAULT_CHANNELS
        audio_metrics: dict[str, Any] = {
            "t_onset_ms": [],
            "rms_dbfs": _SILENCE_DBFS,
            "peak_dbfs": _SILENCE_DBFS,
            "lufs_approx": _SILENCE_DBFS,
            "clipping_detected": False,
        }
        has_audio = bool(include_audio and audios)
        if has_audio:
            sample_rate_hz = audios[0].sample_rate_hz
            channels = audios[0].channels
            compatible = [c for c in audios if c.sample_rate_hz == sample_rate_hz and c.channels == channels]
            audio_bytes = b"".join(c.pcm_f32 for c in compatible)
            if audio_bytes:
                audio_metrics = detect_audio_onsets(
                    audio_bytes,
                    sample_rate_hz=sample_rate_hz,
                    channels=channels,
                )
            else:
                has_audio = False

        tmp_tag = uuid.uuid4().hex[:10]
        raw_video_path = validate_ops_capture_file(
            clip_path.parent / f".tmp_{tmp_tag}.video.raw",
            repo_root=resolved_repo_root,
        )
        raw_audio_path = (
            validate_ops_capture_file(
                clip_path.parent / f".tmp_{tmp_tag}.audio.f32le",
                repo_root=resolved_repo_root,
            )
            if has_audio
            else None
        )

        try:
            with raw_video_path.open("wb") as vf:
                for f in aligned_videos:
                    vf.write(f.data)
            if raw_audio_path is not None:
                raw_audio_path.write_bytes(audio_bytes)

            ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
            cmd = [
                ffmpeg_bin,
                "-y",
                "-f",
                "rawvideo",
                "-pix_fmt",
                ff_pix_fmt,
                "-s",
                f"{width}x{height}",
                "-r",
                f"{fps:.6f}",
                "-i",
                str(raw_video_path),
            ]
            if raw_audio_path is not None:
                cmd.extend(
                    [
                        "-f",
                        "f32le",
                        "-ar",
                        str(sample_rate_hz),
                        "-ac",
                        str(channels),
                        "-i",
                        str(raw_audio_path),
                    ]
                )
            cmd.extend(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-pix_fmt",
                    "yuv420p",
                ]
            )
            if raw_audio_path is not None:
                cmd.extend(["-c:a", "aac", "-b:a", "192k"])
            cmd.extend(["-movflags", "+faststart", str(clip_path)])

            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                stderr = (proc.stderr or "").strip()
                raise RuntimeError(f"ffmpeg failed with exit code {proc.returncode}: {stderr}")
        finally:
            for tmp in (raw_video_path, raw_audio_path):
                if tmp is not None:
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

        clip_bytes = clip_path.read_bytes()
        clip_sha256 = hashlib.sha256(clip_bytes).hexdigest()
        size_bytes = len(clip_bytes)

        created_dt = _dt.datetime.now(_dt.timezone.utc)
        expires_dt = created_dt + _dt.timedelta(hours=DEFAULT_CLIP_TTL_HOURS)
        meta_path = validate_ops_capture_file(
            Path(f"{clip_path}.meta.json"),
            repo_root=resolved_repo_root,
        )
        meta_payload = {
            "created_utc": created_dt.isoformat(),
            "expires_utc": expires_dt.isoformat(),
            "sha256": clip_sha256,
            "size_bytes": size_bytes,
            "duration_s": round(duration_s, 4),
            "t_onset_ms": audio_metrics["t_onset_ms"],
            "t_motion_onset_ms": motion_onsets,
        }
        meta_path.write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")

        if auto_prune:
            _maybe_prune_temporal_clips(validated_dir, resolved_repo_root)

        return TemporalClipReceipt(
            clip_path=str(clip_path),
            clip_sha256=clip_sha256,
            size_bytes=size_bytes,
            duration_s=round(duration_s, 4),
            fps=round(fps, 3),
            sample_rate_hz=sample_rate_hz,
            channels=channels,
            include_audio=has_audio,
            pid=pid,
            t_onset_ms=[float(v) for v in audio_metrics["t_onset_ms"]],
            t_motion_onset_ms=[float(v) for v in motion_onsets],
            rms_dbfs=float(audio_metrics["rms_dbfs"]),
            peak_dbfs=float(audio_metrics["peak_dbfs"]),
            lufs_approx=float(audio_metrics["lufs_approx"]),
            clipping_detected=bool(audio_metrics["clipping_detected"]),
            codec_video="h264",
            codec_audio="aac" if has_audio else None,
            ram_bytes_used=ram_used,
            source="local_ram_ring",
        )

    def _capture_via_daemon(
        self,
        *,
        daemon_client: Any,
        clip_path: Path,
        seconds: float,
        pid: int | None,
        include_audio: bool,
    ) -> TemporalClipReceipt:
        payload = {
            "seconds": float(seconds),
            "pid": pid,
            "include_audio": bool(include_audio),
            "output_path": str(clip_path),
        }
        if callable(getattr(daemon_client, "capture_clip", None)):
            raw = daemon_client.capture_clip(**payload)
        elif callable(getattr(daemon_client, "request", None)):
            raw = daemon_client.request("capture_clip", payload)
        else:
            raise TypeError("daemon_client must expose capture_clip(...) or request('capture_clip', ...).")

        if isinstance(raw, TemporalClipReceipt):
            return raw
        if not isinstance(raw, dict):
            raise TypeError(f"Unexpected daemon capture_clip response type: {type(raw).__name__}")

        out_path = Path(str(raw.get("clip_path", clip_path)))
        size_bytes = int(raw.get("size_bytes", out_path.stat().st_size if out_path.exists() else 0))
        sha256_val = str(raw.get("clip_sha256", ""))
        if not sha256_val and out_path.exists():
            sha256_val = hashlib.sha256(out_path.read_bytes()).hexdigest()

        return TemporalClipReceipt(
            clip_path=str(out_path),
            clip_sha256=sha256_val,
            size_bytes=size_bytes,
            duration_s=float(raw.get("duration_s", seconds)),
            fps=float(raw.get("fps", 0.0)),
            sample_rate_hz=int(raw.get("sample_rate_hz", DEFAULT_SAMPLE_RATE_HZ)),
            channels=int(raw.get("channels", DEFAULT_CHANNELS)),
            include_audio=bool(raw.get("include_audio", include_audio)),
            pid=raw.get("pid", pid),
            t_onset_ms=[float(v) for v in raw.get("t_onset_ms", [])],
            t_motion_onset_ms=[float(v) for v in raw.get("t_motion_onset_ms", [])],
            rms_dbfs=float(raw.get("rms_dbfs", _SILENCE_DBFS)),
            peak_dbfs=float(raw.get("peak_dbfs", _SILENCE_DBFS)),
            lufs_approx=float(raw.get("lufs_approx", _SILENCE_DBFS)),
            clipping_detected=bool(raw.get("clipping_detected", False)),
            codec_video=str(raw.get("codec_video", "h264")),
            codec_audio=(str(raw["codec_audio"]) if raw.get("codec_audio") is not None else None),
            ram_bytes_used=int(raw.get("ram_bytes_used", 0)),
            source="daemon_rpc",
        )


def _maybe_prune_temporal_clips(captures_dir: Path, repo_root: Path) -> None:
    from fractalpus.ghost_hands.visual_cells.capture_ring_buffer import (
        enforce_temporal_clip_ring_buffer,
    )

    enforce_temporal_clip_ring_buffer(captures_dir, repo_root=repo_root)


def get_default_temporal_ring() -> TemporalAVRingBuffer:
    """Return the process-wide default `TemporalAVRingBuffer` instance."""
    global _DEFAULT_RING
    with _DEFAULT_RING_LOCK:
        if _DEFAULT_RING is None:
            _DEFAULT_RING = TemporalAVRingBuffer()
        return _DEFAULT_RING


def capture_clip(
    seconds: float = 10.0,
    *,
    pid: int | None = None,
    include_audio: bool = True,
    output_dir: str | Path | None = None,
    filename: str | None = None,
    repo_root: str | Path | None = None,
    daemon_client: Any = None,
    auto_prune: bool = True,
) -> TemporalClipReceipt:
    """Convenience wrapper calling `capture_clip` on the default temporal ring buffer."""
    return get_default_temporal_ring().capture_clip(
        seconds=seconds,
        pid=pid,
        include_audio=include_audio,
        output_dir=output_dir,
        filename=filename,
        repo_root=repo_root,
        daemon_client=daemon_client,
        auto_prune=auto_prune,
    )


def order_temporal_events(
    events: Sequence[dict[str, Any]],
    *,
    cutoff_us: int | None = None,
    repo_root: Path | None = None,
    binary_path: str | Path | None = None,
    force_fallback: bool = False,
) -> dict[str, Any]:
    """Deterministically order temporal events by ``(timestamp_us, seq, seat_id, event_id)``.

    Routes to the compiled ``seat_fabric_s0`` Pure-Blood S0 binary (invoked with
    ``windows_silent_subprocess_kwargs()`` / ``CREATE_NO_WINDOW``) when available
    and ``force_fallback`` is False, otherwise falls back cleanly to pure Python.
    """
    normalized: list[dict[str, Any]] = [
        {
            "event_id": str(ev.get("event_id", "")),
            "timestamp_us": int(ev.get("timestamp_us", 0)),
            "seq": int(ev.get("seq", 0)),
            "seat_id": str(ev.get("seat_id", "")),
            "kind": str(ev.get("kind", "")),
            "payload_hash": str(ev.get("payload_hash", "")),
        }
        for ev in events
    ]
    cutoff = int(cutoff_us) if cutoff_us is not None else None

    if not force_fallback:
        from fractalpus.ghost_hands.seat_lease_bridge import (
            discover_seat_fabric_s0_binary,
        )

        if binary_path is not None:
            candidate = Path(binary_path)
            binary: Path | None = candidate if candidate.is_file() else None
        else:
            binary = discover_seat_fabric_s0_binary(repo_root)

        if binary is not None:
            payload: dict[str, Any] = {
                "op": "order_events",
                "events": normalized,
                "cutoff_us": cutoff,
            }
            try:
                proc = subprocess.run(
                    [str(binary)],
                    input=json.dumps(payload, separators=(",", ":")) + "\n",
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    first_line = proc.stdout.strip().splitlines()[0]
                    parsed = json.loads(first_line)
                    if isinstance(parsed, dict) and parsed.get("ok"):
                        ordered_native = parsed.get("ordered_events", parsed.get("events", []))
                        result = dict(parsed)
                        result["backend"] = "blood_s0"
                        result["ordered_events"] = ordered_native
                        result["events"] = ordered_native
                        result["event_count"] = len(ordered_native)
                        return result
            except (OSError, ValueError):
                pass

    filtered = [
        ev for ev in normalized if cutoff is None or int(ev.get("timestamp_us", 0)) >= cutoff
    ]
    pruned_count = len(normalized) - len(filtered)
    ordered = sorted(
        filtered,
        key=lambda ev: (
            int(ev.get("timestamp_us", 0)),
            int(ev.get("seq", 0)),
            str(ev.get("seat_id", "")),
            str(ev.get("event_id", "")),
        ),
    )
    return {
        "ok": True,
        "status": "OK",
        "backend": "python_fallback",
        "ordered_events": ordered,
        "events": ordered,
        "event_count": len(ordered),
        "pruned_count": pruned_count,
    }


__all__ = [
    "DEFAULT_CLIP_TTL_HOURS",
    "DEFAULT_MAX_RAM_BYTES",
    "DEFAULT_WINDOW_SECONDS",
    "TemporalAVRingBuffer",
    "TemporalClipReceipt",
    "TemporalRingContainmentError",
    "capture_clip",
    "detect_audio_onsets",
    "detect_visual_flash_onsets",
    "get_default_temporal_ring",
    "measure_tone_isolation_db",
    "order_temporal_events",
    "validate_ops_capture_file",
    "validate_ops_captures_dir",
]
