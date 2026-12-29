"""Self-registering CLI command cell for ``fractalpus script-hunt``."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec


def _build_hunt_argv(args: argparse.Namespace) -> list[str]:
    argv: list[str] = []
    if getattr(args, "trace", None):
        argv.extend(["--trace", str(args.trace)])
    if getattr(args, "repo_root", None):
        argv.extend(["--repo-root", str(args.repo_root)])
    min_count = getattr(args, "min_count", 2)
    if min_count is not None:
        argv.extend(["--min-count", str(min_count)])
    min_steps = getattr(args, "min_steps", 2)
    if min_steps is not None:
        argv.extend(["--min-steps", str(min_steps)])
    max_steps = getattr(args, "max_steps", 5)
    if max_steps is not None:
        argv.extend(["--max-steps", str(max_steps)])
    if getattr(args, "approve", None):
        argv.extend(["--approve", str(args.approve)])
    if getattr(args, "output_dir", None):
        argv.extend(["--output-dir", str(args.output_dir)])
    if getattr(args, "store_dir", None):
        argv.extend(["--store-dir", str(args.store_dir)])
    if getattr(args, "json", False):
        argv.append("--json")
    return argv


def _add_hunt_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument("--trace", metavar="PATH", help="Path to local trace JSONL file.")
    parser.add_argument("--repo-root", metavar="PATH", help="Repository root path.")
    parser.add_argument("--min-count", metavar="N", type=int, default=2, help="Minimum pattern occurrences.")
    parser.add_argument("--min-steps", metavar="N", type=int, default=2, help="Minimum steps per pattern.")
    parser.add_argument("--max-steps", metavar="N", type=int, default=5, help="Maximum steps per pattern.")
    parser.add_argument("--approve", metavar="CANDIDATE_ID", help="Approve a draft candidate by ID.")
    parser.add_argument("--output-dir", metavar="PATH", help="Directory for drafted scripts.")
    parser.add_argument("--store-dir", metavar="PATH", help="Directory for approved SmartScripts store.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    return parser


def cmd_hunt(args: argparse.Namespace) -> int:
    """Lazily dispatch ``script-hunt`` / ``hunt`` subcommand."""
    from fractalpus.smartscripts import script_hunter_cli

    return int(script_hunter_cli.main(_build_hunt_argv(args)))


def register_hunt_subparser(subparsers: Any, *, name: str = "hunt") -> argparse.ArgumentParser:
    """Reusable helper to attach a ``hunt`` subparser under any parent command."""
    hunt = subparsers.add_parser(
        name,
        help="Mine repeated command patterns from local traces into draft SmartScripts.",
    )
    _add_hunt_arguments(hunt)
    hunt.set_defaults(func=cmd_hunt)
    return hunt


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the top-level ``script-hunt`` command parser."""
    parser = subparsers.add_parser(
        "script-hunt",
        help="Hunt and approve reusable SmartScripts from local traces.",
    )
    _add_hunt_arguments(parser)
    parser.set_defaults(func=cmd_hunt)
    return parser


COMMAND_SPEC = CommandSpec(
    name="script-hunt",
    group="smartscripts",
    help="Hunt and approve reusable SmartScripts from local traces.",
    register_parser=register_parser,
    handler=cmd_hunt,
    passthrough=False,
)
