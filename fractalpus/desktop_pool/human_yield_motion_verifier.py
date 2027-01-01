"""<16ms Human-Input-Yield & Hardware Motion Telemetry Verifier.

Pure Python 3.11+ stdlib module enforcing Canon Law 1 for desktop-pool seats:
- Genuine OS hardware input only (rejects hollowing bypass drivers).
- Strict ``< 16.0ms`` default human-input-yield latency threshold.
- Monotonic timestamps, bounded step distances, and bounded velocities.

Zero third-party imports, zero ``fractalpus.ghost_hands`` imports, and zero
invented concurrency caps.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.desktop_pool.input_pacing_slo_monitor import (
    InputPacingSample,
    InputPacingSLOConfig,
    InputPacingSLOReceipt,
    evaluate_input_pacing_slo,
)

__all__ = [
    "ALLOWED_HARDWARE_ORIGINS",
    "BANNED_BYPASS_DRIVERS",
    "DEFAULT_YIELD_LATENCY_THRESHOLD_MS",
    "HumanYieldEvent",
    "HumanYieldMotionVerdict",
    "MotionEnvelopeConfig",
    "MotionEnvelopeReceipt",
    "MotionSample",
    "YieldLatencyReceipt",
    "verify_hardware_motion_envelope",
    "verify_human_input_yield",
    "verify_human_yield_and_motion",
]

DEFAULT_YIELD_LATENCY_THRESHOLD_MS: float = 16.0

ALLOWED_HARDWARE_ORIGINS: frozenset[str] = frozenset(
    {
        "hardware_os",
        "os_hardware_input",
        "send_input",
        "hid_hardware",
        "physical_human",
    }
)

BANNED_BYPASS_DRIVERS: tuple[str, ...] = (
    "bpy",
    "blender_background",
    "fluidsynth",
    "reaper_renderproject",
    "wm_settext",
    "cdp_runtime_evaluate",
    "runtime.evaluate",
    "osc_bypass",
    "rpc_bypass",
    "synthetic_teleport",
    "postmessage_inject",
)

_ADDITIONAL_BYPASS_PATTERNS: tuple[str, ...] = (
    "blender --background",
    "reaper -renderproject",
    "cdp",
)


def _is_valid_finite_number(value: Any) -> bool:
    """Return True only for finite non-bool int/float values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_valid_non_negative_timestamp(value: Any) -> bool:
    """Return True only for finite non-bool non-negative timestamps."""
    return _is_valid_finite_number(value) and float(value) >= 0.0


def _normalize_text(value: str) -> str:
    return re.sub(r"[\s\-/]+", "_", value.strip().lower())


def _detect_bypass_driver(value: str | None) -> str | None:
    """Detect banned hollowing bypass driver markers case-insensitively."""
    if not value or not isinstance(value, str):
        return None
    raw_lower = value.strip().lower()
    normalized = _normalize_text(value)
    for banned in BANNED_BYPASS_DRIVERS:
        if banned in raw_lower or banned in normalized:
            return banned
    for pattern in _ADDITIONAL_BYPASS_PATTERNS:
        if pattern == "cdp":
            if re.search(r"(?:^|[_\W])cdp(?:$|[_\W])", raw_lower):
                return pattern
        elif pattern in raw_lower:
            return pattern
    return None


@dataclass(frozen=True)
class MotionSample:
    """Single hardware pointer motion sample."""

    x: float
    y: float
    timestamp_ms: float
    input_origin: str = "hardware_os"
    device_id: str | None = None
    source_driver: str | None = None


@dataclass(frozen=True)
class HumanYieldEvent:
    """Telemetry record capturing when an agent yielded to human input."""

    human_input_ts_ms: float
    agent_yield_ts_ms: float | None
    seat_id: str = ""
    input_origin: str = "hardware_os"
    source_driver: str | None = None
    yielded: bool = True


@dataclass(frozen=True)
class MotionEnvelopeConfig:
    """Thresholds for human-yield latency and hardware motion envelope checks."""

    max_yield_latency_ms: float = DEFAULT_YIELD_LATENCY_THRESHOLD_MS
    max_step_distance_px: float = 250.0
    max_velocity_px_per_ms: float = 8.0
    min_samples_for_motion: int = 2

    def __post_init__(self) -> None:
        if not _is_valid_finite_number(self.max_yield_latency_ms) or float(self.max_yield_latency_ms) <= 0.0:
            raise ValueError(
                f"max_yield_latency_ms must be finite and positive, got {self.max_yield_latency_ms!r}"
            )
        if not _is_valid_finite_number(self.max_step_distance_px) or float(self.max_step_distance_px) <= 0.0:
            raise ValueError(
                f"max_step_distance_px must be finite and positive, got {self.max_step_distance_px!r}"
            )
        if not _is_valid_finite_number(self.max_velocity_px_per_ms) or float(self.max_velocity_px_per_ms) <= 0.0:
            raise ValueError(
                f"max_velocity_px_per_ms must be finite and positive, got {self.max_velocity_px_per_ms!r}"
            )
        if isinstance(self.min_samples_for_motion, bool) or not isinstance(self.min_samples_for_motion, int):
            raise TypeError(
                f"min_samples_for_motion must be an int >= 2, got {self.min_samples_for_motion!r}"
            )
        if self.min_samples_for_motion < 2:
            raise ValueError(
                f"min_samples_for_motion must be >= 2, got {self.min_samples_for_motion!r}"
            )


@dataclass(frozen=True)
class YieldLatencyReceipt:
    """Verification receipt for a single human-input-yield event."""

    passed: bool
    yield_latency_ms: float | None
    threshold_ms: float
    anomalies: tuple[str, ...]
    reason: str
    seat_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "yield_latency_ms": self.yield_latency_ms,
            "threshold_ms": self.threshold_ms,
            "anomalies": list(self.anomalies),
            "reason": self.reason,
            "seat_id": self.seat_id,
        }


@dataclass(frozen=True)
class MotionEnvelopeReceipt:
    """Verification receipt for a sequence of hardware motion samples."""

    passed: bool
    sample_count: int
    total_distance_px: float
    max_step_distance_px: float
    max_velocity_px_per_ms: float
    min_dt_ms: float | None
    anomalies: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "sample_count": self.sample_count,
            "total_distance_px": self.total_distance_px,
            "max_step_distance_px": self.max_step_distance_px,
            "max_velocity_px_per_ms": self.max_velocity_px_per_ms,
            "min_dt_ms": self.min_dt_ms,
            "anomalies": list(self.anomalies),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class HumanYieldMotionVerdict:
    """Combined verification verdict for human yield latency and motion envelope."""

    passed: bool
    seat_id: str
    yield_receipt: YieldLatencyReceipt
    motion_receipt: MotionEnvelopeReceipt
    anomalies: tuple[str, ...]
    reasons: tuple[str, ...]
    pacing_slo_receipt: InputPacingSLOReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "passed": self.passed,
            "seat_id": self.seat_id,
            "yield_receipt": self.yield_receipt.to_dict(),
            "motion_receipt": self.motion_receipt.to_dict(),
            "anomalies": list(self.anomalies),
            "reasons": list(self.reasons),
        }
        if self.pacing_slo_receipt is not None:
            payload["pacing_slo_receipt"] = self.pacing_slo_receipt.to_dict()
        return payload


def verify_human_input_yield(
    event: HumanYieldEvent,
    *,
    max_yield_latency_ms: float = DEFAULT_YIELD_LATENCY_THRESHOLD_MS,
) -> YieldLatencyReceipt:
    """Verify that an agent yielded strictly below ``max_yield_latency_ms`` on genuine OS input."""
    if not _is_valid_finite_number(max_yield_latency_ms) or float(max_yield_latency_ms) <= 0.0:
        raise ValueError(
            f"max_yield_latency_ms must be finite and positive, got {max_yield_latency_ms!r}"
        )
    threshold = float(max_yield_latency_ms)
    anomalies: list[str] = []
    seat_id = event.seat_id if isinstance(event.seat_id, str) else ""

    origin_raw = event.input_origin if isinstance(event.input_origin, str) else ""
    driver_raw = event.source_driver if isinstance(event.source_driver, str) else None

    if _detect_bypass_driver(driver_raw) is not None or _detect_bypass_driver(origin_raw) is not None:
        anomalies.append("hollowing_bypass_driver")

    normalized_origin = _normalize_text(origin_raw) if origin_raw else ""
    if normalized_origin not in ALLOWED_HARDWARE_ORIGINS:
        anomalies.append("non_hardware_origin")

    if not event.yielded or event.agent_yield_ts_ms is None:
        anomalies.append("missed_yield")
        return YieldLatencyReceipt(
            passed=False,
            yield_latency_ms=None,
            threshold_ms=threshold,
            anomalies=tuple(dict.fromkeys(anomalies)),
            reason="missed_yield",
            seat_id=seat_id,
        )

    if not _is_valid_non_negative_timestamp(event.human_input_ts_ms) or not _is_valid_non_negative_timestamp(
        event.agent_yield_ts_ms
    ):
        anomalies.append("malformed_telemetry")
        return YieldLatencyReceipt(
            passed=False,
            yield_latency_ms=None,
            threshold_ms=threshold,
            anomalies=tuple(dict.fromkeys(anomalies)),
            reason="malformed_telemetry",
            seat_id=seat_id,
        )

    human_ts = float(event.human_input_ts_ms)
    yield_ts = float(event.agent_yield_ts_ms)
    latency_ms = yield_ts - human_ts

    if yield_ts < human_ts:
        anomalies.append("non_monotonic_yield_timestamp")
    elif latency_ms >= threshold:
        anomalies.append("slow_yield_exceeded_threshold")

    deduped = tuple(dict.fromkeys(anomalies))
    if deduped:
        return YieldLatencyReceipt(
            passed=False,
            yield_latency_ms=latency_ms,
            threshold_ms=threshold,
            anomalies=deduped,
            reason=deduped[0],
            seat_id=seat_id,
        )
    return YieldLatencyReceipt(
        passed=True,
        yield_latency_ms=latency_ms,
        threshold_ms=threshold,
        anomalies=(),
        reason="ok",
        seat_id=seat_id,
    )


def verify_hardware_motion_envelope(
    samples: Sequence[MotionSample],
    *,
    config: MotionEnvelopeConfig | None = None,
) -> MotionEnvelopeReceipt:
    """Verify monotonic timestamps, hardware origin, step distance, and velocity bounds."""
    resolved = config if config is not None else MotionEnvelopeConfig()
    if not isinstance(samples, Sequence) or isinstance(samples, (str, bytes)):
        return MotionEnvelopeReceipt(
            passed=False,
            sample_count=0,
            total_distance_px=0.0,
            max_step_distance_px=0.0,
            max_velocity_px_per_ms=0.0,
            min_dt_ms=None,
            anomalies=("malformed_telemetry",),
            reason="malformed_telemetry",
        )

    count = len(samples)
    if count < resolved.min_samples_for_motion:
        return MotionEnvelopeReceipt(
            passed=False,
            sample_count=count,
            total_distance_px=0.0,
            max_step_distance_px=0.0,
            max_velocity_px_per_ms=0.0,
            min_dt_ms=None,
            anomalies=("insufficient_samples",),
            reason="insufficient_samples",
        )

    anomalies: list[str] = []
    total_distance = 0.0
    max_step = 0.0
    max_velocity = 0.0
    min_dt: float | None = None

    prev: MotionSample | None = None
    for sample in samples:
        if not isinstance(sample, MotionSample):
            anomalies.append("malformed_telemetry")
            continue
        if (
            not _is_valid_finite_number(sample.x)
            or not _is_valid_finite_number(sample.y)
            or not _is_valid_non_negative_timestamp(sample.timestamp_ms)
        ):
            anomalies.append("malformed_telemetry")
            prev = None
            continue

        origin_raw = sample.input_origin if isinstance(sample.input_origin, str) else ""
        driver_raw = sample.source_driver if isinstance(sample.source_driver, str) else None
        if _detect_bypass_driver(driver_raw) is not None or _detect_bypass_driver(origin_raw) is not None:
            anomalies.append("hollowing_bypass_driver")
        normalized_origin = _normalize_text(origin_raw) if origin_raw else ""
        if normalized_origin not in ALLOWED_HARDWARE_ORIGINS:
            anomalies.append("non_hardware_origin")

        if prev is not None:
            dx = float(sample.x) - float(prev.x)
            dy = float(sample.y) - float(prev.y)
            step_dist = math.hypot(dx, dy)
            dt_ms = float(sample.timestamp_ms) - float(prev.timestamp_ms)

            total_distance += step_dist
            max_step = max(max_step, step_dist)

            if dt_ms == 0.0:
                anomalies.append("zero_dt_jump")
                if min_dt is None or dt_ms < min_dt:
                    min_dt = dt_ms
            elif dt_ms < 0.0:
                anomalies.append("non_monotonic_timestamp")
                if min_dt is None or dt_ms < min_dt:
                    min_dt = dt_ms
            else:
                if min_dt is None or dt_ms < min_dt:
                    min_dt = dt_ms
                velocity = step_dist / dt_ms
                max_velocity = max(max_velocity, velocity)
                if velocity > resolved.max_velocity_px_per_ms:
                    anomalies.append("synthetic_velocity_spike")

            if step_dist > resolved.max_step_distance_px:
                anomalies.append("synthetic_teleport_step")

        prev = sample

    deduped = tuple(dict.fromkeys(anomalies))
    return MotionEnvelopeReceipt(
        passed=not deduped,
        sample_count=count,
        total_distance_px=total_distance,
        max_step_distance_px=max_step,
        max_velocity_px_per_ms=max_velocity,
        min_dt_ms=min_dt,
        anomalies=deduped,
        reason=deduped[0] if deduped else "ok",
    )


def verify_human_yield_and_motion(
    event: HumanYieldEvent,
    samples: Sequence[MotionSample],
    *,
    config: MotionEnvelopeConfig | None = None,
    pacing_samples: Sequence[InputPacingSample] | None = None,
    pacing_slo_config: InputPacingSLOConfig | None = None,
) -> HumanYieldMotionVerdict:
    """Combine yield-latency, hardware-motion envelope, and optional pacing SLO checks."""
    resolved = config if config is not None else MotionEnvelopeConfig()
    yield_receipt = verify_human_input_yield(
        event,
        max_yield_latency_ms=resolved.max_yield_latency_ms,
    )
    motion_receipt = verify_hardware_motion_envelope(samples, config=resolved)

    seat_id = event.seat_id if isinstance(event.seat_id, str) else ""
    pacing_receipt: InputPacingSLOReceipt | None = None
    if pacing_samples is not None:
        slo_cfg = (
            pacing_slo_config
            if pacing_slo_config is not None
            else InputPacingSLOConfig(human_yield_slo_ms=resolved.max_yield_latency_ms)
        )
        pacing_receipt = evaluate_input_pacing_slo(
            pacing_samples,
            config=slo_cfg,
            seat_id=seat_id,
        )

    anomaly_parts: list[str] = [*yield_receipt.anomalies, *motion_receipt.anomalies]
    reasons: list[str] = []
    if not yield_receipt.passed:
        reasons.append(yield_receipt.reason)
    if not motion_receipt.passed:
        reasons.append(motion_receipt.reason)
    if pacing_receipt is not None:
        anomaly_parts.extend(pacing_receipt.anomalies)
        if not pacing_receipt.passed:
            reasons.append(pacing_receipt.reason)

    combined_anomalies = tuple(dict.fromkeys(anomaly_parts))
    combined_reasons = tuple(dict.fromkeys(reasons))

    passed = (
        yield_receipt.passed
        and motion_receipt.passed
        and (pacing_receipt is None or pacing_receipt.passed)
    )
    return HumanYieldMotionVerdict(
        passed=passed,
        seat_id=seat_id,
        yield_receipt=yield_receipt,
        motion_receipt=motion_receipt,
        anomalies=combined_anomalies,
        reasons=combined_reasons,
        pacing_slo_receipt=pacing_receipt,
    )
