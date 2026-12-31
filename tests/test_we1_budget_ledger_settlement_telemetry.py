"""Behavioral tests for WE-1 budget ledger & settlement rollup telemetry (#7206)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from fractalpus.budget import ledger
from fractalpus.budget.ledger_cells import (
    format_settlement_rollup_markdown,
    rollup_settlement_events,
    settlement_rollup_to_dict,
)

_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS|clamp_[a-z0-9_]*concurrency)\b"
)


def test_subscription_vs_api_spend_accounting_is_strictly_separated() -> None:
    events = [
        {
            "epic": "epic-7204",
            "shift": "s-1",
            "billing_mode": "subscription",
            "cost_usd": 0.0,
            "input_tokens": 1000,
            "output_tokens": 250,
            "merged_pr_count": 1,
        },
        {
            "epic": "epic-7204",
            "shift": "s-1",
            "subscription_covered": True,
            "input_tokens": 500,
            "output_tokens": 100,
        },
        {
            "epic": "epic-7204",
            "shift": "s-2",
            "billing_mode": "api",
            "cost_usd": "0.1234565",
            "input_tokens": 2000,
            "output_tokens": 400,
            "merged_pr_count": 1,
        },
        {
            "epic": "epic-7205",
            "shift": "s-2",
            "cost_basis": "openrouter",
            "cost_usd": 0.25,
            "input_tokens": 1000,
            "output_tokens": 200,
        },
    ]

    report = rollup_settlement_events(events)
    assert report.subscription_events == 2
    assert report.api_events == 2
    assert report.unknown_billing_events == 0
    assert report.subscription_cost_usd == pytest.approx(0.0, abs=1e-6)
    assert report.api_cost_usd == pytest.approx(0.373457, abs=1e-6)
    assert report.unknown_billing_cost_usd == pytest.approx(0.0, abs=1e-6)
    assert report.total_cost_usd == pytest.approx(0.373457, abs=1e-6)
    assert report.missing_cost_count == 1
    assert report.unpriced_events == 0
    assert report.pricing_complete is True

    epic = report.by_epic["epic-7204"]
    assert epic.subscription_events == 2
    assert epic.api_events == 1
    assert epic.subscription_cost_usd == pytest.approx(0.0, abs=1e-6)
    assert epic.api_cost_usd == pytest.approx(0.123457, abs=1e-6)

    md = format_settlement_rollup_markdown(report)
    assert "Billing Split:" in md
    assert "subscription=$0.000000 (2)" in md
    assert "api=$0.373457 (2)" in md
    assert "pricing_complete=True" in md


def test_deterministic_rollup_ordering_and_rounding_across_permutations() -> None:
    events_a = [
        {"epic": "epic-z", "shift": "s-2", "billing_mode": "api", "cost_usd": "0.1000005"},
        {"epic": "epic-a", "shift": "s-1", "billing_mode": "api", "cost_usd": "0.2000004"},
        {"epic": "epic-m", "shift": "s-1", "billing_mode": "subscription", "cost_usd": "0.05"},
    ]
    events_b = [events_a[2], events_a[0], events_a[1]]

    report_a = rollup_settlement_events(events_a)
    report_b = rollup_settlement_events(events_b)

    dict_a = settlement_rollup_to_dict(report_a)
    dict_b = settlement_rollup_to_dict(report_b)
    assert dict_a == dict_b
    epic_keys = list(dict_a["by_epic"])
    shift_keys = list(dict_a["by_shift"])
    assert epic_keys == sorted(epic_keys)
    assert shift_keys == sorted(shift_keys)
    assert {"epic-a", "epic-m", "epic-z"}.issubset(epic_keys)
    assert {"s-1", "s-2"}.issubset(shift_keys)
    assert json.dumps(dict_a, sort_keys=False) == json.dumps(dict_b, sort_keys=False)
    assert report_a.total_cost_usd == pytest.approx(0.350001, abs=1e-6)


def test_fail_closed_missing_price_raises_for_non_subscription_events() -> None:
    events = [
        {"epic": "epic-1", "shift": "s-1", "billing_mode": "subscription"},
        {"epic": "epic-1", "shift": "s-1", "billing_mode": "api"},
        {"epic": "epic-1", "shift": "s-1", "cost_usd": "not-a-price"},
    ]

    report = rollup_settlement_events(events)
    assert report.missing_cost_count == 3
    assert report.unpriced_events == 2
    assert report.pricing_complete is False

    with pytest.raises(ValueError, match="Unpriced settlement event"):
        ledger.rollup_settlement_events(events, fail_closed=True)


def test_readonly_sqlite_fail_closed_propagates_through_ledger(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE reservations (scope_key TEXT, window_id TEXT, actual_usd TEXT)"
        )
        conn.execute(
            "INSERT INTO reservations (scope_key, window_id, actual_usd) VALUES (?, ?, ?)",
            ("epic-7204", "w:1", None),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(ValueError, match="Unpriced settlement event"):
        ledger.rollup_settlement_sqlite(db_path, table="reservations", fail_closed=True)


def test_zero_invented_cap_constants_in_budget_ledger_and_rollup() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [
        repo_root / "fractalpus" / "budget" / "ledger.py",
        repo_root / "fractalpus" / "budget" / "ledger_cells" / "settlement_rollup.py",
    ]
    for path in targets:
        text = path.read_text(encoding="utf-8")
        assert _INVENTED_CAP_RE.search(text) is None, f"Unexpected cap token in {path.name}"
