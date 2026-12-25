"""Cellular CLI command: ``fractalpus board`` (passthrough to ``gh_board``)."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _dispatch_board(forwarded: list[str]) -> int:
    cli = get_cli_module()
    return cli._dispatch_script_main("gh_board", forwarded, prog_label="fractalpus board", pass_argv=True)


def cmd_board(args: argparse.Namespace) -> int:
    return _dispatch_board(list(getattr(args, "board_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_board = subparsers.add_parser("board", add_help=False, help="Forward commands verbatim to gh_board.")
    p_board.add_argument("board_args", nargs=argparse.REMAINDER)
    p_board.set_defaults(func=cmd_board)
    return p_board


COMMAND_SPEC = CommandSpec(
    name="board",
    help="Forward commands verbatim to gh_board.",
    register_parser=register_parser,
    handler=cmd_board,
    passthrough=True,
    dispatch=_dispatch_board,
    group="org",
)
