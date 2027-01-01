"""Real-time Multi-Seat WASAPI/RAM/CPU/Handle Pressure Balancer.

Coordinates concurrent desktop pool seats using live resource telemetry only
(zero invented concurrency caps) and strictly protects Desktop-1 from
rebalancing or disruption.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from fractalpus.desktop_pool.multi_seat_lease_arbitrator import (
    LeaseDecision,
    LeaseRequest,
    MultiSeatLeaseArbitrator,
)

PRESSURE_LEVEL_NOMINAL = "nominal"
PRESSURE_LEVEL_ELEVATED = "elevated"
PRESSURE_LEVEL_BACKPRESSURE = "backpressure"
PRESSURE_LEVEL_CRITICAL = "critical"

ACTION_ALLOW_SCALE_UP = "allow_scale_up"
ACTION_SHED_CAPTURE_FPS = "shed_capture_fps"
ACTION_THROTTLE_NON_ACTIVE_SEATS = "throttle_non_active_seats"
ACTION_DEFER_NEW_SEAT = "defer_new_seat"
ACTION_REBALANCE_CANDIDATES = "rebalance_candidates"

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

_DEGRADED_STATUSES = frozenset({"degraded", "unhealthy", "stalled", "error", "timeout"})


def _is_desktop_one(desktop_id: str | None) -> bool:
    if not isinstance(desktop_id, str):
        return False
    normalized = " ".join(desktop_id.strip().lower().split())
    return normalized in _DESKTOP_1_ALIASES


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _require_non_negative_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


def _require_ratio(value: Any, name: str) -> float:
    result = _require_non_negative_finite(value, name)
    if result > 1.0:
        raise ValueError(f"{name} must be within [0.0, 1.0]")
    return result


def _require_positive_finite(value: Any, name: str) -> float:
    result = _require_non_negative_finite(value, name)
    if result <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return result


@dataclass(frozen=True)
class ResourcePressureSignals:
    """Point-in-time host and audio-subsystem pressure telemetry."""

    ram_utilization: float = 0.0
    cpu_utilization: float = 0.0
    handle_utilization: float = 0.0
    handle_count: int = 0
    wasapi_buffer_pressure: float = 0.0
    wasapi_glitch_count: int = 0
    wasapi_stale_meter_count: int = 0
    timestamp: float | None = None

    def validate(self) -> None:
        """Fail closed on bool, NaN, Inf, negative, or out-of-range values."""
        _require_ratio(self.ram_utilization, "ram_utilization")
        _require_ratio(self.cpu_utilization, "cpu_utilization")
        _require_ratio(self.handle_utilization, "handle_utilization")
        _require_non_negative_int(self.handle_count, "handle_count")
        _require_ratio(self.wasapi_buffer_pressure, "wasapi_buffer_pressure")
        _require_non_negative_int(self.wasapi_glitch_count, "wasapi_glitch_count")
        _require_non_negative_int(self.wasapi_stale_meter_count, "wasapi_stale_meter_count")
        if self.timestamp is not None:
            _require_non_negative_finite(self.timestamp, "timestamp")


@dataclass(frozen=True)
class SeatPressureInput:
    """Per-seat resource and latency input used for rebalance ranking."""

    seat_id: str
    desktop_id: str
    status: str = "healthy"
    latency_ms: float = 0.0
    ram_mb: float = 0.0
    cpu_percent: float = 0.0
    handle_count: int = 0
    is_active: bool = True
    is_desktop_one: bool | None = None

    def validate(self) -> None:
        """Fail closed on invalid identifiers, booleans, or non-finite/negative metrics."""
        if not isinstance(self.seat_id, str) or not self.seat_id.strip():
            raise ValueError("seat_id must be a non-empty string")
        if not isinstance(self.desktop_id, str) or not self.desktop_id.strip():
            raise ValueError("desktop_id must be a non-empty string")
        if not isinstance(self.is_active, bool):
            raise ValueError("is_active must be a bool")  # noqa: TRY004
        if self.is_desktop_one is not None and not isinstance(self.is_desktop_one, bool):
            raise ValueError("is_desktop_one must be a bool or None")
        _require_non_negative_finite(self.latency_ms, "latency_ms")
        _require_non_negative_finite(self.ram_mb, "ram_mb")
        _require_non_negative_finite(self.cpu_percent, "cpu_percent")
        _require_non_negative_int(self.handle_count, "handle_count")

    def resolved_is_desktop_one(self) -> bool:
        if self.is_desktop_one is True:
            return True
        return _is_desktop_one(self.desktop_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id.strip(),
            "desktop_id": self.desktop_id.strip(),
            "status": str(self.status or "healthy").strip().lower(),
            "latency_ms": round(float(self.latency_ms), 3),
            "ram_mb": round(float(self.ram_mb), 3),
            "cpu_percent": round(float(self.cpu_percent), 3),
            "handle_count": self.handle_count,
            "is_active": self.is_active,
            "is_desktop_one": self.resolved_is_desktop_one(),
        }


@dataclass(frozen=True)
class RebalanceCandidate:
    """Ranked non-Desktop-1 seat eligible for graceful rebalancing."""

    seat_id: str
    desktop_id: str
    score: float
    reasons: tuple[str, ...]
    latency_ms: float
    ram_mb: float
    cpu_percent: float
    handle_count: int
    is_active: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "desktop_id": self.desktop_id,
            "score": round(self.score, 4),
            "reasons": list(self.reasons),
            "latency_ms": round(self.latency_ms, 3),
            "ram_mb": round(self.ram_mb, 3),
            "cpu_percent": round(self.cpu_percent, 3),
            "handle_count": self.handle_count,
            "is_active": self.is_active,
        }


@dataclass(frozen=True)
class PressureBalanceDecision:
    """Deterministic pressure level, recommended actions, and rebalance candidates."""

    level: str
    composite_score: float
    recommended_actions: tuple[str, ...]
    dominant_signal: str
    signal_scores: dict[str, float]
    rebalance_candidates: tuple[RebalanceCandidate, ...]
    protected_desktop_one_seats: tuple[str, ...]
    seat_count: int
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "composite_score": round(self.composite_score, 4),
            "recommended_actions": list(self.recommended_actions),
            "dominant_signal": self.dominant_signal,
            "signal_scores": {k: round(v, 4) for k, v in self.signal_scores.items()},
            "rebalance_candidates": [c.to_dict() for c in self.rebalance_candidates],
            "protected_desktop_one_seats": list(self.protected_desktop_one_seats),
            "seat_count": self.seat_count,
            "timestamp": round(self.timestamp, 3),
        }


@dataclass
class MultiSeatPressureBalancer:
    """Thread-safe pressure balancer governed solely by live resource telemetry.

    Intentionally enforces zero invented seat or concurrency caps.
    """

    elevated_threshold: float = 0.60
    backpressure_threshold: float = 0.78
    critical_threshold: float = 0.90
    latency_reference_ms: float = 250.0
    wasapi_glitch_saturation: int = 10
    wasapi_stale_saturation: int = 5
    lease_arbitrator: MultiSeatLeaseArbitrator | None = field(default=None, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _evaluation_count: int = field(default=0, init=False, repr=False)
    _last_decision: PressureBalanceDecision | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        _require_ratio(self.elevated_threshold, "elevated_threshold")
        _require_ratio(self.backpressure_threshold, "backpressure_threshold")
        _require_ratio(self.critical_threshold, "critical_threshold")
        if not (self.elevated_threshold < self.backpressure_threshold < self.critical_threshold):
            raise ValueError(
                "Thresholds must satisfy elevated_threshold < backpressure_threshold < critical_threshold"
            )
        _require_positive_finite(self.latency_reference_ms, "latency_reference_ms")
        if isinstance(self.wasapi_glitch_saturation, bool) or not isinstance(
            self.wasapi_glitch_saturation, int
        ) or self.wasapi_glitch_saturation <= 0:
            raise ValueError("wasapi_glitch_saturation must be a positive int")
        if isinstance(self.wasapi_stale_saturation, bool) or not isinstance(
            self.wasapi_stale_saturation, int
        ) or self.wasapi_stale_saturation <= 0:
            raise ValueError("wasapi_stale_saturation must be a positive int")

    def _classify_level(self, composite_score: float) -> tuple[str, tuple[str, ...]]:
        if composite_score >= self.critical_threshold:
            return (
                PRESSURE_LEVEL_CRITICAL,
                (
                    ACTION_SHED_CAPTURE_FPS,
                    ACTION_THROTTLE_NON_ACTIVE_SEATS,
                    ACTION_DEFER_NEW_SEAT,
                    ACTION_REBALANCE_CANDIDATES,
                ),
            )
        if composite_score >= self.backpressure_threshold:
            return (
                PRESSURE_LEVEL_BACKPRESSURE,
                (
                    ACTION_SHED_CAPTURE_FPS,
                    ACTION_THROTTLE_NON_ACTIVE_SEATS,
                    ACTION_REBALANCE_CANDIDATES,
                ),
            )
        if composite_score >= self.elevated_threshold:
            return (
                PRESSURE_LEVEL_ELEVATED,
                (ACTION_SHED_CAPTURE_FPS,),
            )
        return (
            PRESSURE_LEVEL_NOMINAL,
            (ACTION_ALLOW_SCALE_UP,),
        )

    def _score_seat(self, seat: SeatPressureInput) -> RebalanceCandidate:
        reasons: list[str] = []
        norm_latency = min(1.0, float(seat.latency_ms) / self.latency_reference_ms)
        if norm_latency >= 0.5:
            reasons.append("high_latency")

        norm_ram = min(1.0, float(seat.ram_mb) / 2048.0)
        if norm_ram >= 0.5:
            reasons.append("high_ram")

        norm_cpu = min(1.0, float(seat.cpu_percent) / 100.0)
        if norm_cpu >= 0.5:
            reasons.append("high_cpu")

        norm_handles = min(1.0, float(seat.handle_count) / 2000.0)
        if norm_handles >= 0.5:
            reasons.append("high_handles")

        status_lower = str(seat.status or "healthy").strip().lower()
        degraded_bonus = 0.25 if status_lower in _DEGRADED_STATUSES else 0.0
        if degraded_bonus > 0.0:
            reasons.append(f"status:{status_lower}")

        inactive_bonus = 0.15 if not seat.is_active else 0.0
        if inactive_bonus > 0.0:
            reasons.append("inactive_seat")

        score = min(
            1.0,
            (0.35 * norm_latency)
            + (0.20 * norm_ram)
            + (0.20 * norm_cpu)
            + (0.10 * norm_handles)
            + degraded_bonus
            + inactive_bonus,
        )
        return RebalanceCandidate(
            seat_id=seat.seat_id.strip(),
            desktop_id=seat.desktop_id.strip(),
            score=score,
            reasons=tuple(reasons) if reasons else ("baseline_load",),
            latency_ms=float(seat.latency_ms),
            ram_mb=float(seat.ram_mb),
            cpu_percent=float(seat.cpu_percent),
            handle_count=seat.handle_count,
            is_active=seat.is_active,
        )

    def evaluate(
        self,
        signals: ResourcePressureSignals,
        seats: Iterable[SeatPressureInput] = (),
        *,
        timestamp: float | None = None,
        top_k_candidates: int | None = None,
    ) -> PressureBalanceDecision:
        """Evaluate live pressure signals and rank non-Desktop-1 rebalance candidates."""
        if not isinstance(signals, ResourcePressureSignals):
            raise TypeError("signals must be a ResourcePressureSignals instance")
        signals.validate()

        if top_k_candidates is not None:
            _require_non_negative_int(top_k_candidates, "top_k_candidates")

        ts = (
            signals.timestamp
            if timestamp is None and signals.timestamp is not None
            else (
                time.time()
                if timestamp is None
                else _require_non_negative_finite(timestamp, "timestamp")
            )
        )

        validated_seats: list[SeatPressureInput] = []
        for seat in seats:
            if not isinstance(seat, SeatPressureInput):
                raise TypeError("each seat must be a SeatPressureInput instance")
            seat.validate()
            validated_seats.append(seat)

        protected_desktop_one: list[str] = []
        eligible_candidates: list[RebalanceCandidate] = []
        max_latency_ms = 0.0

        for seat in validated_seats:
            max_latency_ms = max(max_latency_ms, float(seat.latency_ms))
            if seat.resolved_is_desktop_one():
                protected_desktop_one.append(seat.seat_id.strip())
                continue
            eligible_candidates.append(self._score_seat(seat))

        wasapi_glitch_score = min(1.0, signals.wasapi_glitch_count / self.wasapi_glitch_saturation)
        wasapi_stale_score = min(
            1.0, signals.wasapi_stale_meter_count / self.wasapi_stale_saturation
        )
        wasapi_score = max(signals.wasapi_buffer_pressure, wasapi_glitch_score, wasapi_stale_score)
        latency_score = min(1.0, max_latency_ms / self.latency_reference_ms)

        signal_scores = {
            "ram": float(signals.ram_utilization),
            "cpu": float(signals.cpu_utilization),
            "handles": float(signals.handle_utilization),
            "wasapi": float(wasapi_score),
            "wasapi_buffer": float(signals.wasapi_buffer_pressure),
            "wasapi_glitch": float(wasapi_glitch_score),
            "wasapi_stale": float(wasapi_stale_score),
            "latency": float(latency_score),
        }

        primary_signals = {
            "ram": signal_scores["ram"],
            "cpu": signal_scores["cpu"],
            "handles": signal_scores["handles"],
            "wasapi": signal_scores["wasapi"],
            "latency": signal_scores["latency"],
        }
        dominant_signal = max(primary_signals, key=lambda key: (primary_signals[key], key))
        peak_signal = primary_signals[dominant_signal]

        weighted_blend = (
            0.28 * signal_scores["ram"]
            + 0.25 * signal_scores["cpu"]
            + 0.17 * signal_scores["handles"]
            + 0.20 * signal_scores["wasapi"]
            + 0.10 * signal_scores["latency"]
        )
        # Ensure a single spiking resource cannot be masked by idle peers.
        composite_score = min(1.0, max(weighted_blend, peak_signal * 0.98))

        level, recommended_actions = self._classify_level(composite_score)

        eligible_candidates.sort(key=lambda item: (-item.score, item.seat_id))
        if top_k_candidates is not None:
            eligible_candidates = eligible_candidates[:top_k_candidates]

        decision = PressureBalanceDecision(
            level=level,
            composite_score=composite_score,
            recommended_actions=recommended_actions,
            dominant_signal=dominant_signal,
            signal_scores=signal_scores,
            rebalance_candidates=tuple(eligible_candidates),
            protected_desktop_one_seats=tuple(sorted(protected_desktop_one)),
            seat_count=len(validated_seats),
            timestamp=ts,
        )

        with self._lock:
            self._evaluation_count += 1
            self._last_decision = decision
            arbitrator = self.lease_arbitrator

        if arbitrator is not None:
            arbitrator.apply_pressure_decision(decision)

        return decision

    def evaluate_with_arbitration(
        self,
        signals: ResourcePressureSignals,
        seats: Iterable[SeatPressureInput] = (),
        lease_requests: Iterable[LeaseRequest] = (),
        *,
        arbitrator: MultiSeatLeaseArbitrator | None = None,
        timestamp: float | None = None,
        top_k_candidates: int | None = None,
    ) -> tuple[PressureBalanceDecision, list[LeaseDecision]]:
        """Evaluate live pressure and arbitrate hardware-input lease requests."""
        decision = self.evaluate(
            signals,
            seats,
            timestamp=timestamp,
            top_k_candidates=top_k_candidates,
        )
        active_arbitrator = arbitrator if arbitrator is not None else self.lease_arbitrator
        if active_arbitrator is None:
            active_arbitrator = MultiSeatLeaseArbitrator()
        active_arbitrator.apply_pressure_decision(decision)
        lease_decisions = active_arbitrator.arbitrate(lease_requests, now=decision.timestamp)
        return decision, lease_decisions

    @property
    def evaluation_count(self) -> int:
        with self._lock:
            return self._evaluation_count

    @property
    def last_decision(self) -> PressureBalanceDecision | None:
        with self._lock:
            return self._last_decision
