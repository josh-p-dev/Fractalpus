"""Cellular CLI command: ``fractalpus smartscripts`` (passthrough to ``fractalpus.smartscripts.__main__``)."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _dispatch_smartscripts(forwarded: list[str]) -> int:
    cli = get_cli_module()
    ss_mod = cli._import_fractalpus_module("smartscripts.__main__")
    return cli._invoke_module_main_with_prog(
        ss_mod,
        ss_mod.main,
        forwarded,
        prog_label="fractalpus smartscripts",
    )


def cmd_smartscripts(args: argparse.Namespace) -> int:
    return _dispatch_smartscripts(list(getattr(args, "smartscripts_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_smartscripts = subparsers.add_parser(
        "smartscripts",
        add_help=False,
        help="Forward commands to fractalpus.smartscripts.__main__.",
    )
    p_smartscripts.add_argument("smartscripts_args", nargs=argparse.REMAINDER)
    p_smartscripts.set_defaults(func=cmd_smartscripts)
    return p_smartscripts


COMMAND_SPEC = CommandSpec(
    name="smartscripts",
    help="Forward commands to fractalpus.smartscripts.__main__.",
    register_parser=register_parser,
    handler=cmd_smartscripts,
    passthrough=True,
    dispatch=_dispatch_smartscripts,
    group="automation",
)
