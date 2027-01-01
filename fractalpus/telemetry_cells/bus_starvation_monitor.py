"""Live Event-Bus Latency & Starvation Alert Monitor (PEP 420 cell, pure stdlib).

Evaluates per-channel event-bus dispatch latency percentiles (p50/p95/p99) and
unacknowledged message age independently for every channel so fast channels
never mask a single starved consumer. Emits JSON-serializable alert reports
and OTLP-ready metric dictionaries compatible with ``otlp_fleet_exporter``.

Pure Python 3.10+ stdlib.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "BusChannelSample",
    "ChannelStarvationStatus",
    "StarvationAlertReport",
    "evaluate_bus_starvation",
    "starvation_report_to_otlp_metrics",
]


def _validate_non_negative_finite(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{label} must be a finite non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{label} must be finite and >= 0, got {value!r}")
    return result


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute percentile via linear interpolation on a sorted sequence."""
    count = len(sorted_values)
    if count == 0:
        return 0.0
    if count == 1:
        return float(sorted_values[0])
    rank = (pct / 100.0) * (count - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return float(sorted_values[lower])
    weight = rank - lower
    return float(
        sorted_values[lower] + weight * (sorted_values[upper] - sorted_values[lower])
    )


def _format_utc_iso(now: datetime | None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc).isoformat()
    return now.astimezone(timezone.utc).isoformat()


@dataclass(frozen=True)
class BusChannelSample:
    """Observed latency and queue-age snapshot for a single event-bus channel."""

    channel: str
    dispatch_latencies_ms: tuple[float, ...] = ()
    oldest_unacked_age_s: float = 0.0
    unacked_count: int = 0
    consumer_id: str | None = None
    observed_at: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.channel, str) or not self.channel.strip():
            raise ValueError("channel must be a non-empty string")
        coerced = tuple(
            _validate_non_negative_finite(v, f"dispatch_latencies_ms[{i}]")
            for i, v in enumerate(self.dispatch_latencies_ms)
        )
        object.__setattr__(self, "dispatch_latencies_ms", coerced)
        age = _validate_non_negative_finite(
            self.oldest_unacked_age_s, "oldest_unacked_age_s"
        )
        object.__setattr__(self, "oldest_unacked_age_s", age)
        if isinstance(self.unacked_count, bool) or not isinstance(
            self.unacked_count, int
        ):
            raise TypeError("unacked_count must be a non-negative integer")
        if self.unacked_count < 0:
            raise ValueError(
                f"unacked_count must be >= 0, got {self.unacked_count!r}"
            )


@dataclass(frozen=True)
class ChannelStarvationStatus:
    """Computed latency percentiles and starvation diagnostics for one channel."""

    channel: str
    sample_count: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    oldest_unacked_age_s: float
    unacked_count: int
    starved: bool
    reasons: tuple[str, ...]
    consumer_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "channel": self.channel,
            "sample_count": self.sample_count,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "p99_ms": self.p99_ms,
            "oldest_unacked_age_s": self.oldest_unacked_age_s,
            "unacked_count": self.unacked_count,
            "starved": self.starved,
            "reasons": list(self.reasons),
        }
        if self.consumer_id is not None:
            payload["consumer_id"] = self.consumer_id
        return payload


@dataclass(frozen=True)
class StarvationAlertReport:
    """Fleet-wide event-bus latency and starvation evaluation report."""

    evaluated_at: str
    age_threshold_s: float
    latency_p99_threshold_ms: float | None
    channels: tuple[ChannelStarvationStatus, ...]
    starved_channels: tuple[str, ...]
    starved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "evaluated_at": self.evaluated_at,
            "age_threshold_s": self.age_threshold_s,
            "latency_p99_threshold_ms": self.latency_p99_threshold_ms,
            "channels": [ch.to_dict() for ch in self.channels],
            "starved_channels": list(self.starved_channels),
            "starved": self.starved,
        }

    def to_otlp_metrics(self) -> list[dict[str, Any]]:
        """Return OTLP-ready metric dictionaries for this report."""
        return starvation_report_to_otlp_metrics(self)


def evaluate_bus_starvation(
    samples: Sequence[BusChannelSample],
    *,
    age_threshold_s: float = 30.0,
    latency_p99_threshold_ms: float | None = None,
    now: datetime | None = None,
) -> StarvationAlertReport:
    """Evaluate every event-bus channel independently for starvation and latency."""
    validated_age_threshold = _validate_non_negative_finite(
        age_threshold_s, "age_threshold_s"
    )
    validated_p99_threshold: float | None = None
    if latency_p99_threshold_ms is not None:
        validated_p99_threshold = _validate_non_negative_finite(
            latency_p99_threshold_ms, "latency_p99_threshold_ms"
        )

    statuses: list[ChannelStarvationStatus] = []
    starved_names: list[str] = []

    for sample in samples:
        sorted_latencies = sorted(sample.dispatch_latencies_ms)
        sample_count = len(sorted_latencies)
        p50 = _percentile(sorted_latencies, 50.0)
        p95 = _percentile(sorted_latencies, 95.0)
        p99 = _percentile(sorted_latencies, 99.0)

        reasons: list[str] = []
        if sample.unacked_count > 0 and sample.oldest_unacked_age_s > validated_age_threshold:
            reasons.append("unacked_age_exceeded")
        if (
            validated_p99_threshold is not None
            and sample_count > 0
            and p99 > validated_p99_threshold
        ):
            reasons.append("p99_latency_exceeded")

        is_starved = bool(reasons)
        if is_starved:
            starved_names.append(sample.channel)

        statuses.append(
            ChannelStarvationStatus(
                channel=sample.channel,
                sample_count=sample_count,
                p50_ms=p50,
                p95_ms=p95,
                p99_ms=p99,
                oldest_unacked_age_s=sample.oldest_unacked_age_s,
                unacked_count=sample.unacked_count,
                starved=is_starved,
                reasons=tuple(reasons),
                consumer_id=sample.consumer_id,
            )
        )

    starved_tuple = tuple(starved_names)
    return StarvationAlertReport(
        evaluated_at=_format_utc_iso(now),
        age_threshold_s=validated_age_threshold,
        latency_p99_threshold_ms=validated_p99_threshold,
        channels=tuple(statuses),
        starved_channels=starved_tuple,
        starved=bool(starved_tuple),
    )


def starvation_report_to_otlp_metrics(
    report: StarvationAlertReport,
) -> list[dict[str, Any]]:
    """Convert a ``StarvationAlertReport`` into OTLP-ready metric dictionaries."""
    metrics: list[dict[str, Any]] = []
    for ch in report.channels:
        base_attrs: dict[str, Any] = {"channel": ch.channel}
        starved_attrs: dict[str, Any] = {"channel": ch.channel}
        if ch.consumer_id is not None:
            starved_attrs["consumer_id"] = ch.consumer_id

        metrics.extend(
            [
                {
                    "name": "fractalpus.bus.latency.p50_ms",
                    "value": ch.p50_ms,
                    "metric_type": "gauge",
                    "unit": "ms",
                    "description": "Event-bus channel p50 dispatch latency in milliseconds.",
                    "attributes": dict(base_attrs),
                },
                {
                    "name": "fractalpus.bus.latency.p95_ms",
                    "value": ch.p95_ms,
                    "metric_type": "gauge",
                    "unit": "ms",
                    "description": "Event-bus channel p95 dispatch latency in milliseconds.",
                    "attributes": dict(base_attrs),
                },
                {
                    "name": "fractalpus.bus.latency.p99_ms",
                    "value": ch.p99_ms,
                    "metric_type": "gauge",
                    "unit": "ms",
                    "description": "Event-bus channel p99 dispatch latency in milliseconds.",
                    "attributes": dict(base_attrs),
                },
                {
                    "name": "fractalpus.bus.queue.oldest_unacked_age_s",
                    "value": ch.oldest_unacked_age_s,
                    "metric_type": "gauge",
                    "unit": "s",
                    "description": "Age in seconds of the oldest unacknowledged message.",
                    "attributes": dict(base_attrs),
                },
                {
                    "name": "fractalpus.bus.queue.unacked_count",
                    "value": ch.unacked_count,
                    "metric_type": "gauge",
                    "unit": "1",
                    "description": "Number of unacknowledged messages on the channel.",
                    "attributes": dict(base_attrs),
                },
                {
                    "name": "fractalpus.bus.channel.starved",
                    "value": 1 if ch.starved else 0,
                    "metric_type": "gauge",
                    "unit": "1",
                    "description": "Indicator (1=starved, 0=healthy) for channel starvation.",
                    "attributes": starved_attrs,
                },
            ]
        )

    metrics.append(
        {
            "name": "fractalpus.bus.starved_channels.count",
            "value": len(report.starved_channels),
            "metric_type": "gauge",
            "unit": "1",
            "description": "Count of currently starved event-bus channels.",
            "attributes": {},
        }
    )
    return metrics
