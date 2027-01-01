"""Pure-stdlib telemetry and pressure-signal helpers for seat admission.

Records immutable admission receipts, evaluates real RAM/CPU/latency/429
``Retry-After`` backpressure signals with zero invented concurrency caps,
and computes thread-safe summary snapshots with optional JSONL persistence.
"""

from __future__ import annotations

import json
import math
import threading
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.seat_memory_governor import (
    SeatGovernorDecision,
    SeatMemoryGovernor,
    SeatMemorySample,
)

_VALID_DECISIONS = frozenset({"admit", "throttle", "backoff", "reject"})
_DEFAULT_RAM_THROTTLE_PCT = 85.0
_DEFAULT_CPU_THROTTLE_PCT = 85.0
_DEFAULT_LATENCY_THROTTLE_MS = 250.0
_CRITICAL_PRESSURE_PCT = 95.0
_DEFAULT_THROTTLE_DELAY_MS = 250


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _require_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0.0, got {result}")
    return result


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a str, got {type(value).__name__}")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must be a non-empty string")
    return stripped


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_values[lo]
    weight = rank - lo
    return sorted_values[lo] * (1.0 - weight) + sorted_values[hi] * weight


@dataclass(frozen=True)
class SeatAdmissionReceipt:
    """Immutable receipt for a single seat-admission evaluation."""

    timestamp: str
    decision: str
    reason: str
    backend: str
    admitted: bool
    active_seats: int
    requested_seats: int
    admitted_seats: int
    allocated_desktop_index: int
    ram_used_pct: float
    cpu_used_pct: float
    retry_after_ms: int
    rate_limited: bool
    recommended_delay_ms: int
    latency_ms: float
    desktop_1_protected: bool
    wait_age_seconds: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dict copy of this receipt."""
        return asdict(self)


def evaluate_pressure_signal(
    *,
    ram_used_pct: float = 0.0,
    cpu_used_pct: float = 0.0,
    latency_ms: float = 0.0,
    retry_after_ms: int = 0,
    rate_limited: bool = False,
    ram_throttle_pct: float = _DEFAULT_RAM_THROTTLE_PCT,
    cpu_throttle_pct: float = _DEFAULT_CPU_THROTTLE_PCT,
    latency_throttle_ms: float = _DEFAULT_LATENCY_THROTTLE_MS,
) -> dict[str, Any]:
    """Evaluate real RAM, CPU, latency, and HTTP 429/``Retry-After`` signals."""
    ram_pct = _require_float(ram_used_pct, "ram_used_pct")
    cpu_pct = _require_float(cpu_used_pct, "cpu_used_pct")
    lat_ms = _require_float(latency_ms, "latency_ms")
    retry_ms = _require_int(retry_after_ms, "retry_after_ms")
    is_limited = _require_bool(rate_limited, "rate_limited")
    ram_limit = _require_float(ram_throttle_pct, "ram_throttle_pct")
    cpu_limit = _require_float(cpu_throttle_pct, "cpu_throttle_pct")
    lat_limit = _require_float(latency_throttle_ms, "latency_throttle_ms")

    reasons: list[str] = []
    if is_limited or retry_ms > 0:
        reasons.append("rate_limited_429")
    if ram_pct >= ram_limit:
        reasons.append("ram_pressure")
    if cpu_pct >= cpu_limit:
        reasons.append("cpu_pressure")
    if lat_ms >= lat_limit:
        reasons.append("latency_pressure")

    if is_limited or retry_ms > 0:
        level = "rate_limited"
        decision = "backoff"
        recommended_delay_ms = retry_ms if retry_ms > 0 else _DEFAULT_THROTTLE_DELAY_MS
    elif ram_pct >= _CRITICAL_PRESSURE_PCT or cpu_pct >= _CRITICAL_PRESSURE_PCT:
        level = "critical"
        decision = "backoff"
        recommended_delay_ms = _DEFAULT_THROTTLE_DELAY_MS
    elif reasons:
        level = "elevated"
        decision = "throttle"
        recommended_delay_ms = _DEFAULT_THROTTLE_DELAY_MS
    else:
        level = "healthy"
        decision = "admit"
        recommended_delay_ms = 0

    return {
        "level": level,
        "decision": decision,
        "reasons": reasons,
        "ram_used_pct": ram_pct,
        "cpu_used_pct": cpu_pct,
        "latency_ms": lat_ms,
        "retry_after_ms": retry_ms,
        "rate_limited": is_limited,
        "recommended_delay_ms": recommended_delay_ms,
        "has_invented_cap": False,
    }


class SeatAdmissionTelemetry:
    """Thread-safe recorder and aggregator for seat-admission receipts."""

    def __init__(
        self,
        *,
        sink_path: str | Path | None = None,
        governor: SeatMemoryGovernor | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._receipts: list[SeatAdmissionReceipt] = []
        self._governor: SeatMemoryGovernor | None = governor
        self._watermark_alerts: int = 0
        self._reclaim_candidates_total: int = 0
        self._sink_path: Path | None = Path(sink_path) if sink_path is not None else None
        if self._sink_path is not None:
            self._sink_path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        decision: str,
        reason: str,
        backend: str = "python_fallback",
        admitted: bool = False,
        active_seats: int = 0,
        requested_seats: int = 1,
        admitted_seats: int = 0,
        allocated_desktop_index: int = 0,
        ram_used_pct: float = 0.0,
        cpu_used_pct: float = 0.0,
        retry_after_ms: int = 0,
        rate_limited: bool = False,
        recommended_delay_ms: int = 0,
        latency_ms: float = 0.0,
        desktop_1_protected: bool = True,
        wait_age_seconds: float = 0.0,
        timestamp: str | None = None,
    ) -> SeatAdmissionReceipt:
        """Validate and record a single seat-admission receipt."""
        clean_decision = _require_non_empty_str(decision, "decision")
        if clean_decision not in _VALID_DECISIONS:
            raise ValueError(
                f"decision must be one of {sorted(_VALID_DECISIONS)}, got {clean_decision!r}"
            )
        clean_reason = _require_non_empty_str(reason, "reason")
        clean_backend = _require_non_empty_str(backend, "backend")
        clean_timestamp = (
            _utc_now_iso() if timestamp is None else _require_non_empty_str(timestamp, "timestamp")
        )

        receipt = SeatAdmissionReceipt(
            timestamp=clean_timestamp,
            decision=clean_decision,
            reason=clean_reason,
            backend=clean_backend,
            admitted=_require_bool(admitted, "admitted"),
            active_seats=_require_int(active_seats, "active_seats"),
            requested_seats=_require_int(requested_seats, "requested_seats"),
            admitted_seats=_require_int(admitted_seats, "admitted_seats"),
            allocated_desktop_index=_require_int(allocated_desktop_index, "allocated_desktop_index"),
            ram_used_pct=_require_float(ram_used_pct, "ram_used_pct"),
            cpu_used_pct=_require_float(cpu_used_pct, "cpu_used_pct"),
            retry_after_ms=_require_int(retry_after_ms, "retry_after_ms"),
            rate_limited=_require_bool(rate_limited, "rate_limited"),
            recommended_delay_ms=_require_int(recommended_delay_ms, "recommended_delay_ms"),
            latency_ms=_require_float(latency_ms, "latency_ms"),
            desktop_1_protected=_require_bool(desktop_1_protected, "desktop_1_protected"),
            wait_age_seconds=_require_float(wait_age_seconds, "wait_age_seconds"),
        )

        with self._lock:
            self._receipts.append(receipt)
            if self._sink_path is not None:
                line = json.dumps(receipt.to_dict(), separators=(",", ":")) + "\n"
                with self._sink_path.open("a", encoding="utf-8") as handle:
                    handle.write(line)

        return receipt

    def record_decision(
        self,
        result: Mapping[str, Any],
        *,
        latency_ms: float = 0.0,
        active_seats: int = 0,
        requested_seats: int = 1,
        timestamp: str | None = None,
    ) -> SeatAdmissionReceipt:
        """Record a receipt extracted from a ``score_and_admit_seat`` result mapping."""
        if not isinstance(result, Mapping):
            raise TypeError(f"result must be a Mapping, got {type(result).__name__}")
        return self.record(
            decision=result.get("decision"),
            reason=result.get("reason"),
            backend=result.get("backend", "python_fallback"),
            admitted=result.get("admitted", False),
            active_seats=active_seats,
            requested_seats=requested_seats,
            admitted_seats=result.get("admitted_seats", 0),
            allocated_desktop_index=result.get("allocated_desktop_index", 0),
            ram_used_pct=result.get("ram_used_pct", 0.0),
            cpu_used_pct=result.get("cpu_used_pct", 0.0),
            retry_after_ms=result.get("retry_after_ms", 0),
            rate_limited=result.get("rate_limited", False),
            recommended_delay_ms=result.get("recommended_delay_ms", 0),
            latency_ms=latency_ms,
            desktop_1_protected=result.get("desktop_1_protected", True),
            wait_age_seconds=result.get("wait_age_seconds", 0.0),
            timestamp=timestamp,
        )

    def evaluate_memory_governed_pressure(
        self,
        requested_seats: int,
        *,
        ram_used_pct: float = 0.0,
        cpu_used_pct: float = 0.0,
        latency_ms: float = 0.0,
        retry_after_ms: int = 0,
        rate_limited: bool = False,
        seats: Sequence[SeatMemorySample] = (),
    ) -> SeatGovernorDecision:
        """Evaluate memory-governed admission using the attached or default governor."""
        governor = self._governor if self._governor is not None else SeatMemoryGovernor()
        return governor.evaluate_admission(
            requested_seats,
            ram_used_pct=ram_used_pct,
            cpu_used_pct=cpu_used_pct,
            latency_ms=latency_ms,
            retry_after_ms=retry_after_ms,
            rate_limited=rate_limited,
            seats=seats,
        )

    def record_governed_admission(
        self,
        *,
        requested_seats: int,
        active_seats: int = 0,
        allocated_desktop_index: int = 0,
        backend: str = "python_fallback",
        ram_used_pct: float = 0.0,
        cpu_used_pct: float = 0.0,
        latency_ms: float = 0.0,
        retry_after_ms: int = 0,
        rate_limited: bool = False,
        seats: Sequence[SeatMemorySample] = (),
        desktop_1_protected: bool = True,
        wait_age_seconds: float = 0.0,
        timestamp: str | None = None,
    ) -> tuple[SeatAdmissionReceipt, SeatGovernorDecision]:
        """Evaluate admission with ``SeatMemoryGovernor`` and record its receipt."""
        gov_decision = self.evaluate_memory_governed_pressure(
            requested_seats,
            ram_used_pct=ram_used_pct,
            cpu_used_pct=cpu_used_pct,
            latency_ms=latency_ms,
            retry_after_ms=retry_after_ms,
            rate_limited=rate_limited,
            seats=seats,
        )
        reason = (
            gov_decision.pressure_reasons[0]
            if gov_decision.pressure_reasons
            else "healthy"
        )
        receipt = self.record(
            decision=gov_decision.decision,
            reason=reason,
            backend=backend,
            admitted=gov_decision.admitted_seats > 0,
            active_seats=active_seats,
            requested_seats=gov_decision.requested_seats,
            admitted_seats=gov_decision.admitted_seats,
            allocated_desktop_index=allocated_desktop_index,
            ram_used_pct=gov_decision.ram_used_pct,
            cpu_used_pct=gov_decision.cpu_used_pct,
            retry_after_ms=gov_decision.retry_after_ms,
            rate_limited=gov_decision.rate_limited,
            recommended_delay_ms=gov_decision.recommended_delay_ms,
            latency_ms=gov_decision.latency_ms,
            desktop_1_protected=desktop_1_protected,
            wait_age_seconds=wait_age_seconds,
            timestamp=timestamp,
        )
        with self._lock:
            if gov_decision.watermark_level != "healthy":
                self._watermark_alerts += 1
            self._reclaim_candidates_total += len(gov_decision.reclaim_seat_ids)
        return receipt, gov_decision

    def snapshot(self) -> dict[str, Any]:
        """Return an aggregated snapshot of all recorded admission receipts."""
        with self._lock:
            items = list(self._receipts)
            watermark_alerts = self._watermark_alerts
            reclaim_candidates_total = self._reclaim_candidates_total

        total = len(items)
        decisions = Counter(r.decision for r in items)
        reasons = Counter(r.reason for r in items)
        backends = Counter(r.backend for r in items)
        admitted_count = sum(1 for r in items if r.admitted)
        latencies = sorted(r.latency_ms for r in items)

        return {
            "total_evaluations": total,
            "decisions": dict(decisions),
            "reasons": dict(reasons),
            "backends": dict(backends),
            "admit_rate": (admitted_count / total) if total > 0 else 0.0,
            "latency": {
                "p50_ms": _percentile(latencies, 50.0),
                "p95_ms": _percentile(latencies, 95.0),
                "max_ms": latencies[-1] if latencies else 0.0,
            },
            "peak_ram_used_pct": max((r.ram_used_pct for r in items), default=0.0),
            "peak_cpu_used_pct": max((r.cpu_used_pct for r in items), default=0.0),
            "max_retry_after_ms": max((r.retry_after_ms for r in items), default=0),
            "desktop_1_rejections": sum(
                1 for r in items if r.decision == "reject" and r.reason == "desktop_1_forbidden"
            ),
            "default_profile_rejections": sum(
                1
                for r in items
                if r.decision == "reject" and r.reason == "default_chrome_profile_forbidden"
            ),
            "pressure_backoff_events": sum(
                1
                for r in items
                if r.decision == "backoff" and r.reason != "rate_limited_429"
            ),
            "rate_limit_events": sum(
                1 for r in items if r.rate_limited or r.reason == "rate_limited_429"
            ),
            "watermark_alerts": watermark_alerts,
            "reclaim_candidates_total": reclaim_candidates_total,
            "has_invented_cap": False,
        }

    def receipts(self) -> tuple[SeatAdmissionReceipt, ...]:
        """Return an immutable snapshot of all recorded receipts."""
        with self._lock:
            return tuple(self._receipts)
