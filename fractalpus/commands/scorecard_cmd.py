"""Cellular CLI command: ``fractalpus scorecard``."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.telemetry.compounding_scorecard import (
    collect_compounding_scorecard,
    format_compounding_scorecard,
)


def cmd_scorecard(args: argparse.Namespace) -> int:
    repo_root = getattr(args, "repo", None)
    report = collect_compounding_scorecard(repo_root=repo_root)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_compounding_scorecard(report))
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "scorecard",
        help="Show live release-over-release compounding scorecard from .ops/ receipts.",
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
    parser.set_defaults(func=cmd_scorecard)
    return parser


COMMAND_SPEC = CommandSpec(
    name="scorecard",
    help="Show live release-over-release compounding scorecard from .ops/ receipts.",
    register_parser=register_parser,
    handler=cmd_scorecard,
    group="observability",
)
