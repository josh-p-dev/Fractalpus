"""Deterministic pure-stdlib audio parity verifier for PCM WAV assets.

Verifies:
1. Sample-rate parity against ``expected_sample_rate`` and/or a reference WAV.
2. Peak-clipping bounds across 8u/16s/24s/32s little-endian PCM WAV streams.
3. Non-silent energy envelope (windowed RMS dBFS, active window ratio, all-silent).

Enforces privacy-safe paths via ``assert_privacy_safe_path`` and scrubs local
prefixes from all serialized receipt fields. Persists receipts atomically via
``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import math
import struct
import time
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.multimodal_qa.types import (
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
)

ParityStatus = Literal["PASS", "FAIL", "HOLD"]
ParityDecision = Literal["act", "hold"]
VerificationStatus = Literal["unit_verified", "live_verified", "failed", "hold"]
VerificationMode = Literal["unit", "live"]

_SCHEMA_VERSION = "1.0"
_SILENCE_FLOOR_DBFS = -120.0
_CLIP_THRESHOLD_NORMALIZED = 0.999
_READ_CHUNK_FRAMES = 4096
_SUPPORTED_MODES: frozenset[str] = frozenset({"unit", "live"})


def _is_finite_number(value: Any) -> bool:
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
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = default
    if not math.isfinite(num):
        if math.isinf(num) and num < 0:
            num = floor if floor is not None else _SILENCE_FLOOR_DBFS
        else:
            num = default
    if floor is not None and num < floor:
        num = floor
    if ceiling is not None and num > ceiling:
        num = ceiling
    return round(num, precision)


def _linear_to_dbfs(amplitude: float) -> float:
    if not math.isfinite(amplitude) or amplitude <= 0.0:
        return _SILENCE_FLOOR_DBFS
    return _safe_float(
        20.0 * math.log10(amplitude),
        default=_SILENCE_FLOOR_DBFS,
        floor=_SILENCE_FLOOR_DBFS,
        ceiling=12.0,
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _decode_pcm_normalized(raw: bytes, sampwidth: int) -> list[float]:
    """Decode little-endian PCM bytes (8u, 16s, 24s, 32s) into [-1.0, 1.0]."""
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


def _read_wav_sample_rate(path: Path) -> int:
    with wave.open(str(path), "rb") as wf:
        if wf.getcomptype() != "NONE":
            raise ValueError(f"unsupported_wav_compression:{wf.getcomptype()}")
        rate = int(wf.getframerate())
        if rate <= 0:
            raise ValueError("invalid_wav_sample_rate")
        return rate


def _analyze_wav_pcm(
    path: Path,
    *,
    silence_threshold_dbfs: float,
    window_duration_s: float,
) -> dict[str, Any]:
    """Decode and measure peak, clipping, RMS, and active window ratio for a PCM WAV."""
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

        window_frames = max(1, round(sample_rate * window_duration_s))
        frame_bytes = channels * sampwidth

        peak_abs = 0.0
        clipped_samples = 0
        total_samples = 0
        total_frames = 0
        sum_sq_total = 0.0

        win_sum_sq = 0.0
        win_frames = 0
        total_windows = 0
        active_windows = 0

        def _flush_window() -> None:
            nonlocal win_sum_sq, win_frames, total_windows, active_windows
            if win_frames <= 0:
                return
            win_samples = float(win_frames * channels)
            mean_sq = win_sum_sq / win_samples if win_samples > 0.0 else 0.0
            win_dbfs = _linear_to_dbfs(math.sqrt(mean_sq) if mean_sq > 0.0 else 0.0)
            total_windows += 1
            if win_dbfs >= silence_threshold_dbfs:
                active_windows += 1
            win_sum_sq = 0.0
            win_frames = 0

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
            for _ in range(frames_in_chunk):
                for _ch in range(channels):
                    s = samples[idx]
                    abs_s = -s if s < 0.0 else s
                    peak_abs = max(peak_abs, abs_s)
                    if sampwidth == 1:
                        raw_b = usable[idx]
                        if raw_b == 0 or raw_b == 255:
                            clipped_samples += 1
                    elif abs_s >= _CLIP_THRESHOLD_NORMALIZED:
                        clipped_samples += 1
                    sq = s * s
                    win_sum_sq += sq
                    sum_sq_total += sq
                    idx += 1
                win_frames += 1
                total_frames += 1
                total_samples += channels
                if win_frames >= window_frames:
                    _flush_window()

        _flush_window()

    duration_s = float(total_frames) / float(sample_rate) if sample_rate > 0 else 0.0
    peak_dbfs = _linear_to_dbfs(peak_abs)
    clipped_ratio = (float(clipped_samples) / float(total_samples)) if total_samples > 0 else 0.0
    mean_sq_total = (sum_sq_total / float(total_samples)) if total_samples > 0 else 0.0
    rms_dbfs = _linear_to_dbfs(math.sqrt(mean_sq_total) if mean_sq_total > 0.0 else 0.0)
    active_window_ratio = (float(active_windows) / float(total_windows)) if total_windows > 0 else 0.0
    all_silent = total_frames > 0 and (peak_abs <= 0.0 or active_windows == 0)

    return {
        "sample_rate": sample_rate,
        "channels": channels,
        "duration_s": _safe_float(duration_s, default=0.0, floor=0.0),
        "peak_dbfs": peak_dbfs,
        "clipped_sample_ratio": _safe_float(clipped_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0),
        "rms_dbfs": rms_dbfs,
        "active_window_ratio": _safe_float(active_window_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0),
        "all_silent": all_silent,
        "total_frames": total_frames,
    }


@dataclass(frozen=True)
class AudioParityReceipt:
    """Frozen, privacy-scrubbed receipt for audio parity verification."""

    schema_version: str
    ok: bool
    status: ParityStatus
    decision: ParityDecision
    verification_status: VerificationStatus
    verification_mode: VerificationMode
    asset_ref: str
    reference_ref: str | None
    sample_rate: int | None
    expected_sample_rate: int | None
    channels: int | None
    duration_s: float
    peak_dbfs: float | None
    clipped_sample_ratio: float | None
    rms_dbfs: float | None
    active_window_ratio: float | None
    all_silent: bool | None
    checks: dict[str, Any]
    issues: tuple[str, ...]
    summary: str
    latency_ms: float
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed, strictly JSON-finite dictionary."""
        return scrub_value(
            {
                "schema_version": self.schema_version,
                "ok": bool(self.ok),
                "status": self.status,
                "decision": self.decision,
                "verification_status": self.verification_status,
                "verification_mode": self.verification_mode,
                "asset_ref": self.asset_ref,
                "reference_ref": self.reference_ref,
                "sample_rate": self.sample_rate,
                "expected_sample_rate": self.expected_sample_rate,
                "channels": self.channels,
                "duration_s": _safe_float(self.duration_s, default=0.0, floor=0.0),
                "peak_dbfs": (
                    _safe_float(self.peak_dbfs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0)
                    if self.peak_dbfs is not None
                    else None
                ),
                "clipped_sample_ratio": (
                    _safe_float(self.clipped_sample_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0)
                    if self.clipped_sample_ratio is not None
                    else None
                ),
                "rms_dbfs": (
                    _safe_float(self.rms_dbfs, default=_SILENCE_FLOOR_DBFS, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0)
                    if self.rms_dbfs is not None
                    else None
                ),
                "active_window_ratio": (
                    _safe_float(self.active_window_ratio, default=0.0, precision=6, floor=0.0, ceiling=1.0)
                    if self.active_window_ratio is not None
                    else None
                ),
                "all_silent": self.all_silent,
                "checks": dict(self.checks),
                "issues": list(self.issues),
                "summary": self.summary,
                "latency_ms": _safe_float(self.latency_ms, default=0.0, precision=3, floor=0.0),
                "timestamp_utc": self.timestamp_utc,
            }
        )


def write_audio_parity_receipt(receipt: AudioParityReceipt, receipt_path: str | Path) -> Path:
    """Atomically write ``receipt`` JSON to ``receipt_path`` after privacy validation."""
    assert_privacy_safe_path(receipt_path)
    target = Path(receipt_path)
    atomic_write_json(target, receipt.to_dict())
    return target


def _hold_receipt(
    *,
    asset_ref: str,
    reference_ref: str | None,
    expected_sample_rate: int | None,
    verification_mode: VerificationMode,
    issue: str,
    summary: str,
    t0: float,
    sample_rate: int | None = None,
    channels: int | None = None,
    receipt_path: str | Path | None = None,
) -> AudioParityReceipt:
    safe_issue = scrub_local_path(issue)
    receipt = AudioParityReceipt(
        schema_version=_SCHEMA_VERSION,
        ok=False,
        status="HOLD",
        decision="hold",
        verification_status="hold",
        verification_mode=verification_mode,
        asset_ref=asset_ref,
        reference_ref=reference_ref,
        sample_rate=sample_rate,
        expected_sample_rate=expected_sample_rate,
        channels=channels,
        duration_s=0.0,
        peak_dbfs=None,
        clipped_sample_ratio=None,
        rms_dbfs=None,
        active_window_ratio=None,
        all_silent=None,
        checks={"load": {"ok": False, "reason": safe_issue}},
        issues=(safe_issue,),
        summary=scrub_local_path(summary),
        latency_ms=_safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
        timestamp_utc=_utc_now_iso(),
    )
    if receipt_path is not None:
        write_audio_parity_receipt(receipt, receipt_path)
    return receipt


def verify_audio_parity(
    path: str | Path,
    *,
    expected_sample_rate: int | None = None,
    reference_path: str | Path | None = None,
    max_peak_dbfs: float = -0.1,
    max_clipped_ratio: float = 0.001,
    silence_threshold_dbfs: float = -45.0,
    min_rms_dbfs: float = -36.0,
    min_active_ratio: float = 0.10,
    window_duration_s: float = 0.050,
    verification_mode: str = "unit",
    live_source_confirmed: bool = False,
    receipt_path: str | Path | None = None,
) -> AudioParityReceipt:
    """Verify sample-rate parity, peak/clipping bounds, and energy envelope of a PCM WAV."""
    t0 = time.perf_counter()
    assert_privacy_safe_path(path)
    if reference_path is not None:
        assert_privacy_safe_path(reference_path)
    if receipt_path is not None:
        assert_privacy_safe_path(receipt_path)

    asset_ref = scrub_local_path(str(path))
    reference_ref = scrub_local_path(str(reference_path)) if reference_path is not None else None
    mode_normalized: VerificationMode = (
        "live" if verification_mode == "live" else "unit"
    )

    if verification_mode not in _SUPPORTED_MODES:
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode="unit",
            issue=f"invalid_verification_mode:{verification_mode}",
            summary=f"HOLD: invalid verification_mode '{verification_mode}'.",
            t0=t0,
            receipt_path=receipt_path,
        )

    if expected_sample_rate is not None and (
        isinstance(expected_sample_rate, bool)
        or not isinstance(expected_sample_rate, int)
        or expected_sample_rate <= 0
    ):
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=None,
            verification_mode=mode_normalized,
            issue="invalid_threshold:expected_sample_rate",
            summary="HOLD: expected_sample_rate must be a positive integer.",
            t0=t0,
            receipt_path=receipt_path,
        )

    for name, value in (
        ("max_peak_dbfs", max_peak_dbfs),
        ("max_clipped_ratio", max_clipped_ratio),
        ("silence_threshold_dbfs", silence_threshold_dbfs),
        ("min_rms_dbfs", min_rms_dbfs),
        ("min_active_ratio", min_active_ratio),
        ("window_duration_s", window_duration_s),
    ):
        if not _is_finite_number(value):
            return _hold_receipt(
                asset_ref=asset_ref,
                reference_ref=reference_ref,
                expected_sample_rate=expected_sample_rate,
                verification_mode=mode_normalized,
                issue=f"invalid_threshold:{name}",
                summary=f"HOLD: threshold '{name}' must be a finite number.",
                t0=t0,
                receipt_path=receipt_path,
            )

    if not (0.0 <= float(max_clipped_ratio) <= 1.0):
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue="invalid_threshold:max_clipped_ratio",
            summary="HOLD: threshold 'max_clipped_ratio' must be within [0, 1].",
            t0=t0,
            receipt_path=receipt_path,
        )
    if not (0.0 <= float(min_active_ratio) <= 1.0):
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue="invalid_threshold:min_active_ratio",
            summary="HOLD: threshold 'min_active_ratio' must be within [0, 1].",
            t0=t0,
            receipt_path=receipt_path,
        )
    if float(window_duration_s) <= 0.0:
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue="invalid_threshold:window_duration_s",
            summary="HOLD: threshold 'window_duration_s' must be > 0.",
            t0=t0,
            receipt_path=receipt_path,
        )

    audio_path = Path(path)
    if not audio_path.exists():
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue="file_not_found",
            summary=f"HOLD: audio file not found ({asset_ref}).",
            t0=t0,
            receipt_path=receipt_path,
        )
    if not audio_path.is_file():
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue="not_a_file",
            summary=f"HOLD: audio path is not a regular file ({asset_ref}).",
            t0=t0,
            receipt_path=receipt_path,
        )
    if audio_path.stat().st_size == 0:
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue="empty_audio_file",
            summary=f"HOLD: audio file is empty ({asset_ref}).",
            t0=t0,
            receipt_path=receipt_path,
        )

    reference_sample_rate: int | None = None
    if reference_path is not None:
        ref_path = Path(reference_path)
        if not ref_path.is_file() or ref_path.stat().st_size == 0:
            issue = "reference_empty_audio_file" if ref_path.is_file() else "reference_file_not_found"
            return _hold_receipt(
                asset_ref=asset_ref,
                reference_ref=reference_ref,
                expected_sample_rate=expected_sample_rate,
                verification_mode=mode_normalized,
                issue=issue,
                summary=f"HOLD: reference WAV unavailable ({issue}).",
                t0=t0,
                receipt_path=receipt_path,
            )
        try:
            reference_sample_rate = _read_wav_sample_rate(ref_path)
        except (OSError, wave.Error, EOFError, ValueError) as exc:
            detail = scrub_local_path(str(exc)) or type(exc).__name__
            return _hold_receipt(
                asset_ref=asset_ref,
                reference_ref=reference_ref,
                expected_sample_rate=expected_sample_rate,
                verification_mode=mode_normalized,
                issue=f"reference_wav_decode_failed:{detail}",
                summary=f"HOLD: failed to decode reference WAV ({detail}).",
                t0=t0,
                receipt_path=receipt_path,
            )

    try:
        metrics = _analyze_wav_pcm(
            audio_path,
            silence_threshold_dbfs=float(silence_threshold_dbfs),
            window_duration_s=float(window_duration_s),
        )
    except (OSError, wave.Error, EOFError, ValueError, struct.error) as exc:
        detail = scrub_local_path(str(exc)) or type(exc).__name__
        return _hold_receipt(
            asset_ref=asset_ref,
            reference_ref=reference_ref,
            expected_sample_rate=expected_sample_rate,
            verification_mode=mode_normalized,
            issue=f"wav_decode_failed:{detail}",
            summary=f"HOLD: failed to decode WAV asset ({detail}).",
            t0=t0,
            receipt_path=receipt_path,
        )

    sample_rate = int(metrics["sample_rate"])
    channels = int(metrics["channels"])
    duration_s = float(metrics["duration_s"])
    peak_dbfs = float(metrics["peak_dbfs"])
    clipped_ratio = float(metrics["clipped_sample_ratio"])
    rms_dbfs = float(metrics["rms_dbfs"])
    active_window_ratio = float(metrics["active_window_ratio"])
    all_silent = bool(metrics["all_silent"])

    issues: list[str] = []

    # 1. Sample-rate parity check.
    sr_mode = "observed_only"
    sr_ok = sample_rate > 0
    resolved_expected_sr: int | None = expected_sample_rate
    if expected_sample_rate is not None and reference_sample_rate is not None:
        sr_mode = "expected_and_reference"
        if expected_sample_rate != reference_sample_rate:
            sr_ok = False
            issues.append(
                f"expected_reference_sample_rate_mismatch:{expected_sample_rate}!={reference_sample_rate}"
            )
        if sample_rate != expected_sample_rate:
            sr_ok = False
            issues.append(f"sample_rate_mismatch:{sample_rate}!={expected_sample_rate}")
        if sample_rate != reference_sample_rate:
            sr_ok = False
            issues.append(f"reference_sample_rate_mismatch:{sample_rate}!={reference_sample_rate}")
    elif expected_sample_rate is not None:
        sr_mode = "expected"
        if sample_rate != expected_sample_rate:
            sr_ok = False
            issues.append(f"sample_rate_mismatch:{sample_rate}!={expected_sample_rate}")
    elif reference_sample_rate is not None:
        sr_mode = "reference"
        resolved_expected_sr = reference_sample_rate
        if sample_rate != reference_sample_rate:
            sr_ok = False
            issues.append(f"reference_sample_rate_mismatch:{sample_rate}!={reference_sample_rate}")

    # 2. Peak-clipping bounds check.
    peak_ok = peak_dbfs <= float(max_peak_dbfs)
    clip_ok = clipped_ratio <= float(max_clipped_ratio)
    if not peak_ok:
        issues.append(f"peak_dbfs_exceeded:{peak_dbfs:.2f}>{float(max_peak_dbfs):.2f}")
    if not clip_ok:
        issues.append(f"clipping_ratio_exceeded:{clipped_ratio:.6f}>{float(max_clipped_ratio):.6f}")

    # 3. Non-silent energy envelope check.
    rms_ok = rms_dbfs >= float(min_rms_dbfs)
    active_ok = active_window_ratio >= float(min_active_ratio)
    if all_silent:
        issues.append("audio_all_silent")
    if not rms_ok:
        issues.append(f"rms_below_minimum:{rms_dbfs:.2f}<{float(min_rms_dbfs):.2f}")
    if not active_ok:
        issues.append(f"active_ratio_below_minimum:{active_window_ratio:.4f}<{float(min_active_ratio):.4f}")

    ok = len(issues) == 0
    if ok:
        status: ParityStatus = "PASS"
        decision: ParityDecision = "act"
        if mode_normalized == "live" and live_source_confirmed is True:
            verification_status: VerificationStatus = "live_verified"
        else:
            verification_status = "unit_verified"
    else:
        status = "FAIL"
        decision = "hold"
        verification_status = "failed"

    safe_issues = tuple(scrub_local_path(i) for i in issues)
    if ok:
        summary = (
            f"PASS: audio parity ok ({verification_status}, sr={sample_rate}Hz, "
            f"peak={peak_dbfs:.2f}dBFS, rms={rms_dbfs:.2f}dBFS, active={active_window_ratio:.2f})."
        )
    else:
        summary = f"FAIL: audio parity rejected ({', '.join(safe_issues)})."

    checks: dict[str, Any] = {
        "load": {"ok": True},
        "sample_rate_parity": {
            "ok": sr_ok,
            "mode": sr_mode,
            "sample_rate": sample_rate,
            "expected_sample_rate": resolved_expected_sr,
            "reference_sample_rate": reference_sample_rate,
        },
        "peak_clipping": {
            "ok": peak_ok and clip_ok,
            "peak_ok": peak_ok,
            "clip_ok": clip_ok,
            "peak_dbfs": peak_dbfs,
            "max_peak_dbfs": _safe_float(max_peak_dbfs, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
            "clipped_sample_ratio": clipped_ratio,
            "max_clipped_ratio": _safe_float(max_clipped_ratio, precision=6, floor=0.0, ceiling=1.0),
        },
        "energy_envelope": {
            "ok": (not all_silent) and rms_ok and active_ok,
            "not_silent": not all_silent,
            "rms_ok": rms_ok,
            "active_ok": active_ok,
            "rms_dbfs": rms_dbfs,
            "min_rms_dbfs": _safe_float(min_rms_dbfs, floor=_SILENCE_FLOOR_DBFS, ceiling=12.0),
            "active_window_ratio": active_window_ratio,
            "min_active_ratio": _safe_float(min_active_ratio, precision=6, floor=0.0, ceiling=1.0),
            "silence_threshold_dbfs": _safe_float(silence_threshold_dbfs, floor=_SILENCE_FLOOR_DBFS, ceiling=0.0),
            "window_duration_s": _safe_float(window_duration_s, floor=0.0),
        },
    }

    receipt = AudioParityReceipt(
        schema_version=_SCHEMA_VERSION,
        ok=ok,
        status=status,
        decision=decision,
        verification_status=verification_status,
        verification_mode=mode_normalized,
        asset_ref=asset_ref,
        reference_ref=reference_ref,
        sample_rate=sample_rate,
        expected_sample_rate=resolved_expected_sr,
        channels=channels,
        duration_s=duration_s,
        peak_dbfs=peak_dbfs,
        clipped_sample_ratio=clipped_ratio,
        rms_dbfs=rms_dbfs,
        active_window_ratio=active_window_ratio,
        all_silent=all_silent,
        checks=checks,
        issues=safe_issues,
        summary=scrub_local_path(summary),
        latency_ms=_safe_float((time.perf_counter() - t0) * 1000.0, default=0.0, precision=3, floor=0.0),
        timestamp_utc=_utc_now_iso(),
    )
    if receipt_path is not None:
        write_audio_parity_receipt(receipt, receipt_path)
    return receipt


__all__ = [
    "AudioParityReceipt",
    "verify_audio_parity",
    "write_audio_parity_receipt",
]
