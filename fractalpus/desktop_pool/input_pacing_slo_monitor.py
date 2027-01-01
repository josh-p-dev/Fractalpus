"""Input Pacing SLO Watchdog for desktop-pool OS hardware input telemetry.

Pure Python 3.11+ stdlib module + ``fractalpus.fs_atomic``:
- Computes OS hardware input latency percentiles (``p50``, ``p95``, ``p99``).
- Computes frame-pacing jitter (inter-frame delta spread, max-min range, p95 jitter).
- Enforces strict ``< 16.0ms`` human-input-yield SLO compliance.
- Fails closed on malformed inputs (non-finite, negative, bool), empty sample sets,
  or any threshold breach with explicit reason codes.
- Writes receipts atomically via ``fractalpus.fs_atomic.atomic_write_json``.

Zero third-party runtime imports, zero ``fractalpus.ghost_hands`` imports, and zero
invented concurrency caps.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.hardware_input_profiler import (
    HardwareInputEvent,
    HardwareInputProfile,
    profile_hardware_input_events,
)
from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "DEFAULT_HUMAN_YIELD_SLO_MS",
    "DEFAULT_MAX_FRAME_JITTER_P95_MS",
    "DEFAULT_MAX_FRAME_JITTER_RANGE_MS",
    "DEFAULT_MAX_P50_LATENCY_MS",
    "DEFAULT_MAX_P95_LATENCY_MS",
    "DEFAULT_MAX_P99_LATENCY_MS",
    "InputPacingSLOConfig",
    "InputPacingSLOReceipt",
    "InputPacingSample",
    "build_hardware_input_profile_from_events",
    "compute_percentile",
    "evaluate_input_pacing_slo",
    "write_input_pacing_slo_receipt",
]

DEFAULT_HUMAN_YIELD_SLO_MS: float = 16.0
DEFAULT_MAX_P50_LATENCY_MS: float = 8.0
DEFAULT_MAX_P95_LATENCY_MS: float = 12.0
DEFAULT_MAX_P99_LATENCY_MS: float = 15.0
DEFAULT_MAX_FRAME_JITTER_P95_MS: float = 4.0
DEFAULT_MAX_FRAME_JITTER_RANGE_MS: float = 8.0


def _is_valid_finite_number(value: Any) -> bool:
    """Return True only for finite non-bool int/float values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_valid_non_negative(value: Any) -> bool:
    """Return True only for finite non-bool non-negative int/float values."""
    return _is_valid_finite_number(value) and float(value) >= 0.0


def _is_valid_positive(value: Any) -> bool:
    """Return True only for finite non-bool strictly positive int/float values."""
    return _is_valid_finite_number(value) and float(value) > 0.0


def compute_percentile(values: Sequence[float], percentile: float) -> float:
    """Compute linear-interpolated percentile in ``[0.0, 100.0]`` over non-empty finite values."""
    if not values:
        raise ValueError("values must be non-empty")
    if not _is_valid_finite_number(percentile) or not (0.0 <= float(percentile) <= 100.0):
        raise ValueError(f"percentile must be finite in [0, 100], got {percentile!r}")
    for val in values:
        if not _is_valid_finite_number(val):
            raise ValueError(f"percentile input must be finite non-bool number, got {val!r}")
    sorted_vals = sorted(float(v) for v in values)
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (float(percentile) / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_vals[lo]
    weight = rank - lo
    return sorted_vals[lo] + weight * (sorted_vals[hi] - sorted_vals[lo])


@dataclass(frozen=True)
class InputPacingSample:
    """Single hardware input pacing observation."""

    timestamp_ms: float
    input_latency_ms: float
    yield_latency_ms: float | None = None
    seat_id: str = ""


@dataclass(frozen=True)
class InputPacingSLOConfig:
    """Thresholds for input latency percentiles, frame-pacing jitter, and human-yield SLO."""

    max_p50_latency_ms: float = DEFAULT_MAX_P50_LATENCY_MS
    max_p95_latency_ms: float = DEFAULT_MAX_P95_LATENCY_MS
    max_p99_latency_ms: float = DEFAULT_MAX_P99_LATENCY_MS
    max_frame_jitter_p95_ms: float = DEFAULT_MAX_FRAME_JITTER_P95_MS
    max_frame_jitter_range_ms: float = DEFAULT_MAX_FRAME_JITTER_RANGE_MS
    human_yield_slo_ms: float = DEFAULT_HUMAN_YIELD_SLO_MS

    def __post_init__(self) -> None:
        for field_name in (
            "max_p50_latency_ms",
            "max_p95_latency_ms",
            "max_p99_latency_ms",
            "max_frame_jitter_p95_ms",
            "max_frame_jitter_range_ms",
            "human_yield_slo_ms",
        ):
            val = getattr(self, field_name)
            if not _is_valid_positive(val):
                raise ValueError(f"{field_name} must be finite and positive, got {val!r}")


@dataclass(frozen=True)
class InputPacingSLOReceipt:
    """Evaluation receipt for input pacing SLO compliance."""

    passed: bool
    sample_count: int
    p50_latency_ms: float | None
    p95_latency_ms: float | None
    p99_latency_ms: float | None
    frame_jitter_p95_ms: float | None
    frame_jitter_range_ms: float | None
    mean_frame_delta_ms: float | None
    max_yield_latency_ms: float | None
    human_yield_slo_ms: float
    human_yield_slo_compliant: bool
    anomalies: tuple[str, ...]
    reason: str
    seat_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "sample_count": self.sample_count,
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "p99_latency_ms": self.p99_latency_ms,
            "frame_jitter_p95_ms": self.frame_jitter_p95_ms,
            "frame_jitter_range_ms": self.frame_jitter_range_ms,
            "mean_frame_delta_ms": self.mean_frame_delta_ms,
            "max_yield_latency_ms": self.max_yield_latency_ms,
            "human_yield_slo_ms": self.human_yield_slo_ms,
            "human_yield_slo_compliant": self.human_yield_slo_compliant,
            "anomalies": list(self.anomalies),
            "reason": self.reason,
            "seat_id": self.seat_id,
        }


def _fail_receipt(
    *,
    sample_count: int,
    anomalies: Sequence[str],
    human_yield_slo_ms: float,
    seat_id: str,
    p50_latency_ms: float | None = None,
    p95_latency_ms: float | None = None,
    p99_latency_ms: float | None = None,
    frame_jitter_p95_ms: float | None = None,
    frame_jitter_range_ms: float | None = None,
    mean_frame_delta_ms: float | None = None,
    max_yield_latency_ms: float | None = None,
    human_yield_slo_compliant: bool = False,
) -> InputPacingSLOReceipt:
    deduped = tuple(dict.fromkeys(anomalies))
    return InputPacingSLOReceipt(
        passed=False,
        sample_count=sample_count,
        p50_latency_ms=p50_latency_ms,
        p95_latency_ms=p95_latency_ms,
        p99_latency_ms=p99_latency_ms,
        frame_jitter_p95_ms=frame_jitter_p95_ms,
        frame_jitter_range_ms=frame_jitter_range_ms,
        mean_frame_delta_ms=mean_frame_delta_ms,
        max_yield_latency_ms=max_yield_latency_ms,
        human_yield_slo_ms=human_yield_slo_ms,
        human_yield_slo_compliant=human_yield_slo_compliant,
        anomalies=deduped,
        reason=deduped[0] if deduped else "slo_failed",
        seat_id=seat_id,
    )


def evaluate_input_pacing_slo(
    samples: Sequence[InputPacingSample],
    *,
    config: InputPacingSLOConfig | None = None,
    seat_id: str = "",
) -> InputPacingSLOReceipt:
    """Evaluate hardware input latency percentiles, frame-pacing jitter, and <16ms yield SLO."""
    resolved = config if config is not None else InputPacingSLOConfig()
    resolved_seat = seat_id if isinstance(seat_id, str) else ""

    if not isinstance(samples, Sequence) or isinstance(samples, (str, bytes)):
        return _fail_receipt(
            sample_count=0,
            anomalies=("malformed_telemetry",),
            human_yield_slo_ms=resolved.human_yield_slo_ms,
            seat_id=resolved_seat,
        )

    if len(samples) == 0:
        return _fail_receipt(
            sample_count=0,
            anomalies=("empty_sample_set",),
            human_yield_slo_ms=resolved.human_yield_slo_ms,
            seat_id=resolved_seat,
        )

    timestamps: list[float] = []
    latencies: list[float] = []
    yield_latencies: list[float] = []
    anomalies: list[str] = []

    for sample in samples:
        if not isinstance(sample, InputPacingSample):
            anomalies.append("malformed_telemetry")
            continue
        if not _is_valid_non_negative(sample.timestamp_ms) or not _is_valid_non_negative(
            sample.input_latency_ms
        ):
            anomalies.append("malformed_telemetry")
            continue
        timestamps.append(float(sample.timestamp_ms))
        latencies.append(float(sample.input_latency_ms))
        if sample.yield_latency_ms is not None:
            if not _is_valid_non_negative(sample.yield_latency_ms):
                anomalies.append("malformed_telemetry")
                continue
            yield_latencies.append(float(sample.yield_latency_ms))
        if not resolved_seat and isinstance(sample.seat_id, str) and sample.seat_id:
            resolved_seat = sample.seat_id

    if "malformed_telemetry" in anomalies or not latencies:
        return _fail_receipt(
            sample_count=len(samples),
            anomalies=anomalies or ("malformed_telemetry",),
            human_yield_slo_ms=resolved.human_yield_slo_ms,
            seat_id=resolved_seat,
        )

    p50 = compute_percentile(latencies, 50.0)
    p95 = compute_percentile(latencies, 95.0)
    p99 = compute_percentile(latencies, 99.0)

    if p50 > resolved.max_p50_latency_ms:
        anomalies.append("latency_p50_slo_breach")
    if p95 > resolved.max_p95_latency_ms:
        anomalies.append("latency_p95_slo_breach")
    if p99 > resolved.max_p99_latency_ms:
        anomalies.append("latency_p99_slo_breach")

    frame_deltas: list[float] = []
    for idx in range(1, len(timestamps)):
        dt = timestamps[idx] - timestamps[idx - 1]
        if dt < 0.0:
            anomalies.append("non_monotonic_timestamp")
        elif dt == 0.0:
            anomalies.append("zero_frame_delta")
        else:
            frame_deltas.append(dt)

    mean_delta: float | None = None
    jitter_p95: float | None = None
    jitter_range: float | None = None
    if frame_deltas:
        mean_delta = sum(frame_deltas) / len(frame_deltas)
        abs_devs = [abs(dt - mean_delta) for dt in frame_deltas]
        jitter_p95 = compute_percentile(abs_devs, 95.0)
        jitter_range = max(frame_deltas) - min(frame_deltas)
        if jitter_p95 > resolved.max_frame_jitter_p95_ms:
            anomalies.append("frame_jitter_p95_slo_breach")
        if jitter_range > resolved.max_frame_jitter_range_ms:
            anomalies.append("frame_jitter_range_slo_breach")

    max_yield: float | None = max(yield_latencies) if yield_latencies else None
    yield_compliant = True
    if max_yield is not None and max_yield >= resolved.human_yield_slo_ms:
        yield_compliant = False
        anomalies.append("human_yield_slo_breach")

    deduped = tuple(dict.fromkeys(anomalies))
    return InputPacingSLOReceipt(
        passed=not deduped,
        sample_count=len(samples),
        p50_latency_ms=p50,
        p95_latency_ms=p95,
        p99_latency_ms=p99,
        frame_jitter_p95_ms=jitter_p95,
        frame_jitter_range_ms=jitter_range,
        mean_frame_delta_ms=mean_delta,
        max_yield_latency_ms=max_yield,
        human_yield_slo_ms=resolved.human_yield_slo_ms,
        human_yield_slo_compliant=yield_compliant,
        anomalies=deduped,
        reason=deduped[0] if deduped else "ok",
        seat_id=resolved_seat,
    )


def write_input_pacing_slo_receipt(
    path: Path | str,
    receipt: InputPacingSLOReceipt,
) -> Path:
    """Atomically write an ``InputPacingSLOReceipt`` as JSON using ``fractalpus.fs_atomic``."""
    target = Path(path)
    atomic_write_json(target, receipt.to_dict())
    return target


def build_hardware_input_profile_from_events(
    events: Sequence[HardwareInputEvent],
    *,
    seat_id: str = "",
) -> HardwareInputProfile:
    """Delegate hardware input profiling to ``hardware_input_profiler``."""
    return profile_hardware_input_events(events, seat_id=seat_id)
