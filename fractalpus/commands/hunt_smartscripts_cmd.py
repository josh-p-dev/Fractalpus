"""Deprecated thin alias forwarding ``fractalpus hunt-smartscripts`` to ``fractalpus smartscripts hunt``."""

from __future__ import annotations

import argparse
import sys

from fractalpus.commands import CommandSpec

_DEPRECATION_NOTICE = (
    "DEPRECATED: 'fractalpus hunt-smartscripts' is deprecated; use 'fractalpus smartscripts hunt' instead."
)


def _dispatch_hunt_smartscripts(forwarded: list[str]) -> int:
    print(_DEPRECATION_NOTICE, file=sys.stderr)
    rest = list(forwarded or [])
    if rest and rest[0] in {"hunt", "scan"}:
        rest = rest[1:]
    from fractalpus.commands.smartscripts_cmd import _dispatch_smartscripts_cli

    return _dispatch_smartscripts_cli(["hunt", *rest])


def cmd_hunt_smartscripts(args: argparse.Namespace) -> int:
    return _dispatch_hunt_smartscripts(list(getattr(args, "hunt_smartscripts_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "hunt-smartscripts",
        add_help=False,
        help="Deprecated alias for 'fractalpus smartscripts hunt'.",
    )
    parser.add_argument("hunt_smartscripts_args", nargs=argparse.REMAINDER)
    parser.set_defaults(func=cmd_hunt_smartscripts)
    return parser


COMMAND_SPEC = CommandSpec(
    name="hunt-smartscripts",
    help="Deprecated alias for 'fractalpus smartscripts hunt'.",
    register_parser=register_parser,
    handler=cmd_hunt_smartscripts,
    passthrough=True,
    dispatch=_dispatch_hunt_smartscripts,
    group="smartscripts",
)
