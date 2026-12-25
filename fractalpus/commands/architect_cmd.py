"""Cellular CLI command: ``fractalpus architect`` (passthrough to ``fractalpus.architect.__main__``)."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _dispatch_architect(forwarded: list[str]) -> int:
    cli = get_cli_module()
    arch_mod = cli._import_fractalpus_module("architect.__main__")
    return cli._invoke_module_main_with_prog(
        arch_mod,
        arch_mod.main,
        forwarded,
        prog_label="fractalpus architect",
    )


def cmd_architect(args: argparse.Namespace) -> int:
    return _dispatch_architect(list(getattr(args, "architect_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_architect = subparsers.add_parser(
        "architect",
        add_help=False,
        help="Polyglot contention radar and strangler modularization planner.",
    )
    p_architect.add_argument("architect_args", nargs=argparse.REMAINDER)
    p_architect.set_defaults(func=cmd_architect)
    return p_architect


COMMAND_SPEC = CommandSpec(
    name="architect",
    help="Polyglot contention radar and strangler modularization planner.",
    register_parser=register_parser,
    handler=cmd_architect,
    passthrough=True,
    dispatch=_dispatch_architect,
    group="architecture",
)
