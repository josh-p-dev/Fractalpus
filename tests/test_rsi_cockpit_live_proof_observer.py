"""Behavioral tests for the live 60-min autonomous RSI proof observer and MCP organ."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.mcp_server.gen3_organs import rsi_cockpit_organ
from fractalpus.rsi_cockpit import (
    RSI_STAGES,
    observe_live_rsi_proof,
    render_plain_english_report,
)


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(rec) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_multi_cycle_timeline_and_compounding_deltas(tmp_path: Path) -> None:
    """All 7 stages across 2 cycles aggregate into live_verified with positive compounding deltas."""
    rsi_dir = tmp_path / ".ops" / "rsi"

    _write_json(
        rsi_dir / "proof_run_state.json",
        {
            "run_id": "proof-60m-001",
            "status": "running",
            "window_minutes": 60.0,
            "elapsed_seconds": 1800.0,
        },
    )

    heartbeats = [
        {
            "cycle_id": "cycle-1",
            "stage": stage,
            "status": "passed",
            "timestamp": f"2026-12-31T00:0{idx}:00Z",
            "latency_ms": 100.0,
            "cost_usd": 0.01,
            "effectiveness": 0.70,
            "evidence": f"cycle-1 {stage} ok",
        }
        for idx, stage in enumerate(RSI_STAGES)
    ]
    _write_jsonl(rsi_dir / "proof_heartbeats.jsonl", heartbeats)

    _write_json(
        rsi_dir / "proof_receipt_cycle2.json",
        {
            "cycle_id": "cycle-2",
            "latency_ms": 420.0,
            "cost_usd": 0.04,
            "effectiveness": 0.92,
            "stages": {
                stage: {
                    "passed": True,
                    "timestamp": f"2026-12-31T00:2{idx}:00Z",
                    "evidence": f"cycle-2 {stage} verified",
                }
                for idx, stage in enumerate(RSI_STAGES)
            },
        },
    )

    snapshot = observe_live_rsi_proof(tmp_path)

    assert snapshot["proof_dir_present"] is True
    assert snapshot["heartbeats_count"] == 7
    assert snapshot["honesty_verdict"] == "live_verified"
    assert len(snapshot["cycles"]) == 2

    c1, c2 = snapshot["cycles"]
    assert c1["cycle_id"] == "cycle-1"
    assert c1["verified"] is True
    assert c1["honesty_level"] == "live_verified"
    assert c1["missing_stages"] == []
    assert c1["failed_stages"] == []
    assert len(c1["witnesses"]) == 7

    assert c2["cycle_id"] == "cycle-2"
    assert c2["verified"] is True
    assert c2["honesty_level"] == "live_verified"

    deltas = snapshot["compounding_deltas"]
    assert deltas["cycles_observed"] == 2
    assert deltas["cycles_verified"] == 2
    assert deltas["cycle_pass_rate"] == 1.0
    assert deltas["latency_ms_first"] == 700.0
    assert deltas["latency_ms_latest"] == 420.0
    assert deltas["latency_ms_delta"] == -280.0
    assert deltas["cost_usd_first"] == 0.07
    assert deltas["cost_usd_latest"] == 0.04
    assert deltas["cost_usd_delta"] == -0.03
    assert deltas["effectiveness_first"] == 0.70
    assert deltas["effectiveness_latest"] == 0.92
    assert deltas["effectiveness_delta"] == 0.22
    assert deltas["compounding_positive"] is True

    report = render_plain_english_report(snapshot)
    assert "2/2 cycles live-verified" in report
    assert "-280ms" in report
    assert "cycle-1: live_verified" in report
    assert "cycle-2: live_verified" in report


def test_honesty_ladder_never_inflates_incomplete_or_failed_cycles(tmp_path: Path) -> None:
    """Incomplete and failed cycles must never be marked verified or live_verified."""
    rsi_dir = tmp_path / ".ops" / "rsi"

    _write_jsonl(
        rsi_dir / "proof_heartbeats.jsonl",
        [
            {"cycle_id": "cycle-incomplete", "stage": "scar", "passed": True},
            {"cycle_id": "cycle-incomplete", "stage": "diagnose", "passed": True},
            {"cycle_id": "cycle-incomplete", "stage": "fix", "passed": True},
            {"cycle_id": "cycle-failed", "stage": "scar", "passed": True},
            {"cycle_id": "cycle-failed", "stage": "diagnose", "passed": True},
            {"cycle_id": "cycle-failed", "stage": "fix", "passed": True},
            {
                "cycle_id": "cycle-failed",
                "stage": "gate",
                "passed": False,
                "error": "pytest failed",
            },
        ],
    )

    snapshot = observe_live_rsi_proof(tmp_path)
    assert snapshot["honesty_verdict"] == "failed"

    by_id = {c["cycle_id"]: c for c in snapshot["cycles"]}
    inc = by_id["cycle-incomplete"]
    assert inc["verified"] is False
    assert inc["honesty_level"] == "partial_observed"
    assert inc["failed_stages"] == []
    assert inc["missing_stages"] == ["gate", "release", "hot_swap", "re_measure"]

    fail = by_id["cycle-failed"]
    assert fail["verified"] is False
    assert fail["honesty_level"] == "failed"
    assert fail["failed_stages"] == ["gate"]
    assert fail["missing_stages"] == ["release", "hot_swap", "re_measure"]
    assert fail["stages"]["gate"]["evidence"] == "pytest failed"

    deltas = snapshot["compounding_deltas"]
    assert deltas["cycles_verified"] == 0
    assert deltas["cycles_failed"] == 1
    assert deltas["cycles_incomplete"] == 1
    assert deltas["compounding_positive"] is False


def test_rsi_cockpit_organ_live_seam_populated_and_missing(tmp_path: Path) -> None:
    """Gen-3 rsi_cockpit_organ.handle invokes live_proof_observer cleanly for both states."""
    empty_resp = rsi_cockpit_organ.handle({}, tmp_path)
    assert empty_resp["ok"] is True
    assert empty_resp["status"] == "ready"
    assert empty_resp["module_loaded"] is True
    assert empty_resp["rsi_dir_present"] is False
    assert empty_resp["snapshot"]["honesty_verdict"] == "no_data"
    assert "no RSI proof cycles observed" in empty_resp["plain_english_summary"]

    rsi_dir = tmp_path / ".ops" / "rsi"
    _write_json(
        rsi_dir / "proof_receipt_live.json",
        {
            "cycle_id": "cycle-live",
            "stages": {stage: {"status": "passed"} for stage in RSI_STAGES},
        },
    )

    live_resp = rsi_cockpit_organ.handle({}, tmp_path)
    assert live_resp["ok"] is True
    assert live_resp["status"] == "ready"
    assert live_resp["module_loaded"] is True
    assert live_resp["rsi_dir_present"] is True
    assert live_resp["snapshot"]["honesty_verdict"] == "live_verified"
    assert live_resp["snapshot"]["compounding_deltas"]["cycles_verified"] == 1
