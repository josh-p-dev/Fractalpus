"""Adaptive Backpressure Telemetry governed purely by observed runtime signals.

Pure Python 3.10+ stdlib + package-qualified ``fractalpus.*`` imports only.
Zero invented concurrency caps: concurrency multipliers and backoff intervals
are derived solely from observed RAM, CPU, latency, HTTP 429, and Retry-After
backpressure signals.
"""
from __future__ import annotations

import json
import math
import re
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

# Hard Privacy Rail compiled patterns
_RE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_RE_API_KEYS = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|or-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{16,}"
    r"|gho_[A-Za-z0-9]{16,}|xoxb-[A-Za-z0-9\-]{12,}|AIza[A-Za-z0-9_\-]{20,})\b"
)
_RE_KV_SECRET = re.compile(
    r"(?i)\b(api_key|api-key|apikey|token|access_token|auth_token|secret|password|passwd|cookie)"
    r"(\s*[:=]\s*)(['\"]?)([^\s'\",;}]+)\3"
)
_RE_DATA_URI = re.compile(
    r"(?i)data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+"
)
_RE_WIN_HOME = re.compile(r"(?i)[A-Z]:\\Users\\[^\\/:*?\"<>|\r\n]+(?:\\[^\s'\",;)]*)?")
_RE_MAC_HOME = re.compile(r"/Users/[^/\s'\",;)]+(?:/[^\s'\",;)]*)?")
_RE_LINUX_HOME = re.compile(r"/home/[^/\s'\",;)]+(?:/[^\s'\",;)]*)?")

_PRESSURE_ORDER = {
    "nominal": 0,
    "elevated": 1,
    "degraded": 2,
    "critical": 3,
}


def redact_text(text: str) -> str:
    """Apply the Hard Privacy Rail to strip secrets, tokens, data URIs, and local home paths."""
    if not text:
        return text
    out = _RE_DATA_URI.sub("[REDACTED_DATA_URI]", text)
    out = _RE_BEARER.sub("Bearer [REDACTED_TOKEN]", out)
    out = _RE_JWT.sub("[REDACTED_JWT]", out)
    out = _RE_API_KEYS.sub("[REDACTED_KEY]", out)
    out = _RE_KV_SECRET.sub(r"\1\2\3[REDACTED]\3", out)
    out = _RE_WIN_HOME.sub("[REDACTED_PATH]", out)
    out = _RE_MAC_HOME.sub("[REDACTED_PATH]", out)
    out = _RE_LINUX_HOME.sub("[REDACTED_PATH]", out)
    return out


_SENSITIVE_KEY_NAMES = frozenset({
    "api_key",
    "api-key",
    "apikey",
    "token",
    "access_token",
    "auth_token",
    "secret",
    "password",
    "passwd",
    "cookie",
})


def sanitize_payload(obj: Any) -> Any:
    """Recursively redact strings, dict keys, and values in nested payloads."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = redact_text(str(k))
            if key_str.strip().lower() in _SENSITIVE_KEY_NAMES and v is not None:
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = sanitize_payload(v)
        return sanitized
    if isinstance(obj, list):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, Path):
        return redact_text(obj.name)
    return obj


def _sanitize_non_negative_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _sanitize_utilization(value: Any) -> float | None:
    """Normalize observed utilization ratio (0..1) or percentage (0..100) into [0.0, 1.0]."""
    parsed = _sanitize_non_negative_float(value)
    if parsed is None:
        return None
    if parsed > 1.0:
        if parsed <= 100.0:
            return parsed / 100.0
        return 1.0
    return parsed


def _sanitize_non_negative_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(parsed) or parsed < 0.0 or not parsed.is_integer():
        return 0
    return int(parsed)


def _sanitize_timestamp(value: Any) -> float:
    parsed = _sanitize_non_negative_float(value)
    if parsed is not None:
        if parsed > 1e12:
            parsed /= 1000.0
        return parsed
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0.0
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0.0, dt.timestamp())
        except ValueError:
            return 0.0
    return 0.0


def parse_retry_after(value: Any, *, now_ts: float | None = None) -> float | None:
    """Parse HTTP Retry-After header or numeric seconds, ignoring invalid/negative values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < 0.0:
            return None
        return parsed
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            parsed = float(raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            if not math.isfinite(parsed) or parsed < 0.0:
                return None
            return parsed
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now_ts if now_ts is not None else datetime.now(tz=timezone.utc).timestamp()
        delta = dt.timestamp() - ref
        if not math.isfinite(delta):
            return None
        return max(0.0, delta)
    return None


@dataclass
class BackpressureSample:
    """Single observed backpressure telemetry sample."""

    ram_utilization: float | None = None
    ram_available_mb: float | None = None
    cpu_utilization: float | None = None
    cpu_load: float | None = None
    latency_ms: float | None = None
    http_429_count: int = 0
    retry_after_seconds: float | None = None
    timestamp: float = 0.0
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.ram_utilization = _sanitize_utilization(self.ram_utilization)
        self.ram_available_mb = _sanitize_non_negative_float(self.ram_available_mb)
        self.cpu_utilization = _sanitize_utilization(self.cpu_utilization)
        self.cpu_load = _sanitize_non_negative_float(self.cpu_load)
        self.latency_ms = _sanitize_non_negative_float(self.latency_ms)
        self.http_429_count = _sanitize_non_negative_int(self.http_429_count)
        self.retry_after_seconds = parse_retry_after(self.retry_after_seconds)
        self.timestamp = _sanitize_timestamp(self.timestamp)
        self.source = redact_text(str(self.source or ""))
        if isinstance(self.metadata, Mapping):
            self.metadata = sanitize_payload(dict(self.metadata))
        else:
            self.metadata = {}

    def to_dict(self) -> dict[str, Any]:
        return sanitize_payload(asdict(self))


@dataclass
class BackpressureDecision:
    """Adaptive concurrency and backoff decision derived from observed pressure."""

    pressure_level: str
    concurrency_multiplier: float
    backoff_seconds: float
    recovery_state: str
    consecutive_nominal: int
    signals: list[str]
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return sanitize_payload(asdict(self))


@dataclass
class BackpressureSummary:
    """Windowed telemetry summary paired with the current BackpressureDecision."""

    sample_count: int
    window_size: int | None
    decision: BackpressureDecision
    avg_ram_utilization: float | None = None
    max_ram_utilization: float | None = None
    min_ram_available_mb: float | None = None
    avg_cpu_utilization: float | None = None
    max_cpu_utilization: float | None = None
    avg_cpu_load: float | None = None
    avg_latency_ms: float | None = None
    max_latency_ms: float | None = None
    p95_latency_ms: float | None = None
    total_http_429_count: int = 0
    http_429_rate: float = 0.0
    max_retry_after_seconds: float | None = None
    sources: list[str] = field(default_factory=list)
    latest_timestamp: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return sanitize_payload(asdict(self))


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def _bump_level(current: str, candidate: str) -> str:
    if _PRESSURE_ORDER.get(candidate, 0) > _PRESSURE_ORDER.get(current, 0):
        return candidate
    return current


class BackpressureTracker:
    """Tracks rolling observed backpressure samples and computes adaptive scaling decisions."""

    def __init__(
        self,
        *,
        window_size: int | None = None,
        baseline_latency_ms: float = 1000.0,
        recovery_threshold: int = 3,
    ) -> None:
        if window_size is not None and (
            isinstance(window_size, bool)
            or not isinstance(window_size, int)
            or window_size <= 0
        ):
            raise ValueError(f"window_size must be a positive int or None, got {window_size!r}")
        safe_baseline = _sanitize_non_negative_float(baseline_latency_ms)
        if safe_baseline is None or safe_baseline <= 0.0:
            raise ValueError(f"baseline_latency_ms must be > 0, got {baseline_latency_ms!r}")
        if isinstance(recovery_threshold, bool) or not isinstance(recovery_threshold, int) or recovery_threshold <= 0:
            raise ValueError(f"recovery_threshold must be a positive int, got {recovery_threshold!r}")

        self.window_size = window_size
        self.baseline_latency_ms = safe_baseline
        self.recovery_threshold = recovery_threshold
        self._samples: deque[BackpressureSample] = deque(maxlen=window_size)
        self._consecutive_nominal: int = 0
        self._saw_pressure: bool = False

    @property
    def samples(self) -> list[BackpressureSample]:
        return list(self._samples)

    def record(self, sample: BackpressureSample) -> BackpressureSample:
        """Record a BackpressureSample and update recovery tracking."""
        if not isinstance(sample, BackpressureSample):
            raise TypeError(f"Expected BackpressureSample, got {type(sample).__name__}")
        self._samples.append(sample)
        level, _, _, _ = self._score_sample(sample)
        if level == "nominal":
            self._consecutive_nominal += 1
        else:
            self._saw_pressure = True
            self._consecutive_nominal = 0
        return sample

    def record_from_mapping(self, mapping: Mapping[str, Any]) -> BackpressureSample:
        """Construct and record a BackpressureSample from a raw mapping."""
        if not isinstance(mapping, Mapping):
            raise TypeError(f"Expected mapping, got {type(mapping).__name__}")

        ram_util = mapping.get("ram_utilization")
        if ram_util is None:
            ram_util = mapping.get("ram_pct")
        cpu_util = mapping.get("cpu_utilization")
        if cpu_util is None:
            cpu_util = mapping.get("cpu_pct")
        latency = mapping.get("latency_ms")
        if latency is None:
            latency = mapping.get("duration_ms")

        http_429_count = _sanitize_non_negative_int(mapping.get("http_429_count", 0))
        status_code = mapping.get("status_code")
        if http_429_count == 0 and not isinstance(status_code, bool) and status_code == 429:
            http_429_count = 1

        retry_raw = mapping.get("retry_after_seconds")
        if retry_raw is None:
            retry_raw = mapping.get("retry_after")
        if retry_raw is None:
            retry_raw = mapping.get("Retry-After")
        if retry_raw is None:
            headers = mapping.get("headers")
            if isinstance(headers, Mapping):
                for key, val in headers.items():
                    if str(key).lower() == "retry-after":
                        retry_raw = val
                        break

        ts = mapping.get("timestamp")
        if ts is None:
            ts = mapping.get("ts")

        metadata = mapping.get("metadata")
        sample = BackpressureSample(
            ram_utilization=ram_util,
            ram_available_mb=mapping.get("ram_available_mb"),
            cpu_utilization=cpu_util,
            cpu_load=mapping.get("cpu_load"),
            latency_ms=latency,
            http_429_count=http_429_count,
            retry_after_seconds=retry_raw,
            timestamp=ts if ts is not None else 0.0,
            source=str(mapping.get("source") or ""),
            metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
        )
        return self.record(sample)

    def _score_sample(self, sample: BackpressureSample) -> tuple[str, float, float, list[str]]:
        """Score a single sample into (pressure_level, multiplier, backoff_s, signals)."""
        level = "nominal"
        multiplier = 1.0
        backoff = 0.0
        signals: list[str] = []

        if sample.ram_utilization is not None:
            if sample.ram_utilization >= 0.92:
                level = _bump_level(level, "critical")
                multiplier = min(multiplier, max(0.10, 1.0 - sample.ram_utilization + 0.05))
                backoff = max(backoff, 5.0)
                signals.append(f"ram_critical:{sample.ram_utilization:.2f}")
            elif sample.ram_utilization >= 0.85:
                level = _bump_level(level, "degraded")
                multiplier = min(multiplier, max(0.30, 1.0 - (sample.ram_utilization - 0.50)))
                backoff = max(backoff, 2.0)
                signals.append(f"ram_degraded:{sample.ram_utilization:.2f}")
            elif sample.ram_utilization >= 0.75:
                level = _bump_level(level, "elevated")
                multiplier = min(multiplier, max(0.60, 1.0 - (sample.ram_utilization - 0.65)))
                backoff = max(backoff, 0.5)
                signals.append(f"ram_elevated:{sample.ram_utilization:.2f}")

        if sample.ram_available_mb is not None:
            if sample.ram_available_mb < 512.0:
                level = _bump_level(level, "critical")
                multiplier = min(multiplier, 0.15)
                backoff = max(backoff, 5.0)
                signals.append(f"ram_avail_critical:{sample.ram_available_mb:.0f}MB")
            elif sample.ram_available_mb < 1024.0:
                level = _bump_level(level, "degraded")
                multiplier = min(multiplier, 0.45)
                backoff = max(backoff, 2.0)
                signals.append(f"ram_avail_degraded:{sample.ram_available_mb:.0f}MB")

        if sample.cpu_utilization is not None:
            if sample.cpu_utilization >= 0.95:
                level = _bump_level(level, "critical")
                multiplier = min(multiplier, 0.15)
                backoff = max(backoff, 4.0)
                signals.append(f"cpu_critical:{sample.cpu_utilization:.2f}")
            elif sample.cpu_utilization >= 0.85:
                level = _bump_level(level, "degraded")
                multiplier = min(multiplier, max(0.35, 1.0 - (sample.cpu_utilization - 0.45)))
                backoff = max(backoff, 1.5)
                signals.append(f"cpu_degraded:{sample.cpu_utilization:.2f}")
            elif sample.cpu_utilization >= 0.75:
                level = _bump_level(level, "elevated")
                multiplier = min(multiplier, 0.75)
                backoff = max(backoff, 0.5)
                signals.append(f"cpu_elevated:{sample.cpu_utilization:.2f}")

        if sample.latency_ms is not None and self.baseline_latency_ms > 0.0:
            ratio = sample.latency_ms / self.baseline_latency_ms
            if ratio >= 5.0:
                level = _bump_level(level, "critical")
                multiplier = min(multiplier, 0.20)
                backoff = max(backoff, 4.0)
                signals.append(f"latency_critical:{ratio:.1f}x")
            elif ratio >= 3.0:
                level = _bump_level(level, "degraded")
                multiplier = min(multiplier, 0.50)
                backoff = max(backoff, 1.5)
                signals.append(f"latency_degraded:{ratio:.1f}x")
            elif ratio >= 2.0:
                level = _bump_level(level, "elevated")
                multiplier = min(multiplier, 0.75)
                backoff = max(backoff, 0.5)
                signals.append(f"latency_elevated:{ratio:.1f}x")

        if sample.http_429_count > 0:
            if sample.http_429_count >= 5:
                level = _bump_level(level, "critical")
                multiplier = min(multiplier, 0.10)
                backoff = max(backoff, min(60.0, 2.0 * sample.http_429_count))
                signals.append(f"http_429_critical:{sample.http_429_count}")
            elif sample.http_429_count >= 2:
                level = _bump_level(level, "degraded")
                multiplier = min(multiplier, 0.40)
                backoff = max(backoff, min(30.0, 2.0 * sample.http_429_count))
                signals.append(f"http_429_degraded:{sample.http_429_count}")
            else:
                level = _bump_level(level, "elevated")
                multiplier = min(multiplier, 0.65)
                backoff = max(backoff, 2.0)
                signals.append(f"http_429_elevated:{sample.http_429_count}")

        if sample.retry_after_seconds is not None and sample.retry_after_seconds > 0.0:
            level = _bump_level(level, "degraded" if sample.retry_after_seconds >= 5.0 else "elevated")
            if sample.retry_after_seconds >= 30.0:
                level = _bump_level(level, "critical")
                multiplier = min(multiplier, 0.15)
            elif sample.retry_after_seconds >= 5.0:
                multiplier = min(multiplier, 0.40)
            else:
                multiplier = min(multiplier, 0.70)
            backoff = max(backoff, sample.retry_after_seconds)
            signals.append(f"retry_after:{sample.retry_after_seconds:.2f}s")

        multiplier = min(1.0, max(0.05, round(multiplier, 4)))
        backoff = max(0.0, round(backoff, 4))
        return level, multiplier, backoff, signals

    def evaluate(self) -> BackpressureDecision:
        """Evaluate current backpressure decision across the rolling window."""
        if not self._samples:
            return BackpressureDecision(
                pressure_level="nominal",
                concurrency_multiplier=1.0,
                backoff_seconds=0.0,
                recovery_state="steady_nominal",
                consecutive_nominal=0,
                signals=[],
                sample_count=0,
            )

        latest = self._samples[-1]
        latest_level, latest_mult, latest_backoff, latest_signals = self._score_sample(latest)

        if latest_level == "nominal":
            if self._saw_pressure:
                if self._consecutive_nominal >= self.recovery_threshold:
                    recovery_state = "recovered"
                    level = "nominal"
                    mult = 1.0
                    backoff = 0.0
                    signals: list[str] = ["recovered_to_nominal"]
                else:
                    recovery_state = "recovering"
                    level = "nominal"
                    # Ramp concurrency smoothly back toward 1.0 during recovery
                    progress = self._consecutive_nominal / self.recovery_threshold
                    mult = round(min(1.0, max(0.5, 0.5 + 0.5 * progress)), 4)
                    backoff = 0.0
                    signals = [f"recovering:{self._consecutive_nominal}/{self.recovery_threshold}"]
            else:
                recovery_state = "steady_nominal"
                level = "nominal"
                mult = 1.0
                backoff = 0.0
                signals = []
        else:
            recovery_state = "pressured"
            level = latest_level
            mult = latest_mult
            backoff = latest_backoff
            signals = latest_signals

        return BackpressureDecision(
            pressure_level=level,
            concurrency_multiplier=mult,
            backoff_seconds=backoff,
            recovery_state=recovery_state,
            consecutive_nominal=self._consecutive_nominal,
            signals=signals,
            sample_count=len(self._samples),
        )

    def summary(self) -> BackpressureSummary:
        """Compute rolling summary statistics and the current BackpressureDecision."""
        decision = self.evaluate()
        if not self._samples:
            return BackpressureSummary(
                sample_count=0,
                window_size=self.window_size,
                decision=decision,
            )

        ram_utils = [s.ram_utilization for s in self._samples if s.ram_utilization is not None]
        ram_avails = [s.ram_available_mb for s in self._samples if s.ram_available_mb is not None]
        cpu_utils = [s.cpu_utilization for s in self._samples if s.cpu_utilization is not None]
        cpu_loads = [s.cpu_load for s in self._samples if s.cpu_load is not None]
        latencies = [s.latency_ms for s in self._samples if s.latency_ms is not None]
        retry_afters = [
            s.retry_after_seconds for s in self._samples if s.retry_after_seconds is not None
        ]
        total_429 = sum(s.http_429_count for s in self._samples)
        sources = sorted({s.source for s in self._samples if s.source})
        timestamps = [s.timestamp for s in self._samples if s.timestamp > 0.0]

        return BackpressureSummary(
            sample_count=len(self._samples),
            window_size=self.window_size,
            decision=decision,
            avg_ram_utilization=(sum(ram_utils) / len(ram_utils)) if ram_utils else None,
            max_ram_utilization=max(ram_utils) if ram_utils else None,
            min_ram_available_mb=min(ram_avails) if ram_avails else None,
            avg_cpu_utilization=(sum(cpu_utils) / len(cpu_utils)) if cpu_utils else None,
            max_cpu_utilization=max(cpu_utils) if cpu_utils else None,
            avg_cpu_load=(sum(cpu_loads) / len(cpu_loads)) if cpu_loads else None,
            avg_latency_ms=(sum(latencies) / len(latencies)) if latencies else None,
            max_latency_ms=max(latencies) if latencies else None,
            p95_latency_ms=_percentile(latencies, 95.0),
            total_http_429_count=total_429,
            http_429_rate=total_429 / len(self._samples),
            max_retry_after_seconds=max(retry_afters) if retry_afters else None,
            sources=sources,
            latest_timestamp=max(timestamps) if timestamps else 0.0,
        )

    def to_dict(self) -> dict[str, Any]:
        return sanitize_payload({
            "window_size": self.window_size,
            "baseline_latency_ms": self.baseline_latency_ms,
            "recovery_threshold": self.recovery_threshold,
            "consecutive_nominal": self._consecutive_nominal,
            "saw_pressure": self._saw_pressure,
            "samples": [s.to_dict() for s in self._samples],
            "summary": self.summary().to_dict(),
        })

    def save_json(self, path: str | Path) -> None:
        """Atomically persist tracker state and summary to JSON."""
        atomic_write_json(path, self.to_dict())

    @classmethod
    def load_json(cls, path: str | Path) -> BackpressureTracker:
        """Load a BackpressureTracker from a JSON file created by save_json()."""
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise TypeError(f"Expected JSON object in {path}")
        tracker = cls(
            window_size=raw.get("window_size"),
            baseline_latency_ms=raw.get("baseline_latency_ms", 1000.0),
            recovery_threshold=raw.get("recovery_threshold", 3),
        )
        samples = raw.get("samples", [])
        if isinstance(samples, list):
            for item in samples:
                if isinstance(item, Mapping):
                    tracker.record_from_mapping(item)
        return tracker


__all__ = [
    "BackpressureDecision",
    "BackpressureSample",
    "BackpressureSummary",
    "BackpressureTracker",
    "parse_retry_after",
    "redact_text",
    "sanitize_payload",
]
