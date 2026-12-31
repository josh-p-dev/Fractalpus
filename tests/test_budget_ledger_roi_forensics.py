"""Behavioral tests for EC-1 (#6008): Budget Ledger & Swarm ROI Forensics fail-closed hardening."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.budget.ledger import (
    BudgetLedger,
    estimate_hosted_jev_cost_usd,
    estimate_openrouter_cost_usd,
)
from fractalpus.cost.swarm_roi_forensics import (
    analyze_swarm_roi_forensics,
    format_swarm_roi_forensics_json,
)


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), -0.01, -100.0, True])
def test_budget_ledger_rejects_invalid_cap_and_reserve_spend(
    tmp_path: Path, bad_value: float | bool
) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = BudgetLedger(db_path)
    try:
        with pytest.raises(ValueError):
            ledger.set_cap("scope_a", bad_value)  # type: ignore[arg-type]

        ledger.set_cap("scope_a", 10.0)
        with pytest.raises(ValueError):
            ledger.reserve("agent-1", "scope_a", bad_value)  # type: ignore[arg-type]
    finally:
        ledger.close()


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf"), -0.01, -5.0, True])
def test_budget_ledger_rejects_invalid_commit_actual_usd(
    tmp_path: Path, bad_value: float | bool
) -> None:
    db_path = tmp_path / "ledger.db"
    ledger = BudgetLedger(db_path)
    try:
        ledger.set_cap("scope_a", 10.0)
        handle = ledger.reserve("agent-1", "scope_a", 1.0)
        with pytest.raises(ValueError):
            ledger.commit(handle.reservation_id, bad_value)  # type: ignore[arg-type]

        snap = ledger.snapshot("scope_a")
        assert snap.spent_usd == 0.0
        assert snap.active_reserved_usd == 1.0
    finally:
        ledger.close()


def test_budget_ledger_rejects_invalid_default_cap_and_negative_tokens(tmp_path: Path) -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
        with pytest.raises(ValueError):
            BudgetLedger(tmp_path / f"bad_{abs(hash(bad))}.db", default_cap_usd=bad)

    with pytest.raises(ValueError):
        estimate_hosted_jev_cost_usd(-10, 0)
    with pytest.raises(ValueError):
        estimate_openrouter_cost_usd(0, -5)
    assert estimate_hosted_jev_cost_usd(1_000_000, 0) == pytest.approx(0.042)
    assert math.isfinite(estimate_openrouter_cost_usd(1000, 500) or 0.0)


@pytest.mark.parametrize(
    "bad_spend",
    [float("nan"), float("inf"), float("-inf"), -0.001, -42.0, True, "not-a-number"],
)
def test_roi_forensics_rejects_non_finite_negative_and_bool_spend(bad_spend: object) -> None:
    now = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone.utc)
    ts = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    records = [
        {
            "epic": "#6008",
            "role": "L3",
            "timestamp": ts,
            "input_tokens": 100,
            "output_tokens": 50,
            "spend_usd": 0.25,
            "merged_prs": 1,
        },
        {
            "epic": "#6008",
            "role": "L3",
            "timestamp": ts,
            "input_tokens": 9999,
            "output_tokens": 9999,
            "spend_usd": bad_spend,
            "cost_usd_est": 0.99,  # must NOT silently fall through
            "merged_prs": 0,
        },
    ]

    report = analyze_swarm_roi_forensics(records=records, since="all", now=now)
    assert report["records_ingested"] == 1
    assert report["malformed_records"] == 1
    assert len(report["malformed_samples"]) == 1
    assert report["totals"]["spend_usd"] == 0.25
    assert report["totals"]["total_tokens"] == 150
    assert math.isfinite(report["totals"]["spend_usd"])


def test_roi_forensics_db_rejects_corrupt_committed_actual_usd(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True)
    db_path = ops / "budget_ledger.db"
    now = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone.utc)
    ts_epoch = (now - timedelta(hours=1)).timestamp()

    conn = sqlite3.connect(str(db_path))
    try:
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
        rows = [
            ("good-1", "l3-a", "s", "w", "0.10", "0.15", "0.05", "0.0", "COMMITTED", 60.0, ts_epoch, ts_epoch + 60, ts_epoch, None, None, None, 1),
            ("bad-neg", "l3-a", "s", "w", "0.10", "-0.50", "0.0", "0.0", "COMMITTED", 60.0, ts_epoch, ts_epoch + 60, ts_epoch, None, None, None, 1),
            ("bad-nan", "l3-a", "s", "w", "0.10", "NaN", "0.0", "0.0", "COMMITTED", 60.0, ts_epoch, ts_epoch + 60, ts_epoch, None, None, None, 1),
            ("bad-inf", "l3-a", "s", "w", "0.10", "Infinity", "0.0", "0.0", "COMMITTED", 60.0, ts_epoch, ts_epoch + 60, ts_epoch, None, None, None, 1),
        ]
        conn.executemany(
            "INSERT INTO reservations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()

    report = analyze_swarm_roi_forensics(repo_root=tmp_path, since="all", now=now)
    assert report["records_ingested"] == 1
    assert report["malformed_records"] == 3
    assert report["totals"]["spend_usd"] == 0.15


def test_roi_forensics_attribution_is_deterministic_across_record_order() -> None:
    now = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone.utc)
    ts1 = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    ts2 = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    rec_a = {
        "epic": "#6006",
        "ticket": "#6008",
        "role": "L3",
        "timestamp": ts1,
        "input_tokens": 1200,
        "output_tokens": 300,
        "spend_usd": 0.11,
        "attempts": 1,
        "merged_prs": 1,
    }
    rec_b = {
        "epic": "#6007",
        "ticket": "#6009",
        "role": "L2",
        "timestamp": ts2,
        "input_tokens": 800,
        "output_tokens": 200,
        "spend_usd": 0.09,
        "attempts": 1,
        "merged_prs": 0,
    }

    report_ab = analyze_swarm_roi_forensics(records=[rec_a, rec_b], since="all", now=now)
    report_ba = analyze_swarm_roi_forensics(records=[rec_b, rec_a], since="all", now=now)

    assert format_swarm_roi_forensics_json(report_ab) == format_swarm_roi_forensics_json(report_ba)
