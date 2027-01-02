"""SQLite connection lifecycle, retry loops, and schema initialization cell."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import TypeVar

from fractalpus.budget.ledger_cells.models import (
    _SCHEMA_SQL,
    _ZERO,
    DEFAULT_EMBEDDED_LLM_SCOPE_CAPS,
    DEFAULT_JEV_SCOPE_CAPS,
    BudgetReconciliationReceipt,
)
from fractalpus.budget.ledger_cells.schema_and_caps import (
    ensure_reservations_schema_migrations,
    reconcile_legacy_default_caps_detailed_in_conn,
    reconcile_reservations_in_txn,
    seed_default_scope_caps_in_conn,
)
from fractalpus.strangler_cells import budget_ledger_helpers as _helpers

_T = TypeVar("_T")


def open_sqlite_connection(db_path: Path, busy_timeout_ms: int) -> sqlite3.Connection:
    """Open an autocommit SQLite connection configured with ``Row`` factory and busy timeout."""
    conn = sqlite3.connect(
        str(db_path),
        timeout=busy_timeout_ms / 1000.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms};")
    except sqlite3.OperationalError:
        pass
    return conn


def init_db_with_retry(
    *,
    db_path: Path,
    is_memory: bool,
    is_peer_proxy: bool,
    seed_default_caps: bool,
    busy_timeout_ms: int,
    max_busy_retries: int,
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
    connection_scope: Callable[[], object],
    should_reconcile_legacy: Callable[[], bool],
) -> tuple[BudgetReconciliationReceipt, Decimal | None, Decimal | None]:
    """Initialize schema, run migrations, reconcile legacy caps/reservations, and persist meta."""
    for attempt in range(max_busy_retries + 1):
        try:
            with connection_scope() as conn:  # type: ignore[attr-defined]
                conn.execute(f"PRAGMA busy_timeout={busy_timeout_ms};")
                if not is_memory:
                    try:
                        conn.execute("PRAGMA journal_mode=WAL;")
                        conn.execute("PRAGMA synchronous=NORMAL;")
                    except sqlite3.OperationalError as wal_exc:
                        if _helpers._is_busy_error(wal_exc):
                            raise
                for stmt in _SCHEMA_SQL:
                    conn.execute(stmt)
                ensure_reservations_schema_migrations(conn)

                eff_default_cap = default_cap_usd
                eff_window_s = window_seconds
                in_txn = False
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    in_txn = True
                    now_ts = time.time()
                    purged_keys: list[str] = []
                    expired_cnt = orphaned_cnt = 0
                    released_usd = _ZERO
                    uncapped_cfg = should_reconcile_legacy()

                    if seed_default_caps:
                        seed_default_scope_caps_in_conn(conn, DEFAULT_JEV_SCOPE_CAPS)
                        seed_default_scope_caps_in_conn(conn, DEFAULT_EMBEDDED_LLM_SCOPE_CAPS)
                    elif uncapped_cfg:
                        purged_keys = reconcile_legacy_default_caps_detailed_in_conn(conn)

                    if not is_peer_proxy:
                        expired_cnt, orphaned_cnt, released_usd = reconcile_reservations_in_txn(
                            conn, None, now_ts
                        )

                    if is_peer_proxy:
                        for mrow in conn.execute(
                            "SELECT key, value FROM ledger_meta "
                            "WHERE key IN ('default_cap_usd', 'window_seconds')"
                        ).fetchall():
                            if mrow["key"] == "default_cap_usd":
                                eff_default_cap = Decimal(mrow["value"])
                            elif mrow["key"] == "window_seconds":
                                eff_window_s = Decimal(mrow["value"])
                    else:
                        for meta_key, meta_val in (
                            ("default_cap_usd", eff_default_cap),
                            ("window_seconds", eff_window_s),
                        ):
                            if meta_val is not None:
                                conn.execute(
                                    """
                                    INSERT INTO ledger_meta (key, value)
                                    VALUES (?, ?)
                                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                                    """,
                                    (meta_key, _helpers._format_decimal(meta_val)),
                                )
                    conn.execute("COMMIT")
                    in_txn = False
                    receipt = BudgetReconciliationReceipt(
                        db_path=str(db_path),
                        uncapped_config=uncapped_cfg,
                        purged_legacy_caps=len(purged_keys),
                        purged_scope_keys=tuple(purged_keys),
                        reconciled_expired_reservations=expired_cnt,
                        reconciled_orphaned_reservations=orphaned_cnt,
                        released_reserved_usd=float(released_usd),
                        timestamp=now_ts,
                    )
                    return receipt, eff_default_cap, eff_window_s
                except BaseException:
                    if in_txn:
                        _helpers._rollback_quietly(conn)
                    raise
        except (sqlite3.OperationalError, PermissionError) as exc:
            if _helpers._is_busy_error(exc) and attempt < max_busy_retries:
                _helpers._backoff_sleep(attempt)
                continue
            raise
    raise RuntimeError("Unreachable retry exhaustion")


def run_write_txn(
    connection_scope: Callable[[], object],
    max_busy_retries: int,
    fn: Callable[[sqlite3.Connection], _T],
) -> _T:
    """Execute ``fn`` inside an immediate SQLite write transaction with busy backoff."""
    for attempt in range(max_busy_retries + 1):
        try:
            with connection_scope() as conn:  # type: ignore[attr-defined]
                in_txn = False
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    in_txn = True
                    result = fn(conn)
                    conn.execute("COMMIT")
                    return result
                except BaseException:
                    if in_txn:
                        _helpers._rollback_quietly(conn)
                    raise
        except (sqlite3.OperationalError, PermissionError) as exc:
            if _helpers._is_busy_error(exc) and attempt < max_busy_retries:
                _helpers._backoff_sleep(attempt)
                continue
            raise
    raise RuntimeError("Unreachable retry exhaustion")


def run_read(
    connection_scope: Callable[[], object],
    max_busy_retries: int,
    fn: Callable[[sqlite3.Connection], _T],
) -> _T:
    """Execute a read-only callable against a scoped SQLite connection with busy backoff."""
    for attempt in range(max_busy_retries + 1):
        try:
            with connection_scope() as conn:  # type: ignore[attr-defined]
                return fn(conn)
        except (sqlite3.OperationalError, PermissionError) as exc:
            if _helpers._is_busy_error(exc) and attempt < max_busy_retries:
                _helpers._backoff_sleep(attempt)
                continue
            raise
    raise RuntimeError("Unreachable retry exhaustion")
