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

import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.bus.lease_broker_bridge import arbitrate_leases, release_leases
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    HeadroomBrokerDecision,
)

DESKTOP_1_FORBIDDEN_INDEX = 1
FIRST_ISOLATED_DESKTOP_INDEX = 2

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
        self._lock = threading.RLock()
        self._seats: dict[str, SeatLease] = {}
        self._active_broker_leases: list[dict[str, Any]] = []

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

        # 2. Live OS headroom + shared 429 Retry-After admission check
        decision = self._headroom_broker.request_admission(
            workspace=self.workspace,
            provider=provider,
            wait_age_seconds=wait_age_seconds,
            acquire_lease=True,
        )
        if not decision.admitted:
            return SeatAcquireResult(
                ok=True,
                admitted=False,
                action=decision.action,
                reason=decision.reason,
                retry_after_seconds=decision.retry_after_seconds,
                headroom_decision=decision,
            )

        # 3. Disjoint HDESK + Chrome-profile lease arbitration via lease_broker_bridge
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

            lease = SeatLease(
                seat_id=seat_id,
                agent_id=clean_agent,
                desktop_index=desktop_index,
                hdesk_uri=hdesk_uri,
                chrome_profile_path=profile_path,
                lease_globs=lease_globs,
                headroom_lease_id=decision.lease_id,
                workspace=self.workspace,
                acquired_at=float(self._clock()),
            )
            self._seats[seat_id] = lease
            self._active_broker_leases.append(
                {"holder_cid": seat_id, "globs": list(lease_globs)}
            )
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
                self._seats.pop(lease.seat_id, None)
                released_ids.append(lease.seat_id)

            return {
                "ok": True,
                "released_count": len(released_ids),
                "released_seat_ids": released_ids,
                "active_seat_count": len(self._seats),
                "lease_backend": last_backend,
            }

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
