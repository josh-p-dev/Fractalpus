"""Lifecycle-safe Windows virtual desktop allocator for isolated seat pools.

Manages isolated virtual desktop allocations (Desktops 2..N) with:
  - Hard Desktop-1 and primary/default desktop non-interference invariants
  - Explicit state machine transitions and monotonic epoch/lease fencing
  - Real RAM/CPU/HTTP 429 backpressure via ``native_seat_pressure_bridge``
    and optional ``CrossProjectHeadroomBroker`` admission checks
  - Zero invented concurrency caps (scales strictly with live headroom)
  - Honest backend provenance (``NoopVirtualDesktopBackend`` always reports
    ``os_desktop_created=False``)
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, Self

from fractalpus.desktop_pool.focus_isolation_telemetry import (
    FocusIsolationReceipt,
    FocusIsolationTelemetry,
    FocusObservationResult,
)
from fractalpus.desktop_pool.native_seat_pressure_bridge import evaluate_seat_pressure
from fractalpus.runtime.headroom_broker import CrossProjectHeadroomBroker

DESKTOP_1_FORBIDDEN_INDEX = 1
FIRST_ISOLATED_DESKTOP_INDEX = 2

__all__ = [
    "VALID_TRANSITIONS",
    "AllocationResult",
    "DesktopAllocation",
    "DesktopBackendResult",
    "DesktopState",
    "NoopVirtualDesktopBackend",
    "VirtualDesktopAllocator",
    "VirtualDesktopBackend",
]

_FORBIDDEN_HDESK_TOKENS = frozenset(
    {
        "1",
        "default",
        "desktop-1",
        "desktop_1",
        "desktop1",
        "hdesk://default",
        "hdesk://desktop-1",
        "hdesk://desktop_1",
        "hdesk://desktop1",
        "winsta0/default",
        "primary",
    }
)
_HDESK_INDEX_RE = re.compile(r"^hdesk://desktop-(\d+)$", re.IGNORECASE)


class DesktopState(str, Enum):
    """Lifecycle states for an isolated virtual desktop allocation."""

    ALLOCATING = "allocating"
    BOUND = "bound"
    ACTIVE = "active"
    RELEASING = "releasing"
    RELEASED = "released"
    FAILED = "failed"


VALID_TRANSITIONS: dict[DesktopState, frozenset[DesktopState]] = {
    DesktopState.ALLOCATING: frozenset({DesktopState.BOUND, DesktopState.FAILED}),
    DesktopState.BOUND: frozenset(
        {DesktopState.ACTIVE, DesktopState.RELEASING, DesktopState.FAILED}
    ),
    DesktopState.ACTIVE: frozenset({DesktopState.RELEASING, DesktopState.FAILED}),
    DesktopState.RELEASING: frozenset({DesktopState.RELEASED, DesktopState.FAILED}),
    DesktopState.RELEASED: frozenset(),
    DesktopState.FAILED: frozenset(),
}


def _normalize_slash_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/")


def _is_forbidden_hdesk_uri(raw_uri: str) -> bool:
    norm = _normalize_slash_path(raw_uri).lower()
    if not norm or norm in _FORBIDDEN_HDESK_TOKENS:
        return True
    match = _HDESK_INDEX_RE.match(norm)
    if match is not None:
        return int(match.group(1)) < FIRST_ISOLATED_DESKTOP_INDEX
    return norm.endswith(("/default", "/desktop-1", "/desktop_1", "/desktop1"))


def _parse_hdesk_index(raw_uri: str) -> int | None:
    norm = _normalize_slash_path(raw_uri).lower()
    match = _HDESK_INDEX_RE.match(norm)
    if match is None:
        return None
    return int(match.group(1))


def _replace_state(
    allocation: DesktopAllocation,
    new_state: DesktopState,
    *,
    updated_at: float,
    released_at: float | None = None,
    error: str | None = None,
) -> DesktopAllocation:
    allowed = VALID_TRANSITIONS.get(allocation.state, frozenset())
    if new_state not in allowed:
        raise ValueError(
            f"Invalid desktop state transition: {allocation.state.value} -> {new_state.value}"
        )
    return DesktopAllocation(
        desktop_id=allocation.desktop_id,
        desktop_index=allocation.desktop_index,
        hdesk_uri=allocation.hdesk_uri,
        seat_id=allocation.seat_id,
        agent_id=allocation.agent_id,
        lease_token=allocation.lease_token,
        epoch=allocation.epoch,
        state=new_state,
        backend_kind=allocation.backend_kind,
        os_desktop_created=allocation.os_desktop_created,
        created_at=allocation.created_at,
        updated_at=updated_at,
        released_at=allocation.released_at if released_at is None else released_at,
        error=allocation.error if error is None else error,
    )


@dataclass(frozen=True)
class DesktopBackendResult:
    """Result returned by a virtual desktop backend create operation."""

    desktop_id: str
    os_desktop_created: bool
    backend_kind: str
    name: str = ""
    error: str | None = None


class VirtualDesktopBackend(Protocol):
    """Protocol implemented by virtual desktop provisioning backends."""

    backend_kind: str

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        """Create or reserve an isolated desktop for ``desktop_index``."""

    def destroy_desktop(self, desktop_id: str) -> bool:
        """Destroy or release a previously created desktop."""

    def list_desktops(self) -> tuple[str, ...]:
        """Return currently tracked desktop IDs."""


class NoopVirtualDesktopBackend:
    """In-memory virtual desktop backend with honest non-OS provenance."""

    backend_kind: str = "noop_in_memory"

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._desktops: dict[str, str] = {}

    def create_desktop(self, desktop_index: int, name: str) -> DesktopBackendResult:
        desktop_id = f"noop-desktop-{desktop_index}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._desktops[desktop_id] = name
        return DesktopBackendResult(
            desktop_id=desktop_id,
            os_desktop_created=False,
            backend_kind=self.backend_kind,
            name=name,
        )

    def destroy_desktop(self, desktop_id: str) -> bool:
        with self._lock:
            return self._desktops.pop(desktop_id, None) is not None

    def list_desktops(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._desktops.keys())


@dataclass(frozen=True)
class DesktopAllocation:
    """Immutable snapshot of a single isolated virtual desktop allocation."""

    desktop_id: str
    desktop_index: int
    hdesk_uri: str
    seat_id: str
    agent_id: str
    lease_token: str
    epoch: int
    state: DesktopState
    backend_kind: str
    os_desktop_created: bool
    created_at: float
    updated_at: float
    released_at: float | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this allocation to a JSON-compatible dictionary."""
        return {
            "desktop_id": self.desktop_id,
            "desktop_index": self.desktop_index,
            "hdesk_uri": self.hdesk_uri,
            "seat_id": self.seat_id,
            "agent_id": self.agent_id,
            "lease_token": self.lease_token,
            "epoch": self.epoch,
            "state": self.state.value,
            "backend_kind": self.backend_kind,
            "os_desktop_created": self.os_desktop_created,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "released_at": self.released_at,
            "error": self.error,
        }


@dataclass(frozen=True)
class AllocationResult:
    """Structured result returned by ``VirtualDesktopAllocator.allocate``."""

    ok: bool
    admitted: bool
    action: str
    reason: str
    retry_after_seconds: float
    allocation: DesktopAllocation | None = None
    pressure_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result to a JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "retry_after_seconds": self.retry_after_seconds,
            "allocation": None if self.allocation is None else self.allocation.to_dict(),
            "pressure_result": self.pressure_result,
        }


class VirtualDesktopAllocator:
    """Thread-safe, lifecycle-safe allocator for isolated virtual desktops."""

    def __init__(
        self,
        *,
        backend: VirtualDesktopBackend | None = None,
        headroom_broker: CrossProjectHeadroomBroker | None = None,
        workspace: str = "desktop_pool",
        clock: Callable[[], float] = time.time,
        focus_telemetry: FocusIsolationTelemetry | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._backend: VirtualDesktopBackend = (
            NoopVirtualDesktopBackend() if backend is None else backend
        )
        self._headroom_broker = headroom_broker
        self._workspace = workspace
        self._clock = clock
        self._focus_telemetry = (
            FocusIsolationTelemetry(clock=self._clock)
            if focus_telemetry is None
            else focus_telemetry
        )
        self._epoch_counter = 0
        self._allocations: dict[str, DesktopAllocation] = {}
        self._active_by_seat: dict[str, str] = {}
        self._active_by_index: dict[int, str] = {}

    def _next_epoch_locked(self) -> int:
        self._epoch_counter += 1
        return self._epoch_counter

    def _next_available_index_locked(self) -> int:
        index = FIRST_ISOLATED_DESKTOP_INDEX
        while index in self._active_by_index:
            index += 1
        return index

    def _is_live(self, allocation: DesktopAllocation) -> bool:
        return allocation.state in {
            DesktopState.ALLOCATING,
            DesktopState.BOUND,
            DesktopState.ACTIVE,
            DesktopState.RELEASING,
        }

    def allocate(
        self,
        *,
        seat_id: str,
        agent_id: str,
        requested_desktop_index: int | None = None,
        requested_hdesk_uri: str | None = None,
        ram_used_pct: float = 0.0,
        cpu_used_pct: float = 0.0,
        retry_after_ms: int = 0,
        rate_limited: bool = False,
        wait_age_seconds: float = 0.0,
    ) -> AllocationResult:
        """Allocate an isolated virtual desktop (index >= 2) for ``seat_id``."""
        if requested_desktop_index is not None and (
            isinstance(requested_desktop_index, bool)
            or not isinstance(requested_desktop_index, int)
            or requested_desktop_index == DESKTOP_1_FORBIDDEN_INDEX
            or requested_desktop_index < FIRST_ISOLATED_DESKTOP_INDEX
        ):
            return AllocationResult(
                ok=False,
                admitted=False,
                action="deny",
                reason="desktop_1_forbidden",
                retry_after_seconds=0.0,
            )

        if requested_hdesk_uri is not None:
            if _is_forbidden_hdesk_uri(requested_hdesk_uri):
                return AllocationResult(
                    ok=False,
                    admitted=False,
                    action="deny",
                    reason="desktop_1_forbidden",
                    retry_after_seconds=0.0,
                )
            parsed_index = _parse_hdesk_index(requested_hdesk_uri)
            if parsed_index is not None:
                if requested_desktop_index is None:
                    requested_desktop_index = parsed_index
                elif requested_desktop_index != parsed_index:
                    return AllocationResult(
                        ok=False,
                        admitted=False,
                        action="deny",
                        reason="desktop_index_mismatch",
                        retry_after_seconds=0.0,
                    )

        pressure = evaluate_seat_pressure(
            requested_seats=1,
            ram_used_pct=ram_used_pct,
            cpu_used_pct=cpu_used_pct,
            retry_after_ms=retry_after_ms,
            rate_limited=rate_limited,
        )
        decision = str(pressure.get("decision", "admit"))
        admitted_seats = int(pressure.get("admitted_seats", 0))
        if decision != "admit" or admitted_seats == 0:
            delay_ms = float(pressure.get("recommended_delay_ms", 0.0))
            return AllocationResult(
                ok=True,
                admitted=False,
                action=decision,
                reason=str(pressure.get("reason", "pressure_deferred")),
                retry_after_seconds=max(0.0, delay_ms / 1000.0),
                pressure_result=pressure,
            )

        if self._headroom_broker is not None:
            broker_decision = self._headroom_broker.request_admission(
                workspace=self._workspace,
                wait_age_seconds=wait_age_seconds,
            )
            if not broker_decision.admitted:
                return AllocationResult(
                    ok=True,
                    admitted=False,
                    action=broker_decision.action,
                    reason=broker_decision.reason,
                    retry_after_seconds=max(0.0, float(broker_decision.retry_after_seconds)),
                    pressure_result=pressure,
                )

        with self._lock:
            if seat_id in self._active_by_seat:
                return AllocationResult(
                    ok=False,
                    admitted=False,
                    action="deny",
                    reason="seat_already_allocated",
                    retry_after_seconds=0.0,
                    pressure_result=pressure,
                )

            if requested_desktop_index is not None:
                if requested_desktop_index in self._active_by_index:
                    return AllocationResult(
                        ok=False,
                        admitted=False,
                        action="deny",
                        reason="desktop_already_allocated",
                        retry_after_seconds=0.0,
                        pressure_result=pressure,
                    )
                desktop_index = requested_desktop_index
            else:
                desktop_index = self._next_available_index_locked()

            hdesk_uri = f"hdesk://desktop-{desktop_index}"
            epoch = self._next_epoch_locked()
            lease_token = uuid.uuid4().hex
            now = float(self._clock())
            pending_id = f"allocating-{desktop_index}-{lease_token[:8]}"
            pending = DesktopAllocation(
                desktop_id=pending_id,
                desktop_index=desktop_index,
                hdesk_uri=hdesk_uri,
                seat_id=seat_id,
                agent_id=agent_id,
                lease_token=lease_token,
                epoch=epoch,
                state=DesktopState.ALLOCATING,
                backend_kind=self._backend.backend_kind,
                os_desktop_created=False,
                created_at=now,
                updated_at=now,
            )

            try:
                backend_result = self._backend.create_desktop(
                    desktop_index=desktop_index,
                    name=f"{self._workspace}-desktop-{desktop_index}",
                )
            except Exception as exc:  # noqa: BLE001
                failed = _replace_state(
                    pending,
                    DesktopState.FAILED,
                    updated_at=float(self._clock()),
                    error=str(exc),
                )
                self._allocations[failed.desktop_id] = failed
                return AllocationResult(
                    ok=False,
                    admitted=False,
                    action="error",
                    reason=str(exc),
                    retry_after_seconds=0.0,
                    allocation=failed,
                    pressure_result=pressure,
                )

            if backend_result.error is not None:
                failed_id = backend_result.desktop_id or pending_id
                failed = DesktopAllocation(
                    desktop_id=failed_id,
                    desktop_index=desktop_index,
                    hdesk_uri=hdesk_uri,
                    seat_id=seat_id,
                    agent_id=agent_id,
                    lease_token=lease_token,
                    epoch=epoch,
                    state=DesktopState.FAILED,
                    backend_kind=backend_result.backend_kind,
                    os_desktop_created=bool(backend_result.os_desktop_created),
                    created_at=now,
                    updated_at=float(self._clock()),
                    error=backend_result.error,
                )
                self._allocations[failed.desktop_id] = failed
                return AllocationResult(
                    ok=False,
                    admitted=False,
                    action="error",
                    reason=backend_result.error,
                    retry_after_seconds=0.0,
                    allocation=failed,
                    pressure_result=pressure,
                )

            bound = DesktopAllocation(
                desktop_id=backend_result.desktop_id,
                desktop_index=desktop_index,
                hdesk_uri=hdesk_uri,
                seat_id=seat_id,
                agent_id=agent_id,
                lease_token=lease_token,
                epoch=epoch,
                state=DesktopState.BOUND,
                backend_kind=backend_result.backend_kind,
                os_desktop_created=bool(backend_result.os_desktop_created),
                created_at=now,
                updated_at=float(self._clock()),
            )
            self._allocations[bound.desktop_id] = bound
            self._active_by_seat[seat_id] = bound.desktop_id
            self._active_by_index[desktop_index] = bound.desktop_id
            self._focus_telemetry.register_lease(
                desktop_id=bound.desktop_id,
                seat_id=bound.seat_id,
                desktop_index=bound.desktop_index,
                hdesk_uri=bound.hdesk_uri,
                epoch=bound.epoch,
                lease_token=bound.lease_token,
            )
            return AllocationResult(
                ok=True,
                admitted=True,
                action="admit",
                reason="allocated",
                retry_after_seconds=0.0,
                allocation=bound,
                pressure_result=pressure,
            )

    def activate(
        self,
        desktop_id: str,
        *,
        epoch: int | None = None,
        lease_token: str | None = None,
        foreground_window: str | None = None,
        foreground_desktop_index: int | None = None,
        foreground_desktop_uri: str | None = None,
    ) -> DesktopAllocation:
        """Transition a ``BOUND`` desktop allocation to ``ACTIVE``."""
        with self._lock:
            allocation = self._allocations.get(desktop_id)
            if allocation is None:
                raise ValueError(f"Unknown desktop_id: {desktop_id}")
            if epoch is not None and allocation.epoch != epoch:
                raise ValueError(
                    f"Stale epoch for {desktop_id}: expected {allocation.epoch}, got {epoch}"
                )
            if lease_token is not None and allocation.lease_token != lease_token:
                raise ValueError(f"Invalid lease_token for {desktop_id}")
            updated = _replace_state(
                allocation,
                DesktopState.ACTIVE,
                updated_at=float(self._clock()),
            )
            self._allocations[desktop_id] = updated
            self._focus_telemetry.mark_active(
                desktop_id,
                epoch=epoch,
                lease_token=lease_token,
                foreground_window=foreground_window,
                foreground_desktop_index=foreground_desktop_index,
                foreground_desktop_uri=foreground_desktop_uri,
            )
            return updated

    def release(
        self,
        desktop_id: str,
        *,
        epoch: int | None = None,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently release a desktop allocation and destroy backend state."""
        with self._lock:
            allocation = self._allocations.get(desktop_id)
            if allocation is None:
                return {
                    "ok": True,
                    "already_released": True,
                    "desktop_id": desktop_id,
                    "state": "unknown",
                }
            if allocation.state == DesktopState.RELEASED:
                return {
                    "ok": True,
                    "already_released": True,
                    "desktop_id": desktop_id,
                    "state": allocation.state.value,
                }
            if epoch is not None and allocation.epoch != epoch:
                return {
                    "ok": False,
                    "reason": "stale_epoch",
                    "desktop_id": desktop_id,
                }
            if lease_token is not None and allocation.lease_token != lease_token:
                return {
                    "ok": False,
                    "reason": "invalid_lease_token",
                    "desktop_id": desktop_id,
                }

            now = float(self._clock())
            releasing = _replace_state(
                allocation,
                DesktopState.RELEASING,
                updated_at=now,
            )
            self._allocations[desktop_id] = releasing

            try:
                self._backend.destroy_desktop(desktop_id)
            except Exception as exc:  # noqa: BLE001
                failed = _replace_state(
                    releasing,
                    DesktopState.FAILED,
                    updated_at=float(self._clock()),
                    error=str(exc),
                )
                self._allocations[desktop_id] = failed
                self._active_by_seat.pop(allocation.seat_id, None)
                self._active_by_index.pop(allocation.desktop_index, None)
                receipt = self._focus_telemetry.finalize_lease(
                    desktop_id, final_state="failed"
                )
                return {
                    "ok": False,
                    "already_released": False,
                    "desktop_id": desktop_id,
                    "state": failed.state.value,
                    "error": str(exc),
                    "focus_isolation_receipt": receipt.to_dict(),
                }

            done_at = float(self._clock())
            released = _replace_state(
                releasing,
                DesktopState.RELEASED,
                updated_at=done_at,
                released_at=done_at,
            )
            self._allocations[desktop_id] = released
            self._active_by_seat.pop(allocation.seat_id, None)
            self._active_by_index.pop(allocation.desktop_index, None)
            receipt = self._focus_telemetry.finalize_lease(
                desktop_id, final_state="released"
            )
            return {
                "ok": True,
                "already_released": False,
                "desktop_id": desktop_id,
                "state": released.state.value,
                "focus_isolation_receipt": receipt.to_dict(),
            }

    def release_by_seat(self, seat_id: str) -> dict[str, Any]:
        """Release the active desktop allocation owned by ``seat_id``."""
        with self._lock:
            desktop_id = self._active_by_seat.get(seat_id)
        if desktop_id is None:
            return {
                "ok": True,
                "already_released": True,
                "seat_id": seat_id,
                "desktop_id": None,
            }
        result = self.release(desktop_id)
        result["seat_id"] = seat_id
        return result

    def find_orphans(
        self, active_seat_ids: set[str] | frozenset[str]
    ) -> tuple[DesktopAllocation, ...]:
        """Return live allocations whose ``seat_id`` is not in ``active_seat_ids``."""
        with self._lock:
            return tuple(
                alloc
                for alloc in self._allocations.values()
                if self._is_live(alloc) and alloc.seat_id not in active_seat_ids
            )

    def reap_orphans(
        self, active_seat_ids: set[str] | frozenset[str]
    ) -> dict[str, Any]:
        """Release all live allocations not belonging to ``active_seat_ids``."""
        orphans = self.find_orphans(active_seat_ids)
        released: list[str] = []
        failed: list[dict[str, Any]] = []
        for alloc in orphans:
            result = self.release(alloc.desktop_id)
            if result.get("ok"):
                released.append(alloc.desktop_id)
            else:
                failed.append(result)
        return {
            "ok": not failed,
            "reaped_count": len(released),
            "released_desktop_ids": released,
            "failed": failed,
        }

    def teardown_all(self) -> dict[str, Any]:
        """Release all currently live desktop allocations."""
        with self._lock:
            live_ids = [
                alloc.desktop_id
                for alloc in self._allocations.values()
                if self._is_live(alloc)
            ]
        released: list[str] = []
        failed: list[dict[str, Any]] = []
        for desktop_id in live_ids:
            result = self.release(desktop_id)
            if result.get("ok"):
                released.append(desktop_id)
            else:
                failed.append(result)
        return {
            "ok": not failed,
            "released_count": len(released),
            "released_desktop_ids": released,
            "failed": failed,
        }

    def get_allocation(self, desktop_id: str) -> DesktopAllocation | None:
        """Return the allocation record for ``desktop_id``, if present."""
        with self._lock:
            return self._allocations.get(desktop_id)

    def active_allocations(self) -> tuple[DesktopAllocation, ...]:
        """Return all currently live allocations."""
        with self._lock:
            return tuple(
                alloc for alloc in self._allocations.values() if self._is_live(alloc)
            )

    def record_focus_observation(
        self,
        *,
        desktop_id: str,
        foreground_window: str | None,
        foreground_desktop_index: int | None = None,
        foreground_desktop_uri: str | None = None,
        timestamp: float | None = None,
        epoch: int | None = None,
        lease_token: str | None = None,
    ) -> FocusObservationResult:
        """Record a foreground focus observation for ``desktop_id``."""
        return self._focus_telemetry.record_observation(
            desktop_id=desktop_id,
            foreground_window=foreground_window,
            foreground_desktop_index=foreground_desktop_index,
            foreground_desktop_uri=foreground_desktop_uri,
            timestamp=timestamp,
            epoch=epoch,
            lease_token=lease_token,
        )

    def get_focus_isolation_receipt(
        self, desktop_id: str
    ) -> FocusIsolationReceipt | None:
        """Return the focus-isolation receipt for ``desktop_id``, if present."""
        return self._focus_telemetry.get_receipt(desktop_id)

    def focus_isolation_summary(self) -> dict[str, Any]:
        """Return the aggregate focus-isolation summary across all leases."""
        return self._focus_telemetry.summary()

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-compatible snapshot of allocator state."""
        with self._lock:
            active = [
                alloc.to_dict()
                for alloc in self._allocations.values()
                if self._is_live(alloc)
            ]
            return {
                "workspace": self._workspace,
                "backend_kind": self._backend.backend_kind,
                "epoch_counter": self._epoch_counter,
                "active_count": len(active),
                "total_count": len(self._allocations),
                "active_allocations": active,
                "focus_isolation": self._focus_telemetry.summary(),
            }

    def run_hdesk_scaling_proof(
        self,
        requested_seats: int,
        **kwargs: Any,
    ) -> Any:
        """Run the hidden-desktop scaling and leak-zero proof against this allocator."""
        from fractalpus.desktop_pool.live_hdesk_scaling_proof import (
            run_live_hdesk_scaling_proof,
        )

        return run_live_hdesk_scaling_proof(
            requested_seats=requested_seats,
            allocator=self,
            **kwargs,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.teardown_all()
