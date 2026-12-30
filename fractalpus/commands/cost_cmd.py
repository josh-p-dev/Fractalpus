"""Cellular CLI command: ``fractalpus cost``."""

from __future__ import annotations

import argparse
import json

from fractalpus.cascade import collect_cascade_telemetry
from fractalpus.commands import CommandSpec
from fractalpus.cost import compute_cascade_roi, format_cascade_cost_summary
from fractalpus.cost_arbitrage import (
    VALID_SINCE_WINDOWS,
    collect_cost_arbitrage,
    format_cost_summary,
)


def cmd_cost(args: argparse.Namespace) -> int:
    repo_root = getattr(args, "repo", None)
    since = str(getattr(args, "since", "all") or "all")
    report = collect_cost_arbitrage(repo_root=repo_root, since=since)
    cascade = collect_cascade_telemetry(
        repo_root=repo_root,
        since=since,
        jev_chain=report.get("jev_chain"),
    )
    roi = compute_cascade_roi(cascade)
    report["cascade_telemetry"] = cascade
    report["roi"] = roi
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_cascade_cost_summary(report, base_summary=format_cost_summary(report)))
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "cost",
        help="Show unified 4-system cascade cost arbitrage and ROI telemetry from .ops/ receipts.",
    )
    parser.add_argument(
        "--since",
        choices=VALID_SINCE_WINDOWS,
        default="all",
        help="Time window to aggregate (default: all).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository root directory to inspect (defaults to cwd).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON.",
    )
    parser.set_defaults(func=cmd_cost)
    return parser


COMMAND_SPEC = CommandSpec(
    name="cost",
    help="Show unified 4-system cascade cost arbitrage and ROI telemetry from .ops/ receipts.",
    register_parser=register_parser,
    handler=cmd_cost,
    group="observability",
)
