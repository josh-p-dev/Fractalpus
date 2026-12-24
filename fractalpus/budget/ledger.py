from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from decimal import Decimal
import math
from pathlib import Path
import random
import sqlite3
import threading
import time
from typing import TypeVar
import uuid

_T = TypeVar("_T")

_BUSY_ERROR_CODES = frozenset({5, 6, 261, 262, 517, 773})
_ZERO = Decimal("0")

_SCHEMA_SQL = (
    """
    CREATE TABLE IF NOT EXISTS scope_caps (
        scope_key TEXT PRIMARY KEY,
        cap_usd TEXT NOT NULL,
        window_seconds TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS reservations (
        reservation_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        scope_key TEXT NOT NULL,
        window_id TEXT NOT NULL,
        estimated_usd TEXT NOT NULL,
        actual_usd TEXT,
        overage_usd TEXT,
        refund_usd TEXT,
        state TEXT NOT NULL CHECK(state IN ('RESERVED','COMMITTED','ROLLED_BACK','EXPIRED')),
        lease_ttl_s REAL NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        committed_at REAL,
        rolled_back_at REAL,
        expired_at REAL,
        rollback_reason TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reservations_scope_window_state
        ON reservations(scope_key, window_id, state)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_reservations_state_expires
        ON reservations(state, expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS window_spend (
        scope_key TEXT NOT NULL,
        window_id TEXT NOT NULL,
        spent_usd TEXT NOT NULL,
        PRIMARY KEY (scope_key, window_id)
    )
    """,
)


class BudgetLedgerError(Exception):
    """Base exception for budget ledger errors."""


class InsufficientBudgetError(BudgetLedgerError):
    """Raised when a reservation would exceed the available budget cap."""


class ReservationNotFoundError(BudgetLedgerError):
    """Raised when a reservation ID does not exist."""


class ReservationStateError(BudgetLedgerError):
    """Raised when an operation is invalid for the reservation's current state."""


@dataclass(frozen=True, slots=True)
class ReservationHandle:
    reservation_id: str
    agent_id: str
    scope_key: str
    estimated_usd: float
    lease_ttl_s: float
    expires_at: float
    window_id: str


@dataclass(frozen=True, slots=True)
class CommitReceipt:
    reservation_id: str
    scope_key: str
    estimated_usd: float
    actual_usd: float
    overage_usd: float
    refund_usd: float
    spent_usd_after: float
    window_id: str


@dataclass(frozen=True, slots=True)
class BudgetSnapshot:
    scope_key: str
    window_id: str
    cap_usd: float
    spent_usd: float
    active_reserved_usd: float
    available_usd: float


class LeaseContext:
    """Context object yielded by BudgetLedger.lease() and BudgetLedger.sync_lease()."""

    def __init__(self, ledger: BudgetLedger, handle: ReservationHandle) -> None:
        self._ledger = ledger
        self._handle = handle
        self._committed = False
        self._rolled_back = False

    @property
    def handle(self) -> ReservationHandle:
        return self._handle

    @property
    def reservation_id(self) -> str:
        return self._handle.reservation_id

    def commit(self, actual_usd: float) -> CommitReceipt:
        receipt = self._ledger.commit(self._handle.reservation_id, actual_usd)
        self._committed = True
        return receipt

    def rollback(self, reason: str = "") -> bool:
        rolled_back = self._ledger.rollback(self._handle.reservation_id, reason=reason)
        self._rolled_back = True
        return rolled_back


def _is_busy_error(exc: BaseException) -> bool:
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return True
    code = getattr(exc, "sqlite_errorcode", None)
    return code in _BUSY_ERROR_CODES


def _backoff_sleep(attempt: int) -> None:
    base = min(0.25, 0.002 * (1.35 ** min(attempt, 20)))
    time.sleep(random.uniform(0.5 * base, 1.5 * base))


def _validate_non_empty_str(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _validate_float(name: str, value: float, *, allow_zero: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number")
    if allow_zero:
        if fval < 0.0:
            raise ValueError(f"{name} must be >= 0")
    else:
        if fval <= 0.0:
            raise ValueError(f"{name} must be > 0")
    return fval


def _validate_int_non_negative(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _to_decimal(name: str, value: float) -> Decimal:
    fval = _validate_float(name, value, allow_zero=True)
    return Decimal(str(fval))


def _format_decimal(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _window_id_for(now_ts: float, window_seconds: Decimal | None) -> str:
    if window_seconds is None:
        return "global"
    return f"w:{int(now_ts // float(window_seconds))}"


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        if "no transaction is active" not in str(exc).lower():
            raise


class BudgetLedger:
    """SQLite-backed budget ledger supporting atomic reserve/commit/rollback leases."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        default_cap_usd: float | None = None,
        window_seconds: float | None = None,
        busy_timeout_ms: int = 30000,
        max_busy_retries: int = 120,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)

        self._default_cap_usd: Decimal | None = (
            None
            if default_cap_usd is None
            else _to_decimal("default_cap_usd", default_cap_usd)
        )
        self._window_seconds: Decimal | None = (
            None
            if window_seconds is None
            else Decimal(str(_validate_float("window_seconds", window_seconds, allow_zero=False)))
        )
        self._busy_timeout_ms = _validate_int_non_negative("busy_timeout_ms", busy_timeout_ms)
        self._max_busy_retries = _validate_int_non_negative("max_busy_retries", max_busy_retries)

        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._conns: set[sqlite3.Connection] = set()
        self._closed = False

        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        with self._conns_lock:
            if self._closed:
                raise BudgetLedgerError("BudgetLedger is closed")
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            return conn

        new_conn = sqlite3.connect(
            str(self._db_path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        new_conn.row_factory = sqlite3.Row
        try:
            new_conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms};")
        except sqlite3.OperationalError:
            pass
        with self._conns_lock:
            if self._closed:
                new_conn.close()
                raise BudgetLedgerError("BudgetLedger is closed")
            self._conns.add(new_conn)
        self._local.conn = new_conn
        return new_conn

    def _init_db(self) -> None:
        conn = self._get_conn()
        for attempt in range(self._max_busy_retries + 1):
            try:
                conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms};")
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                for stmt in _SCHEMA_SQL:
                    conn.execute(stmt)
                return
            except sqlite3.OperationalError as exc:
                if _is_busy_error(exc) and attempt < self._max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise

    def _run_write_txn(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        conn = self._get_conn()
        for attempt in range(self._max_busy_retries + 1):
            in_txn = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                in_txn = True
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException as exc:
                if in_txn:
                    _rollback_quietly(conn)
                if _is_busy_error(exc) and attempt < self._max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise
        raise RuntimeError("Unreachable retry exhaustion")

    def _run_read(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        conn = self._get_conn()
        for attempt in range(self._max_busy_retries + 1):
            try:
                return fn(conn)
            except sqlite3.OperationalError as exc:
                if _is_busy_error(exc) and attempt < self._max_busy_retries:
                    _backoff_sleep(attempt)
                    continue
                raise
        raise RuntimeError("Unreachable retry exhaustion")

    def _resolve_scope_config(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        cap_override: Decimal | None = None,
    ) -> tuple[Decimal | None, Decimal | None]:
        row = conn.execute(
            "SELECT cap_usd, window_seconds FROM scope_caps WHERE scope_key = ?",
            (scope_key,),
        ).fetchone()
        cap: Decimal | None
        win: Decimal | None
        if row is not None:
            cap = Decimal(row["cap_usd"])
            if cap_override is not None:
                cap = min(cap, cap_override)
            raw_win = row["window_seconds"]
            if raw_win is None or raw_win == "global":
                win = None
            else:
                win = Decimal(raw_win)
        else:
            cap = self._default_cap_usd if cap_override is None else cap_override
            win = self._window_seconds
        return cap, win

    def _reap_expired_in_txn(
        self,
        conn: sqlite3.Connection,
        scope_key: str | None,
        now_ts: float,
    ) -> int:
        if scope_key is None:
            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'EXPIRED', expired_at = ?
                WHERE state = 'RESERVED' AND expires_at <= ?
                """,
                (now_ts, now_ts),
            )
        else:
            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'EXPIRED', expired_at = ?
                WHERE scope_key = ? AND state = 'RESERVED' AND expires_at <= ?
                """,
                (now_ts, scope_key, now_ts),
            )
        return cur.rowcount

    def _sum_active_reserved(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        window_id: str,
    ) -> Decimal:
        rows = conn.execute(
            """
            SELECT estimated_usd
            FROM reservations
            WHERE scope_key = ? AND window_id = ? AND state = 'RESERVED'
            """,
            (scope_key, window_id),
        ).fetchall()
        total = _ZERO
        for row in rows:
            total += Decimal(row["estimated_usd"])
        return total

    def _get_window_spend(
        self,
        conn: sqlite3.Connection,
        scope_key: str,
        window_id: str,
    ) -> Decimal:
        row = conn.execute(
            """
            SELECT spent_usd
            FROM window_spend
            WHERE scope_key = ? AND window_id = ?
            """,
            (scope_key, window_id),
        ).fetchone()
        if row is None:
            return _ZERO
        return Decimal(row["spent_usd"])

    def set_cap(
        self,
        scope_key: str,
        cap_usd: float,
        *,
        window_seconds: float | None = None,
    ) -> None:
        _validate_non_empty_str("scope_key", scope_key)
        cap = _to_decimal("cap_usd", cap_usd)
        win_str: str = "global"
        if window_seconds is not None:
            win = Decimal(str(_validate_float("window_seconds", window_seconds, allow_zero=False)))
            win_str = _format_decimal(win)
        cap_str = _format_decimal(cap)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO scope_caps (scope_key, cap_usd, window_seconds)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    cap_usd = excluded.cap_usd,
                    window_seconds = excluded.window_seconds
                """,
                (scope_key, cap_str, win_str),
            )

        self._run_write_txn(_op)

    def set_cap_usd(
        self,
        scope_key: str,
        cap_usd: float,
        *,
        window_seconds: float | None = None,
    ) -> None:
        """Explicit USD-named alias for set_cap()."""
        self.set_cap(scope_key, cap_usd, window_seconds=window_seconds)

    def reserve(
        self,
        agent_id: str,
        scope_key: str,
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_usd: float | None = None,
        now: float | None = None,
    ) -> ReservationHandle:
        _validate_non_empty_str("agent_id", agent_id)
        _validate_non_empty_str("scope_key", scope_key)
        est = _to_decimal("estimated_usd", estimated_usd)
        ttl = _validate_float("lease_ttl_s", lease_ttl_s, allow_zero=False)
        cap_override = None if cap_usd is None else _to_decimal("cap_usd", cap_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> ReservationHandle:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            eff_cap, eff_win = self._resolve_scope_config(conn, scope_key, cap_override)
            if eff_cap is None:
                raise ValueError(f"No budget cap configured for scope_key={scope_key!r}")
            window_id = _window_id_for(now_ts, eff_win)
            spent = self._get_window_spend(conn, scope_key, window_id)
            active = self._sum_active_reserved(conn, scope_key, window_id)
            if spent + active + est > eff_cap:
                raise InsufficientBudgetError(
                    f"Insufficient budget for scope={scope_key!r} window={window_id!r}: "
                    f"spent={float(spent)}, active_reserved={float(active)}, "
                    f"requested={float(est)}, cap={float(eff_cap)}"
                )
            reservation_id = uuid.uuid4().hex
            expires_at = now_ts + ttl
            conn.execute(
                """
                INSERT INTO reservations (
                    reservation_id, agent_id, scope_key, window_id,
                    estimated_usd, state, lease_ttl_s, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?)
                """,
                (
                    reservation_id,
                    agent_id,
                    scope_key,
                    window_id,
                    _format_decimal(est),
                    ttl,
                    now_ts,
                    expires_at,
                ),
            )
            return ReservationHandle(
                reservation_id=reservation_id,
                agent_id=agent_id,
                scope_key=scope_key,
                estimated_usd=float(est),
                lease_ttl_s=ttl,
                expires_at=expires_at,
                window_id=window_id,
            )

        return self._run_write_txn(_op)

    def commit(
        self,
        reservation_id: str,
        actual_usd: float,
        *,
        now: float | None = None,
    ) -> CommitReceipt:
        _validate_non_empty_str("reservation_id", reservation_id)
        actual = _to_decimal("actual_usd", actual_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> CommitReceipt | None:
            now_ts = time.time() if fixed_now is None else fixed_now
            row = conn.execute(
                """
                SELECT reservation_id, scope_key, window_id, estimated_usd, state, expires_at
                FROM reservations
                WHERE reservation_id = ?
                """,
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")
            state = row["state"]
            if state != "RESERVED":
                raise ReservationStateError(
                    f"Cannot commit reservation {reservation_id!r} in state {state!r}"
                )
            if float(row["expires_at"]) <= now_ts:
                conn.execute(
                    """
                    UPDATE reservations
                    SET state = 'EXPIRED', expired_at = ?
                    WHERE reservation_id = ? AND state = 'RESERVED'
                    """,
                    (now_ts, reservation_id),
                )
                return None

            scope_key = row["scope_key"]
            window_id = row["window_id"]
            est = Decimal(row["estimated_usd"])
            overage = max(_ZERO, actual - est)
            refund = max(_ZERO, est - actual)

            if overage > _ZERO:
                eff_cap, _ = self._resolve_scope_config(conn, scope_key, None)
                existing = self._get_window_spend(conn, scope_key, window_id)
                new_spent = existing + actual
                if eff_cap is not None and new_spent > eff_cap:
                    raise InsufficientBudgetError(
                        f"Commit overage would exceed cap for {scope_key!r}: "
                        f"new_spent={_format_decimal(new_spent)} > cap={_format_decimal(eff_cap)}"
                    )

            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'COMMITTED',
                    actual_usd = ?,
                    overage_usd = ?,
                    refund_usd = ?,
                    committed_at = ?
                WHERE reservation_id = ? AND state = 'RESERVED' AND expires_at > ?
                """,
                (
                    _format_decimal(actual),
                    _format_decimal(overage),
                    _format_decimal(refund),
                    now_ts,
                    reservation_id,
                    now_ts,
                ),
            )
            if cur.rowcount != 1:
                raise ReservationStateError(
                    f"Concurrent state change while committing reservation {reservation_id!r}"
                )

            existing = self._get_window_spend(conn, scope_key, window_id)
            new_spent = existing + actual
            conn.execute(
                """
                INSERT INTO window_spend (scope_key, window_id, spent_usd)
                VALUES (?, ?, ?)
                ON CONFLICT(scope_key, window_id) DO UPDATE SET
                    spent_usd = excluded.spent_usd
                """,
                (scope_key, window_id, _format_decimal(new_spent)),
            )

            return CommitReceipt(
                reservation_id=reservation_id,
                scope_key=scope_key,
                estimated_usd=float(est),
                actual_usd=float(actual),
                overage_usd=float(overage),
                refund_usd=float(refund),
                spent_usd_after=float(new_spent),
                window_id=window_id,
            )

        result = self._run_write_txn(_op)
        if result is None:
            raise ReservationStateError(f"Cannot commit expired reservation {reservation_id!r}")
        return result

    def rollback(self, reservation_id: str, reason: str = "") -> bool:
        _validate_non_empty_str("reservation_id", reservation_id)

        def _op(conn: sqlite3.Connection) -> bool:
            now_ts = time.time()
            row = conn.execute(
                "SELECT state FROM reservations WHERE reservation_id = ?",
                (reservation_id,),
            ).fetchone()
            if row is None:
                raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")
            state = row["state"]
            if state == "COMMITTED":
                raise ReservationStateError(
                    f"Cannot rollback committed reservation {reservation_id!r}"
                )
            if state in ("ROLLED_BACK", "EXPIRED"):
                return False

            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'ROLLED_BACK',
                    rolled_back_at = ?,
                    rollback_reason = ?
                WHERE reservation_id = ? AND state = 'RESERVED'
                """,
                (now_ts, reason, reservation_id),
            )
            return cur.rowcount == 1

        return self._run_write_txn(_op)

    def reap_expired(
        self,
        scope_key: str | None = None,
        *,
        now: float | None = None,
    ) -> int:
        if scope_key is not None:
            _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)
        return self._run_write_txn(
            lambda conn: self._reap_expired_in_txn(
                conn, scope_key, time.time() if fixed_now is None else fixed_now
            )
        )

    def current_spend(
        self,
        scope_key: str,
        *,
        include_all_windows: bool = False,
        now: float | None = None,
    ) -> float:
        _validate_non_empty_str("scope_key", scope_key)
        now_ts = time.time() if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> float:
            if include_all_windows:
                rows = conn.execute(
                    "SELECT spent_usd FROM window_spend WHERE scope_key = ?",
                    (scope_key,),
                ).fetchall()
                total = _ZERO
                for row in rows:
                    total += Decimal(row["spent_usd"])
                return float(total)

            _, eff_win = self._resolve_scope_config(conn, scope_key)
            window_id = _window_id_for(now_ts, eff_win)
            return float(self._get_window_spend(conn, scope_key, window_id))

        return self._run_read(_op)

    def active_reserved(
        self,
        scope_key: str,
        *,
        now: float | None = None,
    ) -> float:
        _validate_non_empty_str("scope_key", scope_key)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> float:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            _, eff_win = self._resolve_scope_config(conn, scope_key)
            window_id = _window_id_for(now_ts, eff_win)
            return float(self._sum_active_reserved(conn, scope_key, window_id))

        return self._run_write_txn(_op)

    def snapshot(
        self,
        scope_key: str,
        *,
        cap_usd: float | None = None,
        now: float | None = None,
    ) -> BudgetSnapshot:
        _validate_non_empty_str("scope_key", scope_key)
        cap_override = None if cap_usd is None else _to_decimal("cap_usd", cap_usd)
        fixed_now = None if now is None else _validate_float("now", now, allow_zero=True)

        def _op(conn: sqlite3.Connection) -> BudgetSnapshot:
            now_ts = time.time() if fixed_now is None else fixed_now
            self._reap_expired_in_txn(conn, scope_key, now_ts)
            eff_cap, eff_win = self._resolve_scope_config(conn, scope_key, cap_override)
            if eff_cap is None:
                raise ValueError(f"No budget cap configured for scope_key={scope_key!r}")
            window_id = _window_id_for(now_ts, eff_win)
            spent = self._get_window_spend(conn, scope_key, window_id)
            active = self._sum_active_reserved(conn, scope_key, window_id)
            available = max(0.0, float(eff_cap - spent - active))
            return BudgetSnapshot(
                scope_key=scope_key,
                window_id=window_id,
                cap_usd=float(eff_cap),
                spent_usd=float(spent),
                active_reserved_usd=float(active),
                available_usd=available,
            )

        return self._run_write_txn(_op)

    @contextmanager
    def sync_lease(
        self,
        agent_id: str,
        scope_key: str,
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_usd: float | None = None,
    ) -> Iterator[LeaseContext]:
        handle = self.reserve(
            agent_id,
            scope_key,
            estimated_usd,
            lease_ttl_s,
            cap_usd=cap_usd,
        )
        ctx = LeaseContext(self, handle)
        exc_occurred = False
        try:
            yield ctx
        except BaseException:
            exc_occurred = True
            raise
        finally:
            if not ctx._committed and not ctx._rolled_back:
                reason = "exception" if exc_occurred else "uncommitted_exit"
                try:
                    ctx.rollback(reason=reason)
                except ReservationStateError:
                    if not exc_occurred:
                        raise

    @asynccontextmanager
    async def lease(
        self,
        agent_id: str,
        scope_key: str,
        estimated_usd: float,
        lease_ttl_s: float = 60.0,
        *,
        cap_usd: float | None = None,
    ) -> AsyncIterator[LeaseContext]:
        reserve_task = asyncio.create_task(
            asyncio.to_thread(
                self.reserve,
                agent_id,
                scope_key,
                estimated_usd,
                lease_ttl_s,
                cap_usd=cap_usd,
            )
        )
        try:
            handle = await asyncio.shield(reserve_task)
        except asyncio.CancelledError:
            while not reserve_task.done():
                try:
                    await asyncio.shield(reserve_task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            if reserve_task.done() and not reserve_task.cancelled() and reserve_task.exception() is None:
                acquired = reserve_task.result()

                def _rollback_on_cancel() -> None:
                    try:
                        self.rollback(acquired.reservation_id, "cancelled_during_acquire")
                    except ReservationStateError:
                        pass

                rb_task = asyncio.create_task(asyncio.to_thread(_rollback_on_cancel))
                while not rb_task.done():
                    try:
                        await asyncio.shield(rb_task)
                    except asyncio.CancelledError:
                        continue
                    except BaseException:
                        break
                if rb_task.done() and not rb_task.cancelled():
                    rb_task.exception()
            raise
        ctx = LeaseContext(self, handle)
        exc_occurred = False
        try:
            yield ctx
        except BaseException:
            exc_occurred = True
            raise
        finally:
            if not ctx._committed and not ctx._rolled_back:
                reason = "exception" if exc_occurred else "uncommitted_exit"
                try:
                    await asyncio.to_thread(ctx.rollback, reason)
                except ReservationStateError:
                    if not exc_occurred:
                        raise

    def close(self) -> None:
        with self._conns_lock:
            self._closed = True
            conns = list(self._conns)
            self._conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        if hasattr(self._local, "conn"):
            delattr(self._local, "conn")

    def __enter__(self) -> BudgetLedger:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
