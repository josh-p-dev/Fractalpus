"""Behavioral tests for #4131 (#4080-3):
1. Automatic legacy numeric scope_caps reconciliation & purge under uncapped config
   (and preservation of deliberate low numeric caps under capped config).
2. Safe stale TTL and dead-PID orphaned SQLite reservation auto-reconciliation
   on boot/init and during settle/reserve, without touching live reservations.
3. Windows-grade multi-threaded SQLite concurrency and zero WinError 32 /
   "database is locked" handle-leak proof with immediate DB + WAL/SHM unlink.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from fractalpus.budget import (
    BudgetLedger,
    BudgetReconciliationReceipt,
    InsufficientBudgetError,
    reconcile_budget_ledger,
    settle_reservation,
)
from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD,
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS,
    DEFAULT_DAILY_JEV_CAP_USD,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DAILY_JEV_WINDOW_SECONDS,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
    DEFAULT_DOGFOOD_RUN_CAP_USD,
    DEFAULT_DOGFOOD_RUN_SCOPE,
    UNCAPPED_HIGH_WATERMARK_USD,
)


def _seed_legacy_scope_caps(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scope_caps (
                scope_key TEXT PRIMARY KEY,
                cap_usd TEXT NOT NULL,
                window_seconds TEXT
            )
            """
        )
        rows = [
            (
                DEFAULT_DOGFOOD_RUN_SCOPE,
                str(DEFAULT_DOGFOOD_RUN_CAP_USD),
                "global",
            ),
            (
                DEFAULT_DAILY_JEV_SCOPE,
                str(DEFAULT_DAILY_JEV_CAP_USD),
                str(int(DEFAULT_DAILY_JEV_WINDOW_SECONDS)),
            ),
            (
                DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
                str(DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD),
                "global",
            ),
            (
                DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                str(DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD),
                str(int(DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS)),
            ),
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO scope_caps (scope_key, cap_usd, window_seconds) "
            "VALUES (?, ?, ?)",
            rows,
        )
        conn.commit()


def _obtain_guaranteed_dead_pid() -> int:
    """Spawn a real short-lived subprocess and return its PID after exit."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc.wait(timeout=15)
    assert proc.pid > 0
    return int(proc.pid)


def _read_reservation_state(db_path: Path, reservation_id: str) -> tuple[str, str | None]:
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT state, rollback_reason FROM reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        assert row is not None, f"Missing reservation {reservation_id!r}"
        return str(row["state"]), (
            None if row["rollback_reason"] is None else str(row["rollback_reason"])
        )


class TestLegacyScopeCapsAutoReconcile:
    """Automatic legacy numeric scope_caps reconciliation & purge."""

    @pytest.mark.parametrize(
        "config_payload",
        [
            {"daily_budget_usd": None},
            {"daily_budget_usd": "unlimited"},
            {"daily_budget_usd": "none"},
            {"daily_budget_usd": "uncapped"},
            {"daily_budget_usd": UNCAPPED_HIGH_WATERMARK_USD},
            {"embedded_llm": {"daily_budget_usd": None}},
            {"jev": {"daily_budget_usd": "unlimited"}},
        ],
    )
    def test_uncapped_config_purges_legacy_caps_on_boot_and_allows_uncapped_reserve(
        self,
        tmp_path: Path,
        config_payload: dict[str, object],
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(config_payload),
            encoding="utf-8",
        )
        db_path = ops_dir / "budget_ledger.db"
        _seed_legacy_scope_caps(db_path)

        with BudgetLedger(db_path) as ledger:
            receipt = ledger.last_reconciliation_receipt
            assert isinstance(receipt, BudgetReconciliationReceipt)
            assert receipt.uncapped_config is True
            assert receipt.purged_legacy_caps == 4
            assert set(receipt.purged_scope_keys) == {
                DEFAULT_DOGFOOD_RUN_SCOPE,
                DEFAULT_DAILY_JEV_SCOPE,
                DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
                DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
            }
            assert ledger.list_scope_caps() == {}

            # Reserve well above legacy $0.50/$1.00/$2.00 caps without error
            handle = ledger.reserve("agent-uncapped", DEFAULT_DAILY_JEV_SCOPE, 50.0)
            commit_receipt = settle_reservation(ledger, handle.reservation_id, 25.0)
            assert commit_receipt.actual_usd == pytest.approx(25.0)

    def test_pre_reserve_reconciles_reinjected_legacy_caps(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"daily_budget_usd": None}),
            encoding="utf-8",
        )
        db_path = ops_dir / "budget_ledger.db"

        with BudgetLedger(db_path) as ledger:
            assert ledger.list_scope_caps() == {}
            # Simulate an older external process re-seeding legacy scope_caps mid-run
            _seed_legacy_scope_caps(db_path)
            assert len(ledger.list_scope_caps()) == 4

            # Pre-reserve reconciliation purges stale legacy caps before cap check
            handle = ledger.reserve("agent-pre-reserve", DEFAULT_DAILY_EMBEDDED_LLM_SCOPE, 25.0)
            assert handle.estimated_usd == pytest.approx(25.0)
            assert ledger.list_scope_caps() == {}

            manual_receipt = reconcile_budget_ledger(ledger)
            assert isinstance(manual_receipt, BudgetReconciliationReceipt)
            assert manual_receipt.purged_legacy_caps == 0

    def test_explicit_low_numeric_cap_in_config_is_respected_and_not_wiped(
        self,
        tmp_path: Path,
    ) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"daily_budget_usd": 5.0}),
            encoding="utf-8",
        )
        db_path = ops_dir / "budget_ledger.db"
        _seed_legacy_scope_caps(db_path)

        with BudgetLedger(db_path) as ledger:
            receipt = ledger.last_reconciliation_receipt
            assert receipt is not None
            assert receipt.uncapped_config is False
            assert receipt.purged_legacy_caps == 0
            caps = ledger.list_scope_caps()
            assert caps[DEFAULT_DAILY_JEV_SCOPE] == (
                DEFAULT_DAILY_JEV_CAP_USD,
                DEFAULT_DAILY_JEV_WINDOW_SECONDS,
            )
            assert caps[DEFAULT_DOGFOOD_RUN_SCOPE] == (DEFAULT_DOGFOOD_RUN_CAP_USD, None)

            # Enforced cap rejects reservation above $2.00
            with pytest.raises(InsufficientBudgetError):
                ledger.reserve("agent-capped", DEFAULT_DAILY_JEV_SCOPE, 2.50)

            # Explicit reconcile() also respects capped config
            explicit_receipt = reconcile_budget_ledger(ledger)
            assert explicit_receipt.uncapped_config is False
            assert explicit_receipt.purged_legacy_caps == 0
            assert DEFAULT_DAILY_JEV_SCOPE in ledger.list_scope_caps()


class TestStaleAndOrphanedReservationAutoReconcile:
    """Boot-time and settle-time stale TTL & dead-PID reservation reconciliation."""

    def test_boot_auto_reconciles_expired_ttl_and_dead_pid_while_preserving_live(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / ".ops" / "budget_ledger.db"
        dead_pid = _obtain_guaranteed_dead_pid()
        live_pid = os.getpid()
        now_ts = time.time()

        # Seed initial schema and insert 3 open reservations:
        # 1) expired TTL (live PID), 2) dead PID (future TTL), 3) live PID (future TTL)
        with BudgetLedger(db_path, default_cap_usd=10.0) as setup_ledger:
            h_live = setup_ledger.reserve(
                "live-agent",
                "org_bus",
                estimated_usd=1.50,
                lease_ttl_s=3600.0,
                now=now_ts,
                owner_pid=live_pid,
            )

        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute(
                """
                INSERT INTO reservations (
                    reservation_id, agent_id, scope_key, window_id,
                    estimated_usd, state, lease_ttl_s, created_at, expires_at, owner_pid
                ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?)
                """,
                (
                    "res-expired-ttl",
                    "stale-agent",
                    "org_bus",
                    "global",
                    "3.0",
                    10.0,
                    now_ts - 120.0,
                    now_ts - 60.0,
                    live_pid,
                ),
            )
            conn.execute(
                """
                INSERT INTO reservations (
                    reservation_id, agent_id, scope_key, window_id,
                    estimated_usd, state, lease_ttl_s, created_at, expires_at, owner_pid
                ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?)
                """,
                (
                    "res-dead-pid",
                    "crashed-agent",
                    "org_bus",
                    "global",
                    "4.25",
                    3600.0,
                    now_ts - 5.0,
                    now_ts + 3600.0,
                    dead_pid,
                ),
            )
            conn.commit()

        # Re-open ledger: boot auto-reconcile should clear expired + dead-PID rows
        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            receipt = ledger.last_reconciliation_receipt
            assert receipt is not None
            assert receipt.reconciled_expired_reservations == 1
            assert receipt.reconciled_orphaned_reservations == 1
            assert receipt.total_reconciled_reservations == 2
            assert receipt.released_reserved_usd == pytest.approx(7.25)

            assert _read_reservation_state(db_path, "res-expired-ttl") == (
                "EXPIRED",
                "stale_ttl_reconciled",
            )
            assert _read_reservation_state(db_path, "res-dead-pid") == (
                "EXPIRED",
                "orphaned_dead_pid",
            )
            assert _read_reservation_state(db_path, h_live.reservation_id) == (
                "RESERVED",
                None,
            )

            snap = ledger.snapshot("org_bus")
            assert snap.active_reserved_usd == pytest.approx(1.50)
            assert snap.available_usd == pytest.approx(8.50)

    def test_settle_auto_reconciles_stale_and_orphaned_reservations(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / ".ops" / "budget_ledger.db"
        dead_pid = _obtain_guaranteed_dead_pid()
        live_pid = os.getpid()
        now_ts = time.time()

        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            h_settle = ledger.reserve(
                "worker-settle",
                "org_bus",
                estimated_usd=1.00,
                lease_ttl_s=3600.0,
                now=now_ts,
                owner_pid=live_pid,
            )
            h_live = ledger.reserve(
                "worker-live",
                "org_bus",
                estimated_usd=2.00,
                lease_ttl_s=3600.0,
                now=now_ts,
                owner_pid=live_pid,
            )

            # Inject an expired-TTL reservation and a dead-PID reservation mid-session
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    """
                    INSERT INTO reservations (
                        reservation_id, agent_id, scope_key, window_id,
                        estimated_usd, state, lease_ttl_s, created_at, expires_at, owner_pid
                    ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?)
                    """,
                    (
                        "mid-expired",
                        "late-agent",
                        "org_bus",
                        "global",
                        "2.5",
                        5.0,
                        now_ts - 60.0,
                        now_ts - 10.0,
                        live_pid,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO reservations (
                        reservation_id, agent_id, scope_key, window_id,
                        estimated_usd, state, lease_ttl_s, created_at, expires_at, owner_pid
                    ) VALUES (?, ?, ?, ?, ?, 'RESERVED', ?, ?, ?, ?)
                    """,
                    (
                        "mid-dead-pid",
                        "dead-worker",
                        "org_bus",
                        "global",
                        "3.5",
                        3600.0,
                        now_ts - 1.0,
                        now_ts + 3600.0,
                        dead_pid,
                    ),
                )
                conn.commit()

            # Settling h_settle must auto-reconcile both stale/orphaned rows without touching h_live
            commit_receipt = settle_reservation(ledger, h_settle.reservation_id, 0.40)
            assert commit_receipt.actual_usd == pytest.approx(0.40)

            assert _read_reservation_state(db_path, "mid-expired") == (
                "EXPIRED",
                "stale_ttl_reconciled",
            )
            assert _read_reservation_state(db_path, "mid-dead-pid") == (
                "EXPIRED",
                "orphaned_dead_pid",
            )
            assert _read_reservation_state(db_path, h_live.reservation_id) == (
                "RESERVED",
                None,
            )

            snap = ledger.snapshot("org_bus")
            assert snap.spent_usd == pytest.approx(0.40)
            assert snap.active_reserved_usd == pytest.approx(2.00)
            assert snap.available_usd == pytest.approx(7.60)

    def test_legacy_db_without_owner_pid_column_migrates_cleanly(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / ".ops" / "budget_ledger.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        now_ts = time.time()

        # Create pre-migration reservations table (no owner_pid column)
        with closing(sqlite3.connect(str(db_path))) as conn:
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
                    state TEXT NOT NULL CHECK(state IN ('RESERVED','COMMITTED','ROLLED_BACK','EXPIRED')),
                    lease_ttl_s REAL NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    committed_at REAL,
                    rolled_back_at REAL,
                    expired_at REAL,
                    rollback_reason TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO reservations (
                    reservation_id, agent_id, scope_key, window_id,
                    estimated_usd, state, lease_ttl_s, created_at, expires_at
                ) VALUES ('pre-mig-expired', 'old-agent', 'org_bus', 'global', '1.25',
                          'RESERVED', 10.0, ?, ?)
                """,
                (now_ts - 100.0, now_ts - 50.0),
            )
            conn.commit()

        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            receipt = ledger.last_reconciliation_receipt
            assert receipt is not None
            assert receipt.reconciled_expired_reservations == 1
            assert receipt.released_reserved_usd == pytest.approx(1.25)
            h = ledger.reserve("new-agent", "org_bus", 0.50)
            assert h.estimated_usd == pytest.approx(0.50)


class TestWindowsConcurrencyAndZeroWinError32:
    """Concurrent multi-threaded stress and deterministic handle closing (zero WinError 32)."""

    def test_concurrent_reserve_settle_reconcile_and_immediate_unlink_zero_winerror32(
        self,
        tmp_path: Path,
    ) -> None:
        db_path = tmp_path / ".ops" / "budget_ledger.db"
        ledger = BudgetLedger(db_path, default_cap_usd=1000.0)

        num_threads = 16
        iters_per_thread = 10
        unit_cost = Decimal("0.05")
        errors: list[BaseException] = []

        def _worker(tid: int) -> None:
            try:
                for step in range(iters_per_thread):
                    handle = ledger.reserve(
                        f"thread-{tid}",
                        "stress_scope",
                        estimated_usd=0.10,
                        lease_ttl_s=60.0,
                    )
                    if step % 3 == 0:
                        reconcile_budget_ledger(ledger, scope_key="stress_scope")
                    settle_reservation(ledger, handle.reservation_id, float(unit_cost))
            except BaseException as exc:  # pragma: no cover - asserted empty below
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(_worker, tid) for tid in range(num_threads)]
            for fut in futures:
                fut.result()

        assert errors == [], f"Unexpected concurrency/locking errors: {errors!r}"

        expected_spent = unit_cost * num_threads * iters_per_thread
        snap = ledger.snapshot("stress_scope")
        assert Decimal(str(snap.spent_usd)) == expected_spent
        assert snap.active_reserved_usd == 0.0

        # Deterministic closing means ZERO open OS handles remain even BEFORE ledger.close().
        # Immediately unlink DB + WAL/SHM sidecars on disk and assert zero PermissionError (WinError 32).
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{db_path}{suffix}")
            if target.exists():
                target.unlink()
            assert not target.exists(), f"Failed to unlink {target}"

        ledger.close()
