"""Multi-Seat Spine Heartbeat & Action-Latency Telemetry Collector (BM-2, Issue #8193).

Thread-safe, strictly generic telemetry collector for multi-seat hardware action
dispatch latencies (p50/p95/p99) and per-seat heartbeat health with atomic receipt
persistence via ``fractalpus.fs_atomic.atomic_write_json``.

Invariants:
- Strictly generic: zero application names, zero hardcoded screen coordinates.
- Zero invented concurrency or buffer caps (unbounded by caller workload).
- Atomic receipt writes via ``fractalpus.fs_atomic.atomic_write_json``.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "ActionLatencySample",
    "PercentileSummary",
    "SeatHeartbeatRecord",
    "SeatTelemetrySnapshot",
    "SpineLatencyCollector",
    "SpineTelemetrySnapshot",
    "compute_percentile_summary",
    "load_telemetry_receipt",
]

DEFAULT_STALE_AFTER_S = 30.0


def _percentile(sorted_values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile on a non-empty sorted sequence."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (n - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * weight


@dataclass(frozen=True)
class ActionLatencySample:
    """Single generic hardware action dispatch latency sample."""

    seat_id: str
    action_kind: str
    latency_ms: float
    ok: bool = True
    status: str = ""
    recorded_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "action_kind": self.action_kind,
            "latency_ms": round(self.latency_ms, 3),
            "ok": self.ok,
            "status": self.status,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class SeatHeartbeatRecord:
    """Latest heartbeat state for one seat."""

    seat_id: str
    status: str
    sequence: int
    recorded_at: float
    details: dict[str, Any] = field(default_factory=dict)

    def is_healthy(self, *, stale_after_s: float = DEFAULT_STALE_AFTER_S, now: float | None = None) -> bool:
        """Return True when heartbeat status is healthy and within staleness threshold."""
        current = time.time() if now is None else float(now)
        if self.status.lower() not in {"healthy", "ok", "alive", "running"}:
            return False
        age = max(0.0, current - self.recorded_at)
        return age <= max(0.0, float(stale_after_s))

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "status": self.status,
            "sequence": self.sequence,
            "recorded_at": self.recorded_at,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class PercentileSummary:
    """Latency percentile summary (p50/p95/p99/count/min/max) in milliseconds."""

    count: int
    min_ms: float
    max_ms: float
    p50_ms: float
    p95_ms: float
    p99_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "min_ms": round(self.min_ms, 3),
            "max_ms": round(self.max_ms, 3),
            "p50_ms": round(self.p50_ms, 3),
            "p95_ms": round(self.p95_ms, 3),
            "p99_ms": round(self.p99_ms, 3),
        }


def compute_percentile_summary(latencies_ms: Sequence[float]) -> PercentileSummary:
    """Compute a ``PercentileSummary`` from a sequence of latency values in ms."""
    if not latencies_ms:
        return PercentileSummary(
            count=0,
            min_ms=0.0,
            max_ms=0.0,
            p50_ms=0.0,
            p95_ms=0.0,
            p99_ms=0.0,
        )
    ordered = sorted(max(0.0, float(v)) for v in latencies_ms)
    return PercentileSummary(
        count=len(ordered),
        min_ms=ordered[0],
        max_ms=ordered[-1],
        p50_ms=_percentile(ordered, 50.0),
        p95_ms=_percentile(ordered, 95.0),
        p99_ms=_percentile(ordered, 99.0),
    )


@dataclass(frozen=True)
class SeatTelemetrySnapshot:
    """Per-seat latency percentile summary and heartbeat health snapshot."""

    seat_id: str
    latency: PercentileSummary
    error_count: int
    heartbeat: SeatHeartbeatRecord | None
    healthy: bool
    heartbeat_age_s: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "latency": self.latency.to_dict(),
            "error_count": self.error_count,
            "heartbeat": self.heartbeat.to_dict() if self.heartbeat is not None else None,
            "healthy": self.healthy,
            "heartbeat_age_s": round(self.heartbeat_age_s, 3) if self.heartbeat_age_s is not None else None,
        }


@dataclass(frozen=True)
class SpineTelemetrySnapshot:
    """Aggregate + per-seat telemetry snapshot suitable for atomic receipt persistence."""

    schema_version: str
    captured_at: float
    verification_level: str
    stale_after_s: float
    seat_count: int
    healthy_seat_count: int
    total_samples: int
    total_errors: int
    aggregate_latency: PercentileSummary
    seats: dict[str, SeatTelemetrySnapshot]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "captured_at": self.captured_at,
            "verification_level": self.verification_level,
            "stale_after_s": self.stale_after_s,
            "seat_count": self.seat_count,
            "healthy_seat_count": self.healthy_seat_count,
            "total_samples": self.total_samples,
            "total_errors": self.total_errors,
            "aggregate_latency": self.aggregate_latency.to_dict(),
            "seats": {sid: snap.to_dict() for sid, snap in sorted(self.seats.items())},
        }


def load_telemetry_receipt(path: Path | str) -> dict[str, Any]:
    """Load and parse a persisted telemetry receipt JSON file."""
    target = Path(path)
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Telemetry receipt at {target} is not a JSON object")
    return data


class SpineLatencyCollector:
    """Thread-safe collector for multi-seat action latencies and heartbeat health."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._samples_by_seat: dict[str, list[ActionLatencySample]] = {}
        self._heartbeats: dict[str, SeatHeartbeatRecord] = {}
        self._heartbeat_seq: dict[str, int] = {}

    def record_latency(
        self,
        seat_id: str,
        action_kind: str,
        latency_ms: float,
        *,
        ok: bool = True,
        status: str = "",
        recorded_at: float | None = None,
    ) -> ActionLatencySample:
        """Record one hardware action dispatch latency sample for ``seat_id``."""
        ts = self._clock() if recorded_at is None else float(recorded_at)
        sample = ActionLatencySample(
            seat_id=seat_id,
            action_kind=action_kind,
            latency_ms=max(0.0, float(latency_ms)),
            ok=bool(ok),
            status=status,
            recorded_at=ts,
        )
        with self._lock:
            self._samples_by_seat.setdefault(seat_id, []).append(sample)
        return sample

    def record_heartbeat(
        self,
        seat_id: str,
        *,
        status: str = "healthy",
        sequence: int | None = None,
        details: dict[str, Any] | None = None,
        recorded_at: float | None = None,
    ) -> SeatHeartbeatRecord:
        """Record a heartbeat for ``seat_id`` with a monotonic per-seat sequence."""
        ts = self._clock() if recorded_at is None else float(recorded_at)
        with self._lock:
            seq = (self._heartbeat_seq.get(seat_id, 0) + 1) if sequence is None else int(sequence)
            self._heartbeat_seq[seat_id] = seq
            record = SeatHeartbeatRecord(
                seat_id=seat_id,
                status=status,
                sequence=seq,
                recorded_at=ts,
                details=dict(details) if details is not None else {},
            )
            self._heartbeats[seat_id] = record
        return record

    def seat_heartbeat(self, seat_id: str) -> SeatHeartbeatRecord | None:
        """Return the latest heartbeat record for ``seat_id``, if any."""
        with self._lock:
            return self._heartbeats.get(seat_id)

    def is_seat_healthy(
        self,
        seat_id: str,
        *,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        now: float | None = None,
    ) -> bool:
        """Return True iff ``seat_id`` has a recent healthy heartbeat."""
        hb = self.seat_heartbeat(seat_id)
        if hb is None:
            return False
        current = self._clock() if now is None else float(now)
        return hb.is_healthy(stale_after_s=stale_after_s, now=current)

    def snapshot(
        self,
        *,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        now: float | None = None,
        verification_level: str = "unit_verified",
    ) -> SpineTelemetrySnapshot:
        """Build an immutable aggregate + per-seat telemetry snapshot."""
        current = self._clock() if now is None else float(now)
        with self._lock:
            seat_ids = sorted(set(self._samples_by_seat.keys()) | set(self._heartbeats.keys()))
            all_latencies: list[float] = []
            total_errors = 0
            healthy_count = 0
            seat_snaps: dict[str, SeatTelemetrySnapshot] = {}

            for sid in seat_ids:
                samples = self._samples_by_seat.get(sid, ())
                latencies = [s.latency_ms for s in samples]
                all_latencies.extend(latencies)
                errs = sum(1 for s in samples if not s.ok)
                total_errors += errs
                hb = self._heartbeats.get(sid)
                if hb is not None:
                    age_s: float | None = max(0.0, current - hb.recorded_at)
                    healthy = hb.is_healthy(stale_after_s=stale_after_s, now=current)
                else:
                    age_s = None
                    healthy = False
                if healthy:
                    healthy_count += 1
                seat_snaps[sid] = SeatTelemetrySnapshot(
                    seat_id=sid,
                    latency=compute_percentile_summary(latencies),
                    error_count=errs,
                    heartbeat=hb,
                    healthy=healthy,
                    heartbeat_age_s=age_s,
                )

        return SpineTelemetrySnapshot(
            schema_version="1.0",
            captured_at=current,
            verification_level=verification_level,
            stale_after_s=float(stale_after_s),
            seat_count=len(seat_ids),
            healthy_seat_count=healthy_count,
            total_samples=len(all_latencies),
            total_errors=total_errors,
            aggregate_latency=compute_percentile_summary(all_latencies),
            seats=seat_snaps,
        )

    def write_receipt(
        self,
        path: Path | str,
        *,
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
        now: float | None = None,
        verification_level: str = "unit_verified",
    ) -> Path:
        """Atomically persist the current telemetry snapshot as JSON."""
        target = Path(path)
        snap = self.snapshot(
            stale_after_s=stale_after_s,
            now=now,
            verification_level=verification_level,
        )
        atomic_write_json(target, snap.to_dict())
        return target
