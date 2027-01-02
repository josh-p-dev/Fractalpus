"""Tests for lazy export parity and bandit invariants in thompson_bandit."""

from __future__ import annotations

import ast
from pathlib import Path

from fractalpus.routing import thompson_bandit
from fractalpus.routing.thompson_bandit import (
    BanditObservation,
    ContextualThompsonBandit,
    EmpiricalOutcomeReceipt,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
THOMPSON_PATH = REPO_ROOT / "fractalpus" / "routing" / "thompson_bandit.py"
DEFERRED_MODULES = frozenset(
    {
        "fractalpus.budget.ledger",
        "fractalpus.routing.bandit_cells.cli_helpers",
        "fractalpus.routing.bandit_cells.diff_risk",
        "fractalpus.routing.bandit_cells.economy_core",
        "fractalpus.routing.bandit_cells.ledger_feedback_cell",
        "fractalpus.routing.bandit_cells.receipts",
        "fractalpus.routing.bandit_cells.thompson_io",
        "fractalpus.specialization.bai_racing",
    }
)


def test_all_public_exports_resolve() -> None:
    missing: list[str] = []
    for name in thompson_bandit.__all__:
        if not hasattr(thompson_bandit, name):
            missing.append(name)
    assert not missing, f"Missing exports in thompson_bandit: {missing}"


def test_lazy_imports_defer_heavy_modules() -> None:
    tree = ast.parse(THOMPSON_PATH.read_text(encoding="utf-8"), filename=str(THOMPSON_PATH))
    eager_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                eager_imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            eager_imports.add(node.module)
    overlap = sorted(eager_imports & DEFERRED_MODULES)
    assert not overlap, f"thompson_bandit.py eagerly imports deferred modules: {overlap}"


def test_bandit_sampling_observe_and_pareto_invariants() -> None:
    bandit = ContextualThompsonBandit(seed=42)
    bandit.observe(
        BanditObservation(
            gear="eco",
            level="L2",
            role="builder",
            complexity_bucket="low",
            repo_stack="python",
            pass_at_1=True,
            cost_usd=0.01,
            latency_s=1.2,
            conversation_id="c1",
            source="test",
        )
    )
    selection = bandit.select(
        level="L2",
        role="builder",
        complexity_bucket="low",
        repo_stack="python",
    )
    assert selection.selected_gear in bandit.default_gears

    receipt = EmpiricalOutcomeReceipt(
        gear="eco",
        pass_at_1=True,
        level="L2",
        role="builder",
        complexity_bucket="low",
        repo_stack="python",
        verified_cost_usd=0.01,
        duration_s=1.2,
        receipt_id="r-1",
    )
    assert bandit.ingest_empirical_receipt(receipt) is True
    assert bandit.ingest_empirical_receipt(receipt) is False
    assert bandit.verified_samples == 1

    snapshots = bandit.pareto_posterior_snapshot(
        level="L2",
        role="builder",
        complexity_bucket="low",
        repo_stack="python",
    )
    assert len(snapshots) == len(bandit.default_gears)
    assert any(s.pareto_optimal for s in snapshots)
