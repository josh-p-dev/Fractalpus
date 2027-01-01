"""Tests for the Cross-OS Pure-Blood Native CLI Subcommand Parity Suite."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from fractalpus.native_cutover.cli_parity_suite import (
    CliExecutionResult,
    CliParityCase,
    compare_cli_json_payloads,
    default_cli_parity_cases,
    run_cli_parity_suite,
)
from fractalpus.native_cutover.native_benchmark_crucible import (
    run_native_benchmark_crucible,
)


def _matching_result(case: CliParityCase) -> CliExecutionResult:
    if not case.expect_json:
        return CliExecutionResult(
            exit_code=case.expected_exit_code,
            stdout="",
            stderr="unknown flag",
            duration_ms=1.5,
        )
    payload: dict[str, object] = {}
    for key in case.expected_json_keys:
        payload[key] = "ok"
    return CliExecutionResult(
        exit_code=case.expected_exit_code,
        stdout=json.dumps(payload),
        stderr="",
        duration_ms=2.0,
    )


def test_default_cli_parity_cases_cover_valid_and_invalid_contracts() -> None:
    cases = default_cli_parity_cases()
    assert len(cases) >= 4
    assert any(c.expected_exit_code == 0 and c.expected_json_keys for c in cases)
    assert any(c.expected_exit_code != 0 for c in cases)
    assert any(c.subcommand == "status" for c in cases)
    assert any(c.subcommand == "doctor" for c in cases)
    assert any(c.subcommand == "version" for c in cases)
    assert any(c.subcommand == "board" and c.expected_exit_code != 0 for c in cases)


def test_matching_native_and_python_pairs_pass_all_cases() -> None:
    receipt = run_cli_parity_suite(
        native_runner=_matching_result,
        python_runner=_matching_result,
    )
    assert receipt.all_parity_ok is True
    assert receipt.failed_cases == 0
    assert receipt.passed_cases == receipt.total_cases
    assert receipt.total_cases == len(default_cli_parity_cases())
    for case_receipt in receipt.case_receipts:
        assert case_receipt.parity_ok is True
        assert case_receipt.missing_json_keys == ()
        assert case_receipt.extra_json_keys == ()
        assert case_receipt.divergent_fields == ()
        assert case_receipt.error is None


def test_exit_code_mismatch_fails_closed_with_subcommand_name() -> None:
    case = CliParityCase(
        case_id="doctor_exit_mismatch",
        subcommand="doctor",
        args=("doctor", "--json"),
        expected_exit_code=0,
        expected_json_keys=("ok",),
        expect_json=True,
    )

    def python_runner(_case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(exit_code=0, stdout=json.dumps({"ok": True}), duration_ms=1.0)

    def native_runner(_case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(exit_code=3, stdout=json.dumps({"ok": True}), duration_ms=0.5)

    receipt = run_cli_parity_suite(native_runner, python_runner, cases=[case])
    assert receipt.all_parity_ok is False
    assert receipt.failed_cases == 1
    case_receipt = receipt.case_receipts[0]
    assert case_receipt.subcommand == "doctor"
    assert case_receipt.native_exit_code == 3
    assert case_receipt.python_exit_code == 0
    diff_fields = {d.field for d in case_receipt.divergent_fields}
    assert "native_exit_code" in diff_fields
    assert "exit_code" in diff_fields
    assert all(d.subcommand == "doctor" for d in case_receipt.divergent_fields)


def test_missing_json_key_fails_closed() -> None:
    case = CliParityCase(
        case_id="status_missing_key",
        subcommand="status",
        args=("status", "--json"),
        expected_exit_code=0,
        expected_json_keys=("status", "version"),
        expect_json=True,
    )

    def python_runner(_case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(
            exit_code=0,
            stdout=json.dumps({"status": "healthy", "version": "1.2.3"}),
        )

    def native_runner(_case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(
            exit_code=0,
            stdout=json.dumps({"status": "healthy"}),
        )

    receipt = run_cli_parity_suite(native_runner, python_runner, cases=[case])
    assert receipt.all_parity_ok is False
    case_receipt = receipt.case_receipts[0]
    assert case_receipt.subcommand == "status"
    assert "version" in case_receipt.missing_json_keys
    assert any(d.subcommand == "status" and d.field == "version" for d in case_receipt.divergent_fields)


def test_extra_json_key_fails_closed() -> None:
    case = CliParityCase(
        case_id="version_extra_key",
        subcommand="version",
        args=("version", "--json"),
        expected_exit_code=0,
        expected_json_keys=("version",),
        expect_json=True,
    )

    def python_runner(_case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(exit_code=0, stdout=json.dumps({"version": "1.0"}))

    def native_runner(_case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(
            exit_code=0,
            stdout=json.dumps({"version": "1.0", "unexpected": True}),
        )

    receipt = run_cli_parity_suite(native_runner, python_runner, cases=[case])
    assert receipt.all_parity_ok is False
    case_receipt = receipt.case_receipts[0]
    assert case_receipt.subcommand == "version"
    assert "unexpected" in case_receipt.extra_json_keys
    assert any(
        d.subcommand == "version" and d.field == "unexpected" for d in case_receipt.divergent_fields
    )


def test_compare_payloads_catches_nested_type_bool_int_and_list_length_divergence() -> None:
    missing, extra, diffs = compare_cli_json_payloads(
        subcommand="doctor",
        case_id="deep_check",
        python_payload={
            "ok": True,
            "meta": {"retries": 1, "active": True, "tags": ["a", "b"]},
        },
        native_payload={
            "ok": 1,
            "meta": {"retries": True, "active": True, "tags": ["a"]},
        },
        expected_keys=("ok", "meta"),
    )
    assert missing == ()
    assert extra == ()
    by_field = {d.field: d for d in diffs}
    assert "ok" in by_field
    assert "bool" in by_field["ok"].reason and "int" in by_field["ok"].reason
    assert "meta.retries" in by_field
    assert "meta.tags" in by_field
    assert "length" in by_field["meta.tags"].reason
    assert all(d.subcommand == "doctor" for d in diffs)


def test_missing_required_expected_key_fails_closed_even_when_both_omit() -> None:
    missing, extra, diffs = compare_cli_json_payloads(
        subcommand="status",
        case_id="both_omit",
        python_payload={"status": "ok"},
        native_payload={"status": "ok"},
        expected_keys=("status", "version"),
    )
    assert "version" in missing
    assert extra == ()
    assert any(
        d.subcommand == "status" and d.field == "version" and "both" in d.reason
        for d in diffs
    )


def test_invalid_and_non_dict_json_stdout_fail_closed() -> None:
    invalid_case = CliParityCase(
        case_id="invalid_json",
        subcommand="status",
        args=("status", "--json"),
        expected_exit_code=0,
        expect_json=True,
    )
    list_case = CliParityCase(
        case_id="non_dict_json",
        subcommand="doctor",
        args=("doctor", "--json"),
        expected_exit_code=0,
        expect_json=True,
    )

    def python_runner(case: CliParityCase) -> CliExecutionResult:
        return CliExecutionResult(exit_code=0, stdout=json.dumps({"ok": True}))

    def native_runner(case: CliParityCase) -> CliExecutionResult:
        if case.case_id == "invalid_json":
            return CliExecutionResult(exit_code=0, stdout="{not valid json")
        return CliExecutionResult(exit_code=0, stdout=json.dumps([1, 2, 3]))

    receipt = run_cli_parity_suite(native_runner, python_runner, cases=[invalid_case, list_case])
    assert receipt.all_parity_ok is False
    assert receipt.failed_cases == 2
    assert receipt.case_receipts[0].error is not None
    assert "status" in receipt.case_receipts[0].error
    assert receipt.case_receipts[1].error is not None
    assert "doctor" in receipt.case_receipts[1].error


def test_runner_exception_fails_closed_without_short_circuiting() -> None:
    first = CliParityCase(
        case_id="boom_case",
        subcommand="status",
        args=("status", "--json"),
        expected_exit_code=0,
        expected_json_keys=("status",),
        expect_json=True,
    )
    second = CliParityCase(
        case_id="ok_after_boom",
        subcommand="version",
        args=("version", "--json"),
        expected_exit_code=0,
        expected_json_keys=("version",),
        expect_json=True,
    )

    def python_runner(case: CliParityCase) -> CliExecutionResult:
        return _matching_result(case)

    def native_runner(case: CliParityCase) -> CliExecutionResult:
        if case.case_id == "boom_case":
            raise RuntimeError("native binary crashed")
        return _matching_result(case)

    receipt = run_cli_parity_suite(native_runner, python_runner, cases=[first, second])
    assert receipt.total_cases == 2
    assert receipt.failed_cases == 1
    assert receipt.passed_cases == 1
    assert receipt.all_parity_ok is False
    assert receipt.case_receipts[0].parity_ok is False
    assert receipt.case_receipts[0].error is not None
    assert "status" in receipt.case_receipts[0].error
    assert "native binary crashed" in receipt.case_receipts[0].error
    assert receipt.case_receipts[1].parity_ok is True


def test_receipt_json_is_bomless_utf8_with_utc_timestamp(tmp_path: Path) -> None:
    out_path = tmp_path / "cli_parity_receipt.json"
    receipt = run_cli_parity_suite(
        native_runner=_matching_result,
        python_runner=_matching_result,
        platform_name="test-os",
        output_path=out_path,
    )
    raw = out_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    parsed = json.loads(raw.decode("utf-8"))
    assert parsed["platform"] == "test-os"
    assert parsed["all_parity_ok"] is True
    ts = datetime.fromisoformat(parsed["timestamp_utc"])
    assert ts.tzinfo is not None
    assert receipt.to_json().endswith("\n")


def test_native_benchmark_crucible_embeds_optional_cli_parity_summary() -> None:
    cli_receipt = run_cli_parity_suite(
        native_runner=_matching_result,
        python_runner=_matching_result,
        platform_name="test-os",
    )
    bench_without = run_native_benchmark_crucible(
        workload_name="noop",
        native_runner=lambda i: i,
        python_runner=lambda i: i,
        iterations=3,
    )
    assert bench_without.cli_parity_summary is None
    assert bench_without.to_dict()["cli_parity_summary"] is None

    bench_with = run_native_benchmark_crucible(
        workload_name="noop",
        native_runner=lambda i: i,
        python_runner=lambda i: i,
        iterations=3,
        cli_parity_receipt=cli_receipt,
    )
    assert bench_with.cli_parity_summary is not None
    assert bench_with.cli_parity_summary["all_parity_ok"] is True
    assert bench_with.cli_parity_summary["total_cases"] == cli_receipt.total_cases
    parsed = json.loads(bench_with.to_json())
    assert parsed["cli_parity_summary"]["platform"] == "test-os"
    assert parsed["cli_parity_summary"]["failed_subcommands"] == []
