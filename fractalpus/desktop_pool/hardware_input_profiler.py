"""Real-Computer Hardware Input Latency & Focus-Contention Profiler.

Pure Python 3.10+ stdlib module + ``fractalpus.fs_atomic``:
- Records genuine OS hardware input event timings (dispatched_ns -> acknowledged_ns).
- Computes exact linear-interpolated P50 / P95 / P99 latencies in both nanoseconds and milliseconds.
- Detects focus-steal mismatches (``actual_hwnd != expected_hwnd``) and captures structured
  ``FocusStealReceipt`` records for each offending window.
- Fails closed (``ValueError``) on malformed, bool, non-finite, or negative-duration timings.
- Emits JSON-serializable profiles with ISO-8601 UTC timestamps and writes atomically via
  ``fractalpus.fs_atomic.atomic_write_json``.

Canon Law 1 compliant: read-only perception + genuine OS hardware input roundtrip profiling.
Zero third-party runtime imports, zero ``fractalpus.ghost_hands`` imports, and zero
invented concurrency caps.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.canon_law1_compliance_auditor import (
    CanonLaw1AuditReceipt,
    audit_hardware_input_events,
)
from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "CanonLaw1AuditReceipt",
    "FocusStealReceipt",
    "HardwareInputEvent",
    "HardwareInputProfile",
    "HardwareInputProfiler",
    "compute_percentile",
    "profile_hardware_input_events",
    "write_hardware_input_profile",
]

_NS_PER_MS: float = 1_000_000.0


def _validate_non_negative_int(value: Any, field_name: str) -> int:
    """Validate that ``value`` is a non-bool, non-negative integer."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, not bool")  # noqa: TRY004
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must be finite integer, got {value!r}")
        raise ValueError(f"{field_name} must be an integer, got float {value!r}")  # noqa: TRY004
    if not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer, got {type(value).__name__}")  # noqa: TRY004
    if value < 0:
        raise ValueError(f"{field_name} must be non-negative, got {value}")
    return value


def _is_valid_finite_number(value: Any) -> bool:
    """Return True only for finite non-bool int/float values."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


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
class HardwareInputEvent:
    """Single genuine OS hardware input roundtrip timing observation."""

    action_type: str
    dispatched_ns: int
    acknowledged_ns: int
    expected_hwnd: int
    actual_hwnd: int
    seat_id: str = ""
    window_title: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.action_type, str) or not self.action_type.strip():
            raise ValueError(f"action_type must be a non-empty string, got {self.action_type!r}")
        dispatched = _validate_non_negative_int(self.dispatched_ns, "dispatched_ns")
        acknowledged = _validate_non_negative_int(self.acknowledged_ns, "acknowledged_ns")
        if acknowledged < dispatched:
            raise ValueError(
                f"acknowledged_ns ({acknowledged}) must be >= dispatched_ns ({dispatched})"
            )
        _validate_non_negative_int(self.expected_hwnd, "expected_hwnd")
        _validate_non_negative_int(self.actual_hwnd, "actual_hwnd")

    @property
    def latency_ns(self) -> int:
        return self.acknowledged_ns - self.dispatched_ns

    @property
    def latency_ms(self) -> float:
        return self.latency_ns / _NS_PER_MS

    @property
    def is_focus_steal(self) -> bool:
        return self.actual_hwnd != self.expected_hwnd


@dataclass(frozen=True)
class FocusStealReceipt:
    """Structured receipt for a focus-steal mismatch event."""

    action_type: str
    dispatched_ns: int
    acknowledged_ns: int
    latency_ms: float
    expected_hwnd: int
    actual_hwnd: int
    seat_id: str = ""
    window_title: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_type": self.action_type,
            "dispatched_ns": self.dispatched_ns,
            "acknowledged_ns": self.acknowledged_ns,
            "latency_ms": self.latency_ms,
            "expected_hwnd": self.expected_hwnd,
            "actual_hwnd": self.actual_hwnd,
            "seat_id": self.seat_id,
            "window_title": self.window_title,
        }


@dataclass(frozen=True)
class HardwareInputProfile:
    """Aggregated hardware input latency and focus-contention profile."""

    generated_at_utc: str
    seat_id: str
    sample_count: int
    p50_latency_ns: float
    p50_latency_ms: float
    p95_latency_ns: float
    p95_latency_ms: float
    p99_latency_ns: float
    p99_latency_ms: float
    min_latency_ms: float
    max_latency_ms: float
    focus_steal_count: int
    clean_focus: bool
    focus_steals: tuple[FocusStealReceipt, ...]
    compliance_receipt: CanonLaw1AuditReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "generated_at_utc": self.generated_at_utc,
            "seat_id": self.seat_id,
            "sample_count": self.sample_count,
            "p50_latency_ns": self.p50_latency_ns,
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ns": self.p95_latency_ns,
            "p95_latency_ms": self.p95_latency_ms,
            "p99_latency_ns": self.p99_latency_ns,
            "p99_latency_ms": self.p99_latency_ms,
            "min_latency_ms": self.min_latency_ms,
            "max_latency_ms": self.max_latency_ms,
            "focus_steal_count": self.focus_steal_count,
            "clean_focus": self.clean_focus,
            "focus_steals": [receipt.to_dict() for receipt in self.focus_steals],
        }
        if self.compliance_receipt is not None:
            payload["compliance_receipt"] = self.compliance_receipt.to_dict()
        return payload

    def to_json(self, *, indent: int | None = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def profile_hardware_input_events(
    events: Sequence[HardwareInputEvent],
    *,
    seat_id: str = "",
    os_platform: str | None = None,
) -> HardwareInputProfile:
    """Build a ``HardwareInputProfile`` from a non-empty sequence of ``HardwareInputEvent``s."""
    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        raise ValueError("events must be a sequence of HardwareInputEvent")  # noqa: TRY004
    if len(events) == 0:
        raise ValueError("events must be non-empty")

    latencies_ns: list[float] = []
    focus_steals: list[FocusStealReceipt] = []
    resolved_seat = seat_id if isinstance(seat_id, str) else ""

    for event in events:
        if not isinstance(event, HardwareInputEvent):
            raise ValueError(  # noqa: TRY004
                f"each item in events must be HardwareInputEvent, got {type(event).__name__}"
            )
        latencies_ns.append(float(event.latency_ns))
        if not resolved_seat and event.seat_id:
            resolved_seat = event.seat_id
        if event.is_focus_steal:
            focus_steals.append(
                FocusStealReceipt(
                    action_type=event.action_type,
                    dispatched_ns=event.dispatched_ns,
                    acknowledged_ns=event.acknowledged_ns,
                    latency_ms=event.latency_ms,
                    expected_hwnd=event.expected_hwnd,
                    actual_hwnd=event.actual_hwnd,
                    seat_id=event.seat_id or resolved_seat,
                    window_title=event.window_title,
                )
            )

    p50_ns = compute_percentile(latencies_ns, 50.0)
    p95_ns = compute_percentile(latencies_ns, 95.0)
    p99_ns = compute_percentile(latencies_ns, 99.0)
    min_ms = min(latencies_ns) / _NS_PER_MS
    max_ms = max(latencies_ns) / _NS_PER_MS

    compliance_receipt = (
        audit_hardware_input_events(events, os_platform=os_platform)
        if os_platform is not None
        else None
    )

    return HardwareInputProfile(
        generated_at_utc=datetime.now(timezone.utc).isoformat(),
        seat_id=resolved_seat,
        sample_count=len(events),
        p50_latency_ns=p50_ns,
        p50_latency_ms=p50_ns / _NS_PER_MS,
        p95_latency_ns=p95_ns,
        p95_latency_ms=p95_ns / _NS_PER_MS,
        p99_latency_ns=p99_ns,
        p99_latency_ms=p99_ns / _NS_PER_MS,
        min_latency_ms=min_ms,
        max_latency_ms=max_ms,
        focus_steal_count=len(focus_steals),
        clean_focus=len(focus_steals) == 0,
        focus_steals=tuple(focus_steals),
        compliance_receipt=compliance_receipt,
    )


class HardwareInputProfiler:
    """Unbounded recorder for OS hardware input roundtrip timings and focus steals."""

    def __init__(self, *, default_seat_id: str = "") -> None:
        self._default_seat_id = default_seat_id if isinstance(default_seat_id, str) else ""
        self._events: list[HardwareInputEvent] = []

    @property
    def events(self) -> tuple[HardwareInputEvent, ...]:
        return tuple(self._events)

    def record_event(self, event: HardwareInputEvent) -> HardwareInputEvent:
        """Validate and append an existing ``HardwareInputEvent``."""
        if not isinstance(event, HardwareInputEvent):
            raise ValueError(  # noqa: TRY004
                f"event must be a HardwareInputEvent, got {type(event).__name__}"
            )
        self._events.append(event)
        return event

    def record(
        self,
        *,
        action_type: str,
        dispatched_ns: int,
        acknowledged_ns: int,
        expected_hwnd: int,
        actual_hwnd: int,
        seat_id: str = "",
        window_title: str = "",
    ) -> HardwareInputEvent:
        """Construct, validate, and append a ``HardwareInputEvent``."""
        event = HardwareInputEvent(
            action_type=action_type,
            dispatched_ns=dispatched_ns,
            acknowledged_ns=acknowledged_ns,
            expected_hwnd=expected_hwnd,
            actual_hwnd=actual_hwnd,
            seat_id=seat_id or self._default_seat_id,
            window_title=window_title,
        )
        self._events.append(event)
        return event

    def build_profile(
        self,
        *,
        seat_id: str = "",
        os_platform: str | None = None,
    ) -> HardwareInputProfile:
        """Build a ``HardwareInputProfile`` from all recorded events."""
        return profile_hardware_input_events(
            self._events,
            seat_id=seat_id or self._default_seat_id,
            os_platform=os_platform,
        )

    def audit_compliance(self, *, os_platform: str = "windows") -> CanonLaw1AuditReceipt:
        """Audit recorded events for Canon Law 1 hardware-input compliance."""
        return audit_hardware_input_events(self._events, os_platform=os_platform)


def write_hardware_input_profile(
    path: Path | str,
    profile: HardwareInputProfile,
) -> Path:
    """Atomically write a ``HardwareInputProfile`` as JSON using ``fractalpus.fs_atomic``."""
    target = Path(path)
    atomic_write_json(target, profile.to_dict())
    return target
