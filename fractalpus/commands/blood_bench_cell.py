"""CLI entry point for the native Blood benchmark."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command

_HELP = "Audit and benchmark native Blood crates with isolated compiler databases"


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser("blood-bench", help=_HELP, description=_HELP)
    parser.add_argument(
        "--repo-root", type=Path, default=Path.cwd(), help="Repository to benchmark"
    )
    parser.add_argument("--db-root", type=Path, help="Override FRACTALPUS_BLOOD_DB_ROOT")
    parser.add_argument("--compile", action="store_true", help="Build and run executable crates")
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Run Blood tests after check, or only audit sources if Blood is absent",
    )
    parser.add_argument("--record-ledger", action="store_true", help="Append capability events")
    parser.add_argument(
        "--prune-cache", action="store_true", help="Prune each isolated Blood cache"
    )
    parser.add_argument("--json", action="store_true", help="Print machine-readable receipts")
    parser.set_defaults(func=cmd_blood_bench)
    return parser


def _print_step(name: str, step: dict[str, Any], indent: str) -> None:
    duration = (
        f"{step['latency_ms']:.2f} ms"
        if step["latency_ms"] is not None
        else "unavailable"
    )
    ok_suffix = f"  ok={step['ok']}" if name == "self_test" and "ok" in step else ""
    print(f"{indent}{name}  {duration}  exit={step['returncode']}{ok_suffix}")
    if step["returncode"] != 0:
        print(step["stderr"] or step.get("stdout", ""))


@register_command(name="blood-bench", help=_HELP, register_parser=register_parser, group="native")
def cmd_blood_bench(args: argparse.Namespace) -> int:
    from fractalpus.native_blood_runner import run_blood_bench

    report = run_blood_bench(
        args.repo_root,
        db_root=args.db_root,
        compile=args.compile,
        verify=args.verify,
        record_ledger=args.record_ledger,
        prune_cache=args.prune_cache,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{report['status']}  {report['crate_count']} crates  {report['latency_ms']:.2f} ms")
        for error in report["errors"]:
            print(error)
        for row in report["crates"]:
            print(f"{row['name']}  {row['status']}")
            if "error" in row:
                print(row["error"])
            for hit in row.get("audit", {}).get("unsafe_violations", []):
                print(f"  {hit['file']}:{hit['line']}  std.Unsafe")
            for name, step in row["steps"].items():
                _print_step(name, step, "  ")
            subpackages = row.get("subpackages")
            if isinstance(subpackages, dict) and subpackages:
                for sub_name, sub_row in subpackages.items():
                    print(f"  subpackage {sub_name}  {sub_row['status']}")
                    for step_name, step in sub_row["steps"].items():
                        _print_step(step_name, step, "    ")
        if report["python_cli_startup"]:
            baseline = report["python_cli_startup"]
            if baseline["returncode"] == 0:
                print(f"Python CLI startup  {baseline['latency_ms']:.2f} ms")
            else:
                print(baseline["stderr"])
    return 0 if report["ok"] else 1
