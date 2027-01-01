"""Live Multi-Tenant Org Quota and Backpressure Telemetry Aggregator.

Pure Python 3.10+ stdlib telemetry cell that tracks per-tenant utilization,
rate-limit (HTTP 429 / Retry-After), latency, RAM, CPU, and error-rate signals
with strict SHA-384 tenant key isolation and live backpressure recommendations.

Honesty invariants:
- Raw tenant identifiers are never stored in aggregator state; every record is
  keyed strictly by ``hash_tenant_id(tenant_id)`` (SHA-384 hex digest).
- Non-finite (NaN/Inf), boolean, and negative numeric inputs are safely ignored
  without crashing. Ratios are clamped to ``[0.0, 1.0]``.
- Backpressure recommendations are derived strictly from live observed signals
  with zero static concurrency ceilings.
- Pure stdlib only (no third-party runtime dependencies).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "ANONYMOUS_TENANT_SENTINEL",
    "BackpressureRecommendationV1",
    "TenantQuotaSampleV1",
    "TenantQuotaTelemetryAggregator",
    "TenantUtilizationSummaryV1",
    "hash_tenant_id",
]

ANONYMOUS_TENANT_SENTINEL: str = "__anonymous__"
_LATENCY_PRESSURE_SCALE_MS: float = 1000.0
_RETRY_AFTER_PRESSURE_SCALE_SECONDS: float = 60.0


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_tenant_id(tenant_id: str | None) -> str:
    """Return the deterministic SHA-384 hex digest for ``tenant_id``.

    Empty, whitespace-only, or ``None`` values normalize deterministically to
    ``"__anonymous__"`` before hashing.
    """
    if tenant_id is None:
        normalized = ANONYMOUS_TENANT_SENTINEL
    else:
        stripped = str(tenant_id).strip()
        normalized = stripped if stripped else ANONYMOUS_TENANT_SENTINEL
    return hashlib.sha384(normalized.encode("utf-8")).hexdigest()


def _coerce_non_negative_float(raw: Any) -> float | None:
    """Return a finite non-negative float, or ``None`` for invalid inputs."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0.0:
        return None
    return value


def _coerce_ratio(raw: Any) -> float | None:
    """Return a finite ratio clamped to ``[0.0, 1.0]``, or ``None`` if invalid."""
    value = _coerce_non_negative_float(raw)
    if value is None:
        return None
    return min(1.0, max(0.0, value))


@dataclass(slots=True)
class TenantQuotaSampleV1:
    """Single live utilization and backpressure observation for one tenant."""

    tenant_id: str | None = None
    requests: float = 1.0
    compute_units: float = 0.0
    http_429_count: float = 0.0
    retry_after_seconds: float | None = None
    latency_ms: float | None = None
    ram_used_ratio: float | None = None
    cpu_used_ratio: float | None = None
    error_rate: float | None = None
    subsystem: str = "tenant_quota"
    timestamp_utc: str | None = None


@dataclass
class BackpressureRecommendationV1:
    """Live backpressure action computed strictly from observed tenant signals."""

    tenant_key: str
    action: str
    pressure_score: float
    backoff_seconds: float
    throttle_ratio: float
    reasons: tuple[str, ...] = ()
    timestamp_utc: str = field(default_factory=_now_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        """Serialize recommendation into a plain JSON-compatible dictionary."""
        return {
            "tenant_key": self.tenant_key,
            "action": self.action,
            "pressure_score": self.pressure_score,
            "backoff_seconds": self.backoff_seconds,
            "throttle_ratio": self.throttle_ratio,
            "reasons": list(self.reasons),
            "timestamp_utc": self.timestamp_utc,
        }

    def to_telemetry_samples(self) -> list[dict[str, Any]]:
        """Emit duck-typed telemetry sample dictionaries for detector ingestion."""
        subsystem = f"tenant_quota:{self.tenant_key[:12]}"
        return [
            {
                "subsystem": subsystem,
                "metric_name": "pressure_score",
                "value": self.pressure_score,
                "timestamp_utc": self.timestamp_utc,
            },
            {
                "subsystem": subsystem,
                "metric_name": "backoff_seconds",
                "value": self.backoff_seconds,
                "timestamp_utc": self.timestamp_utc,
            },
        ]


@dataclass
class TenantUtilizationSummaryV1:
    """Aggregated utilization and backpressure snapshot for one hashed tenant."""

    schema_version: str = "TenantUtilizationSummaryV1"
    tenant_key: str = ""
    sample_count: int = 0
    total_requests: float = 0.0
    total_compute_units: float = 0.0
    http_429_count: float = 0.0
    rate_limit_ratio: float = 0.0
    max_retry_after_seconds: float = 0.0
    avg_latency_ms: float | None = None
    max_latency_ms: float | None = None
    avg_ram_used_ratio: float | None = None
    ram_headroom_ratio: float | None = None
    avg_cpu_used_ratio: float | None = None
    cpu_headroom_ratio: float | None = None
    avg_error_rate: float | None = None
    pressure_score: float = 0.0
    recommendation: BackpressureRecommendationV1 | None = None
    last_timestamp_utc: str = field(default_factory=_now_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        """Serialize summary into a plain JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "tenant_key": self.tenant_key,
            "sample_count": self.sample_count,
            "total_requests": self.total_requests,
            "total_compute_units": self.total_compute_units,
            "http_429_count": self.http_429_count,
            "rate_limit_ratio": self.rate_limit_ratio,
            "max_retry_after_seconds": self.max_retry_after_seconds,
            "avg_latency_ms": self.avg_latency_ms,
            "max_latency_ms": self.max_latency_ms,
            "avg_ram_used_ratio": self.avg_ram_used_ratio,
            "ram_headroom_ratio": self.ram_headroom_ratio,
            "avg_cpu_used_ratio": self.avg_cpu_used_ratio,
            "cpu_headroom_ratio": self.cpu_headroom_ratio,
            "avg_error_rate": self.avg_error_rate,
            "pressure_score": self.pressure_score,
            "recommendation": self.recommendation.to_dict() if self.recommendation is not None else None,
            "last_timestamp_utc": self.last_timestamp_utc,
        }

    def to_telemetry_samples(self) -> list[dict[str, Any]]:
        """Emit duck-typed telemetry sample dictionaries for fleet regression detection."""
        subsystem = f"tenant_quota:{self.tenant_key[:12]}"
        samples: list[dict[str, Any]] = [
            {
                "subsystem": subsystem,
                "metric_name": "pressure_score",
                "value": self.pressure_score,
                "timestamp_utc": self.last_timestamp_utc,
            },
            {
                "subsystem": subsystem,
                "metric_name": "rate_limit_ratio",
                "value": self.rate_limit_ratio,
                "timestamp_utc": self.last_timestamp_utc,
            },
        ]
        if self.avg_latency_ms is not None:
            samples.append(
                {
                    "subsystem": subsystem,
                    "latency_ms": self.avg_latency_ms,
                    "error_rate": self.avg_error_rate,
                    "timestamp_utc": self.last_timestamp_utc,
                }
            )
        elif self.avg_error_rate is not None:
            samples.append(
                {
                    "subsystem": subsystem,
                    "error_rate": self.avg_error_rate,
                    "timestamp_utc": self.last_timestamp_utc,
                }
            )
        return samples


@dataclass(slots=True)
class _TenantBucket:
    """Mutable internal accumulator keyed strictly by hashed tenant key."""

    tenant_key: str
    sample_count: int = 0
    total_requests: float = 0.0
    total_compute_units: float = 0.0
    http_429_count: float = 0.0
    max_retry_after_seconds: float = 0.0
    latency_sum: float = 0.0
    latency_count: int = 0
    max_latency_ms: float | None = None
    ram_sum: float = 0.0
    ram_count: int = 0
    cpu_sum: float = 0.0
    cpu_count: int = 0
    error_sum: float = 0.0
    error_count: int = 0
    last_timestamp_utc: str = field(default_factory=_now_utc_iso)


def _compute_recommendation(
    *,
    tenant_key: str,
    rate_limit_ratio: float,
    max_retry_after_seconds: float,
    avg_latency_ms: float | None,
    avg_ram_used_ratio: float | None,
    avg_cpu_used_ratio: float | None,
    avg_error_rate: float | None,
    timestamp_utc: str,
) -> tuple[float, BackpressureRecommendationV1]:
    reasons: list[str] = []

    retry_pressure = (
        min(1.0, max_retry_after_seconds / _RETRY_AFTER_PRESSURE_SCALE_SECONDS)
        if max_retry_after_seconds > 0.0
        else 0.0
    )
    ram_pressure = avg_ram_used_ratio if avg_ram_used_ratio is not None else 0.0
    cpu_pressure = avg_cpu_used_ratio if avg_cpu_used_ratio is not None else 0.0
    error_pressure = avg_error_rate if avg_error_rate is not None else 0.0
    latency_pressure = (
        avg_latency_ms / (avg_latency_ms + _LATENCY_PRESSURE_SCALE_MS)
        if avg_latency_ms is not None and avg_latency_ms > 0.0
        else 0.0
    )

    if rate_limit_ratio > 0.0:
        reasons.append(f"rate_limit_ratio={rate_limit_ratio:.4f}")
    if max_retry_after_seconds > 0.0:
        reasons.append(f"retry_after_seconds={max_retry_after_seconds:.2f}")
    if ram_pressure >= 0.70:
        reasons.append(f"ram_used_ratio={ram_pressure:.4f}")
    if cpu_pressure >= 0.70:
        reasons.append(f"cpu_used_ratio={cpu_pressure:.4f}")
    if error_pressure >= 0.05:
        reasons.append(f"error_rate={error_pressure:.4f}")
    if avg_latency_ms is not None and avg_latency_ms >= 500.0:
        reasons.append(f"avg_latency_ms={avg_latency_ms:.2f}")

    blended = (
        0.35 * rate_limit_ratio
        + 0.20 * retry_pressure
        + 0.20 * max(ram_pressure, cpu_pressure)
        + 0.15 * error_pressure
        + 0.10 * latency_pressure
    )
    pressure_score = round(
        min(
            1.0,
            max(
                rate_limit_ratio,
                retry_pressure,
                ram_pressure,
                cpu_pressure,
                error_pressure,
                latency_pressure,
                blended,
            ),
        ),
        6,
    )

    if max_retry_after_seconds >= 30.0 or rate_limit_ratio >= 0.25 or pressure_score >= 0.75:
        action = "shed_and_backoff"
        throttle_ratio = round(min(1.0, max(0.75, pressure_score)), 4)
        backoff_seconds = round(max(max_retry_after_seconds, pressure_score * 10.0), 3)
    elif rate_limit_ratio >= 0.05 or max_retry_after_seconds > 0.0 or pressure_score >= 0.45:
        action = "throttle"
        throttle_ratio = round(min(0.75, max(0.25, pressure_score)), 4)
        backoff_seconds = round(max(max_retry_after_seconds, pressure_score * 2.0), 3)
    else:
        action = "proceed"
        throttle_ratio = 0.0
        backoff_seconds = 0.0

    rec = BackpressureRecommendationV1(
        tenant_key=tenant_key,
        action=action,
        pressure_score=pressure_score,
        backoff_seconds=backoff_seconds,
        throttle_ratio=throttle_ratio,
        reasons=tuple(reasons),
        timestamp_utc=timestamp_utc,
    )
    return pressure_score, rec


class TenantQuotaTelemetryAggregator:
    """Isolated multi-tenant quota and backpressure telemetry aggregator."""

    def __init__(self) -> None:
        self._buckets: dict[str, _TenantBucket] = {}

    def record(self, sample: TenantQuotaSampleV1 | Mapping[str, Any]) -> str:
        """Ingest one sample into its SHA-384 isolated tenant bucket and return the tenant key."""
        if isinstance(sample, Mapping):
            tenant_id = sample.get("tenant_id")
            requests_raw = sample.get("requests", 1.0)
            compute_units_raw = sample.get("compute_units", 0.0)
            http_429_raw = sample.get("http_429_count", 0.0)
            retry_after_raw = sample.get("retry_after_seconds")
            latency_raw = sample.get("latency_ms")
            ram_raw = sample.get("ram_used_ratio")
            cpu_raw = sample.get("cpu_used_ratio")
            error_raw = sample.get("error_rate")
            ts_raw = sample.get("timestamp_utc")
        else:
            tenant_id = sample.tenant_id
            requests_raw = sample.requests
            compute_units_raw = sample.compute_units
            http_429_raw = sample.http_429_count
            retry_after_raw = sample.retry_after_seconds
            latency_raw = sample.latency_ms
            ram_raw = sample.ram_used_ratio
            cpu_raw = sample.cpu_used_ratio
            error_raw = sample.error_rate
            ts_raw = sample.timestamp_utc

        tenant_key = hash_tenant_id(tenant_id)
        bucket = self._buckets.get(tenant_key)
        if bucket is None:
            bucket = _TenantBucket(tenant_key=tenant_key)
            self._buckets[tenant_key] = bucket

        bucket.sample_count += 1
        bucket.last_timestamp_utc = str(ts_raw) if ts_raw else _now_utc_iso()

        requests = _coerce_non_negative_float(requests_raw)
        if requests is not None:
            bucket.total_requests += requests

        compute_units = _coerce_non_negative_float(compute_units_raw)
        if compute_units is not None:
            bucket.total_compute_units += compute_units

        http_429 = _coerce_non_negative_float(http_429_raw)
        if http_429 is not None:
            bucket.http_429_count += http_429

        retry_after = _coerce_non_negative_float(retry_after_raw)
        if retry_after is not None and retry_after > bucket.max_retry_after_seconds:
            bucket.max_retry_after_seconds = retry_after

        latency = _coerce_non_negative_float(latency_raw)
        if latency is not None:
            bucket.latency_sum += latency
            bucket.latency_count += 1
            if bucket.max_latency_ms is None or latency > bucket.max_latency_ms:
                bucket.max_latency_ms = latency

        ram = _coerce_ratio(ram_raw)
        if ram is not None:
            bucket.ram_sum += ram
            bucket.ram_count += 1

        cpu = _coerce_ratio(cpu_raw)
        if cpu is not None:
            bucket.cpu_sum += cpu
            bucket.cpu_count += 1

        error = _coerce_ratio(error_raw)
        if error is not None:
            bucket.error_sum += error
            bucket.error_count += 1

        return tenant_key

    def record_many(
        self,
        samples: Iterable[TenantQuotaSampleV1 | Mapping[str, Any]],
    ) -> list[str]:
        """Ingest multiple samples and return their hashed tenant keys."""
        return [self.record(sample) for sample in samples]

    def _build_summary(self, bucket: _TenantBucket) -> TenantUtilizationSummaryV1:
        rate_limit_ratio = (
            min(1.0, bucket.http_429_count / bucket.total_requests)
            if bucket.total_requests > 0.0
            else (1.0 if bucket.http_429_count > 0.0 else 0.0)
        )
        avg_latency = (bucket.latency_sum / bucket.latency_count) if bucket.latency_count > 0 else None
        avg_ram = (bucket.ram_sum / bucket.ram_count) if bucket.ram_count > 0 else None
        ram_headroom = round(max(0.0, 1.0 - avg_ram), 6) if avg_ram is not None else None
        avg_cpu = (bucket.cpu_sum / bucket.cpu_count) if bucket.cpu_count > 0 else None
        cpu_headroom = round(max(0.0, 1.0 - avg_cpu), 6) if avg_cpu is not None else None
        avg_error = (bucket.error_sum / bucket.error_count) if bucket.error_count > 0 else None

        pressure_score, recommendation = _compute_recommendation(
            tenant_key=bucket.tenant_key,
            rate_limit_ratio=rate_limit_ratio,
            max_retry_after_seconds=bucket.max_retry_after_seconds,
            avg_latency_ms=avg_latency,
            avg_ram_used_ratio=avg_ram,
            avg_cpu_used_ratio=avg_cpu,
            avg_error_rate=avg_error,
            timestamp_utc=bucket.last_timestamp_utc,
        )

        return TenantUtilizationSummaryV1(
            tenant_key=bucket.tenant_key,
            sample_count=bucket.sample_count,
            total_requests=round(bucket.total_requests, 6),
            total_compute_units=round(bucket.total_compute_units, 6),
            http_429_count=round(bucket.http_429_count, 6),
            rate_limit_ratio=round(rate_limit_ratio, 6),
            max_retry_after_seconds=round(bucket.max_retry_after_seconds, 6),
            avg_latency_ms=round(avg_latency, 6) if avg_latency is not None else None,
            max_latency_ms=round(bucket.max_latency_ms, 6) if bucket.max_latency_ms is not None else None,
            avg_ram_used_ratio=round(avg_ram, 6) if avg_ram is not None else None,
            ram_headroom_ratio=ram_headroom,
            avg_cpu_used_ratio=round(avg_cpu, 6) if avg_cpu is not None else None,
            cpu_headroom_ratio=cpu_headroom,
            avg_error_rate=round(avg_error, 6) if avg_error is not None else None,
            pressure_score=pressure_score,
            recommendation=recommendation,
            last_timestamp_utc=bucket.last_timestamp_utc,
        )

    def tenant_summary_by_key(self, tenant_key: str) -> TenantUtilizationSummaryV1 | None:
        """Return the utilization summary for an already-hashed ``tenant_key``."""
        bucket = self._buckets.get(tenant_key)
        if bucket is None:
            return None
        return self._build_summary(bucket)

    def tenant_summary(self, tenant_id: str | None) -> TenantUtilizationSummaryV1 | None:
        """Return the utilization summary for ``tenant_id`` via SHA-384 lookup."""
        return self.tenant_summary_by_key(hash_tenant_id(tenant_id))

    def summaries(self) -> list[TenantUtilizationSummaryV1]:
        """Return deterministic utilization summaries sorted by hashed tenant key."""
        return [self._build_summary(self._buckets[key]) for key in sorted(self._buckets)]

    def recommendations(self) -> list[BackpressureRecommendationV1]:
        """Return backpressure recommendations sorted by hashed tenant key."""
        result: list[BackpressureRecommendationV1] = []
        for summary in self.summaries():
            if summary.recommendation is not None:
                result.append(summary.recommendation)
        return result

    def fleet_snapshot(self) -> dict[str, Any]:
        """Return a JSON-compatible fleet snapshot across all tracked tenants."""
        all_summaries = self.summaries()
        return {
            "schema_version": "TenantQuotaFleetSnapshotV1",
            "tenant_count": len(all_summaries),
            "total_requests": round(sum(s.total_requests for s in all_summaries), 6),
            "total_http_429_count": round(sum(s.http_429_count for s in all_summaries), 6),
            "max_pressure_score": max((s.pressure_score for s in all_summaries), default=0.0),
            "tenants": [s.to_dict() for s in all_summaries],
            "timestamp_utc": _now_utc_iso(),
        }

    def to_telemetry_samples(self) -> list[dict[str, Any]]:
        """Emit duck-typed telemetry sample dictionaries for fleet regression detection."""
        samples: list[dict[str, Any]] = []
        for summary in self.summaries():
            samples.extend(summary.to_telemetry_samples())
        return samples

    def to_anomaly_feed(self) -> list[dict[str, Any]]:
        """Alias for ``to_telemetry_samples()`` for anomaly detector pipelines."""
        return self.to_telemetry_samples()

    def reset(self, tenant_id: str | None = None) -> None:
        """Clear all tenant state, or clear only the bucket matching ``tenant_id``."""
        if tenant_id is None:
            self._buckets.clear()
            return
        self._buckets.pop(hash_tenant_id(tenant_id), None)
