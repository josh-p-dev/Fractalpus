"""Behavioral tests for ASI-3 (#6077): honest paired delta telemetry in ledger_bridge."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.crucibles.rsi_60m_compounding_proof import _build_delta_snapshot
from fractalpus.smartscripts.ledger_bridge import (
    DEFAULT_USD_PER_1K_TOKENS,
    summarize_capability_ledger,
)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_summarize_emits_real_latency_cost_and_effectiveness_telemetry(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    receipts_path = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"

    _write_jsonl(
        ledger_path,
        [
            {
                "capability_id": "py-test",
                "state": "invoked",
                "execution_id": "exec-1",
                "provenance": "live_execution",
                "detail": {"receipt_id": "rc-1", "execution_mode": "live"},
            },
            {
                "capability_id": "py-test",
                "state": "effective",
                "execution_id": "exec-1",
                "provenance": "live_execution",
                "detail": {
                    "receipt_id": "rc-1",
                    "execution_mode": "live",
                    "verified": True,
                    "latency_ms": 250.0,
                    "cost_usd": 0.004,
                },
            },
            {
                "capability_id": "py-lint",
                "state": "invoked",
                "execution_id": "exec-2",
                "provenance": "live_execution",
                "detail": {"receipt_id": "rc-2", "execution_mode": "live"},
            },
            {
                "capability_id": "py-lint",
                "state": "effective",
                "execution_id": "exec-2",
                "provenance": "live_execution",
                "detail": {
                    "receipt_id": "rc-2",
                    "execution_mode": "live",
                    "verified": True,
                    "latency_ms": 150.0,
                    "tokens_used": 2000,
                },
            },
            # Noop and dry_run rows must NOT distort telemetry or effectiveness_rate.
            {
                "capability_id": "py-lint",
                "state": "invoked",
                "execution_id": "exec-noop",
                "outcome": "noop",
                "provenance": "live_execution",
                "detail": {"receipt_id": "rc-noop", "execution_mode": "live"},
            },
            {
                "capability_id": "py-lint",
                "state": "invoked",
                "execution_id": "exec-dry",
                "provenance": "live_execution",
                "detail": {"receipt_id": "rc-dry", "execution_mode": "dry_run"},
            },
        ],
    )
    _write_jsonl(receipts_path, [])

    summary = summarize_capability_ledger(
        tmp_path,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
    )
    tel = summary["telemetry"]
    assert tel["latency_samples"] == 2
    assert tel["total_latency_ms"] == 400.0
    assert tel["mean_latency_ms"] == 200.0
    expected_cost_2 = (2000 / 1000.0) * DEFAULT_USD_PER_1K_TOKENS
    assert tel["cost_samples"] == 2
    assert tel["total_token_cost_usd"] == round(0.004 + expected_cost_2, 6)
    assert tel["mean_token_cost_usd"] == round((0.004 + expected_cost_2) / 2, 6)
    assert tel["effectiveness_rate"] == 1.0
    assert summary["noop_rows_suppressed"] == 1


def test_build_delta_snapshot_uses_measured_telemetry_not_zero(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    receipts_path = tmp_path / ".ops" / "smartscripts" / "exec_receipts.jsonl"

    _write_jsonl(
        ledger_path,
        [
            {
                "capability_id": "pulse",
                "state": "invoked",
                "execution_id": "b-1",
                "provenance": "live_execution",
                "detail": {"receipt_id": "rb-1", "execution_mode": "live"},
            },
            {
                "capability_id": "pulse",
                "state": "effective",
                "execution_id": "b-1",
                "provenance": "live_execution",
                "detail": {
                    "receipt_id": "rb-1",
                    "execution_mode": "live",
                    "verified": True,
                    "latency_ms": 500.0,
                    "cost_usd": 0.01,
                },
            },
        ],
    )
    _write_jsonl(receipts_path, [])

    before_summary = summarize_capability_ledger(
        tmp_path,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
    )
    before_snap = _build_delta_snapshot(before_summary)
    assert before_snap["latency_ms"] == 500.0
    assert before_snap["token_cost"] == 0.01
    assert before_snap["capability_effectiveness"]["effectiveness_rate"] == 1.0

    # Explicit overrides still take precedence.
    override_snap = _build_delta_snapshot(before_summary, latency_ms=123.0, token_cost=0.002)
    assert override_snap["latency_ms"] == 123.0
    assert override_snap["token_cost"] == 0.002
