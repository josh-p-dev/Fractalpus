"""Drop-in CLI command cell for ``fractalpus depot-crucible``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.crucibles.smartscript_self_healing_crucible import (
    format_self_healing_crucible_report_text,
    run_smartscript_self_healing_crucible,
)
from fractalpus.smartscripts.depot_v040_crucible import (
    format_crucible_report_text,
    run_depot_v040_e2e_crucible,
)


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "depot-crucible",
        help="Run the smartscript-depot v0.4.0 E2E parity and vision-motor crucible",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Optional repository root directory (default: sterile temporary repo)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON crucible receipt",
    )
    parser.add_argument(
        "--self-healing",
        action="store_true",
        default=False,
        help="Run the closed-loop SmartScript self-healing crucible",
    )
    parser.set_defaults(func=cmd_depot_crucible)
    return parser


def cmd_depot_crucible(args: argparse.Namespace) -> int:
    if getattr(args, "self_healing", False):
        receipt = run_smartscript_self_healing_crucible()
        if args.as_json:
            print(json.dumps(receipt, indent=2, sort_keys=True))
        else:
            print(format_self_healing_crucible_report_text(receipt))
        return 0 if receipt.get("ok") else 1

    receipt = run_depot_v040_e2e_crucible(
        repo_root=Path(args.repo) if args.repo else None,
        sterile_temp=(args.repo is None),
    )
    if args.as_json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
    else:
        print(format_crucible_report_text(receipt))
    return 0 if receipt.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="depot-crucible")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_depot_crucible(args)


COMMAND_SPEC = CommandSpec(
    name="depot-crucible",
    help="Run the smartscript-depot v0.4.0 E2E parity and vision-motor crucible",
    register_parser=register_parser,
    handler=cmd_depot_crucible,
    group="smartscripts",
)


if __name__ == "__main__":
    raise SystemExit(main())
