"""Watchable Mosaic Pool Telemetry & Desktop-1 Non-Interference Guard.

Provides:
1. Thread-safe pool-wide seat health & throughput aggregation with zero invented caps.
2. Desktop-1 non-interference alerting and human-input yield receipts.
3. Fail-closed Hard Privacy Rail for local capture and mosaic artifact paths.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.native_wasapi_meter_bridge import (
    validate_meters as _validate_wasapi_meters,
)

_DESKTOP_1_ALIASES = frozenset(
    {
        "desktop-1",
        "desktop_1",
        "desktop1",
        "desktop 1",
        "default",
        "primary",
        "human",
        "human-desktop",
    }
)

_INTERFERENCE_EVENT_TYPES = frozenset(
    {
        "focus_steal",
        "unauthorized_input",
        "desktop1_interference",
        "input_collision",
    }
)

_YIELD_EVENT_TYPES = frozenset(
    {
        "human_yield",
        "human_input_yield",
        "yield",
    }
)


class CapturePathViolationError(ValueError):
    """Raised when a capture or mosaic artifact path violates the Hard Privacy Rail."""

    def __init__(self, message: str, *, reason: str, raw_path: str = "") -> None:
        super().__init__(message)
        self.reason = reason
        self.raw_path = raw_path


def _require_non_negative_int(value: Any, name: str) -> int:
    """Validate that *value* is a non-negative integer (rejecting booleans)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _require_non_negative_finite(value: Any, name: str) -> float:
    """Validate that *value* is a finite non-negative number (rejecting booleans)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


def is_desktop_one(desktop_id: str | None) -> bool:
    """Return True if *desktop_id* refers to Desktop-1 (the primary human desktop)."""
    if not isinstance(desktop_id, str):
        return False
    normalized = " ".join(desktop_id.strip().lower().split())
    return normalized in _DESKTOP_1_ALIASES


def _has_raw_traversal(raw_path: str) -> bool:
    """Detect raw '..' traversal segments in either POSIX or Windows path syntax."""
    normalized = raw_path.replace("\\", "/")
    return ".." in normalized.split("/")


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
    except ValueError:
        return False
    return True


def _check_symlink_escape(candidate: Path, allowed_roots: list[Path]) -> None:
    """Fail closed if *candidate* or any existing ancestor is a symlink escaping allowed roots."""
    probe = candidate
    visited: set[Path] = set()
    while probe not in visited:
        visited.add(probe)
        if probe.is_symlink():
            resolved_target = probe.resolve(strict=False)
            if not any(_is_within(resolved_target, root) for root in allowed_roots):
                raise CapturePathViolationError(
                    f"Symlink {probe} resolves outside allowed capture roots: {resolved_target}",
                    reason="symlink_escape",
                    raw_path=str(candidate),
                )
        parent = probe.parent
        if parent == probe:
            break
        probe = parent


def validate_capture_path(
    path: str | Path,
    *,
    repo_root: str | Path,
    allowed_external_roots: Iterable[str | Path] | None = None,
) -> Path:
    """Validate that a local capture/mosaic artifact path obeys the Hard Privacy Rail.

    Allowed destinations:
    - Strictly inside ``<repo_root>/.ops/captures/...`` (gitignored local capture storage).
    - Strictly inside an explicit outside-repo local directory in ``allowed_external_roots``.

    Fails closed with :class:`CapturePathViolationError` on empty/invalid paths,
    raw ``..`` path traversal, symlink escapes, or any tracked workspace path.
    """
    if not isinstance(path, (str, Path)):
        raise CapturePathViolationError(
            "Capture path must be a non-empty string or Path",
            reason="invalid_path",
            raw_path=repr(path),
        )
    raw_str = str(path).strip()
    if not raw_str:
        raise CapturePathViolationError(
            "Capture path must not be empty",
            reason="empty_path",
            raw_path=raw_str,
        )
    if _has_raw_traversal(raw_str):
        raise CapturePathViolationError(
            f"Path traversal ('..') is forbidden in capture path: {raw_str!r}",
            reason="path_traversal",
            raw_path=raw_str,
        )

    repo_root_resolved = Path(repo_root).expanduser().resolve(strict=False)
    default_capture_root = (repo_root_resolved / ".ops" / "captures").resolve(strict=False)

    valid_roots: list[Path] = [default_capture_root]
    if allowed_external_roots is not None:
        for ext_root in allowed_external_roots:
            ext_resolved = Path(ext_root).expanduser().resolve(strict=False)
            # Never allow a tracked workspace directory inside repo_root to be whitelisted.
            if _is_within(ext_resolved, repo_root_resolved) and not _is_within(
                ext_resolved, default_capture_root
            ):
                continue
            valid_roots.append(ext_resolved)

    candidate_input = Path(raw_str).expanduser()
    if not candidate_input.is_absolute():
        candidate_input = repo_root_resolved / candidate_input

    _check_symlink_escape(candidate_input, valid_roots)
    resolved_candidate = candidate_input.resolve(strict=False)

    if any(_is_within(resolved_candidate, root) for root in valid_roots):
        return resolved_candidate

    if _is_within(resolved_candidate, repo_root_resolved):
        raise CapturePathViolationError(
            f"Capture path inside tracked workspace is forbidden: {resolved_candidate}",
            reason="tracked_workspace_path",
            raw_path=raw_str,
        )

    raise CapturePathViolationError(
        f"Capture path is outside allowed capture roots: {resolved_candidate}",
        reason="outside_allowed_roots",
        raw_path=raw_str,
    )


@dataclass(frozen=True)
class SeatHealthSnapshot:
    """Point-in-time health and throughput snapshot for a single desktop pool seat."""

    seat_id: str
    desktop_id: str
    status: str
    actions_completed: int
    latency_ms: float
    last_heartbeat_ts: float
    active_task: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "desktop_id": self.desktop_id,
            "status": self.status,
            "actions_completed": self.actions_completed,
            "latency_ms": round(self.latency_ms, 3),
            "last_heartbeat_ts": round(self.last_heartbeat_ts, 3),
            "active_task": self.active_task,
        }


@dataclass(frozen=True)
class FocusEventReceipt:
    """Recorded Desktop-1 focus-steal alert or human-input yield receipt."""

    event_id: str
    desktop_id: str
    event_type: str
    seat_id: str
    is_desktop_one: bool
    is_interference: bool
    timestamp: float
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "desktop_id": self.desktop_id,
            "event_type": self.event_type,
            "seat_id": self.seat_id,
            "is_desktop_one": self.is_desktop_one,
            "is_interference": self.is_interference,
            "timestamp": round(self.timestamp, 3),
            "detail": self.detail,
        }


@dataclass
class DesktopPoolTelemetryGuard:
    """Thread-safe pool-wide telemetry aggregator and Desktop-1 non-interference guard.

    Intentionally unbounded across seat count (zero invented seat caps).
    """

    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _seats: dict[str, SeatHealthSnapshot] = field(default_factory=dict, init=False, repr=False)
    _focus_events: list[FocusEventReceipt] = field(default_factory=list, init=False, repr=False)
    _event_seq: int = field(default=0, init=False, repr=False)
    _reclaimed_dead_pid_count: int = field(default=0, init=False, repr=False)
    _reclaimed_expired_count: int = field(default=0, init=False, repr=False)
    _last_reclaim_ts: float | None = field(default=None, init=False, repr=False)
    _fairness_wait_samples: int = field(default=0, init=False, repr=False)
    _fairness_wait_total_seconds: float = field(default=0.0, init=False, repr=False)
    _fairness_max_wait_seconds: float = field(default=0.0, init=False, repr=False)

    def record_reclamation(
        self,
        *,
        dead_pid_count: int = 0,
        expired_count: int = 0,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Record reclaimed dead-PID and expired-lease counts."""
        dead_count = _require_non_negative_int(dead_pid_count, "dead_pid_count")
        exp_count = _require_non_negative_int(expired_count, "expired_count")
        ts = (
            time.time()
            if timestamp is None
            else _require_non_negative_finite(timestamp, "timestamp")
        )
        with self._lock:
            self._reclaimed_dead_pid_count += dead_count
            self._reclaimed_expired_count += exp_count
            if dead_count > 0 or exp_count > 0:
                self._last_reclaim_ts = ts
            return {
                "reclaimed_dead_pid_count": self._reclaimed_dead_pid_count,
                "reclaimed_expired_count": self._reclaimed_expired_count,
                "total_reclaimed_leases": (
                    self._reclaimed_dead_pid_count + self._reclaimed_expired_count
                ),
                "last_reclaim_ts": self._last_reclaim_ts,
            }

    def record_fairness_wait(self, *, wait_age_seconds: float) -> dict[str, Any]:
        """Record a seat-acquisition wait-age sample for fairness telemetry."""
        age = _require_non_negative_finite(wait_age_seconds, "wait_age_seconds")
        with self._lock:
            self._fairness_wait_samples += 1
            self._fairness_wait_total_seconds += age
            self._fairness_max_wait_seconds = max(self._fairness_max_wait_seconds, age)
            return {
                "fairness_wait_samples": self._fairness_wait_samples,
                "fairness_avg_wait_seconds": round(
                    self._fairness_wait_total_seconds / self._fairness_wait_samples, 3
                ),
                "fairness_max_wait_seconds": round(self._fairness_max_wait_seconds, 3),
            }

    def record_seat(
        self,
        *,
        seat_id: str,
        desktop_id: str,
        status: str = "healthy",
        actions_completed: int = 0,
        latency_ms: float = 0.0,
        last_heartbeat_ts: float | None = None,
        active_task: str = "",
    ) -> SeatHealthSnapshot:
        """Record or update a seat's live health and throughput snapshot."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError("seat_id must be a non-empty string")
        if not isinstance(desktop_id, str) or not desktop_id.strip():
            raise ValueError("desktop_id must be a non-empty string")
        actions = _require_non_negative_int(actions_completed, "actions_completed")
        latency = _require_non_negative_finite(latency_ms, "latency_ms")
        ts = (
            time.time()
            if last_heartbeat_ts is None
            else _require_non_negative_finite(last_heartbeat_ts, "last_heartbeat_ts")
        )
        snapshot = SeatHealthSnapshot(
            seat_id=seat_id.strip(),
            desktop_id=desktop_id.strip(),
            status=str(status or "healthy").strip().lower(),
            actions_completed=actions,
            latency_ms=latency,
            last_heartbeat_ts=ts,
            active_task=str(active_task or "").strip(),
        )
        with self._lock:
            self._seats[snapshot.seat_id] = snapshot
        return snapshot

    def remove_seat(self, seat_id: str) -> bool:
        """Remove a torn-down or reaped seat snapshot to prevent unbounded telemetry retention."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            return False
        with self._lock:
            return self._seats.pop(seat_id.strip(), None) is not None

    def record_focus_event(
        self,
        *,
        desktop_id: str,
        event_type: str,
        seat_id: str = "",
        detail: str = "",
        timestamp: float | None = None,
    ) -> FocusEventReceipt:
        """Record a focus or human-input yield event and evaluate Desktop-1 compliance."""
        if not isinstance(desktop_id, str) or not desktop_id.strip():
            raise ValueError("desktop_id must be a non-empty string")
        normalized_type = str(event_type or "").strip().lower()
        if not normalized_type:
            raise ValueError("event_type must be a non-empty string")

        on_desktop_one = is_desktop_one(desktop_id)
        is_interference = on_desktop_one and normalized_type in _INTERFERENCE_EVENT_TYPES
        ts = (
            time.time()
            if timestamp is None
            else _require_non_negative_finite(timestamp, "timestamp")
        )

        with self._lock:
            self._event_seq += 1
            receipt = FocusEventReceipt(
                event_id=f"focus-{self._event_seq}",
                desktop_id=desktop_id.strip(),
                event_type=normalized_type,
                seat_id=str(seat_id or "").strip(),
                is_desktop_one=on_desktop_one,
                is_interference=is_interference,
                timestamp=ts,
                detail=str(detail or "").strip(),
            )
            self._focus_events.append(receipt)
            return receipt

    def record_human_input_yield(
        self,
        *,
        desktop_id: str = "desktop-1",
        seat_id: str = "",
        detail: str = "yielded cleanly to human input",
        timestamp: float | None = None,
    ) -> FocusEventReceipt:
        """Convenience wrapper to record a clean human-input yield receipt."""
        return self.record_focus_event(
            desktop_id=desktop_id,
            event_type="human_yield",
            seat_id=seat_id,
            detail=detail,
            timestamp=timestamp,
        )

    def aggregate_telemetry(self) -> dict[str, Any]:
        """Return structured JSON-serializable telemetry across all tracked seats."""
        with self._lock:
            seats = list(self._seats.values())
            events = list(self._focus_events)
            reclaimed_dead_pid_count = self._reclaimed_dead_pid_count
            reclaimed_expired_count = self._reclaimed_expired_count
            last_reclaim_ts = self._last_reclaim_ts
            fairness_wait_samples = self._fairness_wait_samples
            fairness_wait_total_seconds = self._fairness_wait_total_seconds
            fairness_max_wait_seconds = self._fairness_max_wait_seconds

        total_seats = len(seats)
        status_counts: dict[str, int] = {}
        total_actions = 0
        latencies: list[float] = []
        for seat in seats:
            status_counts[seat.status] = status_counts.get(seat.status, 0) + 1
            total_actions += seat.actions_completed
            latencies.append(seat.latency_ms)

        avg_latency_ms = round(sum(latencies) / len(latencies), 3) if latencies else 0.0
        max_latency_ms = round(max(latencies), 3) if latencies else 0.0
        healthy_seats = status_counts.get("healthy", 0) + status_counts.get("active", 0)

        interference_events = [e for e in events if e.is_interference]
        yield_events = [e for e in events if e.event_type in _YIELD_EVENT_TYPES]
        focus_steal_count = len(interference_events)
        desktop1_compliant = focus_steal_count == 0

        alerts: list[dict[str, Any]] = [
            {
                "severity": "critical",
                "code": "DESKTOP_1_INTERFERENCE",
                "event_id": ev.event_id,
                "seat_id": ev.seat_id,
                "desktop_id": ev.desktop_id,
                "event_type": ev.event_type,
                "detail": ev.detail or "Unauthorized focus steal or input on Desktop-1",
                "timestamp": round(ev.timestamp, 3),
            }
            for ev in interference_events
        ]

        overall_status = "healthy" if desktop1_compliant else "non_compliant"

        return {
            "overall_status": overall_status,
            "total_seats": total_seats,
            "healthy_seats": healthy_seats,
            "status_counts": status_counts,
            "total_actions_completed": total_actions,
            "avg_latency_ms": avg_latency_ms,
            "max_latency_ms": max_latency_ms,
            "desktop1_compliant": desktop1_compliant,
            "focus_steal_count": focus_steal_count,
            "human_yield_count": len(yield_events),
            "reclaimed_dead_pid_count": reclaimed_dead_pid_count,
            "reclaimed_expired_count": reclaimed_expired_count,
            "total_reclaimed_leases": (
                reclaimed_dead_pid_count + reclaimed_expired_count
            ),
            "last_reclaim_ts": last_reclaim_ts,
            "fairness_wait_samples": fairness_wait_samples,
            "fairness_avg_wait_seconds": round(
                fairness_wait_total_seconds / fairness_wait_samples, 3
            )
            if fairness_wait_samples > 0
            else 0.0,
            "fairness_max_wait_seconds": round(fairness_max_wait_seconds, 3),
            "alerts": alerts,
            "seats": [seat.to_dict() for seat in seats],
            "human_yield_receipts": [ev.to_dict() for ev in yield_events],
        }

    def validate_audio_meters(
        self,
        *,
        now_ms: int,
        stale_after_ms: int = 1000,
        noise_floor: float = 0.005,
        target_pids: list[int] | None = None,
        samples: list[dict[str, Any]] | None = None,
        force_python: bool = False,
    ) -> dict[str, Any]:
        """Validate per-process WASAPI audio-meter snapshots via ``wasapi_meter_s0``."""
        resolved_now_ms = _require_non_negative_int(now_ms, "now_ms")
        resolved_stale_after_ms = _require_non_negative_int(stale_after_ms, "stale_after_ms")
        resolved_noise_floor = _require_non_negative_finite(noise_floor, "noise_floor")
        return _validate_wasapi_meters(
            now_ms=resolved_now_ms,
            stale_after_ms=resolved_stale_after_ms,
            noise_floor=resolved_noise_floor,
            target_pids=target_pids,
            samples=samples,
            force_python=force_python,
        )

    def evaluate_pressure_balance(
        self,
        *,
        ram_utilization: float = 0.0,
        cpu_utilization: float = 0.0,
        handle_utilization: float = 0.0,
        handle_count: int = 0,
        wasapi_buffer_pressure: float = 0.0,
        wasapi_glitch_count: int = 0,
        wasapi_stale_meter_count: int = 0,
        top_k_candidates: int | None = None,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Evaluate live multi-seat pressure balance using tracked seat snapshots.

        Strictly governed by real resource telemetry (zero invented seat caps) and
        never selects Desktop-1 seats as rebalance candidates.
        """
        from fractalpus.desktop_pool.multi_seat_pressure_balancer import (
            MultiSeatPressureBalancer,
            ResourcePressureSignals,
            SeatPressureInput,
        )

        with self._lock:
            seats = list(self._seats.values())

        seat_inputs = [
            SeatPressureInput(
                seat_id=seat.seat_id,
                desktop_id=seat.desktop_id,
                status=seat.status,
                latency_ms=seat.latency_ms,
                is_active=seat.status in {"healthy", "active"},
                is_desktop_one=is_desktop_one(seat.desktop_id),
            )
            for seat in seats
        ]
        signals = ResourcePressureSignals(
            ram_utilization=ram_utilization,
            cpu_utilization=cpu_utilization,
            handle_utilization=handle_utilization,
            handle_count=handle_count,
            wasapi_buffer_pressure=wasapi_buffer_pressure,
            wasapi_glitch_count=wasapi_glitch_count,
            wasapi_stale_meter_count=wasapi_stale_meter_count,
            timestamp=timestamp,
        )
        balancer = MultiSeatPressureBalancer()
        decision = balancer.evaluate(
            signals,
            seat_inputs,
            timestamp=timestamp,
            top_k_candidates=top_k_candidates,
        )
        return decision.to_dict()

    def render_plain_english_summary(self) -> str:
        """Render a concise plain-English operator summary for a watchable mosaic dashboard."""
        telemetry = self.aggregate_telemetry()
        total_seats = telemetry["total_seats"]
        healthy_seats = telemetry["healthy_seats"]
        total_actions = telemetry["total_actions_completed"]
        avg_latency = telemetry["avg_latency_ms"]
        focus_steals = telemetry["focus_steal_count"]
        yield_count = telemetry["human_yield_count"]

        if telemetry["desktop1_compliant"]:
            guard_line = (
                f"Desktop-1 guard: COMPLIANT (0 focus steals; {yield_count} clean human-input yield(s))."
            )
        else:
            guard_line = (
                f"Desktop-1 guard: ALERT — NON-COMPLIANT ({focus_steals} focus-steal/interference "
                f"event(s) detected; immediate operator attention required)."
            )

        return (
            f"Mosaic pool: {healthy_seats}/{total_seats} seat(s) healthy, "
            f"{total_actions} action(s) completed, avg latency {avg_latency:.1f} ms. "
            f"{guard_line}"
        )
