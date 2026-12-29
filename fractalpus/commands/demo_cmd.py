"""CLI command cell for ``fractalpus demo`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "demo",
        help="Run a 10-second offline $0 readiness tour of your repository",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository directory to inspect (default: current directory)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    parser.set_defaults(func=cmd_demo)
    return parser


def cmd_demo(args: argparse.Namespace) -> int:
    from fractalpus.demo_tour import format_demo_tour, run_demo_tour

    report = run_demo_tour(getattr(args, "repo_root", "."))
    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_demo_tour(report))
    return 0


COMMAND_SPEC = CommandSpec(
    name="demo",
    help="Run a 10-second offline $0 readiness tour of your repository",
    register_parser=register_parser,
    handler=cmd_demo,
    group="onboarding",
)
