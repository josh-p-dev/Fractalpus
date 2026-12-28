"""Cellular CLI command: ``fractalpus smartscript-bench``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec

try:
    from benchmarks.smartscripts.scar_mutant_parity_bench import (
        DEFAULT_BENCH_ITERATIONS,
        DEFAULT_MUTATION_THRESHOLD,
        build_combined_report,
        format_combined_summary,
        format_mutation_summary,
        format_parity_summary,
        run_native_vs_python_parity_bench,
        run_scar_mutation_check,
    )
except ModuleNotFoundError as _exc:
    if _exc.name != "benchmarks" and not (_exc.name or "").startswith("benchmarks."):
        raise
    DEFAULT_BENCH_ITERATIONS = 25
    DEFAULT_MUTATION_THRESHOLD = 0.85

    def _benchmarks_unavailable(name: str) -> Any:
        def _fn(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError(
                f"'benchmarks.smartscripts.scar_mutant_parity_bench.{name}' requires a source checkout "
                "(the 'benchmarks' package is not included in installed wheels)."
            )

        _fn.__name__ = name
        return _fn

    build_combined_report = _benchmarks_unavailable("build_combined_report")
    format_combined_summary = _benchmarks_unavailable("format_combined_summary")
    format_mutation_summary = _benchmarks_unavailable("format_mutation_summary")
    format_parity_summary = _benchmarks_unavailable("format_parity_summary")
    run_native_vs_python_parity_bench = _benchmarks_unavailable("run_native_vs_python_parity_bench")
    run_scar_mutation_check = _benchmarks_unavailable("run_scar_mutation_check")

ORGAN_ID = "fractalpus.smartscripts.scar_mutant_bench.cli"


def _emit_smartscript_bench_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    provenance: str = "live_execution",
    crash_count: int = 0,
    detail: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    is_live_effective = bool(effective and provenance == "live_execution")
    organ_id = ORGAN_ID
    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if is_live_effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": is_live_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            organ_id,
            phase=f"smartscript_bench:{action}",
            invoked=True,
            effective=is_live_effective,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
        )
    except Exception:
        pass
    return contract, effect


def _print_json_report(
    result: Any,
    contract: dict[str, Any],
    effect: dict[str, Any],
) -> None:
    payload = dict(result.to_dict())
    payload["decision_contract"] = contract
    payload["decision_effect"] = effect
    print(json.dumps(payload, indent=2))


def _cmd_mutate(args: argparse.Namespace) -> int:
    try:
        threshold = float(getattr(args, "threshold", DEFAULT_MUTATION_THRESHOLD))
        result = run_scar_mutation_check(threshold=threshold)
    except ValueError as exc:
        print(f"smartscript-bench mutate error: {exc}", file=sys.stderr)
        return 2

    contract, effect = _emit_smartscript_bench_decision_effect(
        action="mutate",
        consumer_id="fractalpus.smartscripts.scar_mutant_bench.cli.mutate",
        activation_mechanism="cli:fractalpus smartscript-bench mutate",
        before=f"threshold={result.threshold:.4f}",
        after=(
            f"score={result.mutation_score:.4f};"
            f"killed={result.killed_mutants}/{result.total_mutants}"
        ),
        receipt_id=result.receipt_sha256,
        effective=bool(result.passed),
        provenance="live_execution",
        crash_count=0,
        detail={
            "passed": result.passed,
            "total_mutants": result.total_mutants,
            "killed_mutants": result.killed_mutants,
            "survived_mutants": result.survived_mutants,
            "mutation_score": result.mutation_score,
            "threshold": result.threshold,
            "zero_assertion_theater": result.zero_assertion_theater,
        },
    )

    if getattr(args, "json_out", False):
        _print_json_report(result, contract, effect)
    else:
        print(format_mutation_summary(result))

    if getattr(args, "strict", False) and not result.passed:
        return 1
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    try:
        iterations = int(getattr(args, "iterations", DEFAULT_BENCH_ITERATIONS))
        native_bin = getattr(args, "native_bin", None)
        result = run_native_vs_python_parity_bench(
            iterations=iterations,
            native_bin=native_bin,
        )
    except ValueError as exc:
        print(f"smartscript-bench compare error: {exc}", file=sys.stderr)
        return 2

    parity_verified = bool(
        result.passed and result.native_available and result.byte_exact_parity is True
    )
    crash_count = 1 if result.native_status == "native_error" else 0
    contract, effect = _emit_smartscript_bench_decision_effect(
        action="compare",
        consumer_id="fractalpus.smartscripts.scar_mutant_bench.cli.compare",
        activation_mechanism="cli:fractalpus smartscript-bench compare",
        before=f"iterations={result.iterations};native_status={result.native_status}",
        after=(
            f"parity={result.byte_exact_parity};"
            f"speedup={result.speedup_ratio}"
        ),
        receipt_id=result.receipt_sha256,
        effective=parity_verified,
        provenance="live_execution",
        crash_count=crash_count,
        detail={
            "passed": result.passed,
            "iterations": result.iterations,
            "native_status": result.native_status,
            "native_available": result.native_available,
            "byte_exact_parity": result.byte_exact_parity,
            "speedup_ratio": result.speedup_ratio,
            "native_sub_1ms": result.native_sub_1ms,
        },
    )

    if getattr(args, "json_out", False):
        _print_json_report(result, contract, effect)
    else:
        print(format_parity_summary(result))

    if getattr(args, "strict", False) and not parity_verified:
        return 1
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    try:
        threshold = float(getattr(args, "threshold", DEFAULT_MUTATION_THRESHOLD))
        iterations = int(getattr(args, "iterations", DEFAULT_BENCH_ITERATIONS))
        native_bin = getattr(args, "native_bin", None)
        result = build_combined_report(
            threshold=threshold,
            iterations=iterations,
            native_bin=native_bin,
        )
    except ValueError as exc:
        print(f"smartscript-bench report error: {exc}", file=sys.stderr)
        return 2

    parity_verified = bool(
        result.parity.passed
        and result.parity.native_available
        and result.parity.byte_exact_parity is True
    )
    report_verified = bool(result.passed and result.mutation.passed and parity_verified)
    crash_count = 1 if result.parity.native_status == "native_error" else 0
    contract, effect = _emit_smartscript_bench_decision_effect(
        action="report",
        consumer_id="fractalpus.smartscripts.scar_mutant_bench.cli.report",
        activation_mechanism="cli:fractalpus smartscript-bench report",
        before=(
            f"threshold={result.mutation.threshold:.4f};"
            f"iterations={result.parity.iterations}"
        ),
        after=(
            f"passed={result.passed};"
            f"mutation={result.mutation.mutation_score:.4f};"
            f"native_status={result.parity.native_status}"
        ),
        receipt_id=result.receipt_sha256,
        effective=report_verified,
        provenance="live_execution",
        crash_count=crash_count,
        detail={
            "passed": result.passed,
            "mutation_passed": result.mutation.passed,
            "mutation_score": result.mutation.mutation_score,
            "parity_passed": result.parity.passed,
            "native_status": result.parity.native_status,
            "native_available": result.parity.native_available,
            "byte_exact_parity": result.parity.byte_exact_parity,
        },
    )

    if getattr(args, "json_out", False):
        _print_json_report(result, contract, effect)
    else:
        print(format_combined_summary(result))

    if getattr(args, "strict", False) and not report_verified:
        return 1
    return 0


def cmd_smartscript_bench(args: argparse.Namespace) -> int:
    sub = getattr(args, "smartscript_bench_subcommand", None)
    if sub == "mutate":
        return _cmd_mutate(args)
    if sub == "compare":
        return _cmd_compare(args)
    if sub == "report":
        return _cmd_report(args)
    print(
        "smartscript-bench error: specify a subcommand (mutate, compare, report)",
        file=sys.stderr,
    )
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "smartscript-bench",
        help="SmartScript SCAR_CONTRACT mutation checker & native-vs-Python parity benchmark.",
    )
    sub = p.add_subparsers(dest="smartscript_bench_subcommand")

    p_mutate = sub.add_parser(
        "mutate",
        help="Run the SCAR_CONTRACT mutation-killing check.",
    )
    p_mutate.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_MUTATION_THRESHOLD,
        help="Minimum required mutation kill score in (0.0, 1.0].",
    )
    p_mutate.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit structured JSON output.",
    )
    p_mutate.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when the check does not pass.",
    )
    p_mutate.set_defaults(func=cmd_smartscript_bench)

    p_compare = sub.add_parser(
        "compare",
        help="Benchmark native Blood vs Python S0 SmartScript parity.",
    )
    p_compare.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_BENCH_ITERATIONS,
        help="Number of benchmark iterations to execute (>= 1).",
    )
    p_compare.add_argument(
        "--native-bin",
        default=None,
        help="Optional explicit path to the fractalpus-native binary.",
    )
    p_compare.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit structured JSON output.",
    )
    p_compare.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when the benchmark does not pass.",
    )
    p_compare.set_defaults(func=cmd_smartscript_bench)

    p_report = sub.add_parser(
        "report",
        help="Run both mutation check and native-vs-Python parity benchmark.",
    )
    p_report.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_MUTATION_THRESHOLD,
        help="Minimum required mutation kill score in (0.0, 1.0].",
    )
    p_report.add_argument(
        "--iterations",
        type=int,
        default=DEFAULT_BENCH_ITERATIONS,
        help="Number of benchmark iterations to execute (>= 1).",
    )
    p_report.add_argument(
        "--native-bin",
        default=None,
        help="Optional explicit path to the fractalpus-native binary.",
    )
    p_report.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit structured JSON output.",
    )
    p_report.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when the combined report does not pass.",
    )
    p_report.set_defaults(func=cmd_smartscript_bench)

    p.set_defaults(func=cmd_smartscript_bench)
    return p


COMMAND_SPEC = CommandSpec(
    name="smartscript-bench",
    help="SmartScript SCAR_CONTRACT mutation checker & native-vs-Python parity benchmark.",
    register_parser=register_parser,
    handler=cmd_smartscript_bench,
    group="verification",
)
