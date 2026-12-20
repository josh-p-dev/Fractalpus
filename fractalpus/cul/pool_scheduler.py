"""PoolScheduler for CUL tier concurrency, fencing leases, budgets, and circuit breakers."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import random
import sqlite3
import threading
import time
from typing import Any, TypeVar
import uuid

from fractalpus.cul.errors import (
    BudgetExhaustedError,
    CulError,
    KillSwitchError,
    TerminalUIError,
    is_terminal_error,
)

T = TypeVar("T")

_VALID_TIERS = (0, 1, 2, 3)
_MAX_TX_RETRIES = 8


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


class PoolScheduler:
    """Thread-safe scheduler with isolated tier pools, SQLite WAL leases, and budgets."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        tier0_2_slots: int = 128,
        tier3_vision_slots: int = 8,
        paid_budget_usd: float = 0.0,
        circuit_breaker_threshold: int = 5,
        circuit_breaker_cooldown_sec: float = 30.0,
        kill_switch: Callable[[], bool] | None = None,
    ) -> None:
        if tier0_2_slots < 100:
            raise ValueError(f"tier0_2_slots must be >= 100, got {tier0_2_slots}")
        if tier3_vision_slots < 1:
            raise ValueError(
                f"tier3_vision_slots must be >= 1, got {tier3_vision_slots}"
            )
        if paid_budget_usd < 0.0:
            raise ValueError(
                f"paid_budget_usd must be >= 0.0, got {paid_budget_usd}"
            )
        if circuit_breaker_threshold < 1:
            raise ValueError(
                f"circuit_breaker_threshold must be >= 1, got {circuit_breaker_threshold}"
            )
        if circuit_breaker_cooldown_sec < 0.0:
            raise ValueError(
                "circuit_breaker_cooldown_sec must be >= 0.0, "
                f"got {circuit_breaker_cooldown_sec}"
            )

        self._db_path = str(db_path)
        self._is_memory = self._db_path == ":memory:"
        if not self._is_memory:
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)

        self._tier0_2_slots = int(tier0_2_slots)
        self._tier3_vision_slots = int(tier3_vision_slots)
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
        self._paid_budget_usd = float(paid_budget_usd)
        self._paid_spent_usd = 0.0
        self._paid_reserved_usd = 0.0

        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: list[sqlite3.Connection] = []
        self._memory_conn: sqlite3.Connection | None = None
        self._memory_tx_lock = threading.Lock()
        self._closed = False

        self._init_schema()

    def _open_connection(self) -> sqlite3.Connection:
        if self._closed:
            raise CulError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
        if self._is_memory:
            with self._conns_lock:
                if self._closed:
                    raise CulError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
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
                raise CulError("PoolScheduler is closed", code="SCHEDULER_CLOSED")
            self._conns.append(conn)
        self._local.conn = conn
        return conn

    def _run_write_tx(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise CulError("PoolScheduler is closed", code="SCHEDULER_CLOSED")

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

        def _release(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE pool_leases SET released = 1 "
                "WHERE lease_id = ? AND fencing_token = ?",
                (lease.lease_id, lease.fencing_token),
            )

        self._run_write_tx(_release)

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
                raise CulError(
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
    def remaining_paid_budget_usd(self) -> float:
        """Return currently unspent and unreserved paid Tier-3 budget in USD."""
        with self._budget_lock:
            return max(
                0.0,
                self._paid_budget_usd - self._paid_spent_usd - self._paid_reserved_usd,
            )

    def _check_budget_locked(self, tier: int, estimated_cost_usd: float) -> float:
        self._validate_tier(tier)
        if tier in (0, 1, 2):
            return 0.0
        if estimated_cost_usd < 0.0:
            raise ValueError(
                f"estimated_cost_usd must be >= 0.0, got {estimated_cost_usd}"
            )
        remaining = max(
            0.0,
            self._paid_budget_usd - self._paid_spent_usd - self._paid_reserved_usd,
        )
        if remaining <= 0.0 or remaining < estimated_cost_usd:
            raise BudgetExhaustedError(
                "Paid Tier-3 budget exhausted",
                code="BUDGET_EXHAUSTED",
                details={
                    "tier": tier,
                    "remaining_paid_budget_usd": remaining,
                    "estimated_cost_usd": estimated_cost_usd,
                },
            )
        return remaining

    def check_budget(self, tier: int, estimated_cost_usd: float = 0.01) -> None:
        """Validate that the requested tier has sufficient budget."""
        self._validate_tier(tier)
        if tier in (0, 1, 2):
            return None
        with self._budget_lock:
            self._check_budget_locked(tier, estimated_cost_usd)

    def _reserve_paid_budget(self, tier: int, estimated_cost_usd: float) -> float:
        if tier in (0, 1, 2):
            return 0.0
        with self._budget_lock:
            self._check_budget_locked(tier, estimated_cost_usd)
            cost = float(estimated_cost_usd)
            self._paid_reserved_usd += cost
            return cost

    def _commit_paid_budget(self, reserved: float) -> None:
        if reserved <= 0.0:
            return
        with self._budget_lock:
            self._paid_reserved_usd = max(0.0, self._paid_reserved_usd - reserved)
            self._paid_spent_usd += reserved

    def _refund_paid_budget(self, reserved: float) -> None:
        if reserved <= 0.0:
            return
        with self._budget_lock:
            self._paid_reserved_usd = max(0.0, self._paid_reserved_usd - reserved)

    def _check_kill_switch(self) -> None:
        if self._kill_switch is not None and self._kill_switch():
            raise KillSwitchError(
                "CUL kill switch is active",
                code="KILL_SWITCH_ACTIVE",
            )

    def execute(
        self,
        worker_id: str,
        app_origin: str,
        tier: int,
        fn: Callable[[], T],
        *,
        estimated_cost_usd: float = 0.0,
        lease_ttl_sec: float = 30.0,
    ) -> T:
        """Execute *fn* under tier semaphore, lease fencing, budget, and circuit controls."""
        self._validate_tier(tier)
        self._check_kill_switch()
        self.check_circuit(app_origin)
        reserved = self._reserve_paid_budget(tier, estimated_cost_usd)
        committed = False
        is_tier3 = tier == 3
        sem = self._tier3_sem if is_tier3 else self._tier0_2_sem

        try:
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
                    if isinstance(exc, TerminalUIError) or is_terminal_error(exc):
                        with self._stats_lock:
                            self._terminal_errors += 1
                        raise
                    self.record_app_failure(app_origin)
                    raise
                else:
                    self._commit_paid_budget(reserved)
                    committed = True
                    with self._stats_lock:
                        self._total_executions += 1
                    self.record_app_success(app_origin)
                    return result
                finally:
                    try:
                        self.release_lease(lease)
                    except (CulError, sqlite3.Error):
                        pass
            finally:
                with self._stats_lock:
                    if is_tier3:
                        self._tier3_in_use -= 1
                    else:
                        self._tier0_2_in_use -= 1
                sem.release()
        finally:
            if not committed:
                self._refund_paid_budget(reserved)

    async def aexecute(
        self,
        worker_id: str,
        app_origin: str,
        tier: int,
        fn: Callable[[], T],
        *,
        estimated_cost_usd: float = 0.0,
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
            except (CulError, sqlite3.Error):
                return 0

        if self._is_memory:
            with self._memory_tx_lock:
                return _query()
        return _query()

    def stats(self) -> dict[str, Any]:
        """Return a snapshot of scheduler pool, lease, budget, and circuit metrics."""
        active_leases = self._count_active_leases()
        with self._stats_lock:
            tier0_2_in_use = self._tier0_2_in_use
            tier3_in_use = self._tier3_in_use
            total_leases_issued = self._total_leases_issued
            last_fencing_token = self._last_fencing_token
            total_executions = self._total_executions
            terminal_errors = self._terminal_errors
        with self._budget_lock:
            paid_budget_usd = self._paid_budget_usd
            paid_spent_usd = self._paid_spent_usd
            remaining_paid_budget_usd = max(
                0.0,
                self._paid_budget_usd - self._paid_spent_usd - self._paid_reserved_usd,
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
            "circuit_states": circuit_states,
            "total_executions": total_executions,
            "terminal_errors": terminal_errors,
        }

    def close(self) -> None:
        """Idempotently close all SQLite connections opened by this scheduler."""
        with self._conns_lock:
            if self._closed:
                return
            self._closed = True
            conns = list(self._conns)
            self._conns.clear()
            self._memory_conn = None
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass


__all__ = ["TierLease", "PoolScheduler"]
