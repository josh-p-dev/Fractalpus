"""Atomic reserve/commit/rollback/snapshot SQLite transaction helpers."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Sequence
from decimal import Decimal

from fractalpus.budget.ledger_cells.models import (
    _ZERO,
    BudgetSnapshot,
    CommitReceipt,
    InsufficientBudgetError,
    ReservationHandle,
    ReservationNotFoundError,
    ReservationStateError,
)
from fractalpus.budget.ledger_cells.schema_and_caps import (
    get_window_spend,
    reap_expired_in_txn,
    reconcile_legacy_default_caps_detailed_in_conn,
    resolve_scope_config,
    sum_active_reserved,
)
from fractalpus.strangler_cells import budget_ledger_helpers as _helpers


def reconcile_missing_commit_in_txn(
    conn: sqlite3.Connection,
    reservation_id: str,
    actual: Decimal,
    now_ts: float,
    reconcile_scope: str,
    *,
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
) -> CommitReceipt:
    """Record an unreserved reconciliation commit atomically while enforcing cap & active holds."""
    reap_expired_in_txn(conn, reconcile_scope, now_ts)
    eff_cap, eff_win = resolve_scope_config(
        conn,
        reconcile_scope,
        default_cap_usd=default_cap_usd,
        window_seconds=window_seconds,
    )
    if actual > _ZERO and eff_cap is None:
        raise InsufficientBudgetError(
            f"No budget cap configured for scope_key={reconcile_scope!r}"
        )
    window_id = _helpers._window_id_for(now_ts, eff_win)
    existing = get_window_spend(conn, reconcile_scope, window_id)
    active = sum_active_reserved(conn, reconcile_scope, window_id)
    new_spent = existing + actual
    if actual > _ZERO and eff_cap is not None and new_spent + active > eff_cap:
        raise InsufficientBudgetError(
            f"Reconciliation commit would exceed cap for {reconcile_scope!r}: "
            f"spent={_helpers._format_decimal(existing)}, "
            f"active_reserved={_helpers._format_decimal(active)}, "
            f"actual={_helpers._format_decimal(actual)}, "
            f"cap={_helpers._format_decimal(eff_cap)}"
        )
    conn.execute(
        """
        INSERT INTO reservations (
            reservation_id, agent_id, scope_key, window_id,
            estimated_usd, actual_usd, overage_usd, refund_usd,
            state, lease_ttl_s, created_at, expires_at, committed_at
        ) VALUES (?, ?, ?, ?, '0', ?, ?, '0', 'COMMITTED', 0.0, ?, ?, ?)
        """,
        (
            reservation_id,
            "reconciled_unreserved",
            reconcile_scope,
            window_id,
            _helpers._format_decimal(actual),
            _helpers._format_decimal(actual),
            now_ts,
            now_ts,
            now_ts,
        ),
    )
    conn.execute(
        """
        INSERT INTO window_spend (scope_key, window_id, spent_usd)
        VALUES (?, ?, ?)
        ON CONFLICT(scope_key, window_id) DO UPDATE SET
            spent_usd = excluded.spent_usd
        """,
        (reconcile_scope, window_id, _helpers._format_decimal(new_spent)),
    )
    return CommitReceipt(
        reservation_id=reservation_id,
        scope_key=reconcile_scope,
        estimated_usd=0.0,
        actual_usd=float(actual),
        overage_usd=float(actual),
        refund_usd=0.0,
        spent_usd_after=float(new_spent),
        window_id=window_id,
    )


def commit_reservation_in_txn(
    conn: sqlite3.Connection,
    reservation_id: str,
    actual: Decimal,
    now_ts: float,
    *,
    allow_expired: bool,
    allow_missing: bool = True,
    reconcile_missing_scope: str | None = None,
    default_reconcile_missing_scope: str | None = None,
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
) -> CommitReceipt | None:
    """Commit a single reservation inside an active write transaction."""
    row = conn.execute(
        """
        SELECT reservation_id, scope_key, window_id, estimated_usd,
               actual_usd, overage_usd, refund_usd, state, expires_at, expired_at
        FROM reservations
        WHERE reservation_id = ?
        """,
        (reservation_id,),
    ).fetchone()
    if row is None:
        if allow_missing and actual == _ZERO:
            return CommitReceipt(
                reservation_id=reservation_id,
                scope_key="missing",
                estimated_usd=0.0,
                actual_usd=0.0,
                overage_usd=0.0,
                refund_usd=0.0,
                spent_usd_after=0.0,
                window_id="missing",
            )
        eff_scope = (
            reconcile_missing_scope
            if reconcile_missing_scope is not None
            else default_reconcile_missing_scope
        )
        if allow_missing and eff_scope is not None:
            return reconcile_missing_commit_in_txn(
                conn,
                reservation_id,
                actual,
                now_ts,
                eff_scope,
                default_cap_usd=default_cap_usd,
                window_seconds=window_seconds,
            )
        raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")

    state = row["state"]
    if state == "ROLLED_BACK":
        raise ReservationStateError(
            f"Cannot commit reservation {reservation_id!r} in state 'ROLLED_BACK'"
        )

    scope_key = row["scope_key"]
    window_id = row["window_id"]
    est = Decimal(row["estimated_usd"])

    if state == "COMMITTED":
        persisted_actual = Decimal(row["actual_usd"])
        if persisted_actual == actual:
            persisted_overage = (
                Decimal(row["overage_usd"])
                if row["overage_usd"] is not None
                else max(_ZERO, persisted_actual - est)
            )
            persisted_refund = (
                Decimal(row["refund_usd"])
                if row["refund_usd"] is not None
                else max(_ZERO, est - persisted_actual)
            )
            current_spent = get_window_spend(conn, scope_key, window_id)
            return CommitReceipt(
                reservation_id=reservation_id,
                scope_key=scope_key,
                estimated_usd=float(est),
                actual_usd=float(persisted_actual),
                overage_usd=float(persisted_overage),
                refund_usd=float(persisted_refund),
                spent_usd_after=float(current_spent),
                window_id=window_id,
            )
        raise ReservationStateError(
            f"Reservation {reservation_id!r} already committed with different "
            f"actual_usd={row['actual_usd']} (got {_helpers._format_decimal(actual)})"
        )

    is_expired = (state == "EXPIRED") or (
        state == "RESERVED" and float(row["expires_at"]) <= now_ts
    )
    if is_expired:
        if not allow_expired:
            if state == "RESERVED":
                conn.execute(
                    """
                    UPDATE reservations
                    SET state = 'EXPIRED', expired_at = ?
                    WHERE reservation_id = ? AND state = 'RESERVED'
                    """,
                    (now_ts, reservation_id),
                )
                return None
            raise ReservationStateError(
                f"Cannot commit reservation {reservation_id!r} in state 'EXPIRED'"
            )

        existing = get_window_spend(conn, scope_key, window_id)
        new_spent = existing + actual
        if actual > _ZERO:
            eff_cap, _ = resolve_scope_config(
                conn,
                scope_key,
                default_cap_usd=default_cap_usd,
                window_seconds=window_seconds,
            )
            if eff_cap is not None and new_spent > eff_cap:
                raise InsufficientBudgetError(
                    f"Late commit would exceed cap for {scope_key!r}: "
                    f"new_spent={_helpers._format_decimal(new_spent)} > "
                    f"cap={_helpers._format_decimal(eff_cap)}"
                )

        overage = max(_ZERO, actual - est)
        refund = max(_ZERO, est - actual)
        cur = conn.execute(
            """
            UPDATE reservations
            SET state = 'COMMITTED',
                actual_usd = ?,
                overage_usd = ?,
                refund_usd = ?,
                committed_at = ?,
                expired_at = COALESCE(expired_at, ?)
            WHERE reservation_id = ? AND state IN ('RESERVED', 'EXPIRED')
            """,
            (
                _helpers._format_decimal(actual),
                _helpers._format_decimal(overage),
                _helpers._format_decimal(refund),
                now_ts,
                now_ts,
                reservation_id,
            ),
        )
        if cur.rowcount != 1:
            raise ReservationStateError(
                f"Concurrent state change while committing reservation {reservation_id!r}"
            )

        conn.execute(
            """
            INSERT INTO window_spend (scope_key, window_id, spent_usd)
            VALUES (?, ?, ?)
            ON CONFLICT(scope_key, window_id) DO UPDATE SET
                spent_usd = excluded.spent_usd
            """,
            (scope_key, window_id, _helpers._format_decimal(new_spent)),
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

    if state != "RESERVED":
        raise ReservationStateError(
            f"Cannot commit reservation {reservation_id!r} in state {state!r}"
        )

    overage = max(_ZERO, actual - est)
    refund = max(_ZERO, est - actual)
    if overage > _ZERO:
        eff_cap, _ = resolve_scope_config(
            conn,
            scope_key,
            default_cap_usd=default_cap_usd,
            window_seconds=window_seconds,
        )
        existing = get_window_spend(conn, scope_key, window_id)
        new_spent = existing + actual
        if eff_cap is not None and new_spent > eff_cap:
            raise InsufficientBudgetError(
                f"Commit overage would exceed cap for {scope_key!r}: "
                f"new_spent={_helpers._format_decimal(new_spent)} > "
                f"cap={_helpers._format_decimal(eff_cap)}"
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
            _helpers._format_decimal(actual),
            _helpers._format_decimal(overage),
            _helpers._format_decimal(refund),
            now_ts,
            reservation_id,
            now_ts,
        ),
    )
    if cur.rowcount != 1:
        raise ReservationStateError(
            f"Concurrent state change while committing reservation {reservation_id!r}"
        )

    existing = get_window_spend(conn, scope_key, window_id)
    new_spent = existing + actual
    conn.execute(
        """
        INSERT INTO window_spend (scope_key, window_id, spent_usd)
        VALUES (?, ?, ?)
        ON CONFLICT(scope_key, window_id) DO UPDATE SET
            spent_usd = excluded.spent_usd
        """,
        (scope_key, window_id, _helpers._format_decimal(new_spent)),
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


def reserve_in_txn(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    scope_key: str,
    est: Decimal,
    ttl: float,
    now_ts: float,
    cap_override: Decimal | None,
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
    should_reconcile_legacy: bool,
    eff_pid: int | None,
    eff_conv_id: str | None,
) -> ReservationHandle:
    """Create a single reservation atomically inside an active write transaction."""
    if should_reconcile_legacy:
        reconcile_legacy_default_caps_detailed_in_conn(conn)
    reap_expired_in_txn(conn, scope_key, now_ts)
    eff_cap, eff_win = resolve_scope_config(
        conn,
        scope_key,
        default_cap_usd=default_cap_usd,
        window_seconds=window_seconds,
        cap_override=cap_override,
    )
    if eff_cap is None and not should_reconcile_legacy:
        raise InsufficientBudgetError(
            f"No budget cap configured for scope_key={scope_key!r}"
        )
    window_id = _helpers._window_id_for(now_ts, eff_win)
    spent = get_window_spend(conn, scope_key, window_id)
    active = sum_active_reserved(conn, scope_key, window_id)
    if eff_cap is not None and spent + active + est > eff_cap:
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
            estimated_usd, state, lease_ttl_s, created_at, expires_at,
            owner_pid, conversation_id
        ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?, ?)
        """,
        (
            reservation_id,
            agent_id,
            scope_key,
            window_id,
            _helpers._format_decimal(est),
            ttl,
            now_ts,
            expires_at,
            eff_pid,
            eff_conv_id,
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
        conversation_id=eff_conv_id,
    )


def reserve_scopes_in_txn(
    conn: sqlite3.Connection,
    *,
    agent_id: str,
    deduped_scopes: Sequence[str],
    est: Decimal,
    ttl: float,
    now_ts: float,
    parsed_overrides: dict[str, Decimal],
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
    should_reconcile_legacy: bool,
    eff_pid: int | None,
    eff_conv_id: str | None,
) -> list[ReservationHandle]:
    """Atomically reserve budget across multiple scopes in a single write transaction."""
    if should_reconcile_legacy:
        reconcile_legacy_default_caps_detailed_in_conn(conn)
    checks: list[tuple[str, str]] = []
    for sk in deduped_scopes:
        reap_expired_in_txn(conn, sk, now_ts)
        eff_cap, eff_win = resolve_scope_config(
            conn,
            sk,
            default_cap_usd=default_cap_usd,
            window_seconds=window_seconds,
            cap_override=parsed_overrides.get(sk),
        )
        if eff_cap is None and not should_reconcile_legacy:
            raise InsufficientBudgetError(
                f"No budget cap configured for scope_key={sk!r}"
            )
        window_id = _helpers._window_id_for(now_ts, eff_win)
        spent = get_window_spend(conn, sk, window_id)
        active = sum_active_reserved(conn, sk, window_id)
        if eff_cap is not None and spent + active + est > eff_cap:
            raise InsufficientBudgetError(
                f"Insufficient budget for scope={sk!r} window={window_id!r}: "
                f"spent={float(spent)}, active_reserved={float(active)}, "
                f"requested={float(est)}, cap={float(eff_cap)}"
            )
        checks.append((sk, window_id))

    handles: list[ReservationHandle] = []
    expires_at = now_ts + ttl
    est_str = _helpers._format_decimal(est)
    for sk, window_id in checks:
        reservation_id = uuid.uuid4().hex
        conn.execute(
            """
            INSERT INTO reservations (
                reservation_id, agent_id, scope_key, window_id,
                estimated_usd, state, lease_ttl_s, created_at, expires_at,
                owner_pid, conversation_id
            ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?, ?)
            """,
            (
                reservation_id,
                agent_id,
                sk,
                window_id,
                est_str,
                ttl,
                now_ts,
                expires_at,
                eff_pid,
                eff_conv_id,
            ),
        )
        handles.append(
            ReservationHandle(
                reservation_id=reservation_id,
                agent_id=agent_id,
                scope_key=sk,
                estimated_usd=float(est),
                lease_ttl_s=ttl,
                expires_at=expires_at,
                window_id=window_id,
                conversation_id=eff_conv_id,
            )
        )
    return handles


def rollback_scopes_in_txn(
    conn: sqlite3.Connection,
    res_ids: Sequence[str],
    reason: str,
    now_ts: float,
    *,
    allow_missing: bool,
) -> int:
    """Roll back multiple reservations in a single write transaction."""
    rolled = 0
    for reservation_id in res_ids:
        row = conn.execute(
            "SELECT state FROM reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            if allow_missing:
                continue
            raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")
        state = row["state"]
        if state == "COMMITTED":
            raise ReservationStateError(
                f"Cannot rollback committed reservation {reservation_id!r}"
            )
        if state in ("ROLLED_BACK", "EXPIRED"):
            continue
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
        rolled += cur.rowcount
    return rolled


def rollback_in_txn(
    conn: sqlite3.Connection,
    reservation_id: str,
    reason: str,
    now_ts: float,
    *,
    allow_missing: bool,
) -> tuple[bool, bool]:
    """Roll back one reservation; return ``(rolled_back, missing_locally)``."""
    row = conn.execute(
        "SELECT state FROM reservations WHERE reservation_id = ?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        if allow_missing:
            return False, True
        raise ReservationNotFoundError(f"Reservation not found: {reservation_id!r}")
    state = row["state"]
    if state == "COMMITTED":
        raise ReservationStateError(
            f"Cannot rollback committed reservation {reservation_id!r}"
        )
    if state in ("ROLLED_BACK", "EXPIRED"):
        return False, False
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
    return cur.rowcount == 1, False


def release_or_expire_in_txn(
    conn: sqlite3.Connection,
    reservation_id: str,
    reason: str,
    now_ts: float,
) -> tuple[bool, bool]:
    """Release or expire a reservation; return ``(released, missing_locally)``."""
    row = conn.execute(
        "SELECT state, expires_at FROM reservations WHERE reservation_id = ?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        return False, True
    state = row["state"]
    if state in ("COMMITTED", "ROLLED_BACK", "EXPIRED"):
        return False, False
    if float(row["expires_at"]) <= now_ts:
        cur = conn.execute(
            """
            UPDATE reservations
            SET state = 'EXPIRED',
                expired_at = ?
            WHERE reservation_id = ? AND state = 'RESERVED'
            """,
            (now_ts, reservation_id),
        )
        return cur.rowcount == 1, False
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
    return cur.rowcount == 1, False


def snapshot_in_txn(
    conn: sqlite3.Connection,
    *,
    scope_key: str,
    now_ts: float,
    cap_override: Decimal | None,
    default_cap_usd: Decimal | None,
    window_seconds: Decimal | None,
    should_reconcile_legacy: bool,
) -> BudgetSnapshot:
    """Compute a consistent budget snapshot inside a write transaction."""
    if should_reconcile_legacy:
        reconcile_legacy_default_caps_detailed_in_conn(conn)
    reap_expired_in_txn(conn, scope_key, now_ts)
    eff_cap, eff_win = resolve_scope_config(
        conn,
        scope_key,
        default_cap_usd=default_cap_usd,
        window_seconds=window_seconds,
        cap_override=cap_override,
    )
    if eff_cap is None and not should_reconcile_legacy:
        raise InsufficientBudgetError(
            f"No budget cap configured for scope_key={scope_key!r}"
        )
    window_id = _helpers._window_id_for(now_ts, eff_win)
    spent = get_window_spend(conn, scope_key, window_id)
    active = sum_active_reserved(conn, scope_key, window_id)
    if eff_cap is None:
        return BudgetSnapshot(
            scope_key=scope_key,
            window_id=window_id,
            cap_usd=float("inf"),
            spent_usd=float(spent),
            active_reserved_usd=float(active),
            available_usd=float("inf"),
        )
    available = max(0.0, float(eff_cap - spent - active))
    return BudgetSnapshot(
        scope_key=scope_key,
        window_id=window_id,
        cap_usd=float(eff_cap),
        spent_usd=float(spent),
        active_reserved_usd=float(active),
        available_usd=available,
    )
