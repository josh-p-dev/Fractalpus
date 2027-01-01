"""Fail-closed live visual/audio assertion receipt verifier (AD-2 #7951).

Pure-stdlib verifier for pixel frame SHA-256 assertions, audio waveform
SHA-256 + RMS/peak energy assertions, hosted ``jev-1.16.0`` provenance,
and canonical SHA-256 receipt digests.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

ASSERTION_RECEIPT_SCHEMA = "VisualAudioAssertionReceiptV1"
HOSTED_JEV_MODEL = "jev-1.16.0"
ALLOWED_HONESTY_TIERS = ("unit_verified", "live_verified")

_HEX_DIGITS = frozenset("0123456789abcdef")
_RMS_TOLERANCE = 1e-6


class AssertionVerificationError(ValueError):
    """Raised when a visual/audio assertion or receipt fails fail-closed verification."""


def _require_non_blank_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AssertionVerificationError(f"{field_name} must be a non-empty string")
    return value


def _require_sha256_hex(value: Any, field_name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or not all(ch in _HEX_DIGITS for ch in value)
    ):
        raise AssertionVerificationError(
            f"{field_name} must be a 64-character lowercase hex SHA-256 digest"
        )
    return value


def _require_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssertionVerificationError(f"{field_name} must be an int (not bool)")
    if value < 0:
        raise AssertionVerificationError(f"{field_name} must be non-negative")
    return value


def _require_positive_int(value: Any, field_name: str) -> int:
    parsed = _require_non_negative_int(value, field_name)
    if parsed <= 0:
        raise AssertionVerificationError(f"{field_name} must be positive")
    return parsed


def _require_finite_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AssertionVerificationError(f"{field_name} must be a finite number (not bool)")
    parsed = float(value)
    if not math.isfinite(parsed):
        raise AssertionVerificationError(f"{field_name} must be finite")
    return parsed


def _require_non_negative_float(value: Any, field_name: str) -> float:
    parsed = _require_finite_float(value, field_name)
    if parsed < 0.0:
        raise AssertionVerificationError(f"{field_name} must be non-negative")
    return parsed


@dataclass(frozen=True)
class PixelFrameAssertion:
    """Assertion binding a rendered pixel frame to its SHA-256 digest and dimensions."""

    assertion_id: str
    frame_sha256: str
    expected_frame_sha256: str | None = None
    width: int = 0
    height: int = 0
    timestamp_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "assertion_id": self.assertion_id,
            "frame_sha256": self.frame_sha256,
            "expected_frame_sha256": self.expected_frame_sha256,
            "width": self.width,
            "height": self.height,
            "timestamp_ms": self.timestamp_ms,
        }


@dataclass(frozen=True)
class AudioWaveformAssertion:
    """Assertion binding an audio waveform to its SHA-256 digest and energy bounds."""

    assertion_id: str
    waveform_sha256: str
    rms_energy: float
    peak_amplitude: float
    sample_rate_hz: int
    min_rms_threshold: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "assertion_id": self.assertion_id,
            "waveform_sha256": self.waveform_sha256,
            "rms_energy": self.rms_energy,
            "peak_amplitude": self.peak_amplitude,
            "sample_rate_hz": self.sample_rate_hz,
            "min_rms_threshold": self.min_rms_threshold,
        }


@dataclass(frozen=True)
class HostedJevAssertionProvenance:
    """Provenance record proving assertions used hosted ``jev-1.16.0``."""

    model: str = HOSTED_JEV_MODEL
    execution_mode: str = "hosted"
    request_id: str = ""
    is_local_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "execution_mode": self.execution_mode,
            "request_id": self.request_id,
            "is_local_only": self.is_local_only,
        }


@dataclass(frozen=True)
class VisualAudioAssertionReceipt:
    """Tamper-evident receipt over verified pixel-frame and audio-waveform assertions."""

    schema_version: str
    honesty_tier: str
    visual_assertions: tuple[PixelFrameAssertion, ...]
    audio_assertions: tuple[AudioWaveformAssertion, ...]
    jev_provenance: HostedJevAssertionProvenance
    visual_verified: bool
    audio_verified: bool
    all_verified: bool
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "honesty_tier": self.honesty_tier,
            "visual_assertions": [a.to_dict() for a in self.visual_assertions],
            "audio_assertions": [a.to_dict() for a in self.audio_assertions],
            "jev_provenance": self.jev_provenance.to_dict(),
            "visual_verified": self.visual_verified,
            "audio_verified": self.audio_verified,
            "all_verified": self.all_verified,
            "receipt_digest": self.receipt_digest,
        }


def compute_frame_sha256(frame_bytes: bytes) -> str:
    """Compute lowercase SHA-256 hex digest of raw frame or waveform bytes."""
    if not isinstance(frame_bytes, (bytes, bytearray, memoryview)):
        raise AssertionVerificationError("frame_bytes must be a bytes-like object")
    return hashlib.sha256(frame_bytes).hexdigest()


def compute_pcm_rms_and_peak(
    samples: Sequence[float] | Sequence[int],
) -> tuple[float, float]:
    """Compute ``(rms_energy, peak_amplitude)`` from numeric PCM samples."""
    if isinstance(samples, (str, bytes, bytearray)) or not isinstance(samples, Sequence):
        raise AssertionVerificationError("samples must be a non-empty numeric sequence")
    if len(samples) == 0:
        raise AssertionVerificationError("samples must be non-empty")

    sum_sq = 0.0
    peak = 0.0
    for idx, sample in enumerate(samples):
        val = _require_finite_float(sample, f"samples[{idx}]")
        sum_sq += val * val
        abs_val = abs(val)
        peak = max(peak, abs_val)
    rms = math.sqrt(sum_sq / float(len(samples)))
    return (rms, peak)


def compute_assertion_receipt_digest(payload: dict[str, Any]) -> str:
    """Compute canonical JSON SHA-256 digest excluding ``receipt_digest``."""
    filtered = {k: v for k, v in payload.items() if k != "receipt_digest"}
    canonical = json.dumps(filtered, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _validate_honesty_tier(honesty_tier: Any) -> str:
    if honesty_tier not in ALLOWED_HONESTY_TIERS:
        raise AssertionVerificationError(
            f"honesty_tier must be one of {ALLOWED_HONESTY_TIERS}, got {honesty_tier!r}"
        )
    return str(honesty_tier)


def verify_jev_provenance(
    provenance: HostedJevAssertionProvenance | Mapping[str, Any],
    *,
    honesty_tier: str,
) -> HostedJevAssertionProvenance:
    """Validate hosted ``jev-1.16.0`` provenance invariants."""
    tier = _validate_honesty_tier(honesty_tier)
    if isinstance(provenance, HostedJevAssertionProvenance):
        raw = provenance.to_dict()
    elif isinstance(provenance, Mapping):
        raw = dict(provenance)
    else:
        raise AssertionVerificationError(
            "jev_provenance must be a HostedJevAssertionProvenance or mapping"
        )

    is_local_only = raw.get("is_local_only", False)
    if not isinstance(is_local_only, bool):
        raise AssertionVerificationError("jev_provenance.is_local_only must be a bool")
    if is_local_only:
        raise AssertionVerificationError("jev_provenance.is_local_only must be False")

    model = raw.get("model")
    if model != HOSTED_JEV_MODEL:
        raise AssertionVerificationError(
            f"jev_provenance.model must be {HOSTED_JEV_MODEL!r}, got {model!r}"
        )

    execution_mode = raw.get("execution_mode")
    if execution_mode != "hosted":
        raise AssertionVerificationError(
            f"jev_provenance.execution_mode must be 'hosted', got {execution_mode!r}"
        )

    request_id = raw.get("request_id", "")
    if not isinstance(request_id, str):
        raise AssertionVerificationError("jev_provenance.request_id must be a string")
    if tier == "live_verified" and not request_id.strip():
        raise AssertionVerificationError(
            "jev_provenance.request_id must be non-empty when honesty_tier == 'live_verified'"
        )

    return HostedJevAssertionProvenance(
        model=model,
        execution_mode=execution_mode,
        request_id=request_id,
        is_local_only=False,
    )


def verify_visual_assertion(
    assertion: PixelFrameAssertion | Mapping[str, Any],
    *,
    frame_bytes: bytes | None = None,
) -> PixelFrameAssertion:
    """Validate a pixel frame assertion and optional raw frame bytes."""
    if isinstance(assertion, PixelFrameAssertion):
        raw = assertion.to_dict()
    elif isinstance(assertion, Mapping):
        raw = dict(assertion)
    else:
        raise AssertionVerificationError(
            "visual assertion must be a PixelFrameAssertion or mapping"
        )

    assertion_id = _require_non_blank_str(raw.get("assertion_id"), "visual.assertion_id")
    frame_sha256 = _require_sha256_hex(raw.get("frame_sha256"), "visual.frame_sha256")
    raw_expected = raw.get("expected_frame_sha256")
    expected_frame_sha256 = (
        None
        if raw_expected is None
        else _require_sha256_hex(raw_expected, "visual.expected_frame_sha256")
    )
    width = _require_non_negative_int(raw.get("width", 0), "visual.width")
    height = _require_non_negative_int(raw.get("height", 0), "visual.height")
    timestamp_ms = _require_non_negative_int(raw.get("timestamp_ms", 0), "visual.timestamp_ms")

    if expected_frame_sha256 is not None and frame_sha256 != expected_frame_sha256:
        raise AssertionVerificationError(
            f"visual assertion {assertion_id!r} frame_sha256 does not match expected_frame_sha256"
        )

    if frame_bytes is not None:
        actual_sha256 = compute_frame_sha256(frame_bytes)
        if actual_sha256 != frame_sha256:
            raise AssertionVerificationError(
                f"visual assertion {assertion_id!r} frame_bytes SHA-256 mismatch"
            )

    return PixelFrameAssertion(
        assertion_id=assertion_id,
        frame_sha256=frame_sha256,
        expected_frame_sha256=expected_frame_sha256,
        width=width,
        height=height,
        timestamp_ms=timestamp_ms,
    )


def verify_audio_assertion(
    assertion: AudioWaveformAssertion | Mapping[str, Any],
    *,
    waveform_bytes: bytes | None = None,
    samples: Sequence[float] | None = None,
) -> AudioWaveformAssertion:
    """Validate an audio waveform assertion and optional bytes or PCM samples."""
    if isinstance(assertion, AudioWaveformAssertion):
        raw = assertion.to_dict()
    elif isinstance(assertion, Mapping):
        raw = dict(assertion)
    else:
        raise AssertionVerificationError(
            "audio assertion must be an AudioWaveformAssertion or mapping"
        )

    assertion_id = _require_non_blank_str(raw.get("assertion_id"), "audio.assertion_id")
    waveform_sha256 = _require_sha256_hex(raw.get("waveform_sha256"), "audio.waveform_sha256")
    rms_energy = _require_non_negative_float(raw.get("rms_energy"), "audio.rms_energy")
    peak_amplitude = _require_non_negative_float(raw.get("peak_amplitude"), "audio.peak_amplitude")
    sample_rate_hz = _require_positive_int(raw.get("sample_rate_hz"), "audio.sample_rate_hz")
    min_rms_threshold = _require_non_negative_float(
        raw.get("min_rms_threshold", 0.0), "audio.min_rms_threshold"
    )

    if rms_energy < min_rms_threshold:
        raise AssertionVerificationError(
            f"audio assertion {assertion_id!r} rms_energy {rms_energy} below min_rms_threshold {min_rms_threshold}"
        )

    if waveform_bytes is not None:
        actual_sha256 = compute_frame_sha256(waveform_bytes)
        if actual_sha256 != waveform_sha256:
            raise AssertionVerificationError(
                f"audio assertion {assertion_id!r} waveform_bytes SHA-256 mismatch"
            )

    if samples is not None:
        computed_rms, computed_peak = compute_pcm_rms_and_peak(samples)
        if abs(computed_rms - rms_energy) > _RMS_TOLERANCE:
            raise AssertionVerificationError(
                f"audio assertion {assertion_id!r} rms_energy mismatch against samples"
            )
        if abs(computed_peak - peak_amplitude) > _RMS_TOLERANCE:
            raise AssertionVerificationError(
                f"audio assertion {assertion_id!r} peak_amplitude mismatch against samples"
            )

    return AudioWaveformAssertion(
        assertion_id=assertion_id,
        waveform_sha256=waveform_sha256,
        rms_energy=rms_energy,
        peak_amplitude=peak_amplitude,
        sample_rate_hz=sample_rate_hz,
        min_rms_threshold=min_rms_threshold,
    )


def verify_visual_audio_assertion_receipt(
    receipt_or_dict: VisualAudioAssertionReceipt | Mapping[str, Any],
    *,
    frame_bytes_by_id: Mapping[str, bytes] | None = None,
    waveform_bytes_by_id: Mapping[str, bytes] | None = None,
    samples_by_id: Mapping[str, Sequence[float]] | None = None,
) -> VisualAudioAssertionReceipt:
    """Verify schema, honesty tier, provenance, assertions, and digest (fail-closed)."""
    if isinstance(receipt_or_dict, VisualAudioAssertionReceipt):
        payload = receipt_or_dict.to_dict()
    elif isinstance(receipt_or_dict, Mapping):
        payload = dict(receipt_or_dict)
    else:
        raise AssertionVerificationError(
            "receipt must be a VisualAudioAssertionReceipt or mapping"
        )

    schema_version = payload.get("schema_version")
    if schema_version != ASSERTION_RECEIPT_SCHEMA:
        raise AssertionVerificationError(
            f"schema_version must be {ASSERTION_RECEIPT_SCHEMA!r}, got {schema_version!r}"
        )

    honesty_tier = _validate_honesty_tier(payload.get("honesty_tier"))

    raw_visual = payload.get("visual_assertions")
    raw_audio = payload.get("audio_assertions")
    if not isinstance(raw_visual, (list, tuple)) or not isinstance(raw_audio, (list, tuple)):
        raise AssertionVerificationError(
            "visual_assertions and audio_assertions must be sequences"
        )
    if len(raw_visual) == 0 and len(raw_audio) == 0:
        raise AssertionVerificationError(
            "at least one visual or audio assertion is required"
        )

    jev_provenance = verify_jev_provenance(
        payload.get("jev_provenance"), honesty_tier=honesty_tier
    )

    frame_map = frame_bytes_by_id or {}
    wave_map = waveform_bytes_by_id or {}
    sample_map = samples_by_id or {}

    verified_visual: list[PixelFrameAssertion] = []
    for item in raw_visual:
        item_id = item.assertion_id if isinstance(item, PixelFrameAssertion) else (
            item.get("assertion_id") if isinstance(item, Mapping) else None
        )
        verified_visual.append(
            verify_visual_assertion(item, frame_bytes=frame_map.get(item_id))
        )

    verified_audio: list[AudioWaveformAssertion] = []
    for item in raw_audio:
        item_id = item.assertion_id if isinstance(item, AudioWaveformAssertion) else (
            item.get("assertion_id") if isinstance(item, Mapping) else None
        )
        verified_audio.append(
            verify_audio_assertion(
                item,
                waveform_bytes=wave_map.get(item_id),
                samples=sample_map.get(item_id),
            )
        )

    visual_verified = payload.get("visual_verified")
    audio_verified = payload.get("audio_verified")
    all_verified = payload.get("all_verified")
    if not (
        visual_verified is True and audio_verified is True and all_verified is True
    ):
        raise AssertionVerificationError(
            "receipt verification flags visual_verified, audio_verified, and all_verified must be True"
        )

    recorded_digest = payload.get("receipt_digest")
    expected_digest = compute_assertion_receipt_digest(payload)
    if not isinstance(recorded_digest, str) or recorded_digest != expected_digest:
        raise AssertionVerificationError(
            "receipt_digest does not match canonical assertion receipt digest"
        )

    return VisualAudioAssertionReceipt(
        schema_version=ASSERTION_RECEIPT_SCHEMA,
        honesty_tier=honesty_tier,
        visual_assertions=tuple(verified_visual),
        audio_assertions=tuple(verified_audio),
        jev_provenance=jev_provenance,
        visual_verified=True,
        audio_verified=True,
        all_verified=True,
        receipt_digest=recorded_digest,
    )


def build_visual_audio_assertion_receipt(
    *,
    visual_assertions: Sequence[PixelFrameAssertion | Mapping[str, Any]],
    audio_assertions: Sequence[AudioWaveformAssertion | Mapping[str, Any]],
    jev_provenance: HostedJevAssertionProvenance | Mapping[str, Any],
    honesty_tier: str = "unit_verified",
    frame_bytes_by_id: Mapping[str, bytes] | None = None,
    waveform_bytes_by_id: Mapping[str, bytes] | None = None,
    samples_by_id: Mapping[str, Sequence[float]] | None = None,
) -> VisualAudioAssertionReceipt:
    """Build and verify a tamper-evident ``VisualAudioAssertionReceipt``."""
    tier = _validate_honesty_tier(honesty_tier)
    if len(visual_assertions) == 0 and len(audio_assertions) == 0:
        raise AssertionVerificationError(
            "at least one visual or audio assertion is required"
        )

    provenance = verify_jev_provenance(jev_provenance, honesty_tier=tier)
    frame_map = frame_bytes_by_id or {}
    wave_map = waveform_bytes_by_id or {}
    sample_map = samples_by_id or {}

    verified_visual = tuple(
        verify_visual_assertion(
            item,
            frame_bytes=frame_map.get(
                item.assertion_id
                if isinstance(item, PixelFrameAssertion)
                else (item.get("assertion_id") if isinstance(item, Mapping) else None)
            ),
        )
        for item in visual_assertions
    )
    verified_audio = tuple(
        verify_audio_assertion(
            item,
            waveform_bytes=wave_map.get(
                item.assertion_id
                if isinstance(item, AudioWaveformAssertion)
                else (item.get("assertion_id") if isinstance(item, Mapping) else None)
            ),
            samples=sample_map.get(
                item.assertion_id
                if isinstance(item, AudioWaveformAssertion)
                else (item.get("assertion_id") if isinstance(item, Mapping) else None)
            ),
        )
        for item in audio_assertions
    )

    unsigned_payload: dict[str, Any] = {
        "schema_version": ASSERTION_RECEIPT_SCHEMA,
        "honesty_tier": tier,
        "visual_assertions": [a.to_dict() for a in verified_visual],
        "audio_assertions": [a.to_dict() for a in verified_audio],
        "jev_provenance": provenance.to_dict(),
        "visual_verified": True,
        "audio_verified": True,
        "all_verified": True,
    }
    digest = compute_assertion_receipt_digest(unsigned_payload)

    return VisualAudioAssertionReceipt(
        schema_version=ASSERTION_RECEIPT_SCHEMA,
        honesty_tier=tier,
        visual_assertions=verified_visual,
        audio_assertions=verified_audio,
        jev_provenance=provenance,
        visual_verified=True,
        audio_verified=True,
        all_verified=True,
        receipt_digest=digest,
    )
