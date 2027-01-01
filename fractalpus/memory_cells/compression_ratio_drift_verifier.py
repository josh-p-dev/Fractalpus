"""Cross-Shift Selective Context Compression-Ratio & Anchor-Retention Drift Verifier (GT-1 #9195).

Pure Python 3.10+ stdlib module that verifies cross-shift selective context
compression health across consecutive shift windows:
- Fails closed on empty windows, zero input bytes, and negative/invalid values.
- Enforces compression-ratio ceiling bounds with exact failing shift diagnostics.
- Enforces mandatory anchor-retention invariants with exact failing shift diagnostics.
- Detects multi-shift gradual ratio bloat trends via least-squares slope and
  baseline-relative ratio drift even when individual shifts stay under the ceiling.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION",
    "CompressionDriftVerdict",
    "CompressionWindowSample",
    "verify_compression_ratio_drift",
]

COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION = "gt1.compression_ratio_drift_verifier.v1"


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record_first_failure(current: int | None, candidate: int) -> int:
    if current is None:
        return candidate
    return current


def _linear_slope(points: Sequence[tuple[float, float]]) -> float | None:
    """Compute ordinary least-squares slope over ``(x, y)`` pairs."""
    n = len(points)
    if n < 2:
        return None
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    denom = sum((x - mean_x) ** 2 for x, _ in points)
    if denom == 0.0:
        return None
    numer = sum((x - mean_x) * (y - mean_y) for x, y in points)
    return numer / denom


def _resolve_status(
    *,
    has_invalid: bool,
    has_bloat: bool,
    has_anchor_drop: bool,
    has_trend_drift: bool,
) -> str:
    categories = sum((has_invalid, has_bloat, has_anchor_drop, has_trend_drift))
    if categories == 0:
        return "ok"
    if categories > 1:
        return "drift_failed"
    if has_invalid:
        return "invalid_input"
    if has_bloat:
        return "ratio_bloat"
    if has_anchor_drop:
        return "anchor_retention_drop"
    return "gradual_ratio_drift"


@dataclass(frozen=True)
class CompressionWindowSample:
    """Compression ratio and anchor-retention measurements for a single shift."""

    shift_index: int
    input_bytes: int
    compressed_bytes: int
    mandatory_anchors_total: int
    mandatory_anchors_retained: int
    shift_id: str = ""
    timestamp: str = ""

    @property
    def compression_ratio(self) -> float | None:
        """Return ``compressed_bytes / input_bytes`` when valid and positive."""
        if (
            not _is_valid_int(self.input_bytes)
            or not _is_valid_int(self.compressed_bytes)
            or self.input_bytes <= 0
            or self.compressed_bytes < 0
        ):
            return None
        return self.compressed_bytes / self.input_bytes

    @property
    def anchor_retention_rate(self) -> float | None:
        """Return ``mandatory_anchors_retained / mandatory_anchors_total`` when valid."""
        if (
            not _is_valid_int(self.mandatory_anchors_total)
            or not _is_valid_int(self.mandatory_anchors_retained)
            or self.mandatory_anchors_total < 0
            or self.mandatory_anchors_retained < 0
            or self.mandatory_anchors_retained > self.mandatory_anchors_total
        ):
            return None
        if self.mandatory_anchors_total == 0:
            return 1.0
        return self.mandatory_anchors_retained / self.mandatory_anchors_total

    def to_dict(self) -> dict[str, Any]:
        """Serialize this sample to a JSON-compatible dictionary."""
        return {
            "shift_index": self.shift_index,
            "shift_id": self.shift_id,
            "input_bytes": self.input_bytes,
            "compressed_bytes": self.compressed_bytes,
            "compression_ratio": self.compression_ratio,
            "mandatory_anchors_total": self.mandatory_anchors_total,
            "mandatory_anchors_retained": self.mandatory_anchors_retained,
            "anchor_retention_rate": self.anchor_retention_rate,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_report(
        cls,
        shift_index: int,
        report: Any,
        *,
        shift_id: str = "",
        timestamp: str = "",
    ) -> CompressionWindowSample:
        """Construct a sample from a ``CompressionFidelityReport``-like object."""
        input_bytes = getattr(report, "original_bytes", -1)
        compressed_bytes = getattr(report, "compressed_bytes", -1)
        total_anchors = getattr(report, "mandatory_anchor_count", 0)
        preserved = getattr(report, "preserved_anchors", ())
        retained_anchors = len(preserved) if isinstance(preserved, Sequence) and not isinstance(preserved, (str, bytes)) else -1
        resolved_ts = timestamp or str(getattr(report, "scored_at_utc", "") or _utc_now_iso())
        resolved_id = shift_id or str(getattr(report, "source_id", "") or "")
        return cls(
            shift_index=shift_index,
            input_bytes=input_bytes,
            compressed_bytes=compressed_bytes,
            mandatory_anchors_total=total_anchors,
            mandatory_anchors_retained=retained_anchors,
            shift_id=resolved_id,
            timestamp=resolved_ts,
        )


@dataclass(frozen=True)
class CompressionDriftVerdict:
    """Fail-closed verdict returned by ``verify_compression_ratio_drift``."""

    schema_version: str
    ok: bool
    drift_detected: bool
    status: str
    shifts_checked: int
    failing_shift_index: int | None
    bloat_shifts: tuple[int, ...]
    anchor_drop_shifts: tuple[int, ...]
    trend_drift_shifts: tuple[int, ...]
    baseline_ratio: float | None
    final_ratio: float | None
    peak_ratio: float | None
    ratio_delta: float | None
    ratio_slope: float | None
    min_anchor_retention_observed: float | None
    errors: tuple[str, ...]
    shift_diagnostics: tuple[dict[str, Any], ...]
    created_at: str
    rail: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this verdict to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "drift_detected": self.drift_detected,
            "status": self.status,
            "shifts_checked": self.shifts_checked,
            "failing_shift_index": self.failing_shift_index,
            "bloat_shifts": list(self.bloat_shifts),
            "anchor_drop_shifts": list(self.anchor_drop_shifts),
            "trend_drift_shifts": list(self.trend_drift_shifts),
            "baseline_ratio": self.baseline_ratio,
            "final_ratio": self.final_ratio,
            "peak_ratio": self.peak_ratio,
            "ratio_delta": self.ratio_delta,
            "ratio_slope": self.ratio_slope,
            "min_anchor_retention_observed": self.min_anchor_retention_observed,
            "errors": list(self.errors),
            "shift_diagnostics": [dict(entry) for entry in self.shift_diagnostics],
            "created_at": self.created_at,
            "rail": self.rail,
        }


def _fail_verdict(
    *,
    status: str,
    shifts_checked: int,
    failing_shift_index: int | None,
    bloat_shifts: tuple[int, ...] = (),
    anchor_drop_shifts: tuple[int, ...] = (),
    trend_drift_shifts: tuple[int, ...] = (),
    baseline_ratio: float | None = None,
    final_ratio: float | None = None,
    peak_ratio: float | None = None,
    ratio_delta: float | None = None,
    ratio_slope: float | None = None,
    min_anchor_retention_observed: float | None = None,
    errors: tuple[str, ...] = (),
    shift_diagnostics: tuple[dict[str, Any], ...] = (),
    rail: bool = False,
) -> CompressionDriftVerdict:
    return CompressionDriftVerdict(
        schema_version=COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION,
        ok=False,
        drift_detected=True,
        status=status,
        shifts_checked=shifts_checked,
        failing_shift_index=failing_shift_index,
        bloat_shifts=bloat_shifts,
        anchor_drop_shifts=anchor_drop_shifts,
        trend_drift_shifts=trend_drift_shifts,
        baseline_ratio=baseline_ratio,
        final_ratio=final_ratio,
        peak_ratio=peak_ratio,
        ratio_delta=ratio_delta,
        ratio_slope=ratio_slope,
        min_anchor_retention_observed=min_anchor_retention_observed,
        errors=errors,
        shift_diagnostics=shift_diagnostics,
        created_at=_utc_now_iso(),
        rail=rail,
    )


def verify_compression_ratio_drift(
    samples: Sequence[CompressionWindowSample],
    *,
    ratio_ceiling: float = 0.75,
    anchor_retention_floor: float = 1.0,
    ratio_slope_threshold: float | None = 0.05,
    baseline_drift_threshold: float | None = 0.15,
    rail: bool = False,
) -> CompressionDriftVerdict:
    """Verify cross-shift compression ratios and mandatory anchor retention.

    Fails closed on:
    - Empty or non-sequence sample windows.
    - Invalid thresholds or non-finite values.
    - Zero ``input_bytes``, negative byte/anchor counts, or ``retained > total``.
    - Any shift whose compression ratio exceeds ``ratio_ceiling``.
    - Any shift whose anchor-retention rate falls below ``anchor_retention_floor``.
    - Multi-shift gradual ratio bloat where least-squares slope exceeds
      ``ratio_slope_threshold`` or cumulative increase from baseline exceeds
      ``baseline_drift_threshold``.
    """
    if isinstance(samples, (str, bytes)) or not isinstance(samples, Sequence):
        return _fail_verdict(
            status="invalid_input",
            shifts_checked=0,
            failing_shift_index=None,
            errors=(f"Expected a sequence of CompressionWindowSample, got {type(samples).__name__}.",),
            rail=rail,
        )

    if len(samples) == 0:
        return _fail_verdict(
            status="empty_window",
            shifts_checked=0,
            failing_shift_index=None,
            errors=("At least one CompressionWindowSample is required.",),
            rail=rail,
        )

    if not _is_valid_finite_number(ratio_ceiling) or float(ratio_ceiling) <= 0.0:
        return _fail_verdict(
            status="invalid_input",
            shifts_checked=0,
            failing_shift_index=None,
            errors=(f"ratio_ceiling must be a positive finite number, got {ratio_ceiling!r}.",),
            rail=rail,
        )

    if not _is_valid_finite_number(anchor_retention_floor) or not (
        0.0 <= float(anchor_retention_floor) <= 1.0
    ):
        return _fail_verdict(
            status="invalid_input",
            shifts_checked=0,
            failing_shift_index=None,
            errors=(
                "anchor_retention_floor must be a finite number in [0.0, 1.0], "
                f"got {anchor_retention_floor!r}."
            ),
            rail=rail,
        )

    if ratio_slope_threshold is not None and (
        not _is_valid_finite_number(ratio_slope_threshold) or float(ratio_slope_threshold) < 0.0
    ):
        return _fail_verdict(
            status="invalid_input",
            shifts_checked=0,
            failing_shift_index=None,
            errors=(
                "ratio_slope_threshold must be None or a non-negative finite number, "
                f"got {ratio_slope_threshold!r}."
            ),
            rail=rail,
        )

    if baseline_drift_threshold is not None and (
        not _is_valid_finite_number(baseline_drift_threshold)
        or float(baseline_drift_threshold) < 0.0
    ):
        return _fail_verdict(
            status="invalid_input",
            shifts_checked=0,
            failing_shift_index=None,
            errors=(
                "baseline_drift_threshold must be None or a non-negative finite number, "
                f"got {baseline_drift_threshold!r}."
            ),
            rail=rail,
        )

    ceiling = float(ratio_ceiling)
    retention_floor = float(anchor_retention_floor)
    slope_limit = float(ratio_slope_threshold) if ratio_slope_threshold is not None else None
    delta_limit = float(baseline_drift_threshold) if baseline_drift_threshold is not None else None

    bloat_shifts: list[int] = []
    anchor_drop_shifts: list[int] = []
    trend_drift_shifts: list[int] = []
    errors: list[str] = []
    shift_diagnostics: list[dict[str, Any]] = []
    valid_points: list[tuple[float, float]] = []
    valid_shift_indices: list[int] = []
    valid_ratios: list[float] = []
    retention_rates: list[float] = []

    has_invalid = False
    failing_shift_index: int | None = None

    for pos, sample in enumerate(samples):
        if not isinstance(sample, CompressionWindowSample):
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, pos)
            msg = (
                f"Shift position {pos}: expected CompressionWindowSample, "
                f"got {type(sample).__name__}."
            )
            errors.append(msg)
            shift_diagnostics.append(
                {
                    "shift_index": pos,
                    "compression_ratio": None,
                    "anchor_retention_rate": None,
                    "issues": [msg],
                }
            )
            continue

        if not _is_valid_int(sample.shift_index) or sample.shift_index < 0:
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, pos)
            msg = (
                f"Shift position {pos}: shift_index must be a non-negative integer, "
                f"got {sample.shift_index!r}."
            )
            errors.append(msg)
            shift_diagnostics.append(
                {
                    "shift_index": pos,
                    "compression_ratio": None,
                    "anchor_retention_rate": None,
                    "issues": [msg],
                }
            )
            continue

        shift_idx = sample.shift_index
        issues: list[str] = []
        row_invalid = False

        if not _is_valid_int(sample.input_bytes) or sample.input_bytes < 0:
            row_invalid = True
            issues.append(
                f"Shift {shift_idx}: input_bytes must be a non-negative integer, "
                f"got {sample.input_bytes!r}."
            )
        elif sample.input_bytes == 0:
            row_invalid = True
            issues.append(
                f"Shift {shift_idx}: zero input_bytes (cannot compute bounded compression ratio)."
            )

        if not _is_valid_int(sample.compressed_bytes) or sample.compressed_bytes < 0:
            row_invalid = True
            issues.append(
                f"Shift {shift_idx}: compressed_bytes must be a non-negative integer, "
                f"got {sample.compressed_bytes!r}."
            )

        if (
            not _is_valid_int(sample.mandatory_anchors_total)
            or sample.mandatory_anchors_total < 0
        ):
            row_invalid = True
            issues.append(
                f"Shift {shift_idx}: mandatory_anchors_total must be a non-negative integer, "
                f"got {sample.mandatory_anchors_total!r}."
            )

        if (
            not _is_valid_int(sample.mandatory_anchors_retained)
            or sample.mandatory_anchors_retained < 0
        ):
            row_invalid = True
            issues.append(
                f"Shift {shift_idx}: mandatory_anchors_retained must be a non-negative integer, "
                f"got {sample.mandatory_anchors_retained!r}."
            )
        elif (
            _is_valid_int(sample.mandatory_anchors_total)
            and sample.mandatory_anchors_total >= 0
            and sample.mandatory_anchors_retained > sample.mandatory_anchors_total
        ):
            row_invalid = True
            issues.append(
                f"Shift {shift_idx}: mandatory_anchors_retained "
                f"({sample.mandatory_anchors_retained}) exceeds mandatory_anchors_total "
                f"({sample.mandatory_anchors_total})."
            )

        if row_invalid:
            has_invalid = True
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            errors.extend(issues)
            shift_diagnostics.append(
                {
                    "shift_index": shift_idx,
                    "shift_id": sample.shift_id,
                    "compression_ratio": sample.compression_ratio,
                    "anchor_retention_rate": sample.anchor_retention_rate,
                    "issues": issues,
                }
            )
            continue

        ratio = sample.compressed_bytes / sample.input_bytes
        retention = (
            1.0
            if sample.mandatory_anchors_total == 0
            else sample.mandatory_anchors_retained / sample.mandatory_anchors_total
        )

        valid_points.append((float(shift_idx), ratio))
        valid_shift_indices.append(shift_idx)
        valid_ratios.append(ratio)
        retention_rates.append(retention)

        if ratio > ceiling:
            bloat_shifts.append(shift_idx)
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            issues.append(
                f"Shift {shift_idx}: compression ratio bloat "
                f"({ratio:.4f} > ceiling {ceiling:.4f}; "
                f"compressed_bytes={sample.compressed_bytes}, input_bytes={sample.input_bytes})."
            )

        if retention < retention_floor:
            anchor_drop_shifts.append(shift_idx)
            failing_shift_index = _record_first_failure(failing_shift_index, shift_idx)
            issues.append(
                f"Shift {shift_idx}: mandatory anchor retention drop "
                f"({retention:.4f} < floor {retention_floor:.4f}; "
                f"retained={sample.mandatory_anchors_retained}/{sample.mandatory_anchors_total})."
            )

        errors.extend(issues)
        shift_diagnostics.append(
            {
                "shift_index": shift_idx,
                "shift_id": sample.shift_id,
                "compression_ratio": round(ratio, 6),
                "anchor_retention_rate": round(retention, 6),
                "input_bytes": sample.input_bytes,
                "compressed_bytes": sample.compressed_bytes,
                "mandatory_anchors_retained": sample.mandatory_anchors_retained,
                "mandatory_anchors_total": sample.mandatory_anchors_total,
                "issues": issues,
            }
        )

    baseline_ratio = round(valid_ratios[0], 6) if valid_ratios else None
    final_ratio = round(valid_ratios[-1], 6) if valid_ratios else None
    peak_ratio = round(max(valid_ratios), 6) if valid_ratios else None
    ratio_delta = (
        round(valid_ratios[-1] - valid_ratios[0], 6) if len(valid_ratios) >= 2 else (0.0 if valid_ratios else None)
    )
    raw_slope = _linear_slope(valid_points)
    ratio_slope = round(raw_slope, 6) if raw_slope is not None else None
    min_retention = round(min(retention_rates), 6) if retention_rates else None

    # Multi-shift gradual bloat trend detection.
    if len(valid_ratios) >= 2:
        base = valid_ratios[0]
        if delta_limit is not None:
            for idx, ratio in zip(valid_shift_indices[1:], valid_ratios[1:]):
                delta = ratio - base
                if delta > delta_limit:
                    if idx not in trend_drift_shifts:
                        trend_drift_shifts.append(idx)
                    failing_shift_index = _record_first_failure(failing_shift_index, idx)
                    msg = (
                        f"Shift {idx}: gradual compression ratio drift from baseline "
                        f"({ratio:.4f} - {base:.4f} = +{delta:.4f} > threshold {delta_limit:.4f})."
                    )
                    errors.append(msg)
                    for diag in shift_diagnostics:
                        if diag.get("shift_index") == idx:
                            diag["issues"].append(msg)
                            break

        if slope_limit is not None and raw_slope is not None and raw_slope > slope_limit:
            # Mark the latest shift contributing to the upward slope if none marked yet.
            slope_shift = valid_shift_indices[-1]
            if not trend_drift_shifts:
                trend_drift_shifts.append(slope_shift)
            failing_shift_index = _record_first_failure(failing_shift_index, slope_shift)
            msg = (
                f"Shifts {valid_shift_indices[0]}..{slope_shift}: upward compression ratio slope "
                f"({raw_slope:.4f}/shift > threshold {slope_limit:.4f}/shift)."
            )
            errors.append(msg)
            for diag in shift_diagnostics:
                if diag.get("shift_index") == slope_shift:
                    diag["issues"].append(msg)
                    break

    bloat_tuple = tuple(bloat_shifts)
    anchor_drop_tuple = tuple(anchor_drop_shifts)
    trend_tuple = tuple(sorted(trend_drift_shifts))
    status = _resolve_status(
        has_invalid=has_invalid,
        has_bloat=bool(bloat_tuple),
        has_anchor_drop=bool(anchor_drop_tuple),
        has_trend_drift=bool(trend_tuple),
    )

    if status == "ok":
        return CompressionDriftVerdict(
            schema_version=COMPRESSION_RATIO_DRIFT_SCHEMA_VERSION,
            ok=True,
            drift_detected=False,
            status="ok",
            shifts_checked=len(samples),
            failing_shift_index=None,
            bloat_shifts=(),
            anchor_drop_shifts=(),
            trend_drift_shifts=(),
            baseline_ratio=baseline_ratio,
            final_ratio=final_ratio,
            peak_ratio=peak_ratio,
            ratio_delta=ratio_delta,
            ratio_slope=ratio_slope,
            min_anchor_retention_observed=min_retention,
            errors=(),
            shift_diagnostics=tuple(shift_diagnostics),
            created_at=_utc_now_iso(),
            rail=rail,
        )

    return _fail_verdict(
        status=status,
        shifts_checked=len(samples),
        failing_shift_index=failing_shift_index,
        bloat_shifts=bloat_tuple,
        anchor_drop_shifts=anchor_drop_tuple,
        trend_drift_shifts=trend_tuple,
        baseline_ratio=baseline_ratio,
        final_ratio=final_ratio,
        peak_ratio=peak_ratio,
        ratio_delta=ratio_delta,
        ratio_slope=ratio_slope,
        min_anchor_retention_observed=min_retention,
        errors=tuple(errors),
        shift_diagnostics=tuple(shift_diagnostics),
        rail=rail,
    )
