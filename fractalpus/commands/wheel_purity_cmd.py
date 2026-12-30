"""Drop-in CLI command cell for ``fractalpus wheel-purity``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.wheel_import_bridge import (
    audit_clean_room_imports,
    format_audit_report_text,
    resolve_config_loader,
)


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "wheel-purity",
        help="Audit CLI command cells for clean-room site-packages wheel import purity",
    )
    parser.add_argument(
        "--commands-dir",
        default=None,
        help="Optional directory of *_cmd.py modules to audit (defaults to fractalpus/commands)",
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Run static AST scan only without spawning the clean-room subprocess",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=120.0,
        help="Timeout in seconds for the clean-room subprocess audit (default: 120)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON audit output",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero when static violations or clean-room scripts.* warnings are found",
    )
    parser.set_defaults(func=cmd_wheel_purity)
    return parser


def cmd_wheel_purity(args: argparse.Namespace) -> int:
    report = audit_clean_room_imports(
        commands_dir=args.commands_dir,
        static_only=bool(args.static_only),
        timeout_seconds=float(args.timeout_seconds),
    )
    report["config_loader_resolved"] = resolve_config_loader() is not None
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_audit_report_text(report))

    if args.strict and not report.get("clean_room_passed", False):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wheel-purity")
    subparsers = parser.add_subparsers(dest="_cmd")
    cmd_parser = register_parser(subparsers)
    args = cmd_parser.parse_args(argv)
    return cmd_wheel_purity(args)


COMMAND_SPEC = CommandSpec(
    name="wheel-purity",
    help="Audit CLI command cells for clean-room site-packages wheel import purity",
    register_parser=register_parser,
    handler=cmd_wheel_purity,
    group="packaging",
)


if __name__ == "__main__":
    raise SystemExit(main())
