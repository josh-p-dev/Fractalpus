"""Cellular CLI command: ``fractalpus architect`` (scan, plan, modularize, cones, apply)."""

from __future__ import annotations

import argparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

_UNIFIED_HELP = """\
usage: fractalpus architect <subcommand> [options]

Polyglot contention radar, AST conflict cones, and Strangler-Fig refactoring engine.

subcommands:
  scan        Scan a repository for hot contention files and Parallelism Score.
  plan        Generate a non-destructive Strangler-Fig split plan for a target file.
  modularize  Plan or stage Strangler-Fig modularization across repository targets.
  cones       Compute AST-level symbol conflict cones for parallel edit planning.
  apply       Apply automated Strangler-Fig extraction with verification and atomic rollback.

Run `fractalpus architect <subcommand> --help` for subcommand options.
"""


def _dispatch_architect(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help"):
        print(_UNIFIED_HELP, end="")
        return 0

    if forwarded[0] in ("scan", "cones"):
        from fractalpus.cli_native_portal import try_native_cli_hotpath

        native_rc = try_native_cli_hotpath(["architect", *forwarded])
        if native_rc is not None:
            return int(native_rc)

    cli = get_cli_module()
    subcmd = forwarded[0]

    if subcmd == "cones":
        cones_mod = cli._import_fractalpus_module("architect.ast_conflict_cones")
        return cli._invoke_module_main_with_prog(
            cones_mod,
            cones_mod.main,
            forwarded[1:],
            prog_label="fractalpus architect cones",
        )

    if subcmd == "apply":
        applier_mod = cli._import_fractalpus_module("architect.strangler_applier")
        return cli._invoke_module_main_with_prog(
            applier_mod,
            applier_mod.main,
            forwarded[1:],
            prog_label="fractalpus architect apply",
        )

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
        help="Polyglot contention radar, AST conflict cones, and strangler refactoring engine.",
    )
    p_architect.add_argument("architect_args", nargs=argparse.REMAINDER)
    p_architect.set_defaults(func=cmd_architect)
    return p_architect


COMMAND_SPEC = CommandSpec(
    name="architect",
    help="Polyglot contention radar, AST conflict cones, and strangler refactoring engine.",
    register_parser=register_parser,
    handler=cmd_architect,
    passthrough=True,
    dispatch=_dispatch_architect,
    group="architecture",
)
