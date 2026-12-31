"""Behavioral tests for #6028: conversation_id budget lease liveness & canonical DB."""

from __future__ import annotations

import pathlib
import sqlite3
from typing import Any

import pytest

from fractalpus.budget.ledger import (
    BudgetLedger,
    ReservationStateError,
    resolve_canonical_budget_db_path,
)
from fractalpus.bus.retire_cells.common import _finalize_budget_reservation_on_retire

_DEAD_PID = 99999999


def _read_reservation_row(db_path: pathlib.Path, reservation_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        assert row is not None, f"reservation {reservation_id} not found"
        return row
    finally:
        conn.close()


def test_conversation_bound_lease_not_reaped_on_dead_pid(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "ledger.db"
    now_ts = 1_700_000_000.0
    with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
        handle = ledger.reserve(
            "agent-async",
            "daily_jev",
            1.25,
            lease_ttl_s=3600.0,
            now=now_ts,
            conversation_id="conv-abc-123",
        )
        assert handle.conversation_id == "conv-abc-123"
        row = _read_reservation_row(db_path, handle.reservation_id)
        assert row["conversation_id"] == "conv-abc-123"
        assert row["owner_pid"] is None

        # Even if a dead owner_pid is explicitly attached, conversation_id governs liveness.
        handle_with_pid = ledger.reserve(
            "agent-async-2",
            "daily_jev",
            0.75,
            lease_ttl_s=3600.0,
            now=now_ts,
            owner_pid=_DEAD_PID,
            conversation_id="conv-xyz-456",
        )
        receipt = ledger.reconcile(now=now_ts + 10.0)
        assert receipt.reconciled_orphaned_reservations == 0
        assert receipt.reconciled_expired_reservations == 0

        assert _read_reservation_row(db_path, handle.reservation_id)["state"] == "RESERVED"
        assert (
            _read_reservation_row(db_path, handle_with_pid.reservation_id)["state"]
            == "RESERVED"
        )


def test_conversation_bound_lease_reaped_after_ttl_expiry(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "ledger.db"
    now_ts = 1_700_000_000.0
    with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
        handle = ledger.reserve(
            "agent-async",
            "daily_jev",
            2.0,
            lease_ttl_s=60.0,
            now=now_ts,
            conversation_id="conv-ttl-test",
        )
        receipt = ledger.reconcile(now=now_ts + 120.0)
        assert receipt.reconciled_expired_reservations == 1
        assert receipt.reconciled_orphaned_reservations == 0

        row = _read_reservation_row(db_path, handle.reservation_id)
        assert row["state"] == "EXPIRED"
        assert row["rollback_reason"] == "stale_ttl_reconciled"


def test_process_scoped_lease_still_reaped_on_dead_pid(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "ledger.db"
    now_ts = 1_700_000_000.0
    with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
        handle = ledger.reserve(
            "agent-sync",
            "daily_jev",
            1.5,
            lease_ttl_s=3600.0,
            now=now_ts,
            owner_pid=_DEAD_PID,
        )
        receipt = ledger.reconcile(now=now_ts + 5.0)
        assert receipt.reconciled_orphaned_reservations == 1

        row = _read_reservation_row(db_path, handle.reservation_id)
        assert row["state"] == "EXPIRED"
        assert row["rollback_reason"] == "orphaned_dead_pid"


def test_legacy_schema_migrates_conversation_id_column(tmp_path: pathlib.Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE reservations (
            reservation_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            scope_key TEXT NOT NULL,
            window_id TEXT NOT NULL,
            estimated_usd TEXT NOT NULL,
            actual_usd TEXT,
            overage_usd TEXT,
            refund_usd TEXT,
            state TEXT NOT NULL,
            lease_ttl_s REAL NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            committed_at REAL,
            rolled_back_at REAL,
            expired_at REAL,
            rollback_reason TEXT,
            owner_pid INTEGER
        )
        """
    )
    conn.commit()
    conn.close()

    with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
        handle = ledger.reserve(
            "agent-migrated",
            "daily_jev",
            0.5,
            conversation_id="conv-migrated",
        )
        row = _read_reservation_row(db_path, handle.reservation_id)
        assert row["conversation_id"] == "conv-migrated"


def test_worktree_shares_canonical_primary_ops_budget_db(tmp_path: pathlib.Path) -> None:
    primary_repo = tmp_path / "primary"
    primary_git = primary_repo / ".git"
    wt_meta = primary_git / "worktrees" / "wt-b3"
    wt_meta.mkdir(parents=True)
    (wt_meta / "commondir").write_text("../..\n", encoding="utf-8")

    wt_repo = tmp_path / "wt-b3"
    wt_repo.mkdir()
    (wt_repo / ".git").write_text(f"gitdir: {wt_meta}\n", encoding="utf-8")

    wt_db = wt_repo / ".ops" / "budget_ledger.db"
    expected_canonical = primary_repo / ".ops" / "budget_ledger.db"
    assert resolve_canonical_budget_db_path(wt_db) == expected_canonical

    with BudgetLedger(wt_db, default_cap_usd=10.0) as wt_ledger:
        handle = wt_ledger.reserve(
            "agent-wt",
            "daily_jev",
            1.0,
            conversation_id="conv-shared",
        )
    assert expected_canonical.is_file()
    assert not wt_db.exists()

    with BudgetLedger(expected_canonical, default_cap_usd=10.0) as primary_ledger:
        assert primary_ledger.active_reserved("daily_jev") == pytest.approx(1.0)
        row = _read_reservation_row(expected_canonical, handle.reservation_id)
        assert row["conversation_id"] == "conv-shared"


def test_canonical_db_respects_primary_ops_env(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary_ops = tmp_path / "shared_primary" / ".ops"
    primary_ops.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_PRIMARY_OPS_DIR", str(primary_ops))

    local_db = tmp_path / "some_wt" / ".ops" / "budget_ledger.db"
    assert resolve_canonical_budget_db_path(local_db) == primary_ops / "budget_ledger.db"


@pytest.mark.parametrize("passed_flag", [True, False])
def test_retire_finalize_treats_expired_state_as_clean_noop(
    tmp_path: pathlib.Path,
    passed_flag: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "retire.db"
    now_ts = 1_700_000_000.0
    degraded_calls: list[tuple[str, BaseException]] = []
    finalize_calls: list[str] = []

    def _fake_degraded(organ: str, exc: BaseException, *, ops_dir: Any = None) -> None:
        degraded_calls.append((organ, exc))

    monkeypatch.setattr(
        "fractalpus.bus.retire_cells.common._log_degraded_hook", _fake_degraded
    )

    class _FakeOb:
        def budget_finalize_launch(self, *args: Any, **kwargs: Any) -> None:
            finalize_calls.append(args[1])

    with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
        handle = ledger.reserve(
            "agent-retire",
            "daily_jev",
            1.0,
            lease_ttl_s=10.0,
            now=now_ts,
            conversation_id="conv-expiring",
        )
        ledger.reconcile(now=now_ts + 20.0)
        assert _read_reservation_row(db_path, handle.reservation_id)["state"] == "EXPIRED"

        ok = _finalize_budget_reservation_on_retire(
            _FakeOb(),
            ledger,
            handle.reservation_id,
            passed_flag=passed_flag,
            actual_usd=0.0 if not passed_flag else 0.5,
            rollback_flag=not passed_flag,
            target_ops=tmp_path / ".ops",
        )
        assert ok is True
        assert finalize_calls == []
        assert degraded_calls == []


def test_retire_finalize_suppresses_expired_exception_without_degradation(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    degraded_calls: list[tuple[str, BaseException]] = []

    def _fake_degraded(organ: str, exc: BaseException, *, ops_dir: Any = None) -> None:
        degraded_calls.append((organ, exc))

    monkeypatch.setattr(
        "fractalpus.bus.retire_cells.common._log_degraded_hook", _fake_degraded
    )

    class _RaisingOb:
        def budget_finalize_launch(self, *args: Any, **kwargs: Any) -> None:
            raise ReservationStateError("Cannot commit reservation 'r1' in state 'EXPIRED'")

    ok = _finalize_budget_reservation_on_retire(
        _RaisingOb(),
        object(),
        "r1",
        passed_flag=False,
        actual_usd=None,
        rollback_flag=True,
        target_ops=tmp_path / ".ops",
    )
    assert ok is True
    assert degraded_calls == []
