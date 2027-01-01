"""Multi-Seat Canon Law 1 Lease & Focus-Safety Arbitrator.

Arbitrates concurrent hardware-input leases across non-Desktop-1 seats using
genuine OS hardware-input intent (Canon Law 1), deterministic fair ordering,
TTL reclaim, and live host pressure telemetry only (zero invented caps).
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

DESKTOP_1_ALIASES = frozenset(
    {
        "desktop-1",
        "desktop_1",
        "desktop1",
        "desktop 1",
        "default",
        "primary",
        "human",
        "human-desktop",
    }
)

ALLOWED_INPUT_MODES = frozenset({"os_hardware", "hardware_input", "hardware"})

PRESSURE_LEVEL_NOMINAL = "nominal"
PRESSURE_LEVEL_ELEVATED = "elevated"
PRESSURE_LEVEL_BACKPRESSURE = "backpressure"
PRESSURE_LEVEL_CRITICAL = "critical"

_VALID_PRESSURE_LEVELS = frozenset(
    {
        PRESSURE_LEVEL_NOMINAL,
        PRESSURE_LEVEL_ELEVATED,
        PRESSURE_LEVEL_BACKPRESSURE,
        PRESSURE_LEVEL_CRITICAL,
    }
)

DENY_DESKTOP_ONE_FOCUS_PROTECTED = "desktop_one_focus_protected"
DENY_CANON_LAW_1_VIOLATION = "canon_law_1_non_hardware_input_denied"
DENY_CRITICAL_PRESSURE_DEFERRED = "critical_pressure_deferred"
DENY_BACKPRESSURE_DEFERRED = "backpressure_low_priority_deferred"
DENY_LEASE_HELD_BY_OTHER_SEAT = "lease_held_by_other_seat"
DENY_SEAT_NOT_FOUND = "seat_not_found"


def is_desktop_one_alias(desktop_id: str | None) -> bool:
    """Return True if desktop_id resolves to a protected Desktop-1 alias."""
    if not isinstance(desktop_id, str):
        return False
    normalized = " ".join(desktop_id.strip().lower().split())
    return normalized in DESKTOP_1_ALIASES


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _require_int_not_bool(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int")  # noqa: TRY004
    return value


def _require_positive_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result) or result <= 0.0:
        raise ValueError(f"{name} must be a finite positive number")
    return result


def _require_non_negative_finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative number")  # noqa: TRY004
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return result


@dataclass(frozen=True)
class LeaseRequest:
    """Request for a Canon Law 1 hardware-input lease on a seat."""

    seat_id: str
    desktop_id: str
    owner_id: str
    ttl_seconds: float = 30.0
    priority: int = 0
    requested_at: float | None = None
    input_mode: str = "os_hardware"
    request_focus: bool = True
    is_desktop_one: bool | None = None
    is_active: bool = True

    def validate(self) -> None:
        """Fail closed on invalid identifiers, booleans, or non-finite/negative values."""
        _require_non_empty_str(self.seat_id, "seat_id")
        _require_non_empty_str(self.desktop_id, "desktop_id")
        _require_non_empty_str(self.owner_id, "owner_id")
        _require_positive_finite(self.ttl_seconds, "ttl_seconds")
        _require_int_not_bool(self.priority, "priority")
        if self.requested_at is not None:
            _require_non_negative_finite(self.requested_at, "requested_at")
        _require_non_empty_str(self.input_mode, "input_mode")
        if not isinstance(self.request_focus, bool):
            raise ValueError("request_focus must be a bool")  # noqa: TRY004
        if self.is_desktop_one is not None and not isinstance(self.is_desktop_one, bool):
            raise ValueError("is_desktop_one must be a bool or None")
        if not isinstance(self.is_active, bool):
            raise ValueError("is_active must be a bool")  # noqa: TRY004

    def resolved_is_desktop_one(self) -> bool:
        if self.is_desktop_one is True:
            return True
        return is_desktop_one_alias(self.desktop_id)

    def resolved_input_mode(self) -> str:
        return self.input_mode.strip().lower()


@dataclass(frozen=True)
class LeaseRecord:
    """Active hardware-input lease held by a non-Desktop-1 seat."""

    seat_id: str
    desktop_id: str
    owner_id: str
    input_mode: str
    priority: int
    fifo_seq: int
    granted_at: float
    expires_at: float

    def is_expired(self, now: float) -> bool:
        return now >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "desktop_id": self.desktop_id,
            "owner_id": self.owner_id,
            "input_mode": self.input_mode,
            "priority": self.priority,
            "fifo_seq": self.fifo_seq,
            "granted_at": round(self.granted_at, 3),
            "expires_at": round(self.expires_at, 3),
        }


@dataclass(frozen=True)
class LeaseDecision:
    """Structured result for a lease acquisition or arbitration request."""

    granted: bool
    seat_id: str
    desktop_id: str
    owner_id: str
    reason: str
    pressure_level: str
    lease: LeaseRecord | None = None
    reclaimed_seats: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "granted": self.granted,
            "seat_id": self.seat_id,
            "desktop_id": self.desktop_id,
            "owner_id": self.owner_id,
            "reason": self.reason,
            "pressure_level": self.pressure_level,
            "lease": self.lease.to_dict() if self.lease is not None else None,
            "reclaimed_seats": list(self.reclaimed_seats),
        }


@dataclass
class MultiSeatLeaseArbitrator:
    """Thread-safe Canon Law 1 lease arbitrator with Desktop-1 focus safety.

    Enforces zero invented concurrency caps; admission scales strictly from
    live pressure telemetry supplied by MultiSeatPressureBalancer.
    """

    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _leases: dict[str, LeaseRecord] = field(default_factory=dict, init=False, repr=False)
    _fifo_counter: int = field(default=0, init=False, repr=False)
    _pressure_level: str = field(default=PRESSURE_LEVEL_NOMINAL, init=False, repr=False)
    _composite_pressure_score: float = field(default=0.0, init=False, repr=False)
    _protected_desktop_one_seats: frozenset[str] = field(
        default_factory=frozenset, init=False, repr=False
    )
    _audit_log: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)

    def apply_pressure_decision(self, decision: Any) -> str:
        """Update live pressure state from a PressureBalanceDecision-compatible object."""
        level = getattr(decision, "level", None)
        if not isinstance(level, str) or level not in _VALID_PRESSURE_LEVELS:
            raise ValueError(f"Unsupported pressure level: {level!r}")
        score = _require_non_negative_finite(
            getattr(decision, "composite_score", 0.0), "composite_score"
        )
        protected = getattr(decision, "protected_desktop_one_seats", ())
        protected_set = frozenset(
            item.strip() for item in protected if isinstance(item, str) and item.strip()
        )
        with self._lock:
            self._pressure_level = level
            self._composite_pressure_score = score
            if protected_set:
                self._protected_desktop_one_seats = self._protected_desktop_one_seats | protected_set
            return self._pressure_level

    def reclaim_expired(self, now: float | None = None) -> tuple[str, ...]:
        """Reclaim all leases whose TTL has expired at timestamp ``now``."""
        ts = time.time() if now is None else _require_non_negative_finite(now, "now")
        reclaimed: list[str] = []
        with self._lock:
            expired_keys = [
                seat_id for seat_id, lease in self._leases.items() if lease.is_expired(ts)
            ]
            for seat_id in sorted(expired_keys):
                self._leases.pop(seat_id, None)
                reclaimed.append(seat_id)
        return tuple(reclaimed)

    def _check_admission(
        self, request: LeaseRequest, seat_id: str
    ) -> str | None:
        if request.resolved_is_desktop_one() or seat_id in self._protected_desktop_one_seats:
            return DENY_DESKTOP_ONE_FOCUS_PROTECTED
        if request.resolved_input_mode() not in ALLOWED_INPUT_MODES:
            return DENY_CANON_LAW_1_VIOLATION
        if self._pressure_level == PRESSURE_LEVEL_CRITICAL:
            return DENY_CRITICAL_PRESSURE_DEFERRED
        if (
            self._pressure_level == PRESSURE_LEVEL_BACKPRESSURE
            and request.priority <= 0
            and not request.is_active
        ):
            return DENY_BACKPRESSURE_DEFERRED
        return None

    def acquire(
        self,
        request: LeaseRequest,
        *,
        now: float | None = None,
    ) -> LeaseDecision:
        """Attempt to acquire a Canon Law 1 hardware-input lease."""
        if not isinstance(request, LeaseRequest):
            raise TypeError("request must be a LeaseRequest instance")
        request.validate()
        ts = time.time() if now is None else _require_non_negative_finite(now, "now")

        seat_id = request.seat_id.strip()
        desktop_id = request.desktop_id.strip()
        owner_id = request.owner_id.strip()

        with self._lock:
            reclaimed = self.reclaim_expired(now=ts)
            denial = self._check_admission(request, seat_id)
            if denial is not None:
                decision = LeaseDecision(
                    granted=False,
                    seat_id=seat_id,
                    desktop_id=desktop_id,
                    owner_id=owner_id,
                    reason=denial,
                    pressure_level=self._pressure_level,
                    reclaimed_seats=reclaimed,
                )
                self._audit_log.append(decision.to_dict())
                return decision

            existing = self._leases.get(seat_id)
            if existing is not None and existing.owner_id != owner_id:
                decision = LeaseDecision(
                    granted=False,
                    seat_id=seat_id,
                    desktop_id=desktop_id,
                    owner_id=owner_id,
                    reason=DENY_LEASE_HELD_BY_OTHER_SEAT,
                    pressure_level=self._pressure_level,
                    lease=existing,
                    reclaimed_seats=reclaimed,
                )
                self._audit_log.append(decision.to_dict())
                return decision

            self._fifo_counter += 1
            lease = LeaseRecord(
                seat_id=seat_id,
                desktop_id=desktop_id,
                owner_id=owner_id,
                input_mode=request.resolved_input_mode(),
                priority=request.priority,
                fifo_seq=self._fifo_counter,
                granted_at=ts,
                expires_at=ts + float(request.ttl_seconds),
            )
            self._leases[seat_id] = lease
            decision = LeaseDecision(
                granted=True,
                seat_id=seat_id,
                desktop_id=desktop_id,
                owner_id=owner_id,
                reason="granted",
                pressure_level=self._pressure_level,
                lease=lease,
                reclaimed_seats=reclaimed,
            )
            self._audit_log.append(decision.to_dict())
            return decision

    def arbitrate(
        self,
        requests: Iterable[LeaseRequest],
        *,
        now: float | None = None,
    ) -> list[LeaseDecision]:
        """Arbitrate a batch of concurrent lease requests in deterministic fair order."""
        ts = time.time() if now is None else _require_non_negative_finite(now, "now")
        indexed: list[tuple[int, LeaseRequest]] = []
        for idx, req in enumerate(requests):
            if not isinstance(req, LeaseRequest):
                raise TypeError("each request must be a LeaseRequest instance")
            req.validate()
            indexed.append((idx, req))

        def _sort_key(item: tuple[int, LeaseRequest]) -> tuple[int, float, int, str]:
            idx, req = item
            req_time = ts if req.requested_at is None else req.requested_at
            wait_time = max(0.0, ts - req_time)
            return (-req.priority, -wait_time, idx, req.seat_id.strip())

        ordered = sorted(indexed, key=_sort_key)
        with self._lock:
            return [self.acquire(req, now=ts) for _, req in ordered]

    def renew(
        self,
        seat_id: str,
        owner_id: str,
        ttl_seconds: float,
        *,
        now: float | None = None,
    ) -> LeaseDecision:
        """Renew an existing lease if still held by ``owner_id`` and not expired."""
        clean_seat = _require_non_empty_str(seat_id, "seat_id")
        clean_owner = _require_non_empty_str(owner_id, "owner_id")
        clean_ttl = _require_positive_finite(ttl_seconds, "ttl_seconds")
        ts = time.time() if now is None else _require_non_negative_finite(now, "now")

        with self._lock:
            reclaimed = self.reclaim_expired(now=ts)
            existing = self._leases.get(clean_seat)
            if existing is None:
                return LeaseDecision(
                    granted=False,
                    seat_id=clean_seat,
                    desktop_id="",
                    owner_id=clean_owner,
                    reason=DENY_SEAT_NOT_FOUND,
                    pressure_level=self._pressure_level,
                    reclaimed_seats=reclaimed,
                )
            if existing.owner_id != clean_owner:
                return LeaseDecision(
                    granted=False,
                    seat_id=clean_seat,
                    desktop_id=existing.desktop_id,
                    owner_id=clean_owner,
                    reason=DENY_LEASE_HELD_BY_OTHER_SEAT,
                    pressure_level=self._pressure_level,
                    lease=existing,
                    reclaimed_seats=reclaimed,
                )
            renewed = LeaseRecord(
                seat_id=existing.seat_id,
                desktop_id=existing.desktop_id,
                owner_id=existing.owner_id,
                input_mode=existing.input_mode,
                priority=existing.priority,
                fifo_seq=existing.fifo_seq,
                granted_at=existing.granted_at,
                expires_at=ts + clean_ttl,
            )
            self._leases[clean_seat] = renewed
            return LeaseDecision(
                granted=True,
                seat_id=clean_seat,
                desktop_id=existing.desktop_id,
                owner_id=clean_owner,
                reason="renewed",
                pressure_level=self._pressure_level,
                lease=renewed,
                reclaimed_seats=reclaimed,
            )

    def release(self, seat_id: str, owner_id: str) -> bool:
        """Release a lease if held by ``owner_id``."""
        clean_seat = _require_non_empty_str(seat_id, "seat_id")
        clean_owner = _require_non_empty_str(owner_id, "owner_id")
        with self._lock:
            existing = self._leases.get(clean_seat)
            if existing is None or existing.owner_id != clean_owner:
                return False
            self._leases.pop(clean_seat, None)
            return True

    def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe snapshot of current arbitrator state."""
        with self._lock:
            return {
                "pressure_level": self._pressure_level,
                "composite_pressure_score": round(self._composite_pressure_score, 4),
                "active_lease_count": len(self._leases),
                "active_leases": [
                    self._leases[k].to_dict() for k in sorted(self._leases)
                ],
                "protected_desktop_one_seats": sorted(self._protected_desktop_one_seats),
                "audit_count": len(self._audit_log),
            }

    def write_receipt_atomic(self, path: str | Path) -> Path:
        """Persist an atomic JSON receipt of arbitrator state via fs_atomic."""
        target = Path(path)
        payload = self.snapshot()
        atomic_write_json(target, payload)
        return target
