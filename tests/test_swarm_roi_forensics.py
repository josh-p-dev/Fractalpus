"""Behavioral tests for SO-1 Swarm Cost & Shift-ROI Forensics Analyzer."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.cost import (
    SWARM_ROI_FORENSICS_SCHEMA_VERSION,
    analyze_swarm_roi_forensics,
    format_swarm_roi_forensics_summary,
)


def _create_budget_ledger_db(db_path: Path, rows: list[tuple]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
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
        conn.executemany(
            """
            INSERT INTO reservations (
                reservation_id, agent_id, scope_key, window_id,
                estimated_usd, actual_usd, overage_usd, refund_usd,
                state, lease_ttl_s, created_at, expires_at,
                committed_at, rolled_back_at, expired_at, rollback_reason, owner_pid
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _write_ops_fixture(repo_root: Path, now: datetime) -> Path:
    ops = repo_root / ".ops"
    ts_recent = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    ts_epoch_recent = (now - timedelta(hours=1)).timestamp()

    done_path = ops / "runs" / "wave-1" / "slot-a" / "DONE.json"
    done_path.parent.mkdir(parents=True, exist_ok=True)
    done_path.write_text(
        json.dumps(
            {
                "epic": 5641,
                "role": "l2-coord",
                "ticket": "#5642",
                "timestamp": ts_recent,
                "input_tokens": 1000,
                "output_tokens": 500,
                "spend_usd": 0.12,
                "attempts": 2,
                "retries": 0,
                "merged_prs": 1,
                "failed_runs": 0,
            }
        ),
        encoding="utf-8",
    )

    shift_path = ops / "shifts" / "shift-001.json"
    shift_path.parent.mkdir(parents=True, exist_ok=True)
    shift_path.write_text(
        json.dumps(
            {
                "epic": "#5641",
                "role": "chief_of_staff",
                "timestamp": ts_recent,
                "input_tokens": 4000,
                "output_tokens": 1000,
                "attempts": 1,
                "retries": 0,
                "merged_prs": 0,
            }
        ),
        encoding="utf-8",
    )

    (ops / "jev_receipts.jsonl").write_text(
        json.dumps(
            {
                "epic": "#5641",
                "role": "L1",
                "ts_utc": ts_recent,
                "input_tokens": 2000,
                "output_tokens": 0,
                "cost_usd_est": 0.08,
                "attempts": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    (ops / "openrouter_receipts.jsonl").write_text(
        json.dumps(
            {
                "epic": "epic-5642",
                "level": "L3",
                "ts_utc": ts_recent,
                "prompt_tokens": 3000,
                "completion_tokens": 1000,
                "realized_spend_usd": 0.30,
                "attempts": 2,
                "retries": 1,
                "merged_prs": 0,
                "failed_runs": 1,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _create_budget_ledger_db(
        ops / "budget_ledger.db",
        [
            (
                "res-1",
                "l3-worker-1",
                "daily_jev",
                "2026-12-31",
                "0.10",
                "0.05",
                "0.00",
                "0.05",
                "COMMITTED",
                60.0,
                ts_epoch_recent,
                ts_epoch_recent + 60,
                ts_epoch_recent,
                None,
                None,
                None,
                1234,
            ),
            (
                "res-2",
                "l3-worker-1",
                "daily_jev",
                "2026-12-31",
                "0.10",
                None,
                None,
                None,
                "ROLLED_BACK",
                60.0,
                ts_epoch_recent,
                ts_epoch_recent + 60,
                None,
                ts_epoch_recent,
                None,
                "timeout",
                1234,
            ),
            (
                "res-3",
                "sniper-fast",
                "daily_jev",
                "2026-12-31",
                "0.10",
                None,
                None,
                None,
                "EXPIRED",
                60.0,
                ts_epoch_recent,
                ts_epoch_recent + 60,
                None,
                None,
                ts_epoch_recent,
                None,
                1234,
            ),
        ],
    )
    return ops


def test_full_ops_tree_aggregation_and_provenance(tmp_path: Path) -> None:
    now = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone.utc)
    _write_ops_fixture(tmp_path, now)

    report = analyze_swarm_roi_forensics(repo_root=tmp_path, since="all", now=now)

    assert report["schema_version"] == SWARM_ROI_FORENSICS_SCHEMA_VERSION
    assert report["observed"] is True
    assert report["since"] == "all"
    assert report["records_ingested"] == 7
    assert report["malformed_records"] == 0
    assert report["malformed_samples"] == []
    assert "budget_ledger.db" in report["sources_scanned"]
    assert "jev_receipts.jsonl" in report["sources_scanned"]
    assert "openrouter_receipts.jsonl" in report["sources_scanned"]

    epic_5641 = report["by_epic"]["#5641"]
    assert epic_5641["input_tokens"] == 7000
    assert epic_5641["output_tokens"] == 1500
    assert epic_5641["total_tokens"] == 8500
    assert epic_5641["spend_usd"] == 0.2
    assert epic_5641["attempts"] == 4
    assert epic_5641["retries"] == 0
    assert epic_5641["merged_prs"] == 1
    assert epic_5641["retry_waste_ratio"] == 0.0
    assert epic_5641["spend_per_merged_pr_usd"] == 0.2
    assert epic_5641["tokens_per_merged_pr"] == 8500.0
    assert epic_5641["metered"] is True

    epic_5642 = report["by_epic"]["#5642"]
    assert epic_5642["spend_usd"] == 0.3
    assert epic_5642["total_tokens"] == 4000
    assert epic_5642["merged_prs"] == 0
    assert epic_5642["spend_per_merged_pr_usd"] is None
    assert epic_5642["tokens_per_merged_pr"] is None
    assert epic_5642["retry_waste_ratio"] == 0.5

    assert "L1" in report["metered_roles"]
    assert "L2" in report["metered_roles"]
    assert "L3" in report["metered_roles"]
    assert "chief_of_staff" in report["unmetered_roles"]
    assert "sniper" in report["unmetered_roles"]

    totals = report["totals"]
    assert totals["spend_usd"] == 0.55
    assert totals["merged_prs"] == 1
    assert totals["retries"] == 3
    assert totals["failed_runs"] == 3
    assert totals["spend_per_merged_pr_usd"] == 0.55

    summary = format_swarm_roi_forensics_summary(report)
    assert "Swarm Cost & Shift-ROI Forensics" in summary
    assert "#5641" in summary
    assert "#5642" in summary
    assert "chief_of_staff" in summary


def test_detects_all_three_anomaly_classes() -> None:
    now = datetime(2026, 12, 31, 4, 0, 0, tzinfo=timezone.utc)
    ts = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    records = [
        # Runaway retry loop + high cost zero merge stall on #7001
        {
            "epic": "#7001",
            "ticket": "#7010",
            "role": "L3",
            "timestamp": ts,
            "input_tokens": 30_000,
            "output_tokens": 30_000,
            "spend_usd": 0.60,
            "attempts": 4,
            "retries": 3,
            "failed_runs": 3,
            "merged_prs": 0,
        },
        # Peer L1 and L2 roles with low spend per attempt so L3 is a clear outlier
        {
            "epic": "#7002",
            "role": "L1",
            "timestamp": ts,
            "input_tokens": 1_000,
            "output_tokens": 500,
            "spend_usd": 0.02,
            "attempts": 2,
            "merged_prs": 1,
        },
        {
            "epic": "#7002",
            "role": "L2",
            "timestamp": ts,
            "input_tokens": 1_000,
            "output_tokens": 500,
            "spend_usd": 0.02,
            "attempts": 2,
            "merged_prs": 1,
        },
    ]

    report = analyze_swarm_roi_forensics(records=records, since="all", now=now)
    anomalies = report["anomalies"]
    kinds = {a["kind"] for a in anomalies}

    assert "runaway_retry_loop" in kinds
    assert "high_cost_zero_merge_stall" in kinds
    assert "model_tier_cost_anomaly" in kinds

    for item in anomalies:
        assert item["severity"] in {"info", "warning", "critical"}
        assert isinstance(item["scope"], dict) and item["scope"]
        assert isinstance(item["evidence"], dict) and item["evidence"]
        assert isinstance(item["recommendation"], str) and item["recommendation"]


def test_empty_and_corrupt_sources_graceful(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_repo"
    empty_dir.mkdir()
    empty_report = analyze_swarm_roi_forensics(repo_root=empty_dir, since="all")
    assert empty_report["observed"] is False
    assert empty_report["records_ingested"] == 0
    assert empty_report["malformed_records"] == 0
    assert empty_report["totals"]["spend_usd"] == 0.0
    assert empty_report["totals"]["spend_per_merged_pr_usd"] is None
    assert empty_report["totals"]["tokens_per_merged_pr"] is None
    assert empty_report["anomalies"] == []

    corrupt_repo = tmp_path / "corrupt_repo"
    ops = corrupt_repo / ".ops"
    (ops / "runs" / "r1").mkdir(parents=True)
    (ops / "runs" / "r1" / "DONE.json").write_text("{bad json", encoding="utf-8")
    (ops / "shifts").mkdir(parents=True)
    (ops / "shifts" / "s1.json").write_text("not-json-at-all", encoding="utf-8")
    (ops / "jev_receipts.jsonl").write_text(
        "{corrupt line\n"
        + json.dumps({"epic": 9, "role": "L1", "input_tokens": 100})
        + "\n",
        encoding="utf-8",
    )
    (ops / "budget_ledger.db").write_bytes(b"definitely not a sqlite db")

    corrupt_report = analyze_swarm_roi_forensics(repo_root=corrupt_repo, since="all")
    assert corrupt_report["observed"] is True
    assert corrupt_report["records_ingested"] == 1
    assert corrupt_report["malformed_records"] >= 4
    assert len(corrupt_report["malformed_samples"]) >= 4
    assert corrupt_report["totals"]["spend_usd"] == 0.0
    assert corrupt_report["by_role"]["L1"]["metered"] is False


def test_since_window_filtering_and_validation() -> None:
    now = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
    records = [
        {"epic": 1, "role": "L1", "timestamp": (now - timedelta(hours=2)).isoformat(), "input_tokens": 100},
        {"epic": 2, "role": "L2", "timestamp": (now - timedelta(days=3)).isoformat(), "input_tokens": 200},
        {"epic": 3, "role": "L3", "timestamp": (now - timedelta(days=14)).isoformat(), "input_tokens": 300},
        {"epic": 4, "role": "worker", "input_tokens": 400},
    ]

    r_24h = analyze_swarm_roi_forensics(records=records, since="24h", now=now)
    assert r_24h["records_ingested"] == 1
    assert "#1" in r_24h["by_epic"]
    assert "#2" not in r_24h["by_epic"]
    assert "#3" not in r_24h["by_epic"]
    assert "#4" not in r_24h["by_epic"]

    r_7d = analyze_swarm_roi_forensics(records=records, since="7d", now=now)
    assert r_7d["records_ingested"] == 2
    assert "#1" in r_7d["by_epic"] and "#2" in r_7d["by_epic"]
    assert "#3" not in r_7d["by_epic"] and "#4" not in r_7d["by_epic"]

    r_all = analyze_swarm_roi_forensics(records=records, since="all", now=now)
    assert r_all["records_ingested"] == 4
    assert all(k in r_all["by_epic"] for k in ("#1", "#2", "#3", "#4"))

    with pytest.raises(ValueError, match="Invalid since window"):
        analyze_swarm_roi_forensics(records=records, since="30d", now=now)


def test_cli_cost_forensics_flag_and_backward_compat(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    now = datetime.now(timezone.utc)
    _write_ops_fixture(tmp_path, now)

    # Default CLI without --forensics must omit swarm_roi_forensics
    rc_default = cli_main(["cost", "--repo", str(tmp_path), "--json"])
    assert rc_default == 0
    default_payload = json.loads(capsys.readouterr().out)
    assert "swarm_roi_forensics" not in default_payload

    # CLI with --forensics --json includes swarm_roi_forensics
    rc_json = cli_main(["cost", "--repo", str(tmp_path), "--forensics", "--json"])
    assert rc_json == 0
    forensics_payload = json.loads(capsys.readouterr().out)
    assert "swarm_roi_forensics" in forensics_payload
    forensics = forensics_payload["swarm_roi_forensics"]
    assert forensics["schema_version"] == SWARM_ROI_FORENSICS_SCHEMA_VERSION
    assert forensics["observed"] is True
    assert forensics["records_ingested"] == 7

    # Human output with --forensics appends the forensics summary
    rc_human = cli_main(["cost", "--repo", str(tmp_path), "--forensics"])
    assert rc_human == 0
    human_out = capsys.readouterr().out
    assert "Swarm Cost & Shift-ROI Forensics" in human_out
    assert "#5641" in human_out
