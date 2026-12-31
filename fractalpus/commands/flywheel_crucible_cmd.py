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


def cmd_flywheel_crucible(args: argparse.Namespace) -> int:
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
    parser.set_defaults(func=cmd_flywheel_crucible)
    return parser


COMMAND_SPEC = CommandSpec(
    name="flywheel-crucible",
    help="Run the multi-repo SmartScript Depot flywheel crucible end-to-end.",
    register_parser=register_parser,
    handler=cmd_flywheel_crucible,
    group="autopilot",
)
