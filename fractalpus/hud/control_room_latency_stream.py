"""Pure-stdlib Control-Room live backpressure and latency histogram streamer.

Builds finite, JSON-safe latency histogram frames with nearest-rank percentiles
and real queue/RAM/HTTP-429 backpressure telemetry. Zero third-party dependencies
and zero invented static concurrency caps.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SCHEMA_VERSION: str = "1.0"
DEFAULT_HISTOGRAM_EDGES_MS: tuple[float, ...] = (
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10000.0,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _nearest_rank_percentile(sorted_values: list[float], percentile: float) -> float:
    """Return the nearest-rank percentile for a non-empty sorted list of floats."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    rank = max(1, min(n, math.ceil((percentile / 100.0) * n)))
    return round(sorted_values[rank - 1], 4)


def _sanitize_backpressure_state(
    backpressure_state: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Normalize queue/RAM/HTTP-429 backpressure telemetry to finite JSON-safe values."""
    raw = backpressure_state if isinstance(backpressure_state, Mapping) else {}

    def _safe_nonneg_int(key: str) -> int:
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            return 0
        try:
            num = float(val)
        except (TypeError, ValueError):
            return 0
        if not math.isfinite(num) or num < 0.0:
            return 0
        return int(num)

    def _safe_nonneg_float(key: str) -> float:
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            return 0.0
        try:
            num = float(val)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(num) or num < 0.0:
            return 0.0
        return round(num, 4)

    queue_depth = _safe_nonneg_int("queue_depth")
    ram_used_pct = min(_safe_nonneg_float("ram_used_pct"), 100.0)
    rate_limit_429_count = _safe_nonneg_int("rate_limit_429_count")
    retry_after_s = _safe_nonneg_float("retry_after_s")

    throttled = bool(
        raw.get("throttled")
        or rate_limit_429_count > 0
        or retry_after_s > 0.0
        or ram_used_pct >= 90.0
    )

    return {
        "queue_depth": queue_depth,
        "ram_used_pct": ram_used_pct,
        "rate_limit_429_count": rate_limit_429_count,
        "retry_after_s": retry_after_s,
        "throttled": throttled,
    }


def _build_histogram_buckets(
    sorted_values: list[float],
    edges_ms: tuple[float, ...] = DEFAULT_HISTOGRAM_EDGES_MS,
) -> list[dict[str, Any]]:
    """Bin finite non-negative durations into upper-bounded histogram buckets."""
    counts = [0] * (len(edges_ms) + 1)
    for value in sorted_values:
        placed = False
        for idx, edge in enumerate(edges_ms):
            if value <= edge:
                counts[idx] += 1
                placed = True
                break
        if not placed:
            counts[-1] += 1

    buckets: list[dict[str, Any]] = []
    for idx, edge in enumerate(edges_ms):
        buckets.append({"le_ms": edge, "count": counts[idx]})
    buckets.append({"le_ms": "overflow", "count": counts[-1]})
    return buckets


@dataclass(frozen=True)
class LatencyHistogramFrame:
    """Immutable, JSON-safe snapshot of control-room latency and backpressure."""

    schema_version: str = SCHEMA_VERSION
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    sample_count: int = 0
    rejected_samples: int = 0
    p50_ms: float = 0.0
    p95_ms: float = 0.0
    p99_ms: float = 0.0
    min_ms: float = 0.0
    max_ms: float = 0.0
    mean_ms: float = 0.0
    buckets: list[dict[str, Any]] = field(default_factory=list)
    backpressure: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict representation."""
        return asdict(self)

    def to_json(self) -> str:
        """Serialize strictly without NaN/Infinity tokens."""
        return json.dumps(self.to_dict(), allow_nan=False, sort_keys=True)


def build_control_room_latency_frame(
    samples: Iterable[Any] | None = None,
    backpressure_state: Mapping[str, Any] | None = None,
    *,
    edges_ms: tuple[float, ...] = DEFAULT_HISTOGRAM_EDGES_MS,
) -> LatencyHistogramFrame:
    """Construct a ``LatencyHistogramFrame`` from raw duration samples (in ms).

    Drops ``NaN``, ``Inf``, ``-Inf``, negative numbers, booleans, and non-numeric
    entries, counting each dropped entry in ``rejected_samples``.
    """
    valid: list[float] = []
    rejected = 0

    if samples is not None:
        for raw in samples:
            if isinstance(raw, bool):
                rejected += 1
                continue
            try:
                val = float(raw)
            except (TypeError, ValueError):
                rejected += 1
                continue
            if not math.isfinite(val) or val < 0.0:
                rejected += 1
                continue
            valid.append(val)

    valid.sort()
    bp = _sanitize_backpressure_state(backpressure_state)
    buckets = _build_histogram_buckets(valid, edges_ms=edges_ms)

    if not valid:
        return LatencyHistogramFrame(
            sample_count=0,
            rejected_samples=rejected,
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
            min_ms=0.0,
            max_ms=0.0,
            mean_ms=0.0,
            buckets=buckets,
            backpressure=bp,
        )

    total = sum(valid)
    mean_val = total / len(valid)
    return LatencyHistogramFrame(
        sample_count=len(valid),
        rejected_samples=rejected,
        p50_ms=_nearest_rank_percentile(valid, 50.0),
        p95_ms=_nearest_rank_percentile(valid, 95.0),
        p99_ms=_nearest_rank_percentile(valid, 99.0),
        min_ms=round(valid[0], 4),
        max_ms=round(valid[-1], 4),
        mean_ms=round(mean_val, 4),
        buckets=buckets,
        backpressure=bp,
    )


def persist_control_room_latency_frame(
    frame: LatencyHistogramFrame,
    output_path: str | Path,
) -> Path:
    """Persist a ``LatencyHistogramFrame`` atomically via ``fractalpus.fs_atomic``."""
    target = Path(output_path)
    atomic_write_json(target, frame.to_dict())
    return target


__all__ = [
    "DEFAULT_HISTOGRAM_EDGES_MS",
    "SCHEMA_VERSION",
    "LatencyHistogramFrame",
    "build_control_room_latency_frame",
    "persist_control_room_latency_frame",
]
