"""Drop-in CLI command cell: ``fractalpus organism-hud``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.rsi.organism_hud import collect_organism_hud, render_organism_hud


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "organism-hud",
        help="Display the 1-screen Living Organism Executive HUD and JSON proof receipt.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON proof receipt.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to inspect (default: current directory).",
    )
    parser.set_defaults(func=cmd_organism_hud)
    return parser


def cmd_organism_hud(args: argparse.Namespace) -> int:
    snapshot = collect_organism_hud(args.repo_root)
    if args.as_json:
        print(json.dumps(snapshot.to_dict(), indent=2))
    else:
        print(render_organism_hud(snapshot))
    return 0


COMMAND_SPEC = CommandSpec(
    name="organism-hud",
    help="Display the 1-screen Living Organism Executive HUD and JSON proof receipt.",
    register_parser=register_parser,
    handler=cmd_organism_hud,
    group="rsi",
)
