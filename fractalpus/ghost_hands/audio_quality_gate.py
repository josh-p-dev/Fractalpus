# cli-only-intentional: reason=w1_1_exorcism_scrub_pending_w2_runtime_wiring expiry=2027-02-28
"""Read-only WAV spectral & structural audio quality gate for Ghost Hands.

Inspects PCM WAV files (8-bit unsigned, 16/24/32-bit signed, mono or stereo)
without invoking external renderers or synthesizers, and emits fail-closed
structured receipts containing only aggregate metrics and capture provenance
(never raw audio bytes).
"""

from __future__ import annotations

import cmath
import dataclasses
import datetime
import hashlib
import math
import struct
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.isolated_audio_router import (
    CROSS_SEAT_BLEED_REASON,
    SeatAudioAllocation,
    measure_cross_seat_bleed,
)
from fractalpus.ghost_hands.privacy_rail import is_inside_git_repo_or_worktree

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional fast-path
    _np = None

AUDIO_QUALITY_GATE_EXIT_CODE = 3
RECEIPT_SCHEMA = "fractalpus.audio_quality_gate.v1"

_EPS = 1e-12
_FLOOR_DBFS = -120.0
_CLIP_THRESHOLD = 0.999
_ACTIVE_FRAME_RMS_THRESHOLD = 1e-3  # -60 dBFS
_SILENCE_FRAME_RMS_THRESHOLD = 1e-3  # -60 dBFS
_FFT_SIZE = 512
_FFT_HOP = 256
_MIN_FFT_SIZE = 64

__all__ = [
    "AUDIO_QUALITY_GATE_EXIT_CODE",
    "RECEIPT_SCHEMA",
    "AudioCaptureProvenance",
    "AudioGateThresholds",
    "AudioMetrics",
    "AudioQualityReceipt",
    "evaluate_directory",
    "evaluate_isolated_seat_wav",
    "evaluate_wav_file",
    "format_quality_report",
    "is_inside_git_repo_or_worktree",
]


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _linear_to_dbfs(value: float) -> float:
    if value <= _EPS:
        return _FLOOR_DBFS
    return max(_FLOOR_DBFS, 20.0 * math.log10(value))


@dataclass(frozen=True)
class AudioCaptureProvenance:
    """Metadata describing the read-only per-process audio stream capture source."""

    process_name: str = ""
    pid: int | None = None
    session_id: str = ""
    capture_backend: str = "wasapi_loopback_readonly"
    captured_utc: str = ""
    source_window_title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class AudioGateThresholds:
    """Configurable fail-closed thresholds for the audio quality gate."""

    min_rms_dbfs: float = -45.0
    min_peak_dbfs: float = -30.0
    min_active_frame_ratio: float = 0.05
    max_leading_silence_ratio: float = 0.85
    max_trailing_silence_ratio: float = 0.85
    max_clipped_sample_ratio: float = 0.005
    max_consecutive_clipped_samples: int = 8
    max_dc_offset: float = 0.05
    max_spectral_flatness: float = 0.65
    max_lr_rms_delta_db: float = 18.0
    min_stereo_correlation: float = -0.5
    min_composite_score: float = 0.5


@dataclass(frozen=True)
class AudioMetrics:
    """Aggregate acoustic and spectral metrics extracted from a WAV file."""

    sample_rate_hz: int
    channels: int
    sample_width_bytes: int
    bit_depth: int
    frame_count: int
    duration_seconds: float
    rms_dbfs: float
    peak_dbfs: float
    active_frame_ratio: float
    leading_silence_ratio: float
    trailing_silence_ratio: float
    clipped_sample_ratio: float
    max_consecutive_clipped: int
    dc_offset: float
    spectral_flatness: float
    spectral_centroid_hz: float
    spectral_rolloff_hz: float
    lr_rms_delta_db: float | None
    stereo_correlation: float | None
    crest_factor_db: float
    dynamic_range_db: float
    composite_score: float

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class AudioQualityReceipt:
    """Fail-closed evaluation receipt for a single WAV file (no raw audio bytes)."""

    schema: str
    passed: bool
    verdict: str
    file_name: str
    file_sha256: str
    file_size_bytes: int
    failure_reasons: list[str] = field(default_factory=list)
    metrics: AudioMetrics | None = None
    provenance: AudioCaptureProvenance | None = None
    evaluated_utc: str = ""
    bleed_report: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "passed": self.passed,
            "verdict": self.verdict,
            "file_name": self.file_name,
            "file_sha256": self.file_sha256,
            "file_size_bytes": self.file_size_bytes,
            "failure_reasons": list(self.failure_reasons),
            "metrics": self.metrics.to_dict() if self.metrics is not None else None,
            "provenance": self.provenance.to_dict() if self.provenance is not None else None,
            "evaluated_utc": self.evaluated_utc,
            "bleed_report": self.bleed_report,
        }


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total


def _decode_pcm_samples(raw: bytes, sample_width: int) -> list[float]:
    """Decode little-endian PCM bytes into normalized floats in [-1.0, 1.0]."""
    if sample_width == 1:
        # 8-bit PCM is unsigned [0, 255]
        return [(b - 128) / 128.0 for b in raw]
    if sample_width == 2:
        count = len(raw) // 2
        if count == 0:
            return []
        ints = struct.unpack(f"<{count}h", raw[: count * 2])
        return [v / 32768.0 for v in ints]
    if sample_width == 3:
        count = len(raw) // 3
        out: list[float] = []
        for idx in range(0, count * 3, 3):
            b0 = raw[idx]
            b1 = raw[idx + 1]
            b2 = raw[idx + 2]
            val = b0 | (b1 << 8) | (b2 << 16)
            if val & 0x800000:
                val -= 0x1000000
            out.append(val / 8388608.0)
        return out
    if sample_width == 4:
        count = len(raw) // 4
        if count == 0:
            return []
        ints = struct.unpack(f"<{count}i", raw[: count * 4])
        return [v / 2147483648.0 for v in ints]
    raise ValueError(f"Unsupported PCM sample width: {sample_width} bytes")


def _hann_window(n: int) -> list[float]:
    if n <= 1:
        return [1.0] * max(0, n)
    return [0.5 * (1.0 - math.cos((2.0 * math.pi * i) / (n - 1))) for i in range(n)]


def _fft_radix2(x: list[complex]) -> list[complex]:
    """Iterative Cooley-Tukey radix-2 FFT (length must be a power of 2)."""
    n = len(x)
    if n <= 1:
        return list(x)
    # Bit-reversal permutation
    out = list(x)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            out[i], out[j] = out[j], out[i]
    size = 2
    while size <= n:
        half = size // 2
        w_step = cmath.exp(-2j * math.pi / size)
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                u = out[start + k]
                t = w * out[start + k + half]
                out[start + k] = u + t
                out[start + k + half] = u - t
                w *= w_step
        size <<= 1
    return out


def _prev_power_of_two(n: int) -> int:
    p = 1
    while (p << 1) <= n:
        p <<= 1
    return p


def _compute_spectral_metrics(mono: list[float], sample_rate: int) -> tuple[float, float, float]:
    """Compute (spectral_flatness, spectral_centroid_hz, spectral_rolloff_hz)."""
    n_samples = len(mono)
    if n_samples < 2:
        return 0.0, 0.0, 0.0

    fft_size = _FFT_SIZE
    if n_samples < fft_size:
        fft_size = _prev_power_of_two(n_samples)
        if fft_size < _MIN_FFT_SIZE:
            fft_size = _prev_power_of_two(n_samples)
    if fft_size < 2:
        return 0.0, 0.0, 0.0

    hop = min(_FFT_HOP, max(1, fft_size // 2))
    window = _hann_window(fft_size)
    n_bins = fft_size // 2 + 1
    freq_step = sample_rate / float(fft_size)

    centroid_vals: list[float] = []
    rolloff_vals: list[float] = []

    use_numpy = _np is not None
    if use_numpy:
        win_arr = _np.array(window, dtype=_np.float64)
        freqs_arr = _np.arange(n_bins, dtype=_np.float64) * freq_step
        acc_power = _np.zeros(n_bins, dtype=_np.float64)
    else:
        acc_power_list = [0.0] * n_bins

    n_spec_frames = 0
    for start in range(0, n_samples - fft_size + 1, hop):
        segment = mono[start : start + fft_size]
        if use_numpy:
            frame = _np.array(segment, dtype=_np.float64) * win_arr
            spec = _np.fft.rfft(frame)
            power = (spec.real ** 2) + (spec.imag ** 2)
            total_p = float(_np.sum(power))
            if total_p <= _EPS:
                continue
            acc_power += power
            n_spec_frames += 1
            centroid_vals.append(float(_np.sum(freqs_arr * power) / total_p))
            cumsum = _np.cumsum(power)
            idx = int(_np.searchsorted(cumsum, 0.85 * total_p))
            idx = min(idx, n_bins - 1)
            rolloff_vals.append(float(freqs_arr[idx]))
        else:
            frame_c = [complex(segment[i] * window[i], 0.0) for i in range(fft_size)]
            spec = _fft_radix2(frame_c)
            power = [spec[k].real ** 2 + spec[k].imag ** 2 for k in range(n_bins)]
            total_p = sum(power)
            if total_p <= _EPS:
                continue
            for k in range(n_bins):
                acc_power_list[k] += power[k]
            n_spec_frames += 1
            centroid = sum((k * freq_step) * power[k] for k in range(n_bins)) / total_p
            centroid_vals.append(centroid)
            target = 0.85 * total_p
            acc = 0.0
            rolloff = (n_bins - 1) * freq_step
            for k in range(n_bins):
                acc += power[k]
                if acc >= target:
                    rolloff = k * freq_step
                    break
            rolloff_vals.append(rolloff)

    if n_spec_frames == 0:
        return 0.0, 0.0, 0.0

    # Welch-averaged power spectrum reduces exponential bin variance on broadband noise
    if use_numpy:
        avg_power = acc_power / float(n_spec_frames)
        p_ac = avg_power[1:] if avg_power.size > 1 else avg_power
        arith = float(_np.mean(p_ac))
        if arith <= _EPS:
            avg_flatness = 0.0
        else:
            geom = float(_np.exp(_np.mean(_np.log(p_ac + _EPS))))
            avg_flatness = min(1.0, max(0.0, geom / (arith + _EPS)))
    else:
        avg_power_list = [p / float(n_spec_frames) for p in acc_power_list]
        p_ac = avg_power_list[1:] if len(avg_power_list) > 1 else avg_power_list
        arith = sum(p_ac) / len(p_ac)
        if arith <= _EPS:
            avg_flatness = 0.0
        else:
            log_sum = sum(math.log(p + _EPS) for p in p_ac)
            geom = math.exp(log_sum / len(p_ac))
            avg_flatness = min(1.0, max(0.0, geom / (arith + _EPS)))

    avg_centroid = sum(centroid_vals) / len(centroid_vals) if centroid_vals else 0.0
    avg_rolloff = sum(rolloff_vals) / len(rolloff_vals) if rolloff_vals else 0.0
    return avg_flatness, avg_centroid, avg_rolloff


def _compute_composite_score(
    *,
    rms_dbfs: float,
    active_frame_ratio: float,
    clipped_sample_ratio: float,
    dc_offset: float,
    spectral_flatness: float,
    dynamic_range_db: float,
    lr_rms_delta_db: float | None,
    stereo_correlation: float | None,
    thresholds: AudioGateThresholds,
) -> float:
    """Compute a normalized composite quality score in [0.0, 1.0]."""
    # Loudness score: 0 below min_rms_dbfs - 15, 1 at >= -24 dBFS
    if rms_dbfs <= thresholds.min_rms_dbfs - 15.0:
        loudness_score = 0.0
    elif rms_dbfs >= -24.0:
        loudness_score = 1.0
    else:
        span = max(1.0, -24.0 - (thresholds.min_rms_dbfs - 15.0))
        loudness_score = (rms_dbfs - (thresholds.min_rms_dbfs - 15.0)) / span

    activity_score = min(1.0, max(0.0, active_frame_ratio))
    clip_score = max(0.0, 1.0 - (clipped_sample_ratio / max(thresholds.max_clipped_sample_ratio, _EPS)))
    dc_score = max(0.0, 1.0 - (dc_offset / max(thresholds.max_dc_offset, _EPS)))
    flatness_score = max(0.0, min(1.0, 1.0 - spectral_flatness))
    dyn_score = max(0.0, min(1.0, dynamic_range_db / 30.0))

    components = [
        0.25 * loudness_score,
        0.15 * activity_score,
        0.20 * clip_score,
        0.10 * dc_score,
        0.20 * flatness_score,
        0.10 * dyn_score,
    ]
    score = sum(components)

    if lr_rms_delta_db is not None and lr_rms_delta_db > thresholds.max_lr_rms_delta_db:
        score *= 0.5
    if stereo_correlation is not None and stereo_correlation < thresholds.min_stereo_correlation:
        score *= 0.5

    return max(0.0, min(1.0, round(score, 6)))


def _fail_closed_receipt(
    *,
    file_name: str,
    file_sha256: str,
    file_size_bytes: int,
    reason: str,
    provenance: AudioCaptureProvenance | None,
) -> AudioQualityReceipt:
    return AudioQualityReceipt(
        schema=RECEIPT_SCHEMA,
        passed=False,
        verdict="FAIL_CLOSED",
        file_name=file_name,
        file_sha256=file_sha256,
        file_size_bytes=file_size_bytes,
        failure_reasons=[reason],
        metrics=None,
        provenance=provenance,
        evaluated_utc=_utc_now_iso(),
    )


def evaluate_wav_file(
    wav_path: str | Path,
    *,
    thresholds: AudioGateThresholds | None = None,
    provenance: AudioCaptureProvenance | None = None,
    reference_wavs: dict[str, str | Path] | None = None,
    target_seat_id: str = "",
    bleed_thresholds: Any | None = None,
) -> AudioQualityReceipt:
    """Evaluate a PCM WAV file against fail-closed acoustic and spectral thresholds."""
    cfg = thresholds if thresholds is not None else AudioGateThresholds()
    path = Path(wav_path)
    file_name = path.name

    if not path.exists() or not path.is_file():
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256="",
            file_size_bytes=0,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    try:
        file_sha256, file_size_bytes = _sha256_file(path)
    except OSError:
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256="",
            file_size_bytes=0,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    if file_size_bytes == 0:
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256=file_sha256,
            file_size_bytes=file_size_bytes,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            frame_count = wf.getnframes()
            raw_frames = wf.readframes(frame_count)
    except (wave.Error, EOFError, OSError, ValueError):
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256=file_sha256,
            file_size_bytes=file_size_bytes,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    if channels < 1 or sample_width not in (1, 2, 3, 4) or sample_rate <= 0 or frame_count <= 0:
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256=file_sha256,
            file_size_bytes=file_size_bytes,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    try:
        interleaved = _decode_pcm_samples(raw_frames, sample_width)
    except (ValueError, struct.error):
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256=file_sha256,
            file_size_bytes=file_size_bytes,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    actual_frames = len(interleaved) // channels
    if actual_frames <= 0:
        return _fail_closed_receipt(
            file_name=file_name,
            file_sha256=file_sha256,
            file_size_bytes=file_size_bytes,
            reason="INVALID_OR_CORRUPT_WAV",
            provenance=provenance,
        )

    total_samples = actual_frames * channels
    interleaved = interleaved[:total_samples]
    duration_seconds = actual_frames / float(sample_rate)

    # Deinterleave and build mono mix
    if channels == 1:
        mono = interleaved
        left_ch: list[float] | None = None
        right_ch: list[float] | None = None
    else:
        left_ch = interleaved[0::channels]
        right_ch = interleaved[1::channels]
        mono = [
            sum(interleaved[i * channels : (i + 1) * channels]) / channels
            for i in range(actual_frames)
        ]

    # Basic amplitude, RMS, DC offset, clipping stats across all samples
    sum_sq = sum(x * x for x in interleaved)
    rms_linear = math.sqrt(sum_sq / total_samples)
    peak_linear = max(abs(x) for x in interleaved)
    rms_dbfs = _linear_to_dbfs(rms_linear)
    peak_dbfs = _linear_to_dbfs(peak_linear)
    dc_offset = abs(sum(interleaved) / total_samples)

    clipped_count = 0
    max_consec_clipped = 0
    cur_consec = 0
    for x in interleaved:
        if abs(x) >= _CLIP_THRESHOLD:
            clipped_count += 1
            cur_consec += 1
            max_consec_clipped = max(max_consec_clipped, cur_consec)
        else:
            cur_consec = 0
    clipped_sample_ratio = clipped_count / total_samples

    # Frame-level activity & leading/trailing silence on mono signal
    frame_win = max(1, min(actual_frames, max(64, sample_rate // 50)))  # ~20 ms
    frame_rms_vals: list[float] = []
    for start in range(0, actual_frames, frame_win):
        seg = mono[start : start + frame_win]
        seg_rms = math.sqrt(sum(v * v for v in seg) / len(seg))
        frame_rms_vals.append(seg_rms)

    n_frames = len(frame_rms_vals)
    active_flags = [r >= _ACTIVE_FRAME_RMS_THRESHOLD for r in frame_rms_vals]
    active_count = sum(1 for f in active_flags if f)
    active_frame_ratio = active_count / n_frames if n_frames > 0 else 0.0

    first_active = next((i for i, f in enumerate(active_flags) if f), None)
    if first_active is None:
        leading_silence_ratio = 1.0
        trailing_silence_ratio = 1.0
    else:
        last_active = max(i for i, f in enumerate(active_flags) if f)
        leading_silence_ratio = first_active / n_frames
        trailing_silence_ratio = (n_frames - 1 - last_active) / n_frames

    # Dynamic range & crest factor
    crest_factor_db = max(0.0, peak_dbfs - rms_dbfs)
    frame_dbs = sorted(_linear_to_dbfs(r) for r in frame_rms_vals)
    if len(frame_dbs) >= 2:
        p95 = frame_dbs[min(len(frame_dbs) - 1, int(0.95 * (len(frame_dbs) - 1)))]
        p10 = frame_dbs[int(0.10 * (len(frame_dbs) - 1))]
        dynamic_range_db = max(0.0, p95 - p10)
    else:
        dynamic_range_db = 0.0

    # Spectral metrics
    spectral_flatness, spectral_centroid_hz, spectral_rolloff_hz = _compute_spectral_metrics(
        mono, sample_rate
    )

    # Stereo balance & correlation
    lr_rms_delta_db: float | None = None
    stereo_correlation: float | None = None
    if channels >= 2 and left_ch is not None and right_ch is not None:
        l_rms = math.sqrt(sum(v * v for v in left_ch) / len(left_ch))
        r_rms = math.sqrt(sum(v * v for v in right_ch) / len(right_ch))
        lr_rms_delta_db = abs(_linear_to_dbfs(l_rms) - _linear_to_dbfs(r_rms))
        l_mean = sum(left_ch) / len(left_ch)
        r_mean = sum(right_ch) / len(right_ch)
        num = sum((lv - l_mean) * (rv - r_mean) for lv, rv in zip(left_ch, right_ch))
        den_l = math.sqrt(sum((lv - l_mean) ** 2 for lv in left_ch))
        den_r = math.sqrt(sum((rv - r_mean) ** 2 for rv in right_ch))
        if den_l > _EPS and den_r > _EPS:
            stereo_correlation = max(-1.0, min(1.0, num / (den_l * den_r)))
        else:
            stereo_correlation = 0.0

    composite_score = _compute_composite_score(
        rms_dbfs=rms_dbfs,
        active_frame_ratio=active_frame_ratio,
        clipped_sample_ratio=clipped_sample_ratio,
        dc_offset=dc_offset,
        spectral_flatness=spectral_flatness,
        dynamic_range_db=dynamic_range_db,
        lr_rms_delta_db=lr_rms_delta_db,
        stereo_correlation=stereo_correlation,
        thresholds=cfg,
    )

    failure_reasons: list[str] = []
    if (
        rms_dbfs < cfg.min_rms_dbfs
        or peak_dbfs < cfg.min_peak_dbfs
        or active_frame_ratio < cfg.min_active_frame_ratio
        or leading_silence_ratio > cfg.max_leading_silence_ratio
        or trailing_silence_ratio > cfg.max_trailing_silence_ratio
    ):
        failure_reasons.append("SILENCE_DEAD_TRACK")

    if (
        clipped_sample_ratio > cfg.max_clipped_sample_ratio
        or max_consec_clipped > cfg.max_consecutive_clipped_samples
    ):
        failure_reasons.append("HARD_CLIPPING")

    if dc_offset > cfg.max_dc_offset:
        failure_reasons.append("DC_OFFSET_EXCESSIVE")

    if spectral_flatness > cfg.max_spectral_flatness:
        failure_reasons.append("GARBLED_NOISE_SPECTRUM")

    if lr_rms_delta_db is not None and lr_rms_delta_db > cfg.max_lr_rms_delta_db:
        failure_reasons.append("DEAD_STEREO_CHANNEL")

    if stereo_correlation is not None and stereo_correlation < cfg.min_stereo_correlation:
        failure_reasons.append("PHASE_INVERTED_STEREO")

    if composite_score < cfg.min_composite_score:
        failure_reasons.append("LOW_COMPOSITE_SCORE")

    bleed_report_dict: dict[str, Any] | None = None
    if reference_wavs is not None:
        bleed_res = measure_cross_seat_bleed(
            path,
            reference_wavs,
            target_seat_id=target_seat_id or (provenance.session_id if provenance else "target"),
            thresholds=bleed_thresholds,
        )
        bleed_report_dict = bleed_res.to_dict()
        if not bleed_res.passed:
            for reason in bleed_res.failure_reasons:
                if reason not in failure_reasons:
                    failure_reasons.append(reason)
            if not bleed_res.failure_reasons and CROSS_SEAT_BLEED_REASON not in failure_reasons:
                failure_reasons.append(CROSS_SEAT_BLEED_REASON)

    metrics = AudioMetrics(
        sample_rate_hz=sample_rate,
        channels=channels,
        sample_width_bytes=sample_width,
        bit_depth=sample_width * 8,
        frame_count=actual_frames,
        duration_seconds=round(duration_seconds, 6),
        rms_dbfs=round(rms_dbfs, 4),
        peak_dbfs=round(peak_dbfs, 4),
        active_frame_ratio=round(active_frame_ratio, 6),
        leading_silence_ratio=round(leading_silence_ratio, 6),
        trailing_silence_ratio=round(trailing_silence_ratio, 6),
        clipped_sample_ratio=round(clipped_sample_ratio, 6),
        max_consecutive_clipped=max_consec_clipped,
        dc_offset=round(dc_offset, 6),
        spectral_flatness=round(spectral_flatness, 6),
        spectral_centroid_hz=round(spectral_centroid_hz, 2),
        spectral_rolloff_hz=round(spectral_rolloff_hz, 2),
        lr_rms_delta_db=round(lr_rms_delta_db, 4) if lr_rms_delta_db is not None else None,
        stereo_correlation=round(stereo_correlation, 6) if stereo_correlation is not None else None,
        crest_factor_db=round(crest_factor_db, 4),
        dynamic_range_db=round(dynamic_range_db, 4),
        composite_score=composite_score,
    )

    passed = len(failure_reasons) == 0
    return AudioQualityReceipt(
        schema=RECEIPT_SCHEMA,
        passed=passed,
        verdict="PASS" if passed else "FAIL_CLOSED",
        file_name=file_name,
        file_sha256=file_sha256,
        file_size_bytes=file_size_bytes,
        failure_reasons=failure_reasons,
        metrics=metrics,
        provenance=provenance,
        evaluated_utc=_utc_now_iso(),
        bleed_report=bleed_report_dict,
    )


def evaluate_isolated_seat_wav(
    allocation: SeatAudioAllocation,
    *,
    reference_wavs: dict[str, str | Path] | None = None,
    thresholds: AudioGateThresholds | None = None,
    bleed_thresholds: Any | None = None,
    source_window_title: str = "",
) -> AudioQualityReceipt:
    """Evaluate a WAV file captured via an isolated per-seat audio allocation."""
    provenance = AudioCaptureProvenance(
        process_name=allocation.process_name,
        pid=allocation.pid,
        session_id=allocation.seat_id,
        capture_backend=allocation.backend,
        captured_utc=allocation.allocated_utc,
        source_window_title=source_window_title,
    )
    return evaluate_wav_file(
        allocation.capture_path,
        thresholds=thresholds,
        provenance=provenance,
        reference_wavs=reference_wavs,
        target_seat_id=allocation.seat_id,
        bleed_thresholds=bleed_thresholds,
    )


def format_quality_report(receipts: list[AudioQualityReceipt]) -> dict[str, Any]:
    """Summarize a list of AudioQualityReceipt objects into an aggregate report."""
    total = len(receipts)
    passed_count = sum(1 for r in receipts if r.passed)
    failed_count = total - passed_count
    reason_counts: dict[str, int] = {}
    for r in receipts:
        for reason in r.failure_reasons:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    return {
        "schema": RECEIPT_SCHEMA,
        "total": total,
        "passed": passed_count,
        "failed": failed_count,
        "all_passed": total > 0 and failed_count == 0,
        "failure_reason_counts": reason_counts,
        "receipts": [r.to_dict() for r in receipts],
    }


def evaluate_directory(
    directory: str | Path,
    *,
    thresholds: AudioGateThresholds | None = None,
    recursive: bool = False,
) -> dict[str, Any]:
    """Evaluate all ``*.wav`` files in ``directory`` and return an aggregate report."""
    base = Path(directory)
    if not base.exists() or not base.is_dir():
        return {
            "schema": RECEIPT_SCHEMA,
            "total": 0,
            "passed": 0,
            "failed": 0,
            "all_passed": False,
            "failure_reason_counts": {"INVALID_DIRECTORY": 1},
            "receipts": [],
        }

    pattern = "**/*.wav" if recursive else "*.wav"
    wav_files = sorted(p for p in base.glob(pattern) if p.is_file())
    receipts = [evaluate_wav_file(p, thresholds=thresholds) for p in wav_files]
    return format_quality_report(receipts)
