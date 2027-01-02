"""CLI command cell for the MM-1 (#9968) Executable Docs & Cold-Wheel gate."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.vitals.verify_docs_and_cold_wheel import run_gate


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``docs-cold-wheel`` CLI command."""
    parser = subparsers.add_parser(
        "docs-cold-wheel",
        help="Run the MM-1 executable docs & isolated cold-wheel verification gate.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root directory (default: auto-detected).",
    )
    parser.add_argument(
        "--wheel",
        type=Path,
        default=None,
        help="Optional pre-built wheel (.whl) path (builds offline when omitted).",
    )
    parser.add_argument(
        "--skip-cold-wheel",
        action="store_true",
        help="Skip building/probing the isolated cold wheel.",
    )
    parser.add_argument(
        "--skip-commands",
        action="store_true",
        help="Skip executing extracted documentation CLI commands.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="Per-command execution timeout in seconds (default: 30.0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON report to stdout.",
    )
    parser.set_defaults(func=cmd_docs_cold_wheel)
    return parser


def cmd_docs_cold_wheel(args: argparse.Namespace) -> int:
    """Execute the MM-1 executable docs & cold-wheel gate."""
    report = run_gate(
        args.repo_root,
        wheel_path=args.wheel,
        run_cold_wheel=not args.skip_cold_wheel,
        execute_commands=not args.skip_commands,
        timeout_s=args.timeout,
    )
    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(
            f"[MM-1] status={report.status} commands={len(report.commands_extracted)} "
            f"errors={len(report.errors)}"
        )
        for err in report.errors:
            print(f"  - {err}")
    return report.exit_code


COMMAND_SPEC = CommandSpec(
    name="docs-cold-wheel",
    help="Run the MM-1 executable docs & isolated cold-wheel verification gate.",
    register_parser=register_parser,
    handler=cmd_docs_cold_wheel,
    group="vitals",
)
