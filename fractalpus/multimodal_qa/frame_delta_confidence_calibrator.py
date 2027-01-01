"""Pure-stdlib multimodal frame-delta confidence calibrator.

Calibrates raw visual frame-delta metrics (changed pixel ratio, mean absolute
difference, optional raw confidence) against configurable noise floors, enforces
fail-closed handling for invalid or non-finite inputs, and maps provenance onto
the strict Honesty Ladder (``unit_verified`` vs ``live_verified``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

from .types import (
    HOSTED_JEV_ALLOWED_PROVENANCES,
    assert_privacy_safe_path,
    scrub_local_path,
    scrub_value,
)

SCHEMA_VERSION = "1.0"
DEFAULT_NOISE_FLOOR_RATIO = 0.005
DEFAULT_NOISE_FLOOR_MAD = 0.005

# Only real live capture provenances may earn ``live_verified`` when calibrated
# frame-delta signal exceeds configured noise floors. Synthetic/static/dry-run
# and unknown provenances remain ``unit_verified``.
LIVE_VERIFIABLE_PROVENANCES: frozenset[str] = frozenset(
    {
        "live_execution",
        "local_ephemeral_only",
        "wgc_pixels",
        "dxgi_pixels",
        "live_capture",
    }
)


def _is_valid_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class FrameDeltaCalibrationResult:
    """Structured result envelope for frame-delta confidence calibration."""

    schema_version: str
    timestamp_utc: str
    calibrated: bool
    status: str
    decision: str
    verification_tier: str
    provenance: str
    above_noise_floor: bool
    calibrated_confidence: float
    raw_confidence: float | None
    changed_pixel_ratio: float | None
    mean_abs_diff: float | None
    noise_floor_ratio: float | None
    noise_floor_mad: float | None
    ratio_snr: float | None
    mad_snr: float | None
    combined_snr: float | None
    signal_margin_ratio: float | None
    signal_margin_mad: float | None
    issues: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a privacy-scrubbed JSON-compatible dictionary."""
        return scrub_value(
            {
                "schema_version": self.schema_version,
                "timestamp_utc": self.timestamp_utc,
                "calibrated": bool(self.calibrated),
                "status": self.status,
                "decision": self.decision,
                "verification_tier": self.verification_tier,
                "provenance": self.provenance,
                "above_noise_floor": bool(self.above_noise_floor),
                "calibrated_confidence": self.calibrated_confidence,
                "raw_confidence": self.raw_confidence,
                "changed_pixel_ratio": self.changed_pixel_ratio,
                "mean_abs_diff": self.mean_abs_diff,
                "noise_floor_ratio": self.noise_floor_ratio,
                "noise_floor_mad": self.noise_floor_mad,
                "ratio_snr": self.ratio_snr,
                "mad_snr": self.mad_snr,
                "combined_snr": self.combined_snr,
                "signal_margin_ratio": self.signal_margin_ratio,
                "signal_margin_mad": self.signal_margin_mad,
                "issues": list(self.issues),
                "summary": self.summary,
            }
        )


def write_calibration_receipt(
    receipt_path: str | Path,
    result: FrameDeltaCalibrationResult,
) -> Path:
    """Atomically write a privacy-scrubbed calibration receipt JSON file."""
    assert_privacy_safe_path(receipt_path)
    out_path = Path(receipt_path)
    atomic_write_json(out_path, result.to_dict())
    return out_path


def _hold_result(
    *,
    provenance: str,
    issues: list[str],
    raw_confidence: float | None,
    changed_pixel_ratio: float | None,
    mean_abs_diff: float | None,
    noise_floor_ratio: float | None,
    noise_floor_mad: float | None,
    receipt_path: str | Path | None,
) -> FrameDeltaCalibrationResult:
    safe_issues = tuple(scrub_local_path(item) for item in issues)
    res = FrameDeltaCalibrationResult(
        schema_version=SCHEMA_VERSION,
        timestamp_utc=_utc_now_iso(),
        calibrated=False,
        status="hold",
        decision="hold",
        verification_tier="unit_verified",
        provenance=provenance,
        above_noise_floor=False,
        calibrated_confidence=0.0,
        raw_confidence=raw_confidence,
        changed_pixel_ratio=changed_pixel_ratio,
        mean_abs_diff=mean_abs_diff,
        noise_floor_ratio=noise_floor_ratio,
        noise_floor_mad=noise_floor_mad,
        ratio_snr=None,
        mad_snr=None,
        combined_snr=None,
        signal_margin_ratio=None,
        signal_margin_mad=None,
        issues=safe_issues,
        summary=scrub_local_path(
            f"HOLD: frame-delta calibration failed closed ({', '.join(safe_issues)})."
        ),
    )
    if receipt_path is not None:
        write_calibration_receipt(receipt_path, res)
    return res


def calibrate_frame_delta_confidence(
    changed_pixel_ratio: float | None,
    mean_abs_diff: float | None,
    *,
    noise_floor_ratio: float = DEFAULT_NOISE_FLOOR_RATIO,
    noise_floor_mad: float = DEFAULT_NOISE_FLOOR_MAD,
    raw_confidence: float | None = None,
    provenance: str = "synthetic_render",
    receipt_path: str | Path | None = None,
) -> FrameDeltaCalibrationResult:
    """Calibrate frame-delta confidence against noise floors with strict honesty tiering."""
    norm_prov = provenance.strip() if isinstance(provenance, str) else ""
    issues: list[str] = []

    if not norm_prov:
        issues.append("missing_provenance")
        norm_prov = "unknown"

    ratio_val: float | None = None
    if changed_pixel_ratio is None:
        issues.append("missing_changed_pixel_ratio")
    elif not _is_valid_number(changed_pixel_ratio):
        issues.append("invalid_changed_pixel_ratio")
    else:
        ratio_val = float(changed_pixel_ratio)
        if not (0.0 <= ratio_val <= 1.0):
            issues.append("changed_pixel_ratio_out_of_range")

    mad_val: float | None = None
    if mean_abs_diff is None:
        issues.append("missing_mean_abs_diff")
    elif not _is_valid_number(mean_abs_diff):
        issues.append("invalid_mean_abs_diff")
    else:
        mad_val = float(mean_abs_diff)
        if mad_val < 0.0:
            issues.append("mean_abs_diff_negative")

    floor_ratio_val: float | None = None
    if not _is_valid_number(noise_floor_ratio):
        issues.append("invalid_noise_floor_ratio")
    else:
        floor_ratio_val = float(noise_floor_ratio)
        if not (0.0 < floor_ratio_val <= 1.0):
            issues.append("noise_floor_ratio_out_of_range")

    floor_mad_val: float | None = None
    if not _is_valid_number(noise_floor_mad):
        issues.append("invalid_noise_floor_mad")
    else:
        floor_mad_val = float(noise_floor_mad)
        if floor_mad_val <= 0.0:
            issues.append("noise_floor_mad_must_be_positive")

    raw_conf_val: float | None = None
    if raw_confidence is not None:
        if not _is_valid_number(raw_confidence):
            issues.append("invalid_raw_confidence")
        else:
            raw_conf_val = float(raw_confidence)
            if not (0.0 <= raw_conf_val <= 1.0):
                issues.append("raw_confidence_out_of_range")

    if issues:
        return _hold_result(
            provenance=norm_prov,
            issues=issues,
            raw_confidence=raw_conf_val,
            changed_pixel_ratio=ratio_val,
            mean_abs_diff=mad_val,
            noise_floor_ratio=floor_ratio_val,
            noise_floor_mad=floor_mad_val,
            receipt_path=receipt_path,
        )

    assert ratio_val is not None
    assert mad_val is not None
    assert floor_ratio_val is not None
    assert floor_mad_val is not None

    ratio_snr = ratio_val / floor_ratio_val
    mad_snr = mad_val / floor_mad_val
    combined_snr = min(ratio_snr, mad_snr)
    margin_ratio = ratio_val - floor_ratio_val
    margin_mad = mad_val - floor_mad_val
    above_floor = (ratio_val > floor_ratio_val) and (mad_val > floor_mad_val)

    if above_floor:
        snr_conf = 1.0 - math.exp(-0.5 * max(0.0, combined_snr - 1.0))
        if raw_conf_val is not None:
            calibrated_conf = (0.7 * snr_conf) + (0.3 * raw_conf_val)
        else:
            calibrated_conf = snr_conf
        status = "pass"
        decision = "act"
    else:
        sub_floor_conf = 0.25 * max(0.0, min(ratio_snr, mad_snr, 1.0))
        if raw_conf_val is not None:
            calibrated_conf = min(0.25, (0.7 * sub_floor_conf) + (0.3 * raw_conf_val * sub_floor_conf))
        else:
            calibrated_conf = sub_floor_conf
        status = "fail"
        decision = "hold"
        issues.append("signal_below_noise_floor")

    calibrated_conf = round(max(0.0, min(1.0, calibrated_conf)), 6)

    # Strict Honesty Ladder: synthetic / static / unknown provenances stay unit_verified.
    is_live_provenance = (
        norm_prov in LIVE_VERIFIABLE_PROVENANCES
        and norm_prov not in HOSTED_JEV_ALLOWED_PROVENANCES
    )
    verification_tier = (
        "live_verified" if (above_floor and is_live_provenance) else "unit_verified"
    )

    safe_issues = tuple(scrub_local_path(item) for item in issues)
    summary = (
        f"PASS: frame-delta signal above noise floor "
        f"(snr={round(combined_snr, 4)}, conf={calibrated_conf}, tier={verification_tier})."
        if above_floor
        else f"FAIL: frame-delta signal suppressed at/below noise floor "
        f"(snr={round(combined_snr, 4)}, conf={calibrated_conf}, tier={verification_tier})."
    )

    res = FrameDeltaCalibrationResult(
        schema_version=SCHEMA_VERSION,
        timestamp_utc=_utc_now_iso(),
        calibrated=True,
        status=status,
        decision=decision,
        verification_tier=verification_tier,
        provenance=norm_prov,
        above_noise_floor=above_floor,
        calibrated_confidence=calibrated_conf,
        raw_confidence=raw_conf_val,
        changed_pixel_ratio=round(ratio_val, 6),
        mean_abs_diff=round(mad_val, 6),
        noise_floor_ratio=round(floor_ratio_val, 6),
        noise_floor_mad=round(floor_mad_val, 6),
        ratio_snr=round(ratio_snr, 6),
        mad_snr=round(mad_snr, 6),
        combined_snr=round(combined_snr, 6),
        signal_margin_ratio=round(margin_ratio, 6),
        signal_margin_mad=round(margin_mad, 6),
        issues=safe_issues,
        summary=scrub_local_path(summary),
    )
    if receipt_path is not None:
        write_calibration_receipt(receipt_path, res)
    return res


__all__ = [
    "DEFAULT_NOISE_FLOOR_MAD",
    "DEFAULT_NOISE_FLOOR_RATIO",
    "LIVE_VERIFIABLE_PROVENANCES",
    "SCHEMA_VERSION",
    "FrameDeltaCalibrationResult",
    "calibrate_frame_delta_confidence",
    "write_calibration_receipt",
]
