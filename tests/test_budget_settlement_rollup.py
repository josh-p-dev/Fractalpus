"""Behavioral tests for the budget ledger settlement rollup Strangler-Fig cell."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from fractalpus.budget import ledger
from fractalpus.budget.ledger_cells import (
    SettlementBucketRollup,
    SettlementRollupReport,
    format_settlement_rollup_markdown,
    rollup_settlement_events,
    rollup_settlement_sqlite,
    settlement_rollup_to_dict,
)


def test_per_epic_and_per_shift_rollup_with_cost_per_merged_pr() -> None:
    events = [
        {
            "epic": "epic-5803",
            "shift": "shift-1",
            "cost_usd": 0.25,
            "input_tokens": 1000,
            "output_tokens": 200,
            "cached_tokens": 100,
            "merged_pr_count": 1,
        },
        {
            "epic": "epic-5803",
            "shift": "shift-2",
            "actual_usd": "0.50",
            "input_tokens": 2000,
            "output_tokens": 400,
            "cached_tokens": 0,
            "pr_merged": True,
        },
        {
            "epic": "epic-5900",
            "shift": "shift-1",
            "realized_spend_usd": 0.10,
            "input_tokens": 500,
            "output_tokens": 100,
            "merged_prs": ["pr-1", "pr-2"],
        },
    ]

    report = rollup_settlement_events(events)
    assert isinstance(report, SettlementRollupReport)
    assert report.total_events == 3
    assert report.total_merged_prs == 4
    assert report.total_cost_usd == pytest.approx(0.85, abs=1e-6)
    assert report.cost_per_merged_pr_usd == pytest.approx(0.2125, abs=1e-6)
    assert report.missing_cost_count == 0
    assert report.missing_token_count == 0

    epic_5803 = report.by_epic["epic-5803"]
    assert isinstance(epic_5803, SettlementBucketRollup)
    assert epic_5803.total_cost_usd == pytest.approx(0.75, abs=1e-6)
    assert epic_5803.merged_pr_count == 2
    assert epic_5803.cost_per_merged_pr_usd == pytest.approx(0.375, abs=1e-6)
    assert epic_5803.input_tokens == 3000
    assert epic_5803.output_tokens == 600
    assert epic_5803.cached_tokens == 100

    shift_1 = report.by_shift["shift-1"]
    assert shift_1.total_cost_usd == pytest.approx(0.35, abs=1e-6)
    assert shift_1.merged_pr_count == 3


def test_zero_merged_prs_and_missing_fields_are_honest() -> None:
    events = [
        {"epic": "epic-1", "shift": "s1"},
        {"epic": "epic-1", "shift": "s1", "cost_usd": "bad-value", "input_tokens": -5},
        {"epic": "epic-1", "shift": "s1", "cost_usd": 0.4, "output_tokens": 50},
        "not-a-mapping",  # type: ignore[list-item]
    ]

    report = rollup_settlement_events(events)
    assert report.total_events == 3
    assert report.total_merged_prs == 0
    assert report.total_cost_usd == pytest.approx(0.4, abs=1e-6)
    assert report.cost_per_merged_pr_usd is None
    assert report.missing_cost_count == 2
    assert report.missing_token_count == 2


def test_readonly_sqlite_rollup_and_markdown_serialization(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE reservations (
                scope_key TEXT NOT NULL,
                window_id TEXT NOT NULL,
                actual_usd TEXT
            )
            """
        )
        conn.executemany(
            "INSERT INTO reservations (scope_key, window_id, actual_usd) VALUES (?, ?, ?)",
            [
                ("epic-a", "win-1", "0.125"),
                ("epic-a", "win-2", "0.375"),
                ("epic-b", "win-1", None),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    report = rollup_settlement_sqlite(db_path, table="reservations")
    assert report.source == "sqlite:reservations"
    assert report.total_events == 3
    assert report.total_cost_usd == pytest.approx(0.5, abs=1e-6)
    assert report.missing_cost_count == 1
    assert report.cost_per_merged_pr_usd is None

    as_dict = settlement_rollup_to_dict(report)
    assert json.loads(json.dumps(as_dict)) == as_dict
    assert "epic-a" in as_dict["by_epic"]
    assert "epic-b" in as_dict["by_epic"]
    assert as_dict["by_epic"]["epic-a"]["total_cost_usd"] == pytest.approx(0.5, abs=1e-6)

    md = format_settlement_rollup_markdown(report)
    assert "### Settlement Rollup" in md
    assert "epic-a" in md
    assert "n/a" in md


def test_readonly_sqlite_rejects_disallowed_table(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    db_path.write_bytes(b"")
    with pytest.raises(ValueError, match="Unsupported settlement table"):
        rollup_settlement_sqlite(db_path, table="sqlite_master")


def test_backward_compatible_reexports_from_ledger() -> None:
    assert ledger.HOSTED_JEV_ENDPOINT.startswith("https://")
    sample = [{"epic": "epic-1", "shift": "s1", "cost_usd": 0.2, "merged_pr_count": 1}]
    direct = rollup_settlement_events(sample)
    via_ledger = ledger.rollup_settlement_events(sample)
    assert via_ledger == direct
    assert ledger.settlement_rollup_to_dict(via_ledger) == settlement_rollup_to_dict(direct)
    assert ledger.format_settlement_rollup_markdown(via_ledger) == format_settlement_rollup_markdown(direct)
    assert callable(ledger.rollup_settlement_sqlite)
