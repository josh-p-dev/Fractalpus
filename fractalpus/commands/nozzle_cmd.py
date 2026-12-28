"""Cellular CLI command: ``fractalpus nozzle`` (Gen-3 Harness-Killer SmartScript nozzles)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def _safe_discover_nozzles() -> dict[str, Any]:
    try:
        from fractalpus.smartscripts.nozzles import discover_nozzles
    except ImportError:
        return {}
    return discover_nozzles()


def _safe_list_nozzle_specs() -> list[dict[str, str]]:
    try:
        from fractalpus.smartscripts.nozzles import list_nozzle_specs
    except ImportError:
        return []
    return list_nozzle_specs()


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    nozzle_parser = subparsers.add_parser(
        "nozzle",
        help="Run Gen-3 Harness-Killer SmartScript nozzles (board-batch, blind-council, verify-slice)",
    )
    nozzle_subparsers = nozzle_parser.add_subparsers(dest="nozzle_name")

    list_parser = nozzle_subparsers.add_parser(
        "list",
        help="List all discovered SmartScript nozzles.",
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        help="Emit discovered nozzle specifications as JSON.",
    )

    for mod in _safe_discover_nozzles().values():
        register_subparser = getattr(mod, "register_subparser", None)
        if callable(register_subparser):
            register_subparser(nozzle_subparsers)

    nozzle_parser.set_defaults(func=cmd_nozzle, _nozzle_parser=nozzle_parser)
    return nozzle_parser


def cmd_nozzle(args: argparse.Namespace) -> int:
    nozzle_name = getattr(args, "nozzle_name", None)
    if not nozzle_name:
        parser = getattr(args, "_nozzle_parser", None)
        if parser is not None:
            parser.print_help()
        return 0

    if nozzle_name == "list":
        specs = _safe_list_nozzle_specs()
        if getattr(args, "json", False):
            print(json.dumps({"nozzles": specs}, indent=2))
        else:
            if not specs:
                print("No nozzles discovered.")
            else:
                for spec in specs:
                    print(f"{spec['cli_name']} ({spec['id']}): {spec['summary']}")
        return 0

    handler = getattr(args, "nozzle_handler", None)
    if callable(handler):
        return int(handler(args))

    nozzles = _safe_discover_nozzles()
    mod = nozzles.get(nozzle_name)
    if mod is not None:
        mod_handler = getattr(mod, "handle_cli", None)
        if callable(mod_handler):
            return int(mod_handler(args))

    parser = getattr(args, "_nozzle_parser", None)
    if parser is not None:
        parser.print_help()
    return 2


COMMAND_SPEC = CommandSpec(
    name="nozzle",
    help="Run Gen-3 Harness-Killer SmartScript nozzles (board-batch, blind-council, verify-slice)",
    register_parser=register_parser,
    handler=cmd_nozzle,
    group="smartscripts",
)
