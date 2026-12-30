"""Thread-safe multi-agent isolated computer-use session pool (Epic B-2).

Provides:
- Isolated concurrent backends (`headless_browser_cdp`, `virtual_display_container`)
- Strictly exclusive host desktop backend (`local_desktop_exclusive`, max_concurrency=1)
  enforced host-wide across independent pools and OS processes via an OS-level lock file
  plus a process-wide owner registry keyed by resolved lock path
- Monotonically increasing fencing tokens with strict `type(token) is int` validation
- Monotonic TTL expiry and prompt waiter wakeup upon lease expiry
- Failure-atomic kill-switch propagation (revoke in memory first, notify waiters,
  then persist sentinel, close handles, and flush/buffer durable JSONL receipts)
- Lock-free driver I/O (`allocate`, `execute`, `close_handle`) and `fsync` so hung
  drivers never block emergency shutdown
- Honest telemetry and health reporting distinguishing attempted, succeeded, failed,
  abstained, non-abstained, and simulated actions

Note: The three built-in drivers (`HeadlessBrowserCdpDriver`,
`VirtualDisplayContainerDriver`, and `LocalDesktopExclusiveDriver`) are isolated
control-plane stubs that implement the `SessionBackendDriver` protocol without
performing physical OS mouse/keyboard I/O; their action receipts explicitly set
`simulated: True`.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

if os.name == "nt":
    import msvcrt
else:
    import fcntl

DEFAULT_KILL_SWITCH_PATH = ".ops/ghost_hands_kill_switch"
DEFAULT_TELEMETRY_PATH = ".ops/ghost_hands_pool_telemetry.jsonl"
DEFAULT_HOST_DESKTOP_LOCK_FILENAME = "fractalpus_ghost_hands_host_desktop.lock"

BACKEND_HEADLESS_BROWSER_CDP = "headless_browser_cdp"
BACKEND_VIRTUAL_DISPLAY_CONTAINER = "virtual_display_container"
BACKEND_LOCAL_DESKTOP_EXCLUSIVE = "local_desktop_exclusive"
BACKEND_BLOOD_BROWSER_MCP = "blood_browser_mcp"
LOCAL_DESKTOP_EXCLUSIVE_ENDPOINT = "local://host-desktop/exclusive"


def _default_host_desktop_lock_path() -> Path:
    return (Path(tempfile.gettempdir()) / DEFAULT_HOST_DESKTOP_LOCK_FILENAME).resolve()


_HOST_DESKTOP_REGISTRY_LOCK = threading.Lock()
# Maps resolved lock file path -> (owner_pool_id, open_file_object)
_HOST_DESKTOP_REGISTRY: dict[str, tuple[str, Any]] = {}


def _try_acquire_os_file_lock(lock_path: Path) -> Any | None:
    """Attempt a non-blocking exclusive OS-level lock on `lock_path`.

    Returns the open file handle if acquired, or `None` if another process holds it.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if os.name == "nt":
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\x00")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        try:
            fh.close()
        except OSError:
            pass
        return None


def _release_os_file_lock(fh: Any) -> None:
    """Release an OS-level lock acquired via `_try_acquire_os_file_lock`."""
    try:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        try:
            fh.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class GhostHandsPoolError(RuntimeError):
    """Base error for all Ghost Hands session pool failures."""


class KillSwitchTrippedError(GhostHandsPoolError):
    """Raised when the pool kill switch is active."""


class FencingViolationError(GhostHandsPoolError):
    """Raised when a fencing token is stale, expired, released, revoked, or wrong."""


class IsolationViolationError(GhostHandsPoolError):
    """Raised when a session fails isolation verification (fail-closed)."""


class PoolCapacityError(GhostHandsPoolError):
    """Raised when a backend cannot satisfy a lease request due to capacity."""


class ExclusiveLeaseContentionError(PoolCapacityError):
    """Raised when an exclusive single-concurrency backend is already leased."""


class BackendNotFoundError(GhostHandsPoolError):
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
    simulated: bool = False
    error: str | None = None


@dataclass
class _ActiveLease:
    lease: SessionLease
    handle: BackendHandle
    driver: SessionBackendDriver
    acquired_mono: float
    expires_mono: float
    in_flight: int = 0
    revoked: bool = False


# ---------------------------------------------------------------------------
# Backend drivers
# ---------------------------------------------------------------------------


class SessionBackendDriver(Protocol):
    """Protocol implemented by all Ghost Hands session backend drivers."""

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

    def __init__(self, max_concurrency: int = 256, *, allow_simulated: bool = False) -> None:
        if isinstance(max_concurrency, bool) or max_concurrency < 1:
            raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency!r}")
        self._name = BACKEND_HEADLESS_BROWSER_CDP
        self._max_concurrency = int(max_concurrency)
        self._physical_cursor_shared = False
        self._allow_simulated = bool(allow_simulated)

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
            raise GhostHandsPoolError(f"Cannot execute on closed handle {handle.session_id}")
        if not self._allow_simulated:
            raise GhostHandsPoolError(
                f"{self._name} is a simulated stub; pass allow_simulated=True to opt in"
            )
        return {
            "status": "ok",
            "backend": self._name,
            "display_endpoint": handle.display_endpoint,
            "action_kind": action_kind,
            "payload_keys": sorted((payload or {}).keys()),
            "simulated": True,
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True


class VirtualDisplayContainerDriver:
    """Isolated control-plane stub for virtual display container sessions (no OS I/O)."""

    def __init__(self, max_concurrency: int = 256, *, allow_simulated: bool = False) -> None:
        if isinstance(max_concurrency, bool) or max_concurrency < 1:
            raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency!r}")
        self._name = BACKEND_VIRTUAL_DISPLAY_CONTAINER
        self._max_concurrency = int(max_concurrency)
        self._physical_cursor_shared = False
        self._allow_simulated = bool(allow_simulated)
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
            raise GhostHandsPoolError(f"Cannot execute on closed handle {handle.session_id}")
        if not self._allow_simulated:
            raise GhostHandsPoolError(
                f"{self._name} is a simulated stub; pass allow_simulated=True to opt in"
            )
        return {
            "status": "ok",
            "backend": self._name,
            "display_endpoint": handle.display_endpoint,
            "action_kind": action_kind,
            "payload_keys": sorted((payload or {}).keys()),
            "simulated": True,
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True


class LocalDesktopExclusiveDriver:
    """Control-plane stub for the exclusive host desktop (max_concurrency == 1, no OS I/O)."""

    def __init__(self, max_concurrency: int = 1, *, allow_simulated: bool = False) -> None:
        if isinstance(max_concurrency, bool) or max_concurrency != 1:
            raise ValueError(
                f"LocalDesktopExclusiveDriver strictly requires max_concurrency == 1, got {max_concurrency!r}"
            )
        self._name = BACKEND_LOCAL_DESKTOP_EXCLUSIVE
        self._max_concurrency = 1
        self._physical_cursor_shared = True
        self._is_exclusive = True
        self._allow_simulated = bool(allow_simulated)

    @property
    def name(self) -> str:
        return self._name

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def physical_cursor_shared(self) -> bool:
        return self._physical_cursor_shared

    @property
    def is_exclusive(self) -> bool:
        return self._is_exclusive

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
            raise GhostHandsPoolError(f"Cannot execute on closed handle {handle.session_id}")
        if not self._allow_simulated:
            raise GhostHandsPoolError(
                f"{self._name} is a simulated stub; pass allow_simulated=True to opt in"
            )
        return {
            "status": "ok",
            "backend": self._name,
            "display_endpoint": handle.display_endpoint,
            "action_kind": action_kind,
            "payload_keys": sorted((payload or {}).keys()),
            "simulated": True,
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True


def _default_headroom_probe() -> dict[str, Any]:
    """Lazily probe live host headroom via pool_scheduler with OS cpu_count fallback."""
    try:
        from fractalpus.ghost_hands.pool_scheduler import probe_live_host_headroom

        return dict(probe_live_host_headroom())
    except Exception:
        return {
            "cpu_count": os.cpu_count(),
            "ram_total_bytes": None,
            "ram_available_bytes": None,
        }


class BloodBrowserMcpDriver:
    """Isolated Tier-0 blood-browser MCP driver with dynamic RAM-based concurrency."""

    def __init__(
        self,
        max_concurrency: int | None = None,
        *,
        adapter: Any | None = None,
        headroom_probe: Callable[[], dict[str, Any]] | None = None,
        per_session_ram_mb: float = 32.0,
        min_free_ram_gb: float = 2.0,
        repo_root: str | Path | None = None,
    ) -> None:
        if max_concurrency is not None:
            if isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1:
                raise ValueError(f"max_concurrency must be an int >= 1, got {max_concurrency!r}")
        if isinstance(per_session_ram_mb, bool) or not isinstance(per_session_ram_mb, (int, float)) or per_session_ram_mb <= 0:
            raise ValueError(f"per_session_ram_mb must be > 0, got {per_session_ram_mb!r}")
        if isinstance(min_free_ram_gb, bool) or not isinstance(min_free_ram_gb, (int, float)) or min_free_ram_gb < 0:
            raise ValueError(f"min_free_ram_gb must be >= 0, got {min_free_ram_gb!r}")

        self._adapter = adapter
        self._owned_adapter = False
        self._headroom_probe = headroom_probe
        self._per_session_ram_mb = float(per_session_ram_mb)
        self._min_free_ram_gb = float(min_free_ram_gb)
        self._repo_root = repo_root
        self._explicit_max_concurrency: int | None = (
            int(max_concurrency) if max_concurrency is not None else None
        )

    @property
    def name(self) -> str:
        return BACKEND_BLOOD_BROWSER_MCP

    @property
    def physical_cursor_shared(self) -> bool:
        return False

    @property
    def max_concurrency(self) -> int:
        if self._explicit_max_concurrency is not None:
            return self._explicit_max_concurrency

        probe = self._headroom_probe or _default_headroom_probe
        try:
            headroom = probe() or {}
        except Exception:
            headroom = {}

        ram_bytes = headroom.get("ram_available_bytes")
        if ram_bytes is None:
            ram_bytes = headroom.get("ram_total_bytes")

        if isinstance(ram_bytes, (int, float)) and not isinstance(ram_bytes, bool) and ram_bytes > 0:
            reserve_bytes = self._min_free_ram_gb * (1024**3)
            usable_bytes = max(0.0, float(ram_bytes) - reserve_bytes)
            per_session_bytes = self._per_session_ram_mb * (1024**2)
            computed = int(usable_bytes // per_session_bytes)
            return max(1, computed)

        cpu_count = headroom.get("cpu_count")
        if not isinstance(cpu_count, int) or isinstance(cpu_count, bool) or cpu_count < 1:
            cpu_count = os.cpu_count() or 4
        return max(1, cpu_count * 8)

    def allocate(self, session_id: str, agent_id: str) -> BackendHandle:
        return BackendHandle(
            session_id=session_id,
            backend=BACKEND_BLOOD_BROWSER_MCP,
            display_endpoint=f"blood-mcp://isolated/{session_id}",
            metadata={
                "agent_id": agent_id,
                "engine_tier": "blood_tier0",
                "isolated": True,
            },
        )

    def _get_adapter(self) -> Any | None:
        if self._adapter is not None:
            return self._adapter
        try:
            from fractalpus.ghost_hands.blood_browser_adapter import BloodBrowserSwarmAdapter
        except ImportError:
            return None

        config = None
        try:
            from fractalpus.ghost_hands.blood_browser_installer import load_blood_browser_config

            config = load_blood_browser_config(repo_root=self._repo_root)
        except Exception:
            config = None

        try:
            if config is not None:
                adapter = BloodBrowserSwarmAdapter(config=config)
            else:
                adapter = BloodBrowserSwarmAdapter()
        except TypeError:
            adapter = BloodBrowserSwarmAdapter()
        except Exception:
            return None

        self._adapter = adapter
        self._owned_adapter = True
        return self._adapter

    def execute(
        self,
        handle: BackendHandle,
        action_kind: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if handle.closed:
            raise GhostHandsPoolError(f"Cannot execute on closed handle {handle.session_id}")
        payload = payload or {}
        adapter = self._get_adapter()
        url = payload.get("url")
        if url and adapter is not None and adapter.is_available():
            result = adapter.fetch(
                str(url),
                headers=payload.get("headers"),
                profile_dir=str(payload.get("profile_dir") or ""),
                method=str(payload.get("method") or "GET"),
                loopback_grant=payload.get("loopback_grant"),
                capture_path=payload.get("capture_path"),
                requires_auth=bool(payload.get("requires_auth", False)),
                pixel_parity=str(payload.get("pixel_parity") or ""),
            )
            fenced_text = getattr(getattr(result, "fenced_content", None), "fenced_text", "")
            reason = getattr(result, "escalation_reason", "")
            escalation_reason = reason.value if hasattr(reason, "value") else str(reason)
            return {
                "ok": not bool(getattr(result, "requires_tier2", False))
                and not bool(getattr(result, "requires_tier_b_pause", False)),
                "simulated": False,
                "engine_tier": getattr(result, "engine_tier", "blood_tier0"),
                "http_status": getattr(result, "http_status", None),
                "final_url": getattr(result, "final_url", str(url)),
                "title": getattr(result, "title", ""),
                "fenced_text": fenced_text,
                "requires_tier2": bool(getattr(result, "requires_tier2", False)),
                "requires_tier_b_pause": bool(getattr(result, "requires_tier_b_pause", False)),
                "escalation_reason": escalation_reason,
                "latency_ms": float(getattr(result, "latency_ms", 0.0)),
                "shard_id": getattr(result, "shard_id", None),
                "redirect_hops": getattr(result, "redirect_hops", 0),
            }

        return {
            "ok": False,
            "simulated": False,
            "abstained": True,
            "requires_tier2": True,
            "escalation_reason": "BLOOD_BINARY_UNAVAILABLE",
            "error": "blood-browser MCP adapter unavailable; escalate to Tier-2",
        }

    def close_handle(self, handle: BackendHandle) -> None:
        handle.closed = True

    def close(self) -> None:
        if self._owned_adapter and self._adapter is not None:
            try:
                self._adapter.close()
            except Exception:
                pass
            self._adapter = None
            self._owned_adapter = False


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


def _safe_close_handle(driver: SessionBackendDriver, handle: BackendHandle) -> None:
    try:
        driver.close_handle(handle)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Session Pool
# ---------------------------------------------------------------------------


class GhostHandsSessionPool:
    """Thread-safe pool managing isolated and exclusive Ghost Hands sessions."""

    def __init__(
        self,
        drivers: Sequence[SessionBackendDriver] | None = None,
        kill_switch_path: Path | str | None = DEFAULT_KILL_SWITCH_PATH,
        telemetry_path: Path | str | None = DEFAULT_TELEMETRY_PATH,
        default_ttl_sec: float = 30.0,
        auto_reclaim_expired: bool = True,
        clock_monotonic: Callable[[], float] | None = None,
        host_desktop_lock_path: Path | str | None = None,
        allow_simulated: bool = False,
    ) -> None:
        if isinstance(default_ttl_sec, bool) or default_ttl_sec <= 0:
            raise ValueError(f"default_ttl_sec must be > 0, got {default_ttl_sec!r}")

        self._allow_simulated = bool(allow_simulated)

        driver_list: list[SessionBackendDriver]
        if drivers is None:
            driver_list = [
                HeadlessBrowserCdpDriver(allow_simulated=self._allow_simulated),
                VirtualDisplayContainerDriver(allow_simulated=self._allow_simulated),
                LocalDesktopExclusiveDriver(allow_simulated=self._allow_simulated),
                BloodBrowserMcpDriver(),
            ]
        else:
            driver_list = list(drivers)

        self._drivers: dict[str, SessionBackendDriver] = {}
        for driver in driver_list:
            if driver.name in self._drivers:
                raise ValueError(f"Duplicate backend driver registered: {driver.name!r}")
            if driver.name == BACKEND_LOCAL_DESKTOP_EXCLUSIVE:
                if type(driver.max_concurrency) is not int or driver.max_concurrency != 1:
                    raise ValueError(
                        f"{BACKEND_LOCAL_DESKTOP_EXCLUSIVE!r} driver strictly requires "
                        f"max_concurrency == 1, got {driver.max_concurrency!r}"
                    )
                if getattr(driver, "is_exclusive", True) is not True:
                    raise ValueError(
                        f"{BACKEND_LOCAL_DESKTOP_EXCLUSIVE!r} driver strictly requires "
                        f"is_exclusive == True, got {getattr(driver, 'is_exclusive')!r}"
                    )
                if not bool(driver.physical_cursor_shared):
                    raise ValueError(
                        f"{BACKEND_LOCAL_DESKTOP_EXCLUSIVE!r} driver strictly requires "
                        f"physical_cursor_shared == True"
                    )
            self._drivers[driver.name] = driver

        self._kill_switch_path = _as_optional_path(kill_switch_path)
        self._telemetry_path = _as_optional_path(telemetry_path)
        self._host_desktop_lock_path = (
            Path(host_desktop_lock_path).resolve()
            if host_desktop_lock_path is not None
            else _default_host_desktop_lock_path()
        )
        self._pool_id = f"pool-{os.getpid()}-{uuid.uuid4().hex}"
        self._default_ttl_sec = float(default_ttl_sec)
        self._auto_reclaim_expired = bool(auto_reclaim_expired)
        self._clock: Callable[[], float] = clock_monotonic or time.monotonic

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._io_lock = threading.Lock()

        self._leases: dict[str, _ActiveLease] = {}
        self._active_endpoints: dict[str, str] = {}
        self._allocating_counts: dict[str, int] = {}
        self._owned_host_desktop_lock = False
        self._tombstones: dict[str, str] = {}
        self._next_fencing_token = 0

        self._kill_switch_active = False
        self._kill_switch_reason: str | None = None
        self._kill_switch_persistence_error: str | None = None
        self._pending_receipts: list[dict[str, Any]] = []
        self._receipt_write_errors = 0

        self._peak_concurrency = 0
        self._contention_wait_total_ms = 0.0
        self._contention_wait_max_ms = 0.0
        self._contention_wait_count = 0

        self._revoked_leases_total = 0
        self._attempted_actions = 0
        self._succeeded_actions = 0
        self._abstained_actions = 0
        self._non_abstained_actions = 0
        self._failed_actions = 0
        self._simulated_actions = 0

    def __enter__(self) -> GhostHandsSessionPool:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Host-wide desktop lock helpers (same-process + cross-process)
    # ------------------------------------------------------------------

    def _host_desktop_lock_key(self) -> str:
        return str(self._host_desktop_lock_path)

    def _try_acquire_host_desktop_lock(self) -> bool:
        key = self._host_desktop_lock_key()
        with _HOST_DESKTOP_REGISTRY_LOCK:
            existing = _HOST_DESKTOP_REGISTRY.get(key)
            if existing is not None:
                return existing[0] == self._pool_id
            fh = _try_acquire_os_file_lock(self._host_desktop_lock_path)
            if fh is None:
                return False
            _HOST_DESKTOP_REGISTRY[key] = (self._pool_id, fh)
        with self._lock:
            self._owned_host_desktop_lock = True
        return True

    def _release_host_desktop_lock(self) -> None:
        key = self._host_desktop_lock_key()
        fh_to_release: Any = None
        with _HOST_DESKTOP_REGISTRY_LOCK:
            existing = _HOST_DESKTOP_REGISTRY.get(key)
            if existing is not None and existing[0] == self._pool_id:
                fh_to_release = existing[1]
                _HOST_DESKTOP_REGISTRY.pop(key, None)
        with self._lock:
            self._owned_host_desktop_lock = False
        if fh_to_release is not None:
            _release_os_file_lock(fh_to_release)

    def _is_host_desktop_lock_owned_by_self_locked(self) -> bool:
        if not self._owned_host_desktop_lock:
            return False
        key = self._host_desktop_lock_key()
        with _HOST_DESKTOP_REGISTRY_LOCK:
            existing = _HOST_DESKTOP_REGISTRY.get(key)
            return existing is not None and existing[0] == self._pool_id

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_exclusive_driver(self, driver: SessionBackendDriver) -> bool:
        return bool(driver.physical_cursor_shared or driver.max_concurrency == 1)

    def _uses_host_desktop_lock(self, driver: SessionBackendDriver) -> bool:
        return bool(
            driver.name == BACKEND_LOCAL_DESKTOP_EXCLUSIVE
            or driver.physical_cursor_shared
        )

    def _active_count_for_backend_locked(self, backend: str) -> int:
        return sum(1 for entry in self._leases.values() if entry.lease.backend == backend)

    def _reserved_count_for_backend_locked(self, backend: str) -> int:
        return self._active_count_for_backend_locked(backend) + self._allocating_counts.get(
            backend, 0
        )

    def _check_isolation_locked(self, entry: _ActiveLease) -> bool:
        if self._uses_host_desktop_lock(entry.driver):
            return (
                self._active_count_for_backend_locked(entry.lease.backend) == 1
                and self._is_host_desktop_lock_owned_by_self_locked()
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

    def _enqueue_receipt_locked(self, record: dict[str, Any]) -> None:
        self._pending_receipts.append(record)

    def _flush_pending_receipts(self) -> bool:
        """Flush buffered telemetry/revocation receipts outside `self._lock`."""
        if self._telemetry_path is None:
            with self._lock:
                self._pending_receipts.clear()
            return True

        with self._io_lock:
            with self._lock:
                if not self._pending_receipts:
                    return True
                batch = list(self._pending_receipts)
                batch_count = len(batch)

            payload = "".join(
                json.dumps(item, separators=(",", ":")) + "\n" for item in batch
            )
            try:
                self._telemetry_path.parent.mkdir(parents=True, exist_ok=True)
                with self._telemetry_path.open("a", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                with self._lock:
                    self._receipt_write_errors += 1
                return False

            with self._lock:
                # Only remove the prefix we actually wrote; preserve any newly appended receipts.
                del self._pending_receipts[:batch_count]
            return True

    def _append_telemetry(self, record: dict[str, Any]) -> bool:
        with self._lock:
            self._enqueue_receipt_locked(record)
        return self._flush_pending_receipts()

    def _write_kill_switch_file_atomic(self, reason: str) -> None:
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

    def _detach_lease_locked(
        self, session_id: str, tombstone_reason: str
    ) -> tuple[_ActiveLease | None, bool]:
        entry = self._leases.pop(session_id, None)
        if entry is None:
            return None, False
        if self._active_endpoints.get(entry.lease.display_endpoint) == session_id:
            self._active_endpoints.pop(entry.lease.display_endpoint, None)
        self._tombstones[session_id] = tombstone_reason
        if tombstone_reason == "revoked":
            entry.revoked = True
        need_unlock = self._uses_host_desktop_lock(entry.driver) and not any(
            self._uses_host_desktop_lock(other.driver)
            for other in self._leases.values()
        )
        return entry, need_unlock

    def _revoke_all_in_memory_locked(
        self, reason: str
    ) -> tuple[list[_ActiveLease], bool]:
        """Atomically revoke all logical leases in memory and buffer receipts.

        MUST be called with `self._lock` held. Does NO disk I/O and calls NO driver
        methods; notifies all capacity waiters immediately.
        """
        self._kill_switch_active = True
        if not self._leases:
            need_unlock = self._owned_host_desktop_lock and not any(
                count > 0 for count in self._allocating_counts.values()
            )
            self._cond.notify_all()
            return [], need_unlock

        now_utc = _format_utc(_utc_now())
        isolation_by_sid = {
            sid: self._check_isolation_locked(entry)
            for sid, entry in self._leases.items()
        }
        detached = list(self._leases.values())
        self._leases.clear()
        self._active_endpoints.clear()
        need_unlock = self._owned_host_desktop_lock

        for entry in detached:
            entry.revoked = True
            self._tombstones[entry.lease.session_id] = "revoked"
            self._enqueue_receipt_locked(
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
                    "isolation_verified": isolation_by_sid.get(
                        entry.lease.session_id, False
                    ),
                    "revoked": True,
                    "simulated": False,
                    "error": reason,
                }
            )

        self._revoked_leases_total += len(detached)
        self._cond.notify_all()
        return detached, need_unlock

    def _finalize_detached_revocations(
        self, detached: list[_ActiveLease], need_unlock: bool
    ) -> None:
        """Release host desktop lock, close driver handles, and flush receipts outside lock."""
        if need_unlock:
            self._release_host_desktop_lock()
        for entry in detached:
            _safe_close_handle(entry.driver, entry.handle)
        if detached:
            self._flush_pending_receipts()

    def _detect_and_revoke_if_killed(self) -> bool:
        """Check kill-switch state + external sentinel, revoking outside-lock safely."""
        file_exists = (
            self._kill_switch_path is not None and self._kill_switch_path.exists()
        )
        with self._cond:
            if not (self._kill_switch_active or file_exists):
                return False
            if not self._kill_switch_active:
                self._kill_switch_active = True
                self._kill_switch_reason = self._read_kill_switch_reason_best_effort()
            reason = self._kill_switch_reason or "kill_switch_active"
            detached, need_unlock = self._revoke_all_in_memory_locked(reason)

        self._finalize_detached_revocations(detached, need_unlock)
        return True

    def _reclaim_expired_locked(self) -> tuple[list[_ActiveLease], bool]:
        now_mono = self._clock()
        expired_ids = [
            sid for sid, entry in self._leases.items() if now_mono >= entry.expires_mono
        ]
        detached: list[_ActiveLease] = []
        need_unlock = False
        for sid in expired_ids:
            entry, rel = self._detach_lease_locked(sid, "expired")
            if entry is not None:
                detached.append(entry)
            if rel:
                need_unlock = True
        if expired_ids:
            self._cond.notify_all()
        return detached, need_unlock

    def _finalize_expired(self, detached: list[_ActiveLease], need_unlock: bool) -> None:
        if need_unlock:
            self._release_host_desktop_lock()
        for entry in detached:
            _safe_close_handle(entry.driver, entry.handle)

    def _record_contention_wait_locked(self, wait_ms: float) -> None:
        clamped = max(0.0, float(wait_ms))
        self._contention_wait_count += 1
        self._contention_wait_total_ms += clamped
        if clamped > self._contention_wait_max_ms:
            self._contention_wait_max_ms = clamped

    def _validate_active_lease_locked(
        self, session_id: str, fencing_token: int
    ) -> tuple[_ActiveLease, list[_ActiveLease], bool]:
        if type(fencing_token) is not int:
            raise FencingViolationError(
                f"Fencing token for session {session_id!r} must be an exact int, "
                f"got {type(fencing_token).__name__} ({fencing_token!r})"
            )
        reclaimed: list[_ActiveLease] = []
        reclaimed_unlock = False
        if self._auto_reclaim_expired:
            reclaimed, reclaimed_unlock = self._reclaim_expired_locked()
        entry = self._leases.get(session_id)
        if entry is None:
            reason = self._tombstones.get(session_id, "unknown")
            raise FencingViolationError(
                f"Session {session_id!r} is not active (state={reason}, token={fencing_token})"
            )
        if self._clock() >= entry.expires_mono:
            expired_entry, rel = self._detach_lease_locked(session_id, "expired")
            if expired_entry is not None:
                reclaimed.append(expired_entry)
            if rel:
                reclaimed_unlock = True
            self._cond.notify_all()
            return entry, reclaimed, reclaimed_unlock
        if fencing_token != entry.lease.fencing_token:
            raise FencingViolationError(
                f"Fencing token mismatch for session {session_id!r}: "
                f"got {fencing_token}, expected {entry.lease.fencing_token}"
            )
        return entry, reclaimed, reclaimed_unlock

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
        start_wall = time.monotonic()
        wall_deadline = start_wall + wait_timeout
        had_contention = False

        if self._detect_and_revoke_if_killed():
            raise KillSwitchTrippedError(
                f"Kill switch is active: {self._kill_switch_reason}"
            )

        with self._cond:
            driver = self._drivers.get(preferred_backend)
            if driver is None:
                raise BackendNotFoundError(
                    f"Backend driver not registered: {preferred_backend!r}"
                )
            is_exclusive = self._is_exclusive_driver(driver)
            uses_host_lock = self._uses_host_desktop_lock(driver)

        while True:
            if self._detect_and_revoke_if_killed():
                raise KillSwitchTrippedError(
                    f"Kill switch is active: {self._kill_switch_reason}"
                )

            reclaimed: list[_ActiveLease] = []
            reclaimed_unlock = False
            reserved = False
            reserved_host_lock = False

            with self._cond:
                if self._auto_reclaim_expired:
                    reclaimed, reclaimed_unlock = self._reclaim_expired_locked()

            if reclaimed or reclaimed_unlock:
                self._finalize_expired(reclaimed, reclaimed_unlock)

            with self._cond:
                if self._kill_switch_active:
                    raise KillSwitchTrippedError(
                        f"Kill switch is active: {self._kill_switch_reason}"
                    )

                local_full = (
                    self._reserved_count_for_backend_locked(preferred_backend)
                    >= driver.max_concurrency
                )

                if not local_full:
                    if uses_host_lock:
                        if self._try_acquire_host_desktop_lock():
                            reserved_host_lock = True
                            self._allocating_counts[preferred_backend] = (
                                self._allocating_counts.get(preferred_backend, 0) + 1
                            )
                            reserved = True
                    else:
                        self._allocating_counts[preferred_backend] = (
                            self._allocating_counts.get(preferred_backend, 0) + 1
                        )
                        reserved = True

                if not reserved:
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
                            continue
                        wait_for = min(
                            remaining, nearest_delta if nearest_delta > 0.0 else 0.005
                        )
                    else:
                        wait_for = min(remaining, 0.02)

                    self._cond.wait(timeout=wait_for)
                    continue

            # --- Allocate OUTSIDE pool state lock (P1 #4) ---
            session_id = f"gh-{uuid.uuid4().hex}"
            try:
                handle = driver.allocate(session_id, agent_id)
            except BaseException:
                with self._cond:
                    self._allocating_counts[preferred_backend] = max(
                        0, self._allocating_counts.get(preferred_backend, 1) - 1
                    )
                    self._cond.notify_all()
                if reserved_host_lock:
                    self._release_host_desktop_lock()
                raise

            # --- Re-check kill switch & sentinel BEFORE publication (P1 #5) ---
            file_exists = (
                self._kill_switch_path is not None and self._kill_switch_path.exists()
            )
            killed_during_alloc = False
            detached_on_kill: list[_ActiveLease] = []
            unlock_on_kill = False
            endpoint_collision = False

            with self._cond:
                self._allocating_counts[preferred_backend] = max(
                    0, self._allocating_counts.get(preferred_backend, 1) - 1
                )

                if self._kill_switch_active or file_exists:
                    killed_during_alloc = True
                    if not self._kill_switch_active:
                        self._kill_switch_active = True
                        self._kill_switch_reason = (
                            self._read_kill_switch_reason_best_effort()
                        )
                    detached_on_kill, unlock_on_kill = self._revoke_all_in_memory_locked(
                        self._kill_switch_reason or "kill_switch_active"
                    )
                elif handle.display_endpoint in self._active_endpoints:
                    endpoint_collision = True
                else:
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

            # Cleanup outside lock for rejected allocation
            if killed_during_alloc:
                if reserved_host_lock or unlock_on_kill:
                    self._release_host_desktop_lock()
                _safe_close_handle(driver, handle)
                self._finalize_detached_revocations(detached_on_kill, False)
                raise KillSwitchTrippedError(
                    f"Kill switch is active: {self._kill_switch_reason}"
                )

            if endpoint_collision:
                if reserved_host_lock:
                    self._release_host_desktop_lock()
                _safe_close_handle(driver, handle)
                if is_exclusive:
                    had_contention = True
                    remaining = wall_deadline - time.monotonic()
                    if remaining <= 0:
                        with self._cond:
                            waited_ms = (time.monotonic() - start_wall) * 1000.0
                            self._record_contention_wait_locked(waited_ms)
                        raise ExclusiveLeaseContentionError(
                            f"Exclusive display endpoint already active: "
                            f"{handle.display_endpoint!r}"
                        )
                    with self._cond:
                        self._cond.wait(timeout=min(remaining, 0.02))
                    continue
                raise PoolCapacityError(
                    f"Display endpoint already active: {handle.display_endpoint!r}"
                )

    def execute_action(
        self,
        session_id: str,
        fencing_token: int,
        action_kind: str,
        payload: dict[str, Any] | None = None,
        *,
        abstain: bool = False,
    ) -> ActionResult:
        if self._detect_and_revoke_if_killed():
            raise KillSwitchTrippedError(
                f"Kill switch is active: {self._kill_switch_reason}"
            )

        reclaimed: list[_ActiveLease] = []
        reclaimed_unlock = False
        isolation_verified = False
        lease_snap: SessionLease
        driver_snap: SessionBackendDriver
        handle_snap: BackendHandle
        entry: _ActiveLease

        with self._cond:
            entry, reclaimed, reclaimed_unlock = self._validate_active_lease_locked(
                session_id, fencing_token
            )
            expired_now = entry.lease.session_id not in self._leases
            if not expired_now:
                isolation_verified = self._check_isolation_locked(entry)
                if isolation_verified:
                    entry.in_flight += 1
                lease_snap = entry.lease
                driver_snap = entry.driver
                handle_snap = entry.handle

        if reclaimed or reclaimed_unlock:
            self._finalize_expired(reclaimed, reclaimed_unlock)

        if expired_now:
            raise FencingViolationError(
                f"Session {session_id!r} lease has expired (token={fencing_token})"
            )

        if not isolation_verified:
            now_utc = _format_utc(_utc_now())
            with self._cond:
                self._attempted_actions += 1
                self._failed_actions += 1
            record = {
                "timestamp_utc": now_utc,
                "session_id": lease_snap.session_id,
                "agent_id": lease_snap.agent_id,
                "backend": lease_snap.backend,
                "fencing_token": lease_snap.fencing_token,
                "action_kind": action_kind,
                "latency_ms": 0.0,
                "abstained": bool(abstain),
                "kill_switch_checked": True,
                "isolation_verified": False,
                "revoked": False,
                "simulated": False,
                "error": "isolation_violation",
            }
            self._append_telemetry(record)
            raise IsolationViolationError(
                f"isolation_violation: session {session_id!r} failed isolation check"
            )

        # --- Execute driver OUTSIDE pool state lock (P1 #4) ---
        t0 = self._clock()
        error_msg: str | None = None
        simulated = False
        driver_result: Any = None
        try:
            if not abstain:
                driver_result = driver_snap.execute(handle_snap, action_kind, payload)
                if isinstance(driver_result, dict):
                    simulated = bool(driver_result.get("simulated", False))
                if simulated and not self._allow_simulated:
                    raise GhostHandsPoolError(
                        "Simulated driver execution refused: set allow_simulated=True to opt in"
                    )
        except Exception as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            latency_ms = max(0.0, (self._clock() - t0) * 1000.0)
            now_utc = _format_utc(_utc_now())
            with self._cond:
                entry.in_flight = max(0, entry.in_flight - 1)
                was_revoked = entry.revoked
                self._attempted_actions += 1
                if abstain:
                    self._abstained_actions += 1
                elif error_msg is None:
                    self._succeeded_actions += 1
                    self._non_abstained_actions += 1
                    if simulated:
                        self._simulated_actions += 1
                else:
                    self._failed_actions += 1
                self._cond.notify_all()

            record = {
                "timestamp_utc": now_utc,
                "session_id": lease_snap.session_id,
                "agent_id": lease_snap.agent_id,
                "backend": lease_snap.backend,
                "fencing_token": lease_snap.fencing_token,
                "action_kind": action_kind,
                "latency_ms": latency_ms,
                "abstained": bool(abstain),
                "kill_switch_checked": True,
                "isolation_verified": isolation_verified,
                "revoked": was_revoked,
                "simulated": simulated,
                "error": error_msg,
            }
            self._append_telemetry(record)

        driver_abstained = bool(abstain)
        driver_error: str | None = None
        if isinstance(driver_result, dict):
            if driver_result.get("abstained") is True:
                driver_abstained = True
            if driver_result.get("ok") is False or driver_result.get("error"):
                driver_error = str(driver_result.get("error") or "driver_returned_not_ok")
        final_error = error_msg or driver_error
        return ActionResult(
            timestamp_utc=record["timestamp_utc"],
            session_id=lease_snap.session_id,
            agent_id=lease_snap.agent_id,
            backend=lease_snap.backend,
            fencing_token=lease_snap.fencing_token,
            action_kind=action_kind,
            latency_ms=record["latency_ms"],
            abstained=driver_abstained,
            kill_switch_checked=True,
            isolation_verified=isolation_verified,
            display_endpoint=lease_snap.display_endpoint,
            revoked=was_revoked,
            simulated=simulated,
            error=final_error,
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

        if self._detect_and_revoke_if_killed():
            raise KillSwitchTrippedError(
                f"Kill switch is active: {self._kill_switch_reason}"
            )

        reclaimed: list[_ActiveLease] = []
        reclaimed_unlock = False
        updated_lease: SessionLease | None = None

        with self._cond:
            entry, reclaimed, reclaimed_unlock = self._validate_active_lease_locked(
                session_id, fencing_token
            )
            expired_now = entry.lease.session_id not in self._leases
            if not expired_now:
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

        if reclaimed or reclaimed_unlock:
            self._finalize_expired(reclaimed, reclaimed_unlock)

        if updated_lease is None:
            raise FencingViolationError(
                f"Session {session_id!r} lease has expired (token={fencing_token})"
            )
        return updated_lease

    def release(self, session_id: str, fencing_token: int) -> None:
        if type(fencing_token) is not int:
            raise FencingViolationError(
                f"Fencing token for session {session_id!r} must be an exact int, "
                f"got {type(fencing_token).__name__} ({fencing_token!r})"
            )
        detached: list[_ActiveLease] = []
        need_unlock = False
        expired_now = False

        with self._cond:
            entry, reclaimed, reclaimed_unlock = self._validate_active_lease_locked(
                session_id, fencing_token
            )
            detached.extend(reclaimed)
            need_unlock = need_unlock or reclaimed_unlock
            expired_now = entry.lease.session_id not in self._leases
            if not expired_now:
                rel_entry, rel_unlock = self._detach_lease_locked(session_id, "released")
                if rel_entry is not None:
                    detached.append(rel_entry)
                if rel_unlock:
                    need_unlock = True
                self._cond.notify_all()

        self._finalize_expired(detached, need_unlock)
        if expired_now:
            raise FencingViolationError(
                f"Session {session_id!r} lease has expired (token={fencing_token})"
            )

    def trigger_kill_switch(self, reason: str = "manual_trigger") -> int:
        # 1. Revoke ALL logical ownership in memory FIRST & notify waiters (P0 #2)
        with self._cond:
            self._kill_switch_active = True
            self._kill_switch_reason = reason
            detached, need_unlock = self._revoke_all_in_memory_locked(reason)

        # 2. Release host lock, close driver handles, flush receipts OUTSIDE pool lock (P1 #4)
        self._finalize_detached_revocations(detached, need_unlock)

        # 3. Persist kill-switch sentinel file atomically OUTSIDE pool lock
        sentinel_error: OSError | None = None
        try:
            self._write_kill_switch_file_atomic(reason)
        except OSError as exc:
            sentinel_error = exc
            with self._lock:
                self._kill_switch_persistence_error = f"{type(exc).__name__}: {exc}"

        if sentinel_error is not None:
            raise sentinel_error
        return len(detached)

    def is_kill_switch_active(self) -> bool:
        return self._detect_and_revoke_if_killed()

    def status(self) -> dict[str, Any]:
        kill_switch_active = self._detect_and_revoke_if_killed()
        # Retry flushing any buffered receipts on status check (P0 #2)
        self._flush_pending_receipts()

        reclaimed: list[_ActiveLease] = []
        reclaimed_unlock = False
        with self._cond:
            if self._auto_reclaim_expired:
                reclaimed, reclaimed_unlock = self._reclaim_expired_locked()
        if reclaimed or reclaimed_unlock:
            self._finalize_expired(reclaimed, reclaimed_unlock)

        with self._cond:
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
                self._non_abstained_actions / self._attempted_actions
                if self._attempted_actions > 0
                else 0.0
            )

            if kill_switch_active:
                healthy = False
                health_reason = f"kill_switch_active: {self._kill_switch_reason}"
            elif self._attempted_actions > 0 and self._non_abstained_actions == 0:
                healthy = False
                health_reason = (
                    "all_actions_abstained"
                    if self._abstained_actions == self._attempted_actions
                    else "no_successful_actions"
                )
            elif self._failed_actions > 0 and self._succeeded_actions == 0:
                healthy = False
                health_reason = "no_successful_actions"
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
                "kill_switch_persistence_error": self._kill_switch_persistence_error,
                "revoked_leases_total": self._revoked_leases_total,
                "pending_receipts_count": len(self._pending_receipts),
                "receipt_write_errors": self._receipt_write_errors,
                "total_actions": self._attempted_actions,
                "attempted_actions": self._attempted_actions,
                "succeeded_actions": self._succeeded_actions,
                "abstained_actions": self._abstained_actions,
                "non_abstained_actions": self._non_abstained_actions,
                "failed_actions": self._failed_actions,
                "simulated_actions": self._simulated_actions,
                "effective_action_rate": effective_action_rate,
                "healthy": healthy,
                "health_reason": health_reason,
            }

    def close(self) -> None:
        detached: list[_ActiveLease] = []
        need_unlock = False
        with self._cond:
            for session_id in list(self._leases.keys()):
                entry, rel = self._detach_lease_locked(session_id, "released")
                if entry is not None:
                    detached.append(entry)
                if rel:
                    need_unlock = True
            if self._owned_host_desktop_lock:
                need_unlock = True
            self._cond.notify_all()
        self._finalize_expired(detached, need_unlock)

    def run_visual_pr_gate(
        self,
        baseline: Any,
        candidate: Any,
        *,
        config: Any = None,
        mode: str = "headless_ci",
        target_label: str = "frame",
        ask_pack_fn: Any = None,
    ) -> Any:
        """Run VisualPrGate after verifying the pool kill switch is not active."""
        if self.is_kill_switch_active():
            raise KillSwitchTrippedError(
                f"Kill switch is active: {self._kill_switch_reason}"
            )
        from fractalpus.ghost_hands.visual_pr_gate import (
            run_visual_pr_gate as _run_visual_pr_gate,
        )

        return _run_visual_pr_gate(
            baseline,
            candidate,
            config=config,
            mode=mode,
            target_label=target_label,
            ask_pack_fn=ask_pack_fn,
        )

    def run_experiential_tdd_theater_check(
        self,
        backend: str,
        agent_id: str,
        probe_fn: Callable[[SessionLease, dict[str, Any]], dict[str, Any]] | None = None,
        *,
        check_id: str = "ui_runtime_probe",
        surface: str = "ui_runtime",
        payload: dict[str, Any] | None = None,
        witness_fn: Callable[[Any], bool] | None = None,
        defect_mutant: Any = None,
        clean_impl: Any = None,
        manifest: Any = None,
        require_live_execution: bool = True,
        declared_all_pass: bool = False,
        ttl_sec: float | None = None,
    ) -> Any:
        """Execute an isolated, privacy-checked UI/runtime probe and evaluate it with eval_firewall."""
        if self.is_kill_switch_active():
            raise KillSwitchTrippedError(
                f"Kill switch is active: {self._kill_switch_reason}"
            )
        from fractalpus.eval_firewall import (
            ExperientialCheckResult,
            check_synthetic_privacy_rail,
            evaluate_experiential_tdd_theater_oracle,
            sha256_canonical,
        )

        safe_payload = dict(payload or {})
        rail_ok, rail_violations = check_synthetic_privacy_rail(safe_payload)
        if not rail_ok:
            raise ValueError(f"hard_privacy_rail_violation:{','.join(rail_violations)}")

        lease = self.acquire(agent_id, preferred_backend=backend, ttl_sec=ttl_sec)
        release_error: str | None = None
        revoked_during_probe = False
        try:
            if probe_fn is not None:
                try:
                    raw = dict(probe_fn(lease, safe_payload) or {})
                except Exception as exc:
                    raw = {
                        "ok": False,
                        "simulated": False,
                        "reason": f"probe_error:{exc.__class__.__name__}",
                    }
            else:
                exec_res = self.execute_action(
                    lease.session_id,
                    lease.fencing_token,
                    "experiential_probe",
                    payload=safe_payload,
                )
                revoked_during_probe = bool(exec_res.revoked)
                raw = {
                    "ok": (not exec_res.abstained) and (not exec_res.revoked) and (exec_res.error is None),
                    "simulated": bool(exec_res.simulated),
                    "reason": exec_res.error or (
                        "revoked" if exec_res.revoked else ("abstained" if exec_res.abstained else "executed")
                    ),
                }
        finally:
            try:
                self.release(lease.session_id, lease.fencing_token)
            except GhostHandsPoolError as exc:
                release_error = f"lease_release_failed:{exc.__class__.__name__}"

        # Fail closed if kill switch tripped, lease was revoked, or fencing release failed.
        if self.is_kill_switch_active() or revoked_during_probe or release_error is not None:
            passed = False
            simulated = raw.get("simulated") if type(raw.get("simulated")) is bool else False
            reason = release_error or (
                "kill_switch_active_during_probe" if self.is_kill_switch_active() else "lease_revoked_during_probe"
            )
            privacy_mode = str(raw.get("privacy_mode") or "synthetic_local_only")
        else:
            raw_passed = raw["passed"] if "passed" in raw else raw.get("ok", None)
            raw_simulated = raw.get("simulated", None)
            if type(raw_passed) is not bool or type(raw_simulated) is not bool:
                passed = False
                simulated = True
                reason = "malformed_probe_bool_fields"
            else:
                passed = raw_passed
                simulated = raw_simulated
                reason = str(raw.get("reason") or ("ok" if passed else "check_failed"))
            privacy_mode = str(raw.get("privacy_mode") or "synthetic_local_only")
        evidence_digest = str(
            raw.get("evidence_digest")
            or sha256_canonical(
                {
                    "check_id": check_id,
                    "surface": surface,
                    "backend": backend,
                    "passed": passed,
                    "simulated": simulated,
                    "reason": reason,
                }
            )
        )
        check = ExperientialCheckResult(
            check_id=check_id,
            surface=surface,
            passed=passed,
            simulated=simulated,
            privacy_mode=privacy_mode,
            evidence_digest=evidence_digest,
            reason=reason,
        )
        return evaluate_experiential_tdd_theater_oracle(
            [check],
            witness_fn=witness_fn,
            defect_mutant=defect_mutant,
            clean_impl=clean_impl,
            manifest=manifest,
            require_live_execution=require_live_execution,
            declared_all_pass=declared_all_pass,
        )


def validate_synthetic_capture_payload(payload: dict[str, Any] | None) -> tuple[bool, tuple[str, ...]]:
    """Validate that a Ghost Hands probe payload obeys the Hard Privacy Rail (synthetic/local-only)."""
    from fractalpus.eval_firewall import check_synthetic_privacy_rail

    return check_synthetic_privacy_rail(dict(payload or {}))


def run_experiential_tdd_theater_check(
    pool: GhostHandsSessionPool,
    backend: str,
    agent_id: str,
    probe_fn: Callable[[SessionLease, dict[str, Any]], dict[str, Any]] | None = None,
    **kwargs: Any,
) -> Any:
    """Module-level delegation to ``GhostHandsSessionPool.run_experiential_tdd_theater_check``."""
    return pool.run_experiential_tdd_theater_check(
        backend,
        agent_id,
        probe_fn,
        **kwargs,
    )


def run_visual_pr_gate(
    baseline: Any,
    candidate: Any,
    *,
    config: Any = None,
    mode: str = "headless_ci",
    target_label: str = "frame",
    ask_pack_fn: Any = None,
) -> Any:
    """Module-level delegation to ``fractalpus.ghost_hands.visual_pr_gate.run_visual_pr_gate``."""
    from fractalpus.ghost_hands.visual_pr_gate import (
        run_visual_pr_gate as _run_visual_pr_gate,
    )

    return _run_visual_pr_gate(
        baseline,
        candidate,
        config=config,
        mode=mode,
        target_label=target_label,
        ask_pack_fn=ask_pack_fn,
    )
