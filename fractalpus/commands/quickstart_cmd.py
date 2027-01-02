"""Self-registering CLI command cell for ``fractalpus quickstart`` 2.0."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``quickstart`` CLI command."""
    p = subparsers.add_parser(
        "quickstart",
        help="Guided zero-config setup generating .ops/fractalpus.json and .ops/pcp/project.md.",
    )
    p.add_argument(
        "--repo",
        default=".",
        help="Target repository directory (default: current directory).",
    )
    p.add_argument(
        "--non-interactive",
        action="store_true",
        help="Accept detected defaults without prompting.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show planned files and settings without writing to disk.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing managed .ops/ files.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    p.set_defaults(func=cmd_quickstart)
    return p


def cmd_quickstart(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus quickstart``."""
    from fractalpus.onboarding.quickstart_v2 import (
        format_quickstart_summary,
        run_quickstart,
    )

    result = run_quickstart(
        repo=args.repo,
        non_interactive=bool(args.non_interactive),
        dry_run=bool(args.dry_run),
        force=bool(args.force),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_quickstart_summary(result))
    return 0 if result.get("ok") else 1


COMMAND_SPEC = CommandSpec(
    name="quickstart",
    help="Guided zero-config setup generating .ops/fractalpus.json and .ops/pcp/project.md.",
    register_parser=register_parser,
    handler=cmd_quickstart,
    group="onboarding",
)
