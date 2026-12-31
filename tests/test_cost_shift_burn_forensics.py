"""Behavioral tests for ER-2 (#5805) shift-burn and counterfactual cascade ROI forensics."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.cost.roi import compute_s0_s1_vs_s2_savings
from fractalpus.cost.swarm_roi_forensics import (
    analyze_swarm_roi_forensics,
    format_swarm_roi_forensics_json,
    format_swarm_roi_forensics_markdown,
)
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0


def test_per_epic_burn_rates_multi_and_single_timestamp() -> None:
    records = [
        {
            "epic": "#5803",
            "role": "L3",
            "ticket": "#5805",
            "spend_usd": 0.5,
            "total_tokens": 10_000,
            "timestamp": "2026-12-31T00:00:00Z",
        },
        {
            "epic": "#5803",
            "role": "L3",
            "ticket": "#5805",
            "spend_usd": 1.5,
            "total_tokens": 30_000,
            "timestamp": "2026-12-31T02:00:00Z",
            "merged": True,
        },
        {
            "epic": "#9000",
            "role": "worker",
            "spend_usd": 0.25,
            "total_tokens": 5_000,
            "timestamp": "2026-12-31T01:00:00Z",
        },
        {
            "epic": "#9001",
            "role": "worker",
            "spend_usd": 0.1,
            "total_tokens": 2_000,
        },
    ]

    report = analyze_swarm_roi_forensics(records=records)
    epic_5803 = report["by_epic"]["#5803"]
    assert epic_5803["first_seen_at"] == "2026-12-31T00:00:00Z"
    assert epic_5803["last_seen_at"] == "2026-12-31T02:00:00Z"
    assert epic_5803["duration_hours"] == 2.0
    assert epic_5803["burn_rate_usd_per_hour"] == 1.0
    assert epic_5803["burn_rate_tokens_per_hour"] == 20_000.0

    # Single timestamp -> duration/burn rates must be None (no fabricated figures).
    epic_9000 = report["by_epic"]["#9000"]
    assert epic_9000["duration_hours"] is None
    assert epic_9000["burn_rate_usd_per_hour"] is None
    assert epic_9000["burn_rate_tokens_per_hour"] is None

    # Missing timestamp -> duration/burn rates must be None.
    epic_9001 = report["by_epic"]["#9001"]
    assert epic_9001["first_seen_at"] is None
    assert epic_9001["last_seen_at"] is None
    assert epic_9001["duration_hours"] is None
    assert epic_9001["burn_rate_usd_per_hour"] is None
    assert epic_9001["burn_rate_tokens_per_hour"] is None


def test_compute_s0_s1_vs_s2_savings_and_report_breakdown() -> None:
    telemetry = {
        "observed": True,
        "tiers": {
            "s0_blood": {
                "calls": 10,
                "realized_spend_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "observed": True,
                "cost_metered": True,
            },
            "s1_jev": {
                "calls": 5,
                "realized_spend_usd": 0.01,
                "input_tokens": 500,
                "output_tokens": 100,
                "observed": True,
                "cost_metered": True,
            },
            "s2a_openrouter": {
                "calls": 2,
                "realized_spend_usd": 0.02,
                "input_tokens": 1000,
                "output_tokens": 200,
                "observed": True,
                "cost_metered": True,
            },
            "s2b_swarm": {
                "calls": 1,
                "realized_spend_usd": 0.05,
                "input_tokens": 3000,
                "output_tokens": 500,
                "observed": True,
                "cost_metered": True,
            },
        },
    }

    with patch.object(subprocess, "run", side_effect=AssertionError("subprocess forbidden")):
        savings = compute_s0_s1_vs_s2_savings(telemetry)

    assert savings["observed"] is True
    assert savings["provenance"] == "derived_counterfactual"
    assert savings["s1_model"] == MODEL_SLUG_JEV_1_16_0
    assert savings["s0_s1_calls"] == 15
    assert savings["s0_s1_spend_usd"] == 0.01
    assert savings["s0_s1_tokens"] == 600
    assert savings["s2_calls"] == 3
    assert savings["s2_spend_usd"] == 0.07
    assert savings["s2_tokens"] == 4700
    assert savings["baseline_usd"] > 0.0
    assert savings["usd_saved"] > 0.0

    # Also verify analyze_swarm_roi_forensics populates cascade_savings_breakdown without subprocess.
    records = [
        {"source": "blood_cli", "epic": "#1", "total_tokens": 0, "spend_usd": 0.0},
        {"source": "jev_receipts.jsonl", "model": MODEL_SLUG_JEV_1_16_0, "epic": "#1", "spend_usd": 0.01, "input_tokens": 100},
        {"source": "openrouter_receipts.jsonl", "epic": "#1", "spend_usd": 0.02, "input_tokens": 200},
    ]
    with patch.object(subprocess, "run", side_effect=AssertionError("subprocess forbidden")):
        report = analyze_swarm_roi_forensics(records=records)

    csb = report["cascade_savings_breakdown"]
    assert csb["observed"] is True
    assert csb["provenance"] == "derived_counterfactual"
    assert csb["s1_model"] == MODEL_SLUG_JEV_1_16_0
    assert csb["s0_s1_calls"] == 2
    assert csb["s2_calls"] == 1


def test_idle_rotation_and_stuck_lane_anomalies() -> None:
    records = [
        # Idle rotation waste (explicit status + zero merged)
        {
            "epic": "#10",
            "ticket": "idle-1",
            "status": "idle_rotation",
            "spend_usd": 0.05,
            "total_tokens": 0,
            "timestamp": "2026-12-31T00:00:00Z",
        },
        # Stuck lane waste (repeated attempts, zero merges, >1h duration)
        {
            "epic": "#10",
            "ticket": "stuck-1",
            "status": "in_progress",
            "spend_usd": 0.1,
            "total_tokens": 1000,
            "timestamp": "2026-12-31T00:00:00Z",
        },
        {
            "epic": "#10",
            "ticket": "stuck-1",
            "status": "stalled",
            "spend_usd": 0.1,
            "total_tokens": 1000,
            "timestamp": "2026-12-31T03:00:00Z",
        },
        # Healthy merged ticket (should not trigger idle or stuck anomalies)
        {
            "epic": "#10",
            "ticket": "ok-1",
            "status": "merged",
            "spend_usd": 0.05,
            "total_tokens": 5000,
            "timestamp": "2026-12-31T00:00:00Z",
        },
    ]

    report = analyze_swarm_roi_forensics(records=records)
    by_kind_ticket = {(a["kind"], a["scope"].get("ticket")) for a in report["anomalies"]}
    assert ("idle_rotation_waste", "idle-1") in by_kind_ticket
    assert ("stuck_lane_waste", "stuck-1") in by_kind_ticket
    assert ("idle_rotation_waste", "ok-1") not in by_kind_ticket
    assert ("stuck_lane_waste", "ok-1") not in by_kind_ticket


def test_formatters_and_empty_ops_honesty(tmp_path: Path) -> None:
    empty_ops = tmp_path / ".ops"
    report = analyze_swarm_roi_forensics(ops_dir=empty_ops)
    assert report["observed"] is False
    assert report["totals"]["burn_rate_usd_per_hour"] is None
    assert report["cascade_savings_breakdown"]["observed"] is False

    json_text = format_swarm_roi_forensics_json(report)
    parsed = json.loads(json_text)
    assert parsed["observed"] is False
    assert json_text == format_swarm_roi_forensics_json(parsed)

    md_text = format_swarm_roi_forensics_markdown(report)
    assert "No swarm forensic records observed" in md_text

    # Observed markdown includes burn rate & counterfactual sections.
    obs_report = analyze_swarm_roi_forensics(
        records=[
            {
                "epic": "#5803",
                "ticket": "#5805",
                "source": "jev_receipts.jsonl",
                "model": MODEL_SLUG_JEV_1_16_0,
                "spend_usd": 0.02,
                "total_tokens": 1000,
                "timestamp": "2026-12-31T00:00:00Z",
            },
            {
                "epic": "#5803",
                "ticket": "#5805",
                "source": "jev_receipts.jsonl",
                "model": MODEL_SLUG_JEV_1_16_0,
                "spend_usd": 0.02,
                "total_tokens": 1000,
                "timestamp": "2026-12-31T01:00:00Z",
            },
        ]
    )
    obs_md = format_swarm_roi_forensics_markdown(obs_report)
    assert "Per-Epic Burn Rates" in obs_md
    assert "Counterfactual Cascade Savings (S0+S1 vs S2)" in obs_md
    assert MODEL_SLUG_JEV_1_16_0 in obs_md
