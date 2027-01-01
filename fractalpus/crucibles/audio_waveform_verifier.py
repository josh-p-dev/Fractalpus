"""Objective WAV/PCM audio-waveform RMS, peak, SNR, clipping, and silence-ratio verifier.

Pure Python stdlib + ``fractalpus.fs_atomic`` (zero third-party runtime dependencies).
Computes deterministic waveform provenance metrics directly from real PCM sample frames
for 8-bit unsigned and 16/24/32-bit signed little-endian mono/multi-channel WAV files.
"""

from __future__ import annotations

import hashlib
import math
import struct
import wave
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SCHEMA_VERSION = "audio_waveform_receipt.v1"

_EPSILON = 1e-12
_FLOOR_DBFS = -120.0
_SUPPORTED_SAMPLE_WIDTHS: frozenset[int] = frozenset({1, 2, 3, 4})


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_dbfs(amplitude: float) -> float:
    """Convert normalized linear amplitude in [0, 1+] to JSON-safe dBFS."""
    if not math.isfinite(amplitude) or amplitude <= _EPSILON:
        return _FLOOR_DBFS
    db = 20.0 * math.log10(amplitude)
    if not math.isfinite(db):
        return _FLOOR_DBFS
    return round(max(_FLOOR_DBFS, db), 4)


def _decode_pcm_frames(raw: bytes, sample_width: int) -> list[float]:
    """Decode raw PCM bytes into normalized float samples in [-1.0, 1.0]."""
    if not raw:
        return []
    if sample_width == 1:
        # 8-bit unsigned PCM centered at 128, full-scale 128.0
        return [(b - 128) / 128.0 for b in raw]
    if sample_width == 2:
        count = len(raw) // 2
        ints = struct.unpack(f"<{count}h", raw[: count * 2])
        return [val / 32768.0 for val in ints]
    if sample_width == 3:
        count = len(raw) // 3
        samples: list[float] = []
        for idx in range(count):
            offset = idx * 3
            val = int.from_bytes(raw[offset : offset + 3], byteorder="little", signed=True)
            samples.append(val / 8388608.0)
        return samples
    if sample_width == 4:
        count = len(raw) // 4
        ints = struct.unpack(f"<{count}i", raw[: count * 4])
        return [val / 2147483648.0 for val in ints]
    raise ValueError(f"Unsupported PCM sample width: {sample_width} byte(s)")


def _compute_window_metrics(
    samples: list[float],
    *,
    channels: int,
    sample_rate: int,
    window_ms: float,
    silence_threshold_dbfs: float,
) -> tuple[float, float]:
    """Compute (silence_ratio, snr_db) across fixed analysis windows."""
    if not samples or channels <= 0 or sample_rate <= 0:
        return 1.0, 0.0

    frame_count = len(samples) // channels
    if frame_count <= 0:
        return 1.0, 0.0

    frames_per_window = max(1, round(sample_rate * (max(1.0, window_ms) / 1000.0)))
    window_rms_values: list[float] = []
    silent_windows = 0

    for start_frame in range(0, frame_count, frames_per_window):
        end_frame = min(frame_count, start_frame + frames_per_window)
        start_idx = start_frame * channels
        end_idx = end_frame * channels
        chunk = samples[start_idx:end_idx]
        if not chunk:
            continue
        sum_sq = sum(s * s for s in chunk)
        win_rms = math.sqrt(sum_sq / len(chunk))
        window_rms_values.append(win_rms)
        if _safe_dbfs(win_rms) < silence_threshold_dbfs:
            silent_windows += 1

    if not window_rms_values:
        return 1.0, 0.0

    silence_ratio = round(silent_windows / len(window_rms_values), 6)

    active = [v for v in window_rms_values if _safe_dbfs(v) >= silence_threshold_dbfs]
    quiet = [v for v in window_rms_values if _safe_dbfs(v) < silence_threshold_dbfs]

    if not active:
        return silence_ratio, 0.0

    signal_rms = math.sqrt(sum(v * v for v in active) / len(active))
    if quiet:
        noise_rms = math.sqrt(sum(v * v for v in quiet) / len(quiet))
    else:
        # Pure continuous tone or constant active signal: estimate residual floor
        # from the lowest-energy window relative to the active RMS.
        min_active = min(active)
        noise_rms = max(_EPSILON, abs(signal_rms - min_active))
        if noise_rms <= _EPSILON:
            # Perfectly uniform tone across all windows -> report clean high SNR ceiling
            return silence_ratio, 96.0

    if noise_rms <= _EPSILON:
        return silence_ratio, 96.0

    snr_db = 20.0 * math.log10(max(_EPSILON, signal_rms) / max(_EPSILON, noise_rms))
    if not math.isfinite(snr_db):
        snr_db = 0.0
    snr_db = round(max(0.0, min(120.0, snr_db)), 4)
    return silence_ratio, snr_db


def _fail_receipt(
    *,
    path: Path,
    status: str,
    findings: list[str],
    verification_level: str,
    sha256: str | None = None,
    metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "status": status,
        "verification_level": verification_level,
        "path": str(path),
        "sha256": sha256,
        "duration_seconds": 0.0,
        "sample_rate": 0,
        "channels": 0,
        "sample_width_bytes": 0,
        "frame_count": 0,
        "rms_amplitude": 0.0,
        "rms_dbfs": _FLOOR_DBFS,
        "peak_amplitude": 0.0,
        "peak_dbfs": _FLOOR_DBFS,
        "snr_db": 0.0,
        "silence_ratio": 1.0,
        "clipping_ratio": 0.0,
        "findings": list(findings),
    }
    if metrics:
        receipt.update(dict(metrics))
    return receipt


def verify_audio_waveform(
    path: str | Path,
    *,
    min_duration_seconds: float = 0.1,
    silence_threshold_dbfs: float = -50.0,
    max_silence_ratio: float = 0.95,
    min_rms_dbfs: float = -55.0,
    clipping_threshold: float = 0.999,
    max_clipping_ratio: float = 0.05,
    window_ms: float = 20.0,
    verification_level: str = "unit_verified",
    fail_on_signal_checks: bool = True,
) -> dict[str, Any]:
    """Inspect a WAV/PCM audio file and return an objective waveform provenance receipt."""
    target = Path(path)
    if not target.exists() or not target.is_file():
        return _fail_receipt(
            path=target,
            status="missing_file",
            findings=[f"Audio file missing or not a regular file: {target}"],
            verification_level=verification_level,
        )

    size_bytes = target.stat().st_size
    if size_bytes <= 0:
        return _fail_receipt(
            path=target,
            status="empty_file",
            findings=[f"Audio file is empty (0 bytes): {target}"],
            verification_level=verification_level,
        )

    sha256 = _sha256_file(target)

    try:
        with wave.open(str(target), "rb") as wf:
            channels = int(wf.getnchannels())
            sample_width = int(wf.getsampwidth())
            sample_rate = int(wf.getframerate())
            frame_count = int(wf.getnframes())
            raw_frames = wf.readframes(frame_count)
    except (wave.Error, OSError, EOFError, ValueError) as exc:
        return _fail_receipt(
            path=target,
            status="corrupt_wav",
            findings=[f"Corrupt or unreadable WAV file ({type(exc).__name__}): {target}"],
            verification_level=verification_level,
            sha256=sha256,
        )

    if sample_width not in _SUPPORTED_SAMPLE_WIDTHS:
        return _fail_receipt(
            path=target,
            status="unsupported_sample_width",
            findings=[
                (
                    f"Unsupported WAV sample width {sample_width} byte(s) "
                    f"(supported: {sorted(_SUPPORTED_SAMPLE_WIDTHS)}): {target}"
                )
            ],
            verification_level=verification_level,
            sha256=sha256,
            metrics={
                "sample_rate": sample_rate,
                "channels": channels,
                "sample_width_bytes": sample_width,
                "frame_count": frame_count,
            },
        )

    if channels <= 0 or sample_rate <= 0 or frame_count <= 0:
        return _fail_receipt(
            path=target,
            status="zero_duration",
            findings=[
                (
                    f"WAV audio has zero duration or invalid format "
                    f"(frames={frame_count}, rate={sample_rate}, channels={channels}): {target}"
                )
            ],
            verification_level=verification_level,
            sha256=sha256,
            metrics={
                "sample_rate": sample_rate,
                "channels": channels,
                "sample_width_bytes": sample_width,
                "frame_count": frame_count,
            },
        )

    duration_seconds = round(frame_count / float(sample_rate), 6)
    samples = _decode_pcm_frames(raw_frames, sample_width)
    total_samples = len(samples)
    if total_samples <= 0:
        return _fail_receipt(
            path=target,
            status="truncated_wav",
            findings=[f"WAV contains no decodable PCM sample frames: {target}"],
            verification_level=verification_level,
            sha256=sha256,
            metrics={
                "duration_seconds": duration_seconds,
                "sample_rate": sample_rate,
                "channels": channels,
                "sample_width_bytes": sample_width,
                "frame_count": frame_count,
            },
        )

    sum_sq = sum(s * s for s in samples)
    rms_amp = math.sqrt(sum_sq / total_samples)
    peak_amp = max(abs(s) for s in samples)
    clipped_count = sum(1 for s in samples if abs(s) >= clipping_threshold)
    clipping_ratio = round(clipped_count / total_samples, 6)

    rms_dbfs = _safe_dbfs(rms_amp)
    peak_dbfs = _safe_dbfs(peak_amp)
    silence_ratio, snr_db = _compute_window_metrics(
        samples,
        channels=channels,
        sample_rate=sample_rate,
        window_ms=window_ms,
        silence_threshold_dbfs=silence_threshold_dbfs,
    )

    findings: list[str] = []
    if duration_seconds < min_duration_seconds:
        findings.append(
            f"WAV duration {duration_seconds:.4f}s below "
            f"min_duration_seconds={min_duration_seconds:.4f}s: {target}"
        )

    if fail_on_signal_checks:
        if silence_ratio > max_silence_ratio:
            findings.append(
                f"WAV silence_ratio {silence_ratio:.4f} exceeds "
                f"max_silence_ratio={max_silence_ratio:.4f}: {target}"
            )
        if rms_dbfs < min_rms_dbfs:
            findings.append(
                f"WAV rms_dbfs {rms_dbfs:.2f} below "
                f"min_rms_dbfs={min_rms_dbfs:.2f}: {target}"
            )
        if clipping_ratio > max_clipping_ratio:
            findings.append(
                f"WAV clipping_ratio {clipping_ratio:.4f} exceeds "
                f"max_clipping_ratio={max_clipping_ratio:.4f}: {target}"
            )

    ok = len(findings) == 0
    status = "pass" if ok else "fail"

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "status": status,
        "verification_level": verification_level,
        "path": str(target),
        "sha256": sha256,
        "duration_seconds": duration_seconds,
        "sample_rate": sample_rate,
        "channels": channels,
        "sample_width_bytes": sample_width,
        "frame_count": frame_count,
        "rms_amplitude": round(rms_amp, 6),
        "rms_dbfs": rms_dbfs,
        "peak_amplitude": round(peak_amp, 6),
        "peak_dbfs": peak_dbfs,
        "snr_db": snr_db,
        "silence_ratio": silence_ratio,
        "clipping_ratio": clipping_ratio,
        "findings": findings,
    }


def write_audio_waveform_receipt(receipt: Mapping[str, Any], out_path: str | Path) -> Path:
    """Atomically write an audio-waveform verification receipt JSON file."""
    dest = Path(out_path)
    atomic_write_json(dest, dict(receipt), indent=2, sort_keys=True)
    return dest
