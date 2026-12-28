"""Real behavioral tests for fractalpus.vitals.scoreboard_publisher."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

from fractalpus.vitals import (
    UNMEASURED,
    collect_scoreboard_metrics,
    publish_scoreboard,
    render_scoreboard_markdown,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _create_budget_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE scope_caps (
                scope_key TEXT PRIMARY KEY,
                cap_usd TEXT NOT NULL,
                window_seconds TEXT
            )
            """
        )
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
                state TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE window_spend (
                scope_key TEXT NOT NULL,
                window_id TEXT NOT NULL,
                spent_usd TEXT NOT NULL,
                PRIMARY KEY (scope_key, window_id)
            )
            """
        )
        conn.execute(
            "INSERT INTO reservations VALUES ('r1', 'a1', 's1', 'w1', '0.100000', '0.075000', NULL, '0.025000', 'COMMITTED')"
        )
        conn.execute(
            "INSERT INTO reservations VALUES ('r2', 'a2', 's1', 'w1', '0.200000', NULL, NULL, NULL, 'ROLLED_BACK')"
        )
        conn.execute("INSERT INTO window_spend VALUES ('s1', 'w1', '0.075000')")
        conn.commit()
    finally:
        conn.close()


def test_missing_ledgers_are_honestly_unmeasured(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    metrics = collect_scoreboard_metrics(ops, head_sha="deadbeef")
    assert metrics["measured_dimensions_count"] == 0
    assert metrics["total_dimensions_count"] == 5
    assert set(metrics["unmeasured_dimensions"]) == {
        "capability_ledger",
        "budget_ledger",
        "wave_scorecard",
        "jev_receipts",
        "gravity_well_interventions",
    }
    md = render_scoreboard_markdown(metrics)
    assert UNMEASURED in md
    assert "deadbeef" in md
    assert "0/5" in md


def test_aggregates_real_fixture_ledgers_and_nested_paths(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    (ops / "rsi").mkdir(parents=True)
    (ops / "eval").mkdir(parents=True)

    cap_lines = [
        json.dumps(
            {
                "capability_id": "pre-pr-verify",
                "state": "invoked",
                "provenance": "live_execution",
                "timestamp_utc": "2026-12-27T01:00:00Z",
            }
        ),
        json.dumps(
            {
                "capability_id": "pre-pr-verify",
                "state": "effective",
                "provenance": "live_execution",
                "timestamp_utc": "2026-12-27T01:01:00Z",
            }
        ),
        "{not valid json",
    ]
    (ops / "capability_ledger.jsonl").write_text("\n".join(cap_lines) + "\n", encoding="utf-8")

    _create_budget_db(ops / "budget_ledger.db")

    (ops / "rsi" / "wave_scorecard.jsonl").write_text(
        json.dumps(
            {
                "wave_id": "w-42",
                "verified_pr_merges": 7,
                "perturbation_pass_rate": 0.96,
                "hook_latency_ms_p50": 4.2,
                "prevented_disaster_credits": 3,
                "generational_e_value": 24.5,
                "timestamp_utc": "2026-12-27T02:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    (ops / "jev_receipts.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "answered_model": "model-alpha",
                        "caller_scope": "jev_gates.done_audit",
                        "cache_hit": False,
                        "cost_usd_est": 0.00125,
                        "error_code": None,
                        "timestamp_utc": "2026-12-27T03:00:00Z",
                    }
                ),
                json.dumps(
                    {
                        "answered_model": "model-alpha",
                        "caller_scope": "jev_gates.done_audit",
                        "cache_hit": True,
                        "cost_usd_est": 0.0,
                        "error_code": "timeout",
                        "timestamp_utc": "2026-12-27T03:05:00Z",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (ops / "eval" / "gravity_well_interventions.jsonl").write_text(
        json.dumps(
            {
                "trigger": "oscillation_detected",
                "prevented": True,
                "timestamp_utc": "2026-12-27T04:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = publish_scoreboard(repo_root=tmp_path, head_sha="abc1234")
    out_path = Path(result["out_path"])
    assert out_path == ops / "SCOREBOARD.md"
    assert out_path.is_file()

    metrics = result["metrics"]
    assert metrics["measured_dimensions_count"] == 5
    assert metrics["capability_ledger"]["total_events"] == 2
    assert metrics["capability_ledger"]["parse_errors"] == 1
    assert metrics["capability_ledger"]["effective_ratio"] == 1.0
    assert metrics["budget_ledger"]["reservation_count"] == 2
    assert metrics["budget_ledger"]["estimated_usd_total"] == "0.300000"
    assert metrics["budget_ledger"]["actual_usd_total"] == "0.075000"
    assert metrics["wave_scorecard"]["latest_wave_id"] == "w-42"
    assert metrics["wave_scorecard"]["verified_pr_merges"] == 7
    assert metrics["wave_scorecard"]["generational_e_value"] == 24.5
    assert metrics["jev_receipts"]["total_calls"] == 2
    assert metrics["jev_receipts"]["error_calls"] == 1
    assert metrics["jev_receipts"]["cache_hits"] == 1
    assert metrics["jev_receipts"]["cost_usd_est_total"] == "0.001250"
    assert metrics["gravity_well_interventions"]["prevented_count"] == 1

    md = out_path.read_text(encoding="utf-8")
    assert "w-42" in md
    assert "0.075000" in md
    assert "24.5" in md
    assert "5/5" in md


def test_org_vitals_cli_publish_scoreboard(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "capability_ledger.jsonl").write_text(
        json.dumps({"capability_id": "cli_test", "state": "invoked", "provenance": "live_execution"})
        + "\n",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "org_vitals.py"),
            "--repo-root",
            str(tmp_path),
            "--publish-scoreboard",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["scoreboard"]["status"] == "ok"
    assert (ops / "SCOREBOARD.md").is_file()


def test_canonical_producers_and_domain_guards(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    (ops / "rsi").mkdir(parents=True)
    (ops / "eval").mkdir(parents=True)

    # Synthetic/empty capability events excluded from eligible_live_events
    (ops / "capability_ledger.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"capability_id": "fake", "state": "invoked", "provenance": "synthetic_test"}),
                json.dumps({}),
                json.dumps({"capability_id": "real_cap", "state": "effective", "provenance": "live_execution"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Older passing wave appended AFTER newer failing wave -> newer failing wave MUST win
    (ops / "rsi" / "wave_scorecard.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "wave_id": "w-new",
                        "computed_utc": "2026-12-27T05:00:00Z",
                        "merged_pr_count": 2,
                        "perturbation_pass_rate": "Infinity",
                        "hook_latency_ms_p50": -1.0,
                        "generational_e_value": 10.0,
                    }
                ),
                json.dumps(
                    {
                        "wave_id": "w-old",
                        "computed_utc": "2026-12-27T01:00:00Z",
                        "merged_pr_count": 1,
                        "perturbation_pass_rate": 0.99,
                        "hook_latency_ms_p50": 2.0,
                        "generational_e_value": 99.0,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Jev rotation_anchor and {} excluded; ts_utc recognized
    (ops / "jev_receipts.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"record_type": "rotation_anchor", "ts_utc": "2026-12-27T01:00:00Z"}),
                json.dumps({}),
                json.dumps({"call_id": "c1", "answered_model": "model-x", "ts_utc": "2026-12-27T06:00:00Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # InterventionBridge contract: 2 rows sharing 1 warning_id = 1 credit
    (ops / "eval" / "gravity_well_interventions.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"warning_id": "w1", "outcome": "pivoted", "plan_delta_detected": True}),
                json.dumps({"warning_id": "w1", "outcome": "pivoted", "plan_delta_detected": True}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    metrics = collect_scoreboard_metrics(ops)
    assert metrics["capability_ledger"]["eligible_live_events"] == 1
    assert metrics["capability_ledger"]["excluded_non_live_events"] == 2
    assert metrics["wave_scorecard"]["latest_wave_id"] == "w-new"
    assert metrics["wave_scorecard"]["verified_pr_merges"] == 3
    assert metrics["wave_scorecard"]["perturbation_pass_rate"] is None
    assert metrics["wave_scorecard"]["hook_latency_ms_p50"] is None
    assert set(metrics["wave_scorecard"]["invalid_fields"]) == {
        "perturbation_pass_rate",
        "hook_latency_ms_p50",
    }
    assert metrics["jev_receipts"]["eligible_call_count"] == 1
    assert metrics["jev_receipts"]["skipped_anchor_rows"] == 1
    assert metrics["jev_receipts"]["latest_timestamp_utc"] == "2026-12-27T06:00:00Z"
    assert metrics["gravity_well_interventions"]["prevented_count"] == 1
