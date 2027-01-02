"""Behavioral and structural regression tests for SING-33B (#9886).

Verifies the Strangler-Fig decomposition of ``fractalpus/budget/ledger.py``
into cohesive subcells under ``fractalpus/budget/ledger_cells/``.
"""

from __future__ import annotations

import ast
import asyncio
import os
import sqlite3
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from fractalpus.budget import ledger
from fractalpus.budget.ledger_cells import (
    lease_context,
    models,
    peer_routing,
    schema_and_caps,
    transactions,
)

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LEDGER_PATH = _REPO_ROOT / "fractalpus" / "budget" / "ledger.py"
_CELLS_DIR = _REPO_ROOT / "fractalpus" / "budget" / "ledger_cells"

_EXPECTED_PUBLIC_SYMBOLS = (
    "BudgetLedger",
    "BudgetLedgerError",
    "BudgetReconciliationReceipt",
    "BudgetSnapshot",
    "CommitReceipt",
    "InsufficientBudgetError",
    "LeaseContext",
    "ReservationHandle",
    "ReservationNotFoundError",
    "ReservationStateError",
    "SettlementBucketRollup",
    "SettlementRollupReport",
    "BreakerDecision",
    "ShiftSpendEvent",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_PRICING_BASIS",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "DEFAULT_DOGFOOD_RUN_SCOPE",
    "DEFAULT_DAILY_JEV_SCOPE",
    "DEFAULT_DOGFOOD_RUN_CAP_USD",
    "DEFAULT_DAILY_JEV_CAP_USD",
    "DEFAULT_DAILY_JEV_WINDOW_SECONDS",
    "DEFAULT_JEV_SCOPE_CAPS",
    "OPENROUTER_ENDPOINT",
    "OPENROUTER_DEEPSEEK_V41_1214_MODEL",
    "OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL",
    "OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL",
    "OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL",
    "OPENROUTER_DEEPSEEK_V41_1214_ALIAS",
    "OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW",
    "OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M",
    "OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M",
    "OPENROUTER_DEEPSEEK_V41_1214_BATCH_INPUT_USD_PER_1M",
    "OPENROUTER_DEEPSEEK_V41_1214_BATCH_OUTPUT_USD_PER_1M",
    "DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE",
    "DEFAULT_DAILY_EMBEDDED_LLM_SCOPE",
    "DEFAULT_DOGFOOD_EMBEDDED_LLM_CAP_USD",
    "DEFAULT_DAILY_EMBEDDED_LLM_CAP_USD",
    "DEFAULT_DAILY_EMBEDDED_LLM_WINDOW_SECONDS",
    "DEFAULT_EMBEDDED_LLM_SCOPE_CAPS",
    "LEGACY_DEFAULT_SCOPE_CAPS",
    "UNCAPPED_HIGH_WATERMARK_USD",
    "estimate_openrouter_cost_usd",
    "estimate_hosted_jev_cost_usd",
    "resolve_canonical_budget_db_path",
    "reconcile_budget_ledger",
    "settle_reservation",
    "settle_expired",
    "aggregate_token_cost_and_burn_rate",
    "rollup_settlement_events",
    "rollup_settlement_sqlite",
    "settlement_rollup_to_dict",
    "format_settlement_rollup_markdown",
    "evaluate_runaway_loop_breaker",
)


def test_ledger_facade_loc_ceiling() -> None:
    loc = len(_LEDGER_PATH.read_text(encoding="utf-8").splitlines())
    assert loc <= 950, f"ledger.py must be <= 950 LOC after decomposition, got {loc}"


def test_public_reexport_parity_and_identity() -> None:
    for symbol in _EXPECTED_PUBLIC_SYMBOLS:
        assert hasattr(ledger, symbol), f"Missing public symbol {symbol!r} on ledger facade"

    # Verify exact object identity with extracted model/lease cells.
    assert ledger.BudgetLedgerError is models.BudgetLedgerError
    assert ledger.InsufficientBudgetError is models.InsufficientBudgetError
    assert ledger.ReservationNotFoundError is models.ReservationNotFoundError
    assert ledger.ReservationStateError is models.ReservationStateError
    assert ledger.ReservationHandle is models.ReservationHandle
    assert ledger.CommitReceipt is models.CommitReceipt
    assert ledger.BudgetSnapshot is models.BudgetSnapshot
    assert ledger.BudgetReconciliationReceipt is models.BudgetReconciliationReceipt
    assert ledger.LeaseContext is lease_context.LeaseContext


def test_zero_circular_imports_ast_and_fresh_subprocesses() -> None:
    cell_files = sorted(p for p in _CELLS_DIR.glob("*.py") if p.name != "__init__.py")
    assert len(cell_files) >= 5

    for cell_path in cell_files:
        tree = ast.parse(cell_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "fractalpus.budget.ledger", (
                        f"{cell_path.name} imports fractalpus.budget.ledger"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "fractalpus.budget.ledger", (
                    f"{cell_path.name} imports from fractalpus.budget.ledger"
                )

    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO_ROOT)
    modules_to_import = [
        f"fractalpus.budget.ledger_cells.{p.stem}" for p in cell_files
    ] + ["fractalpus.budget.ledger_cells", "fractalpus.budget.ledger"]

    for mod_name in modules_to_import:
        proc = subprocess.run(
            [sys.executable, "-c", f"import {mod_name}"],
            cwd=str(_REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Fresh import of {mod_name} failed ({proc.returncode}):\n"
            f"STDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
        )


def test_schema_and_caps_cell_direct_behavior(tmp_path: Path) -> None:
    db_path = tmp_path / "direct_schema.db"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        for stmt in models._SCHEMA_SQL:
            conn.execute(stmt)
        schema_and_caps.ensure_reservations_schema_migrations(conn)

        inserted = schema_and_caps.seed_default_scope_caps_in_conn(
            conn, models.DEFAULT_JEV_SCOPE_CAPS
        )
        assert inserted == len(models.DEFAULT_JEV_SCOPE_CAPS)
        assert (
            schema_and_caps.seed_default_scope_caps_in_conn(
                conn, models.DEFAULT_JEV_SCOPE_CAPS
            )
            == 0
        )

        # Explicit custom cap must survive legacy purge.
        schema_and_caps.set_cap_in_conn(conn, "custom_scope", "25", "global")
        purged = schema_and_caps.reconcile_legacy_default_caps_detailed_in_conn(conn)
        assert set(models.DEFAULT_JEV_SCOPE_CAPS).issubset(purged)

        caps = schema_and_caps.list_scope_caps_in_conn(conn)
        assert caps == {"custom_scope": (25.0, None)}
    finally:
        conn.close()


def test_transactions_cell_reserve_commit_rollback_and_snapshot(tmp_path: Path) -> None:
    db_path = tmp_path / "direct_txns.db"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        for stmt in models._SCHEMA_SQL:
            conn.execute(stmt)
        schema_and_caps.set_cap_in_conn(conn, "unit_scope", "10", "global")

        h1 = transactions.reserve_in_txn(
            conn,
            agent_id="a1",
            scope_key="unit_scope",
            est=Decimal(3),
            ttl=60.0,
            now_ts=1000.0,
            cap_override=None,
            default_cap_usd=None,
            window_seconds=None,
            should_reconcile_legacy=False,
            eff_pid=os.getpid(),
            eff_conv_id=None,
        )
        receipt = transactions.commit_reservation_in_txn(
            conn,
            h1.reservation_id,
            Decimal("2.25"),
            1005.0,
            allow_expired=True,
            default_cap_usd=None,
            window_seconds=None,
        )
        assert receipt is not None
        assert receipt.actual_usd == pytest.approx(2.25)
        assert receipt.refund_usd == pytest.approx(0.75)

        h2 = transactions.reserve_in_txn(
            conn,
            agent_id="a2",
            scope_key="unit_scope",
            est=Decimal(4),
            ttl=60.0,
            now_ts=1010.0,
            cap_override=None,
            default_cap_usd=None,
            window_seconds=None,
            should_reconcile_legacy=False,
            eff_pid=os.getpid(),
            eff_conv_id=None,
        )
        rolled, missing = transactions.rollback_in_txn(
            conn, h2.reservation_id, "test_abort", 1011.0, allow_missing=False
        )
        assert rolled is True
        assert missing is False

        snap = transactions.snapshot_in_txn(
            conn,
            scope_key="unit_scope",
            now_ts=1012.0,
            cap_override=None,
            default_cap_usd=None,
            window_seconds=None,
            should_reconcile_legacy=False,
        )
        assert snap.spent_usd == pytest.approx(2.25)
        assert snap.active_reserved_usd == pytest.approx(0.0)
        assert snap.available_usd == pytest.approx(7.75)
    finally:
        conn.close()


def test_peer_routing_and_mixed_owner_guard(tmp_path: Path) -> None:
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    with (
        ledger.BudgetLedger(db_a, default_cap_usd=10.0, resolve_canonical_db=False) as la,
        ledger.BudgetLedger(
            db_b,
            default_cap_usd=10.0,
            peer_db_paths=[db_a],
            resolve_canonical_db=False,
        ) as lb,
    ):
        ha = la.reserve("agent-a", "scope_a", 2.0, lease_ttl_s=60.0)
        hb = lb.reserve("agent-b", "scope_b", 2.0, lease_ttl_s=60.0)

        found_path, found_state, errors = peer_routing.lookup_peer_db_for_reservation(
            db_b, (db_a,), 2000, ha.reservation_id
        )
        assert errors == []
        assert found_path == db_a
        assert found_state == "RESERVED"

        # Mixed-owner commit_scopes must fail closed.
        with pytest.raises(ledger.ReservationStateError, match="Mixed-owner"):
            lb.commit_scopes([ha.reservation_id, hb.reservation_id], 1.0)

        # Single-peer commit routes transparently to owning ledger.
        receipt = lb.commit(ha.reservation_id, 1.5)
        assert receipt.actual_usd == pytest.approx(1.5)
        assert la.current_spend("scope_a") == pytest.approx(1.5)


def test_sync_and_async_lease_context_cells(tmp_path: Path) -> None:
    db_path = tmp_path / "lease.db"
    with ledger.BudgetLedger(db_path, default_cap_usd=10.0, resolve_canonical_db=False) as bl:
        with bl.sync_lease("agent-sync", "s1", 2.0) as ctx:
            assert isinstance(ctx, lease_context.LeaseContext)
            receipt = ctx.commit(1.25)
            assert receipt.actual_usd == pytest.approx(1.25)

        with bl.sync_lease("agent-sync", "s1", 3.0):
            pass  # Uncommitted exit rolls back automatically.
        assert bl.active_reserved("s1") == pytest.approx(0.0)

        async def _run_async() -> None:
            async with bl.lease("agent-async", "s1", 2.0) as actx:
                actx.commit(0.75)

        asyncio.run(_run_async())
        assert bl.current_spend("s1") == pytest.approx(2.0)
