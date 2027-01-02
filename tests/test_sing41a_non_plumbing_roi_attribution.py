"""Behavioral tests for anti-vanity non-plumbing SmartScript ROI & attribution (#10019)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.receipt_attribution_gate import (
    WORKFLOW_CLASS_END_USER,
    WORKFLOW_CLASS_PLUMBING,
    WORKFLOW_CLASS_SYNTHETIC,
    ReceiptAttributionError,
    audit_receipt_log,
    classify_workflow,
    enforce_receipt_attribution,
    evaluate_receipt_attribution,
)
from fractalpus.smartscripts.v2_telemetry_verifier import (
    persist_verified_receipt,
    verify_ledger_telemetry,
    verify_telemetry_record,
)


def _ledger_entry(
    *,
    capability_id: str,
    receipt_id: str,
    provenance: str = "live",
    tokens_saved: int = 1000,
    baseline_latency_ms: float = 4000.0,
    latency_ms: float = 500.0,
    usd_saved: float = 0.003,
    **extra: object,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "capability_id": capability_id,
        "state": "effective",
        "execution_id": f"exec-{receipt_id}",
        "receipt_id": receipt_id,
        "execution_mode": "live",
        "provenance": provenance,
        "success": True,
        "tokens_saved": tokens_saved,
        "baseline_latency_ms": baseline_latency_ms,
        "latency_ms": latency_ms,
        "ms_saved": baseline_latency_ms - latency_ms,
        "usd_saved": usd_saved,
        "step_outputs": [{"step": "run", "exit_code": 0, "skipped": False}],
        "timestamp": 1_700_000_000.0,
    }
    entry.update(extra)
    return entry


def test_workflow_classification_partitions_plumbing_synthetic_and_end_user() -> None:
    end_user = {"skill_id": "issue-and-link", "provenance": "live", "success": True}
    wf_class, prov, valid = classify_workflow(end_user)
    assert (wf_class, prov, valid) == (WORKFLOW_CLASS_END_USER, "live", True)

    for plumbing_id in ("pulse", "py-lint", "fleet_recompile_guard"):
        wf_class, prov, valid = classify_workflow(
            {"skill_id": plumbing_id, "provenance": "live", "success": True}
        )
        assert (wf_class, prov, valid) == (WORKFLOW_CLASS_PLUMBING, "live", True)

    tagged_plumbing = {
        "skill_id": "custom-check",
        "tags": ["ci", "plumbing"],
        "provenance": "live",
        "workflow_class": WORKFLOW_CLASS_END_USER,  # vanity override must not win
    }
    wf_class, _, valid = classify_workflow(tagged_plumbing)
    assert (wf_class, valid) == (WORKFLOW_CLASS_PLUMBING, True)

    synthetic = {
        "skill_id": "issue-and-link",
        "provenance": "synthetic_test",
        "workflow_class": WORKFLOW_CLASS_END_USER,  # vanity override must not win
    }
    wf_class, prov, valid = classify_workflow(synthetic)
    assert (wf_class, prov, valid) == (WORKFLOW_CLASS_SYNTHETIC, "synthetic_test", True)


def test_audit_receipt_log_separates_non_plumbing_savings_from_raw_ticks(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "receipts" / "exec_receipts.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "skill_id": "issue-and-link",
            "provenance": "live",
            "success": True,
            "baseline_tokens_saved": 600,
            "latency_saved_ms": 2500.0,
        },
        {
            "skill_id": "merge-closeout",
            "provenance": "user",
            "success": True,
            "baseline_tokens_saved": 400,
            "latency_saved_ms": 1500.0,
        },
        {
            "skill_id": "pulse",
            "provenance": "live",
            "success": True,
            "baseline_tokens_saved": 5000,
            "latency_saved_ms": 9000.0,
        },
        {
            "skill_id": "py-lint",
            "provenance": "live",
            "success": True,
            "baseline_tokens_saved": 3000,
            "latency_saved_ms": 6000.0,
        },
        {
            "skill_id": "fleet_recompile_guard",
            "provenance": "live",
            "success": True,
            "baseline_tokens_saved": 2000,
            "latency_saved_ms": 4000.0,
        },
        {
            "skill_id": "issue-and-link",
            "provenance": "synthetic_test",
            "success": True,
            "baseline_tokens_saved": 99999,
            "latency_saved_ms": 99999.0,
        },
        {
            "skill_id": "issue-and-link",
            "provenance": "forged_origin",
            "success": True,
            "baseline_tokens_saved": 12345,
            "latency_saved_ms": 12345.0,
        },
    ]
    log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report = audit_receipt_log(log_path, allow_estimate=False, require_provenance=True)
    # Raw audit records are never dropped
    assert report["total_receipts"] == 7
    assert report["passed_count"] == 6
    assert report["rejected_count"] == 1
    assert report["invalid_provenance_count"] == 1
    assert report["all_passed"] is False

    summary = report["non_plumbing_summary"]
    assert summary["end_user_receipt_count"] == 2
    assert summary["end_user_passed_count"] == 2
    assert summary["end_user_tokens_saved"] == 1000
    assert summary["end_user_latency_saved_ms"] == 4000.0
    assert summary["internal_plumbing_count"] == 3
    assert summary["internal_plumbing_tokens_saved"] == 10000
    assert summary["internal_plumbing_latency_saved_ms"] == 19000.0
    assert summary["synthetic_non_live_count"] == 2
    assert summary["synthetic_non_live_tokens_saved"] == 0
    assert summary["synthetic_non_live_latency_saved_ms"] == 0.0
    assert summary["raw_total_receipts"] == 7
    assert summary["raw_total_tokens_saved"] == 11000


@pytest.mark.parametrize(
    "bad_provenance",
    ["", "   ", "forged", "spoofed", "unknown", 123, None],
)
def test_receipt_gate_fails_closed_on_forged_or_blank_provenance(
    bad_provenance: object,
) -> None:
    receipt = {
        "skill_id": "issue-and-link",
        "provenance": bad_provenance,
        "success": True,
        "baseline_tokens_saved": 500,
        "latency_saved_ms": 1000.0,
    }
    verdict = evaluate_receipt_attribution(receipt, allow_estimate=False)
    assert verdict.passed is False
    assert verdict.reason == "invalid_or_missing_provenance"
    assert verdict.tokens_saved_est == 0
    assert verdict.latency_saved_ms == 0.0

    with pytest.raises(ReceiptAttributionError):
        enforce_receipt_attribution(receipt, strict=True)


def test_receipt_gate_fails_closed_on_missing_provenance_when_required() -> None:
    receipt = {
        "skill_id": "issue-and-link",
        "success": True,
        "baseline_tokens_saved": 500,
        "latency_saved_ms": 1000.0,
    }
    verdict = evaluate_receipt_attribution(
        receipt, allow_estimate=False, require_provenance=True
    )
    assert verdict.passed is False
    assert verdict.reason == "invalid_or_missing_provenance"

    # Legacy callers without require_provenance remain compatible
    legacy_verdict = evaluate_receipt_attribution(receipt, allow_estimate=False)
    assert legacy_verdict.passed is True


def test_telemetry_verifier_rejects_forged_missing_and_mismatched_provenance() -> None:
    forged = _ledger_entry(
        capability_id="issue-and-link",
        receipt_id="rcpt-forged",
        provenance="spoofed_live",
    )
    forged_report = verify_telemetry_record(forged, receipt=forged)
    assert forged_report["verdict"] == "rejected_invalid_accounting"
    assert forged_report["is_verified_effective"] is False
    assert any(f["code"] == "INVALID_PROVENANCE" for f in forged_report["findings"])

    missing = _ledger_entry(capability_id="issue-and-link", receipt_id="rcpt-missing")
    missing.pop("provenance")
    missing_report = verify_telemetry_record(missing, receipt=missing, require_provenance=True)
    assert missing_report["verdict"] == "rejected_invalid_accounting"
    assert any(f["code"] == "INVALID_PROVENANCE" for f in missing_report["findings"])

    live_record = _ledger_entry(
        capability_id="issue-and-link",
        receipt_id="rcpt-mismatch",
        provenance="live",
    )
    synth_receipt = _ledger_entry(
        capability_id="issue-and-link",
        receipt_id="rcpt-mismatch",
        provenance="synthetic_test",
    )
    mismatch_report = verify_telemetry_record(live_record, receipt=synth_receipt)
    assert mismatch_report["verdict"] == "rejected_invalid_accounting"
    assert any(f["code"] == "INVALID_PROVENANCE" for f in mismatch_report["findings"])


def test_verify_ledger_telemetry_emits_split_non_plumbing_summary_and_persists(
    tmp_path: Path,
) -> None:
    end_user_rec = _ledger_entry(
        capability_id="issue-and-link",
        receipt_id="rcpt-eu-1",
        provenance="live",
        tokens_saved=1000,
        baseline_latency_ms=4000.0,
        latency_ms=500.0,
        usd_saved=0.003,
    )
    plumbing_rec = _ledger_entry(
        capability_id="fleet_recompile_guard",
        receipt_id="rcpt-plumb-1",
        provenance="live",
        tokens_saved=4000,
        baseline_latency_ms=8500.0,
        latency_ms=500.0,
        usd_saved=0.012,
    )
    synthetic_rec = _ledger_entry(
        capability_id="issue-and-link",
        receipt_id="rcpt-synth-1",
        provenance="synthetic_test",
        tokens_saved=9000,
        baseline_latency_ms=10000.0,
        latency_ms=100.0,
        usd_saved=0.027,
    )

    report = verify_ledger_telemetry(
        [end_user_rec, plumbing_rec, synthetic_rec],
        [end_user_rec, plumbing_rec, synthetic_rec],
        require_provenance=True,
    )
    assert report["checked_records"] == 3
    nps = report["non_plumbing_summary"]
    assert report["summary"]["non_plumbing_summary"] == nps

    assert nps["end_user_record_count"] == 1
    assert nps["end_user_verified_effective_count"] == 1
    assert nps["end_user_tokens_saved"] == 1000.0
    assert nps["end_user_ms_saved"] == 3500.0
    assert nps["internal_plumbing_count"] == 1
    assert nps["internal_plumbing_verified_effective_count"] == 1
    assert nps["internal_plumbing_tokens_saved"] == 4000.0
    assert nps["synthetic_non_live_count"] == 1
    assert nps["synthetic_non_live_tokens_saved"] == 0.0
    assert nps["raw_verified_effective_count"] == 2
    assert nps["raw_tokens_saved"] == 5000.0

    # Persist real verified report to disk and verify round-trip
    out_path = tmp_path / "telemetry" / "non_plumbing_report.json"
    persist_verified_receipt(out_path, report)
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert loaded["non_plumbing_summary"]["end_user_tokens_saved"] == 1000.0
    assert loaded["non_plumbing_summary"]["internal_plumbing_tokens_saved"] == 4000.0
