"""Drop-in CLI command cell for ``fractalpus hook-bench``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.hooks_bench.native_hook_crucible import (
    DEFAULT_DIRECT_BINARY_SLA_MS,
    DEFAULT_SLA_MS,
    evaluate_cross_os_parity,
    get_hook_bench_status,
    run_hook_latency_crucible,
    run_zero_python_native_hook_audit,
)


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "hook-bench",
        help="Sub-2ms native hook latency crucible and cross-OS parity benchmark",
    )
    nested = parser.add_subparsers(dest="hook_bench_action", required=True)

    p_run = nested.add_parser("run", help="Run hook latency crucible across all 5 hook events")
    p_run.add_argument(
        "--iterations",
        type=int,
        default=10,
        help="Measured iterations per hook event (default: 10)",
    )
    p_run.add_argument(
        "--mode",
        choices=("auto", "daemon", "direct_binary"),
        default="auto",
        help="Benchmark mode (default: auto)",
    )
    p_run.add_argument(
        "--sla-ms",
        type=float,
        default=DEFAULT_SLA_MS,
        help=f"p95 latency SLA threshold in milliseconds (default: {DEFAULT_SLA_MS})",
    )
    p_run.add_argument(
        "--repo",
        default=".",
        help="Repository root directory (default: current directory)",
    )
    p_run.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON receipt",
    )
    p_run.set_defaults(func=cmd_hook_bench)

    p_parity = nested.add_parser(
        "parity-check",
        help="Evaluate Windows/Linux/macOS hook latency parity from receipt JSON files",
    )
    p_parity.add_argument(
        "--receipts",
        nargs="*",
        default=[],
        help="Paths to receipt JSON files produced by `hook-bench run --json`",
    )
    p_parity.add_argument(
        "--sla-ms",
        type=float,
        default=DEFAULT_SLA_MS,
        help=f"p95 latency SLA threshold in milliseconds (default: {DEFAULT_SLA_MS})",
    )
    p_parity.add_argument(
        "--repo",
        default=".",
        help="Repository root directory (default: current directory)",
    )
    p_parity.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON parity report",
    )
    p_parity.set_defaults(func=cmd_hook_bench)

    p_status = nested.add_parser(
        "status",
        help="Inspect platform, discovered native binary, and hook daemon reachability",
    )
    p_status.add_argument(
        "--repo",
        default=".",
        help="Repository root directory (default: current directory)",
    )
    p_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON status report",
    )
    p_status.set_defaults(func=cmd_hook_bench)

    p_audit = nested.add_parser(
        "audit",
        help="Audit zero-Python direct-native hook cutover across all 5 hook events",
    )
    p_audit.add_argument(
        "--hooks-json",
        default=None,
        help="Path to hooks.json to audit for zero Python wrapper commands",
    )
    p_audit.add_argument(
        "--iterations",
        type=int,
        default=10,
        help="Measured iterations per hook event (default: 10)",
    )
    p_audit.add_argument(
        "--p95-sla-ms",
        type=float,
        default=DEFAULT_DIRECT_BINARY_SLA_MS,
        help=f"p95 latency SLA threshold in milliseconds (default: {DEFAULT_DIRECT_BINARY_SLA_MS})",
    )
    p_audit.add_argument(
        "--native-bin",
        default=None,
        help="Explicit path to fractalpus-native binary",
    )
    p_audit.add_argument(
        "--repo",
        default=".",
        help="Repository root directory (default: current directory)",
    )
    p_audit.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON audit receipt",
    )
    p_audit.set_defaults(func=cmd_hook_bench)

    parser.set_defaults(func=cmd_hook_bench)
    return parser


def _format_status_text(report: dict[str, Any]) -> str:
    lines = [
        f"hook-bench status: platform={report.get('platform')}",
        f"  native_binary: {report.get('native_binary') or 'not found'}",
        f"  daemon_reachable: {report.get('daemon_reachable')}",
        f"  daemon_state_path: {report.get('daemon_state_path')}",
    ]
    return "\n".join(lines)


def _format_run_text(receipt: dict[str, Any]) -> str:
    agg = receipt.get("aggregate") or {}
    lines = [
        (
            f"hook-bench run: status={receipt.get('status')} mode={receipt.get('mode')} "
            f"platform={receipt.get('platform')} sla_ms={receipt.get('sla_ms')}"
        ),
        (
            f"  aggregate: samples={agg.get('samples')} p50={agg.get('p50_ms')}ms "
            f"p95={agg.get('p95_ms')}ms p99={agg.get('p99_ms')}ms"
        ),
    ]
    for ev_name, info in (receipt.get("events") or {}).items():
        stats = info.get("stats") or {}
        lines.append(
            f"  {ev_name}: status={info.get('status')} samples={stats.get('samples')} "
            f"p50={stats.get('p50_ms')}ms p95={stats.get('p95_ms')}ms"
        )
    for diag in receipt.get("diagnostics") or []:
        lines.append(f"  diagnostic: {diag}")
    return "\n".join(lines)


def _format_parity_text(report: dict[str, Any]) -> str:
    lines = [
        (
            f"hook-bench parity-check: status={report.get('status')} "
            f"parity_passed={report.get('parity_passed')} sla_ms={report.get('sla_ms')}"
        ),
        f"  passing: {', '.join(report.get('passing_platforms') or []) or 'none'}",
        f"  failing: {', '.join(report.get('failing_platforms') or []) or 'none'}",
        f"  unavailable: {', '.join(report.get('unavailable_platforms') or []) or 'none'}",
        f"  missing: {', '.join(report.get('missing_platforms') or []) or 'none'}",
    ]
    return "\n".join(lines)


def _format_audit_text(receipt: dict[str, Any]) -> str:
    agg = receipt.get("aggregate") or {}
    lines = [
        (
            f"hook-bench audit: status={receipt.get('status')} "
            f"platform={receipt.get('platform')} p95_sla_ms={receipt.get('p95_sla_ms')}"
        ),
        (
            f"  aggregate: samples={agg.get('samples')} p50={agg.get('p50_ms')}ms "
            f"p95={agg.get('p95_ms')}ms p99={agg.get('p99_ms')}ms"
        ),
    ]
    hooks_audit = receipt.get("hooks_json_audit")
    if isinstance(hooks_audit, dict):
        lines.append(
            f"  hooks_json: status={hooks_audit.get('status')} "
            f"total={hooks_audit.get('total_commands')} "
            f"python_wrappers={hooks_audit.get('python_wrapper_count')}"
        )
    for ev_name, info in (receipt.get("events") or {}).items():
        stats = info.get("stats") or {}
        lines.append(
            f"  {ev_name}: status={info.get('status')} protojson={info.get('protojson_valid')} "
            f"p95={stats.get('p95_ms')}ms"
        )
    for diag in receipt.get("diagnostics") or []:
        lines.append(f"  diagnostic: {diag}")
    return "\n".join(lines)


def cmd_hook_bench(args: argparse.Namespace) -> int:
    action = getattr(args, "hook_bench_action", None)
    if action == "audit":
        receipt = run_zero_python_native_hook_audit(
            repo_root=args.repo,
            hooks_json_path=args.hooks_json,
            iterations=args.iterations,
            p95_sla_ms=args.p95_sla_ms,
            native_bin=args.native_bin,
        )
        if args.as_json:
            print(json.dumps(receipt, indent=2, sort_keys=True))
        else:
            print(_format_audit_text(receipt))
        status = receipt.get("status")
        if status == "pass":
            return 0
        if status == "unavailable":
            return 2
        return 1

    if action == "status":
        report = get_hook_bench_status(repo_root=args.repo)
        if args.as_json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(_format_status_text(report))
        return 0

    if action == "run":
        receipt = run_hook_latency_crucible(
            repo_root=args.repo,
            iterations=args.iterations,
            mode=args.mode,
            sla_ms=args.sla_ms,
        )
        if args.as_json:
            print(json.dumps(receipt, indent=2, sort_keys=True))
        else:
            print(_format_run_text(receipt))
        status = receipt.get("status")
        if status == "pass":
            return 0
        if status == "unavailable":
            return 2
        return 1

    if action == "parity-check":
        loaded_receipts: list[dict[str, Any]] = []
        for raw_path in args.receipts or []:
            path = Path(raw_path)
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                loaded_receipts.append(data)
            elif isinstance(data, list):
                loaded_receipts.extend(item for item in data if isinstance(item, dict))
        report = evaluate_cross_os_parity(loaded_receipts, sla_ms=args.sla_ms)
        if args.as_json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(_format_parity_text(report))
        return 0 if report.get("parity_passed") else 1

    raise ValueError(f"Unknown hook-bench action: {action!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hook-bench")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_hook_bench(args)


COMMAND_SPEC = CommandSpec(
    name="hook-bench",
    help="Sub-2ms native hook latency crucible and cross-OS parity benchmark",
    register_parser=register_parser,
    handler=cmd_hook_bench,
    group="hooks",
)


if __name__ == "__main__":
    raise SystemExit(main())
