"""Frame-delta compression, dirty-tile churn, and invalidation-burst telemetry.

Pure Python 3.10+ stdlib implementation keyed by ``(seat_id, stream_id)`` with
thread-safe ``threading.RLock`` synchronization and zero invented concurrency caps.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

DEFAULT_SEAT_ID = "default"
DEFAULT_STREAM_ID = "default"
DEFAULT_BURST_CHURN_THRESHOLD = 0.75
DEFAULT_BURST_INVALIDATED_BOX_THRESHOLD = 32
DEFAULT_BURST_WINDOW_SIZE = 8
DEFAULT_BURST_MIN_EVENTS = 1


def _safe_ratio(numerator: float, denominator: float) -> float:
    if denominator <= 0:
        return 0.0
    return float(numerator) / float(denominator)


@dataclass(frozen=True)
class FrameDeltaTelemetrySample:
    """Immutable telemetry sample for a single frame-diff, encode, or invalidation event."""

    seat_id: str
    stream_id: str
    event_kind: str
    timestamp: float
    frame_version: int
    raw_frame_bytes: int
    raw_changed_tile_bytes: int
    compressed_delta_bytes: int
    dirty_tiles: int
    total_tiles: int
    invalidated_box_count: int
    preserved_box_count: int
    invalidation_latency_ms: float
    compression_ratio: float
    byte_savings_bytes: int
    byte_savings_ratio: float
    dirty_tile_churn_ratio: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this sample."""
        return {
            "seat_id": self.seat_id,
            "stream_id": self.stream_id,
            "event_kind": self.event_kind,
            "timestamp": self.timestamp,
            "frame_version": self.frame_version,
            "raw_frame_bytes": self.raw_frame_bytes,
            "raw_changed_tile_bytes": self.raw_changed_tile_bytes,
            "compressed_delta_bytes": self.compressed_delta_bytes,
            "dirty_tiles": self.dirty_tiles,
            "total_tiles": self.total_tiles,
            "invalidated_box_count": self.invalidated_box_count,
            "preserved_box_count": self.preserved_box_count,
            "invalidation_latency_ms": self.invalidation_latency_ms,
            "compression_ratio": self.compression_ratio,
            "byte_savings_bytes": self.byte_savings_bytes,
            "byte_savings_ratio": self.byte_savings_ratio,
            "dirty_tile_churn_ratio": self.dirty_tile_churn_ratio,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class InvalidationBurstReceipt:
    """Structured receipt emitted when dirty-tile churn or box invalidations burst."""

    seat_id: str
    stream_id: str
    timestamp: float
    frame_version: int
    trigger: str
    dirty_tile_churn_ratio: float
    churn_threshold: float
    invalidated_box_count: int
    invalidated_box_threshold: int
    window_size: int
    window_events: int
    window_avg_churn_ratio: float
    window_total_invalidated_boxes: int
    invalidation_latency_ms: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this burst receipt."""
        return {
            "seat_id": self.seat_id,
            "stream_id": self.stream_id,
            "timestamp": self.timestamp,
            "frame_version": self.frame_version,
            "trigger": self.trigger,
            "dirty_tile_churn_ratio": self.dirty_tile_churn_ratio,
            "churn_threshold": self.churn_threshold,
            "invalidated_box_count": self.invalidated_box_count,
            "invalidated_box_threshold": self.invalidated_box_threshold,
            "window_size": self.window_size,
            "window_events": self.window_events,
            "window_avg_churn_ratio": self.window_avg_churn_ratio,
            "window_total_invalidated_boxes": self.window_total_invalidated_boxes,
            "invalidation_latency_ms": self.invalidation_latency_ms,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FrameDeltaTelemetrySummary:
    """Aggregated telemetry summary for a single ``(seat_id, stream_id)`` or the fleet."""

    seat_id: str
    stream_id: str
    sample_count: int
    frame_diff_count: int
    delta_encode_count: int
    invalidation_count: int
    raw_frame_bytes_total: int
    raw_changed_tile_bytes_total: int
    compressed_delta_bytes_total: int
    compression_ratio: float
    byte_savings_bytes_total: int
    byte_savings_ratio: float
    dirty_tiles_total: int
    total_tiles_total: int
    dirty_tile_churn_ratio: float
    invalidated_box_count_total: int
    preserved_box_count_last: int
    invalidation_latency_ms_total: float
    invalidation_latency_ms_avg: float
    invalidation_latency_ms_max: float
    burst_count: int

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this summary."""
        return {
            "seat_id": self.seat_id,
            "stream_id": self.stream_id,
            "sample_count": self.sample_count,
            "frame_diff_count": self.frame_diff_count,
            "delta_encode_count": self.delta_encode_count,
            "invalidation_count": self.invalidation_count,
            "raw_frame_bytes_total": self.raw_frame_bytes_total,
            "raw_changed_tile_bytes_total": self.raw_changed_tile_bytes_total,
            "compressed_delta_bytes_total": self.compressed_delta_bytes_total,
            "compression_ratio": self.compression_ratio,
            "byte_savings_bytes_total": self.byte_savings_bytes_total,
            "byte_savings_ratio": self.byte_savings_ratio,
            "dirty_tiles_total": self.dirty_tiles_total,
            "total_tiles_total": self.total_tiles_total,
            "dirty_tile_churn_ratio": self.dirty_tile_churn_ratio,
            "invalidated_box_count_total": self.invalidated_box_count_total,
            "preserved_box_count_last": self.preserved_box_count_last,
            "invalidation_latency_ms_total": self.invalidation_latency_ms_total,
            "invalidation_latency_ms_avg": self.invalidation_latency_ms_avg,
            "invalidation_latency_ms_max": self.invalidation_latency_ms_max,
            "burst_count": self.burst_count,
        }


class _StreamState:
    __slots__ = (
        "burst_receipts",
        "compressed_delta_bytes_total",
        "delta_encode_count",
        "dirty_tiles_total",
        "frame_diff_count",
        "invalidated_box_count_total",
        "invalidation_count",
        "invalidation_latency_ms_max",
        "invalidation_latency_ms_total",
        "preserved_box_count_last",
        "raw_changed_tile_bytes_total",
        "raw_frame_bytes_total",
        "sample_count",
        "total_tiles_total",
        "window",
    )

    def __init__(self, window_size: int) -> None:
        self.sample_count = 0
        self.frame_diff_count = 0
        self.delta_encode_count = 0
        self.invalidation_count = 0
        self.raw_frame_bytes_total = 0
        self.raw_changed_tile_bytes_total = 0
        self.compressed_delta_bytes_total = 0
        self.dirty_tiles_total = 0
        self.total_tiles_total = 0
        self.invalidated_box_count_total = 0
        self.preserved_box_count_last = 0
        self.invalidation_latency_ms_total = 0.0
        self.invalidation_latency_ms_max = 0.0
        self.window: deque[tuple[float, int]] = deque(maxlen=window_size)
        self.burst_receipts: list[InvalidationBurstReceipt] = []


class FrameDeltaTelemetryCollector:
    """Thread-safe collector for frame-delta compression and invalidation telemetry.

    Tracks metrics per ``(seat_id, stream_id)`` with no static seat or stream cap.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        burst_churn_threshold: float = DEFAULT_BURST_CHURN_THRESHOLD,
        burst_invalidated_box_threshold: int = DEFAULT_BURST_INVALIDATED_BOX_THRESHOLD,
        burst_window_size: int = DEFAULT_BURST_WINDOW_SIZE,
        burst_min_events: int = DEFAULT_BURST_MIN_EVENTS,
    ) -> None:
        if burst_window_size <= 0:
            raise ValueError(
                f"burst_window_size must be positive, got {burst_window_size!r}"
            )
        if burst_min_events <= 0:
            raise ValueError(
                f"burst_min_events must be positive, got {burst_min_events!r}"
            )
        self._clock: Callable[[], float] = clock if clock is not None else time.perf_counter
        self._burst_churn_threshold = float(burst_churn_threshold)
        self._burst_invalidated_box_threshold = int(burst_invalidated_box_threshold)
        self._burst_window_size = int(burst_window_size)
        self._burst_min_events = int(burst_min_events)
        self._lock = threading.RLock()
        self._streams: dict[tuple[str, str], _StreamState] = {}

    @property
    def clock(self) -> Callable[[], float]:
        """Return the clock callable used for timestamps and latency measurement."""
        return self._clock

    def _get_or_create_stream_locked(
        self, seat_id: str, stream_id: str
    ) -> _StreamState:
        key = (seat_id, stream_id)
        state = self._streams.get(key)
        if state is None:
            state = _StreamState(self._burst_window_size)
            self._streams[key] = state
        return state

    def record_sample(
        self,
        *,
        seat_id: str = DEFAULT_SEAT_ID,
        stream_id: str = DEFAULT_STREAM_ID,
        event_kind: str = "sample",
        frame_version: int = 0,
        raw_frame_bytes: int = 0,
        raw_changed_tile_bytes: int = 0,
        compressed_delta_bytes: int = 0,
        dirty_tiles: int = 0,
        total_tiles: int = 0,
        invalidated_box_count: int = 0,
        preserved_box_count: int = 0,
        invalidation_latency_ms: float = 0.0,
        reason: str = "",
        timestamp: float | None = None,
    ) -> FrameDeltaTelemetrySample:
        """Record a telemetry sample and evaluate burst detection thresholds."""
        raw_frame_b = max(0, int(raw_frame_bytes))
        raw_changed_b = max(0, int(raw_changed_tile_bytes))
        compressed_b = max(0, int(compressed_delta_bytes))
        dirty_t = max(0, int(dirty_tiles))
        total_t = max(0, int(total_tiles))
        inv_boxes = max(0, int(invalidated_box_count))
        pres_boxes = max(0, int(preserved_box_count))
        latency_ms = max(0.0, float(invalidation_latency_ms))
        ts = float(self._clock()) if timestamp is None else float(timestamp)

        compression_ratio = _safe_ratio(raw_changed_b, compressed_b)
        byte_savings_bytes = raw_frame_b - compressed_b
        byte_savings_ratio = _safe_ratio(byte_savings_bytes, raw_frame_b)
        churn_ratio = _safe_ratio(dirty_t, total_t)

        sample = FrameDeltaTelemetrySample(
            seat_id=seat_id,
            stream_id=stream_id,
            event_kind=event_kind,
            timestamp=ts,
            frame_version=int(frame_version),
            raw_frame_bytes=raw_frame_b,
            raw_changed_tile_bytes=raw_changed_b,
            compressed_delta_bytes=compressed_b,
            dirty_tiles=dirty_t,
            total_tiles=total_t,
            invalidated_box_count=inv_boxes,
            preserved_box_count=pres_boxes,
            invalidation_latency_ms=latency_ms,
            compression_ratio=compression_ratio,
            byte_savings_bytes=byte_savings_bytes,
            byte_savings_ratio=byte_savings_ratio,
            dirty_tile_churn_ratio=churn_ratio,
            reason=reason,
        )

        with self._lock:
            state = self._get_or_create_stream_locked(seat_id, stream_id)
            state.sample_count += 1
            if event_kind == "frame_diff":
                state.frame_diff_count += 1
            elif event_kind == "delta_encode":
                state.delta_encode_count += 1
            elif event_kind == "invalidation":
                state.invalidation_count += 1

            state.raw_frame_bytes_total += raw_frame_b
            state.raw_changed_tile_bytes_total += raw_changed_b
            state.compressed_delta_bytes_total += compressed_b
            state.dirty_tiles_total += dirty_t
            state.total_tiles_total += total_t
            state.invalidated_box_count_total += inv_boxes
            state.preserved_box_count_last = pres_boxes
            state.invalidation_latency_ms_total += latency_ms
            state.invalidation_latency_ms_max = max(
                state.invalidation_latency_ms_max, latency_ms
            )

            state.window.append((churn_ratio, inv_boxes))
            window_events = len(state.window)
            if window_events >= self._burst_min_events:
                avg_churn = sum(item[0] for item in state.window) / window_events
                total_inv = sum(item[1] for item in state.window)
                churn_triggered = (
                    churn_ratio >= self._burst_churn_threshold
                    and self._burst_churn_threshold > 0.0
                    and total_t > 0
                )
                box_triggered = (
                    inv_boxes >= self._burst_invalidated_box_threshold
                    and self._burst_invalidated_box_threshold > 0
                )
                if churn_triggered or box_triggered:
                    if churn_triggered and box_triggered:
                        trigger = "churn_and_invalidated_boxes"
                    elif churn_triggered:
                        trigger = "dirty_tile_churn"
                    else:
                        trigger = "invalidated_boxes"
                    state.burst_receipts.append(
                        InvalidationBurstReceipt(
                            seat_id=seat_id,
                            stream_id=stream_id,
                            timestamp=ts,
                            frame_version=int(frame_version),
                            trigger=trigger,
                            dirty_tile_churn_ratio=churn_ratio,
                            churn_threshold=self._burst_churn_threshold,
                            invalidated_box_count=inv_boxes,
                            invalidated_box_threshold=self._burst_invalidated_box_threshold,
                            window_size=self._burst_window_size,
                            window_events=window_events,
                            window_avg_churn_ratio=avg_churn,
                            window_total_invalidated_boxes=total_inv,
                            invalidation_latency_ms=latency_ms,
                            reason=reason,
                        )
                    )

        return sample

    def record_frame_diff(
        self,
        *,
        seat_id: str = DEFAULT_SEAT_ID,
        stream_id: str = DEFAULT_STREAM_ID,
        frame_version: int = 0,
        raw_frame_bytes: int = 0,
        dirty_tiles: int = 0,
        total_tiles: int = 0,
        invalidated_box_count: int = 0,
        preserved_box_count: int = 0,
        invalidation_latency_ms: float = 0.0,
        reason: str = "frame_diff",
        timestamp: float | None = None,
    ) -> FrameDeltaTelemetrySample:
        """Record a ``frame_diff`` telemetry sample."""
        return self.record_sample(
            seat_id=seat_id,
            stream_id=stream_id,
            event_kind="frame_diff",
            frame_version=frame_version,
            raw_frame_bytes=raw_frame_bytes,
            raw_changed_tile_bytes=0,
            compressed_delta_bytes=0,
            dirty_tiles=dirty_tiles,
            total_tiles=total_tiles,
            invalidated_box_count=invalidated_box_count,
            preserved_box_count=preserved_box_count,
            invalidation_latency_ms=invalidation_latency_ms,
            reason=reason,
            timestamp=timestamp,
        )

    def record_delta_encode(
        self,
        *,
        seat_id: str = DEFAULT_SEAT_ID,
        stream_id: str = DEFAULT_STREAM_ID,
        frame_version: int = 0,
        raw_frame_bytes: int = 0,
        raw_changed_tile_bytes: int = 0,
        compressed_delta_bytes: int = 0,
        dirty_tiles: int = 0,
        total_tiles: int = 0,
        invalidation_latency_ms: float = 0.0,
        reason: str = "delta_encode",
        timestamp: float | None = None,
    ) -> FrameDeltaTelemetrySample:
        """Record a ``delta_encode`` telemetry sample."""
        return self.record_sample(
            seat_id=seat_id,
            stream_id=stream_id,
            event_kind="delta_encode",
            frame_version=frame_version,
            raw_frame_bytes=raw_frame_bytes,
            raw_changed_tile_bytes=raw_changed_tile_bytes,
            compressed_delta_bytes=compressed_delta_bytes,
            dirty_tiles=dirty_tiles,
            total_tiles=total_tiles,
            invalidated_box_count=0,
            preserved_box_count=0,
            invalidation_latency_ms=invalidation_latency_ms,
            reason=reason,
            timestamp=timestamp,
        )

    def record_invalidation(
        self,
        *,
        seat_id: str = DEFAULT_SEAT_ID,
        stream_id: str = DEFAULT_STREAM_ID,
        frame_version: int = 0,
        dirty_tiles: int = 0,
        total_tiles: int = 0,
        invalidated_box_count: int = 0,
        preserved_box_count: int = 0,
        invalidation_latency_ms: float = 0.0,
        reason: str = "region_mutation",
        timestamp: float | None = None,
    ) -> FrameDeltaTelemetrySample:
        """Record an explicit cache ``invalidation`` telemetry sample."""
        return self.record_sample(
            seat_id=seat_id,
            stream_id=stream_id,
            event_kind="invalidation",
            frame_version=frame_version,
            raw_frame_bytes=0,
            raw_changed_tile_bytes=0,
            compressed_delta_bytes=0,
            dirty_tiles=dirty_tiles,
            total_tiles=total_tiles,
            invalidated_box_count=invalidated_box_count,
            preserved_box_count=preserved_box_count,
            invalidation_latency_ms=invalidation_latency_ms,
            reason=reason,
            timestamp=timestamp,
        )

    @staticmethod
    def _build_summary(
        seat_id: str,
        stream_id: str,
        states: list[_StreamState],
    ) -> FrameDeltaTelemetrySummary:
        sample_count = sum(s.sample_count for s in states)
        frame_diff_count = sum(s.frame_diff_count for s in states)
        delta_encode_count = sum(s.delta_encode_count for s in states)
        invalidation_count = sum(s.invalidation_count for s in states)
        raw_frame_b = sum(s.raw_frame_bytes_total for s in states)
        raw_changed_b = sum(s.raw_changed_tile_bytes_total for s in states)
        compressed_b = sum(s.compressed_delta_bytes_total for s in states)
        dirty_t = sum(s.dirty_tiles_total for s in states)
        total_t = sum(s.total_tiles_total for s in states)
        inv_boxes = sum(s.invalidated_box_count_total for s in states)
        pres_last = states[-1].preserved_box_count_last if len(states) == 1 else sum(
            s.preserved_box_count_last for s in states
        )
        lat_total = sum(s.invalidation_latency_ms_total for s in states)
        lat_max = max((s.invalidation_latency_ms_max for s in states), default=0.0)
        burst_count = sum(len(s.burst_receipts) for s in states)

        byte_savings = raw_frame_b - compressed_b
        return FrameDeltaTelemetrySummary(
            seat_id=seat_id,
            stream_id=stream_id,
            sample_count=sample_count,
            frame_diff_count=frame_diff_count,
            delta_encode_count=delta_encode_count,
            invalidation_count=invalidation_count,
            raw_frame_bytes_total=raw_frame_b,
            raw_changed_tile_bytes_total=raw_changed_b,
            compressed_delta_bytes_total=compressed_b,
            compression_ratio=_safe_ratio(raw_changed_b, compressed_b),
            byte_savings_bytes_total=byte_savings,
            byte_savings_ratio=_safe_ratio(byte_savings, raw_frame_b),
            dirty_tiles_total=dirty_t,
            total_tiles_total=total_t,
            dirty_tile_churn_ratio=_safe_ratio(dirty_t, total_t),
            invalidated_box_count_total=inv_boxes,
            preserved_box_count_last=pres_last,
            invalidation_latency_ms_total=lat_total,
            invalidation_latency_ms_avg=_safe_ratio(lat_total, sample_count),
            invalidation_latency_ms_max=lat_max,
            burst_count=burst_count,
        )

    def summary(
        self,
        *,
        seat_id: str = DEFAULT_SEAT_ID,
        stream_id: str = DEFAULT_STREAM_ID,
    ) -> FrameDeltaTelemetrySummary:
        """Return aggregated telemetry summary for ``(seat_id, stream_id)``."""
        with self._lock:
            state = self._streams.get((seat_id, stream_id))
            if state is None:
                return self._build_summary(seat_id, stream_id, [])
            return self._build_summary(seat_id, stream_id, [state])

    def fleet_summary(self) -> FrameDeltaTelemetrySummary:
        """Return aggregate telemetry summary across all observed seats and streams."""
        with self._lock:
            return self._build_summary("*", "*", list(self._streams.values()))

    def burst_receipts(
        self,
        *,
        seat_id: str | None = None,
        stream_id: str | None = None,
    ) -> tuple[InvalidationBurstReceipt, ...]:
        """Return emitted ``InvalidationBurstReceipt`` records, optionally filtered."""
        with self._lock:
            if seat_id is not None and stream_id is not None:
                state = self._streams.get((seat_id, stream_id))
                return tuple(state.burst_receipts) if state is not None else ()
            results: list[InvalidationBurstReceipt] = []
            for (sid, stid), state in self._streams.items():
                if seat_id is not None and sid != seat_id:
                    continue
                if stream_id is not None and stid != stream_id:
                    continue
                results.extend(state.burst_receipts)
            return tuple(results)

    def reset(
        self,
        *,
        seat_id: str | None = None,
        stream_id: str | None = None,
    ) -> None:
        """Reset telemetry state for a specific seat/stream filter or all streams."""
        with self._lock:
            if seat_id is None and stream_id is None:
                self._streams.clear()
                return
            if seat_id is not None and stream_id is not None:
                self._streams.pop((seat_id, stream_id), None)
                return
            keys_to_remove = [
                key
                for key in self._streams
                if (seat_id is None or key[0] == seat_id)
                and (stream_id is None or key[1] == stream_id)
            ]
            for key in keys_to_remove:
                del self._streams[key]
