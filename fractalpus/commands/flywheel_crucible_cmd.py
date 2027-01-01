"""Self-registering CLI command cell for ``fractalpus flywheel-crucible``.

Runs the multi-repo SmartScript Depot flywheel crucible end-to-end:
Repo A WAL mining -> Bucket-A leaf + smartscript.v2 Meta-SmartScript ->
isolated depot promotion & SHA-256 seal -> Repo B Turn-1 session_start
auto-inheritance with strict RSS and timeout budgets.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec

DEFAULT_MAX_RSS_MB: float = 50.0
DEFAULT_HOOK_TIMEOUT_SECONDS: float = 30.0


def _format_human_summary(report: dict[str, Any]) -> str:
    ok = bool(report.get("ok"))
    status = "PASS" if ok else "FAIL"
    metrics = report.get("metrics") or {}
    rss_mb = metrics.get("crystallizer_rss_mb")
    max_rss_mb = metrics.get("max_rss_mb", DEFAULT_MAX_RSS_MB)
    timeouts = metrics.get("timeouts", 0)
    elapsed_ms = metrics.get("total_elapsed_ms")
    depot = report.get("depot") or {}
    depot_dir = depot.get("depot_dir") or depot.get("path") or ""

    lines = [
        f"flywheel-crucible: {status}",
        f"  crystallizer_rss_mb: {rss_mb} / {max_rss_mb}",
        f"  timeouts: {timeouts}",
    ]
    if elapsed_ms is not None:
        lines.append(f"  total_elapsed_ms: {elapsed_ms}")
    if depot_dir:
        lines.append(f"  depot_dir: {depot_dir}")
    if report.get("error"):
        lines.append(f"  error: {report['error']}")
    return "\n".join(lines)


def _format_focus_endurance_summary(report: dict[str, Any]) -> str:
    ok = bool(report.get("ok"))
    status = "PASS" if ok else "FAIL"
    lines = [
        f"flywheel-crucible --focus-endurance: {status}",
        f"  rounds_completed: {report.get('rounds_completed')}",
        f"  desktop1_focus_thefts: {report.get('desktop1_focus_thefts')}",
        f"  max_yield_latency_ms: {report.get('max_yield_latency_ms')}",
        f"  rss_slope_mb_per_round: {report.get('rss_slope_mb_per_round')}",
        f"  handle_slope_per_round: {report.get('handle_slope_per_round')}",
        f"  orphaned_leases: {report.get('orphaned_leases')}",
        f"  orphaned_worktrees: {report.get('orphaned_worktrees')}",
    ]
    violations = report.get("violations") or []
    if violations:
        lines.append(f"  violations: {len(violations)}")
    return "\n".join(lines)


def cmd_flywheel_crucible(args: argparse.Namespace) -> int:
    if getattr(args, "focus_endurance", False):
        from fractalpus.crucibles.focus_endurance_e2e_proof import (
            FocusEnduranceConfig,
            run_focus_endurance_e2e_proof,
        )

        receipt = run_focus_endurance_e2e_proof(
            FocusEnduranceConfig(
                rounds=int(args.rounds),
                seats_per_round=int(args.seats_per_round),
                max_yield_ms=float(args.max_yield_ms),
            )
        )
        report = receipt.to_dict()
        if args.json_out:
            print(json.dumps(report, indent=2))
        else:
            print(_format_focus_endurance_summary(report))
        return 0 if report["ok"] else 1

    from fractalpus.autopilot.multi_repo_flywheel_crucible import (
        run_multi_repo_flywheel_crucible,
    )

    report = run_multi_repo_flywheel_crucible(
        depot_dir=args.depot_dir,
        keep_temp=bool(args.keep_temp),
        max_rss_mb=float(args.max_rss_mb),
        hook_timeout_seconds=DEFAULT_HOOK_TIMEOUT_SECONDS,
    )
    if args.json_out:
        print(json.dumps(report, indent=2))
    else:
        print(_format_human_summary(report))
    return 0 if report.get("ok") else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "flywheel-crucible",
        help="Run the multi-repo SmartScript Depot flywheel crucible end-to-end.",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Emit the full crucible report as JSON.",
    )
    parser.add_argument(
        "--keep-temp",
        action="store_true",
        help="Keep the temporary clean-room workspace after completion.",
    )
    parser.add_argument(
        "--depot-dir",
        default=None,
        help="Optional isolated SmartScript depot directory path.",
    )
    parser.add_argument(
        "--max-rss-mb",
        type=float,
        default=DEFAULT_MAX_RSS_MB,
        help=f"Maximum allowed crystallizer RSS in MB (default: {DEFAULT_MAX_RSS_MB}).",
    )
    parser.add_argument(
        "--focus-endurance",
        action="store_true",
        help="Run the multi-round Desktop-1 focus-isolation endurance E2E proof.",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=5,
        help="Number of endurance rounds to execute (default: 5).",
    )
    parser.add_argument(
        "--seats-per-round",
        type=int,
        default=2,
        help="Number of isolated virtual desktop seats per round (default: 2).",
    )
    parser.add_argument(
        "--max-yield-ms",
        type=float,
        default=16.0,
        help="Maximum allowed human-input-yield latency in ms (default: 16.0).",
    )
    parser.set_defaults(func=cmd_flywheel_crucible)
    return parser


COMMAND_SPEC = CommandSpec(
    name="flywheel-crucible",
    help="Run the multi-repo SmartScript Depot flywheel crucible end-to-end.",
    register_parser=register_parser,
    handler=cmd_flywheel_crucible,
    group="autopilot",
)
