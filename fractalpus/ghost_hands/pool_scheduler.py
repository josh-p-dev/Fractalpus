"""PoolScheduler for Ghost Hands tier concurrency, fencing leases, budgets, and circuit breakers."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import random
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any, TypeVar
import uuid

from fractalpus.budget.ledger import (
    BudgetLedger,
    InsufficientBudgetError,
    ReservationHandle,
    ReservationStateError,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.errors import (
    BudgetExhaustedError,
    GhostHandsError,
    KillSwitchError,
    PermissionDeniedError,
    TerminalUIError,
    is_terminal_error,
)
from fractalpus.ghost_hands.seat_lease_bridge import (
    DEFAULT_TTL_MS,
    InputLeaseArbiterClient,
    SeatLeaseBrokerClient,
)

T = TypeVar("T")

_VALID_TIERS = (0, 1, 2, 3)
_MAX_TX_RETRIES = 8

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except Exception:  # pragma: no cover - fallback when run outside repo root
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

JEV_MODEL_NAME = MODEL_SLUG_JEV_1_16_0
JEV_PRICING_TIER = "TypeSafe Std 2027"
JEV_INPUT_USD_PER_MILLION_TOKENS = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_OUTPUT_USD_PER_MILLION_TOKENS = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_MEASURED_TEXT_P50_MS = 134.5
JEV_MEASURED_VISION_P50_MS = 402.0
JEV_MEASURED_VISION_P95_MS = 2037.0
DEFAULT_JEV_VISION_INPUT_TOKENS = 2000


def estimate_jev_cost_usd(
    input_tokens: int = DEFAULT_JEV_VISION_INPUT_TOKENS,
    output_tokens: int = 0,
) -> float:
    """Estimate hosted jev-1.16.0 API cost in USD.

    Delegates to ``fractalpus.budget.ledger.estimate_hosted_jev_cost_usd`` as
    the single source of truth for TypeSafe Std 2027 pricing rates.
    """
    if isinstance(input_tokens, bool) or not isinstance(input_tokens, int) or input_tokens < 0:
        raise ValueError(f"input_tokens must be a non-negative int, got {input_tokens!r}")
    if isinstance(output_tokens, bool) or not isinstance(output_tokens, int) or output_tokens < 0:
        raise ValueError(f"output_tokens must be a non-negative int, got {output_tokens!r}")
    cost = estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
    assert cost is not None
    return float(cost)


DEFAULT_TIER3_ESTIMATED_COST_USD = estimate_jev_cost_usd(DEFAULT_JEV_VISION_INPUT_TOKENS)


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.pool_scheduler"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def probe_live_host_headroom() -> dict[str, Any]:
    """Probe live host CPU and memory headroom without imposing static caps."""
    cpu_count = os.cpu_count()
    ram_total_bytes: int | None = None
    ram_available_bytes: int | None = None

    if sys.platform == "win32":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                ram_total_bytes = int(stat.ullTotalPhys)
                ram_available_bytes = int(stat.ullAvailPhys)
        except Exception:
            ram_total_bytes = None
            ram_available_bytes = None
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                parsed: dict[str, int] = {}
                for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if ":" not in line:
                        continue
                    key, rest = line.split(":", 1)
                    parts = rest.strip().split()
                    if parts and parts[0].isdigit():
                        parsed[key.strip()] = int(parts[0]) * 1024
                ram_total_bytes = parsed.get("MemTotal")
                ram_available_bytes = parsed.get("MemAvailable")
            except OSError:
                ram_total_bytes = None
                ram_available_bytes = None

    return {
        "cpu_count": cpu_count,
        "ram_total_bytes": ram_total_bytes,
        "ram_available_bytes": ram_available_bytes,
        "platform": sys.platform,
    }


def compute_headroom_slots(
    headroom: Mapping[str, Any] | None = None,
    *,
    per_slot_ram_mb: float = 32.0,
    min_free_ram_gb: float = 2.0,
    min_slots: int = 1,
) -> int:
    """Compute dynamic concurrency slots from live host RAM headroom with no static cap."""
    if (
        isinstance(per_slot_ram_mb, bool)
        or not isinstance(per_slot_ram_mb, (int, float))
        or per_slot_ram_mb <= 0
    ):
        raise ValueError(f"per_slot_ram_mb must be > 0, got {per_slot_ram_mb!r}")
    if (
        isinstance(min_free_ram_gb, bool)
        or not isinstance(min_free_ram_gb, (int, float))
        or min_free_ram_gb < 0
    ):
        raise ValueError(f"min_free_ram_gb must be >= 0, got {min_free_ram_gb!r}")
    if isinstance(min_slots, bool) or not isinstance(min_slots, int) or min_slots < 1:
        raise ValueError(f"min_slots must be an int >= 1, got {min_slots!r}")

    resolved_headroom = probe_live_host_headroom() if headroom is None else headroom
    ram_available_bytes = resolved_headroom.get("ram_available_bytes")
    if (
        ram_available_bytes is not None
        and not isinstance(ram_available_bytes, bool)
        and isinstance(ram_available_bytes, (int, float))
    ):
        usable_bytes = max(
            0.0, float(ram_available_bytes) - float(min_free_ram_gb) * (1024**3)
        )
        slots = max(min_slots, int(usable_bytes // (float(per_slot_ram_mb) * (1024**2))))
        _emit_ghost_hands_decision_effect(
            action="compute_headroom_slots",
            consumer_id="PoolScheduler",
            activation_mechanism="dynamic_ram_headroom_sizing",
            before=f"ram_available_bytes={int(ram_available_bytes)}",
            after=f"slots={slots}",
            receipt_id=f"headroom:{slots}:{per_slot_ram_mb}",
            effective=True,
            detail={"slots": slots, "per_slot_ram_mb": per_slot_ram_mb},
        )
        return slots

    cpu_count = resolved_headroom.get("cpu_count")
    if isinstance(cpu_count, bool) or not isinstance(cpu_count, int) or cpu_count < 1:
        cpu_count = os.cpu_count() or 4
    slots = max(min_slots, cpu_count * 4)
    _emit_ghost_hands_decision_effect(
        action="compute_headroom_slots",
        consumer_id="PoolScheduler",
        activation_mechanism="dynamic_cpu_headroom_sizing",
        before=f"cpu_count={cpu_count}",
        after=f"slots={slots}",
        receipt_id=f"headroom:{slots}:{per_slot_ram_mb}",
        effective=True,
        detail={"slots": slots, "per_slot_ram_mb": per_slot_ram_mb},
    )
    return slots


SURFACE_DESKTOP_HDESK = "desktop_hdesk"
SURFACE_DESKTOP_WATCHABLE_VD = "desktop_watchable_vd"
SURFACE_BROWSER_TAB_GROUP = "browser_tab_group"
VALID_SURFACE_KINDS: tuple[str, ...] = (
    SURFACE_DESKTOP_HDESK,
    SURFACE_DESKTOP_WATCHABLE_VD,
    SURFACE_BROWSER_TAB_GROUP,
)


@dataclass(frozen=True)
class TierLease:
    """Immutable lease record carrying a monotonic fencing token."""

    lease_id: str
    worker_id: str
    app_origin: str
    tier: int
    fencing_token: int
    acquired_at: float
    expires_at: float


@dataclass(frozen=True)
class SurfaceSlotLease:
    """Immutable surface-slot lease carrying isolation metadata and fencing token."""

    lease_id: str
    worker_id: str
    app_origin: str
    surface_kind: str
    surface_id: str
    fencing_token: int
    acquired_at: float
    expires_at: float
    focus_isolated: bool
    watchable_vd_id: str | None = None
    tab_group_id: str | None = None
    metadata: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class ClipboardLease:
    """Immutable exclusive clipboard lease carrying a monotonic fencing token."""

    lease_id: str
    worker_id: str
    surface_id: str
    fencing_token: int
    acquired_at: float
    expires_at: float


class PoolScheduler:
    """Thread-safe scheduler with isolated tier pools, SQLite WAL leases, and budgets."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        tier0_2_slots: int | None = None,
        tier3_vision_slots: int | None = None,
        headroom_probe: Callable[[], Mapping[str, Any]] = probe_live_host_headroom,
        per_slot_ram_mb: float = 32.0,
        tier3_per_slot_ram_mb: float = 512.0,
        paid_budget_usd: float | None = None,
        budget_ledger: BudgetLedger | None = None,
        budget_scope_key: str = f"ghost_hands:tier3:{JEV_MODEL_NAME}",
        circuit_breaker_threshold: int = 5,
        circuit_breaker_cooldown_sec: float = 30.0,
        kill_switch: Callable[[], bool] | None = None,
        desktop_hdesk_slots: int | None = None,
        desktop_watchable_vd_slots: int | None = None,
        browser_tab_group_slots: int | None = None,
        clipboard_slots: int = 1,
        input_lease_arbiter: SeatLeaseBrokerClient | None = None,
    ) -> None:
        if (
            isinstance(per_slot_ram_mb, bool)
            or not isinstance(per_slot_ram_mb, (int, float))
            or per_slot_ram_mb <= 0
        ):
            raise ValueError(f"per_slot_ram_mb must be > 0, got {per_slot_ram_mb!r}")
        if (
            isinstance(tier3_per_slot_ram_mb, bool)
            or not isinstance(tier3_per_slot_ram_mb, (int, float))
            or tier3_per_slot_ram_mb <= 0
        ):
            raise ValueError(
                f"tier3_per_slot_ram_mb must be > 0, got {tier3_per_slot_ram_mb!r}"
            )
        if tier0_2_slots is not None and (
            isinstance(tier0_2_slots, bool)
            or not isinstance(tier0_2_slots, int)
            or tier0_2_slots < 1
        ):
            raise ValueError(f"tier0_2_slots must be >= 1, got {tier0_2_slots}")
        if tier3_vision_slots is not None and (
            isinstance(tier3_vision_slots, bool)
            or not isinstance(tier3_vision_slots, int)
            or tier3_vision_slots < 1
        ):
            raise ValueError(
                f"tier3_vision_slots must be >= 1, got {tier3_vision_slots}"
            )
        if paid_budget_usd is not None and (
            isinstance(paid_budget_usd, bool)
            or not isinstance(paid_budget_usd, (int, float))
            or paid_budget_usd < 0.0
        ):
            raise ValueError(
                f"paid_budget_usd must be >= 0.0, got {paid_budget_usd!r}"
            )
        if not isinstance(budget_scope_key, str) or not budget_scope_key.strip():
            raise ValueError("budget_scope_key must be a non-empty string")
        if circuit_breaker_threshold < 1:
            raise ValueError(
                f"circuit_breaker_threshold must be >= 1, got {circuit_breaker_threshold}"
            )
        if circuit_breaker_cooldown_sec < 0.0:
            raise ValueError(
                "circuit_breaker_cooldown_sec must be >= 0.0, "
                f"got {circuit_breaker_cooldown_sec}"
            )
        if desktop_hdesk_slots is not None and (
            isinstance(desktop_hdesk_slots, bool)
            or not isinstance(desktop_hdesk_slots, int)
            or desktop_hdesk_slots < 1
        ):
            raise ValueError(
                f"desktop_hdesk_slots must be None or >= 1, got {desktop_hdesk_slots!r}"
            )
        if desktop_watchable_vd_slots is not None and (
            isinstance(desktop_watchable_vd_slots, bool)
            or not isinstance(desktop_watchable_vd_slots, int)
            or desktop_watchable_vd_slots < 1
        ):
            raise ValueError(
                "desktop_watchable_vd_slots must be None or >= 1, "
                f"got {desktop_watchable_vd_slots!r}"
            )
        if browser_tab_group_slots is not None and (
            isinstance(browser_tab_group_slots, bool)
            or not isinstance(browser_tab_group_slots, int)
            or browser_tab_group_slots < 1
        ):
            raise ValueError(
                "browser_tab_group_slots must be None or >= 1, "
                f"got {browser_tab_group_slots!r}"
            )
        if isinstance(clipboard_slots, bool) or clipboard_slots != 1:
            raise ValueError(
                f"clipboard_slots must be strictly 1, got {clipboard_slots!r}"
            )

        self._db_path = str(db_path)
        self._is_memory = self._db_path == ":memory:"
        if not self._is_memory:
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._headroom_probe = headroom_probe
        self._tier0_2_dynamic = tier0_2_slots is None
        self._tier3_dynamic = tier3_vision_slots is None
        self._per_slot_ram_mb = float(per_slot_ram_mb)
        self._tier3_per_slot_ram_mb = float(tier3_per_slot_ram_mb)

        initial_headroom = (
            self._headroom_probe()
            if (self._tier0_2_dynamic or self._tier3_dynamic)
            else None
        )
        self._tier0_2_slots = (
            compute_headroom_slots(
                initial_headroom,
                per_slot_ram_mb=self._per_slot_ram_mb,
                min_slots=1,
            )
            if tier0_2_slots is None
            else int(tier0_2_slots)
        )
        self._tier3_vision_slots = (
            compute_headroom_slots(
                initial_headroom,
                per_slot_ram_mb=self._tier3_per_slot_ram_mb,
                min_slots=1,
            )
            if tier3_vision_slots is None
            else int(tier3_vision_slots)
        )
        self._cb_threshold = int(circuit_breaker_threshold)
        self._cb_cooldown_sec = float(circuit_breaker_cooldown_sec)
        self._kill_switch = kill_switch

        # Separate bounded semaphores so Tier-3 vision never starves Tier 0-2.
        self._tier0_2_sem = threading.BoundedSemaphore(self._tier0_2_slots)
        self._tier3_sem = threading.BoundedSemaphore(self._tier3_vision_slots)

        self._stats_lock = threading.Lock()
        self._tier0_2_in_use = 0
        self._tier3_in_use = 0
        self._total_executions = 0
        self._terminal_errors = 0
        self._total_leases_issued = 0
        self._last_fencing_token = 0

        self._cb_lock = threading.Lock()
        self._circuit_breakers: dict[str, dict[str, Any]] = {}

        self._budget_lock = threading.Lock()
        self._budget_scope_key = budget_scope_key.strip()
        self._budget_temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if budget_ledger is None:
            if self._is_memory:
                self._budget_temp_dir = tempfile.TemporaryDirectory(
                    prefix="pool_sched_budget_"
                )
                ledger_path = Path(self._budget_temp_dir.name) / "budget.sqlite"
            else:
                db_file = Path(self._db_path)
                ledger_path = db_file.with_name(f"{db_file.stem}_budget.sqlite")
            self._budget_ledger = BudgetLedger(ledger_path)
            self._owns_budget_ledger = True
        else:
            self._budget_ledger = budget_ledger
            self._owns_budget_ledger = False

        if paid_budget_usd is not None:
            self._budget_ledger.set_cap(
                self._budget_scope_key, float(paid_budget_usd)
            )
        elif budget_ledger is None:
            self._budget_ledger.set_cap(self._budget_scope_key, 0.0)
        else:
            try:
                self._budget_ledger.snapshot(self._budget_scope_key)
            except ValueError:
                self._budget_ledger.set_cap(self._budget_scope_key, 0.0)

        init_budget_snap = self._budget_ledger.snapshot(self._budget_scope_key)
        self._paid_spend_adjustment_usd = 0.0
        self._paid_budget_usd = init_budget_snap.cap_usd
        self._cached_paid_spent_usd = init_budget_snap.spent_usd
        self._paid_reserved_usd = init_budget_snap.active_reserved_usd

        self._surface_capacity: dict[str, int | None] = {
            SURFACE_DESKTOP_HDESK: (
                int(desktop_hdesk_slots) if desktop_hdesk_slots is not None else None
            ),
            SURFACE_DESKTOP_WATCHABLE_VD: (
                int(desktop_watchable_vd_slots)
                if desktop_watchable_vd_slots is not None
                else None
            ),
            SURFACE_BROWSER_TAB_GROUP: (
                int(browser_tab_group_slots)
                if browser_tab_group_slots is not None
                else None
            ),
        }
        self._clipboard_slots = int(clipboard_slots)

        self._surface_lock = threading.Lock()
        self._surface_cond = threading.Condition(self._surface_lock)
        self._surface_in_use: dict[str, int] = {
            kind: 0 for kind in VALID_SURFACE_KINDS
        }
        self._active_surface_leases: dict[str, SurfaceSlotLease] = {}
        self._active_surface_by_key: dict[str, SurfaceSlotLease] = {}
        self._reserved_surface_keys: set[str] = set()
        self._next_surface_ticket = 0
        self._surface_kind_waiters: dict[str, deque[tuple[int, str]]] = {
            kind: deque() for kind in VALID_SURFACE_KINDS
        }
        self._surface_key_waiters: dict[str, deque[int]] = {}
        self._surface_leases_issued = 0
        self._peak_surface_concurrency = 0
        self._focus_collision_rejections = 0
        self._surface_contention_timeouts = 0
        self._fair_queue_grants = 0
        self._fair_queue_wait_ms_max = 0.0
        self._fair_queue_wait_ms_total = 0.0
        self._watchable_vd_status: dict[str, dict[str, Any]] = {}

        self._clipboard_lock = threading.Lock()
        self._clipboard_cond = threading.Condition(self._clipboard_lock)
        self._active_clipboard_lease: ClipboardLease | None = None
        self._clipboard_reserved = False
        self._clipboard_waiters: deque[int] = deque()
        self._next_clipboard_ticket = 0
        self._clipboard_leases_issued = 0
        self._clipboard_collision_rejections = 0

        if input_lease_arbiter is None:
            self._input_lease_arbiter: SeatLeaseBrokerClient = InputLeaseArbiterClient()
            self._owns_input_lease_arbiter = True
        else:
            self._input_lease_arbiter = input_lease_arbiter
            self._owns_input_lease_arbiter = False

        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: list[sqlite3.Connection] = []
        self._memory_conn: sqlite3.Connection | None = None
        self._memory_tx_lock = threading.Lock()
        self._closed = False

        try:
            self._init_schema()
        except BaseException:
            if self._owns_budget_ledger:
                try:
                    self._budget_ledger.close()
                except Exception:
                    pass
                if self._budget_temp_dir is not None:
                    self._budget_temp_dir.cleanup()
                    self._budget_temp_dir = None
            raise

    def _open_connection(self) -> sqlite3.Connection:
        if self._closed:
            raise GhostHandsError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
        if self._is_memory:
            with self._conns_lock:
                if self._closed:
                    raise GhostHandsError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
                if self._memory_conn is None:
                    conn = sqlite3.connect(
                        ":memory:",
                        timeout=5.0,
                        isolation_level=None,
                        check_same_thread=False,
                    )
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    conn.execute("PRAGMA busy_timeout=5000")
                    self._memory_conn = conn
                    self._conns.append(conn)
                return self._memory_conn

        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        with self._conns_lock:
            if self._closed:
                conn.close()
                raise GhostHandsError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
            self._conns.append(conn)
        self._local.conn = conn
        return conn

    def _run_write_tx(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise GhostHandsError("PoolScheduler is closed", code="SCHEDULER_CLOSED")

        def _execute_with_retry() -> T:
            last_error: sqlite3.OperationalError | None = None
            for attempt in range(_MAX_TX_RETRIES):
                conn = self._open_connection()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    result = fn(conn)
                    conn.execute("COMMIT")
                    return result
                except sqlite3.OperationalError as exc:
                    if conn.in_transaction:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < (
                        _MAX_TX_RETRIES - 1
                    ):
                        last_error = exc
                        backoff = min(0.5, 0.005 * (2**attempt))
                        time.sleep(backoff + random.uniform(0.0, 0.005))
                        continue
                    raise
                except BaseException:
                    if conn.in_transaction:
                        try:
                            conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    raise
            assert last_error is not None
            raise last_error

        if self._is_memory:
            with self._memory_tx_lock:
                return _execute_with_retry()
        return _execute_with_retry()

    def _init_schema(self) -> None:
        def _create(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pool_meta (
                    key TEXT PRIMARY KEY,
                    value INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO pool_meta(key, value) "
                "VALUES ('next_fencing_token', 0)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pool_leases (
                    lease_id TEXT PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    app_origin TEXT NOT NULL,
                    tier INTEGER NOT NULL,
                    fencing_token INTEGER NOT NULL UNIQUE,
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    released INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_pool_leases_lookup
                ON pool_leases(app_origin, tier, released, expires_at)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS surface_leases (
                    lease_id TEXT PRIMARY KEY,
                    worker_id TEXT NOT NULL,
                    app_origin TEXT NOT NULL,
                    surface_kind TEXT NOT NULL,
                    surface_id TEXT NOT NULL,
                    fencing_token INTEGER NOT NULL UNIQUE,
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    focus_isolated INTEGER NOT NULL DEFAULT 1,
                    watchable_vd_id TEXT,
                    tab_group_id TEXT,
                    released INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_surface_leases_active
                ON surface_leases(surface_kind, surface_id, released, expires_at)
                """
            )

        self._run_write_tx(_create)

    @staticmethod
    def _validate_tier(tier: int) -> None:
        if tier not in _VALID_TIERS:
            raise ValueError(f"tier must be one of {_VALID_TIERS}, got {tier!r}")

    def acquire_lease(
        self,
        worker_id: str,
        app_origin: str,
        tier: int,
        *,
        lease_ttl_sec: float = 30.0,
    ) -> TierLease:
        """Issue a lease with a strictly monotonic fencing token."""
        self._validate_tier(tier)
        if lease_ttl_sec <= 0.0:
            raise ValueError(f"lease_ttl_sec must be > 0, got {lease_ttl_sec}")

        now = time.time()
        expires_at = now + float(lease_ttl_sec)
        lease_id = uuid.uuid4().hex

        def _insert(conn: sqlite3.Connection) -> int:
            conn.execute(
                "UPDATE pool_leases SET released = 1 "
                "WHERE released = 0 AND expires_at <= ?",
                (now,),
            )
            conn.execute(
                "UPDATE pool_meta SET value = value + 1 "
                "WHERE key = 'next_fencing_token'"
            )
            row = conn.execute(
                "SELECT value FROM pool_meta WHERE key = 'next_fencing_token'"
            ).fetchone()
            token = int(row[0])
            conn.execute(
                """
                INSERT INTO pool_leases(
                    lease_id, worker_id, app_origin, tier,
                    fencing_token, acquired_at, expires_at, released
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    lease_id,
                    worker_id,
                    app_origin,
                    tier,
                    token,
                    now,
                    expires_at,
                ),
            )
            return token

        fencing_token = self._run_write_tx(_insert)
        with self._stats_lock:
            self._total_leases_issued += 1
            if fencing_token > self._last_fencing_token:
                self._last_fencing_token = fencing_token

        _emit_ghost_hands_decision_effect(
            action="acquire_lease",
            consumer_id="PoolScheduler.execute",
            activation_mechanism="tier_lease_fencing",
            before="lease:none",
            after=f"lease:granted:{fencing_token}",
            receipt_id=lease_id,
            effective=True,
            detail={
                "tier": tier,
                "fencing_token": fencing_token,
                "worker_id": worker_id,
            },
        )
        return TierLease(
            lease_id=lease_id,
            worker_id=worker_id,
            app_origin=app_origin,
            tier=tier,
            fencing_token=fencing_token,
            acquired_at=now,
            expires_at=expires_at,
        )

    def release_lease(self, lease: TierLease) -> None:
        """Release a previously acquired lease."""

        def _release(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                "UPDATE pool_leases SET released = 1 "
                "WHERE lease_id = ? AND fencing_token = ? AND released = 0",
                (lease.lease_id, lease.fencing_token),
            )
            return cur.rowcount

        released_rows = self._run_write_tx(_release)
        was_effective = released_rows == 1
        _emit_ghost_hands_decision_effect(
            action="release_lease",
            consumer_id="PoolScheduler.execute",
            activation_mechanism="tier_lease_release",
            before=f"lease:active:{lease.fencing_token}",
            after="lease:released" if was_effective else "lease:noop",
            receipt_id=lease.lease_id,
            effective=was_effective,
            detail={
                "tier": lease.tier,
                "fencing_token": lease.fencing_token,
                "worker_id": lease.worker_id,
                "rowcount": released_rows,
            },
        )

    @staticmethod
    def _normalize_surface_key(surface_kind: str, surface_id: str) -> tuple[str, str]:
        """Normalize a surface identifier for exclusivity enforcement."""
        stripped = surface_id.strip()
        if surface_kind == SURFACE_DESKTOP_HDESK:
            norm_id = stripped.lower().removeprefix("hdesk://")
            return (SURFACE_DESKTOP_HDESK, norm_id)
        return (surface_kind, stripped)

    def _allocate_fencing_token(self) -> int:
        def _bump(conn: sqlite3.Connection) -> int:
            conn.execute(
                "UPDATE pool_meta SET value = value + 1 "
                "WHERE key = 'next_fencing_token'"
            )
            row = conn.execute(
                "SELECT value FROM pool_meta WHERE key = 'next_fencing_token'"
            ).fetchone()
            return int(row[0])

        return self._run_write_tx(_bump)

    def _mark_surface_leases_released_best_effort(
        self, pairs: list[tuple[str, int]]
    ) -> None:
        if not pairs or self._closed:
            return

        def _mark(conn: sqlite3.Connection) -> None:
            conn.executemany(
                "UPDATE surface_leases SET released = 1 "
                "WHERE lease_id = ? AND fencing_token = ?",
                pairs,
            )

        try:
            self._run_write_tx(_mark)
        except (GhostHandsError, sqlite3.Error):
            pass

    def _reclaim_expired_surface_leases_locked(
        self, now: float
    ) -> list[tuple[str, int]]:
        expired: list[SurfaceSlotLease] = [
            lease
            for lease in self._active_surface_leases.values()
            if lease.expires_at <= now
        ]
        reclaimed: list[tuple[str, int]] = []
        for lease in expired:
            self._active_surface_leases.pop(lease.lease_id, None)
            _, excl_key = self._normalize_surface_key(
                lease.surface_kind, lease.surface_id
            )
            current = self._active_surface_by_key.get(excl_key)
            if (
                current is not None
                and current.lease_id == lease.lease_id
                and current.fencing_token == lease.fencing_token
            ):
                self._active_surface_by_key.pop(excl_key, None)
            self._surface_in_use[lease.surface_kind] = max(
                0, self._surface_in_use[lease.surface_kind] - 1
            )
            if (
                lease.surface_kind == SURFACE_DESKTOP_WATCHABLE_VD
                and lease.watchable_vd_id
            ):
                vd_entry = self._watchable_vd_status.get(lease.watchable_vd_id)
                if vd_entry is not None and vd_entry.get("lease_id") == lease.lease_id:
                    vd_entry["status"] = "IDLE"
                    vd_entry["updated_at"] = now
            reclaimed.append((lease.lease_id, lease.fencing_token))
        return reclaimed

    def _is_key_free_locked(self, excl_key: str) -> bool:
        return (
            excl_key not in self._active_surface_by_key
            and excl_key not in self._reserved_surface_keys
        )

    def _is_surface_waiter_eligible_locked(
        self, surface_kind: str, excl_key: str, ticket: int
    ) -> bool:
        if not self._is_key_free_locked(excl_key):
            return False
        cap = self._surface_capacity[surface_kind]
        if cap is not None and self._surface_in_use[surface_kind] >= cap:
            return False
        key_q = self._surface_key_waiters.get(excl_key)
        if not key_q or key_q[0] != ticket:
            return False
        for other_ticket, other_key in self._surface_kind_waiters[surface_kind]:
            if other_ticket >= ticket:
                break
            other_key_q = self._surface_key_waiters.get(other_key)
            if (
                self._is_key_free_locked(other_key)
                and other_key_q
                and other_key_q[0] == other_ticket
            ):
                return False
        return True

    def _remove_surface_waiter_locked(
        self, surface_kind: str, excl_key: str, ticket: int
    ) -> None:
        kind_q = self._surface_kind_waiters[surface_kind]
        try:
            kind_q.remove((ticket, excl_key))
        except ValueError:
            pass
        key_q = self._surface_key_waiters.get(excl_key)
        if key_q is not None:
            try:
                key_q.remove(ticket)
            except ValueError:
                pass
            if not key_q:
                self._surface_key_waiters.pop(excl_key, None)

    def acquire_surface_lease(
        self,
        worker_id: str,
        app_origin: str,
        surface_kind: str,
        surface_id: str,
        *,
        lease_ttl_sec: float = 30.0,
        wait_timeout_sec: float = 5.0,
        allow_foreground_steal: bool = False,
        watchable_vd_id: str | None = None,
        tab_group_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SurfaceSlotLease:
        """Acquire an isolated multi-surface slot lease with FIFO fairness and fencing."""
        if self._closed:
            _emit_ghost_hands_decision_effect(
                action="acquire_surface_lease",
                consumer_id="ghost_hands.surface_worker",
                activation_mechanism="surface_slot_fencing",
                before=f"surface:{surface_kind}:requested",
                after="surface:denied:SCHEDULER_CLOSED",
                receipt_id=f"surface:{surface_kind}:{surface_id}",
                effective=False,
                detail={"surface_kind": surface_kind, "code": "SCHEDULER_CLOSED"},
            )
            raise GhostHandsError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
        self._check_kill_switch()
        if surface_kind not in VALID_SURFACE_KINDS:
            raise ValueError(
                f"surface_kind must be one of {VALID_SURFACE_KINDS}, "
                f"got {surface_kind!r}"
            )
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if not isinstance(surface_id, str) or not surface_id.strip():
            raise ValueError("surface_id must be a non-empty string")
        if isinstance(lease_ttl_sec, bool) or lease_ttl_sec <= 0.0:
            raise ValueError(f"lease_ttl_sec must be > 0, got {lease_ttl_sec}")
        if isinstance(wait_timeout_sec, bool) or wait_timeout_sec < 0.0:
            raise ValueError(
                f"wait_timeout_sec must be >= 0, got {wait_timeout_sec}"
            )

        worker_id_clean = worker_id.strip()
        surface_id_clean = surface_id.strip()

        if allow_foreground_steal:
            with self._surface_lock:
                self._focus_collision_rejections += 1
            _emit_ghost_hands_decision_effect(
                action="acquire_surface_lease",
                consumer_id="ghost_hands.surface_worker",
                activation_mechanism="surface_focus_isolation",
                before=f"surface:{surface_kind}:foreground_steal_requested",
                after="surface:denied:FOCUS_COLLISION_FORBIDDEN",
                receipt_id=f"surface:{surface_kind}:{surface_id_clean}",
                effective=False,
                detail={
                    "worker_id": worker_id_clean,
                    "surface_kind": surface_kind,
                    "code": "FOCUS_COLLISION_FORBIDDEN",
                },
            )
            raise PermissionDeniedError(
                "Foreground focus steal is forbidden on isolated multi-surface slots",
                code="FOCUS_COLLISION_FORBIDDEN",
                details={
                    "worker_id": worker_id_clean,
                    "app_origin": app_origin,
                    "surface_kind": surface_kind,
                    "surface_id": surface_id_clean,
                },
            )

        resolved_vd_id = watchable_vd_id
        if surface_kind == SURFACE_DESKTOP_WATCHABLE_VD and not resolved_vd_id:
            resolved_vd_id = surface_id_clean

        metadata_tuple: tuple[tuple[str, Any], ...] = (
            tuple((str(k), v) for k, v in metadata.items())
            if metadata is not None
            else ()
        )

        _, excl_key = self._normalize_surface_key(surface_kind, surface_id_clean)
        wait_start = time.monotonic()
        deadline = wait_start + float(wait_timeout_sec)

        with self._surface_cond:
            self._next_surface_ticket += 1
            ticket = self._next_surface_ticket
            self._surface_kind_waiters[surface_kind].append((ticket, excl_key))
            key_q = self._surface_key_waiters.get(excl_key)
            if key_q is None:
                key_q = deque()
                self._surface_key_waiters[excl_key] = key_q
            key_q.append(ticket)

            try:
                while True:
                    now = time.time()
                    reclaimed = self._reclaim_expired_surface_leases_locked(now)
                    if reclaimed:
                        self._surface_cond.notify_all()
                    if self._closed:
                        _emit_ghost_hands_decision_effect(
                            action="acquire_surface_lease",
                            consumer_id="ghost_hands.surface_worker",
                            activation_mechanism="surface_slot_fencing",
                            before=f"surface:{surface_kind}:waiting",
                            after="surface:denied:SCHEDULER_CLOSED",
                            receipt_id=f"surface:{surface_kind}:{surface_id_clean}",
                            effective=False,
                            detail={
                                "worker_id": worker_id_clean,
                                "surface_kind": surface_kind,
                                "code": "SCHEDULER_CLOSED",
                            },
                        )
                        raise GhostHandsError(
                            "PoolScheduler is closed", code="SCHEDULER_CLOSED"
                        )
                    self._check_kill_switch()

                    if self._is_surface_waiter_eligible_locked(
                        surface_kind, excl_key, ticket
                    ):
                        self._remove_surface_waiter_locked(
                            surface_kind, excl_key, ticket
                        )
                        self._surface_in_use[surface_kind] += 1
                        total_in_use = sum(self._surface_in_use.values())
                        if total_in_use > self._peak_surface_concurrency:
                            self._peak_surface_concurrency = total_in_use
                        self._reserved_surface_keys.add(excl_key)
                        break

                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        self._surface_contention_timeouts += 1
                        _emit_ghost_hands_decision_effect(
                            action="acquire_surface_lease",
                            consumer_id="ghost_hands.surface_worker",
                            activation_mechanism="surface_slot_fair_queue",
                            before=f"surface:{surface_kind}:waiting",
                            after="surface:denied:SURFACE_SLOT_CONTENTION",
                            receipt_id=f"surface:{surface_kind}:{surface_id_clean}",
                            effective=False,
                            detail={
                                "worker_id": worker_id_clean,
                                "surface_kind": surface_kind,
                                "code": "SURFACE_SLOT_CONTENTION",
                            },
                        )
                        raise GhostHandsError(
                            "Surface slot contention timeout",
                            code="SURFACE_SLOT_CONTENTION",
                            details={
                                "worker_id": worker_id_clean,
                                "app_origin": app_origin,
                                "surface_kind": surface_kind,
                                "surface_id": surface_id_clean,
                                "wait_timeout_sec": float(wait_timeout_sec),
                            },
                        )

                    earliest_expiry: float | None = None
                    holder = self._active_surface_by_key.get(excl_key)
                    if holder is not None:
                        earliest_expiry = holder.expires_at
                    cap = self._surface_capacity[surface_kind]
                    if cap is not None and self._surface_in_use[surface_kind] >= cap:
                        for lease_obj in self._active_surface_leases.values():
                            if lease_obj.surface_kind == surface_kind and (
                                earliest_expiry is None
                                or lease_obj.expires_at < earliest_expiry
                            ):
                                earliest_expiry = lease_obj.expires_at

                    wait_for = remaining
                    if earliest_expiry is not None:
                        wait_for = min(
                            remaining, max(0.001, earliest_expiry - now)
                        )
                    self._surface_cond.wait(timeout=wait_for)
            except BaseException:
                self._remove_surface_waiter_locked(surface_kind, excl_key, ticket)
                self._surface_cond.notify_all()
                raise

        waited_ms = max(0.0, (time.monotonic() - wait_start) * 1000.0)
        acquired_at = time.time()
        expires_at = acquired_at + float(lease_ttl_sec)
        lease_id = uuid.uuid4().hex

        def _insert(conn: sqlite3.Connection) -> int:
            conn.execute(
                "UPDATE surface_leases SET released = 1 "
                "WHERE released = 0 AND expires_at <= ?",
                (acquired_at,),
            )
            conn.execute(
                "UPDATE pool_meta SET value = value + 1 "
                "WHERE key = 'next_fencing_token'"
            )
            row = conn.execute(
                "SELECT value FROM pool_meta WHERE key = 'next_fencing_token'"
            ).fetchone()
            token = int(row[0])
            conn.execute(
                """
                INSERT INTO surface_leases(
                    lease_id, worker_id, app_origin, surface_kind, surface_id,
                    fencing_token, acquired_at, expires_at, focus_isolated,
                    watchable_vd_id, tab_group_id, released
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 0)
                """,
                (
                    lease_id,
                    worker_id_clean,
                    app_origin,
                    surface_kind,
                    surface_id_clean,
                    token,
                    acquired_at,
                    expires_at,
                    resolved_vd_id,
                    tab_group_id,
                ),
            )
            return token

        try:
            fencing_token = self._run_write_tx(_insert)
        except BaseException:
            with self._surface_cond:
                self._surface_in_use[surface_kind] = max(
                    0, self._surface_in_use[surface_kind] - 1
                )
                self._reserved_surface_keys.discard(excl_key)
                self._surface_cond.notify_all()
            raise

        with self._stats_lock:
            if fencing_token > self._last_fencing_token:
                self._last_fencing_token = fencing_token

        lease = SurfaceSlotLease(
            lease_id=lease_id,
            worker_id=worker_id_clean,
            app_origin=app_origin,
            surface_kind=surface_kind,
            surface_id=surface_id_clean,
            fencing_token=fencing_token,
            acquired_at=acquired_at,
            expires_at=expires_at,
            focus_isolated=True,
            watchable_vd_id=resolved_vd_id,
            tab_group_id=tab_group_id,
            metadata=metadata_tuple,
        )

        with self._surface_cond:
            self._reserved_surface_keys.discard(excl_key)
            self._active_surface_leases[lease_id] = lease
            self._active_surface_by_key[excl_key] = lease
            self._surface_leases_issued += 1
            self._fair_queue_grants += 1
            self._fair_queue_wait_ms_total += waited_ms
            if waited_ms > self._fair_queue_wait_ms_max:
                self._fair_queue_wait_ms_max = waited_ms
            if surface_kind == SURFACE_DESKTOP_WATCHABLE_VD and resolved_vd_id:
                self._watchable_vd_status[resolved_vd_id] = {
                    "vd_id": resolved_vd_id,
                    "worker_id": worker_id_clean,
                    "app_origin": app_origin,
                    "surface_id": surface_id_clean,
                    "lease_id": lease_id,
                    "fencing_token": fencing_token,
                    "status": "ACTIVE",
                    "focus_stolen": False,
                    "updated_at": acquired_at,
                }
            self._surface_cond.notify_all()

        _emit_ghost_hands_decision_effect(
            action="acquire_surface_lease",
            consumer_id="ghost_hands.surface_worker",
            activation_mechanism="surface_slot_fencing",
            before=f"surface:{surface_kind}:requested",
            after=f"surface:granted:{fencing_token}",
            receipt_id=lease_id,
            effective=True,
            detail={
                "worker_id": worker_id_clean,
                "surface_kind": surface_kind,
                "surface_id": surface_id_clean,
                "fencing_token": fencing_token,
            },
        )
        return lease

    def release_surface_lease(self, lease: SurfaceSlotLease) -> bool:
        """Release an active surface lease if lease_id and fencing_token match."""
        now = time.time()
        with self._surface_cond:
            reclaimed = self._reclaim_expired_surface_leases_locked(now)
            active = self._active_surface_leases.get(lease.lease_id)
            if active is None or active.fencing_token != lease.fencing_token:
                if reclaimed:
                    self._surface_cond.notify_all()
                released = False
            else:
                self._active_surface_leases.pop(lease.lease_id, None)
                _, excl_key = self._normalize_surface_key(
                    active.surface_kind, active.surface_id
                )
                current_holder = self._active_surface_by_key.get(excl_key)
                if (
                    current_holder is not None
                    and current_holder.lease_id == active.lease_id
                    and current_holder.fencing_token == active.fencing_token
                ):
                    self._active_surface_by_key.pop(excl_key, None)
                self._surface_in_use[active.surface_kind] = max(
                    0, self._surface_in_use[active.surface_kind] - 1
                )
                if (
                    active.surface_kind == SURFACE_DESKTOP_WATCHABLE_VD
                    and active.watchable_vd_id
                ):
                    vd_entry = self._watchable_vd_status.get(active.watchable_vd_id)
                    if (
                        vd_entry is not None
                        and vd_entry.get("lease_id") == active.lease_id
                    ):
                        vd_entry["status"] = "IDLE"
                        vd_entry["updated_at"] = now
                self._surface_cond.notify_all()
                released = True

        if reclaimed:
            self._mark_surface_leases_released_best_effort(reclaimed)
        if released and not self._closed:
            self._mark_surface_leases_released_best_effort(
                [(lease.lease_id, lease.fencing_token)]
            )
        return released

    def validate_surface_lease(self, lease: SurfaceSlotLease) -> bool:
        """Return True if *lease* is active and matches its fencing token and surface."""
        now = time.time()
        with self._surface_cond:
            reclaimed = self._reclaim_expired_surface_leases_locked(now)
            if reclaimed:
                self._surface_cond.notify_all()
            active = self._active_surface_leases.get(lease.lease_id)
            is_valid = bool(
                active is not None
                and active.fencing_token == lease.fencing_token
                and active.surface_id == lease.surface_id
                and active.expires_at > now
            )
        if reclaimed:
            self._mark_surface_leases_released_best_effort(reclaimed)
        return is_valid

    def _reclaim_expired_clipboard_lease_locked(self, now: float) -> bool:
        active = self._active_clipboard_lease
        if active is not None and active.expires_at <= now:
            self._active_clipboard_lease = None
            return True
        return False

    def _remove_clipboard_waiter_locked(self, ticket: int) -> None:
        try:
            self._clipboard_waiters.remove(ticket)
        except ValueError:
            pass

    def acquire_clipboard_lease(
        self,
        worker_id: str,
        surface_id: str,
        *,
        lease_ttl_sec: float = 5.0,
        wait_timeout_sec: float = 5.0,
    ) -> ClipboardLease:
        """Acquire the strictly exclusive global clipboard lease via FIFO queueing."""
        if self._closed:
            _emit_ghost_hands_decision_effect(
                action="acquire_clipboard_lease",
                consumer_id="ghost_hands.clipboard_worker",
                activation_mechanism="clipboard_exclusive_fencing",
                before="clipboard:requested",
                after="clipboard:denied:SCHEDULER_CLOSED",
                receipt_id=f"clipboard:{surface_id}",
                effective=False,
                detail={"code": "SCHEDULER_CLOSED"},
            )
            raise GhostHandsError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
        self._check_kill_switch()
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string")
        if not isinstance(surface_id, str) or not surface_id.strip():
            raise ValueError("surface_id must be a non-empty string")
        if isinstance(lease_ttl_sec, bool) or lease_ttl_sec <= 0.0:
            raise ValueError(f"lease_ttl_sec must be > 0, got {lease_ttl_sec}")
        if isinstance(wait_timeout_sec, bool) or wait_timeout_sec < 0.0:
            raise ValueError(
                f"wait_timeout_sec must be >= 0, got {wait_timeout_sec}"
            )

        worker_id_clean = worker_id.strip()
        surface_id_clean = surface_id.strip()
        deadline = time.monotonic() + float(wait_timeout_sec)

        with self._clipboard_cond:
            self._next_clipboard_ticket += 1
            ticket = self._next_clipboard_ticket
            self._clipboard_waiters.append(ticket)
            try:
                while True:
                    now = time.time()
                    if self._reclaim_expired_clipboard_lease_locked(now):
                        self._clipboard_cond.notify_all()
                    if self._closed:
                        _emit_ghost_hands_decision_effect(
                            action="acquire_clipboard_lease",
                            consumer_id="ghost_hands.clipboard_worker",
                            activation_mechanism="clipboard_exclusive_fencing",
                            before="clipboard:waiting",
                            after="clipboard:denied:SCHEDULER_CLOSED",
                            receipt_id=f"clipboard:{surface_id_clean}",
                            effective=False,
                            detail={
                                "worker_id": worker_id_clean,
                                "code": "SCHEDULER_CLOSED",
                            },
                        )
                        raise GhostHandsError(
                            "PoolScheduler is closed", code="SCHEDULER_CLOSED"
                        )
                    self._check_kill_switch()

                    if (
                        self._active_clipboard_lease is None
                        and not self._clipboard_reserved
                        and self._clipboard_waiters
                        and self._clipboard_waiters[0] == ticket
                    ):
                        self._clipboard_waiters.popleft()
                        self._clipboard_reserved = True
                        break

                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        _emit_ghost_hands_decision_effect(
                            action="acquire_clipboard_lease",
                            consumer_id="ghost_hands.clipboard_worker",
                            activation_mechanism="clipboard_exclusive_fencing",
                            before="clipboard:waiting",
                            after="clipboard:denied:CLIPBOARD_CONTENTION",
                            receipt_id=f"clipboard:{surface_id_clean}",
                            effective=False,
                            detail={
                                "worker_id": worker_id_clean,
                                "code": "CLIPBOARD_CONTENTION",
                            },
                        )
                        raise GhostHandsError(
                            "Exclusive clipboard lease contention timeout",
                            code="CLIPBOARD_CONTENTION",
                            details={
                                "worker_id": worker_id_clean,
                                "surface_id": surface_id_clean,
                                "wait_timeout_sec": float(wait_timeout_sec),
                            },
                        )

                    wait_for = remaining
                    active = self._active_clipboard_lease
                    if active is not None:
                        wait_for = min(
                            remaining, max(0.001, active.expires_at - now)
                        )
                    self._clipboard_cond.wait(timeout=wait_for)
            except BaseException:
                self._remove_clipboard_waiter_locked(ticket)
                self._clipboard_cond.notify_all()
                raise

        acquired_at = time.time()
        expires_at = acquired_at + float(lease_ttl_sec)
        lease_id = uuid.uuid4().hex
        try:
            fencing_token = self._allocate_fencing_token()
        except BaseException:
            with self._clipboard_cond:
                self._clipboard_reserved = False
                self._clipboard_cond.notify_all()
            raise

        with self._stats_lock:
            if fencing_token > self._last_fencing_token:
                self._last_fencing_token = fencing_token

        lease = ClipboardLease(
            lease_id=lease_id,
            worker_id=worker_id_clean,
            surface_id=surface_id_clean,
            fencing_token=fencing_token,
            acquired_at=acquired_at,
            expires_at=expires_at,
        )

        with self._clipboard_cond:
            if self._active_clipboard_lease is not None:
                self._clipboard_collision_rejections += 1
                self._clipboard_reserved = False
                self._clipboard_cond.notify_all()
                _emit_ghost_hands_decision_effect(
                    action="acquire_clipboard_lease",
                    consumer_id="ghost_hands.clipboard_worker",
                    activation_mechanism="clipboard_exclusive_fencing",
                    before="clipboard:reserved",
                    after="clipboard:denied:CLIPBOARD_COLLISION",
                    receipt_id=lease_id,
                    effective=False,
                    detail={
                        "worker_id": worker_id_clean,
                        "code": "CLIPBOARD_COLLISION",
                    },
                )
                raise GhostHandsError(
                    "Clipboard collision detected",
                    code="CLIPBOARD_COLLISION",
                    details={
                        "worker_id": worker_id_clean,
                        "surface_id": surface_id_clean,
                        "active_lease_id": self._active_clipboard_lease.lease_id,
                    },
                )
            self._clipboard_reserved = False
            self._active_clipboard_lease = lease
            self._clipboard_leases_issued += 1
            self._clipboard_cond.notify_all()

        _emit_ghost_hands_decision_effect(
            action="acquire_clipboard_lease",
            consumer_id="ghost_hands.clipboard_worker",
            activation_mechanism="clipboard_exclusive_fencing",
            before="clipboard:requested",
            after=f"clipboard:granted:{fencing_token}",
            receipt_id=lease_id,
            effective=True,
            detail={
                "worker_id": worker_id_clean,
                "surface_id": surface_id_clean,
                "fencing_token": fencing_token,
            },
        )
        return lease

    def release_clipboard_lease(self, lease: ClipboardLease) -> bool:
        """Release the active clipboard lease if lease_id and fencing_token match."""
        now = time.time()
        with self._clipboard_cond:
            reclaimed = self._reclaim_expired_clipboard_lease_locked(now)
            active = self._active_clipboard_lease
            if (
                active is None
                or active.lease_id != lease.lease_id
                or active.fencing_token != lease.fencing_token
            ):
                if reclaimed:
                    self._clipboard_cond.notify_all()
                return False
            self._active_clipboard_lease = None
            self._clipboard_cond.notify_all()
            return True

    @contextmanager
    def clipboard_lease(
        self,
        worker_id: str,
        surface_id: str,
        *,
        lease_ttl_sec: float = 5.0,
        wait_timeout_sec: float = 5.0,
    ) -> Iterator[ClipboardLease]:
        """Context manager holding the exclusive global clipboard lease."""
        lease = self.acquire_clipboard_lease(
            worker_id,
            surface_id,
            lease_ttl_sec=lease_ttl_sec,
            wait_timeout_sec=wait_timeout_sec,
        )
        try:
            yield lease
        finally:
            self.release_clipboard_lease(lease)

    def _get_cb_entry(self, app_origin: str) -> dict[str, Any]:
        entry = self._circuit_breakers.get(app_origin)
        if entry is None:
            entry = {"state": "CLOSED", "failures": 0, "opened_at": None}
            self._circuit_breakers[app_origin] = entry
        return entry

    def check_circuit(self, app_origin: str) -> str:
        """Check circuit breaker state for *app_origin*, transitioning OPEN -> HALF_OPEN after cooldown."""
        with self._cb_lock:
            entry = self._get_cb_entry(app_origin)
            state = entry["state"]
            if state == "CLOSED":
                return "CLOSED"
            if state == "OPEN":
                opened_at = entry["opened_at"]
                if (
                    opened_at is not None
                    and (time.monotonic() - opened_at) >= self._cb_cooldown_sec
                ):
                    entry["state"] = "HALF_OPEN"
                    return "HALF_OPEN"
                raise GhostHandsError(
                    f"Circuit breaker OPEN for {app_origin}",
                    code="CIRCUIT_OPEN",
                    details={"app_origin": app_origin, "state": "OPEN"},
                )
            return "HALF_OPEN"

    def record_app_success(self, app_origin: str) -> None:
        """Record a successful execution for *app_origin* and close its circuit."""
        with self._cb_lock:
            entry = self._get_cb_entry(app_origin)
            entry["failures"] = 0
            entry["state"] = "CLOSED"
            entry["opened_at"] = None

    def record_app_failure(self, app_origin: str) -> str:
        """Record a non-terminal failure for *app_origin* and return the new circuit state."""
        with self._cb_lock:
            entry = self._get_cb_entry(app_origin)
            entry["failures"] += 1
            if entry["state"] == "HALF_OPEN" or entry["failures"] >= self._cb_threshold:
                entry["state"] = "OPEN"
                entry["opened_at"] = time.monotonic()
            return str(entry["state"])

    def circuit_state(self, app_origin: str) -> str:
        """Return the current circuit state string for *app_origin*."""
        with self._cb_lock:
            entry = self._circuit_breakers.get(app_origin)
            if entry is None:
                return "CLOSED"
            return str(entry["state"])

    @property
    def budget_ledger(self) -> BudgetLedger:
        """Return the BudgetLedger backing Tier-3 paid reservations."""
        return self._budget_ledger

    @property
    def budget_scope_key(self) -> str:
        """Return the BudgetLedger scope key used for Tier-3 spend."""
        return self._budget_scope_key

    @property
    def _paid_spent_usd(self) -> float:
        ledger = getattr(self, "_budget_ledger", None)
        if ledger is None or (self._closed and self._owns_budget_ledger):
            return getattr(self, "_cached_paid_spent_usd", 0.0)
        snap = ledger.snapshot(self._budget_scope_key)
        effective = max(0.0, snap.spent_usd + self._paid_spend_adjustment_usd)
        self._cached_paid_spent_usd = effective
        return effective

    @_paid_spent_usd.setter
    def _paid_spent_usd(self, value: float) -> None:
        target = max(0.0, float(value))
        ledger = getattr(self, "_budget_ledger", None)
        if ledger is None or (self._closed and self._owns_budget_ledger):
            self._cached_paid_spent_usd = target
            return
        snap = ledger.snapshot(self._budget_scope_key)
        current = max(0.0, snap.spent_usd + self._paid_spend_adjustment_usd)
        delta = target - current
        if delta > 1e-12:
            rem = delta
            if self._paid_spend_adjustment_usd < 0.0:
                offset = min(rem, -self._paid_spend_adjustment_usd)
                self._paid_spend_adjustment_usd += offset
                rem -= offset
            if rem > 1e-12:
                snap = ledger.snapshot(self._budget_scope_key)
                if snap.available_usd > 0.0:
                    charge = min(rem, snap.available_usd)
                    try:
                        handle = ledger.reserve(
                            "reconcile",
                            self._budget_scope_key,
                            charge,
                            lease_ttl_s=5.0,
                        )
                        ledger.commit(handle.reservation_id, charge)
                        rem -= charge
                    except InsufficientBudgetError:
                        pass
                if rem > 1e-12:
                    self._paid_spend_adjustment_usd += rem
        elif delta < -1e-12:
            self._paid_spend_adjustment_usd += delta
        snap_after = ledger.snapshot(self._budget_scope_key)
        self._paid_budget_usd = snap_after.cap_usd
        self._paid_reserved_usd = snap_after.active_reserved_usd
        self._cached_paid_spent_usd = max(
            0.0, snap_after.spent_usd + self._paid_spend_adjustment_usd
        )

    def _sync_budget_snapshot_locked(self) -> tuple[float, float, float, float]:
        if self._closed and self._owns_budget_ledger:
            remaining = max(
                0.0,
                self._paid_budget_usd
                - self._cached_paid_spent_usd
                - self._paid_reserved_usd,
            )
            return (
                self._paid_budget_usd,
                self._cached_paid_spent_usd,
                self._paid_reserved_usd,
                remaining,
            )
        snap = self._budget_ledger.snapshot(self._budget_scope_key)
        effective_spent = max(0.0, snap.spent_usd + self._paid_spend_adjustment_usd)
        effective_available = max(
            0.0, snap.cap_usd - effective_spent - snap.active_reserved_usd
        )
        self._paid_budget_usd = snap.cap_usd
        self._cached_paid_spent_usd = effective_spent
        self._paid_reserved_usd = snap.active_reserved_usd
        return (
            snap.cap_usd,
            effective_spent,
            snap.active_reserved_usd,
            effective_available,
        )

    @staticmethod
    def _resolve_tier3_cost(
        estimated_cost_usd: float | None,
        input_tokens: int | None,
        output_tokens: int,
    ) -> float:
        if estimated_cost_usd is not None:
            if (
                isinstance(estimated_cost_usd, bool)
                or not isinstance(estimated_cost_usd, (int, float))
                or estimated_cost_usd < 0.0
            ):
                raise ValueError(
                    f"estimated_cost_usd must be >= 0.0, got {estimated_cost_usd!r}"
                )
            return float(estimated_cost_usd)
        if input_tokens is not None:
            return estimate_jev_cost_usd(input_tokens, output_tokens)
        return DEFAULT_TIER3_ESTIMATED_COST_USD

    @property
    def remaining_paid_budget_usd(self) -> float:
        """Return currently unspent and unreserved paid Tier-3 budget in USD."""
        with self._budget_lock:
            _, _, _, available = self._sync_budget_snapshot_locked()
            return available

    def _check_budget_locked(self, tier: int, estimated_cost_usd: float) -> float:
        self._validate_tier(tier)
        if tier in (0, 1, 2):
            return 0.0
        if (
            isinstance(estimated_cost_usd, bool)
            or not isinstance(estimated_cost_usd, (int, float))
            or estimated_cost_usd < 0.0
        ):
            raise ValueError(
                f"estimated_cost_usd must be >= 0.0, got {estimated_cost_usd!r}"
            )
        _, _, _, remaining = self._sync_budget_snapshot_locked()
        if remaining <= 0.0 or remaining < estimated_cost_usd:
            _emit_ghost_hands_decision_effect(
                action="budget_check",
                consumer_id="PoolScheduler.execute",
                activation_mechanism="budget_ledger_enforcement",
                before=f"remaining_usd={remaining:.6f}",
                after="budget:denied:BUDGET_EXHAUSTED",
                receipt_id=f"budget:{self._budget_scope_key}",
                effective=False,
                detail={
                    "tier": tier,
                    "scope_key": self._budget_scope_key,
                    "remaining_paid_budget_usd": remaining,
                    "estimated_cost_usd": float(estimated_cost_usd),
                },
            )
            raise BudgetExhaustedError(
                "Paid Tier-3 budget exhausted",
                code="BUDGET_EXHAUSTED",
                details={
                    "tier": tier,
                    "scope_key": self._budget_scope_key,
                    "remaining_paid_budget_usd": remaining,
                    "estimated_cost_usd": float(estimated_cost_usd),
                },
            )
        _emit_ghost_hands_decision_effect(
            action="budget_check",
            consumer_id="PoolScheduler.execute",
            activation_mechanism="budget_ledger_enforcement",
            before=f"remaining_usd={remaining:.6f}",
            after=f"budget:approved:{float(estimated_cost_usd):.6f}",
            receipt_id=f"budget:{self._budget_scope_key}",
            effective=True,
            detail={
                "tier": tier,
                "scope_key": self._budget_scope_key,
                "remaining_paid_budget_usd": remaining,
                "estimated_cost_usd": float(estimated_cost_usd),
            },
        )
        return remaining

    def check_budget(
        self,
        tier: int,
        estimated_cost_usd: float = DEFAULT_TIER3_ESTIMATED_COST_USD,
    ) -> None:
        """Validate that the requested tier has sufficient budget."""
        self._validate_tier(tier)
        if tier in (0, 1, 2):
            return None
        with self._budget_lock:
            self._check_budget_locked(tier, estimated_cost_usd)

    def _reserve_paid_budget(
        self,
        worker_id: str,
        tier: int,
        estimated_cost_usd: float,
        *,
        lease_ttl_sec: float,
    ) -> tuple[ReservationHandle | None, float]:
        if tier in (0, 1, 2):
            return None, 0.0
        with self._budget_lock:
            self._check_budget_locked(tier, estimated_cost_usd)
            cost = float(estimated_cost_usd)
            try:
                handle = self._budget_ledger.reserve(
                    worker_id,
                    self._budget_scope_key,
                    cost,
                    lease_ttl_s=max(1.0, float(lease_ttl_sec)),
                )
            except InsufficientBudgetError as exc:
                self._sync_budget_snapshot_locked()
                _emit_ghost_hands_decision_effect(
                    action="budget_check",
                    consumer_id="PoolScheduler.execute",
                    activation_mechanism="budget_ledger_reservation",
                    before=f"cost_usd={cost:.6f}",
                    after="budget:denied:BUDGET_EXHAUSTED",
                    receipt_id=f"budget:{self._budget_scope_key}:{worker_id}",
                    effective=False,
                    crash_count=1,
                    detail={
                        "tier": tier,
                        "scope_key": self._budget_scope_key,
                        "estimated_cost_usd": cost,
                    },
                )
                raise BudgetExhaustedError(
                    "Paid Tier-3 budget exhausted",
                    code="BUDGET_EXHAUSTED",
                    details={
                        "tier": tier,
                        "scope_key": self._budget_scope_key,
                        "estimated_cost_usd": cost,
                        "reason": str(exc),
                    },
                ) from exc
            self._sync_budget_snapshot_locked()
            return handle, cost

    def _commit_paid_budget(
        self,
        handle: ReservationHandle | None,
        actual_cost: float,
    ) -> None:
        if handle is None:
            return
        with self._budget_lock:
            self._budget_ledger.commit(handle.reservation_id, actual_cost)
            self._sync_budget_snapshot_locked()

    def _rollback_paid_budget(
        self,
        handle: ReservationHandle | None,
        *,
        reason: str = "aborted",
    ) -> None:
        if handle is None:
            return
        with self._budget_lock:
            try:
                self._budget_ledger.rollback(handle.reservation_id, reason=reason)
            except ReservationStateError:
                pass
            self._sync_budget_snapshot_locked()

    def _check_kill_switch(self) -> None:
        if self._kill_switch is not None and self._kill_switch():
            raise KillSwitchError(
                "Ghost Hands kill switch is active",
                code="KILL_SWITCH_ACTIVE",
            )

    def execute(
        self,
        worker_id: str,
        app_origin: str,
        tier: int,
        fn: Callable[[], T],
        *,
        estimated_cost_usd: float | None = None,
        input_tokens: int | None = None,
        output_tokens: int = 0,
        lease_ttl_sec: float = 30.0,
    ) -> T:
        """Execute *fn* under tier semaphore, lease fencing, budget, and circuit controls."""
        self._validate_tier(tier)
        handle: ReservationHandle | None = None
        reserved = 0.0
        committed = False
        rollback_reason = "aborted"
        is_tier3 = tier == 3
        sem = self._tier3_sem if is_tier3 else self._tier0_2_sem

        try:
            self._check_kill_switch()
            self.check_circuit(app_origin)
            if tier not in (0, 1, 2):
                cost = self._resolve_tier3_cost(
                    estimated_cost_usd, input_tokens, output_tokens
                )
                handle, reserved = self._reserve_paid_budget(
                    worker_id,
                    tier,
                    cost,
                    lease_ttl_sec=lease_ttl_sec,
                )

            sem.acquire()
            with self._stats_lock:
                if is_tier3:
                    self._tier3_in_use += 1
                else:
                    self._tier0_2_in_use += 1
            try:
                self._check_kill_switch()
                lease = self.acquire_lease(
                    worker_id,
                    app_origin,
                    tier,
                    lease_ttl_sec=lease_ttl_sec,
                )
                try:
                    result = fn()
                except BaseException as exc:
                    rollback_reason = f"exception:{type(exc).__name__}"
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        with self._stats_lock:
                            self._terminal_errors += 1
                        raise
                    self.record_app_failure(app_origin)
                    raise
                else:
                    self._commit_paid_budget(handle, reserved)
                    committed = True
                    with self._stats_lock:
                        self._total_executions += 1
                    self.record_app_success(app_origin)
                    _emit_ghost_hands_decision_effect(
                        action="execute",
                        consumer_id="ghost_hands.caller",
                        activation_mechanism="pool_scheduler_execution",
                        before=f"exec:pending:tier={tier}",
                        after=f"exec:completed:tier={tier}",
                        receipt_id=lease.lease_id,
                        effective=True,
                        detail={
                            "tier": tier,
                            "worker_id": worker_id,
                            "fencing_token": lease.fencing_token,
                        },
                    )
                    return result
                finally:
                    try:
                        self.release_lease(lease)
                    except (GhostHandsError, sqlite3.Error):
                        pass
            finally:
                with self._stats_lock:
                    if is_tier3:
                        self._tier3_in_use -= 1
                    else:
                        self._tier0_2_in_use -= 1
                sem.release()
        except BaseException as exc:
            if rollback_reason == "aborted":
                rollback_reason = f"exception:{type(exc).__name__}"
            _emit_ghost_hands_decision_effect(
                action="execute",
                consumer_id="ghost_hands.caller",
                activation_mechanism="pool_scheduler_execution",
                before=f"exec:pending:tier={tier}",
                after=f"exec:failed:{type(exc).__name__}",
                receipt_id=f"exec:{worker_id}:tier={tier}",
                effective=False,
                crash_count=1,
                detail={
                    "tier": tier,
                    "worker_id": worker_id,
                    "error_type": type(exc).__name__,
                },
            )
            raise
        finally:
            if not committed:
                self._rollback_paid_budget(handle, reason=rollback_reason)

    async def aexecute(
        self,
        worker_id: str,
        app_origin: str,
        tier: int,
        fn: Callable[[], T],
        *,
        estimated_cost_usd: float | None = None,
        input_tokens: int | None = None,
        output_tokens: int = 0,
        lease_ttl_sec: float = 30.0,
    ) -> T:
        """Async wrapper running :meth:`execute` in a worker thread."""
        return await asyncio.to_thread(
            self.execute,
            worker_id,
            app_origin,
            tier,
            fn,
            estimated_cost_usd=estimated_cost_usd,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            lease_ttl_sec=lease_ttl_sec,
        )

    def _count_active_leases(self) -> int:
        if self._closed:
            return 0
        now = time.time()

        def _query() -> int:
            try:
                conn = self._open_connection()
                row = conn.execute(
                    "SELECT COUNT(*) FROM pool_leases "
                    "WHERE released = 0 AND expires_at > ?",
                    (now,),
                ).fetchone()
                return int(row[0]) if row is not None else 0
            except (GhostHandsError, sqlite3.Error):
                return 0

        if self._is_memory:
            with self._memory_tx_lock:
                return _query()
        return _query()

    def stats(self) -> dict[str, Any]:
        """Return a snapshot of scheduler pool, lease, budget, and circuit metrics."""
        active_leases = self._count_active_leases()
        now = time.time()
        with self._surface_cond:
            reclaimed_surfaces = self._reclaim_expired_surface_leases_locked(now)
            if reclaimed_surfaces:
                self._surface_cond.notify_all()
            surface_capacity = dict(self._surface_capacity)
            surface_in_use = dict(self._surface_in_use)
            surface_leases_issued = self._surface_leases_issued
            peak_surface_concurrency = self._peak_surface_concurrency
            focus_collision_rejections = self._focus_collision_rejections
            surface_contention_timeouts = self._surface_contention_timeouts
            fair_queue_grants = self._fair_queue_grants
            fair_queue_wait_ms_max = self._fair_queue_wait_ms_max
            watchable_vd_status = {
                vd_id: dict(entry)
                for vd_id, entry in self._watchable_vd_status.items()
            }
        if reclaimed_surfaces:
            self._mark_surface_leases_released_best_effort(reclaimed_surfaces)

        with self._clipboard_cond:
            if self._reclaim_expired_clipboard_lease_locked(now):
                self._clipboard_cond.notify_all()
            clipboard_in_use = 1 if self._active_clipboard_lease is not None else 0
            clipboard_leases_issued = self._clipboard_leases_issued
            clipboard_collision_rejections = self._clipboard_collision_rejections

        with self._stats_lock:
            tier0_2_in_use = self._tier0_2_in_use
            tier3_in_use = self._tier3_in_use
            total_leases_issued = self._total_leases_issued
            last_fencing_token = self._last_fencing_token
            total_executions = self._total_executions
            terminal_errors = self._terminal_errors
        with self._budget_lock:
            paid_budget_usd, paid_spent_usd, _, remaining_paid_budget_usd = (
                self._sync_budget_snapshot_locked()
            )
        with self._cb_lock:
            circuit_states = {
                origin: str(entry["state"])
                for origin, entry in self._circuit_breakers.items()
            }
        return {
            "tier0_2_slots": self._tier0_2_slots,
            "tier3_vision_slots": self._tier3_vision_slots,
            "tier0_2_in_use": tier0_2_in_use,
            "tier3_in_use": tier3_in_use,
            "active_leases": active_leases,
            "total_leases_issued": total_leases_issued,
            "last_fencing_token": last_fencing_token,
            "paid_budget_usd": paid_budget_usd,
            "paid_spent_usd": paid_spent_usd,
            "remaining_paid_budget_usd": remaining_paid_budget_usd,
            "budget_backend": "BudgetLedger",
            "budget_scope_key": self._budget_scope_key,
            "jev_pricing_model": JEV_MODEL_NAME,
            "jev_pricing_tier": JEV_PRICING_TIER,
            "jev_input_usd_per_1m_tokens": JEV_INPUT_USD_PER_MILLION_TOKENS,
            "jev_output_usd_per_1m_tokens": JEV_OUTPUT_USD_PER_MILLION_TOKENS,
            "jev_hosted_api": True,
            "jev_measured_latency_ms": {
                "text_p50": JEV_MEASURED_TEXT_P50_MS,
                "vision_p50": JEV_MEASURED_VISION_P50_MS,
                "vision_p95": JEV_MEASURED_VISION_P95_MS,
            },
            "host_headroom": self._headroom_probe(),
            "tier0_2_dynamic": self._tier0_2_dynamic,
            "tier3_dynamic": self._tier3_dynamic,
            "per_slot_ram_mb": self._per_slot_ram_mb,
            "tier3_per_slot_ram_mb": self._tier3_per_slot_ram_mb,
            "circuit_states": circuit_states,
            "total_executions": total_executions,
            "terminal_errors": terminal_errors,
            "surface_capacity": surface_capacity,
            "surface_in_use": surface_in_use,
            "surface_leases_issued": surface_leases_issued,
            "peak_surface_concurrency": peak_surface_concurrency,
            "clipboard_in_use": clipboard_in_use,
            "clipboard_leases_issued": clipboard_leases_issued,
            "focus_collision_rejections": focus_collision_rejections,
            "clipboard_collision_rejections": clipboard_collision_rejections,
            "surface_contention_timeouts": surface_contention_timeouts,
            "fair_queue_grants": fair_queue_grants,
            "fair_queue_wait_ms_max": fair_queue_wait_ms_max,
            "watchable_vd_status": watchable_vd_status,
        }

    def acquire_seat_input_lease(
        self,
        agent_id: str,
        seat_id: str = "",
        *,
        desktop_id: str = "",
        hwnd: str = "",
        profile_dir: str = "",
        input_channel: str = "",
        clipboard_slot: str = "",
        ttl_ms: int = DEFAULT_TTL_MS,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Acquire an atomic multi-resource seat/input lease via the arbiter."""
        return self._input_lease_arbiter.acquire_lease(
            agent_id=agent_id,
            seat_id=seat_id,
            hwnd=hwnd,
            profile_dir=profile_dir,
            desktop_id=desktop_id,
            input_channel=input_channel,
            clipboard_slot=clipboard_slot,
            ttl_ms=ttl_ms,
            now_ms=now_ms,
        )

    def release_seat_input_lease(
        self,
        lease_token: str,
        agent_id: str,
    ) -> dict[str, Any]:
        """Release a seat/input lease previously granted by the arbiter."""
        return self._input_lease_arbiter.release_lease(
            lease_token=lease_token,
            agent_id=agent_id,
        )

    def renew_seat_input_lease(
        self,
        lease_token: str,
        agent_id: str,
        ttl_ms: int = DEFAULT_TTL_MS,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Renew an active seat/input lease via the arbiter."""
        return self._input_lease_arbiter.renew_lease(
            lease_token=lease_token,
            agent_id=agent_id,
            ttl_ms=ttl_ms,
            now_ms=now_ms,
        )

    def input_lease_arbiter_status(
        self,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Return live status and backend info from the input lease arbiter."""
        return self._input_lease_arbiter.status(now_ms=now_ms)

    def close(self) -> None:
        """Idempotently close all SQLite connections opened by this scheduler."""
        with self._conns_lock:
            if self._closed:
                return
            self._closed = True
            conns = list(self._conns)
            self._conns.clear()
            self._memory_conn = None
        with self._surface_cond:
            self._surface_cond.notify_all()
        with self._clipboard_cond:
            self._clipboard_cond.notify_all()
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if self._owns_budget_ledger:
            try:
                self._budget_ledger.close()
            except Exception:
                pass
            if self._budget_temp_dir is not None:
                self._budget_temp_dir.cleanup()
                self._budget_temp_dir = None
        if self._owns_input_lease_arbiter:
            self._input_lease_arbiter.close()


__all__ = [
    "JEV_MODEL_NAME",
    "JEV_PRICING_TIER",
    "JEV_INPUT_USD_PER_MILLION_TOKENS",
    "JEV_OUTPUT_USD_PER_MILLION_TOKENS",
    "JEV_MEASURED_TEXT_P50_MS",
    "JEV_MEASURED_VISION_P50_MS",
    "JEV_MEASURED_VISION_P95_MS",
    "DEFAULT_JEV_VISION_INPUT_TOKENS",
    "DEFAULT_TIER3_ESTIMATED_COST_USD",
    "estimate_jev_cost_usd",
    "probe_live_host_headroom",
    "compute_headroom_slots",
    "SURFACE_DESKTOP_HDESK",
    "SURFACE_DESKTOP_WATCHABLE_VD",
    "SURFACE_BROWSER_TAB_GROUP",
    "VALID_SURFACE_KINDS",
    "TierLease",
    "SurfaceSlotLease",
    "ClipboardLease",
    "PoolScheduler",
]
