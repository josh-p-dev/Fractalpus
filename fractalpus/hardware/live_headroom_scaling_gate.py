"""Pure-stdlib live headroom scaling gate for concurrent swarm admission.

Evaluates seat/agent scaling requests against live OS/hardware telemetry
(RAM, CPU, GPU/VRAM) and active tenant/sibling-swarm reservations without any
static concurrency ceilings.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.hardware.cross_repo_headroom_broker import HardwareHeadroomSnapshot

DECISION_ALLOW = "allow"
DECISION_DEFER = "defer"
DECISION_DENY = "deny"

DEFAULT_HOST_RAM_RESERVE_RATIO = 0.15
DEFAULT_HOST_CPU_RESERVE_PCT = 15.0
DEFAULT_HOST_VRAM_RESERVE_RATIO = 0.10
DEFAULT_DEFER_RETRY_SECONDS = 5.0


def _broker_constants() -> tuple[str, str, str]:
    from fractalpus.hardware.cross_repo_headroom_broker import (
        PRESSURE_CRITICAL,
        PRESSURE_ELEVATED,
        PRESSURE_PRESSURED,
    )

    return PRESSURE_ELEVATED, PRESSURE_PRESSURED, PRESSURE_CRITICAL


def _default_sample_headroom() -> HardwareHeadroomSnapshot:
    from fractalpus.hardware.cross_repo_headroom_broker import sample_hardware_headroom

    return sample_hardware_headroom()


@dataclass(frozen=True)
class SeatResourceDemand:
    """Resource footprint requested for one scaling admission decision."""

    tenant_id: str
    requested_seats: int = 1
    ram_mb_per_seat: float = 512.0
    vram_mb_per_seat: float = 0.0
    cpu_pct_per_seat: float = 5.0
    is_sibling_swarm: bool = False
    priority_weight: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "requested_seats": self.requested_seats,
            "ram_mb_per_seat": self.ram_mb_per_seat,
            "vram_mb_per_seat": self.vram_mb_per_seat,
            "cpu_pct_per_seat": self.cpu_pct_per_seat,
            "is_sibling_swarm": self.is_sibling_swarm,
            "priority_weight": self.priority_weight,
        }


@dataclass(frozen=True)
class ScalingGateLease:
    """Active resource reservation held by a tenant or sibling swarm."""

    lease_id: str
    tenant_id: str
    seats: int
    reserved_ram_mb: float
    reserved_vram_mb: float
    reserved_cpu_pct: float
    created_epoch: float
    ttl_seconds: float
    is_sibling_swarm: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "tenant_id": self.tenant_id,
            "seats": self.seats,
            "reserved_ram_mb": self.reserved_ram_mb,
            "reserved_vram_mb": self.reserved_vram_mb,
            "reserved_cpu_pct": self.reserved_cpu_pct,
            "created_epoch": self.created_epoch,
            "ttl_seconds": self.ttl_seconds,
            "is_sibling_swarm": self.is_sibling_swarm,
        }


@dataclass(frozen=True)
class ScalingGateDecision:
    """Telemetry-governed admission decision returned by LiveHeadroomScalingGate."""

    decision: str
    allowed_seats: int
    requested_seats: int
    tenant_id: str
    reasons: tuple[str, ...]
    retry_after_seconds: float
    pressure_level: str
    pressure_score: float
    remaining_ram_mb: float | None
    remaining_vram_mb: float | None
    remaining_cpu_pct: float | None
    reserved_sibling_ram_mb: float
    reserved_sibling_vram_mb: float
    reserved_sibling_cpu_pct: float
    active_leases: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "allowed_seats": self.allowed_seats,
            "requested_seats": self.requested_seats,
            "tenant_id": self.tenant_id,
            "reasons": list(self.reasons),
            "retry_after_seconds": self.retry_after_seconds,
            "pressure_level": self.pressure_level,
            "pressure_score": self.pressure_score,
            "remaining_ram_mb": self.remaining_ram_mb,
            "remaining_vram_mb": self.remaining_vram_mb,
            "remaining_cpu_pct": self.remaining_cpu_pct,
            "reserved_sibling_ram_mb": self.reserved_sibling_ram_mb,
            "reserved_sibling_vram_mb": self.reserved_sibling_vram_mb,
            "reserved_sibling_cpu_pct": self.reserved_sibling_cpu_pct,
            "active_leases": self.active_leases,
        }


class LiveHeadroomScalingGate:
    """Thread-safe scaling gate driven purely by live RAM/CPU/VRAM headroom.

    Protects host stability reserves and sibling-swarm reservations without
    imposing any static concurrency ceiling.
    """

    def __init__(
        self,
        *,
        telemetry_sampler: Callable[[], HardwareHeadroomSnapshot] | None = None,
        host_ram_reserve_ratio: float = DEFAULT_HOST_RAM_RESERVE_RATIO,
        host_cpu_reserve_pct: float = DEFAULT_HOST_CPU_RESERVE_PCT,
        host_vram_reserve_ratio: float = DEFAULT_HOST_VRAM_RESERVE_RATIO,
        default_ttl_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if default_ttl_seconds <= 0.0:
            raise ValueError("default_ttl_seconds must be positive")
        self._telemetry_sampler = telemetry_sampler or _default_sample_headroom
        self.host_ram_reserve_ratio = max(0.0, min(0.95, float(host_ram_reserve_ratio)))
        self.host_cpu_reserve_pct = max(0.0, min(95.0, float(host_cpu_reserve_pct)))
        self.host_vram_reserve_ratio = max(0.0, min(0.95, float(host_vram_reserve_ratio)))
        self.default_ttl_seconds = float(default_ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._leases: dict[str, ScalingGateLease] = {}

    def _evict_expired_unlocked(self, now: float) -> tuple[str, ...]:
        expired = [
            lease_id
            for lease_id, lease in self._leases.items()
            if (now - lease.created_epoch) >= lease.ttl_seconds
        ]
        for lease_id in expired:
            del self._leases[lease_id]
        expired.sort()
        return tuple(expired)

    def evict_expired_leases(self) -> tuple[str, ...]:
        """Remove and return lease IDs whose TTL has elapsed."""
        now = float(self._clock())
        with self._lock:
            return self._evict_expired_unlocked(now)

    def list_leases(self) -> tuple[ScalingGateLease, ...]:
        """Return all active (non-expired) leases."""
        now = float(self._clock())
        with self._lock:
            self._evict_expired_unlocked(now)
            return tuple(self._leases.values())

    def release(self, lease_id: str) -> bool:
        """Release a single lease by ID."""
        with self._lock:
            return self._leases.pop(lease_id, None) is not None

    def release_tenant(self, tenant_id: str) -> int:
        """Release all leases owned by tenant_id and return the count removed."""
        with self._lock:
            matching = [
                lease_id
                for lease_id, lease in self._leases.items()
                if lease.tenant_id == tenant_id
            ]
            for lease_id in matching:
                del self._leases[lease_id]
            return len(matching)

    def _reservation_totals_unlocked(
        self,
        tenant_id: str,
    ) -> tuple[float, float, float, float, float, float, int]:
        total_ram = 0.0
        total_vram = 0.0
        total_cpu = 0.0
        sibling_ram = 0.0
        sibling_vram = 0.0
        sibling_cpu = 0.0
        for lease in self._leases.values():
            total_ram += lease.reserved_ram_mb
            total_vram += lease.reserved_vram_mb
            total_cpu += lease.reserved_cpu_pct
            if lease.is_sibling_swarm and lease.tenant_id != tenant_id:
                sibling_ram += lease.reserved_ram_mb
                sibling_vram += lease.reserved_vram_mb
                sibling_cpu += lease.reserved_cpu_pct
        return (
            total_ram,
            total_vram,
            total_cpu,
            sibling_ram,
            sibling_vram,
            sibling_cpu,
            len(self._leases),
        )

    def pressure_snapshot(
        self,
        snapshot: HardwareHeadroomSnapshot | None = None,
    ) -> dict[str, Any]:
        """Return a JSON-serializable summary of current headroom and reservations."""
        hw = snapshot if snapshot is not None else self._telemetry_sampler()
        now = float(self._clock())
        with self._lock:
            evicted = self._evict_expired_unlocked(now)
            (
                total_ram,
                total_vram,
                total_cpu,
                _,
                _,
                _,
                active_leases,
            ) = self._reservation_totals_unlocked("")
        return {
            "pressure_level": hw.pressure_level,
            "pressure_score": hw.pressure_score,
            "ram_total_mb": hw.ram_total_mb,
            "ram_available_mb": hw.ram_available_mb,
            "vram_total_mb": hw.vram_total_mb,
            "vram_free_mb": hw.vram_free_mb,
            "cpu_utilization_pct": hw.cpu_utilization_pct,
            "active_leases": active_leases,
            "evicted_expired_leases": list(evicted),
            "reserved_ram_mb": round(total_ram, 2),
            "reserved_vram_mb": round(total_vram, 2),
            "reserved_cpu_pct": round(total_cpu, 2),
            "host_ram_reserve_ratio": self.host_ram_reserve_ratio,
            "host_cpu_reserve_pct": self.host_cpu_reserve_pct,
            "host_vram_reserve_ratio": self.host_vram_reserve_ratio,
        }

    def _evaluate_unlocked(
        self,
        demand: SeatResourceDemand,
        hw: HardwareHeadroomSnapshot,
        now: float,
    ) -> ScalingGateDecision:
        self._evict_expired_unlocked(now)
        (
            active_ram,
            active_vram,
            active_cpu,
            sibling_ram,
            sibling_vram,
            sibling_cpu,
            active_count,
        ) = self._reservation_totals_unlocked(demand.tenant_id)

        pressure_elevated, pressure_pressured, pressure_critical = _broker_constants()
        requested = max(0, int(demand.requested_seats))
        ram_per_seat = max(0.0, float(demand.ram_mb_per_seat))
        vram_per_seat = max(0.0, float(demand.vram_mb_per_seat))
        cpu_per_seat = max(0.0, float(demand.cpu_pct_per_seat))

        host_ram_reserve = (
            float(hw.ram_total_mb) * self.host_ram_reserve_ratio
            if hw.ram_total_mb is not None
            else 0.0
        )
        host_vram_reserve = (
            float(hw.vram_total_mb) * self.host_vram_reserve_ratio
            if hw.vram_total_mb is not None
            else 0.0
        )

        usable_ram: float | None = None
        if hw.ram_available_mb is not None:
            usable_ram = max(0.0, float(hw.ram_available_mb) - host_ram_reserve - active_ram)

        usable_vram: float | None = None
        if hw.vram_free_mb is not None and vram_per_seat > 0.0:
            usable_vram = max(0.0, float(hw.vram_free_mb) - host_vram_reserve - active_vram)

        usable_cpu: float | None = None
        if hw.cpu_utilization_pct is not None and cpu_per_seat > 0.0:
            usable_cpu = max(
                0.0,
                (100.0 - float(hw.cpu_utilization_pct)) - self.host_cpu_reserve_pct - active_cpu,
            )

        if hw.pressure_level == pressure_critical:
            return ScalingGateDecision(
                decision=DECISION_DENY,
                allowed_seats=0,
                requested_seats=requested,
                tenant_id=demand.tenant_id,
                reasons=("critical_host_pressure",),
                retry_after_seconds=DEFAULT_DEFER_RETRY_SECONDS * 2.0,
                pressure_level=hw.pressure_level,
                pressure_score=hw.pressure_score,
                remaining_ram_mb=None if usable_ram is None else round(usable_ram, 2),
                remaining_vram_mb=None if usable_vram is None else round(usable_vram, 2),
                remaining_cpu_pct=None if usable_cpu is None else round(usable_cpu, 2),
                reserved_sibling_ram_mb=round(sibling_ram, 2),
                reserved_sibling_vram_mb=round(sibling_vram, 2),
                reserved_sibling_cpu_pct=round(sibling_cpu, 2),
                active_leases=active_count,
            )

        fit = requested
        reasons: list[str] = []
        has_sibling_protection = False

        if usable_ram is not None and ram_per_seat > 0.0:
            ram_fit = int(usable_ram // ram_per_seat)
            if ram_fit < requested:
                reasons.append("ram_pressure")
                if sibling_ram > 0.0:
                    has_sibling_protection = True
                fit = min(fit, ram_fit)

        if usable_vram is not None and vram_per_seat > 0.0:
            vram_fit = int(usable_vram // vram_per_seat)
            if vram_fit < requested:
                reasons.append("vram_pressure")
                if sibling_vram > 0.0:
                    has_sibling_protection = True
                fit = min(fit, vram_fit)

        if usable_cpu is not None and cpu_per_seat > 0.0:
            cpu_fit = int(usable_cpu // cpu_per_seat)
            if cpu_fit < requested:
                reasons.append("cpu_pressure")
                if sibling_cpu > 0.0:
                    has_sibling_protection = True
                fit = min(fit, cpu_fit)

        if has_sibling_protection and "sibling_swarm_reservation_protection" not in reasons:
            reasons.append("sibling_swarm_reservation_protection")

        allowed = max(0, min(requested, fit))

        if allowed == requested:
            return ScalingGateDecision(
                decision=DECISION_ALLOW,
                allowed_seats=allowed,
                requested_seats=requested,
                tenant_id=demand.tenant_id,
                reasons=(),
                retry_after_seconds=0.0,
                pressure_level=hw.pressure_level,
                pressure_score=hw.pressure_score,
                remaining_ram_mb=None if usable_ram is None else round(usable_ram, 2),
                remaining_vram_mb=None if usable_vram is None else round(usable_vram, 2),
                remaining_cpu_pct=None if usable_cpu is None else round(usable_cpu, 2),
                reserved_sibling_ram_mb=round(sibling_ram, 2),
                reserved_sibling_vram_mb=round(sibling_vram, 2),
                reserved_sibling_cpu_pct=round(sibling_cpu, 2),
                active_leases=active_count,
            )

        if allowed >= 1:
            return ScalingGateDecision(
                decision=DECISION_DEFER,
                allowed_seats=allowed,
                requested_seats=requested,
                tenant_id=demand.tenant_id,
                reasons=tuple(reasons),
                retry_after_seconds=DEFAULT_DEFER_RETRY_SECONDS,
                pressure_level=hw.pressure_level,
                pressure_score=hw.pressure_score,
                remaining_ram_mb=None if usable_ram is None else round(usable_ram, 2),
                remaining_vram_mb=None if usable_vram is None else round(usable_vram, 2),
                remaining_cpu_pct=None if usable_cpu is None else round(usable_cpu, 2),
                reserved_sibling_ram_mb=round(sibling_ram, 2),
                reserved_sibling_vram_mb=round(sibling_vram, 2),
                reserved_sibling_cpu_pct=round(sibling_cpu, 2),
                active_leases=active_count,
            )

        has_sibling_leases = (sibling_ram > 0.0) or (sibling_vram > 0.0) or (sibling_cpu > 0.0)
        should_defer = has_sibling_leases or hw.pressure_level in (
            pressure_elevated,
            pressure_pressured,
        )
        decision_str = DECISION_DEFER if should_defer else DECISION_DENY
        retry_after = (
            DEFAULT_DEFER_RETRY_SECONDS
            if should_defer
            else DEFAULT_DEFER_RETRY_SECONDS * 2.0
        )
        return ScalingGateDecision(
            decision=decision_str,
            allowed_seats=0,
            requested_seats=requested,
            tenant_id=demand.tenant_id,
            reasons=tuple(reasons),
            retry_after_seconds=retry_after,
            pressure_level=hw.pressure_level,
            pressure_score=hw.pressure_score,
            remaining_ram_mb=None if usable_ram is None else round(usable_ram, 2),
            remaining_vram_mb=None if usable_vram is None else round(usable_vram, 2),
            remaining_cpu_pct=None if usable_cpu is None else round(usable_cpu, 2),
            reserved_sibling_ram_mb=round(sibling_ram, 2),
            reserved_sibling_vram_mb=round(sibling_vram, 2),
            reserved_sibling_cpu_pct=round(sibling_cpu, 2),
            active_leases=active_count,
        )

    def evaluate(
        self,
        demand: SeatResourceDemand,
        *,
        snapshot: HardwareHeadroomSnapshot | None = None,
    ) -> ScalingGateDecision:
        """Evaluate a scaling demand without acquiring a lease."""
        hw = snapshot if snapshot is not None else self._telemetry_sampler()
        now = float(self._clock())
        with self._lock:
            return self._evaluate_unlocked(demand, hw, now)

    def acquire(
        self,
        demand: SeatResourceDemand,
        *,
        snapshot: HardwareHeadroomSnapshot | None = None,
        ttl_seconds: float | None = None,
    ) -> tuple[ScalingGateDecision, ScalingGateLease | None]:
        """Evaluate demand and record a reservation lease if any seats are allowed."""
        hw = snapshot if snapshot is not None else self._telemetry_sampler()
        now = float(self._clock())
        lease_ttl = self.default_ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        if lease_ttl <= 0.0:
            raise ValueError("ttl_seconds must be positive")
        with self._lock:
            decision = self._evaluate_unlocked(demand, hw, now)
            if decision.allowed_seats <= 0:
                return decision, None
            lease = ScalingGateLease(
                lease_id=uuid.uuid4().hex,
                tenant_id=demand.tenant_id,
                seats=decision.allowed_seats,
                reserved_ram_mb=round(max(0.0, float(demand.ram_mb_per_seat)) * decision.allowed_seats, 2),
                reserved_vram_mb=round(max(0.0, float(demand.vram_mb_per_seat)) * decision.allowed_seats, 2),
                reserved_cpu_pct=round(max(0.0, float(demand.cpu_pct_per_seat)) * decision.allowed_seats, 2),
                created_epoch=now,
                ttl_seconds=lease_ttl,
                is_sibling_swarm=demand.is_sibling_swarm,
            )
            self._leases[lease.lease_id] = lease
            return decision, lease


def evaluate_live_headroom_scaling(
    tenant_id: str,
    *,
    requested_seats: int = 1,
    ram_mb_per_seat: float = 512.0,
    vram_mb_per_seat: float = 0.0,
    cpu_pct_per_seat: float = 5.0,
    is_sibling_swarm: bool = False,
    priority_weight: float = 1.0,
    snapshot: HardwareHeadroomSnapshot | None = None,
    gate: LiveHeadroomScalingGate | None = None,
) -> ScalingGateDecision:
    """Convenience helper to evaluate a scaling demand against a gate instance."""
    active_gate = gate if gate is not None else LiveHeadroomScalingGate()
    demand = SeatResourceDemand(
        tenant_id=tenant_id,
        requested_seats=requested_seats,
        ram_mb_per_seat=ram_mb_per_seat,
        vram_mb_per_seat=vram_mb_per_seat,
        cpu_pct_per_seat=cpu_pct_per_seat,
        is_sibling_swarm=is_sibling_swarm,
        priority_weight=priority_weight,
    )
    return active_gate.evaluate(demand, snapshot=snapshot)


__all__ = [
    "DECISION_ALLOW",
    "DECISION_DEFER",
    "DECISION_DENY",
    "DEFAULT_DEFER_RETRY_SECONDS",
    "DEFAULT_HOST_CPU_RESERVE_PCT",
    "DEFAULT_HOST_RAM_RESERVE_RATIO",
    "DEFAULT_HOST_VRAM_RESERVE_RATIO",
    "LiveHeadroomScalingGate",
    "ScalingGateDecision",
    "ScalingGateLease",
    "SeatResourceDemand",
    "evaluate_live_headroom_scaling",
]
