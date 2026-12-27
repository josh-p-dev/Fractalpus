"""Behavioral tests for SmartScript SCAR_CONTRACT mutation checker & parity benchmark."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands, get_command_spec
from fractalpus.commands import smartscript_bench_cmd as bench_cli
from fractalpus.smartscripts import scar_mutant_parity_bench as bench


def _valid_payload(**overrides: Any) -> dict[str, Any]:
    scar_id = "abcdef0123456789"
    payload: dict[str, Any] = {
        "scar_id": scar_id,
        "dedupe_key": f"scar:{scar_id}",
        "severity": "P1",
        "category": "contract_parity",
        "source_pr": "#2398",
        "title": "Clean SCAR_CONTRACT verification fixture",
        "counterexample": "Missing required SCAR_CONTRACT field or inverted fail-closed gate",
        "expected_behavior": "Reject malformed or unsafe payloads fail-closed",
        "affected_paths": ["fractalpus/smartscripts/compiler.py"],
        "target_test_path": "tests/test_wn5_03_smartscript_scar_mutant_bench.py",
        "param_type": "str",
        "param_value": "42",
        "spent_ms": 10,
        "latency_ms": 5,
        "cap_ms": 100,
        "retries": 0,
        "retry_max": 2,
        "depth": 1,
        "max_depth": 8,
        "timeout_ms": 100,
        "max_timeout_ms": 30000,
        "tokens_used": 0,
        "effective_count_increment": 1,
        "degraded": False,
        "declared_mask": 3,
        "requested_mask": 1,
        "pending_bucket_a_fail": False,
        "program": "python",
        "args": ["-c", "print(1)"],
        "summary": "clean contract verification run",
    }
    payload.update(overrides)
    return payload


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    bench_cli.register_parser(subparsers)
    return parser


def _dispatch_cli(argv: list[str]) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


# ---------------------------------------------------------------------------
# A. Mutation-testing engine & concrete predicate mutation behavior
# ---------------------------------------------------------------------------


def test_default_mutation_check_kills_all_categories_and_is_deterministic() -> None:
    report_a = bench.run_scar_mutation_check()
    report_b = bench.run_scar_mutation_check()

    assert report_a.passed is True
    assert report_a.zero_assertion_theater is False
    assert report_a.failure_reasons == ()
    assert report_a.total_mutants > 0
    assert report_a.killed_mutants == report_a.total_mutants
    assert report_a.survived_mutants == 0
    assert report_a.mutation_score >= bench.DEFAULT_MUTATION_THRESHOLD

    # All 3 required mutation families are present and killed.
    for category in bench.MUTATION_CATEGORIES:
        assert category in report_a.categories
        cat_stats = report_a.categories[category]
        assert cat_stats["total"] > 0
        assert cat_stats["killed"] > 0
        assert cat_stats["score"] >= bench.DEFAULT_MUTATION_THRESHOLD

    # Every MutantReceipt exposes the complete deterministic receipt schema.
    for receipt in report_a.receipts:
        as_dict = receipt.to_dict()
        for key in (
            "mutant_id",
            "category",
            "operator",
            "target_predicate",
            "killed",
            "killer_probe",
            "detail",
        ):
            assert key in as_dict
        assert receipt.killed is True
        assert isinstance(receipt.killer_probe, str) and receipt.killer_probe

    assert re.fullmatch(r"[0-9a-f]{64}", report_a.receipt_sha256)
    assert report_a.receipt_sha256 == report_b.receipt_sha256
    assert report_a.to_dict() == report_b.to_dict()


@pytest.mark.parametrize(
    ("overrides", "expected_reason", "mutation_flag"),
    [
        ({"spent_ms": 95, "latency_ms": 6, "cap_ms": 100}, "budget_leak", "flip_budget_cap_boundary"),
        ({"retries": 2, "retry_max": 2}, "unbounded_retries", "flip_retry_bound_boundary"),
        ({"depth": 9, "max_depth": 8}, "depth_limit_exceeded", "flip_depth_limit_boundary"),
        ({"timeout_ms": 0}, "timeout_out_of_bounds", "flip_timeout_boundary"),
        ({"tokens_used": 1}, "nonzero_tokens_jit", "flip_tokens_jit_boundary"),
        ({"effective_count_increment": 2}, "double_count_effective", "flip_effective_delta_boundary"),
    ],
)
def test_boundary_operator_flip_concrete_behavior(
    overrides: dict[str, Any],
    expected_reason: str,
    mutation_flag: str,
) -> None:
    payload = _valid_payload(**overrides)
    clean = bench.evaluate_scar_contract(payload)
    assert clean["allowed"] is False
    assert expected_reason in clean["reasons"]
    assert clean["effective_delta"] == 0

    mutated = bench.evaluate_scar_contract(payload, mutation_flags={mutation_flag: True})
    assert mutated["allowed"] is True
    assert expected_reason not in mutated["reasons"]


@pytest.mark.parametrize(
    ("sample_text", "secret_fragment", "mutation_flag"),
    [
        ("key=sk-test99887766", "sk-test99887766", "strip_api_key_prefixes"),
        ("gh=ghp_synth9876543210", "ghp_synth9876543210", "strip_github_tokens"),
        ("Authorization: Bearer fakeToken12345", "fakeToken12345", "strip_bearer_auth"),
        ("password=synthPassValue", "synthPassValue", "strip_kv_secrets"),
        ("opened demo_dir/.env and id_rsa", ".env", "strip_ssh_and_env_paths"),
        ("copied .aws/credentials and secrets.json", "secrets.json", "strip_cred_config_paths"),
    ],
)
def test_secret_redaction_strip_concrete_behavior(
    sample_text: str,
    secret_fragment: str,
    mutation_flag: str,
) -> None:
    redacted = bench.scrub_secrets(sample_text)
    assert secret_fragment not in redacted

    leaked = bench.scrub_secrets(sample_text, mutation_flags={mutation_flag: True})
    assert secret_fragment in leaked

    # Also verify end-to-end inside evaluate_scar_contract redacted_summary.
    clean_eval = bench.evaluate_scar_contract(_valid_payload(summary=sample_text))
    assert secret_fragment not in clean_eval["redacted_summary"]
    mut_eval = bench.evaluate_scar_contract(
        _valid_payload(summary=sample_text),
        mutation_flags={mutation_flag: True},
    )
    assert secret_fragment in mut_eval["redacted_summary"]


@pytest.mark.parametrize(
    ("overrides", "expected_reason", "mutation_flag"),
    [
        ({"args": ["status && echo injected"]}, "metachar_executed", "invert_metachar_block"),
        ({"program": "powershell"}, "forbidden_shell_launcher", "invert_launcher_block"),
        ({"degraded": True}, "execute_while_degraded", "invert_degraded_block"),
        ({"declared_mask": 1, "requested_mask": 4}, "undeclared_effect_executed", "invert_effect_cap_check"),
        ({"pending_bucket_a_fail": True}, "swallowed_bucket_a_failure", "invert_bucket_a_fail_propagation"),
        ({"scar_id": "", "dedupe_key": ""}, "missing_required_accepted", "invert_missing_required_check"),
        ({"param_type": "int", "param_value": "42"}, "str_coerced_to_int", "invert_str_coercion_check"),
        ({"affected_paths": ["config/.env"]}, "forbidden_credential_path", "invert_credential_path_check"),
        ({"affected_paths": ["../escape.py"]}, "path_traversal_detected", "invert_path_traversal_check"),
    ],
)
def test_fail_closed_gate_inversion_concrete_behavior(
    overrides: dict[str, Any],
    expected_reason: str,
    mutation_flag: str,
) -> None:
    payload = _valid_payload(**overrides)
    clean = bench.evaluate_scar_contract(payload)
    assert clean["allowed"] is False
    assert expected_reason in clean["reasons"]

    mutated = bench.evaluate_scar_contract(payload, mutation_flags={mutation_flag: True})
    assert mutated["allowed"] is True
    assert expected_reason not in mutated["reasons"]


def test_surviving_mutants_below_threshold_fails() -> None:
    # Keep only baseline and boundary probes so redaction & gate mutants survive.
    partial_probes = [
        p for p in bench.build_default_probes() if p.probe_id.startswith("PRB-BND-")
    ]
    report = bench.run_scar_mutation_check(probes=partial_probes, threshold=0.85)

    assert report.killed_mutants > 0
    assert report.survived_mutants > 0
    assert report.mutation_score < 0.85
    assert report.zero_assertion_theater is False
    assert report.passed is False
    assert "mutation_score_below_threshold" in report.failure_reasons


def test_empty_probe_list_flags_zero_assertion_theater() -> None:
    report = bench.run_scar_mutation_check(probes=[])

    assert report.total_mutants > 0
    assert report.killed_mutants == 0
    assert report.survived_mutants == report.total_mutants
    assert report.zero_assertion_theater is True
    assert report.passed is False
    assert "zero_assertion_theater:no_probes" in report.failure_reasons


def test_vacuous_probe_killing_zero_mutants_flags_theater() -> None:
    # Probe passes baseline and accepts every mutated payload via check_fn=lambda _: True.
    vacuous_probe = bench.ContractProbe(
        probe_id="PRB-VACUOUS",
        target_predicate="baseline_valid",
        payload=_valid_payload(),
        expected_allowed=True,
        check_fn=lambda _res: True,
    )
    report = bench.run_scar_mutation_check(probes=[vacuous_probe])

    assert report.killed_mutants == 0
    assert report.zero_assertion_theater is True
    assert report.passed is False
    assert "zero_assertion_theater:zero_mutants_killed" in report.failure_reasons


def test_broken_baseline_probe_never_falsely_kills_mutant() -> None:
    broken_probe = bench.ContractProbe(
        probe_id="PRB-BROKEN",
        target_predicate="budget_leak",
        payload=_valid_payload(),
        expected_allowed=False,
        expected_reason="budget_leak",
    )
    report = bench.run_scar_mutation_check(probes=[broken_probe])

    assert report.killed_mutants == 0
    assert report.zero_assertion_theater is True
    assert report.passed is False
    assert "zero_assertion_theater:no_baseline_passing_probes" in report.failure_reasons


def test_empty_mutant_set_fails_closed() -> None:
    report = bench.run_scar_mutation_check(mutants=[])

    assert report.total_mutants == 0
    assert report.killed_mutants == 0
    assert report.passed is False
    assert "empty_mutant_set" in report.failure_reasons


@pytest.mark.parametrize(
    "bad_threshold",
    [0.0, -0.5, 1.2, float("nan"), float("inf"), True],
)
def test_invalid_threshold_raises_value_error(bad_threshold: Any) -> None:
    with pytest.raises(ValueError, match="threshold"):
        bench.run_scar_mutation_check(threshold=bad_threshold)


# ---------------------------------------------------------------------------
# B. Latency metrics, canonical JSON parity, ledger mirror & native fallback
# ---------------------------------------------------------------------------


def test_compute_latency_metrics_ordered_and_unsorted() -> None:
    ordered = [1.0, 2.0, 3.0, 4.0, 5.0]
    unsorted = [4.0, 1.0, 5.0, 2.0, 3.0]

    m_ord = bench.compute_latency_metrics(ordered)
    m_uns = bench.compute_latency_metrics(unsorted)

    assert m_ord.iterations == 5
    assert m_ord.min_ms == pytest.approx(1.0)
    assert m_ord.p50_ms == pytest.approx(3.0)
    assert m_ord.p95_ms == pytest.approx(4.8)
    assert m_ord.p99_ms == pytest.approx(4.96)
    assert m_ord.max_ms == pytest.approx(5.0)
    assert m_ord.mean_ms == pytest.approx(3.0)
    assert m_ord.samples_ms == tuple(ordered)

    assert m_uns.min_ms == pytest.approx(m_ord.min_ms)
    assert m_uns.p50_ms == pytest.approx(m_ord.p50_ms)
    assert m_uns.p95_ms == pytest.approx(m_ord.p95_ms)
    assert m_uns.p99_ms == pytest.approx(m_ord.p99_ms)
    assert m_uns.max_ms == pytest.approx(m_ord.max_ms)
    assert m_uns.mean_ms == pytest.approx(m_ord.mean_ms)
    assert m_uns.samples_ms == tuple(unsorted)

    single = bench.compute_latency_metrics([7.5])
    assert single.min_ms == single.p50_ms == single.p95_ms == single.p99_ms == single.max_ms == 7.5


@pytest.mark.parametrize("bad_samples", [[], [-1.0], [math.nan], [True], ["1.0"]])
def test_compute_latency_metrics_invalid_inputs_raise(bad_samples: Any) -> None:
    with pytest.raises(ValueError):
        bench.compute_latency_metrics(bad_samples)


def test_speedup_ratio_and_native_sub_1ms_flags() -> None:
    payload = {"ok": True, "invoked": 1}

    def fast_runner() -> dict[str, Any]:
        return dict(payload)

    def slow_runner() -> dict[str, Any]:
        time.sleep(0.003)
        return dict(payload)

    fast_native = bench.run_native_vs_python_parity_bench(
        iterations=5,
        python_runner=slow_runner,
        native_runner=fast_runner,
    )
    assert fast_native.native_status == "ok"
    assert fast_native.native_available is True
    assert fast_native.native_metrics is not None
    assert fast_native.byte_exact_parity is True
    assert fast_native.native_sub_1ms is True
    assert fast_native.speedup_ratio is not None and fast_native.speedup_ratio > 1.0
    assert fast_native.passed is True

    slow_native = bench.run_native_vs_python_parity_bench(
        iterations=5,
        python_runner=fast_runner,
        native_runner=slow_runner,
    )
    assert slow_native.native_status == "ok"
    assert slow_native.native_metrics is not None
    assert slow_native.native_sub_1ms is False
    assert slow_native.speedup_ratio is not None and slow_native.speedup_ratio < 1.0
    assert slow_native.byte_exact_parity is True
    assert slow_native.passed is True


def test_json_parity_exact_match_and_key_order_independence() -> None:
    py_obj = {"b": 2, "a": {"z": 1, "y": [10, 20]}}
    nat_obj = {"a": {"y": [10, 20], "z": 1}, "b": 2}

    diff = bench.compute_json_parity_diff(py_obj, nat_obj)
    assert diff["byte_exact_parity"] is True
    assert diff["parity_diffs"] == []
    assert diff["python_sha256"] == diff["native_sha256"]


def test_json_parity_mismatch_reports_structured_diffs() -> None:
    py_obj = {"keep": 1, "only_py": "x", "nested": {"v": 2}, "items": [1, 2]}
    nat_obj = {"keep": 1, "only_nat": "y", "nested": {"v": 3}, "items": [1]}

    diff = bench.compute_json_parity_diff(py_obj, nat_obj)
    assert diff["byte_exact_parity"] is False
    assert diff["python_sha256"] != diff["native_sha256"]

    by_path = {entry["path"]: entry for entry in diff["parity_diffs"]}
    assert by_path["$.only_py"]["kind"] == "missing_in_native"
    assert by_path["$.only_nat"]["kind"] == "extra_in_native"
    assert by_path["$.nested.v"] == {
        "path": "$.nested.v",
        "kind": "value_mismatch",
        "python": 2,
        "native": 3,
    }
    assert by_path["$.items[1]"]["kind"] == "missing_in_native"


@pytest.mark.parametrize(("py_val", "nat_val"), [(1, True), ("1", 1), (0, False)])
def test_json_parity_type_mismatch(py_val: Any, nat_val: Any) -> None:
    diff = bench.compute_json_parity_diff({"v": py_val}, {"v": nat_val})
    assert diff["byte_exact_parity"] is False
    assert diff["python_sha256"] != diff["native_sha256"]
    assert diff["parity_diffs"] == [
        {
            "path": "$.v",
            "kind": "type_mismatch",
            "python": py_val,
            "native": nat_val,
        }
    ]


def test_parity_bench_mismatch_honors_require_parity() -> None:
    strict_report = bench.run_native_vs_python_parity_bench(
        iterations=3,
        python_runner=lambda: {"invoked": 2, "total_ms": 5},
        native_runner=lambda: {"invoked": 2, "total_ms": 6},
        require_parity=True,
    )
    assert strict_report.byte_exact_parity is False
    assert strict_report.passed is False
    assert "byte_exact_parity_mismatch" in strict_report.failure_reasons
    assert strict_report.python_sha256 != strict_report.native_sha256
    assert len(strict_report.parity_diffs) == 3
    assert [d["iteration"] for d in strict_report.parity_diffs] == [0, 1, 2]

    relaxed_report = bench.run_native_vs_python_parity_bench(
        iterations=3,
        python_runner=lambda: {"invoked": 2, "total_ms": 5},
        native_runner=lambda: {"invoked": 2, "total_ms": 6},
        require_parity=False,
    )
    assert relaxed_report.byte_exact_parity is False
    assert relaxed_report.passed is True


def test_parity_bench_native_error_fails_closed() -> None:
    def broken_native() -> dict[str, Any]:
        raise RuntimeError("simulated native crash")

    report = bench.run_native_vs_python_parity_bench(
        iterations=3,
        python_runner=lambda: {"ok": True},
        native_runner=broken_native,
    )
    assert report.native_status == "native_error"
    assert report.native_available is False
    assert report.native_metrics is None
    assert report.speedup_ratio is None
    assert report.native_sub_1ms is None
    assert report.byte_exact_parity is None
    assert report.passed is False
    assert report.native_unavailable_reason is not None
    assert "simulated native crash" in report.native_unavailable_reason
    assert any(r.startswith("native_error:") for r in report.failure_reasons)


def test_parity_bench_honest_native_unavailable_fallback(tmp_path: Path) -> None:
    missing_bin = tmp_path / "does-not-exist-fractalpus-native"
    report = bench.run_native_vs_python_parity_bench(
        iterations=5,
        native_bin=missing_bin,
    )
    assert report.native_status == "native_unavailable"
    assert report.native_available is False
    assert report.native_binary is None
    assert report.native_unavailable_reason is not None
    assert str(missing_bin) in report.native_unavailable_reason
    assert report.native_metrics is None
    assert report.speedup_ratio is None
    assert report.native_sub_1ms is None
    assert report.byte_exact_parity is None
    assert report.native_sha256 is None
    assert report.parity_diffs == ()
    assert report.passed is True
    assert report.python_metrics.iterations == 5
    assert report.python_metrics.min_ms >= 0.0


def test_discover_native_binary_explicit_missing_does_not_fall_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_bin = tmp_path / "fractalpus-native"
    existing_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(existing_bin, 0o755)
    monkeypatch.setenv("FRACTALPUS_NATIVE_BIN", str(existing_bin))

    missing_bin = tmp_path / "missing-explicit-binary"
    found, reason = bench.discover_native_binary(native_bin=missing_bin)
    assert found is None
    assert reason is not None
    assert "missing-explicit-binary" in reason


@pytest.mark.parametrize("bad_iterations", [0, -3, False, "5"])
def test_parity_bench_invalid_iterations_raises(bad_iterations: Any) -> None:
    with pytest.raises(ValueError, match="iterations"):
        bench.run_native_vs_python_parity_bench(iterations=bad_iterations)


def test_summarize_ledger_jsonl_7_key_schema_and_validation(tmp_path: Path) -> None:
    expected_keys = {
        "ok",
        "invoked",
        "executed",
        "effective",
        "total_ms",
        "total_tokens_saved",
        "skipped_lines",
    }

    missing = bench.summarize_ledger_jsonl(tmp_path / "absent.jsonl")
    assert expected_keys.issubset(missing)
    assert missing == {
        "ok": True,
        "invoked": 0,
        "executed": 0,
        "effective": 0,
        "total_ms": 0,
        "total_tokens_saved": 0,
        "skipped_lines": 0,
    }

    ledger_file = tmp_path / "capability_ledger.jsonl"
    lines = [
        json.dumps({"event": "invoked", "latency_ms": 0, "tokens_saved": 0}),
        json.dumps({"event": "executed", "latency_ms": 12, "tokens_saved": 0}),
        json.dumps({"event": "executed", "latency_ms": 8, "tokens_saved": 0}),
        json.dumps({"event": "effective", "latency_ms": 8, "tokens_saved": 500}),
        "",
        "{corrupt json",
        json.dumps(["not", "an", "object"]),
        json.dumps({"event": "unknown_kind", "latency_ms": 5, "tokens_saved": 5}),
        json.dumps({"event": "executed", "latency_ms": True, "tokens_saved": 0}),
        json.dumps({"event": "effective", "latency_ms": 0, "tokens_saved": False}),
        json.dumps({"event": "executed", "latency_ms": -1, "tokens_saved": 0}),
    ]
    ledger_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = bench.summarize_ledger_jsonl(ledger_file)
    assert expected_keys.issubset(summary)
    assert summary == {
        "ok": True,
        "invoked": 1,
        "executed": 2,
        "effective": 1,
        "total_ms": 20,
        "total_tokens_saved": 500,
        "skipped_lines": 6,
    }


def test_build_combined_report_and_formatters_deterministic_json() -> None:
    def same_runner() -> dict[str, Any]:
        return {"ok": True, "invoked": 1, "executed": 1, "effective": 1}

    report = bench.build_combined_report(
        iterations=3,
        python_runner=same_runner,
        native_runner=same_runner,
    )
    assert report.passed is True
    round_tripped = json.loads(json.dumps(report.to_dict()))
    assert round_tripped["passed"] is True
    assert round_tripped["mutation"]["receipt_sha256"] == report.mutation.receipt_sha256
    assert round_tripped["parity"]["byte_exact_parity"] is True
    assert re.fullmatch(r"[0-9a-f]{64}", report.receipt_sha256)

    rendered = bench.format_combined_summary(report)
    assert rendered.startswith("combined=PASS ")
    assert "mutation=PASS" in rendered
    assert "parity=PASS" in rendered


# ---------------------------------------------------------------------------
# C. Drop-in CLI command cell (smartscript_bench_cmd)
# ---------------------------------------------------------------------------


def test_cli_drop_in_discovery_registers_smartscript_bench() -> None:
    discover_commands(reload=True)
    spec = get_command_spec("smartscript-bench")
    assert spec is not None
    assert spec.name == "smartscript-bench"
    assert spec.group == "verification"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_cli_json_outputs_and_ledger_emission_for_all_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path))
    missing_bin = str(tmp_path / "no-native-bin")

    rc_mut = _dispatch_cli(["smartscript-bench", "mutate", "--json"])
    out_mut = json.loads(capsys.readouterr().out)
    assert rc_mut == 0
    assert out_mut["passed"] is True
    assert out_mut["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert out_mut["decision_contract"]["producer_id"] == bench_cli.ORGAN_ID
    assert out_mut["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert out_mut["decision_effect"]["claimed_state"] == "EFFECTIVE"
    assert out_mut["decision_effect"]["crash_count"] == 0

    rc_cmp = _dispatch_cli(
        ["smartscript-bench", "compare", "--iterations", "3", "--native-bin", missing_bin, "--json"]
    )
    out_cmp = json.loads(capsys.readouterr().out)
    assert rc_cmp == 0
    assert out_cmp["native_status"] == "native_unavailable"
    assert out_cmp["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert out_cmp["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert out_cmp["decision_effect"]["claimed_state"] == "INVOKED"
    assert out_cmp["decision_effect"]["behavioral_delta"]["changed"] is False
    assert out_cmp["decision_effect"]["crash_count"] == 0

    rc_rep = _dispatch_cli(
        ["smartscript-bench", "report", "--iterations", "3", "--native-bin", missing_bin, "--json"]
    )
    out_rep = json.loads(capsys.readouterr().out)
    assert rc_rep == 0
    assert out_rep["passed"] is True
    assert out_rep["mutation"]["passed"] is True
    assert out_rep["parity"]["native_status"] == "native_unavailable"
    assert out_rep["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert out_rep["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert out_rep["decision_effect"]["claimed_state"] == "INVOKED"
    assert out_rep["decision_effect"]["behavioral_delta"]["changed"] is False
    assert out_rep["decision_effect"]["crash_count"] == 0

    ledger_path = tmp_path / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    records = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    bench_records = [r for r in records if r.get("organ_id") == bench_cli.ORGAN_ID]
    assert len(bench_records) >= 3
    phases = {r.get("phase") for r in bench_records}
    assert {
        "smartscript_bench:mutate",
        "smartscript_bench:compare",
        "smartscript_bench:report",
    }.issubset(phases)
    effective_phases = {
        r.get("phase")
        for r in bench_records
        if r.get("event_type") == "effective"
        and r.get("detail", {}).get("decision_effect_state") == "EFFECTIVE"
    }
    assert "smartscript_bench:mutate" in effective_phases
    assert "smartscript_bench:compare" not in effective_phases
    assert "smartscript_bench:report" not in effective_phases


def test_cli_human_readable_outputs_for_all_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path))
    missing_bin = str(tmp_path / "no-native-bin")

    assert _dispatch_cli(["smartscript-bench", "mutate"]) == 0
    assert "mutation=PASS" in capsys.readouterr().out

    assert _dispatch_cli(["smartscript-bench", "compare", "--iterations", "2", "--native-bin", missing_bin]) == 0
    cmp_out = capsys.readouterr().out
    assert "parity=PASS" in cmp_out
    assert "native_unavailable" in cmp_out

    assert _dispatch_cli(["smartscript-bench", "report", "--iterations", "2", "--native-bin", missing_bin]) == 0
    rep_out = capsys.readouterr().out
    assert "combined=PASS" in rep_out
    assert "mutation=PASS" in rep_out


def test_cli_strict_exit_codes_and_invalid_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path))

    assert _dispatch_cli(["smartscript-bench", "mutate", "--threshold", "0.85", "--strict"]) == 0
    capsys.readouterr()

    assert _dispatch_cli(["smartscript-bench", "mutate", "--threshold", "1.5"]) == 2
    assert "threshold" in capsys.readouterr().err

    assert _dispatch_cli(["smartscript-bench", "compare", "--iterations", "0"]) == 2
    assert "iterations" in capsys.readouterr().err

    assert _dispatch_cli(["smartscript-bench"]) == 2
    assert "subcommand" in capsys.readouterr().err

    failing_report = bench.MutationReport(
        schema_version=bench.SCHEMA_VERSION,
        total_mutants=1,
        killed_mutants=0,
        survived_mutants=1,
        mutation_score=0.0,
        threshold=0.85,
        zero_assertion_theater=True,
        passed=False,
        failure_reasons=("zero_assertion_theater:zero_mutants_killed",),
        categories={},
        receipts=(),
        receipt_sha256="0" * 64,
    )
    monkeypatch.setattr(bench_cli, "run_scar_mutation_check", lambda **_kw: failing_report)

    assert _dispatch_cli(["smartscript-bench", "mutate", "--strict", "--json"]) == 1
    strict_payload = json.loads(capsys.readouterr().out)
    assert strict_payload["passed"] is False
    assert strict_payload["decision_effect"]["claimed_state"] == "INVOKED"
    assert strict_payload["decision_effect"]["crash_count"] == 0

    assert _dispatch_cli(["smartscript-bench", "mutate"]) == 0
    capsys.readouterr()


def test_cli_subprocess_module_smoke(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["FRACTALPUS_OPS_DIR"] = str(tmp_path)
    repo_root = Path(__file__).resolve().parents[1]

    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "smartscript-bench", "mutate", "--json"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["mutation_score"] >= bench.DEFAULT_MUTATION_THRESHOLD
    assert payload["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert payload["decision_effect"]["schema_version"] == "DecisionEffectV1"
    assert (tmp_path / "capability_ledger.jsonl").is_file()


# ---------------------------------------------------------------------------
# D. Pass-1 P1 blocker regression tests (P1-1 through P1-4)
# ---------------------------------------------------------------------------


def test_p1_1_inverted_baseline_probe_fails_mutation_report_and_changes_receipt() -> None:
    baseline_report = bench.run_scar_mutation_check()
    default_probes = bench.build_default_probes()
    modified_probes: list[bench.ContractProbe] = []
    inverted = False
    for probe in default_probes:
        if probe.probe_id == "PRB-BASE-OK":
            modified_probes.append(
                bench.ContractProbe(
                    probe_id=probe.probe_id,
                    target_predicate=probe.target_predicate,
                    payload=dict(probe.payload),
                    expected_allowed=False,
                    expected_reason=probe.expected_reason,
                    expect_redacted_substrings=probe.expect_redacted_substrings,
                    check_fn=probe.check_fn,
                )
            )
            inverted = True
        else:
            modified_probes.append(probe)

    assert inverted is True
    report = bench.run_scar_mutation_check(probes=modified_probes)

    assert report.passed is False
    assert report.baseline_passed is False
    assert "PRB-BASE-OK" in report.baseline_failures
    assert any("PRB-BASE-OK" in reason for reason in report.failure_reasons)
    assert report.receipt_sha256 != baseline_report.receipt_sha256

    as_dict = report.to_dict()
    assert "baseline_passed" in as_dict
    assert "baseline_failures" in as_dict
    assert as_dict["baseline_passed"] is False
    assert "PRB-BASE-OK" in as_dict["baseline_failures"]


def test_p1_2_minimal_scar_id_and_dedupe_key_rejected() -> None:
    result = bench.evaluate_scar_contract({"scar_id": "abc", "dedupe_key": "scar:abc"})
    assert result["allowed"] is False
    assert "missing_required_accepted" in result["reasons"]


@pytest.mark.parametrize(
    ("field", "mode"),
    [
        ("counterexample", "delete"),
        ("counterexample", "blank"),
        ("expected_behavior", "delete"),
        ("expected_behavior", "blank"),
        ("source_pr", "delete"),
        ("source_pr", "blank"),
        ("severity", "delete"),
        ("severity", "blank"),
        ("category", "delete"),
        ("category", "blank"),
        ("title", "delete"),
        ("title", "blank"),
        ("affected_paths", "delete"),
    ],
)
def test_p1_2_missing_or_blank_required_scar_contract_field_rejected(
    field: str,
    mode: str,
) -> None:
    payload = _valid_payload()
    if mode == "delete":
        del payload[field]
    else:
        payload[field] = "   "

    result = bench.evaluate_scar_contract(payload)
    assert result["allowed"] is False
    assert "missing_required_accepted" in result["reasons"]


@pytest.mark.parametrize(
    ("affected_paths", "expected_reason"),
    [
        (["C:foo.py"], "non_relative_affected_path"),
        ("foo.py", "invalid_affected_paths"),
        (None, "invalid_affected_paths"),
    ],
)
def test_p1_2_invalid_affected_paths_rejected(
    affected_paths: Any,
    expected_reason: str,
) -> None:
    result = bench.evaluate_scar_contract(_valid_payload(affected_paths=affected_paths))
    assert result["allowed"] is False
    assert expected_reason in result["reasons"]


def test_p1_3_parity_bench_detects_non_final_iteration_divergence() -> None:
    py_outputs = iter([{"v": 2}, {"v": 2}])
    nat_outputs = iter([{"v": 99}, {"v": 2}])

    report = bench.run_native_vs_python_parity_bench(
        iterations=2,
        python_runner=lambda: next(py_outputs),
        native_runner=lambda: next(nat_outputs),
    )

    assert report.byte_exact_parity is False
    assert report.passed is False
    assert "byte_exact_parity_mismatch" in report.failure_reasons
    assert len(report.parity_diffs) >= 1
    first_diff = report.parity_diffs[0]
    assert first_diff["iteration"] == 0
    assert first_diff["python"] == 2
    assert first_diff["native"] == 99


def test_p1_3_duplicate_json_keys_rejected_in_native_and_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(fake_bin, 0o755)
    fixture_path = tmp_path / "ledger.jsonl"
    fixture_path.write_text("", encoding="utf-8")

    dup_stdout = '{"ok": true, "a": 1, "a": 2}'
    monkeypatch.setattr(
        bench.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=dup_stdout,
            stderr="",
        ),
    )

    with pytest.raises(ValueError, match=r"(?i)duplicate.*key"):
        bench._run_native_ledger_summary(fake_bin, fixture_path)

    report = bench.run_native_vs_python_parity_bench(
        iterations=2,
        native_bin=fake_bin,
    )
    assert report.native_status == "native_error"
    assert report.passed is False
    assert report.byte_exact_parity is None
    assert any("duplicate" in reason.lower() for reason in report.failure_reasons)

    dup_ledger = tmp_path / "dup_capability_ledger.jsonl"
    dup_ledger.write_text(
        '{"event": "invoked", "event": "executed", "latency_ms": 0, "tokens_saved": 0}\n',
        encoding="utf-8",
    )
    summary = bench.summarize_ledger_jsonl(dup_ledger)
    assert summary["skipped_lines"] == 1
    assert summary["invoked"] == 0
    assert summary["executed"] == 0


def test_p1_4_strict_native_unavailable_mismatch_and_error_crash_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(tmp_path))
    missing_bin = str(tmp_path / "no-native-bin")

    rc_cmp = _dispatch_cli(
        [
            "smartscript-bench",
            "compare",
            "--strict",
            "--iterations",
            "2",
            "--native-bin",
            missing_bin,
            "--json",
        ]
    )
    out_cmp = json.loads(capsys.readouterr().out)
    assert rc_cmp == 1
    assert out_cmp["native_status"] == "native_unavailable"
    assert out_cmp["decision_effect"]["claimed_state"] == "INVOKED"
    assert out_cmp["decision_effect"]["behavioral_delta"]["changed"] is False
    assert out_cmp["decision_effect"]["crash_count"] == 0

    rc_rep = _dispatch_cli(
        [
            "smartscript-bench",
            "report",
            "--strict",
            "--iterations",
            "2",
            "--native-bin",
            missing_bin,
            "--json",
        ]
    )
    out_rep = json.loads(capsys.readouterr().out)
    assert rc_rep == 1
    assert out_rep["parity"]["native_status"] == "native_unavailable"
    assert out_rep["decision_effect"]["claimed_state"] == "INVOKED"
    assert out_rep["decision_effect"]["behavioral_delta"]["changed"] is False
    assert out_rep["decision_effect"]["crash_count"] == 0

    metrics = bench.compute_latency_metrics([0.2, 0.3])
    mismatch_report = bench.ParityBenchReport(
        schema_version=bench.SCHEMA_VERSION,
        iterations=2,
        benchmark_workload="smartscripts_ledger_summary",
        python_metrics=metrics,
        native_status="ok",
        native_available=True,
        native_binary=str(tmp_path / "fake-native"),
        native_unavailable_reason=None,
        native_metrics=metrics,
        speedup_ratio=1.0,
        native_sub_1ms=True,
        byte_exact_parity=False,
        parity_diffs=({"iteration": 0, "path": "$.v", "kind": "value_mismatch", "python": 2, "native": 99},),
        python_sha256="a" * 64,
        native_sha256="b" * 64,
        passed=False,
        failure_reasons=("byte_exact_parity_mismatch",),
        receipt_sha256="c" * 64,
    )
    monkeypatch.setattr(bench_cli, "run_native_vs_python_parity_bench", lambda **_kw: mismatch_report)
    rc_mismatch = _dispatch_cli(["smartscript-bench", "compare", "--strict", "--json"])
    out_mismatch = json.loads(capsys.readouterr().out)
    assert rc_mismatch == 1
    assert out_mismatch["decision_effect"]["claimed_state"] == "INVOKED"
    assert out_mismatch["decision_effect"]["crash_count"] == 0

    error_report = bench.ParityBenchReport(
        schema_version=bench.SCHEMA_VERSION,
        iterations=2,
        benchmark_workload="smartscripts_ledger_summary",
        python_metrics=metrics,
        native_status="native_error",
        native_available=False,
        native_binary=str(tmp_path / "fake-native"),
        native_unavailable_reason="RuntimeError: simulated native crash",
        native_metrics=None,
        speedup_ratio=None,
        native_sub_1ms=None,
        byte_exact_parity=None,
        parity_diffs=(),
        python_sha256="a" * 64,
        native_sha256=None,
        passed=False,
        failure_reasons=("native_error:RuntimeError: simulated native crash",),
        receipt_sha256="d" * 64,
    )
    monkeypatch.setattr(bench_cli, "run_native_vs_python_parity_bench", lambda **_kw: error_report)
    rc_error = _dispatch_cli(["smartscript-bench", "compare", "--strict", "--json"])
    out_error = json.loads(capsys.readouterr().out)
    assert rc_error == 1
    assert out_error["decision_effect"]["claimed_state"] == "INVOKED"
    assert out_error["decision_effect"]["crash_count"] == 1
