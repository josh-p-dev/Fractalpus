"""CLI command cell for ``fractalpus start`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "start",
        help="Run the 60-second offline Day-0 onboarding wizard",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository directory to onboard (default: current directory)",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Skip interactive prompts and apply safe defaults",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit clean machine-readable JSON receipt on stdout",
    )
    parser.add_argument(
        "--skip-demo",
        action="store_true",
        help="Skip the 10-second offline demo tour preview",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing .ops/fractalpus.json with starter defaults",
    )
    parser.set_defaults(func=cmd_start)
    return parser


def cmd_start(args: argparse.Namespace) -> int:
    from fractalpus.onboarding.wizard import format_wizard_receipt, run_start_wizard

    receipt = run_start_wizard(
        repo_root=getattr(args, "repo_root", "."),
        non_interactive=bool(getattr(args, "non_interactive", False)),
        skip_demo=bool(getattr(args, "skip_demo", False)),
        force=bool(getattr(args, "force", False)),
        as_json=bool(getattr(args, "as_json", False)),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(receipt, indent=2))
    else:
        print(format_wizard_receipt(receipt))
    return 0 if receipt.get("ok", False) else 1


COMMAND_SPEC = CommandSpec(
    name="start",
    help="Run the 60-second offline Day-0 onboarding wizard",
    register_parser=register_parser,
    handler=cmd_start,
    group="onboarding",
)
