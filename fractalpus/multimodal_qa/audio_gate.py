"""Deterministic multimodal QA gate for audio assets (WAV / MP3).

Pure Python 3.10+ stdlib analyzer (``wave`` + ``struct`` + ``math``) with optional
``ffprobe``/``ffmpeg`` enrichment (required for MP3) and optional native Blood
duration verification via ``fractalpus-native podcast verify``.

Privacy-by-default: enforces ``assert_privacy_safe_path`` before reading any
file and scrubs local home/username prefixes from ``asset_ref``, ``issues``, and
``summary``.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import struct
import subprocess
import time
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.humanizer.bridge import discover_native_binary
from fractalpus.multimodal_qa.audio_parity_verifier import verify_audio_parity
from fractalpus.multimodal_qa.types import (
    AudioQAResult,
    QADecision,
    QAStatus,
    assert_privacy_safe_path,
    scrub_local_path,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SILENCE_FLOOR_DBFS = -120.0
_CLIP_THRESHOLD_NORMALIZED = 0.999
_CLIP_THRESHOLD_DBFS = 20.0 * math.log10(_CLIP_THRESHOLD_NORMALIZED)  # ~ -0.00869 dBFS
_WINDOW_DURATION_S = 0.050
_MIN_REPORTED_SILENCE_S = 0.25
_READ_CHUNK_FRAMES = 4096
_FFMPEG_TIMEOUT_S = 30.0
_NATIVE_TIMEOUT_S = 15.0
_SUPPORTED_FORMATS = frozenset({"wav", "mp3"})

_EBUR128_SUMMARY_RE = re.compile(
    r"Summary:\s.*?I:\s*([-+]?\d+(?:\.\d+)?|[-+]?inf|nan)\s*LUFS",
    re.DOTALL | re.IGNORECASE,
)
_EBUR128_I_RE = re.compile(
    r"^\s*I:\s*([-+]?\d+(?:\.\d+)?|[-+]?inf|nan)\s*LUFS\s*$",
    re.MULTILINE | re.IGNORECASE,
)
_SILENCE_START_RE = re.compile(r"silence_start:\s*([-+]?\d+(?:\.\d+)?)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([-+]?\d+(?:\.\d+)?)")
_ASTATS_PEAK_DB_RE = re.compile(
    r"Peak level dB:\s*([-+]?\d+(?:\.\d+)?|[-+]?inf|nan)",
    re.IGNORECASE,
)
_ASTATS_NUM_SAMPLES_RE = re.compile(r"Number of samples:\s*(\d+)", re.IGNORECASE)
_ASTATS_PEAK_COUNT_RE = re.compile(r"(?<!Abs )Peak count:\s*(\d+)", re.IGNORECASE)
_ASTATS_CLIPPED_RE = re.compile(r"Clipped samples:\s*(\d+)", re.IGNORECASE)
_ASTATS_OVERALL_RE = re.compile(r"\[Parsed_astats[^\]]*\]\s*Overall\s*(.*)", re.DOTALL | re.IGNORECASE)


def _is_finite_number(value: Any) -> bool:
    """Return True iff ``value`` is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _safe_float(
    value: Any,
    default: float = 0.0,
    *,
    precision: int = 4,
    floor: float | None = None,
    ceiling: float | None = None,
) -> float:
    """Convert ``value`` to a strictly JSON-finite rounded float."""
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = default
    if not math.isfinite(num):
        if isinstance(value, str) and value.strip().lower() == "-inf" or math.isinf(num) and num < 0:
            num = floor if floor is not None else _SILENCE_FLOOR_DBFS
        else:
            num = default
    if floor is not None and num < floor:
        num = floor
    if ceiling is not None and num > ceiling:
        num = ceiling
    return round(num, precision)


def _parse_maybe_inf_float(raw: str, *, neg_inf_value: float = _SILENCE_FLOOR_DBFS) -> float | None:
    token = raw.strip().lower()
    if token == "-inf":
        return neg_inf_value
    if token in {"inf", "+inf", "nan"}:
        return None
    try:
        num = float(token)
    except ValueError:
        return None
    return num if math.isfinite(num) else None


def _linear_to_dbfs(amplitude: float) -> float:
    if not math.isfinite(amplitude) or amplitude <= 0.0:
        return _SILENCE_FLOOR_DBFS
    db = 20.0 * math.log10(amplitude)
    return _safe_float(db, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0)


def _mean_square_to_lufs(mean_square: float) -> float:
    if not math.isfinite(mean_square) or mean_square <= 0.0:
        return _SILENCE_FLOOR_DBFS
    lufs = -0.691 + 10.0 * math.log10(mean_square)
    return _safe_float(lufs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0)


def _detect_audio_format(path: Path) -> str:
    ext = path.suffix.lower().lstrip(".")
    if ext in {"wav", "wave"}:
        return "wav"
    if ext == "mp3":
        return "mp3"
    # Sniff header bytes for extensionless or renamed files.
    try:
        with path.open("rb") as fh:
            header = fh.read(12)
    except OSError:
        return ext or "unknown"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE":
        return "wav"
    if len(header) >= 3 and header[:3] == b"ID3":
        return "mp3"
    if len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0:
        return "mp3"
    return ext or "unknown"


def _hold_result(
    *,
    asset_ref: str,
    audio_format: str,
    issue: str,
    summary: str,
    t0: float,
    backend: str = "unavailable",
    checks: dict[str, Any] | None = None,
    duration_s: float = 0.0,
    sample_rate: int | None = None,
    channels: int | None = None,
) -> AudioQAResult:
    latency_ms = _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0)
    return AudioQAResult(
        status="HOLD",
        decision="hold",
        format=audio_format or "unknown",
        duration_s=_safe_float(duration_s, default=0.0, floor=0.0),
        peak_dbfs=_SILENCE_FLOOR_DBFS,
        clipped_sample_ratio=0.0,
        silence_gaps=(),
        integrated_lufs=_SILENCE_FLOOR_DBFS,
        backend=backend,
        blood_verified=False,
        issues=(scrub_local_path(issue),),
        summary=scrub_local_path(summary),
        latency_ms=latency_ms,
        sample_rate=sample_rate,
        channels=channels,
        checks=checks or {"load": {"ok": False, "reason": scrub_local_path(issue)}},
        asset_ref=asset_ref,
    )


def _decode_pcm_normalized(raw: bytes, sampwidth: int) -> list[float]:
    """Decode little-endian PCM bytes (8u, 16s, 24s, 32s) into normalized floats in [-1.0, 1.0]."""
    if sampwidth == 1:
        inv = 1.0 / 128.0
        return [(b - 128.0) * inv for b in raw]
    if sampwidth == 2:
        count = len(raw) // 2
        if count == 0:
            return []
        inv = 1.0 / 32768.0
        return [s * inv for s in struct.unpack(f"<{count}h", raw[: count * 2])]
    if sampwidth == 3:
        count = len(raw) // 3
        if count == 0:
            return []
        inv = 1.0 / 8388608.0
        out = [0.0] * count
        for idx in range(count):
            offset = idx * 3
            val = raw[offset] | (raw[offset + 1] << 8) | (raw[offset + 2] << 16)
            if val & 0x800000:
                val -= 0x1000000
            out[idx] = val * inv
        return out
    if sampwidth == 4:
        count = len(raw) // 4
        if count == 0:
            return []
        inv = 1.0 / 2147483648.0
        return [s * inv for s in struct.unpack(f"<{count}i", raw[: count * 4])]
    raise ValueError(f"unsupported_pcm_sample_width:{sampwidth}")


def _classify_gap_position(
    start_s: float,
    end_s: float,
    duration_s: float,
    *,
    is_leading: bool | None = None,
    is_trailing: bool | None = None,
) -> str:
    if is_leading is True or (is_leading is None and start_s <= 0.05):
        return "leading"
    if is_trailing is True or (is_trailing is None and duration_s > 0.0 and end_s >= duration_s - 0.05):
        return "trailing"
    return "internal"


def _bs1770_channel_weights(channels: int) -> tuple[float, ...]:
    """Return ITU-R BS.1770-4 channel gain weights ``G_c`` in standard WAV order."""
    if channels <= 0:
        return ()
    if channels == 1:
        return (1.0,)
    if channels == 2:
        return (1.0, 1.0)
    if channels == 3:
        return (1.0, 1.0, 1.0)
    if channels == 4:
        # Quad: L, R, Ls, Rs
        return (1.0, 1.0, 1.41, 1.41)
    if channels == 5:
        # 5.0: L, R, C, Ls, Rs
        return (1.0, 1.0, 1.0, 1.41, 1.41)
    if channels == 6:
        # 5.1: L, R, C, LFE, Ls, Rs
        return (1.0, 1.0, 1.0, 0.0, 1.41, 1.41)
    if channels == 7:
        # 6.1: L, R, C, LFE, Bc, Sl, Sr
        return (1.0, 1.0, 1.0, 0.0, 1.41, 1.41, 1.41)
    # 7.1 (L, R, C, LFE, Bl, Br, Sl, Sr) and >8ch fallback
    return (1.0, 1.0, 1.0, 0.0, 1.41, 1.41, 1.41, 1.41) + (1.0,) * (channels - 8)


def _analyze_wav_stdlib(
    path: Path,
    *,
    silence_threshold_dbfs: float,
) -> dict[str, Any]:
    """Analyze an uncompressed PCM WAV file using pure Python stdlib."""
    with wave.open(str(path), "rb") as wf:
        channels = int(wf.getnchannels())
        sampwidth = int(wf.getsampwidth())
        sample_rate = int(wf.getframerate())
        comptype = wf.getcomptype()

        if comptype != "NONE":
            raise ValueError(f"unsupported_wav_compression:{comptype}")
        if channels <= 0 or sample_rate <= 0:
            raise ValueError("invalid_wav_geometry")
        if sampwidth not in {1, 2, 3, 4}:
            raise ValueError(f"unsupported_pcm_sample_width:{sampwidth}")

        window_frames = max(1, round(sample_rate * _WINDOW_DURATION_S))
        frame_bytes = channels * sampwidth
        channel_weights = _bs1770_channel_weights(channels)

        peak_abs = 0.0
        clipped_samples = 0
        total_samples = 0
        total_frames = 0

        channel_sum_sq = [0.0] * channels
        window_frame_count = 0
        window_frame_start = 0
        window_energies: list[float] = []
        window_spans: list[tuple[int, int, bool]] = []  # (start_frame, end_frame, is_silent)

        def _flush_window(end_frame: int) -> None:
            nonlocal window_frame_count, window_frame_start
            if window_frame_count <= 0:
                return
            inv_frames = 1.0 / float(window_frame_count)
            channel_mean_sq = [sq * inv_frames for sq in channel_sum_sq]
            # ITU-R BS.1770-4 sums weighted per-channel mean-square energies (not averaged across channels).
            weighted_energy = sum(w * z for w, z in zip(channel_weights, channel_mean_sq))
            # Mean across channels for dBFS silence detection so channel count does not skew the threshold.
            mean_channel_sq = sum(channel_mean_sq) / float(channels)
            win_rms = math.sqrt(mean_channel_sq) if mean_channel_sq > 0.0 else 0.0
            win_dbfs = _linear_to_dbfs(win_rms)
            is_silent = win_dbfs < silence_threshold_dbfs
            window_energies.append(weighted_energy)
            window_spans.append((window_frame_start, end_frame, is_silent))
            for ch_idx in range(channels):
                channel_sum_sq[ch_idx] = 0.0
            window_frame_count = 0
            window_frame_start = end_frame

        while True:
            chunk = wf.readframes(_READ_CHUNK_FRAMES)
            if not chunk:
                break
            frames_in_chunk = len(chunk) // frame_bytes
            if frames_in_chunk <= 0:
                break
            usable = chunk[: frames_in_chunk * frame_bytes]
            samples = _decode_pcm_normalized(usable, sampwidth)

            idx = 0
            for f_idx in range(frames_in_chunk):
                frame_num = total_frames + f_idx
                for ch_idx in range(channels):
                    s = samples[idx]
                    abs_s = -s if s < 0.0 else s
                    peak_abs = max(peak_abs, abs_s)
                    if sampwidth == 1:
                        raw_b = usable[idx]
                        if raw_b == 0 or raw_b == 255:
                            clipped_samples += 1
                    elif abs_s >= _CLIP_THRESHOLD_NORMALIZED:
                        clipped_samples += 1
                    idx += 1
                    channel_sum_sq[ch_idx] += s * s
                window_frame_count += 1
                total_samples += channels
                if (frame_num + 1 - window_frame_start) >= window_frames:
                    _flush_window(frame_num + 1)

            total_frames += frames_in_chunk

        _flush_window(total_frames)

    duration_s = float(total_frames) / float(sample_rate) if sample_rate > 0 else 0.0
    peak_dbfs = _linear_to_dbfs(peak_abs)
    clipped_ratio = (float(clipped_samples) / float(total_samples)) if total_samples > 0 else 0.0

    # Collapse contiguous silent windows into gaps.
    raw_gaps: list[tuple[int, int]] = []
    cur_start: int | None = None
    cur_end = 0
    non_silent_windows = 0
    for s_frame, e_frame, is_silent in window_spans:
        if is_silent:
            if cur_start is None:
                cur_start = s_frame
            cur_end = e_frame
        else:
            non_silent_windows += 1
            if cur_start is not None:
                raw_gaps.append((cur_start, cur_end))
                cur_start = None
    if cur_start is not None:
        raw_gaps.append((cur_start, cur_end))

    all_silent = total_frames > 0 and (peak_abs <= 0.0 or non_silent_windows == 0)

    silence_gaps: list[dict[str, Any]] = []
    for g_start_f, g_end_f in raw_gaps:
        g_start_s = float(g_start_f) / float(sample_rate)
        g_end_s = float(g_end_f) / float(sample_rate)
        g_dur_s = max(0.0, g_end_s - g_start_s)
        if not all_silent and g_dur_s < _MIN_REPORTED_SILENCE_S:
            continue
        position = _classify_gap_position(
            g_start_s,
            g_end_s,
            duration_s,
            is_leading=(g_start_f == 0),
            is_trailing=(g_end_f >= total_frames and g_start_f > 0),
        )
        silence_gaps.append(
            {
                "start_s": _safe_float(g_start_s, floor=0.0),
                "end_s": _safe_float(g_end_s, floor=0.0),
                "duration_s": _safe_float(g_dur_s, floor=0.0),
                "position": position,
            }
        )

    # BS.1770-4 two-stage gated loudness over weighted per-channel mean-square energy sums.
    integrated_lufs = _compute_gated_lufs(window_energies)

    total_windows = len(window_spans)
    active_window_ratio = (float(non_silent_windows) / float(total_windows)) if total_windows > 0 else 0.0
    if window_energies and channels > 0:
        avg_weighted_energy = sum(window_energies) / float(len(window_energies))
        norm_weight_sum = sum(channel_weights) if channel_weights else float(channels)
        mean_sq = avg_weighted_energy / norm_weight_sum if norm_weight_sum > 0.0 else 0.0
        rms_dbfs = _linear_to_dbfs(math.sqrt(mean_sq) if mean_sq > 0.0 else 0.0)
    else:
        rms_dbfs = _SILENCE_FLOOR_DBFS

    return {
        "format": "wav",
        "duration_s": _safe_float(duration_s, floor=0.0),
        "sample_rate": sample_rate,
        "channels": channels,
        "peak_dbfs": _safe_float(peak_dbfs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
        "rms_dbfs": _safe_float(rms_dbfs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
        "active_window_ratio": _safe_float(active_window_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0),
        "clipped_sample_ratio": _safe_float(clipped_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0),
        "silence_gaps": tuple(silence_gaps),
        "integrated_lufs": _safe_float(
            integrated_lufs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0
        ),
        "all_silent": all_silent,
        "backend": "stdlib_wave",
    }


def _compute_gated_lufs(window_energies: list[float]) -> float:
    if not window_energies:
        return _SILENCE_FLOOR_DBFS
    # Stage 1: absolute gate at -70 LUFS.
    abs_gated = [e for e in window_energies if e > 0.0 and _mean_square_to_lufs(e) >= -70.0]
    if not abs_gated:
        return _SILENCE_FLOOR_DBFS
    ungated_mean = sum(abs_gated) / float(len(abs_gated))
    rel_threshold_lufs = _mean_square_to_lufs(ungated_mean) - 10.0
    # Stage 2: relative gate at ungated - 10 LU.
    rel_gated = [e for e in abs_gated if _mean_square_to_lufs(e) >= rel_threshold_lufs]
    final_blocks = rel_gated if rel_gated else abs_gated
    final_mean = sum(final_blocks) / float(len(final_blocks))
    return _mean_square_to_lufs(final_mean)


def _run_ffprobe(path: Path, ffprobe_bin: str) -> dict[str, Any] | None:
    resolved_input = str(path.resolve(strict=False))
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name,sample_rate,channels,duration:format=format_name,duration",
        "-of",
        "json",
        resolved_input,
    ]
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_FFMPEG_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, Mapping):
        return None
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    stream = streams[0] if isinstance(streams, list) and streams and isinstance(streams[0], Mapping) else {}
    if not stream and not fmt:
        return None

    duration_raw = fmt.get("duration") if isinstance(fmt, Mapping) else None
    if duration_raw in (None, "", "N/A"):
        duration_raw = stream.get("duration")
    try:
        duration_s = float(duration_raw) if duration_raw not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        duration_s = None
    if duration_s is not None and not math.isfinite(duration_s):
        duration_s = None

    sample_rate_raw = stream.get("sample_rate")
    channels_raw = stream.get("channels")
    try:
        sample_rate = int(sample_rate_raw) if sample_rate_raw not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        sample_rate = None
    try:
        channels = int(channels_raw) if channels_raw not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        channels = None

    return {
        "duration_s": _safe_float(duration_s, default=0.0, floor=0.0) if duration_s is not None else None,
        "sample_rate": sample_rate,
        "channels": channels,
        "codec_name": str(stream.get("codec_name") or ""),
        "format_name": str((fmt.get("format_name") if isinstance(fmt, Mapping) else "") or ""),
    }


def _parse_ffmpeg_silences(stderr: str, duration_s: float) -> tuple[dict[str, Any], ...]:
    events: list[tuple[float, float]] = []
    open_start: float | None = None
    for line in stderr.splitlines():
        if "silence_start:" in line:
            m_start = _SILENCE_START_RE.search(line)
            if m_start:
                val = _parse_maybe_inf_float(m_start.group(1), neg_inf_value=0.0)
                if val is not None:
                    open_start = max(0.0, val)
        elif "silence_end:" in line:
            m_end = _SILENCE_END_RE.search(line)
            if m_end:
                end_val = _parse_maybe_inf_float(m_end.group(1), neg_inf_value=0.0)
                if end_val is not None:
                    start_val = open_start if open_start is not None else 0.0
                    clamped_end = min(duration_s, end_val) if duration_s > 0.0 else end_val
                    if clamped_end >= start_val:
                        events.append((start_val, clamped_end))
                    open_start = None
    if open_start is not None and duration_s > open_start:
        events.append((open_start, duration_s))

    gaps: list[dict[str, Any]] = []
    for start_s, end_s in events:
        dur_s = max(0.0, end_s - start_s)
        pos = _classify_gap_position(start_s, end_s, duration_s)
        gaps.append(
            {
                "start_s": _safe_float(start_s, floor=0.0),
                "end_s": _safe_float(end_s, floor=0.0),
                "duration_s": _safe_float(dur_s, floor=0.0),
                "position": pos,
            }
        )
    return tuple(gaps)


def _analyze_with_ffmpeg(
    path: Path,
    *,
    audio_format: str,
    silence_threshold_dbfs: float,
) -> dict[str, Any] | None:
    """Analyze WAV or MP3 using ``ffprobe`` + ``ffmpeg`` (ebur128, silencedetect, astats)."""
    ffprobe_bin = shutil.which("ffprobe")
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffprobe_bin or not ffmpeg_bin:
        return None

    probe = _run_ffprobe(path, ffprobe_bin)
    if probe is None or probe.get("duration_s") is None:
        return None

    duration_s = float(probe["duration_s"])
    filter_chain = (
        f"ebur128=framelog=quiet,"
        f"silencedetect=noise={silence_threshold_dbfs:.2f}dB:d={_MIN_REPORTED_SILENCE_S:.2f},"
        f"astats=metadata=0:reset=0"
    )
    resolved_input = str(path.resolve(strict=False))
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "info",
        "-i",
        resolved_input,
        "-af",
        filter_chain,
        "-f",
        "null",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_FFMPEG_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None

    stderr = proc.stderr or ""

    # Parse integrated LUFS from ebur128 summary.
    integrated_lufs: float | None = None
    summary_matches = _EBUR128_SUMMARY_RE.findall(stderr)
    if summary_matches:
        integrated_lufs = _parse_maybe_inf_float(summary_matches[-1])
    else:
        i_matches = _EBUR128_I_RE.findall(stderr)
        if i_matches:
            integrated_lufs = _parse_maybe_inf_float(i_matches[-1])

    # Parse silence gaps from silencedetect.
    silence_gaps = _parse_ffmpeg_silences(stderr, duration_s)

    # Parse peak dBFS and clipping ratio from astats overall block.
    overall_match = _ASTATS_OVERALL_RE.search(stderr)
    astats_section = overall_match.group(1) if overall_match else stderr
    peak_dbfs: float | None = None
    peak_matches = _ASTATS_PEAK_DB_RE.findall(astats_section)
    if peak_matches:
        parsed_peaks = [
            p for p in (_parse_maybe_inf_float(m) for m in peak_matches) if p is not None
        ]
        if parsed_peaks:
            peak_dbfs = max(parsed_peaks)

    num_samples_m = _ASTATS_NUM_SAMPLES_RE.findall(astats_section)
    num_samples = int(num_samples_m[-1]) if num_samples_m else 0

    clipped_m = _ASTATS_CLIPPED_RE.findall(astats_section)
    peak_count_m = _ASTATS_PEAK_COUNT_RE.findall(astats_section)
    clipped_ratio: float | None = None
    if num_samples > 0 and clipped_m:
        clipped_ratio = float(int(clipped_m[-1])) / float(num_samples)
    elif (
        num_samples > 0
        and peak_count_m
        and peak_dbfs is not None
        and peak_dbfs >= _CLIP_THRESHOLD_DBFS
    ):
        clipped_ratio = float(int(peak_count_m[-1])) / float(num_samples)
    elif peak_dbfs is not None:
        clipped_ratio = 0.0

    # Require key metrics for MP3; for WAV missing metrics can be enriched by stdlib fallback.
    if audio_format == "mp3" and (integrated_lufs is None or peak_dbfs is None):
        return None

    eff_peak = (
        _safe_float(peak_dbfs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0)
        if peak_dbfs is not None
        else None
    )
    eff_lufs = (
        _safe_float(integrated_lufs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0)
        if integrated_lufs is not None
        else None
    )
    eff_clip = (
        _safe_float(clipped_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0)
        if clipped_ratio is not None
        else None
    )

    all_silent = False
    if duration_s > 0.0 and (
        (eff_peak is not None and eff_peak < silence_threshold_dbfs)
        or any(g["duration_s"] >= max(0.0, duration_s - 0.1) for g in silence_gaps)
    ):
        all_silent = True

    return {
        "format": audio_format,
        "duration_s": _safe_float(duration_s, floor=0.0),
        "sample_rate": probe.get("sample_rate"),
        "channels": probe.get("channels"),
        "peak_dbfs": eff_peak,
        "clipped_sample_ratio": eff_clip,
        "silence_gaps": silence_gaps,
        "integrated_lufs": eff_lufs,
        "all_silent": all_silent,
        "backend": "ffmpeg",
    }


def _try_blood_verify(
    *,
    duration_s: float,
    min_duration_s: float,
    all_silent: bool,
    prefer_native: bool,
    native_bin: str | None,
) -> tuple[bool, dict[str, Any] | None]:
    """Invoke ``fractalpus-native podcast verify`` when available and enabled."""
    if not prefer_native:
        return False, None
    binary = native_bin if native_bin is not None else discover_native_binary()
    if not binary:
        return False, None
    payload = json.dumps(
        {
            "actual_duration_seconds": _safe_float(duration_s, default=0.0, floor=0.0),
            "missing_segments": 0,
            "silent_chapters": 1 if all_silent else 0,
        }
    )
    min_minutes_int = max(0, int(min_duration_s // 60.0))
    argv = [
        binary,
        "podcast",
        "verify",
        "--input",
        "-",
        "--min-minutes",
        str(min_minutes_int),
        "--json",
    ]
    try:
        proc = subprocess.run(
            argv,
            input=payload,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_NATIVE_TIMEOUT_S,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False, None
    # fractalpus-native podcast verify exits 0 on pass and 1 on fail while emitting JSON.
    if proc.returncode not in (0, 1):
        return False, None
    raw = (proc.stdout or "").strip()
    if not raw:
        return False, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return False, None
    if not isinstance(parsed, Mapping):
        return False, None
    return True, dict(parsed)


def evaluate_audio_qa(
    path: str | Path,
    *,
    min_duration_s: float = 0.2,
    max_duration_s: float | None = None,
    max_peak_dbfs: float = -0.1,
    max_clipped_ratio: float = 0.001,
    silence_threshold_dbfs: float = -45.0,
    max_silence_gap_s: float = 2.0,
    min_lufs: float = -30.0,
    max_lufs: float = -8.0,
    prefer_ffmpeg: bool = True,
    prefer_native: bool = True,
    native_bin: str | None = None,
    expected_sample_rate: int | None = None,
    reference_audio_path: str | Path | None = None,
    parity_receipt_path: str | Path | None = None,
    verification_mode: str = "unit",
    min_rms_dbfs: float | None = None,
    min_active_ratio: float | None = None,
) -> AudioQAResult:
    """Evaluate a WAV or MP3 audio asset against deterministic QA thresholds.

    Enforces the Hard Privacy Rail first via ``assert_privacy_safe_path`` and
    returns strictly JSON-finite fields inside ``AudioQAResult``.
    """
    t0 = time.perf_counter()
    assert_privacy_safe_path(path)
    asset_ref = scrub_local_path(str(path))
    audio_path = Path(path)

    thresholds: tuple[tuple[str, Any], ...] = (
        ("min_duration_s", min_duration_s),
        ("max_duration_s", max_duration_s),
        ("max_peak_dbfs", max_peak_dbfs),
        ("max_clipped_ratio", max_clipped_ratio),
        ("silence_threshold_dbfs", silence_threshold_dbfs),
        ("max_silence_gap_s", max_silence_gap_s),
        ("min_lufs", min_lufs),
        ("max_lufs", max_lufs),
    )
    for name, value in thresholds:
        if name == "max_duration_s" and value is None:
            continue
        if not _is_finite_number(value):
            return _hold_result(
                asset_ref=asset_ref,
                audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
                issue=f"invalid_threshold:{name}",
                summary=f"HOLD: threshold '{name}' must be a finite number.",
                t0=t0,
            )

    if min_duration_s < 0:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="invalid_threshold:min_duration_s",
            summary="HOLD: threshold 'min_duration_s' must be >= 0.",
            t0=t0,
        )
    if max_silence_gap_s < 0:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="invalid_threshold:max_silence_gap_s",
            summary="HOLD: threshold 'max_silence_gap_s' must be >= 0.",
            t0=t0,
        )
    if max_clipped_ratio < 0 or max_clipped_ratio > 1:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="invalid_threshold:max_clipped_ratio",
            summary="HOLD: threshold 'max_clipped_ratio' must be within [0, 1].",
            t0=t0,
        )
    if max_duration_s is not None and max_duration_s < min_duration_s:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="invalid_threshold:max_duration_s",
            summary="HOLD: threshold 'max_duration_s' must be >= 'min_duration_s'.",
            t0=t0,
        )
    if min_lufs > max_lufs:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="invalid_threshold:min_lufs",
            summary="HOLD: threshold 'min_lufs' must be <= 'max_lufs'.",
            t0=t0,
        )

    if not audio_path.exists():
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="file_not_found",
            summary=f"HOLD: audio file not found ({asset_ref}).",
            t0=t0,
        )
    if not audio_path.is_file():
        return _hold_result(
            asset_ref=asset_ref,
            audio_format="unknown",
            issue="not_a_file",
            summary=f"HOLD: audio path is not a regular file ({asset_ref}).",
            t0=t0,
        )
    if audio_path.stat().st_size == 0:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_path.suffix.lower().lstrip(".") or "unknown",
            issue="empty_audio_file",
            summary=f"HOLD: audio file is empty ({asset_ref}).",
            t0=t0,
        )

    audio_format = _detect_audio_format(audio_path)
    if audio_format not in _SUPPORTED_FORMATS:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_format,
            issue=f"unsupported_audio_format:{audio_format}",
            summary=f"HOLD: unsupported audio format '{audio_format}' ({asset_ref}).",
            t0=t0,
        )

    metrics: dict[str, Any] | None = None
    stdlib_merged_fields: list[str] = []
    ffmpeg_available = bool(shutil.which("ffprobe") and shutil.which("ffmpeg"))

    if prefer_ffmpeg and ffmpeg_available:
        metrics = _analyze_with_ffmpeg(
            audio_path,
            audio_format=audio_format,
            silence_threshold_dbfs=silence_threshold_dbfs,
        )

    if audio_format == "mp3":
        if metrics is None:
            issue = (
                "ffmpeg_unavailable_for_mp3"
                if (not prefer_ffmpeg or not ffmpeg_available)
                else "ffmpeg_analysis_failed"
            )
            return _hold_result(
                asset_ref=asset_ref,
                audio_format="mp3",
                issue=issue,
                summary=f"HOLD: cannot analyze MP3 without working ffprobe/ffmpeg ({issue}).",
                t0=t0,
            )
    elif audio_format == "wav":
        needs_stdlib = metrics is None or any(
            metrics.get(k) is None for k in ("peak_dbfs", "clipped_sample_ratio", "integrated_lufs")
        )
        if needs_stdlib:
            try:
                stdlib_metrics = _analyze_wav_stdlib(
                    audio_path,
                    silence_threshold_dbfs=silence_threshold_dbfs,
                )
            except (OSError, wave.Error, EOFError, ValueError, struct.error) as exc:
                if metrics is None:
                    detail = scrub_local_path(str(exc)) or type(exc).__name__
                    return _hold_result(
                        asset_ref=asset_ref,
                        audio_format="wav",
                        issue=f"wav_decode_failed:{detail}",
                        summary=f"HOLD: failed to decode WAV asset ({detail}).",
                        t0=t0,
                    )
                stdlib_metrics = None

            if stdlib_metrics is not None:
                if metrics is None:
                    metrics = stdlib_metrics
                else:
                    # Enrich any missing ffmpeg fields with exact stdlib WAV measurements.
                    for field_name in ("peak_dbfs", "clipped_sample_ratio", "integrated_lufs", "duration_s", "sample_rate", "channels"):
                        if metrics.get(field_name) is None:
                            metrics[field_name] = stdlib_metrics[field_name]
                            stdlib_merged_fields.append(field_name)
                    if not metrics.get("silence_gaps") and stdlib_metrics.get("silence_gaps"):
                        metrics["silence_gaps"] = stdlib_metrics["silence_gaps"]
                        stdlib_merged_fields.append("silence_gaps")
                    metrics["all_silent"] = bool(metrics.get("all_silent") or stdlib_metrics.get("all_silent"))
                    if stdlib_merged_fields:
                        metrics["backend"] = "ffmpeg+stdlib_wave"

    if metrics is None:
        return _hold_result(
            asset_ref=asset_ref,
            audio_format=audio_format,
            issue="audio_analysis_unavailable",
            summary=f"HOLD: no audio backend could analyze '{asset_ref}'.",
            t0=t0,
        )

    duration_s = _safe_float(metrics.get("duration_s"), default=0.0, floor=0.0)
    peak_dbfs = _safe_float(
        metrics.get("peak_dbfs"),
        default=_SILENCE_FLOOR_DBFS,
        floor=_SILENCE_FLOOR_DBFS,
        ceiling=12.0,
    )
    clipped_ratio = _safe_float(
        metrics.get("clipped_sample_ratio"),
        default=0.0,
        precision=6,
        floor=0.0,
        ceiling=1.0,
    )
    integrated_lufs = _safe_float(
        metrics.get("integrated_lufs"),
        default=_SILENCE_FLOOR_DBFS,
        floor=_SILENCE_FLOOR_DBFS,
        ceiling=12.0,
    )
    silence_gaps: tuple[dict[str, Any], ...] = tuple(metrics.get("silence_gaps") or ())
    sample_rate = int(metrics["sample_rate"]) if metrics.get("sample_rate") is not None else None
    channels = int(metrics["channels"]) if metrics.get("channels") is not None else None
    all_silent = bool(metrics.get("all_silent"))
    analysis_backend = str(metrics.get("backend") or "stdlib_wave")

    blood_verified, blood_payload = _try_blood_verify(
        duration_s=duration_s,
        min_duration_s=min_duration_s,
        all_silent=all_silent,
        prefer_native=prefer_native,
        native_bin=native_bin,
    )
    verify_backend = "blood_native" if blood_verified else "python_fallback"
    backend = f"{analysis_backend}+{verify_backend}"

    issues: list[str] = []
    fail_triggered = False
    escalate_triggered = False

    # Duration check (defense-in-depth alongside Blood verify).
    too_short = duration_s < min_duration_s
    too_long = max_duration_s is not None and duration_s > max_duration_s
    blood_ok = blood_payload.get("ok") if blood_payload is not None else None
    if too_short:
        issues.append(f"duration_below_minimum:{duration_s:.3f}s<{min_duration_s:.3f}s")
        fail_triggered = True
    if too_long and max_duration_s is not None:
        issues.append(f"duration_above_maximum:{duration_s:.3f}s>{max_duration_s:.3f}s")
        fail_triggered = True
    if blood_verified and blood_ok is False and not (too_short or all_silent):
        issues.append("blood_duration_verification_failed")
        fail_triggered = True

    # Silence checks.
    if all_silent:
        issues.append("audio_all_silent")
        fail_triggered = True

    excessive_gaps = [g for g in silence_gaps if float(g.get("duration_s", 0.0)) > max_silence_gap_s]
    if excessive_gaps:
        worst_gap = max(float(g.get("duration_s", 0.0)) for g in excessive_gaps)
        issues.append(f"silence_gap_exceeded:{worst_gap:.3f}s>{max_silence_gap_s:.3f}s")
        fail_triggered = True

    # Clipping & peak checks.
    clipping_ratio_bad = clipped_ratio > max_clipped_ratio
    peak_bad = (not all_silent) and (peak_dbfs > max_peak_dbfs)
    if clipping_ratio_bad:
        issues.append(f"clipping_ratio_exceeded:{clipped_ratio:.6f}>{max_clipped_ratio:.6f}")
        fail_triggered = True
    if peak_bad:
        issues.append(f"peak_dbfs_exceeded:{peak_dbfs:.2f}>{max_peak_dbfs:.2f}")
        fail_triggered = True

    # Loudness range check (mild out-of-range escalates unless already failed).
    loudness_low = (not all_silent) and (integrated_lufs < min_lufs)
    loudness_high = (not all_silent) and (integrated_lufs > max_lufs)
    if loudness_low:
        issues.append(f"loudness_below_target:{integrated_lufs:.2f}<{min_lufs:.2f}")
        escalate_triggered = True
    elif loudness_high:
        issues.append(f"loudness_above_target:{integrated_lufs:.2f}>{max_lufs:.2f}")
        escalate_triggered = True

    parity_receipt_dict: dict[str, Any] | None = None
    if audio_format == "wav":
        parity_receipt = verify_audio_parity(
            audio_path,
            expected_sample_rate=expected_sample_rate,
            reference_path=reference_audio_path,
            max_peak_dbfs=max_peak_dbfs,
            max_clipped_ratio=max_clipped_ratio,
            silence_threshold_dbfs=silence_threshold_dbfs,
            min_rms_dbfs=silence_threshold_dbfs if min_rms_dbfs is None else min_rms_dbfs,
            min_active_ratio=0.01 if min_active_ratio is None else min_active_ratio,
            verification_mode=verification_mode,
            receipt_path=parity_receipt_path,
        )
        parity_receipt_dict = parity_receipt.to_dict()
        if not parity_receipt.ok:
            fail_triggered = True
            for p_issue in parity_receipt.issues:
                if p_issue not in issues:
                    issues.append(p_issue)

    if fail_triggered:
        status: QAStatus = "FAIL"
        decision: QADecision = "hold"
    elif escalate_triggered:
        status = "ESCALATE"
        decision = "escalate"
    else:
        status = "PASS"
        decision = "act"

    checks: dict[str, Any] = {
        "duration": {
            "ok": not (too_short or too_long or (blood_verified and blood_ok is False)),
            "duration_s": duration_s,
            "min_duration_s": _safe_float(min_duration_s, floor=0.0),
            "max_duration_s": _safe_float(max_duration_s, floor=0.0) if max_duration_s is not None else None,
        },
        "blood_verify": {
            "verified": blood_verified,
            "ok": blood_ok if blood_verified else (not too_short and not all_silent),
            "backend": verify_backend,
        },
        "peak_dbfs": {
            "ok": not peak_bad,
            "peak_dbfs": peak_dbfs,
            "max_peak_dbfs": _safe_float(max_peak_dbfs, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
        },
        "clipping": {
            "ok": not clipping_ratio_bad,
            "clipped_sample_ratio": clipped_ratio,
            "max_clipped_ratio": _safe_float(max_clipped_ratio, precision=6, floor=0.0, ceiling=1.0),
        },
        "silence": {
            "ok": not all_silent and not excessive_gaps,
            "all_silent": all_silent,
            "gap_count": len(silence_gaps),
            "excessive_gap_count": len(excessive_gaps),
            "threshold_dbfs": _safe_float(silence_threshold_dbfs, floor=_SILENCE_FLOOR_DBFS, ceiling=0.0),
            "max_silence_gap_s": _safe_float(max_silence_gap_s, floor=0.0),
        },
        "loudness": {
            "ok": not all_silent and not loudness_low and not loudness_high,
            "integrated_lufs": integrated_lufs,
            "min_lufs": _safe_float(min_lufs, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
            "max_lufs": _safe_float(max_lufs, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
        },
        "analysis_sources": {
            "backend": analysis_backend,
            "stdlib_merged_fields": list(stdlib_merged_fields),
        },
    }
    if parity_receipt_dict is not None:
        checks["audio_parity"] = parity_receipt_dict

    safe_issues = tuple(scrub_local_path(i) for i in issues)
    if safe_issues:
        summary = f"{status}: audio QA ({audio_format}, {duration_s:.2f}s, {backend}) - {', '.join(safe_issues)}"
    else:
        summary = (
            f"PASS: audio QA clean ({audio_format}, {duration_s:.2f}s, "
            f"peak={peak_dbfs:.2f}dBFS, lufs={integrated_lufs:.2f}, {backend})."
        )
    latency_ms = _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0)

    return AudioQAResult(
        status=status,
        decision=decision,
        format=audio_format,
        duration_s=duration_s,
        peak_dbfs=peak_dbfs,
        clipped_sample_ratio=clipped_ratio,
        silence_gaps=silence_gaps,
        integrated_lufs=integrated_lufs,
        backend=backend,
        blood_verified=blood_verified,
        issues=safe_issues,
        summary=scrub_local_path(summary),
        latency_ms=latency_ms,
        sample_rate=sample_rate,
        channels=channels,
        checks=checks,
        asset_ref=asset_ref,
    )


def compute_audio_energy_metrics(
    path: str | Path,
    *,
    silence_threshold_dbfs: float = -45.0,
    min_rms_dbfs: float = -36.0,
    min_active_ratio: float = 0.10,
    max_clipped_ratio: float = 0.001,
) -> dict[str, Any]:
    """Fail-closed pure-stdlib audio energy grading gate for WAV assets."""
    t0 = time.perf_counter()
    assert_privacy_safe_path(path)
    asset_ref = scrub_local_path(str(path))
    audio_path = Path(path)

    if (
        not _is_finite_number(silence_threshold_dbfs)
        or not _is_finite_number(min_rms_dbfs)
        or not _is_finite_number(min_active_ratio)
        or not (0.0 <= float(min_active_ratio) <= 1.0)
        or not _is_finite_number(max_clipped_ratio)
        or not (0.0 <= float(max_clipped_ratio) <= 1.0)
    ):
        return {
            "ok": False,
            "status": "HOLD",
            "decision": "hold",
            "asset_ref": asset_ref,
            "rms_dbfs": None,
            "peak_dbfs": None,
            "active_window_ratio": None,
            "clipped_sample_ratio": None,
            "integrated_lufs": None,
            "duration_s": 0.0,
            "all_silent": None,
            "issues": ("invalid_energy_threshold",),
            "checks": {"load_ok": False},
            "summary": "HOLD: invalid audio energy threshold.",
            "latency_ms": _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
        }

    if not audio_path.is_file() or audio_path.stat().st_size == 0:
        issue = "empty_audio_file" if audio_path.is_file() else "file_not_found"
        return {
            "ok": False,
            "status": "HOLD",
            "decision": "hold",
            "asset_ref": asset_ref,
            "rms_dbfs": None,
            "peak_dbfs": None,
            "active_window_ratio": None,
            "clipped_sample_ratio": None,
            "integrated_lufs": None,
            "duration_s": 0.0,
            "all_silent": None,
            "issues": (issue,),
            "checks": {"load_ok": False},
            "summary": scrub_local_path(f"HOLD: {issue} ({asset_ref})."),
            "latency_ms": _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
        }

    fmt = _detect_audio_format(audio_path)
    if fmt != "wav":
        issue = f"unsupported_audio_format:{fmt}"
        return {
            "ok": False,
            "status": "HOLD",
            "decision": "hold",
            "asset_ref": asset_ref,
            "rms_dbfs": None,
            "peak_dbfs": None,
            "active_window_ratio": None,
            "clipped_sample_ratio": None,
            "integrated_lufs": None,
            "duration_s": 0.0,
            "all_silent": None,
            "issues": (issue,),
            "checks": {"load_ok": False},
            "summary": scrub_local_path(f"HOLD: {issue} ({asset_ref})."),
            "latency_ms": _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
        }

    try:
        m = _analyze_wav_stdlib(audio_path, silence_threshold_dbfs=float(silence_threshold_dbfs))
    except (OSError, wave.Error, EOFError, ValueError, struct.error) as exc:
        detail = scrub_local_path(str(exc)) or type(exc).__name__
        return {
            "ok": False,
            "status": "HOLD",
            "decision": "hold",
            "asset_ref": asset_ref,
            "rms_dbfs": None,
            "peak_dbfs": None,
            "active_window_ratio": None,
            "clipped_sample_ratio": None,
            "integrated_lufs": None,
            "duration_s": 0.0,
            "all_silent": None,
            "issues": (f"wav_decode_failed:{detail}",),
            "checks": {"load_ok": False},
            "summary": scrub_local_path(f"HOLD: failed to decode WAV asset ({detail})."),
            "latency_ms": _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
        }

    issues: list[str] = []
    all_silent = bool(m["all_silent"])
    rms_ok = float(m["rms_dbfs"]) >= float(min_rms_dbfs)
    active_ok = float(m["active_window_ratio"]) >= float(min_active_ratio)
    clip_ok = float(m["clipped_sample_ratio"]) <= float(max_clipped_ratio)

    if all_silent:
        issues.append("audio_all_silent")
    if not rms_ok:
        issues.append(f"rms_below_minimum:{m['rms_dbfs']:.2f}<{float(min_rms_dbfs):.2f}")
    if not active_ok:
        issues.append(f"active_ratio_below_minimum:{m['active_window_ratio']:.4f}<{float(min_active_ratio):.4f}")
    if not clip_ok:
        issues.append(f"clipping_ratio_exceeded:{m['clipped_sample_ratio']:.6f}>{float(max_clipped_ratio):.6f}")

    ok = len(issues) == 0
    status: QAStatus = "PASS" if ok else "FAIL"
    decision: QADecision = "act" if ok else "hold"
    safe_issues = tuple(scrub_local_path(i) for i in issues)
    summary = (
        f"PASS: audio energy ok (rms={m['rms_dbfs']:.2f}dBFS, active={m['active_window_ratio']:.2f})."
        if ok
        else f"FAIL: audio energy rejected ({', '.join(safe_issues)})."
    )
    return {
        "ok": ok,
        "status": status,
        "decision": decision,
        "asset_ref": asset_ref,
        "rms_dbfs": m["rms_dbfs"],
        "peak_dbfs": m["peak_dbfs"],
        "active_window_ratio": m["active_window_ratio"],
        "clipped_sample_ratio": m["clipped_sample_ratio"],
        "integrated_lufs": m["integrated_lufs"],
        "duration_s": m["duration_s"],
        "all_silent": all_silent,
        "issues": safe_issues,
        "checks": {
            "load_ok": True,
            "not_silent": not all_silent,
            "rms_ok": rms_ok,
            "active_ok": active_ok,
            "clip_ok": clip_ok,
        },
        "summary": scrub_local_path(summary),
        "latency_ms": _safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
    }


def verify_audio_deliverable_gate(
    path: str | Path,
    **kwargs: Any,
) -> dict[str, Any]:
    """Verify a WAV/exported audio deliverable via ``deliverable_pixel_audio_verifier``."""
    from .deliverable_pixel_audio_verifier import verify_audio_deliverable

    return verify_audio_deliverable(path, **kwargs).to_dict()


__all__ = [
    "compute_audio_energy_metrics",
    "evaluate_audio_qa",
    "verify_audio_deliverable_gate",
]
