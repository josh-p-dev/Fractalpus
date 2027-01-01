"""Autonomous shift-budget anomaly and runaway-loop circuit breaker (EZ-3 #8885).

Detects unproductive runaway loops by combining:
- repeated identical ``action_signature`` streaks with zero progress or failure,
- cumulative zero-progress spend tracking (``progress_delta <= 0.0`` or ``not succeeded``),
- rolling spend-velocity anomaly ratio and statistical z-score against baseline spend.

Design invariants:
- Zero blunt per-shift dollar ceiling (``INVENTED_CAP``-free): productive sequences
  with positive ``progress_delta`` stay open regardless of total spend.
- Fails closed (``ValueError``) on negative ``cost_usd`` or non-finite numeric inputs.
- Uses ``datetime.timezone.utc`` for Python 3.10+ compatibility.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_finite_float(name: str, value: float, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite real number, got {type(value).__name__}")
    coerced = float(value)
    if not math.isfinite(coerced):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and coerced < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {coerced!r}")
    return coerced


@dataclass(frozen=True, slots=True)
class ShiftSpendEvent:
    """Single observed spend event evaluated by the runaway-loop circuit breaker."""

    event_id: str
    action_signature: str
    cost_usd: float
    progress_delta: float
    succeeded: bool
    timestamp: float = 0.0
    ts_utc: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.event_id, str) or not self.event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        if not isinstance(self.action_signature, str) or not self.action_signature.strip():
            raise ValueError("action_signature must be a non-empty string")
        _validate_finite_float("cost_usd", self.cost_usd, allow_negative=False)
        _validate_finite_float("progress_delta", self.progress_delta, allow_negative=True)
        _validate_finite_float("timestamp", self.timestamp, allow_negative=True)
        if not isinstance(self.succeeded, bool):
            raise TypeError(f"succeeded must be bool, got {type(self.succeeded).__name__}")


@dataclass(frozen=True, slots=True)
class BreakerDecision:
    """Structured decision returned by ``evaluate_runaway_loop_breaker``."""

    tripped: bool
    reason: str
    triggering_signature: str | None
    repeat_streak: int
    zero_progress_spend_usd: float
    spend_velocity_ratio: float
    z_score: float
    evaluated_events: int
    evaluated_at_utc: str


def _is_unproductive(event: ShiftSpendEvent) -> bool:
    return (not event.succeeded) or event.progress_delta <= 0.0


def _compute_spend_anomaly(
    events: Sequence[ShiftSpendEvent],
    *,
    baseline_window_size: int | None,
) -> tuple[float, float]:
    """Return ``(spend_velocity_ratio, z_score)`` for the latest spend event."""
    if len(events) < 2:
        return (1.0, 0.0)

    costs = [float(e.cost_usd) for e in events]
    if baseline_window_size is not None:
        if baseline_window_size < 1:
            raise ValueError("baseline_window_size must be >= 1 when provided")
        baseline = costs[-(baseline_window_size + 1) : -1]
    else:
        baseline = costs[:-1]

    if not baseline:
        return (1.0, 0.0)

    latest = costs[-1]
    mean = sum(baseline) / len(baseline)
    variance = sum((c - mean) ** 2 for c in baseline) / len(baseline)
    std = math.sqrt(variance)

    if mean <= 0.0:
        velocity_ratio = float("inf") if latest > 0.0 else 1.0
    else:
        velocity_ratio = latest / mean

    if std <= 0.0:
        if latest > mean:
            z_score = float("inf")
        elif latest < mean:
            z_score = float("-inf")
        else:
            z_score = 0.0
    else:
        z_score = (latest - mean) / std

    return (velocity_ratio, z_score)


def evaluate_runaway_loop_breaker(
    events: Sequence[ShiftSpendEvent],
    *,
    repeat_streak_threshold: int = 3,
    velocity_ratio_threshold: float = 3.0,
    z_score_threshold: float = 3.0,
    baseline_window_size: int | None = None,
    evaluated_at_utc: str | None = None,
) -> BreakerDecision:
    """Evaluate shift spend events for runaway-loop or spend-velocity anomalies.

    Trips when either:
    1. A consecutive streak of unproductive (``not succeeded`` or ``progress_delta <= 0.0``)
       events with the same ``action_signature`` reaches ``repeat_streak_threshold``.
    2. The latest event is unproductive and its spend exhibits a velocity ratio
       >= ``velocity_ratio_threshold`` or statistical z-score >= ``z_score_threshold``
       relative to prior baseline events.
    """
    if repeat_streak_threshold < 2:
        raise ValueError("repeat_streak_threshold must be >= 2")
    _validate_finite_float(
        "velocity_ratio_threshold", velocity_ratio_threshold, allow_negative=False
    )
    _validate_finite_float("z_score_threshold", z_score_threshold, allow_negative=False)

    now_iso = evaluated_at_utc if evaluated_at_utc is not None else _utc_now_iso()
    if not events:
        return BreakerDecision(
            tripped=False,
            reason="no_events",
            triggering_signature=None,
            repeat_streak=0,
            zero_progress_spend_usd=0.0,
            spend_velocity_ratio=1.0,
            z_score=0.0,
            evaluated_events=0,
            evaluated_at_utc=now_iso,
        )

    # Validate every event defensively (guards against duck-typed/mutated objects).
    for event in events:
        _validate_finite_float("cost_usd", event.cost_usd, allow_negative=False)
        _validate_finite_float("progress_delta", event.progress_delta, allow_negative=True)
        _validate_finite_float("timestamp", event.timestamp, allow_negative=True)

    zero_progress_spend = sum(
        float(e.cost_usd) for e in events if _is_unproductive(e)
    )

    max_streak = 0
    max_streak_sig: str | None = None
    current_streak = 0
    current_sig: str | None = None

    for event in events:
        if _is_unproductive(event):
            if event.action_signature == current_sig:
                current_streak += 1
            else:
                current_sig = event.action_signature
                current_streak = 1
            if current_streak >= max_streak:
                max_streak = current_streak
                max_streak_sig = current_sig
        else:
            current_sig = None
            current_streak = 0

    velocity_ratio, z_score = _compute_spend_anomaly(
        events, baseline_window_size=baseline_window_size
    )

    if max_streak >= repeat_streak_threshold:
        return BreakerDecision(
            tripped=True,
            reason=f"repeat_zero_progress_streak:{max_streak}",
            triggering_signature=max_streak_sig,
            repeat_streak=max_streak,
            zero_progress_spend_usd=round(zero_progress_spend, 10),
            spend_velocity_ratio=velocity_ratio,
            z_score=z_score,
            evaluated_events=len(events),
            evaluated_at_utc=now_iso,
        )

    latest = events[-1]
    if _is_unproductive(latest) and (
        velocity_ratio >= velocity_ratio_threshold or z_score >= z_score_threshold
    ):
        return BreakerDecision(
            tripped=True,
            reason=f"spend_velocity_anomaly:ratio={velocity_ratio:.2f},z={z_score:.2f}",
            triggering_signature=latest.action_signature,
            repeat_streak=max_streak,
            zero_progress_spend_usd=round(zero_progress_spend, 10),
            spend_velocity_ratio=velocity_ratio,
            z_score=z_score,
            evaluated_events=len(events),
            evaluated_at_utc=now_iso,
        )

    return BreakerDecision(
        tripped=False,
        reason="ok",
        triggering_signature=None,
        repeat_streak=max_streak,
        zero_progress_spend_usd=round(zero_progress_spend, 10),
        spend_velocity_ratio=velocity_ratio,
        z_score=z_score,
        evaluated_events=len(events),
        evaluated_at_utc=now_iso,
    )
