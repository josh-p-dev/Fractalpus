"""Pure-stdlib end-to-end rendered pixel and exported audio deliverable auto-verifier.

Fails closed on empty, blank, corrupt, silent, clipped, or low-entropy placeholder
deliverables while enforcing the Hard Privacy Rail and local path scrubbing.
"""

from __future__ import annotations

import math
import struct
import wave
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .pixel_audio_evidence_verifier import (
    compute_sha384_hex,
    verify_media_evidence_receipt,
)
from .types import (
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
    validate_capture_provenance,
)

DeliverableStatus = Literal["PASS", "FAIL", "WARN"]
DELIVERABLE_SCHEMA_VERSION = "1.0"

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_MAX_ENTROPY_SAMPLES = 65_536
_SILENCE_FLOOR_DBFS = -120.0


def _shannon_entropy_bits(values: list[int]) -> float:
    """Compute Shannon entropy in bits per sample for discrete byte values."""
    total = len(values)
    if total <= 1:
        return 0.0
    counts = Counter(values)
    entropy = 0.0
    inv_total = 1.0 / float(total)
    for count in counts.values():
        p = count * inv_total
        if p > 0.0:
            entropy -= p * math.log2(p)
    return round(entropy, 6)


def _decode_png_pixel_stats(data: bytes) -> dict[str, Any]:
    """Decode PNG scanlines with stdlib to compute entropy, luminance, and color stats."""
    from .visual_gate import (
        _PNG_CHANNELS_BY_COLOR_TYPE,
        _relative_luminance,
        _unfilter_scanlines,
    )

    if not data.startswith(_PNG_SIGNATURE):
        raise ValueError("invalid_png_signature")

    pos = len(_PNG_SIGNATURE)
    ihdr: tuple[int, int, int, int, int, int, int] | None = None
    plte_data: bytes | None = None
    idat_parts: list[bytes] = []
    data_len = len(data)
    while pos + 8 <= data_len:
        length = struct.unpack_from(">I", data, pos)[0]
        chunk_type = bytes(data[pos + 4 : pos + 8])
        chunk_start = pos + 8
        chunk_end = chunk_start + length
        next_pos = chunk_end + 4
        if chunk_end > data_len:
            raise ValueError("truncated_png_chunk")
        chunk_data = bytes(data[chunk_start:chunk_end])
        if chunk_type == b"IHDR":
            if length != 13:
                raise ValueError("invalid_png_ihdr_length")
            ihdr = struct.unpack(">IIBBBBB", chunk_data)
        elif chunk_type == b"PLTE":
            plte_data = chunk_data
        elif chunk_type == b"IDAT":
            idat_parts.append(chunk_data)
        elif chunk_type == b"IEND":
            break
        pos = next_pos

    if ihdr is None:
        raise ValueError("missing_png_ihdr")
    if not idat_parts:
        raise ValueError("missing_png_idat")

    width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
    if compression != 0 or filter_method != 0 or interlace != 0:
        raise ValueError("unsupported_png_encoding")
    if color_type not in _PNG_CHANNELS_BY_COLOR_TYPE:
        raise ValueError(f"unsupported_png_color_type_{color_type}")
    if bit_depth not in (8, 16) and color_type != 3:
        raise ValueError(f"unsupported_png_bit_depth_{bit_depth}")

    channels = _PNG_CHANNELS_BY_COLOR_TYPE[color_type]
    bits_per_pixel = channels * bit_depth
    stride = (width * bits_per_pixel + 7) // 8
    bpp = channels * (bit_depth // 8) if bit_depth >= 8 else 1
    raw = zlib.decompress(b"".join(idat_parts))
    pixels = _unfilter_scanlines(raw, height, stride, bpp)

    palette: list[tuple[int, int, int]] | None = None
    if color_type == 3:
        if not plte_data or len(plte_data) % 3 != 0:
            raise ValueError("invalid_png_plte")
        palette = [
            (plte_data[i], plte_data[i + 1], plte_data[i + 2])
            for i in range(0, len(plte_data), 3)
        ]

    total_pixels = width * height
    step = max(1, int(math.sqrt(total_pixels / _MAX_ENTROPY_SAMPLES))) if total_pixels > _MAX_ENTROPY_SAMPLES else 1
    channel_samples: list[int] = []
    luminances: list[float] = []
    color_counts: Counter[tuple[int, int, int]] = Counter()
    max_val = 65535.0 if bit_depth == 16 else 255.0

    for y in range(0, height, step):
        row_off = y * stride
        for x in range(0, width, step):
            if color_type == 3 and palette is not None:
                idx = pixels[row_off + x * bpp] if bit_depth == 8 else 0
                if idx >= len(palette):
                    raise ValueError("invalid_png_palette_index")
                ri, gi, bi = palette[idx]
                channel_samples.extend((ri, gi, bi))
                color_counts[(ri, gi, bi)] += 1
                luminances.append(_relative_luminance(ri / 255.0, gi / 255.0, bi / 255.0))
                continue

            px_off = row_off + x * bpp
            if bit_depth == 16:
                vals = struct.unpack_from(f">{channels}H", pixels, px_off)
                norm = tuple(v / max_val for v in vals)
                bvals = tuple(v >> 8 for v in vals)
            else:
                vals = tuple(pixels[px_off + c] for c in range(channels))
                norm = tuple(v / max_val for v in vals)
                bvals = vals

            if color_type == 0:
                ri = gi = bi = bvals[0]
                channel_samples.append(ri)
                luminances.append(_relative_luminance(norm[0], norm[0], norm[0]))
            elif color_type == 2:
                ri, gi, bi = bvals[0], bvals[1], bvals[2]
                channel_samples.extend((ri, gi, bi))
                luminances.append(_relative_luminance(norm[0], norm[1], norm[2]))
            elif color_type == 4:
                ri = gi = bi = bvals[0]
                channel_samples.append(ri)
                alpha = norm[1]
                g = norm[0] * alpha + (1.0 - alpha)
                luminances.append(_relative_luminance(g, g, g))
            else:
                ri, gi, bi = bvals[0], bvals[1], bvals[2]
                channel_samples.extend((ri, gi, bi))
                alpha = norm[3]
                r = norm[0] * alpha + (1.0 - alpha)
                g = norm[1] * alpha + (1.0 - alpha)
                b = norm[2] * alpha + (1.0 - alpha)
                luminances.append(_relative_luminance(r, g, b))
            color_counts[(ri, gi, bi)] += 1

    if not luminances:
        raise ValueError("empty_png_pixels")

    lum_min = min(luminances)
    lum_max = max(luminances)
    lum_mean = sum(luminances) / float(len(luminances))
    lum_var = sum((lum - lum_mean) ** 2 for lum in luminances) / float(len(luminances))
    lum_stddev = math.sqrt(max(0.0, lum_var))
    dominant_count = color_counts.most_common(1)[0][1]
    non_blank_fraction = 1.0 - (float(dominant_count) / float(len(luminances)))

    return {
        "dimensions": (int(width), int(height)),
        "luminance_min": round(lum_min, 6),
        "luminance_max": round(lum_max, 6),
        "luminance_mean": round(lum_mean, 6),
        "luminance_stddev": round(lum_stddev, 6),
        "shannon_entropy_bits": _shannon_entropy_bits(channel_samples),
        "non_blank_pixel_fraction": round(non_blank_fraction, 6),
        "unique_color_count": len(color_counts),
        "sampled_pixels": len(luminances),
    }


@dataclass(frozen=True)
class PixelDeliverableResult:
    """Structured verdict envelope for rendered PNG pixel deliverable verification."""

    status: DeliverableStatus
    ok: bool
    asset_ref: str
    byte_size: int
    dimensions: tuple[int, int] | None
    luminance_min: float | None
    luminance_max: float | None
    luminance_mean: float | None
    luminance_stddev: float | None
    shannon_entropy_bits: float | None
    non_blank_pixel_fraction: float | None
    unique_color_count: int | None
    frame_diff_changed_ratio: float | None
    frame_diff_mean_abs_diff: float | None
    metrics: dict[str, Any]
    failure_reasons: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "ok": self.ok,
                "asset_ref": self.asset_ref,
                "byte_size": self.byte_size,
                "dimensions": list(self.dimensions) if self.dimensions is not None else None,
                "luminance_min": self.luminance_min,
                "luminance_max": self.luminance_max,
                "luminance_mean": self.luminance_mean,
                "luminance_stddev": self.luminance_stddev,
                "shannon_entropy_bits": self.shannon_entropy_bits,
                "non_blank_pixel_fraction": self.non_blank_pixel_fraction,
                "unique_color_count": self.unique_color_count,
                "frame_diff_changed_ratio": self.frame_diff_changed_ratio,
                "frame_diff_mean_abs_diff": self.frame_diff_mean_abs_diff,
                "metrics": dict(self.metrics),
                "failure_reasons": list(self.failure_reasons),
                "summary": self.summary,
            }
        )


@dataclass(frozen=True)
class AudioDeliverableResult:
    """Structured verdict envelope for WAV/exported audio deliverable verification."""

    status: DeliverableStatus
    ok: bool
    asset_ref: str
    byte_size: int
    duration_s: float
    sample_rate: int | None
    channels: int | None
    rms_dbfs: float | None
    peak_dbfs: float | None
    clipped_sample_ratio: float | None
    clipped_sample_count: int | None
    leading_silence_s: float | None
    overall_silence_ratio: float | None
    metrics: dict[str, Any]
    failure_reasons: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "status": self.status,
                "ok": self.ok,
                "asset_ref": self.asset_ref,
                "byte_size": self.byte_size,
                "duration_s": self.duration_s,
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "rms_dbfs": self.rms_dbfs,
                "peak_dbfs": self.peak_dbfs,
                "clipped_sample_ratio": self.clipped_sample_ratio,
                "clipped_sample_count": self.clipped_sample_count,
                "leading_silence_s": self.leading_silence_s,
                "overall_silence_ratio": self.overall_silence_ratio,
                "metrics": dict(self.metrics),
                "failure_reasons": list(self.failure_reasons),
                "summary": self.summary,
            }
        )


@dataclass(frozen=True)
class DeliverableVerificationReceipt:
    """Combined pixel + audio deliverable verification receipt."""

    status: DeliverableStatus
    ok: bool
    provenance: str
    pixel: PixelDeliverableResult | None
    audio: AudioDeliverableResult | None
    metrics: dict[str, Any]
    failure_reasons: tuple[str, ...]
    asset_refs: tuple[str, ...]
    summary: str
    schema_version: str = DELIVERABLE_SCHEMA_VERSION
    evidence_sha384: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "schema_version": self.schema_version,
                "status": self.status,
                "ok": self.ok,
                "provenance": self.provenance,
                "pixel": self.pixel.to_dict() if self.pixel is not None else None,
                "audio": self.audio.to_dict() if self.audio is not None else None,
                "metrics": dict(self.metrics),
                "failure_reasons": list(self.failure_reasons),
                "asset_refs": list(self.asset_refs),
                "summary": self.summary,
                "evidence_sha384": self.evidence_sha384,
            }
        )


def _pixel_fail(
    *,
    asset_ref: str,
    byte_size: int,
    reasons: list[str],
    summary: str,
    metrics: dict[str, Any] | None = None,
) -> PixelDeliverableResult:
    safe_reasons = tuple(scrub_local_path(r) for r in reasons)
    return PixelDeliverableResult(
        status="FAIL",
        ok=False,
        asset_ref=scrub_local_path(asset_ref),
        byte_size=byte_size,
        dimensions=None,
        luminance_min=None,
        luminance_max=None,
        luminance_mean=None,
        luminance_stddev=None,
        shannon_entropy_bits=None,
        non_blank_pixel_fraction=None,
        unique_color_count=None,
        frame_diff_changed_ratio=None,
        frame_diff_mean_abs_diff=None,
        metrics=scrub_value(metrics or {"byte_size": byte_size}),
        failure_reasons=safe_reasons,
        summary=scrub_local_path(summary),
    )


def verify_pixel_deliverable_bytes(
    data: bytes,
    *,
    asset_ref: str = "<memory.png>",
    reference_bytes: bytes | None = None,
    min_width: int = 16,
    min_height: int = 16,
    min_entropy_bits: float = 0.5,
    min_non_blank_fraction: float = 0.02,
    min_unique_colors: int = 2,
    min_luminance_stddev: float = 0.01,
    min_contrast_ratio: float = 1.1,
    min_variance: float = 1e-4,
    min_frame_diff_ratio: float = 0.01,
    min_frame_diff_mad: float = 0.01,
) -> PixelDeliverableResult:
    """Verify rendered PNG bytes and fail closed on empty/blank/corrupt/placeholder frames."""
    from .visual_gate import compute_frame_diff_metrics, inspect_png_bytes

    safe_ref = scrub_local_path(asset_ref)
    if not isinstance(data, (bytes, bytearray)):
        return _pixel_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=["invalid_pixel_payload_type"],
            summary="FAIL: pixel deliverable payload must be bytes.",
        )

    raw = bytes(data)
    byte_size = len(raw)
    if byte_size == 0:
        return _pixel_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=["empty_pixel_deliverable"],
            summary=f"FAIL: pixel deliverable is empty ({safe_ref}).",
        )

    base = inspect_png_bytes(
        raw,
        min_width=min_width,
        min_height=min_height,
        min_contrast_ratio=min_contrast_ratio,
        min_variance=min_variance,
    )
    reasons: list[str] = list(base.get("issues") or [])
    stats: dict[str, Any] | None = None
    try:
        stats = _decode_png_pixel_stats(raw)
    except (ValueError, zlib.error, struct.error, IndexError) as exc:
        detail = scrub_local_path(str(exc)) or type(exc).__name__
        if detail not in reasons:
            reasons.append(f"png_decode_error:{detail}")

    if stats is None:
        return _pixel_fail(
            asset_ref=safe_ref,
            byte_size=byte_size,
            reasons=reasons or ["corrupt_png_deliverable"],
            summary=f"FAIL: pixel deliverable decode failed ({', '.join(reasons)}).",
            metrics={"byte_size": byte_size, "base_checks": base.get("checks", {})},
        )

    lum_min = float(stats["luminance_min"])
    lum_max = float(stats["luminance_max"])
    lum_mean = float(stats["luminance_mean"])
    lum_stddev = float(stats["luminance_stddev"])
    entropy = float(stats["shannon_entropy_bits"])
    non_blank_frac = float(stats["non_blank_pixel_fraction"])
    unique_colors = int(stats["unique_color_count"])
    dimensions: tuple[int, int] = stats["dimensions"]

    if unique_colors < min_unique_colors:
        reasons.append(f"unique_colors_below_minimum:{unique_colors}<{min_unique_colors}")
    if non_blank_frac < min_non_blank_fraction:
        reasons.append(
            f"non_blank_fraction_below_minimum:{non_blank_frac:.4f}<{min_non_blank_fraction:.4f}"
        )
    if entropy < min_entropy_bits:
        reasons.append(f"shannon_entropy_below_minimum:{entropy:.4f}<{min_entropy_bits:.4f}")
    if lum_stddev < min_luminance_stddev:
        reasons.append(
            f"luminance_stddev_below_minimum:{lum_stddev:.4f}<{min_luminance_stddev:.4f}"
        )

    diff_changed: float | None = None
    diff_mad: float | None = None
    if reference_bytes is not None:
        diff = compute_frame_diff_metrics(
            reference_bytes,
            raw,
            min_changed_ratio=min_frame_diff_ratio,
            min_mean_abs_diff=min_frame_diff_mad,
            min_variance=min_variance,
        )
        diff_changed = diff.get("changed_pixel_ratio")
        diff_mad = diff.get("mean_abs_diff")
        if not diff.get("ok"):
            for issue in diff.get("issues") or ():
                reasons.append(f"frame_diff:{issue}")

    safe_reasons = tuple(dict.fromkeys(scrub_local_path(r) for r in reasons))
    ok = len(safe_reasons) == 0
    status: DeliverableStatus = "PASS" if ok else "FAIL"
    metrics: dict[str, Any] = {
        "byte_size": byte_size,
        "dimensions": list(dimensions),
        "luminance_min": lum_min,
        "luminance_max": lum_max,
        "luminance_mean": lum_mean,
        "luminance_stddev": lum_stddev,
        "shannon_entropy_bits": entropy,
        "non_blank_pixel_fraction": non_blank_frac,
        "unique_color_count": unique_colors,
        "sampled_pixels": stats["sampled_pixels"],
        "contrast_ratio": base.get("contrast_ratio"),
        "frame_diff_changed_ratio": diff_changed,
        "frame_diff_mean_abs_diff": diff_mad,
    }
    summary = (
        f"PASS: pixel deliverable verified ({safe_ref}, {dimensions[0]}x{dimensions[1]}, "
        f"entropy={entropy:.3f}b, colors={unique_colors})."
        if ok
        else f"FAIL: pixel deliverable rejected ({', '.join(safe_reasons)})."
    )
    return PixelDeliverableResult(
        status=status,
        ok=ok,
        asset_ref=safe_ref,
        byte_size=byte_size,
        dimensions=dimensions,
        luminance_min=lum_min,
        luminance_max=lum_max,
        luminance_mean=lum_mean,
        luminance_stddev=lum_stddev,
        shannon_entropy_bits=entropy,
        non_blank_pixel_fraction=non_blank_frac,
        unique_color_count=unique_colors,
        frame_diff_changed_ratio=diff_changed,
        frame_diff_mean_abs_diff=diff_mad,
        metrics=scrub_value(metrics),
        failure_reasons=safe_reasons,
        summary=scrub_local_path(summary),
    )


def verify_pixel_deliverable(
    path: str | Path,
    *,
    reference_frame: str | Path | bytes | None = None,
    **kwargs: Any,
) -> PixelDeliverableResult:
    """Verify a PNG deliverable file on disk after enforcing the Hard Privacy Rail."""
    assert_privacy_safe_path(path)
    safe_ref = scrub_local_path(str(path))
    file_path = Path(path)
    if not file_path.is_file():
        return _pixel_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=["pixel_file_not_found"],
            summary=f"FAIL: pixel deliverable not found ({safe_ref}).",
        )
    try:
        data = file_path.read_bytes()
    except OSError as exc:
        err = scrub_local_path(str(exc)) or type(exc).__name__
        return _pixel_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=[f"pixel_read_error:{err}"],
            summary=f"FAIL: unable to read pixel deliverable ({err}).",
        )

    ref_bytes: bytes | None = None
    if isinstance(reference_frame, (bytes, bytearray)):
        ref_bytes = bytes(reference_frame)
    elif reference_frame is not None:
        assert_privacy_safe_path(reference_frame)
        ref_path = Path(reference_frame)
        if not ref_path.is_file():
            return _pixel_fail(
                asset_ref=safe_ref,
                byte_size=len(data),
                reasons=["reference_frame_not_found"],
                summary="FAIL: reference frame for pixel diff was not found.",
            )
        ref_bytes = ref_path.read_bytes()

    return verify_pixel_deliverable_bytes(
        data,
        asset_ref=safe_ref,
        reference_bytes=ref_bytes,
        **kwargs,
    )


def _audio_fail(
    *,
    asset_ref: str,
    byte_size: int,
    reasons: list[str],
    summary: str,
    metrics: dict[str, Any] | None = None,
) -> AudioDeliverableResult:
    safe_reasons = tuple(scrub_local_path(r) for r in reasons)
    return AudioDeliverableResult(
        status="FAIL",
        ok=False,
        asset_ref=scrub_local_path(asset_ref),
        byte_size=byte_size,
        duration_s=0.0,
        sample_rate=None,
        channels=None,
        rms_dbfs=None,
        peak_dbfs=None,
        clipped_sample_ratio=None,
        clipped_sample_count=None,
        leading_silence_s=None,
        overall_silence_ratio=None,
        metrics=scrub_value(metrics or {"byte_size": byte_size}),
        failure_reasons=safe_reasons,
        summary=scrub_local_path(summary),
    )


def verify_audio_deliverable(
    path: str | Path,
    *,
    min_duration_s: float = 0.05,
    silence_threshold_dbfs: float = -45.0,
    min_rms_dbfs: float = -40.0,
    max_clipped_ratio: float = 0.001,
    max_overall_silence_ratio: float = 0.95,
    max_leading_silence_s: float | None = None,
) -> AudioDeliverableResult:
    """Verify a WAV/exported audio deliverable and fail closed on empty/silent/clipped output."""
    from .audio_gate import _analyze_wav_stdlib, _safe_float

    assert_privacy_safe_path(path)
    safe_ref = scrub_local_path(str(path))
    audio_path = Path(path)
    if not audio_path.is_file():
        return _audio_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=["audio_file_not_found"],
            summary=f"FAIL: audio deliverable not found ({safe_ref}).",
        )

    try:
        byte_size = int(audio_path.stat().st_size)
    except OSError as exc:
        err = scrub_local_path(str(exc)) or type(exc).__name__
        return _audio_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=[f"audio_stat_error:{err}"],
            summary=f"FAIL: unable to stat audio deliverable ({err}).",
        )

    if byte_size == 0:
        return _audio_fail(
            asset_ref=safe_ref,
            byte_size=0,
            reasons=["empty_audio_deliverable"],
            summary=f"FAIL: audio deliverable is empty ({safe_ref}).",
        )

    try:
        analyzed = _analyze_wav_stdlib(audio_path, silence_threshold_dbfs=silence_threshold_dbfs)
    except (OSError, wave.Error, EOFError, ValueError, struct.error) as exc:
        detail = scrub_local_path(str(exc)) or type(exc).__name__
        return _audio_fail(
            asset_ref=safe_ref,
            byte_size=byte_size,
            reasons=[f"audio_decode_error:{detail}"],
            summary=f"FAIL: audio deliverable decode failed ({detail}).",
        )

    duration_s = float(analyzed["duration_s"])
    sample_rate = int(analyzed["sample_rate"]) if analyzed.get("sample_rate") else None
    channels = int(analyzed["channels"]) if analyzed.get("channels") else None
    rms_dbfs = float(analyzed["rms_dbfs"])
    peak_dbfs = float(analyzed["peak_dbfs"])
    clipped_ratio = float(analyzed["clipped_sample_ratio"])
    active_ratio = float(analyzed["active_window_ratio"])
    overall_silence_ratio = _safe_float(1.0 - active_ratio, default=1.0, precision=6, floor=0.0, ceiling=1.0)
    all_silent = bool(analyzed["all_silent"])

    total_samples = round(duration_s * (sample_rate or 0) * (channels or 0))
    clipped_count = round(clipped_ratio * total_samples) if total_samples > 0 else 0

    leading_silence_s = 0.0
    for gap in analyzed.get("silence_gaps") or ():
        if gap.get("position") == "leading":
            leading_silence_s = _safe_float(gap.get("duration_s", 0.0), default=0.0, floor=0.0)
            break

    reasons: list[str] = []
    if duration_s <= 0.0:
        reasons.append("audio_zero_duration")
    elif duration_s < min_duration_s:
        reasons.append(f"duration_below_minimum:{duration_s:.4f}<{min_duration_s:.4f}")
    if all_silent:
        reasons.append("audio_all_silent")
    if rms_dbfs < min_rms_dbfs:
        reasons.append(f"rms_below_minimum:{rms_dbfs:.2f}<{min_rms_dbfs:.2f}")
    if clipped_ratio > max_clipped_ratio:
        reasons.append(f"clipping_ratio_exceeded:{clipped_ratio:.6f}>{max_clipped_ratio:.6f}")
    if overall_silence_ratio > max_overall_silence_ratio:
        reasons.append(
            f"silence_ratio_exceeded:{overall_silence_ratio:.4f}>{max_overall_silence_ratio:.4f}"
        )
    if max_leading_silence_s is not None and leading_silence_s > max_leading_silence_s:
        reasons.append(
            f"leading_silence_exceeded:{leading_silence_s:.4f}>{max_leading_silence_s:.4f}"
        )

    safe_reasons = tuple(dict.fromkeys(scrub_local_path(r) for r in reasons))
    ok = len(safe_reasons) == 0
    status: DeliverableStatus = "PASS" if ok else "FAIL"
    metrics: dict[str, Any] = {
        "byte_size": byte_size,
        "duration_s": duration_s,
        "sample_rate": sample_rate,
        "channels": channels,
        "rms_dbfs": rms_dbfs,
        "peak_dbfs": peak_dbfs,
        "clipped_sample_ratio": clipped_ratio,
        "clipped_sample_count": clipped_count,
        "leading_silence_s": leading_silence_s,
        "overall_silence_ratio": overall_silence_ratio,
        "all_silent": all_silent,
        "integrated_lufs": analyzed.get("integrated_lufs", _SILENCE_FLOOR_DBFS),
    }
    summary = (
        f"PASS: audio deliverable verified ({safe_ref}, dur={duration_s:.2f}s, "
        f"rms={rms_dbfs:.2f}dBFS, peak={peak_dbfs:.2f}dBFS)."
        if ok
        else f"FAIL: audio deliverable rejected ({', '.join(safe_reasons)})."
    )
    return AudioDeliverableResult(
        status=status,
        ok=ok,
        asset_ref=safe_ref,
        byte_size=byte_size,
        duration_s=duration_s,
        sample_rate=sample_rate,
        channels=channels,
        rms_dbfs=rms_dbfs,
        peak_dbfs=peak_dbfs,
        clipped_sample_ratio=clipped_ratio,
        clipped_sample_count=clipped_count,
        leading_silence_s=leading_silence_s,
        overall_silence_ratio=overall_silence_ratio,
        metrics=scrub_value(metrics),
        failure_reasons=safe_reasons,
        summary=scrub_local_path(summary),
    )


def verify_deliverable_pair(
    *,
    pixel: str | Path | bytes | None = None,
    audio: str | Path | None = None,
    reference_frame: str | Path | bytes | None = None,
    provenance: str = "synthetic_render",
    pixel_kwargs: dict[str, Any] | None = None,
    audio_kwargs: dict[str, Any] | None = None,
) -> DeliverableVerificationReceipt:
    """Combine pixel and audio deliverable verification into a single receipt."""
    prov = validate_capture_provenance(provenance)
    px_res: PixelDeliverableResult | None = None
    au_res: AudioDeliverableResult | None = None
    reasons: list[str] = []
    refs: list[str] = []
    metrics: dict[str, Any] = {}

    if pixel is not None:
        if isinstance(pixel, (bytes, bytearray)):
            px_res = verify_pixel_deliverable_bytes(
                bytes(pixel),
                reference_bytes=bytes(reference_frame) if isinstance(reference_frame, (bytes, bytearray)) else None,
                **(pixel_kwargs or {}),
            )
        else:
            px_res = verify_pixel_deliverable(
                pixel,
                reference_frame=reference_frame,
                **(pixel_kwargs or {}),
            )
        refs.append(px_res.asset_ref)
        metrics["pixel"] = dict(px_res.metrics)
        reasons.extend(f"pixel:{r}" for r in px_res.failure_reasons)

    if audio is not None:
        au_res = verify_audio_deliverable(audio, **(audio_kwargs or {}))
        refs.append(au_res.asset_ref)
        metrics["audio"] = dict(au_res.metrics)
        reasons.extend(f"audio:{r}" for r in au_res.failure_reasons)

    if px_res is None and au_res is None:
        reasons.append("no_deliverables_provided")

    statuses = [r.status for r in (px_res, au_res) if r is not None]
    if not statuses or "FAIL" in statuses:
        status: DeliverableStatus = "FAIL"
        ok = False
    elif "WARN" in statuses:
        status = "WARN"
        ok = True
    else:
        status = "PASS"
        ok = True

    safe_reasons = tuple(scrub_local_path(r) for r in reasons)
    evidence_parts: list[bytes] = []
    if pixel is not None:
        if isinstance(pixel, (bytes, bytearray)):
            evidence_parts.append(bytes(pixel))
        else:
            px_path = Path(pixel)
            if px_path.is_file():
                try:
                    evidence_parts.append(px_path.read_bytes())
                except OSError:
                    pass
    if audio is not None:
        au_path = Path(audio)
        if au_path.is_file():
            try:
                evidence_parts.append(au_path.read_bytes())
            except OSError:
                pass
    evidence_sha384 = compute_sha384_hex(b"".join(evidence_parts)) if evidence_parts else None

    summary = (
        f"PASS: deliverable pair verified ({', '.join(refs)})."
        if ok and status == "PASS"
        else f"{status}: deliverable verification ({', '.join(safe_reasons)})."
    )
    return DeliverableVerificationReceipt(
        status=status,
        ok=ok,
        provenance=prov,
        pixel=px_res,
        audio=au_res,
        metrics=scrub_value(metrics),
        failure_reasons=safe_reasons,
        asset_refs=tuple(scrub_local_path(r) for r in refs),
        summary=scrub_local_path(summary),
        evidence_sha384=evidence_sha384,
    )


__all__ = [
    "DELIVERABLE_SCHEMA_VERSION",
    "AudioDeliverableResult",
    "DeliverableStatus",
    "DeliverableVerificationReceipt",
    "PixelDeliverableResult",
    "verify_audio_deliverable",
    "verify_deliverable_pair",
    "verify_media_evidence_receipt",
    "verify_pixel_deliverable",
    "verify_pixel_deliverable_bytes",
]
