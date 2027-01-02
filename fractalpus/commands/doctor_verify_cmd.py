"""Self-registering CLI command cell: ``fractalpus doctor-verify``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.commands.cli_cells.doctor_verify_loop_cell import (
    format_doctor_verify_human,
    run_doctor_verify_loop,
)


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"Expected integer >= 1, got {raw}")
    return value


def cmd_doctor_verify(args: argparse.Namespace) -> int:
    """Execute the closed-loop ``fractalpus doctor-verify`` self-healing engine."""
    repo_dir = (
        Path(args.repo).expanduser().resolve()
        if getattr(args, "repo", None)
        else Path.cwd().resolve()
    )
    fix = bool(getattr(args, "fix", False))
    dry_run = bool(getattr(args, "dry_run", False))
    max_passes = int(getattr(args, "max_passes", 5))
    as_json = bool(getattr(args, "json", False))

    receipt = run_doctor_verify_loop(
        repo_dir,
        fix=fix,
        dry_run=dry_run,
        max_passes=max_passes,
    )

    if as_json:
        print(json.dumps(receipt, indent=2), flush=True)
    else:
        print(format_doctor_verify_human(receipt), flush=True)

    return 0 if receipt["ok"] else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``doctor-verify`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "doctor-verify",
        help="Run bounded closed-loop diagnose -> repair -> re-diagnose verification.",
    )
    parser.add_argument(
        "--fix",
        action="store_true",
        help="Apply safe self-repairs between diagnostic passes.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned repairs with zero disk mutations across all passes.",
    )
    parser.add_argument(
        "--max-passes",
        type=_positive_int,
        default=5,
        help="Maximum number of diagnose/repair passes to run (must be >= 1).",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository directory to diagnose and verify.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output structured JSON receipt.",
    )
    parser.set_defaults(func=cmd_doctor_verify)
    return parser


COMMAND_SPEC = CommandSpec(
    name="doctor-verify",
    help="Run bounded closed-loop diagnose -> repair -> re-diagnose verification.",
    register_parser=register_parser,
    handler=cmd_doctor_verify,
    group="core",
)
