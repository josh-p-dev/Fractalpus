"""Dynamic RAM/CPU/latency/HTTP-429/Retry-After adaptive backpressure governor.

Pure Python stdlib module that scales unbounded `#unlimited` fan-out strictly
from live OS and API headroom. Zero static worker caps are defined or enforced:
under healthy telemetry, all requested concurrency supported by live RAM
headroom is admitted; under pressure, proportional backoff and concurrency
scaling recommendations are emitted.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any


def _safe_non_negative_float(value: Any, *, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


def _safe_unit_ratio(value: Any, *, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return 1.0
    if num < 0.0:
        return 0.0
    if num > 1.0:
        return 1.0
    return num


def _safe_non_negative_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return num if num >= 0 else default


def _safe_positive_int(value: Any, *, default: int = 1) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return num if num >= 1 else default


def parse_retry_after(
    value: Any,
    *,
    now_epoch: float | None = None,
) -> float:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date) to seconds."""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        return max(0.0, num) if math.isfinite(num) else 0.0

    text = str(value).strip()
    if not text:
        return 0.0

    try:
        num = float(text)
    except ValueError:
        num = float("nan")
    if math.isfinite(num):
        return max(0.0, num)

    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return 0.0
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now_ts = time.time() if now_epoch is None else _safe_non_negative_float(now_epoch, default=time.time())
    return max(0.0, dt.timestamp() - now_ts)


@dataclass(slots=True)
class PressureTelemetry:
    """Snapshot of live OS and API pressure telemetry."""

    total_ram_mb: float = 0.0
    avail_ram_mb: float = 0.0
    cpu_busy_ratio: float = 0.0
    estimated_ram_per_worker_mb: float = 0.0
    latency_ms: float = 0.0
    recent_429_count: int = 0
    retry_after_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        total_ram = _safe_non_negative_float(self.total_ram_mb)
        avail_ram = _safe_non_negative_float(self.avail_ram_mb)
        if total_ram > 0.0:
            avail_ram = min(total_ram, avail_ram)
        free_ram_ratio = (avail_ram / total_ram) if total_ram > 0.0 else 1.0
        return {
            "total_ram_mb": total_ram,
            "avail_ram_mb": avail_ram,
            "free_ram_ratio": free_ram_ratio,
            "cpu_busy_ratio": _safe_unit_ratio(self.cpu_busy_ratio),
            "estimated_ram_per_worker_mb": _safe_non_negative_float(
                self.estimated_ram_per_worker_mb
            ),
            "latency_ms": _safe_non_negative_float(self.latency_ms),
            "recent_429_count": _safe_non_negative_int(self.recent_429_count),
            "retry_after_seconds": _safe_non_negative_float(self.retry_after_seconds),
        }


@dataclass(slots=True)
class GovernorDecision:
    """Admission, concurrency, and backoff decision from AdaptivePressureGovernor."""

    admitted: bool
    recommended_concurrency: int
    backoff_seconds: float
    retry_after_seconds: float
    pressure_score: float
    dominant_signal: str
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": bool(self.admitted),
            "recommended_concurrency": _safe_non_negative_int(
                self.recommended_concurrency
            ),
            "backoff_seconds": _safe_non_negative_float(self.backoff_seconds),
            "retry_after_seconds": _safe_non_negative_float(self.retry_after_seconds),
            "pressure_score": _safe_unit_ratio(self.pressure_score),
            "dominant_signal": str(self.dominant_signal),
            "reasons": [str(r) for r in self.reasons],
        }


class AdaptivePressureGovernor:
    """Stateful adaptive backpressure governor with zero static worker caps."""

    def __init__(
        self,
        *,
        min_free_ram_ratio: float = 0.10,
        high_cpu_busy_ratio: float = 0.85,
        latency_target_ms: float = 1000.0,
        latency_ema_alpha: float = 0.30,
        rate_limit_window_seconds: float = 60.0,
        base_backoff_seconds: float = 0.25,
    ) -> None:
        self.min_free_ram_ratio = _safe_unit_ratio(min_free_ram_ratio, default=0.10)
        self.high_cpu_busy_ratio = _safe_unit_ratio(high_cpu_busy_ratio, default=0.85)
        self.latency_target_ms = _safe_non_negative_float(
            latency_target_ms, default=1000.0
        )
        self.latency_ema_alpha = _safe_unit_ratio(latency_ema_alpha, default=0.30)
        self.rate_limit_window_seconds = _safe_non_negative_float(
            rate_limit_window_seconds, default=60.0
        )
        self.base_backoff_seconds = _safe_non_negative_float(
            base_backoff_seconds, default=0.25
        )
        self._latency_ema_ms: float = 0.0
        self._http_429_timestamps: deque[float] = deque()
        self._retry_after_until_epoch: float = 0.0

    @property
    def latency_ema_ms(self) -> float:
        return self._latency_ema_ms

    def _prune_429_window(self, now_ts: float) -> None:
        cutoff = now_ts - self.rate_limit_window_seconds
        while self._http_429_timestamps and self._http_429_timestamps[0] < cutoff:
            self._http_429_timestamps.popleft()

    def record_latency_ms(self, latency_ms: float) -> float:
        """Update and return the latency exponential moving average (ms)."""
        sample = _safe_non_negative_float(latency_ms, default=0.0)
        if sample <= 0.0:
            return self._latency_ema_ms
        if self._latency_ema_ms <= 0.0:
            self._latency_ema_ms = sample
        else:
            alpha = self.latency_ema_alpha
            self._latency_ema_ms = (alpha * sample) + ((1.0 - alpha) * self._latency_ema_ms)
        return self._latency_ema_ms

    def record_http_429(
        self,
        retry_after: Any = None,
        *,
        now_epoch: float | None = None,
    ) -> float:
        """Record an HTTP 429 response and optional Retry-After header value."""
        now_ts = (
            time.time()
            if now_epoch is None
            else _safe_non_negative_float(now_epoch, default=time.time())
        )
        self._prune_429_window(now_ts)
        self._http_429_timestamps.append(now_ts)
        parsed = parse_retry_after(retry_after, now_epoch=now_ts)
        if parsed > 0.0:
            self._retry_after_until_epoch = max(
                self._retry_after_until_epoch,
                now_ts + parsed,
            )
        return parsed

    def evaluate(
        self,
        telemetry: PressureTelemetry,
        *,
        requested_concurrency: int = 1,
        now_epoch: float | None = None,
    ) -> GovernorDecision:
        """Evaluate live pressure telemetry and emit an adaptive decision."""
        now_ts = (
            time.time()
            if now_epoch is None
            else _safe_non_negative_float(now_epoch, default=time.time())
        )
        requested = _safe_positive_int(requested_concurrency, default=1)
        self._prune_429_window(now_ts)

        total_ram = _safe_non_negative_float(telemetry.total_ram_mb)
        raw_avail = telemetry.avail_ram_mb
        if isinstance(raw_avail, bool):
            avail_ram = 0.0
        else:
            try:
                avail_num = float(raw_avail)
                avail_ram = avail_num if math.isfinite(avail_num) and avail_num >= 0.0 else 0.0
            except (TypeError, ValueError):
                avail_ram = 0.0
        if total_ram > 0.0:
            avail_ram = min(total_ram, avail_ram)

        free_ram_ratio = (avail_ram / total_ram) if total_ram > 0.0 else 1.0
        cpu_busy = _safe_unit_ratio(telemetry.cpu_busy_ratio, default=0.0)
        est_ram_per_worker = _safe_non_negative_float(telemetry.estimated_ram_per_worker_mb)

        if telemetry.latency_ms and _safe_non_negative_float(telemetry.latency_ms) > 0.0:
            self.record_latency_ms(telemetry.latency_ms)
        effective_latency_ms = self._latency_ema_ms

        recent_429 = max(
            len(self._http_429_timestamps),
            _safe_non_negative_int(telemetry.recent_429_count),
        )
        tracked_retry_after = max(0.0, self._retry_after_until_epoch - now_ts)
        telemetry_retry_after = parse_retry_after(
            telemetry.retry_after_seconds,
            now_epoch=now_ts,
        )
        retry_after_seconds = max(tracked_retry_after, telemetry_retry_after)

        # Component pressure scores in [0.0, 1.0].
        ram_pressure = 0.0
        if total_ram > 0.0 and free_ram_ratio < self.min_free_ram_ratio:
            denom = self.min_free_ram_ratio if self.min_free_ram_ratio > 0.0 else 1.0
            ram_pressure = min(1.0, (self.min_free_ram_ratio - free_ram_ratio) / denom)
        elif total_ram > 0.0 and free_ram_ratio < (self.min_free_ram_ratio * 2.0):
            band = self.min_free_ram_ratio if self.min_free_ram_ratio > 0.0 else 0.1
            ram_pressure = 0.25 * ((self.min_free_ram_ratio * 2.0 - free_ram_ratio) / band)

        cpu_pressure = 0.0
        if cpu_busy > self.high_cpu_busy_ratio:
            denom = max(1e-6, 1.0 - self.high_cpu_busy_ratio)
            cpu_pressure = min(1.0, (cpu_busy - self.high_cpu_busy_ratio) / denom)

        latency_pressure = 0.0
        if self.latency_target_ms > 0.0 and effective_latency_ms > self.latency_target_ms:
            ratio = (effective_latency_ms - self.latency_target_ms) / self.latency_target_ms
            latency_pressure = min(1.0, ratio / (1.0 + ratio))

        rate_limit_pressure = 0.0
        if retry_after_seconds > 0.0:
            rate_limit_pressure = 1.0
        elif recent_429 > 0:
            rate_limit_pressure = min(1.0, recent_429 / (recent_429 + 2.0))

        signals = {
            "ram": ram_pressure,
            "cpu": cpu_pressure,
            "latency": latency_pressure,
            "rate_limit": rate_limit_pressure,
        }
        dominant_signal = "none"
        pressure_score = 0.0
        for name, score in signals.items():
            if score > pressure_score:
                pressure_score = score
                dominant_signal = name

        reasons: list[str] = []
        if retry_after_seconds > 0.0:
            reasons.append(f"retry_after_active:{retry_after_seconds:.2f}s")
        if recent_429 > 0:
            reasons.append(f"http_429_burst:{recent_429}")
        if total_ram > 0.0 and free_ram_ratio < self.min_free_ram_ratio:
            reasons.append(
                f"low_free_ram_ratio:{free_ram_ratio:.3f}<{self.min_free_ram_ratio:.3f}"
            )
        if cpu_busy > self.high_cpu_busy_ratio:
            reasons.append(
                f"high_cpu_busy:{cpu_busy:.3f}>{self.high_cpu_busy_ratio:.3f}"
            )
        if self.latency_target_ms > 0.0 and effective_latency_ms > self.latency_target_ms:
            reasons.append(
                f"elevated_latency_ema_ms:{effective_latency_ms:.1f}>{self.latency_target_ms:.1f}"
            )

        # Headroom-based concurrency scaling (zero static worker cap).
        headroom_concurrency = requested
        if total_ram > 0.0 and est_ram_per_worker > 0.0:
            reserve_mb = total_ram * self.min_free_ram_ratio
            usable_ram_mb = max(0.0, avail_ram - reserve_mb)
            ram_supported = int(usable_ram_mb // est_ram_per_worker)
            headroom_concurrency = min(requested, ram_supported)
            if ram_supported < requested:
                reasons.append(
                    f"ram_headroom_scaled:{ram_supported}/{requested}"
                )

        if retry_after_seconds > 0.0:
            recommended_concurrency = 0
            backoff_seconds = retry_after_seconds
            admitted = False
        elif pressure_score <= 0.0:
            recommended_concurrency = headroom_concurrency
            backoff_seconds = 0.0
            admitted = recommended_concurrency >= 1
        else:
            scale = max(0.0, 1.0 - (0.85 * pressure_score))
            scaled = math.floor(headroom_concurrency * scale)
            if headroom_concurrency >= 1 and scaled == 0 and ram_pressure < 1.0:
                scaled = 1
            recommended_concurrency = scaled
            backoff_seconds = self.base_backoff_seconds * (pressure_score * (1.0 + recent_429))
            admitted = recommended_concurrency >= 1 and ram_pressure < 1.0

        return GovernorDecision(
            admitted=admitted,
            recommended_concurrency=recommended_concurrency,
            backoff_seconds=backoff_seconds,
            retry_after_seconds=retry_after_seconds,
            pressure_score=pressure_score,
            dominant_signal=dominant_signal,
            reasons=reasons,
        )


__all__ = [
    "AdaptivePressureGovernor",
    "GovernorDecision",
    "PressureTelemetry",
    "parse_retry_after",
]
