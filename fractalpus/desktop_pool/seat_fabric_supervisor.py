"""Live Seat-Fabric Lifecycle Supervisor for Desktop Pool.

Coordinates ``ChromeProfilePool`` leases, RAM/CPU/429 backpressure admission,
crash-safe teardown, Tier-B pause preservation, and dirty-tile invalidation
broadcasts across concurrent seats via ``DesktopPoolFabricSyncBridge``.

Pure Python 3.11+ stdlib with ``threading.RLock`` synchronization and zero
invented static concurrency caps (admission is governed strictly by live
resource backpressure signals).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.chrome_profile_pool import (
    HARDWARE_INPUT_POLICY,
    ChromeProfilePool,
)
from fractalpus.desktop_pool.fabric_sync_bridge import (
    DesktopPoolFabricSyncBridge,
)
from fractalpus.desktop_pool.human_yield_motion_verifier import (
    HumanYieldEvent,
    HumanYieldMotionVerdict,
    MotionEnvelopeConfig,
    MotionSample,
    verify_human_yield_and_motion,
)
from fractalpus.desktop_pool.zorder_collision_arbiter import (
    ArbitrationVerdict,
    SeatWindowState,
    ZOrderCollisionArbiter,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AdmissionDecision",
    "BackpressureSignal",
    "DirtyTileBroadcastReceipt",
    "SeatFabricSupervisor",
    "SeatLeaseRecord",
    "SupervisorSnapshot",
]


def _validate_ratio(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite float in [0.0, 1.0]")  # noqa: TRY004
    resolved = float(value)
    if not math.isfinite(resolved) or resolved < 0.0 or resolved > 1.0:
        raise ValueError(f"{name} must be in [0.0, 1.0], got {value!r}")
    return resolved


def _validate_non_negative(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite non-negative float")  # noqa: TRY004
    resolved = float(value)
    if not math.isfinite(resolved) or resolved < 0.0:
        raise ValueError(f"{name} must be a finite non-negative float, got {value!r}")
    return resolved


@dataclass(frozen=True)
class BackpressureSignal:
    """Real resource/provider backpressure reading used for seat admission."""

    ram_used_ratio: float = 0.0
    cpu_used_ratio: float = 0.0
    http_429_active: bool = False
    retry_after_seconds: float = 0.0
    provider: str | None = None
    source: str = "live_probe"

    def __post_init__(self) -> None:
        _validate_ratio(self.ram_used_ratio, "ram_used_ratio")
        _validate_ratio(self.cpu_used_ratio, "cpu_used_ratio")
        _validate_non_negative(self.retry_after_seconds, "retry_after_seconds")

    def to_dict(self) -> dict[str, Any]:
        return {
            "ram_used_ratio": self.ram_used_ratio,
            "cpu_used_ratio": self.cpu_used_ratio,
            "http_429_active": self.http_429_active,
            "retry_after_seconds": self.retry_after_seconds,
            "provider": self.provider,
            "source": self.source,
        }


@dataclass(frozen=True)
class AdmissionDecision:
    """Structured admission decision driven solely by real backpressure."""

    admitted: bool
    action: str
    reason: str
    retry_after_seconds: float
    signal: BackpressureSignal

    def to_dict(self) -> dict[str, Any]:
        return {
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "retry_after_seconds": self.retry_after_seconds,
            "signal": self.signal.to_dict(),
        }


@dataclass(frozen=True)
class SeatLeaseRecord:
    """Tracked lifecycle record for one supervised desktop-pool seat."""

    seat_id: str
    agent_id: str
    lease_id: str
    profile_dir: str
    status: str
    acquired_at: float
    updated_at: float
    owner_pid: int | None = None
    expires_at: float | None = None
    tier_b_paused: bool = False
    last_invalidation_seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "agent_id": self.agent_id,
            "lease_id": self.lease_id,
            "profile_dir": self.profile_dir,
            "status": self.status,
            "acquired_at": self.acquired_at,
            "updated_at": self.updated_at,
            "owner_pid": self.owner_pid,
            "expires_at": self.expires_at,
            "tier_b_paused": self.tier_b_paused,
            "last_invalidation_seq": self.last_invalidation_seq,
        }


@dataclass(frozen=True)
class DirtyTileBroadcastReceipt:
    """Receipt emitted when dirty tiles are invalidated and broadcast to seats."""

    sequence: int
    source_op: str
    reason: str
    invalidated_box_ids: tuple[str, ...]
    dirty_tiles: tuple[tuple[int, int], ...]
    remaining_box_count: int
    notified_seat_ids: tuple[str, ...]
    timestamp: float
    failed_seat_ids: tuple[str, ...] = ()
    listener_errors: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "source_op": self.source_op,
            "reason": self.reason,
            "invalidated_box_ids": list(self.invalidated_box_ids),
            "dirty_tiles": [list(t) for t in self.dirty_tiles],
            "remaining_box_count": self.remaining_box_count,
            "notified_seat_ids": list(self.notified_seat_ids),
            "failed_seat_ids": list(self.failed_seat_ids),
            "listener_errors": dict(self.listener_errors),
            "timestamp": self.timestamp,
        }


@dataclass(frozen=True)
class SupervisorSnapshot:
    """Point-in-time snapshot of supervised seats and broadcast counters."""

    active_seat_count: int
    paused_tier_b_seat_count: int
    invalidation_seq: int
    broadcast_count: int
    admitted_admissions: int
    throttled_admissions: int
    reaped_count: int
    teardown_count: int
    seats: tuple[SeatLeaseRecord, ...]
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_seat_count": self.active_seat_count,
            "paused_tier_b_seat_count": self.paused_tier_b_seat_count,
            "invalidation_seq": self.invalidation_seq,
            "broadcast_count": self.broadcast_count,
            "admitted_admissions": self.admitted_admissions,
            "throttled_admissions": self.throttled_admissions,
            "reaped_count": self.reaped_count,
            "teardown_count": self.teardown_count,
            "seats": [seat.to_dict() for seat in self.seats],
            "timestamp": self.timestamp,
        }


class SeatFabricSupervisor:
    """Coordinates Chrome profile leases, backpressure, teardown, and dirty-tile broadcasts."""

    def __init__(
        self,
        *,
        profile_pool: ChromeProfilePool | None = None,
        fabric_bridge: DesktopPoolFabricSyncBridge | None = None,
        ram_pressure_threshold: float = 0.90,
        cpu_pressure_threshold: float = 0.92,
        default_retry_after_seconds: float = 5.0,
        clock: Callable[[], float] = time.time,
        backpressure_probe: Callable[[], BackpressureSignal] | None = None,
        pid_alive_fn: Callable[[int], bool] | None = None,
        motion_envelope_config: MotionEnvelopeConfig | None = None,
        zorder_arbiter: ZOrderCollisionArbiter | None = None,
    ) -> None:
        self._clock = clock
        self._profile_pool = (
            profile_pool
            if profile_pool is not None
            else ChromeProfilePool(clock=clock, pid_alive_fn=pid_alive_fn)
        )
        self._fabric_bridge = (
            fabric_bridge if fabric_bridge is not None else DesktopPoolFabricSyncBridge()
        )
        self._ram_pressure_threshold = _validate_ratio(
            ram_pressure_threshold, "ram_pressure_threshold"
        )
        self._cpu_pressure_threshold = _validate_ratio(
            cpu_pressure_threshold, "cpu_pressure_threshold"
        )
        self._default_retry_after_seconds = _validate_non_negative(
            default_retry_after_seconds, "default_retry_after_seconds"
        )
        self._backpressure_probe = backpressure_probe
        self._pid_alive_fn = pid_alive_fn
        self._motion_envelope_config = (
            motion_envelope_config
            if motion_envelope_config is not None
            else MotionEnvelopeConfig()
        )
        self._zorder_arbiter = (
            zorder_arbiter if zorder_arbiter is not None else ZOrderCollisionArbiter()
        )

        self._lock = threading.RLock()
        self._seats: dict[str, SeatLeaseRecord] = {}
        self._listeners: dict[str, Callable[[DirtyTileBroadcastReceipt], Any]] = {}
        self._invalidation_log: list[DirtyTileBroadcastReceipt] = []
        self._yield_motion_verdicts: list[HumanYieldMotionVerdict] = []
        self._invalidation_seq = 0
        self._broadcast_count = 0
        self._admitted_admissions = 0
        self._throttled_admissions = 0
        self._reaped_count = 0
        self._teardown_count = 0

    @property
    def profile_pool(self) -> ChromeProfilePool:
        return self._profile_pool

    @property
    def fabric_bridge(self) -> DesktopPoolFabricSyncBridge:
        return self._fabric_bridge

    @property
    def zorder_arbiter(self) -> ZOrderCollisionArbiter:
        return self._zorder_arbiter

    def _now(self) -> float:
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock returned non-finite timestamp")
        return now

    def evaluate_admission(
        self,
        signal: BackpressureSignal | None = None,
    ) -> AdmissionDecision:
        """Evaluate whether a new seat may be admitted under current backpressure."""
        resolved = (
            signal
            if signal is not None
            else (self._backpressure_probe() if self._backpressure_probe is not None else BackpressureSignal())
        )
        if resolved.http_429_active:
            retry_after = max(resolved.retry_after_seconds, self._default_retry_after_seconds)
            return AdmissionDecision(
                admitted=False,
                action="throttle",
                reason="http_429_backpressure",
                retry_after_seconds=retry_after,
                signal=resolved,
            )
        if resolved.ram_used_ratio >= self._ram_pressure_threshold:
            retry_after = max(resolved.retry_after_seconds, self._default_retry_after_seconds)
            return AdmissionDecision(
                admitted=False,
                action="hold",
                reason="ram_pressure",
                retry_after_seconds=retry_after,
                signal=resolved,
            )
        if resolved.cpu_used_ratio >= self._cpu_pressure_threshold:
            retry_after = max(resolved.retry_after_seconds, self._default_retry_after_seconds)
            return AdmissionDecision(
                admitted=False,
                action="hold",
                reason="cpu_pressure",
                retry_after_seconds=retry_after,
                signal=resolved,
            )
        return AdmissionDecision(
            admitted=True,
            action="admit",
            reason="headroom_healthy",
            retry_after_seconds=0.0,
            signal=resolved,
        )

    def acquire_seat(
        self,
        seat_id: str,
        agent_id: str | None = None,
        *,
        input_driver: str = HARDWARE_INPUT_POLICY,
        requested_profile_dir: Path | str | None = None,
        provider: str | None = None,
        owner_pid: int | None = None,
        lease_ttl_seconds: float | None = None,
        cleanup_temp_dir: bool = True,
        backpressure: BackpressureSignal | None = None,
    ) -> tuple[AdmissionDecision, SeatLeaseRecord | None]:
        """Acquire a supervised seat lease when backpressure permits."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
        clean_seat_id = seat_id.strip()
        clean_agent_id = (agent_id or clean_seat_id).strip()

        decision = self.evaluate_admission(backpressure)
        if not decision.admitted:
            with self._lock:
                self._throttled_admissions += 1
            return decision, None

        with self._lock:
            existing = self._seats.get(clean_seat_id)
            if existing is not None:
                return decision, existing

        pool_res = self._profile_pool.acquire_profile(
            clean_agent_id,
            input_driver=input_driver,
            requested_profile_dir=requested_profile_dir,
            provider=provider or decision.signal.provider,
            owner_pid=owner_pid,
            lease_ttl_seconds=lease_ttl_seconds,
            cleanup_temp_dir=cleanup_temp_dir,
        )
        if not pool_res.admitted or pool_res.lease is None:
            pool_decision = AdmissionDecision(
                admitted=False,
                action=pool_res.action,
                reason=pool_res.reason,
                retry_after_seconds=pool_res.retry_after_seconds,
                signal=decision.signal,
            )
            with self._lock:
                self._throttled_admissions += 1
            return pool_decision, None

        lease = pool_res.lease
        with self._lock:
            record = SeatLeaseRecord(
                seat_id=clean_seat_id,
                agent_id=lease.agent_id,
                lease_id=lease.lease_id,
                profile_dir=lease.profile_dir,
                status=lease.status,
                acquired_at=lease.acquired_at,
                updated_at=lease.updated_at,
                owner_pid=lease.owner_pid,
                expires_at=lease.expires_at,
                tier_b_paused=(lease.status == "paused_tier_b"),
                last_invalidation_seq=self._invalidation_seq,
            )
            self._seats[clean_seat_id] = record
            self._admitted_admissions += 1
            return decision, record

    def register_invalidation_listener(
        self,
        seat_id: str,
        callback: Callable[[DirtyTileBroadcastReceipt], Any],
    ) -> None:
        """Register a callback to receive dirty-tile invalidation broadcasts."""
        if not isinstance(seat_id, str) or not seat_id.strip():
            raise ValueError(f"seat_id must be a non-empty string, got {seat_id!r}")
        if not callable(callback):
            raise ValueError("callback must be callable")  # noqa: TRY004
        with self._lock:
            self._listeners[seat_id.strip()] = callback

    def unregister_invalidation_listener(self, seat_id: str) -> None:
        """Remove a previously registered invalidation listener."""
        with self._lock:
            self._listeners.pop(seat_id.strip(), None)

    def _emit_broadcast(
        self,
        *,
        source_op: str,
        reason: str,
        invalidated_box_ids: tuple[str, ...],
        dirty_tiles: tuple[tuple[int, int], ...],
        remaining_box_count: int,
    ) -> DirtyTileBroadcastReceipt:
        with self._lock:
            self._invalidation_seq += 1
            seq = self._invalidation_seq
            self._broadcast_count += 1
            listeners_snapshot = list(self._listeners.items())
            now = self._now()
            receipt = DirtyTileBroadcastReceipt(
                sequence=seq,
                source_op=source_op,
                reason=reason,
                invalidated_box_ids=invalidated_box_ids,
                dirty_tiles=dirty_tiles,
                remaining_box_count=remaining_box_count,
                notified_seat_ids=(),
                timestamp=now,
            )
            self._invalidation_log.append(receipt)
            for seat_id, rec in list(self._seats.items()):
                self._seats[seat_id] = SeatLeaseRecord(
                    seat_id=rec.seat_id,
                    agent_id=rec.agent_id,
                    lease_id=rec.lease_id,
                    profile_dir=rec.profile_dir,
                    status=rec.status,
                    acquired_at=rec.acquired_at,
                    updated_at=rec.updated_at,
                    owner_pid=rec.owner_pid,
                    expires_at=rec.expires_at,
                    tier_b_paused=rec.tier_b_paused,
                    last_invalidation_seq=seq,
                )

        notified_ok: list[str] = []
        failed_ids: list[str] = []
        listener_errors: list[tuple[str, str]] = []
        for sid, cb in listeners_snapshot:
            try:
                cb(receipt)
            except Exception as exc:  # noqa: BLE001
                failed_ids.append(sid)
                listener_errors.append((sid, f"{type(exc).__name__}: {exc}"))
                logger.warning(
                    "Dirty-tile broadcast listener failed for seat %s (seq=%s): %s",
                    sid,
                    seq,
                    exc,
                )
            else:
                notified_ok.append(sid)

        final_receipt = DirtyTileBroadcastReceipt(
            sequence=seq,
            source_op=source_op,
            reason=reason,
            invalidated_box_ids=invalidated_box_ids,
            dirty_tiles=dirty_tiles,
            remaining_box_count=remaining_box_count,
            notified_seat_ids=tuple(notified_ok),
            timestamp=now,
            failed_seat_ids=tuple(failed_ids),
            listener_errors=tuple(listener_errors),
        )
        with self._lock:
            for idx in range(len(self._invalidation_log) - 1, -1, -1):
                if self._invalidation_log[idx].sequence == seq:
                    self._invalidation_log[idx] = final_receipt
                    break
        return final_receipt

    def broadcast_invalidation(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        *,
        reason: str = "region_mutation",
    ) -> DirtyTileBroadcastReceipt:
        """Invalidate a dirty region on the shared bridge and broadcast to all listeners."""
        inv = self._fabric_bridge.invalidate_dirty_tiles(
            x,
            y,
            width,
            height,
            reason=reason,
        )
        return self._emit_broadcast(
            source_op="invalidate_region",
            reason=reason,
            invalidated_box_ids=tuple(inv.invalidated_box_ids),
            dirty_tiles=tuple(getattr(inv, "dirty_tiles", ())),
            remaining_box_count=int(inv.remaining_box_count),
        )

    def broadcast_frame_diff(
        self,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
        frame_id: str | None = None,
    ) -> DirtyTileBroadcastReceipt:
        """Apply a frame diff on the shared bridge and broadcast dirty-tile invalidations."""
        diff = self._fabric_bridge.apply_frame_diff(
            frame_bytes,
            width,
            height,
            channels=channels,
            frame_id=frame_id,
        )
        return self._emit_broadcast(
            source_op="frame_diff",
            reason=f"frame_diff:{frame_id}" if frame_id else "frame_diff",
            invalidated_box_ids=tuple(diff.invalidated_box_ids),
            dirty_tiles=tuple(diff.dirty_tiles),
            remaining_box_count=int(diff.preserved_box_count),
        )

    def pull_invalidation_events(
        self,
        seat_id: str,
        *,
        since_seq: int = 0,
    ) -> list[DirtyTileBroadcastReceipt]:
        """Return broadcast receipts with sequence greater than ``since_seq``."""
        _ = seat_id
        with self._lock:
            return [r for r in self._invalidation_log if r.sequence > since_seq]

    def pause_seat_for_tier_b(
        self,
        seat_id: str,
        *,
        reason: str,
        category: str = "manual",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a Tier-B pause flag for a seat so health sweeps never reap it."""
        with self._lock:
            rec = self._seats.get(seat_id)
            if rec is None:
                return {"ok": False, "error": "seat_not_found"}
        res = self._profile_pool.pause_for_tier_b(
            rec.lease_id,
            reason=reason,
            category=category,
            details=details,
        )
        if res.get("ok"):
            now = self._now()
            with self._lock:
                if seat_id in self._seats:
                    current = self._seats[seat_id]
                    self._seats[seat_id] = SeatLeaseRecord(
                        seat_id=current.seat_id,
                        agent_id=current.agent_id,
                        lease_id=current.lease_id,
                        profile_dir=current.profile_dir,
                        status="paused_tier_b",
                        acquired_at=current.acquired_at,
                        updated_at=now,
                        owner_pid=current.owner_pid,
                        expires_at=current.expires_at,
                        tier_b_paused=True,
                        last_invalidation_seq=current.last_invalidation_seq,
                    )
        return res

    def resume_seat_from_tier_b(self, seat_id: str) -> dict[str, Any]:
        """Clear a seat's Tier-B pause flag and return it to active status."""
        with self._lock:
            rec = self._seats.get(seat_id)
            if rec is None:
                return {"ok": False, "error": "seat_not_found"}
        res = self._profile_pool.resume_from_tier_b(rec.lease_id)
        if res.get("ok"):
            now = self._now()
            with self._lock:
                if seat_id in self._seats:
                    current = self._seats[seat_id]
                    self._seats[seat_id] = SeatLeaseRecord(
                        seat_id=current.seat_id,
                        agent_id=current.agent_id,
                        lease_id=current.lease_id,
                        profile_dir=current.profile_dir,
                        status="active",
                        acquired_at=current.acquired_at,
                        updated_at=now,
                        owner_pid=current.owner_pid,
                        expires_at=current.expires_at,
                        tier_b_paused=False,
                        last_invalidation_seq=current.last_invalidation_seq,
                    )
        return res

    def release_seat(self, seat_id: str, *, force_cleanup: bool = False) -> dict[str, Any]:
        """Idempotently release a seat lease and unregister its listener."""
        with self._lock:
            rec = self._seats.pop(seat_id, None)
            self._listeners.pop(seat_id, None)
            self._zorder_arbiter.remove_window(seat_id)
        if rec is None:
            return {"ok": True, "released": False, "seat_id": seat_id}
        try:
            pool_res = self._profile_pool.release_profile(
                rec.lease_id,
                force_cleanup=force_cleanup,
            )
            return {
                "ok": True,
                "released": bool(pool_res.get("released", False)),
                "seat_id": seat_id,
                "lease_id": rec.lease_id,
            }
        finally:
            with self._lock:
                self._teardown_count += 1

    def reap_stale(self, *, now: float | None = None) -> dict[str, Any]:
        """Reap expired or dead-PID seats while preserving Tier-B paused seats."""
        current_now = self._now() if now is None else float(now)
        stale_seat_ids: list[str] = []
        preserved_paused: list[str] = []
        with self._lock:
            for seat_id, rec in self._seats.items():
                paused_on_disk = (
                    rec.tier_b_paused
                    or self._profile_pool.load_tier_b_pause_state(rec.lease_id) is not None
                )
                if paused_on_disk:
                    preserved_paused.append(seat_id)
                    continue
                expired = rec.expires_at is not None and current_now >= rec.expires_at
                dead_pid = (
                    rec.owner_pid is not None
                    and self._pid_alive_fn is not None
                    and not self._pid_alive_fn(rec.owner_pid)
                )
                if expired or dead_pid:
                    stale_seat_ids.append(seat_id)

        reaped_ids: list[str] = []
        for seat_id in stale_seat_ids:
            res = self.release_seat(seat_id)
            if res.get("released"):
                reaped_ids.append(seat_id)
        with self._lock:
            self._reaped_count += len(reaped_ids)
            return {
                "ok": True,
                "reaped_count": len(reaped_ids),
                "reaped_seat_ids": reaped_ids,
                "preserved_tier_b_seat_ids": preserved_paused,
                "active_seat_count": len(self._seats),
            }

    def teardown_all(self) -> dict[str, Any]:
        """Crash-safe idempotent teardown of all supervised seats and listeners."""
        with self._lock:
            seat_ids = list(self._seats.keys())
        released = 0
        try:
            for seat_id in seat_ids:
                res = self.release_seat(seat_id)
                if res.get("released"):
                    released += 1
        finally:
            with self._lock:
                self._seats.clear()
                self._listeners.clear()
                self._zorder_arbiter.clear()
            self._profile_pool.teardown_all()
        return {
            "ok": True,
            "released_count": released,
            "active_seat_count": 0,
        }

    def verify_seat_human_yield_motion(
        self,
        seat_id: str,
        event: HumanYieldEvent,
        motion_samples: Sequence[MotionSample],
        *,
        config: MotionEnvelopeConfig | None = None,
    ) -> HumanYieldMotionVerdict:
        """Verify <16ms human-input-yield and hardware motion envelope for a seat."""
        clean_seat_id = seat_id.strip() if isinstance(seat_id, str) else ""
        bound_event = (
            event
            if event.seat_id == clean_seat_id
            else HumanYieldEvent(
                human_input_ts_ms=event.human_input_ts_ms,
                agent_yield_ts_ms=event.agent_yield_ts_ms,
                seat_id=clean_seat_id,
                input_origin=event.input_origin,
                source_driver=event.source_driver,
                yielded=event.yielded,
            )
        )
        verdict = verify_human_yield_and_motion(
            bound_event,
            motion_samples,
            config=config if config is not None else self._motion_envelope_config,
        )
        with self._lock:
            self._yield_motion_verdicts.append(verdict)
        return verdict

    def recent_yield_motion_verdicts(
        self,
        seat_id: str | None = None,
    ) -> tuple[HumanYieldMotionVerdict, ...]:
        """Return recorded human-yield/motion verdicts, optionally filtered by seat_id."""
        with self._lock:
            if seat_id is None:
                return tuple(self._yield_motion_verdicts)
            clean_seat_id = seat_id.strip()
            return tuple(v for v in self._yield_motion_verdicts if v.seat_id == clean_seat_id)

    def register_seat_window(self, state: SeatWindowState) -> SeatWindowState:
        """Register or update a seat's window geometry and z-order state."""
        return self._zorder_arbiter.register_window(state)

    def remove_seat_window(self, seat_id: str) -> bool:
        """Remove a seat's tracked window state from the z-order arbiter."""
        return self._zorder_arbiter.remove_window(seat_id)

    def arbitrate_seat_input_dispatch(
        self,
        seat_id: str,
        *,
        require_foreground: bool = True,
        foreground_owner: str | None = None,
        receipt_path: Path | str | None = None,
        timestamp_ms: float | None = None,
    ) -> ArbitrationVerdict:
        """Arbitrate pre-dispatch focus and z-order safety for a seat."""
        return self._zorder_arbiter.arbitrate_dispatch(
            seat_id,
            require_foreground=require_foreground,
            foreground_owner=foreground_owner,
            receipt_path=receipt_path,
            timestamp_ms=timestamp_ms,
        )

    def recent_zorder_verdicts(
        self,
        seat_id: str | None = None,
    ) -> tuple[ArbitrationVerdict, ...]:
        """Return recorded z-order/focus arbitration verdicts."""
        return self._zorder_arbiter.recent_verdicts(seat_id=seat_id)

    def snapshot(self) -> SupervisorSnapshot:
        """Return a point-in-time snapshot of supervisor state."""
        with self._lock:
            seats = tuple(self._seats.values())
            paused_count = sum(1 for s in seats if s.tier_b_paused)
            return SupervisorSnapshot(
                active_seat_count=len(seats),
                paused_tier_b_seat_count=paused_count,
                invalidation_seq=self._invalidation_seq,
                broadcast_count=self._broadcast_count,
                admitted_admissions=self._admitted_admissions,
                throttled_admissions=self._throttled_admissions,
                reaped_count=self._reaped_count,
                teardown_count=self._teardown_count,
                seats=seats,
                timestamp=self._now(),
            )
