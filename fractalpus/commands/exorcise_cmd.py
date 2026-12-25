"""Cellular CLI command: ``fractalpus exorcise`` (passthrough to ``fractalpus.exorcist``)."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module


def _dispatch_exorcise(forwarded: list[str]) -> int:
    cli = get_cli_module()
    from fractalpus.exorcist import main as exorcist_main

    try:
        return cli._normalize_exit_code(exorcist_main(forwarded))
    except SystemExit as exc:
        return cli._normalize_exit_code(exc.code)


def cmd_exorcise(args: argparse.Namespace) -> int:
    return _dispatch_exorcise(list(getattr(args, "exorcise_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_exorcise = subparsers.add_parser(
        "exorcise",
        add_help=False,
        help="Forward commands verbatim to fractalpus.exorcist.",
    )
    p_exorcise.add_argument("exorcise_args", nargs=argparse.REMAINDER)
    p_exorcise.set_defaults(func=cmd_exorcise)
    return p_exorcise


COMMAND_SPEC = CommandSpec(
    name="exorcise",
    help="Forward commands verbatim to fractalpus.exorcist.",
    register_parser=register_parser,
    handler=cmd_exorcise,
    passthrough=True,
    dispatch=_dispatch_exorcise,
    group="hygiene",
)
