"""Multi-Seat Action Lease Broker with deadlock-free ordering and fairness aging.

Coordinates concurrent desktop-pool action leases across multiple seats using:
  - Canonical sorted resource-key locking for deterministic deadlock-free acquisition
  - Live hardware pressure & HTTP 429 Retry-After admission (unbounded when healthy)
  - FIFO / wait-age priority aging to prevent starvation
  - Automatic expired-lease reaping and lease renewal
  - Pure Python 3.10+ stdlib, thread-safe via ``threading.RLock``
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any


def _normalize_resource_keys(resource_keys: Iterable[str]) -> tuple[str, ...]:
    """Normalize, deduplicate, and sort resource keys for deadlock-free ordering."""
    cleaned: set[str] = set()
    for raw in resource_keys:
        if not isinstance(raw, str):
            continue
        norm = raw.strip().replace("\\", "/")
        while "//" in norm:
            norm = norm.replace("//", "/")
        norm = norm.rstrip("/").lower()
        if norm:
            cleaned.add(norm)
    return tuple(sorted(cleaned))


def _finite_non_negative(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        return default
    return num


@dataclass(frozen=True)
class ActionLease:
    """Immutable lease record granted for a sorted set of canonical resource keys."""

    lease_id: str
    seat_id: str
    resource_keys: tuple[str, ...]
    priority: int
    acquired_at: float
    expires_at: float
    wait_age_seconds: float
    renewal_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "seat_id": self.seat_id,
            "resource_keys": list(self.resource_keys),
            "priority": self.priority,
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
            "wait_age_seconds": self.wait_age_seconds,
            "renewal_count": self.renewal_count,
        }


@dataclass(frozen=True)
class LeaseBrokerDecision:
    """Structured outcome of an acquire or renew request."""

    ok: bool
    admitted: bool
    action: str
    reason: str
    retry_after_seconds: float
    lease: ActionLease | None = None
    conflicting_resources: tuple[str, ...] = ()
    effective_priority: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "retry_after_seconds": self.retry_after_seconds,
            "lease": self.lease.to_dict() if self.lease is not None else None,
            "conflicting_resources": list(self.conflicting_resources),
            "effective_priority": self.effective_priority,
        }


@dataclass(frozen=True)
class BrokerFairnessSnapshot:
    """Point-in-time snapshot of lease broker state and fairness aging metrics."""

    active_lease_count: int
    waiting_seat_count: int
    total_acquired_count: int
    total_released_count: int
    total_reaped_count: int
    total_renewed_count: int
    max_current_wait_age_seconds: float
    next_fair_waiter: str | None
    pressure_throttled: bool
    retry_after_seconds: float
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_lease_count": self.active_lease_count,
            "waiting_seat_count": self.waiting_seat_count,
            "total_acquired_count": self.total_acquired_count,
            "total_released_count": self.total_released_count,
            "total_reaped_count": self.total_reaped_count,
            "total_renewed_count": self.total_renewed_count,
            "max_current_wait_age_seconds": self.max_current_wait_age_seconds,
            "next_fair_waiter": self.next_fair_waiter,
            "pressure_throttled": self.pressure_throttled,
            "retry_after_seconds": self.retry_after_seconds,
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class HardwarePressureSignal:
    """Live OS / provider backpressure signal governing unbounded admission."""

    ram_pct: float = 0.0
    cpu_pct: float = 0.0
    latency_ms: float = 0.0
    rate_limited_429: bool = False
    retry_after_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ram_pct": self.ram_pct,
            "cpu_pct": self.cpu_pct,
            "latency_ms": self.latency_ms,
            "rate_limited_429": self.rate_limited_429,
            "retry_after_seconds": self.retry_after_seconds,
        }


class MultiSeatActionLeaseBroker:
    """Thread-safe multi-seat action lease broker with pressure-based admission.

    Admission is unbounded when hardware pressure and 429 signals are healthy.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        aging_rate_per_second: float = 1.0,
        default_ttl_seconds: float = 30.0,
        ram_defer_pct: float = 85.0,
        cpu_defer_pct: float = 90.0,
        latency_defer_ms: float = 5000.0,
    ) -> None:
        self._clock = clock
        self._aging_rate_per_second = _finite_non_negative(aging_rate_per_second, 1.0)
        ttl = _finite_non_negative(default_ttl_seconds, 30.0)
        self._default_ttl_seconds = ttl if ttl > 0.0 else 30.0
        self._ram_defer_pct = _finite_non_negative(ram_defer_pct, 85.0)
        self._cpu_defer_pct = _finite_non_negative(cpu_defer_pct, 90.0)
        self._latency_defer_ms = _finite_non_negative(latency_defer_ms, 5000.0)
        self._lock = threading.RLock()
        self._leases: dict[str, ActionLease] = {}
        self._resource_owners: dict[str, str] = {}
        self._wait_queue: dict[str, tuple[float, int, int]] = {}
        self._wait_seq = 0
        self._total_acquired_count = 0
        self._total_released_count = 0
        self._total_reaped_count = 0
        self._total_renewed_count = 0

    def _evaluate_pressure(
        self, pressure: HardwarePressureSignal | None
    ) -> tuple[bool, str, str, float]:
        """Return ``(throttled, action, reason, retry_after_seconds)``."""
        if pressure is None:
            return False, "admit", "healthy", 0.0
        if pressure.rate_limited_429 or pressure.retry_after_seconds > 0.0:
            retry_after = max(0.0, _finite_non_negative(pressure.retry_after_seconds, 0.0))
            return True, "throttle", "rate_limit_429", retry_after
        if pressure.ram_pct >= self._ram_defer_pct:
            return True, "defer", "ram_pressure", 0.5
        if pressure.cpu_pct >= self._cpu_defer_pct:
            return True, "defer", "cpu_pressure", 0.5
        if pressure.latency_ms >= self._latency_defer_ms:
            return True, "defer", "latency_pressure", 0.5
        return False, "admit", "healthy", 0.0

    def _register_waiter_locked(
        self,
        seat_id: str,
        *,
        priority: int,
        now: float,
        wait_age_seconds: float,
    ) -> float:
        explicit_age = _finite_non_negative(wait_age_seconds, 0.0)
        existing = self._wait_queue.get(seat_id)
        if existing is None:
            self._wait_seq += 1
            enqueued_at = now - explicit_age
            self._wait_queue[seat_id] = (enqueued_at, int(priority), self._wait_seq)
            return explicit_age
        enqueued_at, old_priority, seq = existing
        adjusted_enqueued_at = min(enqueued_at, now - explicit_age)
        self._wait_queue[seat_id] = (
            adjusted_enqueued_at,
            max(old_priority, int(priority)),
            seq,
        )
        return max(0.0, now - adjusted_enqueued_at)

    def _reap_expired_locked(self, now: float) -> list[str]:
        expired_ids = [
            lease_id
            for lease_id, lease in self._leases.items()
            if lease.expires_at <= now
        ]
        for lease_id in expired_ids:
            lease = self._leases.pop(lease_id, None)
            if lease is None:
                continue
            for key in lease.resource_keys:
                if self._resource_owners.get(key) == lease_id:
                    self._resource_owners.pop(key, None)
            self._total_reaped_count += 1
        return expired_ids

    def _next_fair_waiter_locked(self, now: float) -> str | None:
        if not self._wait_queue:
            return None
        ranked = sorted(
            self._wait_queue.items(),
            key=lambda item: (
                -(item[1][1] + max(0.0, now - item[1][0]) * self._aging_rate_per_second),
                item[1][2],
                item[0],
            ),
        )
        return ranked[0][0]

    def acquire(
        self,
        seat_id: str,
        resource_keys: Iterable[str],
        *,
        priority: int = 0,
        ttl_seconds: float | None = None,
        pressure: HardwarePressureSignal | None = None,
        wait_age_seconds: float = 0.0,
    ) -> LeaseBrokerDecision:
        """Atomically acquire leases for canonical sorted ``resource_keys``."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            return LeaseBrokerDecision(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_seat_id",
                retry_after_seconds=0.0,
            )
        clean_seat = seat_id.strip()
        canonical_keys = _normalize_resource_keys(resource_keys)
        if not canonical_keys:
            return LeaseBrokerDecision(
                ok=False,
                admitted=False,
                action="reject",
                reason="empty_resource_keys",
                retry_after_seconds=0.0,
            )

        throttled, p_action, p_reason, p_retry = self._evaluate_pressure(pressure)
        if throttled:
            return LeaseBrokerDecision(
                ok=True,
                admitted=False,
                action=p_action,
                reason=p_reason,
                retry_after_seconds=p_retry,
            )

        now = float(self._clock())
        effective_ttl = (
            _finite_non_negative(ttl_seconds, self._default_ttl_seconds)
            if ttl_seconds is not None
            else self._default_ttl_seconds
        )
        if effective_ttl <= 0.0:
            effective_ttl = self._default_ttl_seconds

        with self._lock:
            self._reap_expired_locked(now)
            effective_wait_age = self._register_waiter_locked(
                clean_seat,
                priority=priority,
                now=now,
                wait_age_seconds=wait_age_seconds,
            )
            effective_priority = (
                float(priority) + effective_wait_age * self._aging_rate_per_second
            )

            conflicts: list[str] = []
            for key in canonical_keys:
                owner_lease_id = self._resource_owners.get(key)
                if owner_lease_id is None:
                    continue
                owner_lease = self._leases.get(owner_lease_id)
                if owner_lease is not None and owner_lease.seat_id != clean_seat:
                    conflicts.append(key)

            if conflicts:
                return LeaseBrokerDecision(
                    ok=True,
                    admitted=False,
                    action="defer",
                    reason="resource_conflict",
                    retry_after_seconds=0.05,
                    conflicting_resources=tuple(conflicts),
                    effective_priority=effective_priority,
                )

            lease_id = f"act-{uuid.uuid4().hex[:12]}"
            lease = ActionLease(
                lease_id=lease_id,
                seat_id=clean_seat,
                resource_keys=canonical_keys,
                priority=int(priority),
                acquired_at=now,
                expires_at=now + effective_ttl,
                wait_age_seconds=effective_wait_age,
                renewal_count=0,
            )
            self._leases[lease_id] = lease
            for key in canonical_keys:
                self._resource_owners[key] = lease_id
            self._wait_queue.pop(clean_seat, None)
            self._total_acquired_count += 1
            return LeaseBrokerDecision(
                ok=True,
                admitted=True,
                action="admit",
                reason="healthy",
                retry_after_seconds=0.0,
                lease=lease,
                effective_priority=effective_priority,
            )

    def release(self, lease_id: str) -> dict[str, Any]:
        """Release a single action lease by ``lease_id``."""
        if not isinstance(lease_id, str) or not lease_id.strip():
            return {
                "ok": False,
                "released": False,
                "released_count": 0,
                "error": "invalid_lease_id",
                "active_lease_count": len(self._leases),
            }
        target = lease_id.strip()
        with self._lock:
            lease = self._leases.pop(target, None)
            if lease is None:
                return {
                    "ok": True,
                    "released": False,
                    "released_count": 0,
                    "lease_id": target,
                    "active_lease_count": len(self._leases),
                }
            for key in lease.resource_keys:
                if self._resource_owners.get(key) == target:
                    self._resource_owners.pop(key, None)
            self._total_released_count += 1
            return {
                "ok": True,
                "released": True,
                "released_count": 1,
                "lease_id": target,
                "seat_id": lease.seat_id,
                "active_lease_count": len(self._leases),
            }

    def release_by_seat(self, seat_id: str) -> dict[str, Any]:
        """Release all action leases currently held by ``seat_id``."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            return {
                "ok": False,
                "released_count": 0,
                "released_lease_ids": [],
                "active_lease_count": len(self._leases),
            }
        target = seat_id.strip()
        with self._lock:
            matching_ids = [
                lease_id
                for lease_id, lease in self._leases.items()
                if lease.seat_id == target
            ]
            for lease_id in matching_ids:
                lease = self._leases.pop(lease_id, None)
                if lease is None:
                    continue
                for key in lease.resource_keys:
                    if self._resource_owners.get(key) == lease_id:
                        self._resource_owners.pop(key, None)
                self._total_released_count += 1
            return {
                "ok": True,
                "released_count": len(matching_ids),
                "released_lease_ids": matching_ids,
                "active_lease_count": len(self._leases),
            }

    def renew(
        self,
        lease_id: str,
        *,
        ttl_seconds: float | None = None,
    ) -> LeaseBrokerDecision:
        """Extend the expiration time of an active lease."""
        if not isinstance(lease_id, str) or not lease_id.strip():
            return LeaseBrokerDecision(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_lease_id",
                retry_after_seconds=0.0,
            )
        target = lease_id.strip()
        now = float(self._clock())
        effective_ttl = (
            _finite_non_negative(ttl_seconds, self._default_ttl_seconds)
            if ttl_seconds is not None
            else self._default_ttl_seconds
        )
        if effective_ttl <= 0.0:
            effective_ttl = self._default_ttl_seconds
        with self._lock:
            self._reap_expired_locked(now)
            existing = self._leases.get(target)
            if existing is None:
                return LeaseBrokerDecision(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="lease_not_found",
                    retry_after_seconds=0.0,
                )
            renewed = ActionLease(
                lease_id=existing.lease_id,
                seat_id=existing.seat_id,
                resource_keys=existing.resource_keys,
                priority=existing.priority,
                acquired_at=existing.acquired_at,
                expires_at=now + effective_ttl,
                wait_age_seconds=existing.wait_age_seconds,
                renewal_count=existing.renewal_count + 1,
            )
            self._leases[target] = renewed
            self._total_renewed_count += 1
            return LeaseBrokerDecision(
                ok=True,
                admitted=True,
                action="renew",
                reason="renewed",
                retry_after_seconds=0.0,
                lease=renewed,
                effective_priority=(
                    float(renewed.priority)
                    + renewed.wait_age_seconds * self._aging_rate_per_second
                ),
            )

    def reap_expired(self, *, now: float | None = None) -> dict[str, Any]:
        """Reap all leases whose ``expires_at <= now``."""
        current_now = float(self._clock()) if now is None else float(now)
        with self._lock:
            reaped_ids = self._reap_expired_locked(current_now)
            return {
                "ok": True,
                "reaped_count": len(reaped_ids),
                "reaped_lease_ids": reaped_ids,
                "active_lease_count": len(self._leases),
            }

    def fairness_snapshot(
        self,
        *,
        pressure: HardwarePressureSignal | None = None,
    ) -> BrokerFairnessSnapshot:
        """Return a point-in-time snapshot of active leases, waiters, and pressure."""
        now = float(self._clock())
        throttled, _action, _reason, retry_after = self._evaluate_pressure(pressure)
        with self._lock:
            wait_ages = [
                max(0.0, now - enqueued_at)
                for enqueued_at, _prio, _seq in self._wait_queue.values()
            ]
            return BrokerFairnessSnapshot(
                active_lease_count=len(self._leases),
                waiting_seat_count=len(self._wait_queue),
                total_acquired_count=self._total_acquired_count,
                total_released_count=self._total_released_count,
                total_reaped_count=self._total_reaped_count,
                total_renewed_count=self._total_renewed_count,
                max_current_wait_age_seconds=max(wait_ages) if wait_ages else 0.0,
                next_fair_waiter=self._next_fair_waiter_locked(now),
                pressure_throttled=throttled,
                retry_after_seconds=retry_after,
                timestamp=now,
            )


__all__ = [
    "ActionLease",
    "BrokerFairnessSnapshot",
    "HardwarePressureSignal",
    "LeaseBrokerDecision",
    "MultiSeatActionLeaseBroker",
]
