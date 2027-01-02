"""Focused behavioral & invariant tests for HYP-8C (#9620) budget ledger strangler extraction."""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3

import pytest

from fractalpus.budget import ledger
from fractalpus.strangler_cells import budget_ledger_helpers as helpers


class TestUncappedBudgetHelpers:
    def test_is_uncapped_budget_value_edge_cases(self) -> None:
        assert helpers._is_uncapped_budget_value(None) is True
        assert helpers._is_uncapped_budget_value("") is True
        assert helpers._is_uncapped_budget_value("unlimited") is True
        assert helpers._is_uncapped_budget_value("INF") is True
        assert helpers._is_uncapped_budget_value(100000.0) is True
        assert helpers._is_uncapped_budget_value("250000") is True
        assert helpers._is_uncapped_budget_value(10.0) is False
        assert helpers._is_uncapped_budget_value(False) is False
        assert helpers._is_uncapped_budget_value(float("inf")) is False
        assert helpers._is_uncapped_budget_value("not-a-number") is False

    def test_extract_config_budget_values_nested_sections(self) -> None:
        cfg = {
            "daily_budget_usd": "unlimited",
            "budget": {"cap_usd": 50.0},
            "embedded_llm": {"daily_budget_usd": 2.0},
            "jev": {"daily_budget_usd": None},
        }
        values = helpers._extract_config_budget_values(cfg)
        assert values == ["unlimited", 50.0, 2.0, None]

    def test_config_requests_uncapped_budget_reads_repo_config(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / ".ops"
        ops_dir.mkdir(parents=True)
        db_path = ops_dir / "budget_ledger.db"
        assert ledger._config_requests_uncapped_budget(db_path) is True

        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"daily_budget_usd": 5.0}),
            encoding="utf-8",
        )
        assert ledger._config_requests_uncapped_budget(db_path) is False

        (ops_dir / "fractalpus.local.json").write_text(
            json.dumps({"daily_budget_usd": "unlimited"}),
            encoding="utf-8",
        )
        assert ledger._config_requests_uncapped_budget(db_path) is True


class TestCostEstimationHelpers:
    def test_openrouter_cost_std_and_batch(self) -> None:
        assert ledger.estimate_openrouter_cost_usd(None, None) is None
        assert ledger.estimate_openrouter_cost_usd(1000, 1000, cache_hit=True) == 0.0

        std_cost = ledger.estimate_openrouter_cost_usd(1_000_000, 1_000_000)
        assert std_cost == pytest.approx(0.12)

        batch_cost = ledger.estimate_openrouter_cost_usd(
            1_000_000,
            1_000_000,
            model=ledger.OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
        )
        assert batch_cost == pytest.approx(0.15)

    def test_hosted_jev_cost(self) -> None:
        assert ledger.estimate_hosted_jev_cost_usd(None, None) is None
        assert ledger.estimate_hosted_jev_cost_usd(1000, cache_hit=True) == 0.0
        cost = ledger.estimate_hosted_jev_cost_usd(1_000_000, 500_000)
        assert cost == pytest.approx(0.042)


class TestValidationAndSqliteHelpers:
    def test_validators_and_decimal_helpers(self) -> None:
        assert ledger._validate_non_empty_str("x", " ok ") == " ok "
        with pytest.raises(ValueError):
            ledger._validate_non_empty_str("x", "   ")

        assert ledger._validate_float("f", 0.0, allow_zero=True) == 0.0
        with pytest.raises(ValueError):
            ledger._validate_float("f", 0.0, allow_zero=False)
        with pytest.raises(ValueError):
            ledger._validate_float("f", True, allow_zero=True)  # type: ignore[arg-type]

        assert ledger._validate_int_non_negative("n", 0) == 0
        with pytest.raises(ValueError):
            ledger._validate_int_non_negative("n", -1)

        assert ledger._to_decimal("d", 1.5) == Decimal("1.5")
        assert ledger._format_decimal(Decimal("1.2500")) == "1.25"
        assert ledger._format_decimal(Decimal("0.000")) == "0"
        assert ledger._window_id_for(100.0, None) == "global"
        assert ledger._window_id_for(100.0, Decimal("60")) == "w:1"

    def test_is_busy_error_and_is_pid_alive(self) -> None:
        assert ledger._is_busy_error(PermissionError("denied")) is True
        assert ledger._is_busy_error(sqlite3.OperationalError("database is locked")) is True
        assert ledger._is_busy_error(ValueError("nope")) is False

        assert ledger._is_pid_alive(os.getpid()) is True
        assert ledger._is_pid_alive(0) is False
        assert ledger._is_pid_alive(-5) is False
        assert ledger._is_pid_alive(True) is False  # type: ignore[arg-type]


class TestCanonicalDbAndPeerDiscovery:
    def test_memory_and_non_ops_paths_passthrough(self, tmp_path: Path) -> None:
        assert str(ledger.resolve_canonical_budget_db_path(":memory:")) == ":memory:"
        custom = tmp_path / "custom.db"
        assert ledger.resolve_canonical_budget_db_path(custom) == custom

    def test_gitdir_pointer_and_peer_discovery(self, tmp_path: Path) -> None:
        primary_root = tmp_path / "repo"
        primary_git = primary_root / ".git"
        wt_meta = primary_git / "worktrees" / "wt1"
        wt_meta.mkdir(parents=True)
        primary_ops = primary_root / ".ops"
        primary_ops.mkdir(parents=True)
        primary_db = primary_ops / "budget_ledger.db"
        primary_db.write_bytes(b"")

        wt_root = tmp_path / "wt1"
        wt_ops = wt_root / ".ops"
        wt_ops.mkdir(parents=True)
        wt_db = wt_ops / "budget_ledger.db"
        wt_db.write_bytes(b"")
        wt_git_file = wt_root / ".git"
        wt_git_file.write_text(f"gitdir: {wt_meta}\n", encoding="utf-8")
        (wt_meta / "gitdir").write_text(f"{wt_git_file}\n", encoding="utf-8")
        (wt_meta / "commondir").write_text("../..\n", encoding="utf-8")

        assert helpers._parse_gitdir_pointer(wt_git_file) == wt_meta.resolve()
        assert helpers._resolve_primary_git_common_dir(wt_root) == primary_git.resolve()
        assert ledger.resolve_canonical_budget_db_path(wt_db) == primary_db.resolve()

        peers = ledger._discover_peer_ledger_db_paths(wt_db)
        assert primary_db.resolve() in peers


class TestLedgerBehaviorAndInvariants:
    def test_real_ledger_lifecycle_and_reconciliation(self, tmp_path: Path) -> None:
        db_path = tmp_path / ".ops" / "budget_ledger.db"
        bl = ledger.BudgetLedger(db_path, default_cap_usd=10.0)
        try:
            handle = bl.reserve("agent-1", "test_scope", 2.0, lease_ttl_s=60.0)
            assert handle.estimated_usd == pytest.approx(2.0)
            receipt = bl.commit(handle.reservation_id, 1.25)
            assert receipt.actual_usd == pytest.approx(1.25)
            assert receipt.refund_usd == pytest.approx(0.75)

            snap = bl.snapshot("test_scope")
            assert snap.spent_usd == pytest.approx(1.25)
            assert snap.available_usd == pytest.approx(8.75)

            # Real PID check + non-.ops capability receipt fail-open path
            assert ledger._is_pid_alive(os.getpid()) is True
            ledger._emit_budget_capability_receipt(
                tmp_path / "plain.db",
                action="noop",
                effective=False,
                detail={"ok": True},
            )
            # Zero-attempt backoff stays fast and returns cleanly
            ledger._backoff_sleep(0)
        finally:
            bl.close()

    def test_strangler_cell_invariants(self) -> None:
        cell_path = Path(helpers.__file__)
        source = cell_path.read_text(encoding="utf-8")
        loc = len(source.splitlines())
        assert loc < 800, f"budget_ledger_helpers.py must stay <800 LOC, got {loc}"
        assert "from datetime import UTC" not in source
        assert "import fractalpus.budget.ledger" not in source
        assert "from fractalpus.budget.ledger" not in source
        assert "TYPESAFE_STD_2027_INPUT_USD_PER_1M" not in source
        assert "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M" not in source
