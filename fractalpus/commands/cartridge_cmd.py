"""Cellular CLI command: ``fractalpus cartridge`` (passthrough to ``fractalpus.cartridges.__main__``)."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _dispatch_cartridge(forwarded: list[str]) -> int:
    cli = get_cli_module()
    mod = cli._import_fractalpus_module("cartridges.__main__")
    return cli._invoke_module_main_with_prog(
        mod,
        mod.main,
        forwarded,
        prog_label="fractalpus cartridge",
    )


def cmd_cartridge(args: argparse.Namespace) -> int:
    return _dispatch_cartridge(list(getattr(args, "cartridge_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_cartridge = subparsers.add_parser(
        "cartridge",
        aliases=("cartridges",),
        add_help=False,
        help="Forward commands to fractalpus.cartridges.__main__.",
    )
    p_cartridge.add_argument("cartridge_args", nargs=argparse.REMAINDER)
    p_cartridge.set_defaults(func=cmd_cartridge)
    return p_cartridge


COMMAND_SPEC = CommandSpec(
    name="cartridge",
    aliases=("cartridges",),
    help="Forward commands to fractalpus.cartridges.__main__.",
    register_parser=register_parser,
    handler=cmd_cartridge,
    passthrough=True,
    dispatch=_dispatch_cartridge,
    group="specialization",
)
