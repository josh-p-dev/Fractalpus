# cli-only-intentional: reason=w1_1_exorcism_scrub_pending_w2_runtime_wiring expiry=2027-02-28
"""Multimodal Live A/V Behavioral Delta Verifier.

Composes the existing read-only Ghost Hands analyzers:
- ``fractalpus.ghost_hands.video_coherence_gate``
- ``fractalpus.ghost_hands.audio_quality_gate``
- ``fractalpus.ghost_hands.purity_auditor``
- ``fractalpus.ghost_hands.input_purity_gate``
- ``fractalpus.ghost_hands.privacy_rail``

Evaluates run bundles (video frames, audio WAVs, purity receipts, and action
execution telemetry) in parallel using live OS CPU/RAM headroom, computes
behavioral deltas between baseline and candidate runs, and emits sanitized
SHA-256-digested reports with fail-closed exit codes:
- ``0``: all gates and behavioral deltas passed.
- ``2``: A/V failure, behavioral regression, missing required evidence, or
  privacy rail violation.
- ``3``: Canon Law 1 hardware-input purity failure (highest priority).
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import hashlib
import json
import math
import os
import statistics
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.audio_quality_gate import (
    AudioGateThresholds,
    AudioQualityReceipt,
    evaluate_directory,
    evaluate_wav_file,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.privacy_rail import is_inside_git_repo_or_worktree
from fractalpus.ghost_hands.purity_auditor import (
    PurityAuditReport,
    audit_capture_bundle,
)
from fractalpus.ghost_hands.video_coherence_gate import (
    VideoCoherenceConfig,
    VideoCoherenceReceipt,
    analyze_video_coherence,
    sanitize_source_path,
)

SCHEMA_VERSION = "fractalpus.live_av_delta_report.v1"
AV_DELTA_REGRESSION_EXIT_CODE = 2

_ALLOWED_IN_REPO_SEGMENTS: tuple[tuple[str, str], ...] = (
    (".ops", "captures"),
    (".ops", "receipts"),
)
_FRAME_SUFFIXES: frozenset[str] = frozenset({".png", ".ppm"})
_PURITY_FRAME_NAMES: frozenset[str] = frozenset({"pre_frame.png", "post_frame.png"})
_BYTES_PER_WORKER_MB = 256.0
_BYTES_PER_MB = 1024.0 * 1024.0

__all__ = [
    "AV_DELTA_REGRESSION_EXIT_CODE",
    "SCHEMA_VERSION",
    "AVDeltaThresholds",
    "BehavioralDelta",
    "BundleSnapshot",
    "MultimodalAVDeltaReport",
    "compute_dynamic_worker_count",
    "evaluate_run_bundle",
    "validate_capture_privacy",
    "verify_multimodal_av_delta",
]


# ---------------------------------------------------------------------------
# Dynamic OS headroom concurrency (zero invented caps)
# ---------------------------------------------------------------------------


def _get_available_memory_bytes() -> int | None:
    """Query live available OS RAM in bytes via psutil, Win32 ctypes, or /proc/meminfo."""
    try:
        import psutil  # type: ignore[import-not-found]

        return int(psutil.virtual_memory().available)
    except (ImportError, OSError, AttributeError):
        psutil_available = False
    else:
        psutil_available = True
    if psutil_available:
        return None

    if sys.platform == "win32":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys)
        except (OSError, AttributeError, ValueError):
            return None

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.is_file():
        try:
            for line in proc_meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            return None

    return None


def compute_dynamic_worker_count(task_count: int) -> int:
    """Scale worker count proportionally to live OS CPU/RAM headroom and ``task_count``."""
    if task_count <= 0:
        return 1
    cpu_count = os.cpu_count() or 1
    avail_bytes = _get_available_memory_bytes()
    if avail_bytes is None or avail_bytes <= 0:
        headroom = cpu_count
    else:
        ram_budget_workers = max(1, int((avail_bytes / _BYTES_PER_MB) / _BYTES_PER_WORKER_MB))
        headroom = min(cpu_count, ram_budget_workers)
    return max(1, min(task_count, headroom))


# ---------------------------------------------------------------------------
# Hard Privacy Rail & hashing helpers
# ---------------------------------------------------------------------------


def _is_under_allowed_local_capture_dir(path: Path) -> bool:
    parts_lower = tuple(p.lower() for p in path.parts)
    for idx in range(len(parts_lower) - 1):
        pair = (parts_lower[idx], parts_lower[idx + 1])
        if pair in _ALLOWED_IN_REPO_SEGMENTS:
            return True
    return False


def validate_capture_privacy(path: Path | str) -> tuple[bool, str | None]:
    """Validate that a capture bundle respects the Hard Privacy Rail.

    Paths outside any git repo/worktree are allowed. Paths inside a git repo
    or worktree are allowed only under git-ignored ``.ops/captures`` or
    ``.ops/receipts``.
    """
    target = Path(path)
    if not is_inside_git_repo_or_worktree(target):
        return True, None
    resolved = target.resolve(strict=False)
    if _is_under_allowed_local_capture_dir(resolved) or _is_under_allowed_local_capture_dir(target):
        return True, None
    safe_name = sanitize_source_path(target)
    return (
        False,
        f"PRIVACY_RAIL_VIOLATION: '{safe_name}' is inside a git repository/worktree outside .ops/captures or .ops/receipts",
    )


def _sha256_canonical_json(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_bundle_sha256(bundle_dir: Path) -> str:
    """Compute a deterministic SHA-256 digest over relative filenames and file contents."""
    hasher = hashlib.sha256()
    if not bundle_dir.exists() or not bundle_dir.is_dir():
        hasher.update(b"<missing>")
        return hasher.hexdigest()
    files = sorted((p for p in bundle_dir.rglob("*") if p.is_file()), key=lambda p: p.relative_to(bundle_dir).as_posix())
    for fp in files:
        rel = fp.relative_to(bundle_dir).as_posix().encode("utf-8")
        hasher.update(rel)
        hasher.update(b"\x00")
        try:
            with fp.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    hasher.update(chunk)
        except OSError:
            hasher.update(b"<unreadable>")
        hasher.update(b"\x00")
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# Public dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AVDeltaThresholds:
    """Thresholds for per-bundle gates and baseline-vs-candidate delta checks."""

    max_success_rate_drop: float = 0.05
    min_action_success_rate: float = 0.80
    max_coherence_drop: float = 0.10
    min_frame_coherence: float = 0.50
    max_audio_rms_drop_db: float = 6.0
    max_wall_clock_regression_ratio: float | None = None
    require_purity_pass: bool = True
    require_video: bool = True
    require_audio: bool = True
    require_telemetry: bool = True


@dataclass(frozen=True)
class BundleSnapshot:
    """Sanitized aggregate metrics snapshot for a single run bundle."""

    bundle_name: str
    bundle_sha256: str
    privacy_ok: bool
    video_passed: bool
    frame_count: int
    frame_coherence_score: float
    black_frame_ratio: float
    frozen_frame_ratio: float
    tear_spike_count: int
    video_failure_reasons: tuple[str, ...]
    audio_passed: bool
    audio_file_count: int
    audio_rms_dbfs: float | None
    audio_peak_dbfs: float | None
    audio_active_frame_ratio: float | None
    audio_clipped_sample_ratio: float | None
    audio_spectral_centroid_hz: float | None
    audio_spectral_flatness: float | None
    audio_spectral_bandwidth_hz: float | None
    audio_failure_reasons: tuple[str, ...]
    purity_passed: bool
    purity_exit_code: int
    purity_entries_audited: int
    purity_violations: tuple[str, ...]
    action_count: int
    action_success_rate: float | None
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    latency_mean_ms: float | None
    missing_components: tuple[str, ...]
    failure_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_name": self.bundle_name,
            "bundle_sha256": self.bundle_sha256,
            "privacy_ok": self.privacy_ok,
            "video_passed": self.video_passed,
            "frame_count": self.frame_count,
            "frame_coherence_score": round(self.frame_coherence_score, 6),
            "black_frame_ratio": round(self.black_frame_ratio, 6),
            "frozen_frame_ratio": round(self.frozen_frame_ratio, 6),
            "tear_spike_count": self.tear_spike_count,
            "video_failure_reasons": list(self.video_failure_reasons),
            "audio_passed": self.audio_passed,
            "audio_file_count": self.audio_file_count,
            "audio_rms_dbfs": None if self.audio_rms_dbfs is None else round(self.audio_rms_dbfs, 4),
            "audio_peak_dbfs": None if self.audio_peak_dbfs is None else round(self.audio_peak_dbfs, 4),
            "audio_active_frame_ratio": (
                None if self.audio_active_frame_ratio is None else round(self.audio_active_frame_ratio, 6)
            ),
            "audio_clipped_sample_ratio": (
                None if self.audio_clipped_sample_ratio is None else round(self.audio_clipped_sample_ratio, 6)
            ),
            "audio_spectral_centroid_hz": (
                None if self.audio_spectral_centroid_hz is None else round(self.audio_spectral_centroid_hz, 2)
            ),
            "audio_spectral_flatness": (
                None if self.audio_spectral_flatness is None else round(self.audio_spectral_flatness, 6)
            ),
            "audio_spectral_bandwidth_hz": (
                None if self.audio_spectral_bandwidth_hz is None else round(self.audio_spectral_bandwidth_hz, 2)
            ),
            "audio_failure_reasons": list(self.audio_failure_reasons),
            "purity_passed": self.purity_passed,
            "purity_exit_code": self.purity_exit_code,
            "purity_entries_audited": self.purity_entries_audited,
            "purity_violations": list(self.purity_violations),
            "action_count": self.action_count,
            "action_success_rate": (
                None if self.action_success_rate is None else round(self.action_success_rate, 6)
            ),
            "latency_p50_ms": None if self.latency_p50_ms is None else round(self.latency_p50_ms, 4),
            "latency_p95_ms": None if self.latency_p95_ms is None else round(self.latency_p95_ms, 4),
            "latency_mean_ms": None if self.latency_mean_ms is None else round(self.latency_mean_ms, 4),
            "missing_components": list(self.missing_components),
            "failure_reasons": list(self.failure_reasons),
        }


@dataclass(frozen=True)
class BehavioralDelta:
    """Delta metrics computed as candidate minus baseline."""

    delta_success_rate: float | None
    delta_frame_coherence: float | None
    delta_audio_rms_dbfs: float | None
    delta_wall_clock_ms: float | None
    purity_passed: bool
    regression_reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "delta_success_rate": None if self.delta_success_rate is None else round(self.delta_success_rate, 6),
            "delta_frame_coherence": (
                None if self.delta_frame_coherence is None else round(self.delta_frame_coherence, 6)
            ),
            "delta_audio_rms_dbfs": (
                None if self.delta_audio_rms_dbfs is None else round(self.delta_audio_rms_dbfs, 4)
            ),
            "delta_wall_clock_ms": None if self.delta_wall_clock_ms is None else round(self.delta_wall_clock_ms, 4),
            "purity_passed": self.purity_passed,
            "regression_reasons": list(self.regression_reasons),
        }


@dataclass(frozen=True)
class MultimodalAVDeltaReport:
    """Top-level report returned by ``verify_multimodal_av_delta``."""

    schema_version: str
    passed: bool
    exit_code: int
    verification_level: str
    report_sha256: str
    baseline: BundleSnapshot | None
    candidate: BundleSnapshot
    delta: BehavioralDelta
    regression_reasons: tuple[str, ...]
    worker_concurrency_used: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "verification_level": self.verification_level,
            "report_sha256": self.report_sha256,
            "baseline": None if self.baseline is None else self.baseline.to_dict(),
            "candidate": self.candidate.to_dict(),
            "delta": self.delta.to_dict(),
            "regression_reasons": list(self.regression_reasons),
            "worker_concurrency_used": self.worker_concurrency_used,
        }


# ---------------------------------------------------------------------------
# Component analyzers
# ---------------------------------------------------------------------------


def _find_video_target(bundle_dir: Path) -> Path | None:
    frames_dir = bundle_dir / "frames"
    if frames_dir.is_dir():
        return frames_dir
    if not bundle_dir.is_dir():
        return None
    has_purity_dir = (bundle_dir / "purity").is_dir()
    for p in bundle_dir.iterdir():
        if not p.is_file() or p.suffix.lower() not in _FRAME_SUFFIXES:
            continue
        if has_purity_dir and p.name.lower() in _PURITY_FRAME_NAMES:
            continue
        return bundle_dir
    return None


def _analyze_video_component(
    bundle_dir: Path,
    video_config: VideoCoherenceConfig | None,
) -> tuple[bool, VideoCoherenceReceipt | None]:
    target = _find_video_target(bundle_dir)
    if target is None:
        return False, None
    receipt = analyze_video_coherence(target, config=video_config)
    return True, receipt


def _find_audio_wavs(bundle_dir: Path) -> tuple[Path | None, list[Path]]:
    audio_dir = bundle_dir / "audio"
    if audio_dir.is_dir():
        wavs = sorted(p for p in audio_dir.glob("*.wav") if p.is_file())
        return audio_dir, wavs
    if not bundle_dir.is_dir():
        return None, []
    wavs = sorted(p for p in bundle_dir.glob("*.wav") if p.is_file())
    if wavs:
        return bundle_dir, wavs
    return None, []


def _mean_or_none(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return float(sum(values) / len(values))


def _analyze_audio_component(
    bundle_dir: Path,
    audio_thresholds: AudioGateThresholds | None,
) -> dict[str, Any]:
    audio_dir, wavs = _find_audio_wavs(bundle_dir)
    if audio_dir is None or not wavs:
        return {
            "found": False,
            "passed": False,
            "file_count": 0,
            "rms_dbfs": None,
            "peak_dbfs": None,
            "active_frame_ratio": None,
            "clipped_sample_ratio": None,
            "spectral_centroid_hz": None,
            "spectral_flatness": None,
            "spectral_bandwidth_hz": None,
            "failure_reasons": (),
        }

    receipts: list[AudioQualityReceipt] = []
    failure_reasons: list[str] = []
    if audio_dir == bundle_dir / "audio":
        agg = evaluate_directory(audio_dir, thresholds=audio_thresholds)
        all_passed = bool(agg.get("all_passed", False))
        raw_receipts = agg.get("receipts", [])
        rms_vals: list[float] = []
        peak_vals: list[float] = []
        active_vals: list[float] = []
        clip_vals: list[float] = []
        centroid_vals: list[float] = []
        flatness_vals: list[float] = []
        bandwidth_vals: list[float] = []
        for raw in raw_receipts:
            for reason in raw.get("failure_reasons", []):
                failure_reasons.append(str(reason))
            metrics = raw.get("metrics")
            if isinstance(metrics, Mapping):
                if isinstance(metrics.get("rms_dbfs"), (int, float)):
                    rms_vals.append(float(metrics["rms_dbfs"]))
                if isinstance(metrics.get("peak_dbfs"), (int, float)):
                    peak_vals.append(float(metrics["peak_dbfs"]))
                if isinstance(metrics.get("active_frame_ratio"), (int, float)):
                    active_vals.append(float(metrics["active_frame_ratio"]))
                if isinstance(metrics.get("clipped_sample_ratio"), (int, float)):
                    clip_vals.append(float(metrics["clipped_sample_ratio"]))
                centroid = metrics.get("spectral_centroid_hz")
                rolloff = metrics.get("spectral_rolloff_hz")
                flatness = metrics.get("spectral_flatness")
                if isinstance(centroid, (int, float)):
                    centroid_vals.append(float(centroid))
                if isinstance(flatness, (int, float)):
                    flatness_vals.append(float(flatness))
                if isinstance(centroid, (int, float)) and isinstance(rolloff, (int, float)):
                    bandwidth_vals.append(max(0.0, float(rolloff) - float(centroid)))
        return {
            "found": True,
            "passed": all_passed,
            "file_count": int(agg.get("total", len(raw_receipts))),
            "rms_dbfs": _mean_or_none(rms_vals),
            "peak_dbfs": max(peak_vals) if peak_vals else None,
            "active_frame_ratio": _mean_or_none(active_vals),
            "clipped_sample_ratio": max(clip_vals) if clip_vals else None,
            "spectral_centroid_hz": _mean_or_none(centroid_vals),
            "spectral_flatness": _mean_or_none(flatness_vals),
            "spectral_bandwidth_hz": _mean_or_none(bandwidth_vals),
            "failure_reasons": tuple(dict.fromkeys(failure_reasons)),
        }

    for wav_path in wavs:
        r = evaluate_wav_file(wav_path, thresholds=audio_thresholds)
        receipts.append(r)
        failure_reasons.extend(r.failure_reasons)

    rms_vals = [r.metrics.rms_dbfs for r in receipts if r.metrics is not None]
    peak_vals = [r.metrics.peak_dbfs for r in receipts if r.metrics is not None]
    active_vals = [r.metrics.active_frame_ratio for r in receipts if r.metrics is not None]
    clip_vals = [r.metrics.clipped_sample_ratio for r in receipts if r.metrics is not None]
    centroid_vals = [r.metrics.spectral_centroid_hz for r in receipts if r.metrics is not None]
    flatness_vals = [r.metrics.spectral_flatness for r in receipts if r.metrics is not None]
    bandwidth_vals = [
        max(0.0, r.metrics.spectral_rolloff_hz - r.metrics.spectral_centroid_hz)
        for r in receipts
        if r.metrics is not None
    ]
    return {
        "found": True,
        "passed": len(receipts) > 0 and all(r.passed for r in receipts),
        "file_count": len(receipts),
        "rms_dbfs": _mean_or_none(rms_vals),
        "peak_dbfs": max(peak_vals) if peak_vals else None,
        "active_frame_ratio": _mean_or_none(active_vals),
        "clipped_sample_ratio": max(clip_vals) if clip_vals else None,
        "spectral_centroid_hz": _mean_or_none(centroid_vals),
        "spectral_flatness": _mean_or_none(flatness_vals),
        "spectral_bandwidth_hz": _mean_or_none(bandwidth_vals),
        "failure_reasons": tuple(dict.fromkeys(failure_reasons)),
    }


def _find_purity_target(bundle_dir: Path) -> Path | None:
    for subdir_name in ("purity", "receipts"):
        candidate = bundle_dir / subdir_name
        if candidate.is_dir():
            return candidate
    for file_name in ("purity_receipts.json", "purity_receipts.jsonl"):
        candidate = bundle_dir / file_name
        if candidate.is_file():
            return candidate
    return None


def _analyze_purity_component(
    bundle_dir: Path,
    *,
    strict: bool,
) -> tuple[bool, PurityAuditReport | None]:
    target = _find_purity_target(bundle_dir)
    if target is None:
        return False, None
    report = audit_capture_bundle(target, strict=strict)
    return True, report


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def _analyze_telemetry_component(bundle_dir: Path) -> dict[str, Any]:
    telemetry_path: Path | None = None
    for name in ("telemetry.json", "actions.json"):
        candidate = bundle_dir / name
        if candidate.is_file():
            telemetry_path = candidate
            break

    if telemetry_path is None:
        return {
            "found": False,
            "action_count": 0,
            "success_count": 0,
            "success_rate": None,
            "latency_p50_ms": None,
            "latency_p95_ms": None,
            "latency_mean_ms": None,
            "error": None,
        }

    try:
        raw = json.loads(telemetry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {
            "found": True,
            "action_count": 0,
            "success_count": 0,
            "success_rate": 0.0,
            "latency_p50_ms": None,
            "latency_p95_ms": None,
            "latency_mean_ms": None,
            "error": "TELEMETRY_MALFORMED",
        }

    actions: Any = raw.get("actions") if isinstance(raw, Mapping) else raw
    if not isinstance(actions, list):
        return {
            "found": True,
            "action_count": 0,
            "success_count": 0,
            "success_rate": 0.0,
            "latency_p50_ms": None,
            "latency_p95_ms": None,
            "latency_mean_ms": None,
            "error": "TELEMETRY_MALFORMED",
        }

    action_count = 0
    success_count = 0
    latencies: list[float] = []
    for entry in actions:
        if not isinstance(entry, Mapping):
            continue
        action_count += 1
        ok_val = entry.get("ok") if "ok" in entry else entry.get("success")
        if ok_val is True:
            success_count += 1
        lat_val = entry.get("wall_clock_ms") if "wall_clock_ms" in entry else entry.get("latency_ms")
        if isinstance(lat_val, (int, float)) and not isinstance(lat_val, bool) and math.isfinite(float(lat_val)):
            latencies.append(float(lat_val))

    if action_count == 0:
        return {
            "found": True,
            "action_count": 0,
            "success_count": 0,
            "success_rate": None,
            "latency_p50_ms": None,
            "latency_p95_ms": None,
            "latency_mean_ms": None,
            "error": "TELEMETRY_EMPTY",
        }

    latencies.sort()
    return {
        "found": True,
        "action_count": action_count,
        "success_count": success_count,
        "success_rate": success_count / action_count,
        "latency_p50_ms": _percentile(latencies, 50.0) if latencies else None,
        "latency_p95_ms": _percentile(latencies, 95.0) if latencies else None,
        "latency_mean_ms": float(statistics.fmean(latencies)) if latencies else None,
        "error": None,
    }


# ---------------------------------------------------------------------------
# Public evaluation entry points
# ---------------------------------------------------------------------------


def evaluate_run_bundle(
    bundle_dir: Path | str,
    *,
    thresholds: AVDeltaThresholds | None = None,
    video_config: VideoCoherenceConfig | None = None,
    audio_thresholds: AudioGateThresholds | None = None,
    strict_purity: bool = False,
    enforce_privacy_rail: bool = True,
) -> BundleSnapshot:
    """Evaluate a single run bundle directory across video, audio, purity, and telemetry."""
    cfg = thresholds if thresholds is not None else AVDeltaThresholds()
    bundle_path = Path(bundle_dir)
    bundle_name = sanitize_source_path(bundle_path)
    bundle_sha256 = _compute_bundle_sha256(bundle_path)

    privacy_ok = True
    failure_reasons: list[str] = []
    if enforce_privacy_rail:
        privacy_ok, privacy_err = validate_capture_privacy(bundle_path)
        if not privacy_ok and privacy_err:
            failure_reasons.append(privacy_err)

    if not bundle_path.exists() or not bundle_path.is_dir():
        failure_reasons.append("BUNDLE_NOT_FOUND")
        return BundleSnapshot(
            bundle_name=bundle_name,
            bundle_sha256=bundle_sha256,
            privacy_ok=privacy_ok,
            video_passed=False,
            frame_count=0,
            frame_coherence_score=0.0,
            black_frame_ratio=0.0,
            frozen_frame_ratio=0.0,
            tear_spike_count=0,
            video_failure_reasons=("BUNDLE_NOT_FOUND",),
            audio_passed=False,
            audio_file_count=0,
            audio_rms_dbfs=None,
            audio_peak_dbfs=None,
            audio_active_frame_ratio=None,
            audio_clipped_sample_ratio=None,
            audio_spectral_centroid_hz=None,
            audio_spectral_flatness=None,
            audio_spectral_bandwidth_hz=None,
            audio_failure_reasons=("BUNDLE_NOT_FOUND",),
            purity_passed=False,
            purity_exit_code=INPUT_PURITY_EXIT_CODE,
            purity_entries_audited=0,
            purity_violations=("BUNDLE_NOT_FOUND",),
            action_count=0,
            action_success_rate=None,
            latency_p50_ms=None,
            latency_p95_ms=None,
            latency_mean_ms=None,
            missing_components=("video", "audio", "purity", "telemetry"),
            failure_reasons=tuple(dict.fromkeys(failure_reasons)),
        )

    workers = compute_dynamic_worker_count(4)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        fut_video = executor.submit(_analyze_video_component, bundle_path, video_config)
        fut_audio = executor.submit(_analyze_audio_component, bundle_path, audio_thresholds)
        fut_purity = executor.submit(_analyze_purity_component, bundle_path, strict=strict_purity)
        fut_telemetry = executor.submit(_analyze_telemetry_component, bundle_path)

        video_found, video_receipt = fut_video.result()
        audio_info = fut_audio.result()
        purity_found, purity_report = fut_purity.result()
        telemetry_info = fut_telemetry.result()

    missing_components: list[str] = []

    if video_found and video_receipt is not None:
        video_passed = video_receipt.passed
        frame_count = video_receipt.frame_count
        frame_coherence_score = video_receipt.motion_continuity_score
        black_frame_ratio = video_receipt.black_frame_ratio
        frozen_frame_ratio = video_receipt.frozen_frame_ratio
        tear_spike_count = len(video_receipt.tear_spike_indices)
        video_failure_reasons = tuple(video_receipt.failure_reasons)
        if not video_passed:
            failure_reasons.extend(f"VIDEO:{r}" for r in video_failure_reasons)
        if frame_coherence_score < cfg.min_frame_coherence:
            failure_reasons.append(
                f"LOW_FRAME_COHERENCE:{frame_coherence_score:.4f}<{cfg.min_frame_coherence:.4f}"
            )
    else:
        missing_components.append("video")
        video_passed = False
        frame_count = 0
        frame_coherence_score = 0.0
        black_frame_ratio = 0.0
        frozen_frame_ratio = 0.0
        tear_spike_count = 0
        video_failure_reasons = ("MISSING_VIDEO_FRAMES",)
        if cfg.require_video:
            failure_reasons.append("MISSING_VIDEO_FRAMES")

    if audio_info["found"]:
        audio_passed = bool(audio_info["passed"])
        audio_file_count = int(audio_info["file_count"])
        audio_failure_reasons = tuple(audio_info["failure_reasons"])
        if not audio_passed:
            failure_reasons.extend(f"AUDIO:{r}" for r in audio_failure_reasons)
    else:
        missing_components.append("audio")
        audio_passed = False
        audio_file_count = 0
        audio_failure_reasons = ("MISSING_AUDIO_WAV",)
        if cfg.require_audio:
            failure_reasons.append("MISSING_AUDIO_WAV")

    if purity_found and purity_report is not None:
        purity_passed = bool(purity_report.ok)
        purity_exit_code = int(purity_report.exit_code)
        purity_entries_audited = int(purity_report.entries_audited)
        purity_violations = tuple(purity_report.violations)
        if not purity_passed:
            failure_reasons.extend(f"PURITY:{v}" for v in purity_violations)
    else:
        missing_components.append("purity")
        purity_passed = not cfg.require_purity_pass
        purity_exit_code = INPUT_PURITY_EXIT_CODE if cfg.require_purity_pass else 0
        purity_entries_audited = 0
        purity_violations = ("MISSING_PURITY_RECEIPTS",) if cfg.require_purity_pass else ()
        if cfg.require_purity_pass:
            failure_reasons.append("MISSING_PURITY_RECEIPTS")

    if telemetry_info["found"]:
        action_count = int(telemetry_info["action_count"])
        action_success_rate = telemetry_info["success_rate"]
        if telemetry_info["error"]:
            failure_reasons.append(str(telemetry_info["error"]))
        if action_success_rate is not None and action_success_rate < cfg.min_action_success_rate:
            failure_reasons.append(
                f"LOW_ACTION_SUCCESS_RATE:{action_success_rate:.4f}<{cfg.min_action_success_rate:.4f}"
            )
    else:
        missing_components.append("telemetry")
        action_count = 0
        action_success_rate = None
        if cfg.require_telemetry:
            failure_reasons.append("MISSING_TELEMETRY")

    return BundleSnapshot(
        bundle_name=bundle_name,
        bundle_sha256=bundle_sha256,
        privacy_ok=privacy_ok,
        video_passed=video_passed,
        frame_count=frame_count,
        frame_coherence_score=frame_coherence_score,
        black_frame_ratio=black_frame_ratio,
        frozen_frame_ratio=frozen_frame_ratio,
        tear_spike_count=tear_spike_count,
        video_failure_reasons=video_failure_reasons,
        audio_passed=audio_passed,
        audio_file_count=audio_file_count,
        audio_rms_dbfs=audio_info["rms_dbfs"],
        audio_peak_dbfs=audio_info["peak_dbfs"],
        audio_active_frame_ratio=audio_info["active_frame_ratio"],
        audio_clipped_sample_ratio=audio_info["clipped_sample_ratio"],
        audio_spectral_centroid_hz=audio_info["spectral_centroid_hz"],
        audio_spectral_flatness=audio_info["spectral_flatness"],
        audio_spectral_bandwidth_hz=audio_info["spectral_bandwidth_hz"],
        audio_failure_reasons=audio_failure_reasons,
        purity_passed=purity_passed,
        purity_exit_code=purity_exit_code,
        purity_entries_audited=purity_entries_audited,
        purity_violations=purity_violations,
        action_count=action_count,
        action_success_rate=action_success_rate,
        latency_p50_ms=telemetry_info["latency_p50_ms"],
        latency_p95_ms=telemetry_info["latency_p95_ms"],
        latency_mean_ms=telemetry_info["latency_mean_ms"],
        missing_components=tuple(missing_components),
        failure_reasons=tuple(dict.fromkeys(failure_reasons)),
    )


def _compute_delta(
    baseline: BundleSnapshot | None,
    candidate: BundleSnapshot,
    thresholds: AVDeltaThresholds,
) -> BehavioralDelta:
    if baseline is None:
        return BehavioralDelta(
            delta_success_rate=None,
            delta_frame_coherence=None,
            delta_audio_rms_dbfs=None,
            delta_wall_clock_ms=None,
            purity_passed=candidate.purity_passed,
            regression_reasons=(),
        )

    regression_reasons: list[str] = []

    delta_success_rate: float | None = None
    if baseline.action_success_rate is not None and candidate.action_success_rate is not None:
        delta_success_rate = candidate.action_success_rate - baseline.action_success_rate
        if -delta_success_rate > thresholds.max_success_rate_drop:
            regression_reasons.append(
                f"SUCCESS_RATE_REGRESSION:drop={-delta_success_rate:.4f}>max={thresholds.max_success_rate_drop:.4f}"
            )

    delta_frame_coherence = candidate.frame_coherence_score - baseline.frame_coherence_score
    if -delta_frame_coherence > thresholds.max_coherence_drop:
        regression_reasons.append(
            f"COHERENCE_REGRESSION:drop={-delta_frame_coherence:.4f}>max={thresholds.max_coherence_drop:.4f}"
        )

    delta_audio_rms_dbfs: float | None = None
    if baseline.audio_rms_dbfs is not None and candidate.audio_rms_dbfs is not None:
        delta_audio_rms_dbfs = candidate.audio_rms_dbfs - baseline.audio_rms_dbfs
        if -delta_audio_rms_dbfs > thresholds.max_audio_rms_drop_db:
            regression_reasons.append(
                f"AUDIO_RMS_REGRESSION:drop_db={-delta_audio_rms_dbfs:.2f}>max={thresholds.max_audio_rms_drop_db:.2f}"
            )

    delta_wall_clock_ms: float | None = None
    if baseline.latency_mean_ms is not None and candidate.latency_mean_ms is not None:
        delta_wall_clock_ms = candidate.latency_mean_ms - baseline.latency_mean_ms
        if (
            thresholds.max_wall_clock_regression_ratio is not None
            and baseline.latency_mean_ms > 0.0
        ):
            ratio = delta_wall_clock_ms / baseline.latency_mean_ms
            if ratio > thresholds.max_wall_clock_regression_ratio:
                regression_reasons.append(
                    f"WALL_CLOCK_REGRESSION:ratio={ratio:.4f}>max={thresholds.max_wall_clock_regression_ratio:.4f}"
                )

    return BehavioralDelta(
        delta_success_rate=delta_success_rate,
        delta_frame_coherence=delta_frame_coherence,
        delta_audio_rms_dbfs=delta_audio_rms_dbfs,
        delta_wall_clock_ms=delta_wall_clock_ms,
        purity_passed=candidate.purity_passed,
        regression_reasons=tuple(regression_reasons),
    )


def verify_multimodal_av_delta(
    candidate_dir: Path | str,
    *,
    baseline_dir: Path | str | None = None,
    thresholds: AVDeltaThresholds | None = None,
    video_config: VideoCoherenceConfig | None = None,
    audio_thresholds: AudioGateThresholds | None = None,
    strict_purity: bool = False,
    verification_level: str = "unit_verified",
    enforce_privacy_rail: bool = True,
) -> MultimodalAVDeltaReport:
    """Verify a candidate run bundle, optionally comparing against a baseline bundle."""
    cfg = thresholds if thresholds is not None else AVDeltaThresholds()
    if baseline_dir is None:
        worker_count = compute_dynamic_worker_count(1)
        baseline_snapshot: BundleSnapshot | None = None
        candidate_snapshot = evaluate_run_bundle(
            candidate_dir,
            thresholds=cfg,
            video_config=video_config,
            audio_thresholds=audio_thresholds,
            strict_purity=strict_purity,
            enforce_privacy_rail=enforce_privacy_rail,
        )
    else:
        worker_count = compute_dynamic_worker_count(2)
        with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
            fut_base = executor.submit(
                evaluate_run_bundle,
                baseline_dir,
                thresholds=cfg,
                video_config=video_config,
                audio_thresholds=audio_thresholds,
                strict_purity=strict_purity,
                enforce_privacy_rail=enforce_privacy_rail,
            )
            fut_cand = executor.submit(
                evaluate_run_bundle,
                candidate_dir,
                thresholds=cfg,
                video_config=video_config,
                audio_thresholds=audio_thresholds,
                strict_purity=strict_purity,
                enforce_privacy_rail=enforce_privacy_rail,
            )
            baseline_snapshot = fut_base.result()
            candidate_snapshot = fut_cand.result()

    delta = _compute_delta(baseline_snapshot, candidate_snapshot, cfg)

    all_reasons: list[str] = []
    all_reasons.extend(candidate_snapshot.failure_reasons)
    if baseline_snapshot is not None and not baseline_snapshot.privacy_ok:
        all_reasons.extend(
            r for r in baseline_snapshot.failure_reasons if r.startswith("PRIVACY_RAIL_VIOLATION")
        )
    all_reasons.extend(delta.regression_reasons)
    deduped_reasons = tuple(dict.fromkeys(all_reasons))

    # Fail-closed exit code priority: purity failure (3) > AV/delta/privacy failure (2) > pass (0).
    purity_failed = cfg.require_purity_pass and (
        not candidate_snapshot.purity_passed or candidate_snapshot.purity_exit_code != 0
    )
    if purity_failed:
        exit_code = INPUT_PURITY_EXIT_CODE
        passed = False
    elif deduped_reasons:
        exit_code = AV_DELTA_REGRESSION_EXIT_CODE
        passed = False
    else:
        exit_code = 0
        passed = True

    digest_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "exit_code": exit_code,
        "verification_level": verification_level,
        "baseline": None if baseline_snapshot is None else baseline_snapshot.to_dict(),
        "candidate": candidate_snapshot.to_dict(),
        "delta": delta.to_dict(),
        "regression_reasons": list(deduped_reasons),
        "worker_concurrency_used": worker_count,
    }
    report_sha256 = _sha256_canonical_json(digest_payload)

    return MultimodalAVDeltaReport(
        schema_version=SCHEMA_VERSION,
        passed=passed,
        exit_code=exit_code,
        verification_level=verification_level,
        report_sha256=report_sha256,
        baseline=baseline_snapshot,
        candidate=candidate_snapshot,
        delta=delta,
        regression_reasons=deduped_reasons,
        worker_concurrency_used=worker_count,
    )
