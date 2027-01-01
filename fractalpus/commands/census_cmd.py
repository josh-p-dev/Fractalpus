"""Drop-in CLI command cell for ``fractalpus census``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command

_HELP = "Run the 10-check Live Reality Census against a repository"


def _build_parser(name: str, subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        name,
        help=_HELP,
        description=_HELP,
    )
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON report")
    parser.add_argument(
        "--no-fail",
        action="store_true",
        help="Exit 0 even when census checks fail",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Deprecated alias; failing census now exits non-zero by default",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Repository root to audit (default: current directory)",
    )
    parser.set_defaults(func=cmd_census)
    return parser


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    return _build_parser("census", subparsers)


@register_command(
    name="census",
    help=_HELP,
    register_parser=register_parser,
    group="vitals",
)
def cmd_census(args: argparse.Namespace) -> int:
    from fractalpus.vitals.live_reality_census import (
        format_census_report,
        run_live_reality_census,
    )

    report = run_live_reality_census(args.repo_root)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_census_report(report))
    if not report.get("overall_ok") and not getattr(args, "no_fail", False):
        return 1
    return 0
