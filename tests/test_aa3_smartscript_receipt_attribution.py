"""Tests for SmartScript exec_receipts skill_id & non-zero savings attribution gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.smartscripts.receipt_attribution_gate import (
    DEFAULT_TOKENS_SAVED_PER_STEP,
    UNKNOWN_SKILL_ID_MARKERS,
    ReceiptAttributionError,
    audit_receipt_log,
    enforce_receipt_attribution,
    evaluate_receipt_attribution,
    resolve_canonical_skill_id,
)
from fractalpus.smartscripts.runtime import (
    SmartScriptExecutionReceipt,
    SmartScriptRuntime,
)


def _make_receipt(**overrides: object) -> SmartScriptExecutionReceipt:
    data: dict[str, object] = {
        "receipt_id": "rcpt-test-001",
        "skill_id": "retire-and-prune",
        "version": 1,
        "workflow_name": "Retire And Prune",
        "execution_mode": "smartscript",
        "success": True,
        "fallback_reason": None,
        "hit_or_miss": "hit",
        "tokens_used": 100,
        "baseline_tokens_saved": 0,
        "latency_ms": 250.0,
        "outputs": {},
        "step_outputs": [{"step_index": 0, "skipped": False, "exit_code": 0}],
        "timestamp_utc": "2027-01-01T00:00:00Z",
    }
    data.update(overrides)
    return SmartScriptExecutionReceipt(**data)  # type: ignore[arg-type]


@pytest.mark.parametrize("marker", sorted(UNKNOWN_SKILL_ID_MARKERS))
def test_unknown_skill_id_resolved_from_workflow_name(marker: str) -> None:
    receipt = _make_receipt(skill_id=marker, workflow_name="Fleet CI Unblock")
    skill_id, source = resolve_canonical_skill_id(receipt.skill_id, receipt=receipt)
    assert skill_id == "fleet-ci-unblock"
    assert source == "receipt.workflow_name"

    verdict = enforce_receipt_attribution(receipt, strict=True)
    assert verdict.passed is True
    assert verdict.verdict == "resolved"
    assert receipt.skill_id == "fleet-ci-unblock"


def test_unresolvable_unknown_skill_id_fails_closed() -> None:
    receipt = {"skill_id": "unknown", "workflow_name": "n/a", "success": True}
    with pytest.raises(ReceiptAttributionError) as exc_info:
        enforce_receipt_attribution(receipt, strict=True)
    assert exc_info.value.verdict.reason == "missing_or_unknown_skill_id"
    assert exc_info.value.verdict.passed is False


def test_live_receipt_with_measured_baseline_preserves_exact_savings() -> None:
    receipt = {
        "skill_id": "pre-pr-verify",
        "success": True,
        "dry_run": False,
        "tokens_used": 150,
        "measured_baseline_tokens": 900,
        "latency_ms": 400.0,
        "measured_baseline_latency": 2200.0,
        "step_outputs": [{"skipped": False}],
    }
    verdict = enforce_receipt_attribution(receipt, strict=True)
    assert verdict.passed is True
    assert verdict.savings_basis == "measured_baseline"
    assert verdict.tokens_saved_est == 750
    assert verdict.baseline_tokens_saved == 750
    assert verdict.latency_saved_ms == 1800.0
    assert receipt["tokens_saved_est"] == 750
    assert receipt["baseline_tokens_saved"] == 750
    assert receipt["latency_saved_ms"] == 1800.0


def test_live_receipt_without_baseline_gets_step_context_estimate() -> None:
    receipt = {
        "skill_id": "merge-closeout",
        "success": True,
        "dry_run": False,
        "tokens_used": 50,
        "latency_ms": 300.0,
        "step_outputs": [{"skipped": False}, {"skipped": False}, {"skipped": True}],
    }
    verdict = enforce_receipt_attribution(receipt, allow_estimate=True, strict=True)
    assert verdict.passed is True
    assert verdict.savings_basis == "step_context_estimate"
    assert verdict.executed_steps == 2
    assert verdict.tokens_saved_est == 2 * DEFAULT_TOKENS_SAVED_PER_STEP
    assert verdict.latency_saved_ms > 0.0


def test_live_receipt_zero_savings_rejected_when_estimate_disabled() -> None:
    receipt = {
        "skill_id": "merge-closeout",
        "success": True,
        "dry_run": False,
        "tokens_used": 50,
        "latency_ms": 300.0,
        "baseline_tokens_saved": 0,
        "tokens_saved_est": 0,
        "latency_saved_ms": 0.0,
    }
    verdict = evaluate_receipt_attribution(receipt, allow_estimate=False)
    assert verdict.passed is False
    assert verdict.reason == "zero_savings_on_live_execution"


def test_dry_run_receipt_allows_zero_savings() -> None:
    receipt = _make_receipt(
        execution_mode="dry_run",
        hit_or_miss="dry_run",
        baseline_tokens_saved=0,
    )
    verdict = evaluate_receipt_attribution(receipt, allow_estimate=False)
    assert verdict.passed is True
    assert verdict.is_live_effective is False
    assert verdict.tokens_saved_est == 0
    assert verdict.latency_saved_ms == 0.0
    assert verdict.savings_basis == "non_live_or_unsuccessful"


def test_runtime_record_receipt_blocks_unresolvable_and_resolves_recoverable(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "smartscripts"
    runtime = SmartScriptRuntime(store_dir=store_dir)

    unresolvable = _make_receipt(skill_id="unknown", workflow_name="unknown")
    with pytest.raises(ReceiptAttributionError):
        runtime._record_receipt(unresolvable)
    assert not runtime.receipt_log_path.exists()

    recoverable = _make_receipt(
        skill_id="unknown",
        workflow_name="Release Verify Upgrade",
        baseline_tokens_saved=0,
    )
    recorded = runtime._record_receipt(recoverable)
    assert recorded.skill_id == "release-verify-upgrade"
    assert recorded.baseline_tokens_saved > 0
    assert getattr(recorded, "tokens_saved_est", 0) > 0
    assert runtime._last_attribution_verdict is not None
    assert runtime._last_attribution_verdict["passed"] is True
    assert runtime._last_attribution_verdict["skill_id"] == "release-verify-upgrade"
    assert runtime._last_attribution_verdict["verdict"] in {"accepted", "resolved"}
    assert runtime.receipt_log_path.exists()


def test_audit_receipt_log_and_runtime_helper_flag_bad_rows(tmp_path: Path) -> None:
    log_path = tmp_path / "exec_receipts.jsonl"
    rows = [
        {
            "skill_id": "pre-pr-verify",
            "success": True,
            "dry_run": False,
            "baseline_tokens_saved": 240,
            "latency_saved_ms": 1200.0,
        },
        {
            "skill_id": "unknown",
            "workflow_name": "unknown",
            "success": True,
            "dry_run": False,
        },
        {
            "skill_id": "ci-unblock",
            "success": True,
            "dry_run": False,
            "baseline_tokens_saved": 0,
            "latency_saved_ms": 0.0,
        },
    ]
    log_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report = audit_receipt_log(log_path, allow_estimate=False)
    assert report["total_receipts"] == 3
    assert report["passed_count"] == 1
    assert report["rejected_count"] == 2
    assert report["unknown_skill_id_count"] == 1
    assert report["zero_savings_live_count"] == 1
    assert report["all_passed"] is False
    assert report["total_tokens_saved"] == 240

    runtime = SmartScriptRuntime(store_dir=tmp_path / "smartscripts", receipt_log_path=log_path)
    runtime_report = runtime.audit_receipt_attribution(allow_estimate=False)
    assert runtime_report == report
