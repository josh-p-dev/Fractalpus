"""Behavioral tests for SmartScripts v2 live telemetry & ledger verifier (#8076)."""

from __future__ import annotations

import json
import math
from pathlib import Path

from fractalpus.smartscripts.ledger_bridge import (
    record_execution_outcome,
    summarize_capability_ledger,
)
from fractalpus.smartscripts.v2_telemetry_verifier import (
    persist_verified_receipt,
    verify_ledger_telemetry,
    verify_telemetry_record,
)


def _live_record(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "capability_id": "pre-pr-verify",
        "state": "effective",
        "execution_id": "exec-1",
        "receipt_id": "rcpt-1",
        "execution_mode": "live",
        "provenance": "live",
        "success": True,
        "tokens_saved": 1000,
        "baseline_latency_ms": 4500.0,
        "latency_ms": 500.0,
        "ms_saved": 4000.0,
        "usd_saved": 0.003,
        "step_outputs": [{"step": "pytest", "exit_code": 0, "skipped": False}],
        "timestamp": 1_700_000_000.0,
    }
    base.update(overrides)
    return base


def test_valid_live_effective_record_with_receipt_is_verified() -> None:
    record = _live_record()
    report = verify_telemetry_record(
        record,
        receipt=record,
        max_age_seconds=3600.0,
        now_epoch_s=1_700_000_120.0,
    )
    assert report["verdict"] == "verified_effective"
    assert report["is_verified_effective"] is True
    assert report["honesty_level"] == "receipt_verified"
    assert report["findings"] == []
    assert report["checked_records"] == 1


def test_phantom_savings_rejected_for_non_effective_runs() -> None:
    cases = [
        {"execution_mode": "dry_run"},
        {"provenance": "synthetic"},
        {"outcome": "noop"},
        {"success": False},
        {"step_outputs": [{"step": "pytest", "exit_code": 0, "skipped": True}]},
    ]
    for override in cases:
        report = verify_telemetry_record(_live_record(**override))
        assert report["verdict"] == "rejected_phantom_savings"
        assert report["is_verified_effective"] is False
        assert any(f["code"] == "PHANTOM_SAVINGS_CLAIM" for f in report["findings"])


def test_ledger_drift_detected_on_metric_mismatch_and_unbacked_effective() -> None:
    ledger = _live_record(tokens_saved=5000, usd_saved=0.015)
    receipt = _live_record(tokens_saved=1000, usd_saved=0.003)
    report = verify_telemetry_record(ledger, receipt=receipt)
    assert report["verdict"] == "rejected_ledger_drift"
    assert report["is_verified_effective"] is False
    assert any(f["code"] == "DRIFT_METRIC_MISMATCH" for f in report["findings"])

    batch_report = verify_ledger_telemetry([_live_record()], [_live_record(success=False)])
    assert batch_report["verdict"] == "rejected_ledger_drift"
    assert any(f["code"] == "DRIFT_UNBACKED_EFFECTIVE" for f in batch_report["findings"])


def test_missing_and_stale_receipts_are_unverified() -> None:
    missing = verify_telemetry_record(_live_record(), receipt=None)
    assert missing["verdict"] == "unverified_missing_receipt"
    assert missing["is_verified_effective"] is False
    assert any(f["code"] == "MISSING_RECEIPT" for f in missing["findings"])

    stale = verify_telemetry_record(
        _live_record(),
        receipt=_live_record(timestamp=1_700_000_000.0),
        max_age_seconds=60.0,
        now_epoch_s=1_700_000_500.0,
    )
    assert stale["verdict"] == "stale_receipt"
    assert stale["is_verified_effective"] is False
    assert any(f["code"] == "STALE_RECEIPT" for f in stale["findings"])


def test_invalid_accounting_rejected() -> None:
    bad_records = [
        _live_record(tokens_saved=-10),
        _live_record(latency_ms=math.nan),
        _live_record(ms_saved=math.inf),
        _live_record(tokens_saved=True),
        _live_record(baseline_latency_ms=100.0, latency_ms=500.0, ms_saved=10.0),
        _live_record(tokens_saved=1000, usd_saved=1.25),
        _live_record(capability_id=""),
    ]
    for rec in bad_records:
        report = verify_telemetry_record(rec, receipt=rec)
        assert report["verdict"] == "rejected_invalid_accounting"
        assert report["is_verified_effective"] is False
        assert report["findings"]


def test_persist_verified_receipt_atomic_json(tmp_path: Path) -> None:
    target = tmp_path / "verified" / "telemetry_report.json"
    report = verify_telemetry_record(_live_record(), receipt=_live_record())
    written = persist_verified_receipt(target, report)
    assert written == target
    assert target.is_file()
    loaded = json.loads(target.read_text(encoding="utf-8"))
    assert loaded["verdict"] == "verified_effective"
    assert not list(target.parent.glob("*.tmp"))


def test_ledger_bridge_runtime_wiring_is_non_breaking(tmp_path: Path) -> None:
    receipt = {
        "skill_id": "pre-pr-verify",
        "version": 1,
        "execution_id": "exec-live-1",
        "receipt_id": "rcpt-live-1",
        "execution_mode": "live",
        "provenance": "live",
        "success": True,
        "tokens_saved": 2000,
        "latency_ms": 200.0,
        "baseline_latency_ms": 4500.0,
        "step_outputs": [{"step": "pytest", "exit_code": 0, "skipped": False}],
    }
    outcome = record_execution_outcome(tmp_path, receipt)
    assert "telemetry_verification" in outcome
    assert outcome["telemetry_verification"]["verdict"] == "verified_effective"

    summary = summarize_capability_ledger(tmp_path)
    assert "telemetry_verification" in summary
    assert "counts" in summary
    assert "savings" in summary
    assert summary["telemetry_verification"]["checked_records"] >= 1
