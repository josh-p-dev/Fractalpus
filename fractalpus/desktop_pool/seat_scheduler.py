"""Disjoint Seat-Pool Scheduler & HDESK/Chrome-Profile Lease Coordinator.

Coordinates unbounded isolated virtual desktop (HDESK Desktops 2..N) and
private Chrome-profile seat leases across concurrent agents by combining:
  - Disjoint lease arbitration via ``fractalpus.bus.lease_broker_bridge``
  - Live OS RAM/CPU/GPU/VRAM and HTTP 429 Retry-After admission via
    ``fractalpus.runtime.headroom_broker.CrossProjectHeadroomBroker``
  - Hard Desktop-1 and user-default Chrome-profile non-interference invariants
  - Zero static integer seat caps (scales strictly with live headroom)
"""

from __future__ import annotations

import ctypes
import math
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.bus.lease_broker_bridge import arbitrate_leases, release_leases
from fractalpus.desktop_pool.multi_seat_lease_broker import (
    BrokerFairnessSnapshot,
    MultiSeatActionLeaseBroker,
)
from fractalpus.desktop_pool.native_lease_reap_bridge import reap_leases as _reap_leases
from fractalpus.desktop_pool.native_seat_sched_bridge import (
    score_and_admit_seat as _score_and_admit_seat_s0,
)
from fractalpus.desktop_pool.seat_backpressure_controller import (
    BackpressureDecision,
    SeatBackpressureController,
)
from fractalpus.desktop_pool.virtual_desktop_allocator import (
    DESKTOP_1_FORBIDDEN_INDEX,
    FIRST_ISOLATED_DESKTOP_INDEX,
    VirtualDesktopAllocator,
)
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    HeadroomBrokerDecision,
)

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
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _normalize_slash_path(raw: str) -> str:
    text = raw.strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/")


def _sanitize_slug(raw: str) -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", raw.strip()).strip("-._")
    return cleaned[:48] or "agent"


def _is_forbidden_hdesk(raw_uri: str) -> bool:
    norm = _normalize_slash_path(raw_uri).lower()
    if not norm or norm in _FORBIDDEN_HDESK_TOKENS:
        return True
    match = _HDESK_INDEX_RE.match(norm)
    if match is not None:
        return int(match.group(1)) < FIRST_ISOLATED_DESKTOP_INDEX
    return norm.endswith(("/default", "/desktop-1"))


def _parse_hdesk_index(raw_uri: str) -> int | None:
    norm = _normalize_slash_path(raw_uri).lower()
    match = _HDESK_INDEX_RE.match(norm)
    if match is None:
        return None
    return int(match.group(1))


def _is_valid_non_negative_finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) >= 0.0


def _is_valid_positive_finite(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) > 0.0


def _is_valid_positive_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _clamp_retry_after(value: Any) -> float:
    """Return a finite non-negative retry-after duration in seconds."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0.0:
        return 0.0
    return seconds


def _default_pid_alive(pid: int) -> bool:
    """Pure-stdlib cross-OS PID liveness probe with zero leaked handles or console popups."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        process_query_limited_info = 0x1000
        still_active = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_info, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _is_forbidden_chrome_profile(raw_path: str) -> bool:
    """Return True if ``raw_path`` targets a user default Chrome profile or unsafe traversal."""
    norm = _normalize_slash_path(raw_path)
    if not norm:
        return True
    parts = [segment.lower() for segment in norm.split("/") if segment]
    if not parts or ".." in parts:
        return True
    if parts == ["default"]:
        return True

    joined = "/".join(parts)
    if "user data/default" in joined:
        return True
    return joined.endswith(
        (
            "google/chrome/user data",
            "chrome/user data",
            "chromium/user data",
            "chromium/default",
            "google/chrome/default",
            "chrome/default",
        )
    )


@dataclass(frozen=True)
class SeatLease:
    """Immutable lease record for one isolated virtual desktop + Chrome profile seat."""

    seat_id: str
    agent_id: str
    desktop_index: int
    hdesk_uri: str
    chrome_profile_path: str
    lease_globs: tuple[str, ...]
    headroom_lease_id: str | None
    workspace: str
    acquired_at: float
    owner_pid: int | None = None
    expires_at: float | None = None
    wait_age_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "agent_id": self.agent_id,
            "desktop_index": self.desktop_index,
            "hdesk_uri": self.hdesk_uri,
            "chrome_profile_path": self.chrome_profile_path,
            "lease_globs": list(self.lease_globs),
            "headroom_lease_id": self.headroom_lease_id,
            "workspace": self.workspace,
            "acquired_at": self.acquired_at,
            "owner_pid": self.owner_pid,
            "expires_at": self.expires_at,
            "wait_age_seconds": self.wait_age_seconds,
        }


@dataclass(frozen=True)
class SeatAcquireResult:
    """Structured result of a seat acquisition attempt."""

    ok: bool
    admitted: bool
    action: str
    reason: str
    retry_after_seconds: float
    lease: SeatLease | None = None
    headroom_decision: HeadroomBrokerDecision | None = None
    conflicts: tuple[dict[str, str], ...] = ()
    lease_backend: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "admitted": self.admitted,
            "action": self.action,
            "reason": self.reason,
            "retry_after_seconds": self.retry_after_seconds,
            "lease": self.lease.to_dict() if self.lease is not None else None,
            "headroom_action": (
                self.headroom_decision.action
                if self.headroom_decision is not None
                else None
            ),
            "conflicts": [dict(c) for c in self.conflicts],
            "lease_backend": self.lease_backend,
        }


@dataclass(frozen=True)
class PoolSnapshot:
    """Point-in-time snapshot of the disjoint desktop seat pool."""

    active_seat_count: int
    active_desktop_indices: tuple[int, ...]
    active_agent_ids: tuple[str, ...]
    desktop_1_protected: bool
    profile_root: str
    workspace: str
    leases: tuple[SeatLease, ...]
    headroom_snapshot: dict[str, Any]
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_seat_count": self.active_seat_count,
            "active_desktop_indices": list(self.active_desktop_indices),
            "active_agent_ids": list(self.active_agent_ids),
            "desktop_1_protected": self.desktop_1_protected,
            "profile_root": self.profile_root,
            "workspace": self.workspace,
            "leases": [lease.to_dict() for lease in self.leases],
            "headroom_snapshot": dict(self.headroom_snapshot),
            "timestamp": self.timestamp,
        }


class SeatPoolScheduler:
    """Disjoint virtual-desktop (HDESK 2..N) & Chrome-profile seat lease coordinator.

    Concurrency is governed strictly by live OS headroom and shared 429
    Retry-After windows via ``CrossProjectHeadroomBroker``, with zero static
    seat caps.
    """

    def __init__(
        self,
        *,
        headroom_broker: CrossProjectHeadroomBroker | None = None,
        profile_root: Path | str | None = None,
        workspace: str = "desktop_pool",
        use_native_broker: bool = True,
        clock: Callable[[], float] = time.time,
        pid_alive_fn: Callable[[int], bool] | None = None,
        default_lease_ttl_seconds: float | None = None,
        virtual_desktop_allocator: VirtualDesktopAllocator | None = None,
        backpressure_controller: SeatBackpressureController | None = None,
        action_lease_broker: MultiSeatActionLeaseBroker | None = None,
    ) -> None:
        self._headroom_broker = (
            headroom_broker
            if headroom_broker is not None
            else CrossProjectHeadroomBroker(clock=clock)
        )
        default_root = Path(tempfile.gettempdir()) / "fractalpus_desktop_pool_profiles"
        self.profile_root = Path(profile_root) if profile_root is not None else default_root
        self.workspace = str(workspace or "desktop_pool")
        self._use_native_broker = bool(use_native_broker)
        self._clock = clock
        self._pid_alive_fn = pid_alive_fn if pid_alive_fn is not None else _default_pid_alive
        if default_lease_ttl_seconds is not None and not _is_valid_positive_finite(
            default_lease_ttl_seconds
        ):
            raise ValueError("default_lease_ttl_seconds must be a finite number > 0.0")
        self._default_lease_ttl_seconds = (
            float(default_lease_ttl_seconds) if default_lease_ttl_seconds is not None else None
        )
        self._virtual_desktop_allocator = virtual_desktop_allocator
        self._backpressure_controller = (
            backpressure_controller
            if backpressure_controller is not None
            else SeatBackpressureController(clock=clock)
        )
        self._action_lease_broker = (
            action_lease_broker
            if action_lease_broker is not None
            else MultiSeatActionLeaseBroker(clock=clock)
        )
        self._lock = threading.RLock()
        self._seats: dict[str, SeatLease] = {}
        self._active_broker_leases: list[dict[str, Any]] = []
        self._wait_queue: dict[str, tuple[float, int]] = {}
        self._wait_seq = 0
        self._reclaimed_dead_pid_count = 0
        self._reclaimed_expired_count = 0
        self._total_fairness_wait_seconds = 0.0
        self._max_fairness_wait_seconds = 0.0
        self._admitted_with_wait_count = 0

    def register_waiter(self, agent_id: str, *, wait_age_seconds: float = 0.0) -> float:
        """Register an agent in the FIFO/aging wait queue and return its effective wait age."""
        if not _is_valid_non_negative_finite(wait_age_seconds):
            raise ValueError("wait_age_seconds must be a finite number >= 0.0")
        if not isinstance(agent_id, str):
            return 0.0
        clean_agent = agent_id.strip()
        if not clean_agent:
            return 0.0
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock returned non-finite timestamp")
        explicit_age = float(wait_age_seconds)
        with self._lock:
            existing = self._wait_queue.get(clean_agent)
            if existing is None:
                self._wait_seq += 1
                enqueued_at = now - explicit_age
                self._wait_queue[clean_agent] = (enqueued_at, self._wait_seq)
                return explicit_age
            enqueued_at, seq = existing
            adjusted_enqueued_at = min(enqueued_at, now - explicit_age)
            self._wait_queue[clean_agent] = (adjusted_enqueued_at, seq)
            return max(0.0, now - adjusted_enqueued_at)

    def next_fair_waiter(self) -> str | None:
        """Return the highest-priority waiting agent using FIFO/wait-age fairness."""
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock returned non-finite timestamp")
        with self._lock:
            if not self._wait_queue:
                return None
            # Highest effective wait age first; tie-break deterministically by FIFO sequence, then agent_id.
            ranked = sorted(
                self._wait_queue.items(),
                key=lambda item: (-(now - item[1][0]), item[1][1], item[0]),
            )
            return ranked[0][0]

    def fairness_metrics(self) -> dict[str, Any]:
        """Return fairness aging and stale-lease reclamation counters."""
        now = float(self._clock())
        if not math.isfinite(now):
            raise ValueError("clock returned non-finite timestamp")
        with self._lock:
            waiting_ages = [max(0.0, now - enq) for enq, _ in self._wait_queue.values()]
            avg_wait = (
                self._total_fairness_wait_seconds / self._admitted_with_wait_count
                if self._admitted_with_wait_count > 0
                else 0.0
            )
            return {
                "waiting_agent_count": len(self._wait_queue),
                "max_current_wait_age_seconds": max(waiting_ages) if waiting_ages else 0.0,
                "next_fair_waiter": self.next_fair_waiter(),
                "admitted_with_wait_count": self._admitted_with_wait_count,
                "avg_admitted_wait_seconds": avg_wait,
                "max_admitted_wait_seconds": self._max_fairness_wait_seconds,
                "reclaimed_dead_pid_count": self._reclaimed_dead_pid_count,
                "reclaimed_expired_count": self._reclaimed_expired_count,
                "total_reclaimed_leases": (
                    self._reclaimed_dead_pid_count + self._reclaimed_expired_count
                ),
            }

    def reclaim_stale_leases(self, *, now: float | None = None) -> dict[str, Any]:
        """Automatically reclaim leases whose owner PID exited or whose TTL expired."""
        raw_now = self._clock() if now is None else now
        if isinstance(raw_now, bool) or not isinstance(raw_now, (int, float)):
            raise ValueError("now must be a finite number")  # noqa: TRY004
        current_now = float(raw_now)
        if not math.isfinite(current_now):
            raise ValueError("now must be a finite number")
        with self._lock:
            self._action_lease_broker.reap_expired(now=current_now)
            now_ms = int(current_now * 1000.0)
            reap_entries: list[dict[str, Any]] = []
            seats_by_id: dict[str, SeatLease] = {}
            for lease in self._seats.values():
                seats_by_id[lease.seat_id] = lease
                pid_alive = (
                    True
                    if lease.owner_pid is None
                    else bool(self._pid_alive_fn(lease.owner_pid))
                )
                expires_at_ms = (
                    now_ms + 1
                    if lease.expires_at is None
                    else int(lease.expires_at * 1000.0)
                )
                reap_entries.append(
                    {
                        "lease_id": lease.seat_id,
                        "holder_cid": lease.agent_id,
                        "pid": lease.owner_pid or 0,
                        "expires_at_ms": expires_at_ms,
                        "status": "active",
                        "pid_alive": pid_alive,
                    }
                )

            stale: list[tuple[SeatLease, str]] = []
            if reap_entries:
                reap_result = _reap_leases(now_ms, reap_entries)
                for item in reap_result.get("reap", ()):
                    seat_id = str(item.get("lease_id", ""))
                    lease = seats_by_id.get(seat_id)
                    if lease is None:
                        continue
                    raw_reason = str(item.get("reason", ""))
                    reason = (
                        "dead_pid" if raw_reason == "dead_pid" else "expired_lease"
                    )
                    stale.append((lease, reason))

            if not stale:
                return {
                    "ok": True,
                    "reclaimed_count": 0,
                    "reclaimed_dead_pid_count": 0,
                    "reclaimed_expired_count": 0,
                    "reclaimed_seat_ids": [],
                    "reasons": {},
                    "active_seat_count": len(self._seats),
                }

            reclaimed_ids: list[str] = []
            reasons: dict[str, str] = {}
            dead_count = 0
            expired_count = 0

            for lease, reason in stale:
                rel = release_leases(
                    active_leases=self._active_broker_leases,
                    holder_cid=lease.seat_id,
                    use_native=self._use_native_broker,
                )
                if rel.get("ok") and isinstance(rel.get("active_leases"), list):
                    self._active_broker_leases = list(rel["active_leases"])
                else:
                    self._active_broker_leases = [
                        entry
                        for entry in self._active_broker_leases
                        if entry.get("holder_cid") != lease.seat_id
                    ]
                if lease.headroom_lease_id is not None:
                    self._headroom_broker.release_lease(lease.headroom_lease_id)
                if self._virtual_desktop_allocator is not None:
                    self._virtual_desktop_allocator.release_by_seat(lease.seat_id)
                self._action_lease_broker.release_by_seat(lease.seat_id)
                self._seats.pop(lease.seat_id, None)
                reclaimed_ids.append(lease.seat_id)
                reasons[lease.seat_id] = reason
                if reason == "dead_pid":
                    dead_count += 1
                    self._reclaimed_dead_pid_count += 1
                else:
                    expired_count += 1
                    self._reclaimed_expired_count += 1

            return {
                "ok": True,
                "reclaimed_count": len(reclaimed_ids),
                "reclaimed_dead_pid_count": dead_count,
                "reclaimed_expired_count": expired_count,
                "reclaimed_seat_ids": reclaimed_ids,
                "reasons": reasons,
                "active_seat_count": len(self._seats),
            }

    def _allocate_desktop_index_locked(self) -> int:
        used = {lease.desktop_index for lease in self._seats.values()}
        candidate = FIRST_ISOLATED_DESKTOP_INDEX
        while candidate in used:
            candidate += 1
        return candidate

    def _build_isolated_profile_path(self, desktop_index: int, agent_id: str, seat_id: str) -> str:
        slug = _sanitize_slug(agent_id)
        leaf = f"desktop-{desktop_index:04d}-{slug}-{seat_id[:8]}"
        return _normalize_slash_path(str(self.profile_root / leaf))

    def acquire_seat(
        self,
        agent_id: str,
        *,
        requested_desktop_index: int | None = None,
        requested_hdesk_uri: str | None = None,
        requested_chrome_profile: str | None = None,
        provider: str | None = None,
        wait_age_seconds: float = 0.0,
        owner_pid: int | None = None,
        lease_ttl_seconds: float | None = None,
    ) -> SeatAcquireResult:
        """Acquire a disjoint HDESK (>= 2) + isolated Chrome-profile seat lease."""
        if not isinstance(agent_id, str) or not agent_id.strip():
            return SeatAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_agent_id",
                retry_after_seconds=0.0,
            )
        clean_agent = agent_id.strip()

        if not _is_valid_non_negative_finite(wait_age_seconds):
            return SeatAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_wait_age",
                retry_after_seconds=0.0,
            )
        if owner_pid is not None and not _is_valid_positive_int(owner_pid):
            return SeatAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_owner_pid",
                retry_after_seconds=0.0,
            )
        if lease_ttl_seconds is not None and not _is_valid_positive_finite(lease_ttl_seconds):
            return SeatAcquireResult(
                ok=False,
                admitted=False,
                action="reject",
                reason="invalid_lease_ttl",
                retry_after_seconds=0.0,
            )

        # 1. Hard Desktop-1 & default Chrome-profile non-interference checks
        if requested_desktop_index is not None:
            if isinstance(requested_desktop_index, bool) or not isinstance(
                requested_desktop_index, int
            ):
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="invalid_desktop_index",
                    retry_after_seconds=0.0,
                )
            if requested_desktop_index == DESKTOP_1_FORBIDDEN_INDEX:
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="desktop_1_forbidden",
                    retry_after_seconds=0.0,
                )
            if requested_desktop_index < FIRST_ISOLATED_DESKTOP_INDEX:
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="invalid_desktop_index",
                    retry_after_seconds=0.0,
                )

        if requested_hdesk_uri is not None:
            if not isinstance(requested_hdesk_uri, str) or _is_forbidden_hdesk(
                requested_hdesk_uri
            ):
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="desktop_1_forbidden",
                    retry_after_seconds=0.0,
                )
            parsed_idx = _parse_hdesk_index(requested_hdesk_uri)
            if (
                requested_desktop_index is not None
                and parsed_idx is not None
                and parsed_idx != requested_desktop_index
            ):
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="desktop_index_hdesk_mismatch",
                    retry_after_seconds=0.0,
                )

        if requested_chrome_profile is not None and (
            not isinstance(requested_chrome_profile, str)
            or _is_forbidden_chrome_profile(requested_chrome_profile)
        ):
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="default_chrome_profile_forbidden",
                    retry_after_seconds=0.0,
                )

        # 2. Reclaim dead-PID / expired leases before admission & arbitration
        self.reclaim_stale_leases()
        effective_wait_age = self.register_waiter(clean_agent, wait_age_seconds=wait_age_seconds)

        # 2.5. Elastic RAM/CPU/handle/latency backpressure admission check
        if self._backpressure_controller is not None:
            with self._lock:
                active_count = len(self._seats)
            bp_decision = self._backpressure_controller.evaluate(active_count)
            if not bp_decision.admitted:
                return SeatAcquireResult(
                    ok=True,
                    admitted=False,
                    action=bp_decision.action,
                    reason=f"backpressure:{bp_decision.reason}",
                    retry_after_seconds=_clamp_retry_after(
                        bp_decision.recommended_delay_seconds
                    ),
                )

        # 3. Live OS headroom + shared 429 Retry-After admission check
        decision = self._headroom_broker.request_admission(
            workspace=self.workspace,
            provider=provider,
            wait_age_seconds=effective_wait_age,
            acquire_lease=True,
        )
        if not decision.admitted:
            return SeatAcquireResult(
                ok=True,
                admitted=False,
                action=decision.action,
                reason=decision.reason,
                retry_after_seconds=_clamp_retry_after(decision.retry_after_seconds),
                headroom_decision=decision,
            )

        # 4. Disjoint HDESK + Chrome-profile lease arbitration via lease_broker_bridge
        with self._lock:
            seat_id = f"seat-{uuid.uuid4().hex[:12]}"
            if requested_desktop_index is not None:
                desktop_index = requested_desktop_index
            elif requested_hdesk_uri is not None:
                parsed = _parse_hdesk_index(requested_hdesk_uri)
                desktop_index = (
                    parsed if parsed is not None else self._allocate_desktop_index_locked()
                )
            else:
                desktop_index = self._allocate_desktop_index_locked()

            if desktop_index < FIRST_ISOLATED_DESKTOP_INDEX:
                if decision.lease_id is not None:
                    self._headroom_broker.release_lease(decision.lease_id)
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="desktop_1_forbidden",
                    retry_after_seconds=0.0,
                    headroom_decision=decision,
                )

            hdesk_uri = (
                _normalize_slash_path(requested_hdesk_uri)
                if requested_hdesk_uri is not None
                else f"hdesk://desktop-{desktop_index}"
            )
            profile_path = (
                _normalize_slash_path(requested_chrome_profile)
                if requested_chrome_profile is not None
                else self._build_isolated_profile_path(desktop_index, clean_agent, seat_id)
            )
            lease_globs = (hdesk_uri, f"{profile_path}/")

            arb = arbitrate_leases(
                active_leases=self._active_broker_leases,
                requested_leases=[{"holder_cid": seat_id, "globs": list(lease_globs)}],
                case_insensitive=True,
                use_native=self._use_native_broker,
            )
            backend = str(arb.get("backend", ""))
            conflicts = tuple(arb.get("conflicts", ()))

            if not arb.get("ok") or conflicts:
                if decision.lease_id is not None:
                    self._headroom_broker.release_lease(decision.lease_id)
                reason = str(arb.get("error") or "lease_conflict")
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason=reason,
                    retry_after_seconds=0.0,
                    headroom_decision=decision,
                    conflicts=conflicts,
                    lease_backend=backend,
                )

            if self._virtual_desktop_allocator is not None:
                vd_result = self._virtual_desktop_allocator.allocate(
                    seat_id=seat_id,
                    agent_id=clean_agent,
                    requested_desktop_index=desktop_index,
                    requested_hdesk_uri=hdesk_uri,
                )
                if not getattr(vd_result, "ok", False) or not getattr(
                    vd_result, "admitted", False
                ):
                    rel = release_leases(
                        active_leases=self._active_broker_leases,
                        holder_cid=seat_id,
                        use_native=self._use_native_broker,
                    )
                    if rel.get("ok") and isinstance(rel.get("active_leases"), list):
                        self._active_broker_leases = list(rel["active_leases"])
                    if decision.lease_id is not None:
                        self._headroom_broker.release_lease(decision.lease_id)
                    return SeatAcquireResult(
                        ok=bool(getattr(vd_result, "ok", False)),
                        admitted=False,
                        action=str(getattr(vd_result, "action", "reject")),
                        reason=str(getattr(vd_result, "reason", "virtual_desktop_denied")),
                        retry_after_seconds=_clamp_retry_after(
                            getattr(vd_result, "retry_after_seconds", 0.0)
                        ),
                        headroom_decision=decision,
                        lease_backend=backend,
                    )

            acquired_at = float(self._clock())
            if not math.isfinite(acquired_at):
                if decision.lease_id is not None:
                    self._headroom_broker.release_lease(decision.lease_id)
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action="reject",
                    reason="invalid_clock",
                    retry_after_seconds=0.0,
                    headroom_decision=decision,
                )
            effective_ttl = (
                float(lease_ttl_seconds)
                if lease_ttl_seconds is not None and lease_ttl_seconds > 0.0
                else self._default_lease_ttl_seconds
            )
            action_decision = self._action_lease_broker.acquire(
                seat_id,
                lease_globs,
                wait_age_seconds=effective_wait_age,
                ttl_seconds=effective_ttl,
            )
            if not action_decision.ok or not action_decision.admitted:
                rel = release_leases(
                    active_leases=self._active_broker_leases,
                    holder_cid=seat_id,
                    use_native=self._use_native_broker,
                )
                if rel.get("ok") and isinstance(rel.get("active_leases"), list):
                    self._active_broker_leases = list(rel["active_leases"])
                if self._virtual_desktop_allocator is not None:
                    self._virtual_desktop_allocator.release_by_seat(seat_id)
                if decision.lease_id is not None:
                    self._headroom_broker.release_lease(decision.lease_id)
                return SeatAcquireResult(
                    ok=False,
                    admitted=False,
                    action=action_decision.action,
                    reason=action_decision.reason,
                    retry_after_seconds=_clamp_retry_after(
                        action_decision.retry_after_seconds
                    ),
                    headroom_decision=decision,
                    lease_backend=backend,
                )
            expires_at = acquired_at + effective_ttl if effective_ttl is not None else None
            lease = SeatLease(
                seat_id=seat_id,
                agent_id=clean_agent,
                desktop_index=desktop_index,
                hdesk_uri=hdesk_uri,
                chrome_profile_path=profile_path,
                lease_globs=lease_globs,
                headroom_lease_id=decision.lease_id,
                workspace=self.workspace,
                acquired_at=acquired_at,
                owner_pid=owner_pid,
                expires_at=expires_at,
                wait_age_seconds=effective_wait_age,
            )
            self._seats[seat_id] = lease
            self._active_broker_leases.append(
                {"holder_cid": seat_id, "globs": list(lease_globs)}
            )
            self._wait_queue.pop(clean_agent, None)
            self._admitted_with_wait_count += 1
            self._total_fairness_wait_seconds += effective_wait_age
            self._max_fairness_wait_seconds = max(self._max_fairness_wait_seconds, effective_wait_age)
            return SeatAcquireResult(
                ok=True,
                admitted=True,
                action="admit",
                reason=decision.reason,
                retry_after_seconds=0.0,
                lease=lease,
                headroom_decision=decision,
                lease_backend=backend,
            )

    def release_seat(self, seat_id_or_agent_id: str) -> dict[str, Any]:
        """Release a seat lease by ``seat_id`` (or all seats held by ``agent_id``)."""
        if not isinstance(seat_id_or_agent_id, str) or not seat_id_or_agent_id.strip():
            return {
                "ok": False,
                "error": "seat_id_or_agent_id must be a non-empty string",
                "released_count": 0,
                "released_seat_ids": [],
                "active_seat_count": len(self._seats),
            }
        target = seat_id_or_agent_id.strip()

        with self._lock:
            if target in self._seats:
                to_release = [self._seats[target]]
            else:
                to_release = [
                    lease for lease in self._seats.values() if lease.agent_id == target
                ]

            if not to_release:
                return {
                    "ok": True,
                    "released_count": 0,
                    "released_seat_ids": [],
                    "active_seat_count": len(self._seats),
                    "lease_backend": "",
                }

            released_ids: list[str] = []
            last_backend = ""
            for lease in to_release:
                rel = release_leases(
                    active_leases=self._active_broker_leases,
                    holder_cid=lease.seat_id,
                    use_native=self._use_native_broker,
                )
                last_backend = str(rel.get("backend", ""))
                if rel.get("ok") and isinstance(rel.get("active_leases"), list):
                    self._active_broker_leases = list(rel["active_leases"])
                else:
                    self._active_broker_leases = [
                        entry
                        for entry in self._active_broker_leases
                        if entry.get("holder_cid") != lease.seat_id
                    ]
                if lease.headroom_lease_id is not None:
                    self._headroom_broker.release_lease(lease.headroom_lease_id)
                if self._virtual_desktop_allocator is not None:
                    self._virtual_desktop_allocator.release_by_seat(lease.seat_id)
                self._action_lease_broker.release_by_seat(lease.seat_id)
                self._seats.pop(lease.seat_id, None)
                released_ids.append(lease.seat_id)

            return {
                "ok": True,
                "released_count": len(released_ids),
                "released_seat_ids": released_ids,
                "active_seat_count": len(self._seats),
                "lease_backend": last_backend,
            }

    def teardown_all(self) -> dict[str, Any]:
        """Leak-free teardown of all active seat leases and queued waiters."""
        with self._lock:
            seat_ids = list(self._seats.keys())
            self._wait_queue.clear()
        released_ids: list[str] = []
        for seat_id in seat_ids:
            res = self.release_seat(seat_id)
            released_ids.extend(res.get("released_seat_ids", ()))
        with self._lock:
            active_count = len(self._seats)
        return {
            "ok": active_count == 0,
            "released_count": len(released_ids),
            "released_seat_ids": released_ids,
            "active_seat_count": active_count,
        }

    def score_seat_admission(
        self,
        *,
        requested_desktop_index: int = 0,
        hdesk_forbidden: bool = False,
        default_profile_forbidden: bool = False,
        requested_seats: int = 1,
        wait_age_seconds: float = 0.0,
        ram_used_pct: float = 0.0,
        cpu_used_pct: float = 0.0,
        retry_after_ms: int = 0,
        rate_limited: bool = False,
    ) -> dict[str, Any]:
        """Delegate pressure-governed seat scoring to ``seat_sched_s0`` with stdlib fallback."""
        with self._lock:
            active_seats = len(self._seats)
        return _score_and_admit_seat_s0(
            requested_desktop_index=requested_desktop_index,
            hdesk_forbidden=hdesk_forbidden,
            default_profile_forbidden=default_profile_forbidden,
            active_seats=active_seats,
            requested_seats=requested_seats,
            wait_age_seconds=wait_age_seconds,
            ram_used_pct=ram_used_pct,
            cpu_used_pct=cpu_used_pct,
            retry_after_ms=retry_after_ms,
            rate_limited=rate_limited,
        )

    def action_lease_snapshot(self) -> BrokerFairnessSnapshot:
        """Return the current multi-seat action lease broker fairness snapshot."""
        return self._action_lease_broker.fairness_snapshot()

    def backpressure_decision(self) -> BackpressureDecision | None:
        """Return the current backpressure controller decision, if configured."""
        if self._backpressure_controller is None:
            return None
        with self._lock:
            active_count = len(self._seats)
        return self._backpressure_controller.evaluate(active_count)

    def pool_snapshot(self) -> PoolSnapshot:
        """Return an immutable snapshot of active seats and headroom broker state."""
        with self._lock:
            leases = tuple(
                sorted(self._seats.values(), key=lambda item: item.desktop_index)
            )
            desktop_indices = tuple(lease.desktop_index for lease in leases)
            agent_ids = tuple(lease.agent_id for lease in leases)
            return PoolSnapshot(
                active_seat_count=len(leases),
                active_desktop_indices=desktop_indices,
                active_agent_ids=agent_ids,
                desktop_1_protected=True,
                profile_root=_normalize_slash_path(str(self.profile_root)),
                workspace=self.workspace,
                leases=leases,
                headroom_snapshot=self._headroom_broker.snapshot_state(),
                timestamp=float(self._clock()),
            )


__all__ = [
    "DESKTOP_1_FORBIDDEN_INDEX",
    "FIRST_ISOLATED_DESKTOP_INDEX",
    "PoolSnapshot",
    "SeatAcquireResult",
    "SeatLease",
    "SeatPoolScheduler",
]
