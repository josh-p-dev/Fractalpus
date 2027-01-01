"""Real-Time Fleet Telemetry Anomaly and Regression Detector.

Pure Python 3.10+ stdlib telemetry cell that detects latency and error-rate
regressions across Fractalpus subsystems using rolling mean/variance, z-score
scoring, and exponentially weighted moving averages (EWMA).

Honesty invariants:
- Subsystems with fewer than ``min_baseline_samples`` valid baseline points
  never emit false regression alerts.
- Non-finite (NaN/Inf) and negative latency or error-rate observations are
  safely skipped without crashing.
- Zero-variance baselines still detect non-zero spikes cleanly without
  raising ``ZeroDivisionError``.
- Pure stdlib only (no third-party numeric dependencies).
"""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.telemetry_cells.tenant_quota_telemetry import (
    BackpressureRecommendationV1,
    TenantQuotaTelemetryAggregator,
    TenantUtilizationSummaryV1,
)

__all__ = [
    "DEFAULT_CRITICAL_Z_THRESHOLD",
    "DEFAULT_EWMA_ALPHA",
    "DEFAULT_MIN_BASELINE_SAMPLES",
    "DEFAULT_WINDOW_SIZE",
    "DEFAULT_ZERO_VAR_EPSILON",
    "DEFAULT_Z_THRESHOLD",
    "FleetRegressionDetector",
    "FleetRegressionReportV1",
    "RegressionAlertV1",
    "RollingStats",
    "TelemetrySampleV1",
    "detect_fleet_regressions",
    "ingest_tenant_quota_telemetry",
]

DEFAULT_EWMA_ALPHA: float = 0.3
DEFAULT_MIN_BASELINE_SAMPLES: int = 5
DEFAULT_Z_THRESHOLD: float = 3.0
DEFAULT_CRITICAL_Z_THRESHOLD: float = 5.0
DEFAULT_WINDOW_SIZE: int = 50
DEFAULT_ZERO_VAR_EPSILON: float = 1e-6


@dataclass(slots=True)
class TelemetrySampleV1:
    """Single subsystem telemetry observation for latency and/or error rate."""

    subsystem: str
    latency_ms: float | None = None
    error_rate: float | None = None
    metric_name: str | None = None
    value: float | None = None
    timestamp_utc: str | None = None


@dataclass
class RegressionAlertV1:
    """Detected anomaly or regression alert for one subsystem metric."""

    subsystem: str
    metric: str
    current_value: float
    baseline_mean: float
    baseline_std: float
    ewma: float
    z_score: float
    severity: str
    reason: str
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize alert into a plain JSON-compatible dictionary."""
        return {
            "subsystem": self.subsystem,
            "metric": self.metric,
            "current_value": self.current_value,
            "baseline_mean": self.baseline_mean,
            "baseline_std": self.baseline_std,
            "ewma": self.ewma,
            "z_score": self.z_score,
            "severity": self.severity,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
        }

    def format_alert(self) -> str:
        """Format a concise plain-text alert naming the subsystem and z-score."""
        return (
            f"[{self.severity}] subsystem={self.subsystem} metric={self.metric} "
            f"current={self.current_value:.4f} baseline_mean={self.baseline_mean:.4f} "
            f"baseline_std={self.baseline_std:.4f} ewma={self.ewma:.4f} "
            f"z_score={self.z_score:.2f}"
        )


@dataclass
class FleetRegressionReportV1:
    """Aggregated regression detection report across fleet subsystems."""

    schema_version: str = "FleetRegressionReportV1"
    regressions: list[RegressionAlertV1] = field(default_factory=list)
    baseline_sample_count: int = 0
    evaluated_sample_count: int = 0
    timestamp_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_dict(self) -> dict[str, Any]:
        """Serialize report into a plain JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "regressions": [alert.to_dict() for alert in self.regressions],
            "baseline_sample_count": self.baseline_sample_count,
            "evaluated_sample_count": self.evaluated_sample_count,
            "timestamp_utc": self.timestamp_utc,
        }

    def render_markdown(self) -> str:
        """Render the fleet regression report as concise Markdown."""
        lines: list[str] = [
            "## Fleet Telemetry Regressions",
            "",
            f"- **Regressions Detected**: {len(self.regressions)}",
            f"- **Baseline Samples**: {self.baseline_sample_count}",
            f"- **Evaluated Samples**: {self.evaluated_sample_count}",
        ]
        if self.regressions:
            lines.extend(
                [
                    "",
                    "| Severity | Subsystem | Metric | Current | Baseline Mean | Baseline Std | EWMA | Z-Score |",
                    "| --- | --- | --- | --- | --- | --- | --- | --- |",
                ]
            )
            for alert in self.regressions:
                lines.append(
                    f"| {alert.severity} | `{alert.subsystem}` | `{alert.metric}` "
                    f"| {alert.current_value:.4f} | {alert.baseline_mean:.4f} "
                    f"| {alert.baseline_std:.4f} | {alert.ewma:.4f} | {alert.z_score:.2f} |"
                )
        return "\n".join(lines)


class RollingStats:
    """Streaming rolling window mean/std and EWMA tracker for a single metric."""

    def __init__(
        self,
        *,
        alpha: float = DEFAULT_EWMA_ALPHA,
        window_size: int = DEFAULT_WINDOW_SIZE,
        min_std: float | None = None,
        zero_var_epsilon: float = DEFAULT_ZERO_VAR_EPSILON,
    ) -> None:
        if not (0.0 < alpha <= 1.0):
            raise ValueError("alpha must be in (0.0, 1.0]")
        if window_size < 1:
            raise ValueError("window_size must be >= 1")
        self.alpha = float(alpha)
        self.window_size = int(window_size)
        self.min_std = float(min_std) if min_std is not None else None
        self.zero_var_epsilon = max(float(zero_var_epsilon), 0.0)
        self._values: deque[float] = deque(maxlen=self.window_size)
        self._ewma: float | None = None

    @property
    def count(self) -> int:
        """Number of observations currently stored in the rolling window."""
        return len(self._values)

    @property
    def ewma(self) -> float | None:
        """Current EWMA value, or ``None`` before the first valid observation."""
        return self._ewma

    def baseline_summary(self) -> tuple[float, float] | None:
        """Return ``(mean, std)`` for the current window, or ``None`` if empty."""
        n = len(self._values)
        if n == 0:
            return None
        mean = sum(self._values) / n
        variance = sum((x - mean) ** 2 for x in self._values) / n
        return mean, math.sqrt(variance)

    def evaluate_and_update(
        self,
        value: float,
        *,
        min_baseline_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
    ) -> tuple[bool, float, float, float, float]:
        """Score ``value`` against the prior baseline, then update rolling state.

        Returns ``(is_evaluated, baseline_mean, baseline_std, ewma, z_score)``.
        """
        n = len(self._values)
        prev_ewma = self._ewma
        new_ewma = value if prev_ewma is None else (self.alpha * value + (1.0 - self.alpha) * prev_ewma)

        if n < min_baseline_samples:
            self._values.append(value)
            self._ewma = new_ewma
            return False, 0.0, 0.0, new_ewma, 0.0

        baseline_mean = sum(self._values) / n
        variance = sum((x - baseline_mean) ** 2 for x in self._values) / n
        baseline_std = math.sqrt(variance)

        if baseline_std > 0.0:
            z_score = (value - baseline_mean) / baseline_std
        else:
            delta = value - baseline_mean
            if abs(delta) <= self.zero_var_epsilon:
                z_score = 0.0
            else:
                if self.min_std is not None and self.min_std > 0.0:
                    effective_std = self.min_std
                else:
                    effective_std = max(abs(baseline_mean) * 0.01, self.zero_var_epsilon)
                z_score = delta / effective_std

        self._values.append(value)
        self._ewma = new_ewma
        return True, baseline_mean, baseline_std, new_ewma, z_score


def _coerce_float(raw: Any) -> float | None:
    """Return finite non-negative float, or ``None`` if invalid."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0.0:
        return None
    return value


def _extract_observations(
    sample: TelemetrySampleV1 | Mapping[str, Any],
) -> tuple[str | None, str | None, list[tuple[str, float]]]:
    """Extract ``(subsystem, timestamp_utc, [(metric, value), ...])`` from a sample."""
    if isinstance(sample, Mapping):
        subsystem_raw = sample.get("subsystem")
        ts_raw = sample.get("timestamp_utc")
        latency_raw = sample.get("latency_ms")
        if latency_raw is None:
            latency_raw = sample.get("latency")
        error_rate_raw = sample.get("error_rate")
        metric_name_raw = sample.get("metric_name")
        value_raw = sample.get("value")
    else:
        subsystem_raw = getattr(sample, "subsystem", None)
        ts_raw = getattr(sample, "timestamp_utc", None)
        latency_raw = getattr(sample, "latency_ms", None)
        error_rate_raw = getattr(sample, "error_rate", None)
        metric_name_raw = getattr(sample, "metric_name", None)
        value_raw = getattr(sample, "value", None)

    if not subsystem_raw:
        return None, None, []
    subsystem = str(subsystem_raw).strip()
    if not subsystem:
        return None, None, []

    ts = str(ts_raw) if ts_raw else None
    observations: list[tuple[str, float]] = []

    lat = _coerce_float(latency_raw)
    if lat is not None:
        observations.append(("latency", lat))

    err = _coerce_float(error_rate_raw)
    if err is not None:
        observations.append(("error_rate", err))

    if metric_name_raw and value_raw is not None:
        val = _coerce_float(value_raw)
        if val is not None:
            observations.append((str(metric_name_raw).strip(), val))

    return subsystem, ts, observations


def _expand_tenant_quota_feed(
    tenant_feed: Any,
) -> list[TelemetrySampleV1 | Mapping[str, Any]]:
    """Expand duck-typed tenant quota feeds into telemetry sample records."""
    if tenant_feed is None:
        return []
    if isinstance(
        tenant_feed,
        (
            TenantQuotaTelemetryAggregator,
            TenantUtilizationSummaryV1,
            BackpressureRecommendationV1,
        ),
    ):
        return tenant_feed.to_telemetry_samples()
    to_samples = getattr(tenant_feed, "to_telemetry_samples", None)
    if callable(to_samples):
        return list(to_samples())
    if isinstance(tenant_feed, Mapping):
        return [tenant_feed]
    if isinstance(tenant_feed, Iterable) and not isinstance(tenant_feed, (str, bytes)):
        expanded: list[TelemetrySampleV1 | Mapping[str, Any]] = []
        for item in tenant_feed:
            item_to_samples = getattr(item, "to_telemetry_samples", None)
            if callable(item_to_samples):
                expanded.extend(item_to_samples())
            else:
                expanded.append(item)
        return expanded
    return []


class FleetRegressionDetector:
    """Streaming anomaly and regression detector keyed by ``(subsystem, metric)``."""

    def __init__(
        self,
        *,
        alpha: float = DEFAULT_EWMA_ALPHA,
        window_size: int = DEFAULT_WINDOW_SIZE,
        min_baseline_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
        z_threshold: float = DEFAULT_Z_THRESHOLD,
        critical_z_threshold: float = DEFAULT_CRITICAL_Z_THRESHOLD,
        min_std: float | None = None,
        zero_var_epsilon: float = DEFAULT_ZERO_VAR_EPSILON,
    ) -> None:
        self.alpha = alpha
        self.window_size = window_size
        self.min_baseline_samples = max(int(min_baseline_samples), 1)
        self.z_threshold = float(z_threshold)
        self.critical_z_threshold = max(float(critical_z_threshold), self.z_threshold)
        self.min_std = min_std
        self.zero_var_epsilon = zero_var_epsilon
        self._series: dict[tuple[str, str], RollingStats] = {}
        self.baseline_sample_count: int = 0
        self.evaluated_sample_count: int = 0

    def _get_stats(self, key: tuple[str, str]) -> RollingStats:
        stats = self._series.get(key)
        if stats is None:
            stats = RollingStats(
                alpha=self.alpha,
                window_size=self.window_size,
                min_std=self.min_std,
                zero_var_epsilon=self.zero_var_epsilon,
            )
            self._series[key] = stats
        return stats

    def update_sample(
        self,
        sample: TelemetrySampleV1 | Mapping[str, Any],
    ) -> list[RegressionAlertV1]:
        """Process one telemetry sample and return any newly triggered alerts."""
        subsystem, ts, observations = _extract_observations(sample)
        if subsystem is None or not observations:
            return []

        alerts: list[RegressionAlertV1] = []
        alert_ts = ts or datetime.now(timezone.utc).isoformat()

        for metric, value in observations:
            stats = self._get_stats((subsystem, metric))
            evaluated, mean, std, ewma, z_score = stats.evaluate_and_update(
                value,
                min_baseline_samples=self.min_baseline_samples,
            )
            if not evaluated:
                self.baseline_sample_count += 1
                continue

            self.evaluated_sample_count += 1
            if z_score >= self.z_threshold:
                severity = "CRITICAL" if z_score >= self.critical_z_threshold else "WARNING"
                reason = (
                    f"Subsystem {subsystem} {metric} spiked to {value:.4f} "
                    f"(baseline mean={mean:.4f}, std={std:.4f}, ewma={ewma:.4f}, z_score={z_score:.2f})."
                )
                alerts.append(
                    RegressionAlertV1(
                        subsystem=subsystem,
                        metric=metric,
                        current_value=round(value, 6),
                        baseline_mean=round(mean, 6),
                        baseline_std=round(std, 6),
                        ewma=round(ewma, 6),
                        z_score=round(z_score, 4),
                        severity=severity,
                        reason=reason,
                        timestamp_utc=alert_ts,
                    )
                )

        return alerts

    def update_tenant_quota(
        self,
        tenant_feed: Any,
    ) -> list[RegressionAlertV1]:
        """Ingest a duck-typed tenant quota feed and return any triggered alerts."""
        alerts: list[RegressionAlertV1] = []
        for sample in _expand_tenant_quota_feed(tenant_feed):
            alerts.extend(self.update_sample(sample))
        return alerts

    def detect(
        self,
        samples: Iterable[TelemetrySampleV1 | Mapping[str, Any]],
    ) -> FleetRegressionReportV1:
        """Evaluate an iterable of telemetry samples and return a structured report."""
        regressions: list[RegressionAlertV1] = []
        for sample in samples:
            regressions.extend(self.update_sample(sample))
        return FleetRegressionReportV1(
            regressions=regressions,
            baseline_sample_count=self.baseline_sample_count,
            evaluated_sample_count=self.evaluated_sample_count,
        )


def ingest_tenant_quota_telemetry(
    tenant_feed: Any,
    *,
    detector: FleetRegressionDetector | None = None,
) -> list[RegressionAlertV1]:
    """Ingest tenant quota telemetry into ``detector`` (or a fresh instance)."""
    active_detector = detector if detector is not None else FleetRegressionDetector()
    return active_detector.update_tenant_quota(tenant_feed)


def detect_fleet_regressions(
    samples: Iterable[TelemetrySampleV1 | Mapping[str, Any]],
    *,
    alpha: float = DEFAULT_EWMA_ALPHA,
    window_size: int = DEFAULT_WINDOW_SIZE,
    min_baseline_samples: int = DEFAULT_MIN_BASELINE_SAMPLES,
    z_threshold: float = DEFAULT_Z_THRESHOLD,
    critical_z_threshold: float = DEFAULT_CRITICAL_Z_THRESHOLD,
    min_std: float | None = None,
    zero_var_epsilon: float = DEFAULT_ZERO_VAR_EPSILON,
    tenant_quota_telemetry: Any | None = None,
) -> FleetRegressionReportV1:
    """Detect latency and error-rate regressions across a stream of fleet samples."""
    detector = FleetRegressionDetector(
        alpha=alpha,
        window_size=window_size,
        min_baseline_samples=min_baseline_samples,
        z_threshold=z_threshold,
        critical_z_threshold=critical_z_threshold,
        min_std=min_std,
        zero_var_epsilon=zero_var_epsilon,
    )
    report = detector.detect(samples)
    if tenant_quota_telemetry is not None:
        report.regressions.extend(detector.update_tenant_quota(tenant_quota_telemetry))
        report.baseline_sample_count = detector.baseline_sample_count
        report.evaluated_sample_count = detector.evaluated_sample_count
    return report
