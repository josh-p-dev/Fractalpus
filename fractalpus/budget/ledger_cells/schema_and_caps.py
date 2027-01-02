"""Schema migrations, scope-cap persistence, and reservation reconciliation cell."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation

from fractalpus.budget.ledger_cells.models import (
    _ZERO,
    LEGACY_DEFAULT_SCOPE_CAPS,
)
from fractalpus.strangler_cells import budget_ledger_helpers as _helpers


def ensure_reservations_schema_migrations(conn: sqlite3.Connection) -> None:
    """Add missing columns to legacy ``reservations`` tables idempotently."""
    cols = {
        str(row["name"]).lower()
        for row in conn.execute("PRAGMA table_info(reservations)").fetchall()
    }
    if "owner_pid" not in cols:
        conn.execute("ALTER TABLE reservations ADD COLUMN owner_pid INTEGER")
    if "conversation_id" not in cols:
        conn.execute("ALTER TABLE reservations ADD COLUMN conversation_id TEXT")


def resolve_scope_config(
    conn: sqlite3.Connection,
    scope_key: str,
    *,
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
    cap_override: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None]:
    """Resolve effective ``(cap_usd, window_seconds)`` for ``scope_key``."""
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
        cap = default_cap_usd if cap_override is None else cap_override
        win = window_seconds
    return cap, win


def reconcile_reservations_in_txn(
    conn: sqlite3.Connection,
    scope_key: str | None,
    now_ts: float,
    *,
    exclude_reservation_ids: Sequence[str] = (),
) -> tuple[int, int, Decimal]:
    """Reconcile stale TTL-expired and dead-PID orphaned RESERVED rows atomically."""
    excluded = set(exclude_reservation_ids)
    released = _ZERO

    if scope_key is None:
        expired_rows = conn.execute(
            """
            SELECT reservation_id, estimated_usd
            FROM reservations
            WHERE state = 'RESERVED' AND expires_at <= ?
            """,
            (now_ts,),
        ).fetchall()
    else:
        expired_rows = conn.execute(
            """
            SELECT reservation_id, estimated_usd
            FROM reservations
            WHERE scope_key = ? AND state = 'RESERVED' AND expires_at <= ?
            """,
            (scope_key, now_ts),
        ).fetchall()

    expired_count = 0
    for row in expired_rows:
        rid = str(row["reservation_id"])
        if rid in excluded:
            continue
        cur = conn.execute(
            """
            UPDATE reservations
            SET state = 'EXPIRED',
                expired_at = ?,
                rollback_reason = COALESCE(rollback_reason, 'stale_ttl_reconciled')
            WHERE reservation_id = ? AND state = 'RESERVED'
            """,
            (now_ts, rid),
        )
        if cur.rowcount == 1:
            expired_count += 1
            released += Decimal(row["estimated_usd"])

    if scope_key is None:
        pid_rows = conn.execute(
            """
            SELECT reservation_id, estimated_usd, owner_pid
            FROM reservations
            WHERE state = 'RESERVED' AND owner_pid IS NOT NULL
              AND (conversation_id IS NULL OR TRIM(conversation_id) = '')
            """
        ).fetchall()
    else:
        pid_rows = conn.execute(
            """
            SELECT reservation_id, estimated_usd, owner_pid
            FROM reservations
            WHERE scope_key = ? AND state = 'RESERVED' AND owner_pid IS NOT NULL
              AND (conversation_id IS NULL OR TRIM(conversation_id) = '')
            """,
            (scope_key,),
        ).fetchall()

    orphaned_count = 0
    pid_alive_cache: dict[int, bool] = {}
    for row in pid_rows:
        rid = str(row["reservation_id"])
        if rid in excluded:
            continue
        raw_pid = row["owner_pid"]
        try:
            owner_pid = int(raw_pid)
        except (TypeError, ValueError):
            continue
        alive = pid_alive_cache.get(owner_pid)
        if alive is None:
            alive = _helpers._is_pid_alive(owner_pid)
            pid_alive_cache[owner_pid] = alive
        if not alive:
            cur = conn.execute(
                """
                UPDATE reservations
                SET state = 'EXPIRED',
                    expired_at = ?,
                    rollback_reason = COALESCE(rollback_reason, 'orphaned_dead_pid')
                WHERE reservation_id = ? AND state = 'RESERVED'
                """,
                (now_ts, rid),
            )
            if cur.rowcount == 1:
                orphaned_count += 1
                released += Decimal(row["estimated_usd"])

    return expired_count, orphaned_count, released


def reap_expired_in_txn(
    conn: sqlite3.Connection,
    scope_key: str | None,
    now_ts: float,
) -> int:
    """Reap expired and orphaned reservations and return total count."""
    expired_cnt, orphaned_cnt, _ = reconcile_reservations_in_txn(conn, scope_key, now_ts)
    return expired_cnt + orphaned_cnt


def sum_active_reserved(
    conn: sqlite3.Connection,
    scope_key: str,
    window_id: str,
) -> Decimal:
    """Sum ``estimated_usd`` across active ``RESERVED`` rows in a scope window."""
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


def get_window_spend(
    conn: sqlite3.Connection,
    scope_key: str,
    window_id: str,
) -> Decimal:
    """Return committed spend for ``(scope_key, window_id)``."""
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


def seed_default_scope_caps_in_conn(
    conn: sqlite3.Connection,
    caps: Mapping[str, tuple[float, float | None]],
) -> int:
    """Idempotently insert missing scope caps without overwriting existing ones."""
    inserted = 0
    for scope_key, (cap_usd, window_seconds) in caps.items():
        _helpers._validate_non_empty_str("scope_key", scope_key)
        cap = _helpers._to_decimal("cap_usd", cap_usd)
        win_str = "global"
        if window_seconds is not None:
            win = Decimal(
                str(_helpers._validate_float("window_seconds", window_seconds, allow_zero=False))
            )
            win_str = _helpers._format_decimal(win)
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO scope_caps (scope_key, cap_usd, window_seconds)
            VALUES (?, ?, ?)
            """,
            (scope_key, _helpers._format_decimal(cap), win_str),
        )
        if cur.rowcount > 0:
            inserted += cur.rowcount
    return inserted


def reconcile_legacy_default_caps_detailed_in_conn(conn: sqlite3.Connection) -> list[str]:
    """Delete stale legacy $1/$2/$0.5 default scope_caps rows without touching explicit caps."""
    rows = conn.execute(
        "SELECT scope_key, cap_usd, window_seconds FROM scope_caps ORDER BY scope_key"
    ).fetchall()
    purged: list[str] = []
    for row in rows:
        scope_key = str(row["scope_key"])
        legacy = LEGACY_DEFAULT_SCOPE_CAPS.get(scope_key)
        if legacy is None:
            continue
        legacy_cap, legacy_win = legacy
        try:
            persisted_cap = Decimal(str(row["cap_usd"]))
        except (InvalidOperation, TypeError, ValueError):
            persisted_cap = None
        if persisted_cap is None or persisted_cap != Decimal(str(legacy_cap)):
            continue
        raw_win = row["window_seconds"]
        if legacy_win is None:
            win_matches = raw_win is None or str(raw_win) == "global"
        else:
            try:
                win_matches = (
                    raw_win is not None
                    and str(raw_win) != "global"
                    and Decimal(str(raw_win)) == Decimal(str(legacy_win))
                )
            except (InvalidOperation, TypeError, ValueError):
                win_matches = False
        if win_matches:
            cur = conn.execute(
                "DELETE FROM scope_caps WHERE scope_key = ?",
                (scope_key,),
            )
            if cur.rowcount > 0:
                purged.append(scope_key)
    return purged


def reconcile_legacy_default_caps_in_conn(conn: sqlite3.Connection) -> int:
    """Delete stale legacy default scope_caps rows and return the number purged."""
    return len(reconcile_legacy_default_caps_detailed_in_conn(conn))


def list_scope_caps_in_conn(
    conn: sqlite3.Connection,
) -> dict[str, tuple[float, float | None]]:
    """Return all persisted scope caps as ``{scope_key: (cap_usd, window_seconds_or_None)}``."""
    rows = conn.execute(
        "SELECT scope_key, cap_usd, window_seconds FROM scope_caps ORDER BY scope_key"
    ).fetchall()
    out: dict[str, tuple[float, float | None]] = {}
    for row in rows:
        raw_win = row["window_seconds"]
        win = None if (raw_win is None or raw_win == "global") else float(raw_win)
        out[row["scope_key"]] = (float(row["cap_usd"]), win)
    return out


def set_cap_in_conn(
    conn: sqlite3.Connection,
    scope_key: str,
    cap_str: str,
    win_str: str,
) -> None:
    """Upsert a formatted scope cap row."""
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
