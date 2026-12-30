"""Behavioral tests for P59.4 Sovereign Subtractive Parity & Cross-Harness Telemetry."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from fractalpus.sovereign.blood_subtractive_parity_gate import (
    RUNTIME_PARITY_SCHEMA_VERSION,
    SCHEMA_VERSION,
    BloodParityCutoverDeclaration,
    PythonDiffStat,
    SubtractiveBenchmarkCase,
    diff_parity_values,
    evaluate_premeasured_subtractive_parity,
    evaluate_subtractive_parity,
    verify_pure_blood_subtractive_parity,
)
from fractalpus.sovereign.harness_adapter import (
    record_parity_gate_telemetry,
    route_and_normalize_telemetry,
)
from fractalpus.sovereign.harness_telemetry import (
    NORMALIZED_TELEMETRY_SCHEMA_VERSION,
    HarnessTelemetryLogger,
    canonicalize_harness_id,
    normalize_harness_telemetry_payload,
)
from fractalpus.sovereign.yin_yang_portal import REDACTED_SECRET_TOKEN


def test_diff_parity_values_exact_match_returns_empty() -> None:
    payload = {
        "status": "ok",
        "counts": [1, 2, 3],
        "nested": {"flag": True, "score": 0.95},
    }
    assert diff_parity_values(payload, payload, case_id="exact_case") == ()


def test_diff_parity_values_reports_nested_dict_list_and_scalar_mismatches() -> None:
    expected = {
        "alpha": 1,
        "missing_in_blood": "present",
        "items": [10, {"flag": True}],
    }
    actual = {
        "alpha": 2,
        "extra_in_blood": "unexpected",
        "items": [10, {"flag": 1}, 99],
    }

    mismatches = diff_parity_values(expected, actual, case_id="nested_diff")
    by_path = {m.field_path: m for m in mismatches}

    assert "$.alpha" in by_path
    assert by_path["$.alpha"].expected_python_value == 1
    assert by_path["$.alpha"].actual_blood_value == 2

    assert "$.missing_in_blood" in by_path
    assert "Missing key" in by_path["$.missing_in_blood"].message

    assert "$.extra_in_blood" in by_path
    assert "Unexpected key" in by_path["$.extra_in_blood"].message

    assert "$.items" in by_path
    assert "Sequence length mismatch" in by_path["$.items"].message

    assert "$.items[1].flag" in by_path
    assert by_path["$.items[1].flag"].expected_python_value is True
    assert by_path["$.items[1].flag"].actual_blood_value == 1

    as_dict = by_path["$.alpha"].to_dict()
    assert as_dict["case_id"] == "nested_diff"
    assert as_dict["field_path"] == "$.alpha"


def test_evaluate_premeasured_subtractive_parity_faster_blood_passes() -> None:
    samples = [
        {
            "case_id": "route_lookup",
            "blood_output": {"route": "s0", "ok": True},
            "python_output": {"route": "s0", "ok": True},
            "blood_latency_ms": 2.0,
            "python_latency_ms": 10.0,
        },
        {
            "case_id": "hash_seal",
            "blood_output": ["a", "b"],
            "python_output": ["a", "b"],
            "blood_latency_ms": 1.0,
            "python_latency_ms": 5.0,
        },
    ]

    receipt_a = evaluate_premeasured_subtractive_parity(samples)
    receipt_b = evaluate_premeasured_subtractive_parity(samples)

    assert receipt_a.schema_version == RUNTIME_PARITY_SCHEMA_VERSION
    assert receipt_a.passed is True
    assert receipt_a.verdict == "PASS"
    assert receipt_a.cases_checked == 2
    assert receipt_a.cases_passed == 2
    assert receipt_a.exact_parity_all is True
    assert receipt_a.total_blood_latency_ms == pytest.approx(3.0)
    assert receipt_a.total_python_latency_ms == pytest.approx(15.0)
    assert receipt_a.total_latency_delta_ms == pytest.approx(-12.0)
    assert receipt_a.overall_overhead_reduction_pct == pytest.approx(80.0)
    assert receipt_a.results[0].speedup_ratio == pytest.approx(5.0)
    assert receipt_a.receipt_sha256 == receipt_b.receipt_sha256
    assert len(receipt_a.receipt_sha256) == 64


def test_evaluate_premeasured_subtractive_parity_slower_blood_respects_flag() -> None:
    samples = [
        {
            "case_id": "slower_case",
            "blood_output": {"value": 42},
            "python_output": {"value": 42},
            "blood_latency_ms": 12.0,
            "python_latency_ms": 10.0,
        }
    ]

    strict_receipt = evaluate_premeasured_subtractive_parity(
        samples,
        require_latency_reduction=True,
    )
    assert strict_receipt.passed is False
    assert strict_receipt.verdict == "FAIL"
    assert strict_receipt.exact_parity_all is True
    assert strict_receipt.cases_passed == 0
    assert strict_receipt.total_latency_delta_ms == pytest.approx(2.0)
    assert strict_receipt.overall_overhead_reduction_pct == pytest.approx(-20.0)

    relaxed_receipt = evaluate_premeasured_subtractive_parity(
        samples,
        require_latency_reduction=False,
    )
    assert relaxed_receipt.passed is True
    assert relaxed_receipt.verdict == "PASS"
    assert relaxed_receipt.cases_passed == 1


def test_evaluate_premeasured_subtractive_parity_fails_on_output_mismatch_or_empty() -> None:
    mismatch_receipt = evaluate_premeasured_subtractive_parity(
        [
            {
                "case_id": "divergent",
                "blood_output": {"result": "blood"},
                "python_output": {"result": "python"},
                "blood_latency_ms": 1.0,
                "python_latency_ms": 10.0,
            }
        ],
        require_latency_reduction=False,
    )
    assert mismatch_receipt.passed is False
    assert mismatch_receipt.verdict == "FAIL"
    assert mismatch_receipt.exact_parity_all is False
    assert len(mismatch_receipt.mismatches) == 1
    assert mismatch_receipt.mismatches[0].field_path == "$.result"

    empty_receipt = evaluate_premeasured_subtractive_parity([])
    assert empty_receipt.passed is False
    assert empty_receipt.verdict == "FAIL"
    assert empty_receipt.cases_checked == 0


def test_verify_pure_blood_subtractive_parity_live_execution() -> None:
    def fast_blood() -> dict[str, object]:
        return {"ok": True, "items": [1, 2, 3]}

    def slow_python() -> dict[str, object]:
        time.sleep(0.015)
        return {"ok": True, "items": [1, 2, 3]}

    case = SubtractiveBenchmarkCase(
        case_id="live_speedup",
        blood_fn=fast_blood,
        python_fn=slow_python,
        iterations=2,
    )
    receipt = verify_pure_blood_subtractive_parity([case], require_latency_reduction=True)

    assert receipt.passed is True
    assert receipt.verdict == "PASS"
    assert receipt.exact_parity_all is True
    assert receipt.total_blood_latency_ms < receipt.total_python_latency_ms
    assert receipt.total_latency_delta_ms < 0.0
    assert receipt.overall_overhead_reduction_pct > 0.0


def test_evaluate_subtractive_parity_git_cutover_contract_preserved() -> None:
    decl = BloodParityCutoverDeclaration(
        crate_name="blood-router",
        blood_paths=("crates/blood-router/src/lib.rs",),
        superseded_python_paths=("fractalpus/legacy_router.py",),
    )

    pass_receipt = evaluate_subtractive_parity(
        [decl],
        [
            PythonDiffStat(
                path="fractalpus/legacy_router.py",
                added_loc=0,
                deleted_loc=120,
                status="deleted",
            )
        ],
    )
    assert pass_receipt.schema_version == SCHEMA_VERSION
    assert pass_receipt.passed is True
    assert pass_receipt.verdict == "PASS"
    assert pass_receipt.superseded_modules_deleted == ("fractalpus/legacy_router.py",)
    assert pass_receipt.net_python_loc_delta == -120

    bloat_receipt = evaluate_subtractive_parity(
        [decl],
        [
            PythonDiffStat(
                path="fractalpus/legacy_router.py",
                added_loc=40,
                deleted_loc=10,
                status="modified",
            )
        ],
    )
    assert bloat_receipt.passed is False
    assert bloat_receipt.verdict == "FAIL"
    violation_codes = {v.code for v in bloat_receipt.violations}
    assert "ADDITIVE_BLOAT_NET_PYTHON_GROWTH" in violation_codes
    assert "PR_NET_PYTHON_LOC_NOT_NEGATIVE" in violation_codes

    facade_decl = BloodParityCutoverDeclaration(
        crate_name="blood-facade",
        blood_paths=("crates/blood-facade/src/lib.rs",),
        superseded_python_paths=("fractalpus/thin_facade.py",),
        facade_mode=True,
        max_facade_loc=40,
    )
    facade_pass = evaluate_subtractive_parity(
        [facade_decl],
        [
            PythonDiffStat(
                path="fractalpus/thin_facade.py",
                added_loc=10,
                deleted_loc=90,
                status="modified",
                remaining_loc=25,
            )
        ],
    )
    assert facade_pass.passed is True
    assert facade_pass.superseded_modules_thinned == ("fractalpus/thin_facade.py",)

    na_receipt = evaluate_subtractive_parity([], [])
    assert na_receipt.passed is True
    assert na_receipt.verdict == "NOT_APPLICABLE"


def test_cross_harness_telemetry_normalization_and_redaction() -> None:
    assert canonicalize_harness_id("AG") == "antigravity"
    assert canonicalize_harness_id("codex") == "codex_cli"
    assert canonicalize_harness_id("claude") == "claude_code"
    assert canonicalize_harness_id("standalone") == "sovereign_standalone"

    ag_record = normalize_harness_telemetry_payload(
        {
            "substrate_id": "antigravity",
            "event_type": "dispatch_success",
            "latency_ms": 14.5,
            "ok": True,
            "reason": "completed",
            "timestamp_utc": "2026-01-01T00:00:00Z",
            "metadata": {"api_key": "placeholder-secret-value", "lane": "s0"},
        }
    )
    assert ag_record.schema_version == NORMALIZED_TELEMETRY_SCHEMA_VERSION
    assert ag_record.harness_id == "antigravity"
    assert ag_record.source_format == "antigravity"
    assert ag_record.metadata["api_key"] == REDACTED_SECRET_TOKEN
    assert ag_record.metadata["lane"] == "s0"

    ag_record_later = normalize_harness_telemetry_payload(
        {
            "substrate_id": "antigravity",
            "event_type": "dispatch_success",
            "latency_ms": 14.5,
            "ok": True,
            "reason": "completed",
            "timestamp_utc": "2026-01-02T00:00:00Z",
            "metadata": {"api_key": "placeholder-secret-value", "lane": "s0"},
        }
    )
    assert ag_record.receipt_sha256 == ag_record_later.receipt_sha256

    codex_record = normalize_harness_telemetry_payload(
        {
            "provider": "codex",
            "event": "complete",
            "duration_ms": 32.0,
            "exit_code": 0,
            "details": {"password": "placeholder-password", "step": "verify"},
        }
    )
    assert codex_record.harness_id == "codex_cli"
    assert codex_record.source_format == "codex_cli"
    assert codex_record.event_type == "dispatch_success"
    assert codex_record.ok is True
    assert codex_record.latency_ms == pytest.approx(32.0)
    assert codex_record.metadata["password"] == REDACTED_SECRET_TOKEN

    claude_record = normalize_harness_telemetry_payload(
        {
            "client": "claude",
            "hook_event": "PostToolUse",
            "duration_s": 0.25,
            "status": "ok",
            "summary": "tool finished",
            "extra": {"authorization": "placeholder-auth-header"},
        }
    )
    assert claude_record.harness_id == "claude_code"
    assert claude_record.source_format == "claude_code"
    assert claude_record.event_type == "dispatch_success"
    assert claude_record.latency_ms == pytest.approx(250.0)
    assert claude_record.metadata["authorization"] == REDACTED_SECRET_TOKEN

    standalone_record = normalize_harness_telemetry_payload(
        {
            "event_type": "probe",
            "latency_ms": 5.0,
            "ok": True,
        }
    )
    assert standalone_record.harness_id == "sovereign_standalone"
    assert standalone_record.event_type == "probe"

    parity_receipt = evaluate_premeasured_subtractive_parity(
        [
            {
                "case_id": "parity_telemetry_case",
                "blood_output": [1, 2],
                "python_output": [1, 2],
                "blood_latency_ms": 3.5,
                "python_latency_ms": 14.0,
            }
        ]
    )
    parity_record = normalize_harness_telemetry_payload(
        parity_receipt.to_dict(),
        default_harness_id="sovereign",
    )
    assert parity_record.harness_id == "sovereign_standalone"
    assert parity_record.source_format == "parity_gate"
    assert parity_record.event_type == "parity_gate"
    assert parity_record.ok is True
    assert parity_record.latency_ms == pytest.approx(3.5)


def test_adapter_routing_and_parity_gate_telemetry_persistence(tmp_path: Path) -> None:
    log_path = tmp_path / "harness_telemetry.jsonl"
    logger = HarnessTelemetryLogger(path=log_path)

    r1 = route_and_normalize_telemetry(
        {
            "provider": "codex",
            "event": "complete",
            "duration_ms": 20.0,
            "exit_code": 0,
            "details": {"private_key": "placeholder-private-key"},
        },
        logger=logger,
    )
    r2 = route_and_normalize_telemetry(
        {
            "client": "claude",
            "hook_event": "PostToolUse",
            "duration_s": 0.04,
            "status": "ok",
        },
        logger=logger,
    )
    parity_receipt = evaluate_premeasured_subtractive_parity(
        [
            {
                "case_id": "persisted_case",
                "blood_output": {"ok": True},
                "python_output": {"ok": True},
                "blood_latency_ms": 4.0,
                "python_latency_ms": 16.0,
            }
        ]
    )
    r3 = record_parity_gate_telemetry(
        parity_receipt,
        harness_id="antigravity",
        logger=logger,
    )

    assert r1.harness_id == "codex_cli"
    assert r2.harness_id == "claude_code"
    assert r3.harness_id == "antigravity"
    assert r3.event_type == "parity_gate"

    events = logger.read_events()
    assert len(events) == 3
    assert events[0].metadata["private_key"] == REDACTED_SECRET_TOKEN
    assert "placeholder-private-key" not in log_path.read_text(encoding="utf-8")

    summary = logger.summarize()
    assert summary["total_events"] == 3
    assert summary["success_rate"] == pytest.approx(1.0)
    assert set(summary["by_substrate"].keys()) == {"codex_cli", "claude_code", "antigravity"}
    assert summary["p50_latency_ms"] == pytest.approx(20.0)
    assert summary["p95_latency_ms"] >= summary["p50_latency_ms"]

    with pytest.raises(TypeError):
        record_parity_gate_telemetry("not-a-receipt")
