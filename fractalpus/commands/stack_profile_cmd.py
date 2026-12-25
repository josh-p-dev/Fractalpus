"""Cellular CLI command: ``fractalpus stack-profile``.

Self-registers via ``COMMAND_SPEC`` for zero-conflict discovery by
``fractalpus.commands``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.stack_profiler import get_registered_adapters, profile_repo


def _configure_parser(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to profile (default: current directory).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit full stack profile report as JSON.",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        dest="as_markdown",
        help="Emit human-readable Markdown summary.",
    )
    parser.add_argument(
        "--init-overlay",
        action="store_true",
        help="Emit ready-to-merge .ops/fractalpus.json stack/commands/risk_globs overlay.",
    )
    parser.add_argument(
        "--list-adapters",
        action="store_true",
        help="List all self-registered cellular stack adapters.",
    )
    return parser


def cmd_stack_profile(args: argparse.Namespace) -> int:
    if getattr(args, "list_adapters", False):
        adapters = [
            {
                "stack_id": a.stack_id,
                "display_name": a.display_name,
                "priority": a.priority,
            }
            for a in get_registered_adapters()
        ]
        if getattr(args, "as_json", False):
            print(json.dumps({"adapters": adapters}, indent=2))
        else:
            for item in adapters:
                print(f"{item['stack_id']:20s} {item['display_name']} (priority={item['priority']})")
        return 0

    repo_root = Path(getattr(args, "repo_root", ".")).resolve()
    report = profile_repo(repo_root)

    if getattr(args, "init_overlay", False):
        print(json.dumps(report.to_init_overlay(), indent=2))
        return 0
    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2))
        return 0
    if getattr(args, "as_markdown", False):
        print(report.to_markdown(), end="")
        return 0

    # Default concise summary
    print(report.to_markdown(), end="")
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "stack-profile",
        help="Run universal <3s cellular stack auto-profiler on a repository.",
    )
    _configure_parser(p)
    p.set_defaults(func=cmd_stack_profile)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fractalpus stack-profile",
        description="Run universal <3s cellular stack auto-profiler on a repository.",
    )
    _configure_parser(parser)
    args = parser.parse_args(argv)
    return cmd_stack_profile(args)


COMMAND_SPEC = CommandSpec(
    name="stack-profile",
    help="Run universal <3s cellular stack auto-profiler on a repository.",
    register_parser=register_parser,
    handler=cmd_stack_profile,
    group="onboarding",
)
