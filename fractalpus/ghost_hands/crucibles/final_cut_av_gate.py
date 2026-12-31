# cli-only-intentional: reason=w1_1_exorcism_scrub_pending_w2_runtime_wiring expiry=2027-02-28
"""Unified Final Cut Audio-Video & Purity Gate for Ghost Hands.

Combines four fail-closed verification pillars into a single deterministic verdict:
  1. ``av_sync``: Video vs WAV duration drift check (no invented duration/frame caps).
  2. ``visual_coherence``: Frame-by-frame visual continuity via ``video_coherence_gate``.
  3. ``spectral_audio``: Read-only WAV spectral & structural gate via ``audio_quality_gate``.
  4. ``purity_receipt``: Cryptographic SHA-256 chain & banned-shortcut scan.

Hard Privacy Rail: verdicts never embed raw pixels, raw audio bytes, or local
absolute filesystem paths.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.audio_quality_gate import (
    AudioCaptureProvenance,
    AudioGateThresholds,
    evaluate_wav_file,
)
from fractalpus.ghost_hands.video_coherence_gate import (
    VideoCoherenceConfig,
    VideoCoherenceReceipt,
    analyze_video_coherence,
)


class InputPurityViolationError(RuntimeError):
    """Raised when an input-purity receipt chain fails verification."""


class PurityReceiptChain:
    """Cryptographic SHA-256 chain of verified hardware-input purity receipts."""

    def __init__(self, genesis_hash: str = "0" * 64) -> None:
        self.genesis_hash = genesis_hash
        self.entries: list[dict[str, Any]] = []

    @staticmethod
    def _hash_entry(entry: Mapping[str, Any]) -> str:
        body = {k: v for k, v in entry.items() if k != "entry_hash"}
        raw = json.dumps(body, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def append(self, *, app_id: str, purity_result: Any) -> dict[str, Any]:
        prev_hash = self.entries[-1]["entry_hash"] if self.entries else self.genesis_hash
        entry: dict[str, Any] = {
            "app_id": app_id,
            "prev_hash": prev_hash,
            "passed": (
                purity_result.get("passed", True)
                if isinstance(purity_result, Mapping)
                else getattr(purity_result, "passed", True)
            ),
            "backend": (
                purity_result.get("input_backend", "unknown")
                if isinstance(purity_result, Mapping)
                else getattr(purity_result, "input_backend", "unknown")
            ),
        }
        entry["entry_hash"] = self._hash_entry(entry)
        self.entries.append(entry)
        return entry

    def to_dict(self) -> dict[str, Any]:
        return {
            "genesis_hash": self.genesis_hash,
            "entries": list(self.entries),
        }


def _verify_purity_receipt_chain(payload: Mapping[str, Any]) -> tuple[bool, str]:
    """Verify structural integrity and SHA-256 hashes of a purity receipt chain."""
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return False, "entries_not_a_list"
    prev_hash = payload.get("genesis_hash", "")
    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            return False, f"entry_{idx}_not_a_mapping"
        entry_hash = entry.get("entry_hash")
        if not isinstance(entry_hash, str) or not entry_hash:
            return False, f"entry_{idx}_missing_hash"
        entry_prev = entry.get("prev_hash")
        if prev_hash and isinstance(entry_prev, str) and entry_prev != prev_hash:
            return False, f"entry_{idx}_broken_chain"
        expected_hash = PurityReceiptChain._hash_entry(entry)
        if entry_hash != expected_hash:
            return False, f"entry_{idx}_hash_mismatch"
        prev_hash = entry_hash
    return True, "ok"


def _detect_banned_shortcuts(*, payload: Mapping[str, Any]) -> list[str]:
    """Scan serialized purity payload for banned non-GUI shortcut markers."""
    serialized = json.dumps(payload, sort_keys=True, default=str).lower()
    markers = ("runtime.evaluate", "wm_settext", "osc_bypass", "rpc_bypass", "--background")
    return [marker for marker in markers if marker in serialized]

FINAL_CUT_AV_SCHEMA = "fractalpus.final_cut_av_gate.v1"
EXIT_CODE_PASS = 0
EXIT_CODE_AV_FAILURE = 2
EXIT_CODE_PURITY_FAILURE = 3

VALID_VERIFICATION_TIERS: frozenset[str] = frozenset({"unit_verified", "live_verified"})

__all__ = [
    "EXIT_CODE_AV_FAILURE",
    "EXIT_CODE_PASS",
    "EXIT_CODE_PURITY_FAILURE",
    "FINAL_CUT_AV_SCHEMA",
    "VALID_VERIFICATION_TIERS",
    "FinalCutAVConfig",
    "FinalCutAVGate",
    "FinalCutAVVerdict",
    "PillarResult",
    "evaluate_final_cut",
]


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class FinalCutAVConfig:
    """Configuration thresholds for the unified Final Cut AV & Purity gate."""

    max_drift_ms: float = 100.0
    default_fps: float = 24.0
    video_config: VideoCoherenceConfig | None = None
    audio_thresholds: AudioGateThresholds | None = None
    require_non_empty_purity_chain: bool = True


@dataclass(frozen=True)
class PillarResult:
    """Fail-closed evaluation result for a single verification pillar."""

    name: str
    passed: bool
    failure_reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": bool(self.passed),
            "failure_reasons": list(self.failure_reasons),
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class FinalCutAVVerdict:
    """Unified fail-closed verdict across all four Final Cut pillars."""

    schema_version: str
    passed: bool
    verdict: str
    exit_code: int
    verification_tier: str
    av_sync: PillarResult
    visual_coherence: PillarResult
    spectral_audio: PillarResult
    purity_receipt: PillarResult
    measured_av_drift_ms: float | None
    video_duration_seconds: float | None
    audio_duration_seconds: float | None
    spectral_metrics: dict[str, Any]
    visual_summary: dict[str, Any]
    purity_summary: dict[str, Any]
    failure_reasons: list[str]
    evaluated_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": bool(self.passed),
            "verdict": self.verdict,
            "exit_code": int(self.exit_code),
            "verification_tier": self.verification_tier,
            "av_sync": self.av_sync.to_dict(),
            "visual_coherence": self.visual_coherence.to_dict(),
            "spectral_audio": self.spectral_audio.to_dict(),
            "purity_receipt": self.purity_receipt.to_dict(),
            "measured_av_drift_ms": (
                None if self.measured_av_drift_ms is None else round(self.measured_av_drift_ms, 4)
            ),
            "video_duration_seconds": (
                None if self.video_duration_seconds is None else round(self.video_duration_seconds, 6)
            ),
            "audio_duration_seconds": (
                None if self.audio_duration_seconds is None else round(self.audio_duration_seconds, 6)
            ),
            "spectral_metrics": dict(self.spectral_metrics),
            "visual_summary": dict(self.visual_summary),
            "purity_summary": dict(self.purity_summary),
            "failure_reasons": list(self.failure_reasons),
            "evaluated_utc": self.evaluated_utc,
        }


def _evaluate_purity_pillar(
    purity_receipt: Mapping[str, Any] | Path | str | Any | None,
    *,
    require_non_empty_chain: bool,
) -> tuple[PillarResult, dict[str, Any]]:
    violations: list[str] = []
    entry_count = 0
    head_sha256: str | None = None
    payload: Mapping[str, Any] | None = None

    if purity_receipt is None:
        violations.append("purity_receipt_missing")
    elif hasattr(purity_receipt, "to_dict") and callable(purity_receipt.to_dict):
        candidate = purity_receipt.to_dict()
        if isinstance(candidate, Mapping):
            payload = candidate
        else:
            violations.append("purity_receipt_not_a_mapping")
    elif isinstance(purity_receipt, Mapping):
        payload = purity_receipt
    elif isinstance(purity_receipt, (Path, str)):
        receipt_path = Path(purity_receipt).expanduser()
        if not receipt_path.is_file():
            violations.append("purity_receipt_file_not_found")
        else:
            try:
                loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                violations.append("purity_receipt_invalid_json")
            else:
                if not isinstance(loaded, Mapping):
                    violations.append("purity_receipt_not_a_mapping")
                else:
                    payload = loaded
    else:
        violations.append("purity_receipt_unsupported_type")

    if payload is not None:
        try:
            chain_ok, chain_reason = _verify_purity_receipt_chain(payload)
        except (InputPurityViolationError, ValueError, TypeError) as exc:
            chain_ok = False
            chain_reason = str(exc) or "purity_chain_verification_error"

        if not chain_ok:
            violations.append(f"purity_chain_invalid:{chain_reason}")

        entries = payload.get("entries")
        if isinstance(entries, list):
            entry_count = len(entries)
            if require_non_empty_chain and entry_count == 0:
                violations.append("purity_chain_empty")
            if entry_count > 0:
                last_entry = entries[-1]
                if hasattr(last_entry, "entry_hash") and isinstance(last_entry.entry_hash, str):
                    head_sha256 = last_entry.entry_hash
                elif isinstance(last_entry, Mapping):
                    raw_head = last_entry.get("entry_hash")
                    if isinstance(raw_head, str) and raw_head:
                        head_sha256 = raw_head
            if head_sha256 is None:
                raw_chain_hash = payload.get("chain_hash")
                if isinstance(raw_chain_hash, str) and raw_chain_hash:
                    head_sha256 = raw_chain_hash
        else:
            violations.append("purity_entries_not_a_list")

        banned_hits = _detect_banned_shortcuts(payload=payload)
        if banned_hits:
            for hit in banned_hits:
                violations.append(f"banned_shortcut:{hit}")

    valid = len(violations) == 0
    purity_summary: dict[str, Any] = {
        "valid": valid,
        "entry_count": entry_count,
        "head_sha256": head_sha256,
        "violations": list(violations),
    }
    pillar = PillarResult(
        name="purity_receipt",
        passed=valid,
        failure_reasons=list(violations),
        details=dict(purity_summary),
    )
    return pillar, purity_summary


def _evaluate_visual_pillar(
    video_path: Path | str,
    *,
    video_config: VideoCoherenceConfig | None,
) -> tuple[PillarResult, dict[str, Any], VideoCoherenceReceipt | None]:
    failure_reasons: list[str] = []
    receipt: VideoCoherenceReceipt | None = None
    try:
        receipt = analyze_video_coherence(video_path, config=video_config)
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        failure_reasons.append(f"visual_coherence_error:{type(exc).__name__}")
        visual_summary = {
            "frame_count": 0,
            "black_frame_ratio": 0.0,
            "frozen_frame_ratio": 0.0,
            "motion_continuity_score": 0.0,
        }
        return (
            PillarResult(
                name="visual_coherence",
                passed=False,
                failure_reasons=failure_reasons,
                details=dict(visual_summary),
            ),
            visual_summary,
            None,
        )

    if not receipt.passed:
        if receipt.failure_reasons:
            failure_reasons.extend(receipt.failure_reasons)
        else:
            failure_reasons.append("visual_coherence_failed")

    visual_summary = {
        "frame_count": int(receipt.frame_count),
        "black_frame_ratio": round(float(receipt.black_frame_ratio), 4),
        "frozen_frame_ratio": round(float(receipt.frozen_frame_ratio), 4),
        "motion_continuity_score": round(float(receipt.motion_continuity_score), 4),
    }
    pillar = PillarResult(
        name="visual_coherence",
        passed=bool(receipt.passed),
        failure_reasons=failure_reasons,
        details=dict(visual_summary),
    )
    return pillar, visual_summary, receipt


def _evaluate_audio_pillar(
    audio_path: Path | str,
    *,
    audio_thresholds: AudioGateThresholds | None,
    provenance: AudioCaptureProvenance | None,
) -> tuple[PillarResult, dict[str, Any], float | None]:
    failure_reasons: list[str] = []
    spectral_metrics: dict[str, Any] = {
        "rms_dbfs": None,
        "peak_dbfs": None,
        "crest_factor_db": None,
        "clipped_sample_ratio": None,
        "silence_ratio": None,
    }
    audio_duration_seconds: float | None = None

    try:
        receipt = evaluate_wav_file(
            Path(audio_path).expanduser(),
            thresholds=audio_thresholds,
            provenance=provenance,
        )
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        failure_reasons.append(f"spectral_audio_error:{type(exc).__name__}")
        return (
            PillarResult(
                name="spectral_audio",
                passed=False,
                failure_reasons=failure_reasons,
                details=dict(spectral_metrics),
            ),
            spectral_metrics,
            None,
        )

    if receipt.metrics is not None:
        m = receipt.metrics
        audio_duration_seconds = float(m.duration_seconds)
        silence_ratio = max(0.0, min(1.0, 1.0 - float(m.active_frame_ratio)))
        spectral_metrics = {
            "rms_dbfs": round(float(m.rms_dbfs), 4),
            "peak_dbfs": round(float(m.peak_dbfs), 4),
            "crest_factor_db": round(float(m.crest_factor_db), 4),
            "clipped_sample_ratio": round(float(m.clipped_sample_ratio), 6),
            "silence_ratio": round(silence_ratio, 6),
        }

    if not receipt.passed:
        if receipt.failure_reasons:
            failure_reasons.extend(receipt.failure_reasons)
        else:
            failure_reasons.append("spectral_audio_failed")

    pillar = PillarResult(
        name="spectral_audio",
        passed=bool(receipt.passed),
        failure_reasons=failure_reasons,
        details=dict(spectral_metrics),
    )
    return pillar, spectral_metrics, audio_duration_seconds


def _evaluate_av_sync_pillar(
    *,
    frame_count: int,
    effective_fps: float,
    audio_duration_seconds: float | None,
    max_drift_ms: float,
) -> tuple[PillarResult, float | None, float | None]:
    failure_reasons: list[str] = []
    video_duration_seconds: float | None = None
    measured_av_drift_ms: float | None = None

    if not math.isfinite(effective_fps) or effective_fps <= 0.0:
        failure_reasons.append("invalid_fps")
    elif frame_count <= 0:
        failure_reasons.append("missing_or_empty_video_stream")
    else:
        video_duration_seconds = float(frame_count) / float(effective_fps)

    if audio_duration_seconds is None or not math.isfinite(audio_duration_seconds) or audio_duration_seconds <= 0.0:
        failure_reasons.append("missing_or_empty_audio_stream")

    if video_duration_seconds is not None and audio_duration_seconds is not None and audio_duration_seconds > 0.0:
        measured_av_drift_ms = abs(video_duration_seconds - audio_duration_seconds) * 1000.0
        if measured_av_drift_ms > float(max_drift_ms):
            failure_reasons.append(
                f"av_drift_exceeded:{measured_av_drift_ms:.2f}ms>{float(max_drift_ms):.2f}ms"
            )

    passed = len(failure_reasons) == 0
    details = {
        "effective_fps": effective_fps,
        "frame_count": frame_count,
        "max_drift_ms": float(max_drift_ms),
        "video_duration_seconds": (
            None if video_duration_seconds is None else round(video_duration_seconds, 6)
        ),
        "audio_duration_seconds": (
            None if audio_duration_seconds is None else round(audio_duration_seconds, 6)
        ),
        "measured_av_drift_ms": (
            None if measured_av_drift_ms is None else round(measured_av_drift_ms, 4)
        ),
    }
    return (
        PillarResult(
            name="av_sync",
            passed=passed,
            failure_reasons=failure_reasons,
            details=details,
        ),
        measured_av_drift_ms,
        video_duration_seconds,
    )


class FinalCutAVGate:
    """Unified fail-closed gate evaluating A/V sync, video, audio, and purity."""

    def __init__(self, config: FinalCutAVConfig | None = None) -> None:
        self.config = config if config is not None else FinalCutAVConfig()

    def evaluate(
        self,
        *,
        video_path: Path | str,
        audio_path: Path | str,
        purity_receipt: Mapping[str, Any] | Path | str | Any | None,
        fps: float | None = None,
        verification_tier: str = "unit_verified",
        provenance: AudioCaptureProvenance | None = None,
    ) -> FinalCutAVVerdict:
        effective_fps = float(self.config.default_fps if fps is None else fps)
        all_failure_reasons: list[str] = []

        tier_valid = verification_tier in VALID_VERIFICATION_TIERS
        if not tier_valid:
            all_failure_reasons.append(f"invalid_verification_tier:{verification_tier}")

        visual_pillar, visual_summary, video_receipt = _evaluate_visual_pillar(
            video_path,
            video_config=self.config.video_config,
        )
        audio_pillar, spectral_metrics, audio_duration_seconds = _evaluate_audio_pillar(
            audio_path,
            audio_thresholds=self.config.audio_thresholds,
            provenance=provenance,
        )
        frame_count = int(video_receipt.frame_count) if video_receipt is not None else 0
        av_sync_pillar, measured_av_drift_ms, video_duration_seconds = _evaluate_av_sync_pillar(
            frame_count=frame_count,
            effective_fps=effective_fps,
            audio_duration_seconds=audio_duration_seconds,
            max_drift_ms=self.config.max_drift_ms,
        )
        purity_pillar, purity_summary = _evaluate_purity_pillar(
            purity_receipt,
            require_non_empty_chain=self.config.require_non_empty_purity_chain,
        )

        for pillar in (av_sync_pillar, visual_pillar, audio_pillar, purity_pillar):
            for reason in pillar.failure_reasons:
                all_failure_reasons.append(f"{pillar.name}:{reason}")

        all_passed = (
            tier_valid
            and av_sync_pillar.passed
            and visual_pillar.passed
            and audio_pillar.passed
            and purity_pillar.passed
        )

        if all_passed:
            exit_code = EXIT_CODE_PASS
            verdict_str = "PASS"
        elif not purity_pillar.passed:
            exit_code = EXIT_CODE_PURITY_FAILURE
            verdict_str = "FAIL_CLOSED"
        else:
            exit_code = EXIT_CODE_AV_FAILURE
            verdict_str = "FAIL_CLOSED"

        return FinalCutAVVerdict(
            schema_version=FINAL_CUT_AV_SCHEMA,
            passed=all_passed,
            verdict=verdict_str,
            exit_code=exit_code,
            verification_tier=verification_tier,
            av_sync=av_sync_pillar,
            visual_coherence=visual_pillar,
            spectral_audio=audio_pillar,
            purity_receipt=purity_pillar,
            measured_av_drift_ms=measured_av_drift_ms,
            video_duration_seconds=video_duration_seconds,
            audio_duration_seconds=audio_duration_seconds,
            spectral_metrics=spectral_metrics,
            visual_summary=visual_summary,
            purity_summary=purity_summary,
            failure_reasons=all_failure_reasons,
            evaluated_utc=_utc_now_iso(),
        )


def evaluate_final_cut(
    video_path: Path | str,
    audio_path: Path | str,
    purity_receipt: Mapping[str, Any] | Path | str | Any | None,
    *,
    fps: float | None = None,
    max_drift_ms: float = 100.0,
    verification_tier: str = "unit_verified",
    config: FinalCutAVConfig | None = None,
    provenance: AudioCaptureProvenance | None = None,
) -> FinalCutAVVerdict:
    """Convenience entry point to evaluate a final cut across all four pillars."""
    if config is not None:
        effective_config = config
    else:
        effective_config = FinalCutAVConfig(
            max_drift_ms=max_drift_ms,
            default_fps=24.0 if fps is None else float(fps),
        )
    gate = FinalCutAVGate(config=effective_config)
    return gate.evaluate(
        video_path=video_path,
        audio_path=audio_path,
        purity_receipt=purity_receipt,
        fps=fps,
        verification_tier=verification_tier,
        provenance=provenance,
    )
