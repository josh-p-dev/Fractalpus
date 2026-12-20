"""Thread-safe multi-agent isolated computer-use session pool (Epic B-2).

Provides:
- Isolated concurrent backends (`headless_browser_cdp`, `virtual_display_container`)
- Strictly exclusive host desktop backend (`local_desktop_exclusive`, max_concurrency=1)
- Monotonically increasing fencing tokens with fail-closed validation
- Monotonic TTL expiry and automatic lease reclamation
- Atomic kill-switch propagation (file + programmatic) with durable JSONL revocation receipts
- Honest telemetry and health reporting

Note: The three built-in drivers (`HeadlessBrowserCdpDriver`,
`VirtualDisplayContainerDriver`, and `LocalDesktopExclusiveDriver`) are isolated
control-plane stubs that implement the `SessionBackendDriver` protocol without
performing physical OS mouse/keyboard I/O.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

DEFAULT_KILL_SWITCH_PATH = ".ops/cul_kill_switch"
DEFAULT_TELEMETRY_PATH = ".ops/cul_pool_telemetry.jsonl"

BACKEND_HEADLESS_BROWSER_CDP = "headless_browser_cdp"
BACKEND_VIRTUAL_DISPLAY_CONTAINER = "virtual_display_container"
BACKEND_LOCAL_DESKTOP_EXCLUSIVE = "local_desktop_exclusive"
LOCAL_DESKTOP_EXCLUSIVE_ENDPOINT = "local://host-desktop/exclusive"

_GLOBAL_EXCLUSIVE_ENDPOINTS_LOCK = threading.Lock()
_GLOBAL_EXCLUSIVE_ENDPOINTS: set[str] = set()


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class CulPoolError(RuntimeError):
    """Base error for all CUL session pool failures."""


class KillSwitchTrippedError(CulPoolError):
    """Raised when the pool kill switch is active."""


class FencingViolationError(CulPoolError):
    """Raised when a fencing token is stale, expired, released, revoked, or wrong."""


class PoolCapacityError(CulPoolError):
    """Raised when a backend cannot satisfy a lease request due to capacity."""


class ExclusiveLeaseContentionError(PoolCapacityError):
    """Raised when an exclusive single-concurrency backend is already leased."""


class BackendNotFoundError(CulPoolError):
    """Raised when a requested backend driver is not registered."""


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class BackendHandle:
    """Driver-owned handle bound to a single isolated session."""

    session_id: str
    backend: str
    display_endpoint: str
    metadata: dict[str, Any] = field(default_factory=dict)
    closed: bool = False


@dataclass(frozen=True)
class SessionLease:
    """Immutable lease snapshot returned to callers on acquire/renew."""

    session_id: str
    fencing_token: int
    backend: str
    display_endpoint: str
    agent_id: str
    acquired_at_utc: str
    lease_expiry_utc: str
    ttl_sec: float


@dataclass(frozen=True)
class ActionResult:
    """Result of executing (or abstaining from) an action on a leased session."""

    timestamp_utc: str
    session_id: str
    agent_id: str
    backend: str
    fencing_token: int
    action_kind: str
    latency_ms: float
    abstained: bool
    kill_switch_checked: bool
    isolation_verified: bool
    display_endpoint: str
    revoked: bool = False
    error: str | None = None


@dataclass
class _ActiveLease:
    lease: SessionLease
    handle: BackendHandle
    driver: SessionBackendDriver
    acquired_mono: float
    expires_mono: float


# ---------------------------------------------------------------------------
# Backend drivers
# ---------------------------------------------------------------------------


class SessionBackendDriver(Protocol):
    """Protocol implemented by all CUL session backend drivers."""

    @property
    def name(self) -> str: ...

    @property
    def max_concurrency(self) -> int: ...

    @property
    def physical_cursor_shared(self) -> bool: ...

    def allocate(self, session_id: str, agent_id: str) -> BackendHandle: ...

    def execute(
        self,
        handle: BackendHandle,
        action_kind: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def close_handle(self, handle: BackendHandle) -> None: ...


class HeadlessBrowserCdpDriver:
    """Isolated control-plane stub for headless browser CDP sessions (no OS I/O)."""

    def __init__(self, max_concurrency: int = 256) -> None:
        if isinstance(max_concurrency, bool) or max_concurrency < 1:
            raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency!r}")
        self._name = BACKEND_HEADLESS_BROWSER_CDP
        self._max_concurrency = int(max_concurrency)
        self._physical_cursor_shared = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def physical_cursor_shared(self) -> bool:
        return self._physical_cursor_shared

    def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
        return BackendHandle(
            session_id=session_id,
            backend=self._name,
            display_endpoint=f"cdp://isolated/{session_id}",
            metadata={"agent_id": agent_id, "driver": "headless_browser_cdp"},
        )

    def execute(
        self,
        handle: BackendHandle,
        action_kind: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if handle.closed:
            raise CulPoolError(f"Cannot execute on closed handle {handle.session_id}")
        return {
            "status": "ok",
            "backend": self._name,
            "display_endpoint": handle.display_endpoint,
            "action_kind": action_kind,
            "payload_keys": sorted((payload or {}).keys()),
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True


class VirtualDisplayContainerDriver:
    """Isolated control-plane stub for virtual display container sessions (no OS I/O)."""

    def __init__(self, max_concurrency: int = 256) -> None:
        if isinstance(max_concurrency, bool) or max_concurrency < 1:
            raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency!r}")
        self._name = BACKEND_VIRTUAL_DISPLAY_CONTAINER
        self._max_concurrency = int(max_concurrency)
        self._physical_cursor_shared = False
        self._counter_lock = threading.Lock()
        self._display_counter = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def physical_cursor_shared(self) -> bool:
        return self._physical_cursor_shared

    def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
        with self._counter_lock:
            self._display_counter += 1
            display_num = self._display_counter
        return BackendHandle(
            session_id=session_id,
            backend=self._name,
            display_endpoint=f"vdisp://isolated/{session_id}/display-{display_num}",
            metadata={
                "agent_id": agent_id,
                "driver": "virtual_display_container",
                "display_index": display_num,
            },
        )

    def execute(
        self,
        handle: BackendHandle,
        action_kind: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if handle.closed:
            raise CulPoolError(f"Cannot execute on closed handle {handle.session_id}")
        return {
            "status": "ok",
            "backend": self._name,
            "display_endpoint": handle.display_endpoint,
            "action_kind": action_kind,
            "payload_keys": sorted((payload or {}).keys()),
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True


class LocalDesktopExclusiveDriver:
    """Control-plane stub for the exclusive host desktop (max_concurrency == 1, no OS I/O)."""

    def __init__(self, max_concurrency: int = 1) -> None:
        if isinstance(max_concurrency, bool) or max_concurrency != 1:
            raise ValueError(
                f"LocalDesktopExclusiveDriver strictly requires max_concurrency == 1, got {max_concurrency!r}"
            )
        self._name = BACKEND_LOCAL_DESKTOP_EXCLUSIVE
        self._max_concurrency = 1
        self._physical_cursor_shared = True

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def physical_cursor_shared(self) -> bool:
        return self._physical_cursor_shared

    def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
        return BackendHandle(
            session_id=session_id,
            backend=self._name,
            display_endpoint=LOCAL_DESKTOP_EXCLUSIVE_ENDPOINT,
            metadata={"agent_id": agent_id, "driver": "local_desktop_exclusive"},
        )

    def execute(
        self,
        handle: BackendHandle,
        action_kind: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if handle.closed:
            raise CulPoolError(f"Cannot execute on closed handle {handle.session_id}")
        return {
            "status": "ok",
            "backend": self._name,
            "display_endpoint": handle.display_endpoint,
            "action_kind": action_kind,
            "payload_keys": sorted((payload or {}).keys()),
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_optional_path(value: Path | str | None) -> Path | None:
    if value is None:
        return None
    return Path(value)


# ---------------------------------------------------------------------------
# Session Pool
# ---------------------------------------------------------------------------


class CulSessionPool:
    """Thread-safe pool managing isolated and exclusive CUL sessions."""

    def __init__(
        self,
        drivers: Sequence[SessionBackendDriver] | None = None,
        kill_switch_path: Path | str | None = DEFAULT_KILL_SWITCH_PATH,
        telemetry_path: Path | str | None = DEFAULT_TELEMETRY_PATH,
        default_ttl_sec: float = 30.0,
        auto_reclaim_expired: bool = True,
        clock_monotonic: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(default_ttl_sec, bool) or default_ttl_sec <= 0:
            raise ValueError(f"default_ttl_sec must be > 0, got {default_ttl_sec!r}")

        driver_list: list[SessionBackendDriver]
        if drivers is None:
            driver_list = [
                HeadlessBrowserCdpDriver(),
                VirtualDisplayContainerDriver(),
                LocalDesktopExclusiveDriver(),
            ]
        else:
            driver_list = list(drivers)

        self._drivers: dict[str, SessionBackendDriver] = {}
        for driver in driver_list:
            if driver.name in self._drivers:
                raise ValueError(f"Duplicate backend driver registered: {driver.name!r}")
            if driver.name == BACKEND_LOCAL_DESKTOP_EXCLUSIVE and (
                isinstance(driver.max_concurrency, bool) or driver.max_concurrency != 1
            ):
                raise ValueError(
                    f"{BACKEND_LOCAL_DESKTOP_EXCLUSIVE!r} driver strictly requires "
                    f"max_concurrency == 1, got {driver.max_concurrency!r}"
                )
            self._drivers[driver.name] = driver

        self._kill_switch_path = _as_optional_path(kill_switch_path)
        self._telemetry_path = _as_optional_path(telemetry_path)
        self._default_ttl_sec = float(default_ttl_sec)
        self._auto_reclaim_expired = bool(auto_reclaim_expired)
        self._clock: Callable[[], float] = clock_monotonic or time.monotonic

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)

        self._leases: dict[str, _ActiveLease] = {}
        self._active_endpoints: dict[str, str] = {}
        self._owned_exclusive_endpoints: set[str] = set()
        self._tombstones: dict[str, str] = {}
        self._next_fencing_token = 0

        self._kill_switch_active = False
        self._kill_switch_reason: str | None = None
        self._pending_receipts: list[dict[str, Any]] = []

        self._peak_concurrency = 0
        self._contention_wait_total_ms = 0.0
        self._contention_wait_max_ms = 0.0
        self._contention_wait_count = 0

        self._revoked_leases_total = 0
        self._total_actions = 0
        self._abstained_actions = 0
        self._non_abstained_actions = 0
        self._failed_actions = 0

    def __enter__(self) -> CulSessionPool:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Internal helpers (must be called while holding self._lock)
    # ------------------------------------------------------------------

    def _is_exclusive_driver(self, driver: SessionBackendDriver) -> bool:
        return bool(driver.physical_cursor_shared or driver.max_concurrency == 1)

    def _default_exclusive_endpoint(self, driver: SessionBackendDriver) -> str | None:
        if driver.name == BACKEND_LOCAL_DESKTOP_EXCLUSIVE:
            return LOCAL_DESKTOP_EXCLUSIVE_ENDPOINT
        return None

    def _is_global_exclusive_held_by_other(self, endpoint: str) -> bool:
        if endpoint in self._owned_exclusive_endpoints:
            return False
        with _GLOBAL_EXCLUSIVE_ENDPOINTS_LOCK:
            return endpoint in _GLOBAL_EXCLUSIVE_ENDPOINTS

    def _try_claim_global_exclusive_locked(self, endpoint: str) -> bool:
        with _GLOBAL_EXCLUSIVE_ENDPOINTS_LOCK:
            if endpoint in _GLOBAL_EXCLUSIVE_ENDPOINTS:
                return False
            _GLOBAL_EXCLUSIVE_ENDPOINTS.add(endpoint)
        self._owned_exclusive_endpoints.add(endpoint)
        return True

    def _release_global_exclusive_claim(self, endpoint: str) -> None:
        if endpoint not in self._owned_exclusive_endpoints:
            return
        self._owned_exclusive_endpoints.discard(endpoint)
        with _GLOBAL_EXCLUSIVE_ENDPOINTS_LOCK:
            _GLOBAL_EXCLUSIVE_ENDPOINTS.discard(endpoint)

    def _release_all_global_exclusive_claims_locked(self) -> None:
        if not self._owned_exclusive_endpoints:
            return
        endpoints = list(self._owned_exclusive_endpoints)
        self._owned_exclusive_endpoints.clear()
        with _GLOBAL_EXCLUSIVE_ENDPOINTS_LOCK:
            for endpoint in endpoints:
                _GLOBAL_EXCLUSIVE_ENDPOINTS.discard(endpoint)

    def _active_count_for_backend_locked(self, backend: str) -> int:
        return sum(1 for entry in self._leases.values() if entry.lease.backend == backend)

    def _check_isolation_locked(self, entry: _ActiveLease) -> bool:
        if entry.driver.physical_cursor_shared:
            return (
                self._active_count_for_backend_locked(entry.lease.backend) == 1
                and entry.lease.display_endpoint in self._owned_exclusive_endpoints
            )
        owner = self._active_endpoints.get(entry.lease.display_endpoint)
        if owner != entry.lease.session_id:
            return False
        matches = sum(
            1
            for other in self._leases.values()
            if other.lease.display_endpoint == entry.lease.display_endpoint
        )
        return matches == 1

    def _append_telemetry_locked(self, record: dict[str, Any]) -> bool:
        if self._telemetry_path is None:
            return True
        batch = list(self._pending_receipts)
        batch.append(record)
        payload = "".join(json.dumps(item, separators=(",", ":")) + "\n" for item in batch)
        try:
            self._telemetry_path.parent.mkdir(parents=True, exist_ok=True)
            with self._telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            self._pending_receipts.append(record)
            return False
        self._pending_receipts.clear()
        return True

    def _write_kill_switch_file_atomic_locked(self, reason: str) -> None:
        if self._kill_switch_path is None:
            return
        self._kill_switch_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "reason": reason,
                "triggered_at_utc": _format_utc(_utc_now()),
            },
            separators=(",", ":"),
        )
        tmp_path = self._kill_switch_path.with_name(
            f".{self._kill_switch_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        try:
            with tmp_path.open("w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self._kill_switch_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def _read_kill_switch_reason_best_effort(self) -> str:
        if self._kill_switch_path is None:
            return "kill_switch_active"
        try:
            raw = self._kill_switch_path.read_text(encoding="utf-8").strip()
            if not raw:
                return "kill_switch_file_detected"
            if raw.startswith("{"):
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("reason"):
                    return str(parsed["reason"])
            return raw
        except (OSError, ValueError):
            return "kill_switch_file_detected"

    def _remove_lease_locked(self, session_id: str, tombstone_reason: str) -> _ActiveLease | None:
        entry = self._leases.pop(session_id, None)
        if entry is None:
            return None
        if self._active_endpoints.get(entry.lease.display_endpoint) == session_id:
            self._active_endpoints.pop(entry.lease.display_endpoint, None)
        self._release_global_exclusive_claim(entry.lease.display_endpoint)
        self._tombstones[session_id] = tombstone_reason
        try:
            entry.driver.close_handle(entry.handle)
        except Exception:
            pass
        return entry

    def _revoke_all_locked(self, reason: str) -> int:
        self._kill_switch_active = True
        if not self._leases:
            self._release_all_global_exclusive_claims_locked()
            self._cond.notify_all()
            return 0
        now_utc = _format_utc(_utc_now())
        isolation_by_sid = {
            sid: self._check_isolation_locked(entry)
            for sid, entry in self._leases.items()
        }
        detached = list(self._leases.items())
        self._leases.clear()
        self._active_endpoints.clear()
        self._release_all_global_exclusive_claims_locked()
        for session_id, _entry in detached:
            self._tombstones[session_id] = "revoked"
        revoked_count = len(detached)
        self._revoked_leases_total += revoked_count
        try:
            for session_id, entry in detached:
                try:
                    entry.driver.close_handle(entry.handle)
                except Exception:
                    pass
                try:
                    self._append_telemetry_locked(
                        {
                            "timestamp_utc": now_utc,
                            "session_id": entry.lease.session_id,
                            "agent_id": entry.lease.agent_id,
                            "backend": entry.lease.backend,
                            "fencing_token": entry.lease.fencing_token,
                            "action_kind": "lease_revoke",
                            "latency_ms": 0.0,
                            "abstained": False,
                            "kill_switch_checked": True,
                            "isolation_verified": isolation_by_sid.get(session_id, False),
                            "revoked": True,
                            "error": reason,
                        }
                    )
                except OSError:
                    pass
        finally:
            self._cond.notify_all()
        return revoked_count

    def _check_kill_switch_locked(self) -> bool:
        file_exists = (
            self._kill_switch_path is not None and self._kill_switch_path.exists()
        )
        if self._kill_switch_active or file_exists:
            if not self._kill_switch_active:
                self._kill_switch_active = True
                self._kill_switch_reason = self._read_kill_switch_reason_best_effort()
            reason = self._kill_switch_reason or "kill_switch_active"
            self._revoke_all_locked(reason)
            return True
        return False

    def _reclaim_expired_locked(self) -> int:
        now_mono = self._clock()
        expired_ids = [
            sid for sid, entry in self._leases.items() if now_mono >= entry.expires_mono
        ]
        for sid in expired_ids:
            self._remove_lease_locked(sid, "expired")
        if expired_ids:
            self._cond.notify_all()
        return len(expired_ids)

    def _record_contention_wait_locked(self, wait_ms: float) -> None:
        clamped = max(0.0, float(wait_ms))
        self._contention_wait_count += 1
        self._contention_wait_total_ms += clamped
        if clamped > self._contention_wait_max_ms:
            self._contention_wait_max_ms = clamped

    def _validate_active_lease_locked(
        self, session_id: str, fencing_token: int
    ) -> _ActiveLease:
        if type(fencing_token) is not int:
            raise FencingViolationError(
                f"Fencing token for session {session_id!r} must be an exact int, "
                f"got {type(fencing_token).__name__} ({fencing_token!r})"
            )
        if self._auto_reclaim_expired:
            self._reclaim_expired_locked()
        entry = self._leases.get(session_id)
        if entry is None:
            reason = self._tombstones.get(session_id, "unknown")
            raise FencingViolationError(
                f"Session {session_id!r} is not active (state={reason}, token={fencing_token})"
            )
        if self._clock() >= entry.expires_mono:
            self._remove_lease_locked(session_id, "expired")
            self._cond.notify_all()
            raise FencingViolationError(
                f"Session {session_id!r} lease has expired (token={fencing_token})"
            )
        if fencing_token != entry.lease.fencing_token:
            raise FencingViolationError(
                f"Fencing token mismatch for session {session_id!r}: "
                f"got {fencing_token}, expected {entry.lease.fencing_token}"
            )
        return entry

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def acquire(
        self,
        agent_id: str,
        preferred_backend: str = BACKEND_HEADLESS_BROWSER_CDP,
        ttl_sec: float | None = None,
        wait_timeout_sec: float = 0.0,
    ) -> SessionLease:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ValueError("agent_id must be a non-empty string")
        effective_ttl = self._default_ttl_sec if ttl_sec is None else float(ttl_sec)
        if isinstance(ttl_sec, bool) or effective_ttl <= 0:
            raise ValueError(f"ttl_sec must be > 0, got {ttl_sec!r}")
        if isinstance(wait_timeout_sec, bool) or wait_timeout_sec < 0:
            raise ValueError(f"wait_timeout_sec must be >= 0, got {wait_timeout_sec!r}")

        wait_timeout = float(wait_timeout_sec)

        with self._cond:
            if self._check_kill_switch_locked():
                raise KillSwitchTrippedError(
                    f"Kill switch is active: {self._kill_switch_reason}"
                )

            driver = self._drivers.get(preferred_backend)
            if driver is None:
                raise BackendNotFoundError(
                    f"Backend driver not registered: {preferred_backend!r}"
                )

            if self._auto_reclaim_expired:
                self._reclaim_expired_locked()

            start_wall = time.monotonic()
            wall_deadline = start_wall + wait_timeout
            had_contention = False
            is_exclusive = self._is_exclusive_driver(driver)

            while True:
                local_full = (
                    self._active_count_for_backend_locked(preferred_backend)
                    >= driver.max_concurrency
                )
                default_ep = (
                    self._default_exclusive_endpoint(driver) if is_exclusive else None
                )
                global_default_held = (
                    default_ep is not None
                    and self._is_global_exclusive_held_by_other(default_ep)
                )

                if local_full or global_default_held:
                    had_contention = True
                    remaining = wall_deadline - time.monotonic()
                    if remaining <= 0:
                        waited_ms = (time.monotonic() - start_wall) * 1000.0
                        self._record_contention_wait_locked(waited_ms)
                        msg = (
                            f"Backend {preferred_backend!r} at capacity "
                            f"({driver.max_concurrency}) after waiting {waited_ms:.2f}ms"
                        )
                        if is_exclusive:
                            raise ExclusiveLeaseContentionError(msg)
                        raise PoolCapacityError(msg)

                    now_mono = self._clock()
                    deltas = [
                        entry.expires_mono - now_mono
                        for entry in self._leases.values()
                        if entry.lease.backend == preferred_backend
                    ]
                    if deltas:
                        nearest_delta = max(0.0, min(deltas))
                        if nearest_delta == 0.0 and self._auto_reclaim_expired:
                            self._reclaim_expired_locked()
                            continue
                        wait_for = min(
                            remaining, nearest_delta if nearest_delta > 0.0 else 0.01
                        )
                    else:
                        wait_for = min(remaining, 0.05) if global_default_held else remaining

                    self._cond.wait(timeout=wait_for)

                    if self._check_kill_switch_locked():
                        raise KillSwitchTrippedError(
                            f"Kill switch is active: {self._kill_switch_reason}"
                        )
                    if self._auto_reclaim_expired:
                        self._reclaim_expired_locked()
                    continue

                session_id = f"cul-{uuid.uuid4().hex}"
                handle = driver.allocate(session_id, agent_id)

                # Reentrant allocation kill gate (P1-5)
                if self._check_kill_switch_locked():
                    try:
                        driver.close_handle(handle)
                    except Exception:
                        pass
                    self._release_global_exclusive_claim(handle.display_endpoint)
                    raise KillSwitchTrippedError(
                        f"Kill switch is active: {self._kill_switch_reason}"
                    )

                if handle.display_endpoint in self._active_endpoints:
                    try:
                        driver.close_handle(handle)
                    except Exception:
                        pass
                    if is_exclusive:
                        had_contention = True
                        remaining = wall_deadline - time.monotonic()
                        if remaining <= 0:
                            waited_ms = (time.monotonic() - start_wall) * 1000.0
                            self._record_contention_wait_locked(waited_ms)
                            raise ExclusiveLeaseContentionError(
                                f"Exclusive display endpoint already active: "
                                f"{handle.display_endpoint!r}"
                            )
                        self._cond.wait(timeout=min(remaining, 0.05))
                        if self._check_kill_switch_locked():
                            raise KillSwitchTrippedError(
                                f"Kill switch is active: {self._kill_switch_reason}"
                            )
                        if self._auto_reclaim_expired:
                            self._reclaim_expired_locked()
                        continue
                    raise PoolCapacityError(
                        f"Display endpoint already active: {handle.display_endpoint!r}"
                    )

                if is_exclusive and not self._try_claim_global_exclusive_locked(
                    handle.display_endpoint
                ):
                    try:
                        driver.close_handle(handle)
                    except Exception:
                        pass
                    had_contention = True
                    remaining = wall_deadline - time.monotonic()
                    if remaining <= 0:
                        waited_ms = (time.monotonic() - start_wall) * 1000.0
                        self._record_contention_wait_locked(waited_ms)
                        raise ExclusiveLeaseContentionError(
                            f"Exclusive display endpoint {handle.display_endpoint!r} "
                            f"is held by another pool/lease after waiting {waited_ms:.2f}ms"
                        )
                    self._cond.wait(timeout=min(remaining, 0.05))
                    if self._check_kill_switch_locked():
                        raise KillSwitchTrippedError(
                            f"Kill switch is active: {self._kill_switch_reason}"
                        )
                    if self._auto_reclaim_expired:
                        self._reclaim_expired_locked()
                    continue

                break

            if had_contention:
                waited_ms = (time.monotonic() - start_wall) * 1000.0
                self._record_contention_wait_locked(waited_ms)

            self._next_fencing_token += 1
            fencing_token = self._next_fencing_token

            acquired_mono = self._clock()
            expires_mono = acquired_mono + effective_ttl
            acquired_utc = _utc_now()
            expiry_utc = acquired_utc + timedelta(seconds=effective_ttl)

            lease = SessionLease(
                session_id=session_id,
                fencing_token=fencing_token,
                backend=driver.name,
                display_endpoint=handle.display_endpoint,
                agent_id=agent_id,
                acquired_at_utc=_format_utc(acquired_utc),
                lease_expiry_utc=_format_utc(expiry_utc),
                ttl_sec=effective_ttl,
            )

            self._leases[session_id] = _ActiveLease(
                lease=lease,
                handle=handle,
                driver=driver,
                acquired_mono=acquired_mono,
                expires_mono=expires_mono,
            )
            self._active_endpoints[handle.display_endpoint] = session_id

            active_total = len(self._leases)
            if active_total > self._peak_concurrency:
                self._peak_concurrency = active_total

            return lease

    def execute_action(
        self,
        session_id: str,
        fencing_token: int,
        action_kind: str,
        payload: dict[str, Any] | None = None,
        *,
        abstain: bool = False,
    ) -> ActionResult:
        with self._cond:
            if self._check_kill_switch_locked():
                raise KillSwitchTrippedError(
                    f"Kill switch is active: {self._kill_switch_reason}"
                )

            entry = self._validate_active_lease_locked(session_id, fencing_token)
            isolation_verified = self._check_isolation_locked(entry)

            if not isolation_verified:
                now_utc = _format_utc(_utc_now())
                self._total_actions += 1
                self._failed_actions += 1
                record = {
                    "timestamp_utc": now_utc,
                    "session_id": entry.lease.session_id,
                    "agent_id": entry.lease.agent_id,
                    "backend": entry.lease.backend,
                    "fencing_token": entry.lease.fencing_token,
                    "action_kind": action_kind,
                    "latency_ms": 0.0,
                    "abstained": bool(abstain),
                    "kill_switch_checked": True,
                    "isolation_verified": False,
                    "revoked": False,
                    "error": "isolation_violation",
                }
                self._append_telemetry_locked(record)
                raise CulPoolError(
                    f"isolation_violation: session {session_id!r} failed isolation check"
                )

            t0 = self._clock()
            error_msg: str | None = None
            try:
                if not abstain:
                    entry.driver.execute(entry.handle, action_kind, payload)
            except Exception as exc:
                error_msg = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                latency_ms = max(0.0, (self._clock() - t0) * 1000.0)
                now_utc = _format_utc(_utc_now())
                self._total_actions += 1
                if abstain:
                    self._abstained_actions += 1
                elif error_msg is None:
                    self._non_abstained_actions += 1
                else:
                    self._failed_actions += 1

                record = {
                    "timestamp_utc": now_utc,
                    "session_id": entry.lease.session_id,
                    "agent_id": entry.lease.agent_id,
                    "backend": entry.lease.backend,
                    "fencing_token": entry.lease.fencing_token,
                    "action_kind": action_kind,
                    "latency_ms": latency_ms,
                    "abstained": bool(abstain),
                    "kill_switch_checked": True,
                    "isolation_verified": isolation_verified,
                    "revoked": False,
                    "error": error_msg,
                }
                self._append_telemetry_locked(record)

            return ActionResult(
                timestamp_utc=record["timestamp_utc"],
                session_id=entry.lease.session_id,
                agent_id=entry.lease.agent_id,
                backend=entry.lease.backend,
                fencing_token=entry.lease.fencing_token,
                action_kind=action_kind,
                latency_ms=record["latency_ms"],
                abstained=bool(abstain),
                kill_switch_checked=True,
                isolation_verified=isolation_verified,
                display_endpoint=entry.lease.display_endpoint,
                revoked=False,
                error=None,
            )

    def renew(
        self,
        session_id: str,
        fencing_token: int,
        ttl_sec: float | None = None,
    ) -> SessionLease:
        effective_ttl = self._default_ttl_sec if ttl_sec is None else float(ttl_sec)
        if isinstance(ttl_sec, bool) or effective_ttl <= 0:
            raise ValueError(f"ttl_sec must be > 0, got {ttl_sec!r}")

        with self._cond:
            if self._check_kill_switch_locked():
                raise KillSwitchTrippedError(
                    f"Kill switch is active: {self._kill_switch_reason}"
                )

            entry = self._validate_active_lease_locked(session_id, fencing_token)
            now_mono = self._clock()
            now_utc = _utc_now()
            expiry_utc = now_utc + timedelta(seconds=effective_ttl)

            updated_lease = SessionLease(
                session_id=entry.lease.session_id,
                fencing_token=entry.lease.fencing_token,
                backend=entry.lease.backend,
                display_endpoint=entry.lease.display_endpoint,
                agent_id=entry.lease.agent_id,
                acquired_at_utc=entry.lease.acquired_at_utc,
                lease_expiry_utc=_format_utc(expiry_utc),
                ttl_sec=effective_ttl,
            )
            entry.lease = updated_lease
            entry.expires_mono = now_mono + effective_ttl
            return updated_lease

    def release(self, session_id: str, fencing_token: int) -> None:
        if type(fencing_token) is not int:
            raise FencingViolationError(
                f"Fencing token for session {session_id!r} must be an exact int, "
                f"got {type(fencing_token).__name__} ({fencing_token!r})"
            )
        with self._cond:
            self._validate_active_lease_locked(session_id, fencing_token)
            self._remove_lease_locked(session_id, "released")
            self._cond.notify_all()

    def trigger_kill_switch(self, reason: str = "manual_trigger") -> int:
        with self._cond:
            self._kill_switch_active = True
            self._kill_switch_reason = reason
            sentinel_error: OSError | None = None
            try:
                self._write_kill_switch_file_atomic_locked(reason)
            except OSError as exc:
                sentinel_error = exc
            revoked = self._revoke_all_locked(reason)
            self._cond.notify_all()
            if sentinel_error is not None:
                raise sentinel_error
            return revoked

    def is_kill_switch_active(self) -> bool:
        with self._cond:
            return self._check_kill_switch_locked()

    def status(self) -> dict[str, Any]:
        with self._cond:
            kill_switch_active = self._check_kill_switch_locked()
            if self._auto_reclaim_expired:
                self._reclaim_expired_locked()

            backend_distribution: dict[str, int] = {name: 0 for name in self._drivers}
            backend_capacity: dict[str, int] = {
                name: drv.max_concurrency for name, drv in self._drivers.items()
            }
            for entry in self._leases.values():
                backend_distribution[entry.lease.backend] = (
                    backend_distribution.get(entry.lease.backend, 0) + 1
                )

            avg_wait_ms = (
                self._contention_wait_total_ms / self._contention_wait_count
                if self._contention_wait_count > 0
                else 0.0
            )
            effective_action_rate = (
                self._non_abstained_actions / self._total_actions
                if self._total_actions > 0
                else 0.0
            )

            if kill_switch_active:
                healthy = False
                health_reason = f"kill_switch_active: {self._kill_switch_reason}"
            elif self._total_actions > 0 and self._non_abstained_actions == 0:
                healthy = False
                health_reason = (
                    "all_actions_abstained"
                    if self._abstained_actions == self._total_actions
                    else "no_successful_actions"
                )
            else:
                healthy = True
                health_reason = "ok"

            return {
                "active_leases": len(self._leases),
                "peak_concurrency": self._peak_concurrency,
                "backend_distribution": backend_distribution,
                "backend_capacity": backend_capacity,
                "backends": list(self._drivers.keys()),
                "contention_wait_ms": {
                    "avg": avg_wait_ms,
                    "max": self._contention_wait_max_ms,
                    "count": self._contention_wait_count,
                },
                "kill_switch_active": kill_switch_active,
                "revoked_leases_total": self._revoked_leases_total,
                "total_actions": self._total_actions,
                "abstained_actions": self._abstained_actions,
                "non_abstained_actions": self._non_abstained_actions,
                "failed_actions": self._failed_actions,
                "effective_action_rate": effective_action_rate,
                "healthy": healthy,
                "health_reason": health_reason,
            }

    def close(self) -> None:
        with self._cond:
            for session_id in list(self._leases.keys()):
                self._remove_lease_locked(session_id, "released")
            self._release_all_global_exclusive_claims_locked()
            self._cond.notify_all()
