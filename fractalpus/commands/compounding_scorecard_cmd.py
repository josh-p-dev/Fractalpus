"""Cellular CLI command: ``fractalpus compounding-scorecard``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.rsi.compounding_scorecard import (
    compute_compounding_scorecard,
    format_compounding_scorecard,
)


def cmd_compounding_scorecard(args: argparse.Namespace) -> int:
    """Compute and display the RSI compounding scorecard."""
    scorecard = compute_compounding_scorecard(args.repo)
    if args.json:
        print(json.dumps(scorecard, indent=2))
    else:
        print(format_compounding_scorecard(scorecard))
    return 0


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``compounding-scorecard`` CLI subparser."""
    parser = subparsers.add_parser(
        "compounding-scorecard",
        aliases=["rsi-scorecard"],
        help="Show the RSI compounding scorecard for a repository.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON.",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path.cwd(),
        help="Repository root to inspect",
    )
    parser.set_defaults(func=cmd_compounding_scorecard)
    return parser


COMMAND_SPEC = CommandSpec(
    name="compounding-scorecard",
    help="Show the RSI compounding scorecard for a repository.",
    aliases=("rsi-scorecard",),
    register_parser=register_parser,
    handler=cmd_compounding_scorecard,
    group="rsi",
)
