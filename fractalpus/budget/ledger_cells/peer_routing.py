"""Cross-worktree peer ledger discovery and settlement routing cell."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger_cells.models import (
    CommitReceipt,
    ReservationStateError,
)
from fractalpus.strangler_cells import budget_ledger_helpers as _helpers


def lookup_peer_db_for_reservation(
    db_path: Path,
    explicit_peer_db_paths: Sequence[Path],
    busy_timeout_ms: int,
    reservation_id: str,
) -> tuple[Path | None, str | None, list[tuple[Path, str]]]:
    """Locate a peer DB holding ``reservation_id``, distinguishing errors from absence."""
    errors: list[tuple[Path, str]] = []
    for peer_path in _helpers._discover_peer_ledger_db_paths(db_path, explicit_peer_db_paths):
        try:
            with closing(
                sqlite3.connect(
                    str(peer_path),
                    timeout=min(2.0, busy_timeout_ms / 1000.0),
                    isolation_level=None,
                    check_same_thread=False,
                )
            ) as conn:
                try:
                    conn.execute(f"PRAGMA busy_timeout={min(2000, busy_timeout_ms)};")
                except sqlite3.OperationalError:
                    pass
                row = conn.execute(
                    "SELECT state FROM reservations WHERE reservation_id = ? LIMIT 1",
                    (reservation_id,),
                ).fetchone()
                if row is not None:
                    return peer_path, str(row[0] or "").strip().upper(), errors
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                continue
            errors.append((peer_path, str(exc)))
        except (sqlite3.Error, PermissionError) as exc:
            errors.append((peer_path, str(exc)))
    return None, None, errors


def find_peer_db_for_reservation(
    db_path: Path,
    explicit_peer_db_paths: Sequence[Path],
    busy_timeout_ms: int,
    reservation_id: str,
) -> Path | None:
    """Locate an existing canonical primary or sibling worktree DB holding ``reservation_id``."""
    peer_path, _, _ = lookup_peer_db_for_reservation(
        db_path, explicit_peer_db_paths, busy_timeout_ms, reservation_id
    )
    return peer_path


def query_local_present_ids(
    run_read: Callable[[Callable[[sqlite3.Connection], set[str]]], set[str]],
    res_ids: Sequence[str],
) -> set[str]:
    """Return the subset of ``res_ids`` present in the local ledger DB."""
    placeholders = ",".join("?" for _ in res_ids)
    return run_read(
        lambda conn: {
            r["reservation_id"]
            for r in conn.execute(
                f"SELECT reservation_id FROM reservations WHERE reservation_id IN ({placeholders})",
                tuple(res_ids),
            ).fetchall()
        }
    )


def maybe_commit_scopes_on_peer(
    *,
    db_path: Path,
    res_ids: Sequence[str],
    actual_usd: float,
    now: float | None,
    allow_missing: bool,
    eff_reconcile_scope: str | None,
    run_read: Callable[[Callable[[sqlite3.Connection], set[str]]], set[str]],
    lookup_peer: Callable[[str], tuple[Path | None, str | None, list[tuple[Path, str]]]],
    open_peer_ledger: Callable[[Path], Any],
) -> list[CommitReceipt] | None:
    """Route a missing-locally ``commit_scopes`` batch to its single owning peer ledger."""
    local_present = query_local_present_ids(run_read, res_ids)
    missing_ids = [rid for rid in res_ids if rid not in local_present]
    if not missing_ids:
        return None
    peer_by_res: dict[str, Path] = {}
    peer_states: dict[str, str | None] = {}
    lookup_errors: list[tuple[Path, str]] = []
    for rid in missing_ids:
        peer, p_state, errs = lookup_peer(rid)
        if peer is not None:
            peer_by_res[rid] = peer
            peer_states[rid] = p_state
        elif errs:
            lookup_errors.extend(errs)
    if lookup_errors and len(peer_by_res) < len(missing_ids):
        bad_path, bad_err = lookup_errors[0]
        raise sqlite3.OperationalError(
            f"Cannot confirm absence of cross-worktree reservations; "
            f"peer ledger unreadable: {bad_path}: {bad_err}"
        )
    if not peer_by_res:
        return None
    distinct_peers = set(peer_by_res.values())
    has_mixed_owner = (
        bool(local_present)
        or len(distinct_peers) > 1
        or len(peer_by_res) < len(missing_ids)
    )
    if has_mixed_owner:
        raise ReservationStateError(
            "Mixed-owner cross-worktree commit_scopes batch cannot be committed "
            "atomically; settle reservations per owning ledger"
        )
    target_peer = next(iter(distinct_peers))
    for rid in res_ids:
        if peer_states.get(rid) == "EXPIRED":
            raise ReservationStateError(
                f"Cannot commit reservation {rid!r} in state 'EXPIRED'"
            )
    with open_peer_ledger(target_peer) as peer_ledger:
        return peer_ledger.commit_scopes(
            res_ids,
            actual_usd,
            now=now,
            allow_expired=False,
            allow_missing=allow_missing,
            reconcile_missing_scope=eff_reconcile_scope,
            _search_peers=False,
        )


def maybe_rollback_scopes_on_peer(
    *,
    res_ids: Sequence[str],
    reason: str,
    run_read: Callable[[Callable[[sqlite3.Connection], set[str]]], set[str]],
    lookup_peer: Callable[[str], tuple[Path | None, str | None, list[tuple[Path, str]]]],
    open_peer_ledger: Callable[[Path], Any],
) -> int | None:
    """Route a missing-locally ``rollback_scopes`` batch to its single owning peer ledger."""
    local_present = query_local_present_ids(run_read, res_ids)
    missing_ids = [rid for rid in res_ids if rid not in local_present]
    if not missing_ids:
        return None
    peer_by_res: dict[str, Path] = {}
    lookup_errors: list[tuple[Path, str]] = []
    for rid in missing_ids:
        peer, _, errs = lookup_peer(rid)
        if peer is not None:
            peer_by_res[rid] = peer
        elif errs:
            lookup_errors.extend(errs)
    if peer_by_res:
        distinct_peers = set(peer_by_res.values())
        if (
            local_present
            or len(distinct_peers) > 1
            or len(peer_by_res) < len(missing_ids)
        ):
            raise ReservationStateError(
                "Mixed-owner cross-worktree rollback_scopes batch cannot be rolled back "
                "atomically; roll back reservations per owning ledger"
            )
        target_peer = next(iter(distinct_peers))
        with open_peer_ledger(target_peer) as peer_ledger:
            return peer_ledger.rollback_scopes(
                res_ids,
                reason=reason,
                allow_missing=True,
                _search_peers=False,
            )
    if lookup_errors:
        bad_path, bad_err = lookup_errors[0]
        raise sqlite3.OperationalError(
            f"Cannot confirm absence of cross-worktree reservations for rollback; "
            f"peer ledger unreadable: {bad_path}: {bad_err}"
        )
    return None


def maybe_commit_on_peer(
    *,
    reservation_id: str,
    actual_usd: float,
    now: float | None,
    allow_missing: bool,
    eff_reconcile_scope: str | None,
    run_read: Callable[[Callable[[sqlite3.Connection], Any]], Any],
    lookup_peer: Callable[[str], tuple[Path | None, str | None, list[tuple[Path, str]]]],
    open_peer_ledger: Callable[[Path], Any],
) -> CommitReceipt | None:
    """Route a missing-locally ``commit`` call to its owning peer ledger if present."""
    local_row = run_read(
        lambda conn: conn.execute(
            "SELECT 1 FROM reservations WHERE reservation_id = ? LIMIT 1",
            (reservation_id,),
        ).fetchone()
    )
    if local_row is not None:
        return None
    peer_path, peer_state, lookup_errors = lookup_peer(reservation_id)
    if peer_path is not None:
        if peer_state == "EXPIRED":
            raise ReservationStateError(
                f"Cannot commit reservation {reservation_id!r} in state 'EXPIRED'"
            )
        with open_peer_ledger(peer_path) as peer_ledger:
            return peer_ledger.commit(
                reservation_id,
                actual_usd,
                now=now,
                allow_expired=False,
                allow_missing=allow_missing,
                reconcile_missing_scope=eff_reconcile_scope,
                _search_peers=False,
            )
    if lookup_errors:
        bad_path, bad_err = lookup_errors[0]
        raise sqlite3.OperationalError(
            f"Cannot confirm absence of reservation {reservation_id!r}; "
            f"peer ledger unreadable: {bad_path}: {bad_err}"
        )
    return None
