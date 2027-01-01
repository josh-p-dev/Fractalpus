"""Live Pixel + WASAPI Audio Verification Harness for multi-seat Windows desktop sessions.

Pure Python 3.10+ stdlib (``python -I`` safe). Enforces Canon Law 1 (read-only
perception, zero hollowing shortcuts or fake mock receipts), Honesty Ladder
fail-closed semantics when live capture is claimed without live evidence, and
strict privacy scrubbing via ``fractalpus.multimodal_qa.types``.
"""

from __future__ import annotations

import hashlib
import math
import struct
import wave
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.multimodal_qa.types import (
    QADecision,
    QAStatus,
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
)

HARNESS_SCHEMA_VERSION = "1.0"
_LIVE_FRAME_PROVENANCES: frozenset[str] = frozenset({"wgc_pixels", "dxgi_pixels", "live_capture"})
_LIVE_AUDIO_PROVENANCES: frozenset[str] = frozenset({"wasapi_loopback", "wasapi_capture", "live_audio"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class SeatCaptureInput:
    """Capture inputs for a single seat in a multi-seat desktop session."""

    seat_id: str
    before_frame_path: str | Path | None = None
    after_frame_path: str | Path | None = None
    before_audio_path: str | Path | None = None
    after_audio_path: str | Path | None = None
    frame_provenance: str = "synthetic_render"
    audio_provenance: str = "synthetic_render"
    min_frame_delta_ratio: float = 0.0
    min_audio_rms_delta: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "seat_id": self.seat_id,
                "before_frame_path": scrub_local_path(str(self.before_frame_path))
                if self.before_frame_path is not None
                else None,
                "after_frame_path": scrub_local_path(str(self.after_frame_path))
                if self.after_frame_path is not None
                else None,
                "before_audio_path": scrub_local_path(str(self.before_audio_path))
                if self.before_audio_path is not None
                else None,
                "after_audio_path": scrub_local_path(str(self.after_audio_path))
                if self.after_audio_path is not None
                else None,
                "frame_provenance": self.frame_provenance,
                "audio_provenance": self.audio_provenance,
                "min_frame_delta_ratio": float(self.min_frame_delta_ratio),
                "min_audio_rms_delta": float(self.min_audio_rms_delta),
                "metadata": dict(self.metadata),
            }
        )


@dataclass(frozen=True)
class FrameDeltaReceipt:
    """Verifiable byte/pixel delta receipt between two captured frames."""

    seat_id: str
    status: QAStatus
    decision: QADecision
    provenance: str
    is_live: bool
    before_sha256: str | None
    after_sha256: str | None
    byte_delta_ratio: float | None
    before_size_bytes: int | None
    after_size_bytes: int | None
    changed: bool
    issues: tuple[str, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "seat_id": self.seat_id,
                "status": self.status,
                "decision": self.decision,
                "provenance": self.provenance,
                "is_live": bool(self.is_live),
                "before_sha256": self.before_sha256,
                "after_sha256": self.after_sha256,
                "byte_delta_ratio": self.byte_delta_ratio,
                "before_size_bytes": self.before_size_bytes,
                "after_size_bytes": self.after_size_bytes,
                "changed": bool(self.changed),
                "issues": list(self.issues),
                "summary": self.summary,
            }
        )


@dataclass(frozen=True)
class WasapiAudioDeltaReceipt:
    """Verifiable WAV/PCM RMS and hash delta receipt for WASAPI audio capture."""

    seat_id: str
    status: QAStatus
    decision: QADecision
    provenance: str
    is_live: bool
    before_sha256: str | None
    after_sha256: str | None
    before_rms: float | None
    after_rms: float | None
    rms_delta: float | None
    sample_rate: int | None
    channels: int | None
    changed: bool
    issues: tuple[str, ...] = ()
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "seat_id": self.seat_id,
                "status": self.status,
                "decision": self.decision,
                "provenance": self.provenance,
                "is_live": bool(self.is_live),
                "before_sha256": self.before_sha256,
                "after_sha256": self.after_sha256,
                "before_rms": self.before_rms,
                "after_rms": self.after_rms,
                "rms_delta": self.rms_delta,
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "changed": bool(self.changed),
                "issues": list(self.issues),
                "summary": self.summary,
            }
        )


@dataclass(frozen=True)
class MultiSeatLiveVerificationReceipt:
    """Aggregated multi-seat live pixel + WASAPI audio verification receipt."""

    status: QAStatus
    decision: QADecision
    require_live: bool
    seat_count: int
    frame_receipts: tuple[FrameDeltaReceipt, ...]
    audio_receipts: tuple[WasapiAudioDeltaReceipt, ...]
    issues: tuple[str, ...]
    summary: str
    timestamp_utc: str
    schema_version: str = HARNESS_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return scrub_value(
            {
                "schema_version": self.schema_version,
                "status": self.status,
                "decision": self.decision,
                "require_live": bool(self.require_live),
                "seat_count": self.seat_count,
                "frame_receipts": [r.to_dict() for r in self.frame_receipts],
                "audio_receipts": [r.to_dict() for r in self.audio_receipts],
                "issues": list(self.issues),
                "summary": self.summary,
                "timestamp_utc": self.timestamp_utc,
            }
        )


def _compute_byte_delta_ratio(before_bytes: bytes, after_bytes: bytes) -> float:
    max_len = max(len(before_bytes), len(after_bytes))
    if max_len == 0:
        return 0.0
    min_len = min(len(before_bytes), len(after_bytes))
    diff_count = abs(len(before_bytes) - len(after_bytes))
    for i in range(min_len):
        if before_bytes[i] != after_bytes[i]:
            diff_count += 1
    return diff_count / float(max_len)


def _read_wav_rms(path: Path) -> tuple[float, int, int]:
    """Read a WAV file using stdlib ``wave`` and return ``(rms_normalized, sample_rate, channels)``."""
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if not raw or nframes == 0 or channels == 0:
        return 0.0, sample_rate, channels

    if sampwidth == 1:
        samples = [((b - 128) / 128.0) for b in raw]
    elif sampwidth == 2:
        count = len(raw) // 2
        ints = struct.unpack(f"<{count}h", raw[: count * 2])
        samples = [v / 32768.0 for v in ints]
    elif sampwidth == 4:
        count = len(raw) // 4
        ints = struct.unpack(f"<{count}i", raw[: count * 4])
        samples = [v / 2147483648.0 for v in ints]
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if not samples:
        return 0.0, sample_rate, channels
    mean_sq = sum(s * s for s in samples) / float(len(samples))
    return math.sqrt(mean_sq), sample_rate, channels


def _evaluate_frame_delta(seat: SeatCaptureInput, *, require_live: bool) -> FrameDeltaReceipt:
    is_live = seat.frame_provenance in _LIVE_FRAME_PROVENANCES
    issues: list[str] = []

    if seat.before_frame_path is None or seat.after_frame_path is None:
        msg = f"seat={seat.seat_id}: missing before/after frame capture path"
        issues.append(msg)
        return FrameDeltaReceipt(
            seat_id=seat.seat_id,
            status="HOLD",
            decision="hold",
            provenance=seat.frame_provenance,
            is_live=is_live,
            before_sha256=None,
            after_sha256=None,
            byte_delta_ratio=None,
            before_size_bytes=None,
            after_size_bytes=None,
            changed=False,
            issues=tuple(issues),
            summary=msg,
        )

    assert_privacy_safe_path(seat.before_frame_path)
    assert_privacy_safe_path(seat.after_frame_path)

    before_path = Path(seat.before_frame_path)
    after_path = Path(seat.after_frame_path)

    if not before_path.is_file() or not after_path.is_file():
        msg = f"seat={seat.seat_id}: frame capture file not found on disk"
        issues.append(msg)
        return FrameDeltaReceipt(
            seat_id=seat.seat_id,
            status="HOLD",
            decision="hold",
            provenance=seat.frame_provenance,
            is_live=is_live,
            before_sha256=None,
            after_sha256=None,
            byte_delta_ratio=None,
            before_size_bytes=None,
            after_size_bytes=None,
            changed=False,
            issues=tuple(issues),
            summary=msg,
        )

    if require_live and not is_live:
        msg = (
            f"seat={seat.seat_id}: require_live=True but frame_provenance="
            f"{seat.frame_provenance!r} is not live"
        )
        issues.append(msg)

    before_bytes = before_path.read_bytes()
    after_bytes = after_path.read_bytes()
    before_sha = _sha256_bytes(before_bytes)
    after_sha = _sha256_bytes(after_bytes)
    delta_ratio = _compute_byte_delta_ratio(before_bytes, after_bytes)
    changed = before_sha != after_sha

    if delta_ratio < seat.min_frame_delta_ratio:
        issues.append(
            f"seat={seat.seat_id}: frame delta ratio {delta_ratio:.6f} < "
            f"min {seat.min_frame_delta_ratio:.6f}"
        )

    if issues:
        status: QAStatus = "HOLD" if (require_live and not is_live) else "FAIL"
        decision: QADecision = "hold"
        return FrameDeltaReceipt(
            seat_id=seat.seat_id,
            status=status,
            decision=decision,
            provenance=seat.frame_provenance,
            is_live=is_live,
            before_sha256=before_sha,
            after_sha256=after_sha,
            byte_delta_ratio=round(delta_ratio, 6),
            before_size_bytes=len(before_bytes),
            after_size_bytes=len(after_bytes),
            changed=changed,
            issues=tuple(issues),
            summary="; ".join(issues),
        )

    return FrameDeltaReceipt(
        seat_id=seat.seat_id,
        status="PASS",
        decision="act",
        provenance=seat.frame_provenance,
        is_live=is_live,
        before_sha256=before_sha,
        after_sha256=after_sha,
        byte_delta_ratio=round(delta_ratio, 6),
        before_size_bytes=len(before_bytes),
        after_size_bytes=len(after_bytes),
        changed=changed,
        issues=(),
        summary=f"seat={seat.seat_id}: frame delta ratio={delta_ratio:.6f} changed={changed}",
    )


def _evaluate_audio_delta(seat: SeatCaptureInput, *, require_live: bool) -> WasapiAudioDeltaReceipt:
    is_live = seat.audio_provenance in _LIVE_AUDIO_PROVENANCES
    issues: list[str] = []

    if seat.before_audio_path is None or seat.after_audio_path is None:
        msg = f"seat={seat.seat_id}: missing before/after WASAPI audio capture path"
        issues.append(msg)
        return WasapiAudioDeltaReceipt(
            seat_id=seat.seat_id,
            status="HOLD",
            decision="hold",
            provenance=seat.audio_provenance,
            is_live=is_live,
            before_sha256=None,
            after_sha256=None,
            before_rms=None,
            after_rms=None,
            rms_delta=None,
            sample_rate=None,
            channels=None,
            changed=False,
            issues=tuple(issues),
            summary=msg,
        )

    assert_privacy_safe_path(seat.before_audio_path)
    assert_privacy_safe_path(seat.after_audio_path)

    before_path = Path(seat.before_audio_path)
    after_path = Path(seat.after_audio_path)

    if not before_path.is_file() or not after_path.is_file():
        msg = f"seat={seat.seat_id}: audio capture file not found on disk"
        issues.append(msg)
        return WasapiAudioDeltaReceipt(
            seat_id=seat.seat_id,
            status="HOLD",
            decision="hold",
            provenance=seat.audio_provenance,
            is_live=is_live,
            before_sha256=None,
            after_sha256=None,
            before_rms=None,
            after_rms=None,
            rms_delta=None,
            sample_rate=None,
            channels=None,
            changed=False,
            issues=tuple(issues),
            summary=msg,
        )

    if require_live and not is_live:
        msg = (
            f"seat={seat.seat_id}: require_live=True but audio_provenance="
            f"{seat.audio_provenance!r} is not live"
        )
        issues.append(msg)

    before_sha = _sha256_file(before_path)
    after_sha = _sha256_file(after_path)
    changed = before_sha != after_sha

    try:
        before_rms, before_sr, before_ch = _read_wav_rms(before_path)
        after_rms, after_sr, after_ch = _read_wav_rms(after_path)
    except (wave.Error, ValueError, OSError) as exc:
        msg = f"seat={seat.seat_id}: failed reading WAV audio capture: {scrub_local_path(str(exc))}"
        issues.append(msg)
        return WasapiAudioDeltaReceipt(
            seat_id=seat.seat_id,
            status="FAIL",
            decision="hold",
            provenance=seat.audio_provenance,
            is_live=is_live,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_rms=None,
            after_rms=None,
            rms_delta=None,
            sample_rate=None,
            channels=None,
            changed=changed,
            issues=tuple(issues),
            summary=msg,
        )

    rms_delta = abs(after_rms - before_rms)
    if rms_delta < seat.min_audio_rms_delta:
        issues.append(
            f"seat={seat.seat_id}: audio RMS delta {rms_delta:.6f} < "
            f"min {seat.min_audio_rms_delta:.6f}"
        )

    sample_rate = after_sr or before_sr
    channels = after_ch or before_ch

    if issues:
        status: QAStatus = "HOLD" if (require_live and not is_live) else "FAIL"
        return WasapiAudioDeltaReceipt(
            seat_id=seat.seat_id,
            status=status,
            decision="hold",
            provenance=seat.audio_provenance,
            is_live=is_live,
            before_sha256=before_sha,
            after_sha256=after_sha,
            before_rms=round(before_rms, 6),
            after_rms=round(after_rms, 6),
            rms_delta=round(rms_delta, 6),
            sample_rate=sample_rate,
            channels=channels,
            changed=changed,
            issues=tuple(issues),
            summary="; ".join(issues),
        )

    return WasapiAudioDeltaReceipt(
        seat_id=seat.seat_id,
        status="PASS",
        decision="act",
        provenance=seat.audio_provenance,
        is_live=is_live,
        before_sha256=before_sha,
        after_sha256=after_sha,
        before_rms=round(before_rms, 6),
        after_rms=round(after_rms, 6),
        rms_delta=round(rms_delta, 6),
        sample_rate=sample_rate,
        channels=channels,
        changed=changed,
        issues=(),
        summary=f"seat={seat.seat_id}: audio rms_delta={rms_delta:.6f} changed={changed}",
    )


def verify_live_pixel_and_audio_session(
    seats: Sequence[SeatCaptureInput],
    *,
    require_live: bool = True,
) -> MultiSeatLiveVerificationReceipt:
    """Verify live pixel frame deltas and WASAPI audio deltas across multi-seat sessions.

    Fail-closed: returns ``status="HOLD"`` / ``decision="hold"`` when ``seats`` is empty
    or when ``require_live=True`` and live capture evidence is missing or non-live.
    """
    if not seats:
        return MultiSeatLiveVerificationReceipt(
            status="HOLD",
            decision="hold",
            require_live=require_live,
            seat_count=0,
            frame_receipts=(),
            audio_receipts=(),
            issues=("No seat capture inputs provided; fail-closed hold.",),
            summary="No seat capture inputs provided; fail-closed hold.",
            timestamp_utc=_utc_now_iso(),
        )

    frame_receipts: list[FrameDeltaReceipt] = []
    audio_receipts: list[WasapiAudioDeltaReceipt] = []
    issues: list[str] = []
    has_fail = False
    has_hold = False

    for seat in seats:
        f_rec = _evaluate_frame_delta(seat, require_live=require_live)
        a_rec = _evaluate_audio_delta(seat, require_live=require_live)
        frame_receipts.append(f_rec)
        audio_receipts.append(a_rec)
        issues.extend(f_rec.issues)
        issues.extend(a_rec.issues)
        for status in (f_rec.status, a_rec.status):
            if status == "FAIL":
                has_fail = True
            elif status == "HOLD":
                has_hold = True

    if has_fail:
        final_status: QAStatus = "FAIL"
        final_decision: QADecision = "hold"
    elif has_hold:
        final_status = "HOLD"
        final_decision = "hold"
    else:
        final_status = "PASS"
        final_decision = "act"

    summary = (
        f"seats={len(seats)} status={final_status} "
        f"frames_pass={sum(1 for r in frame_receipts if r.status == 'PASS')}/{len(frame_receipts)} "
        f"audio_pass={sum(1 for r in audio_receipts if r.status == 'PASS')}/{len(audio_receipts)}"
    )

    return MultiSeatLiveVerificationReceipt(
        status=final_status,
        decision=final_decision,
        require_live=require_live,
        seat_count=len(seats),
        frame_receipts=tuple(frame_receipts),
        audio_receipts=tuple(audio_receipts),
        issues=tuple(scrub_local_path(i) for i in issues),
        summary=summary,
        timestamp_utc=_utc_now_iso(),
    )


def run_live_pixel_audio_harness(
    seats: Sequence[SeatCaptureInput],
    *,
    require_live: bool = True,
) -> dict[str, Any]:
    """Run the live pixel + WASAPI audio harness and return a JSON-serializable envelope."""
    receipt = verify_live_pixel_and_audio_session(seats, require_live=require_live)
    return {
        "ok": receipt.status == "PASS",
        "status": receipt.status,
        "decision": receipt.decision,
        "require_live": bool(require_live),
        "seat_count": receipt.seat_count,
        "summary": receipt.summary,
        "receipt": receipt.to_dict(),
    }


__all__ = [
    "HARNESS_SCHEMA_VERSION",
    "FrameDeltaReceipt",
    "MultiSeatLiveVerificationReceipt",
    "SeatCaptureInput",
    "WasapiAudioDeltaReceipt",
    "run_live_pixel_audio_harness",
    "verify_live_pixel_and_audio_session",
]
