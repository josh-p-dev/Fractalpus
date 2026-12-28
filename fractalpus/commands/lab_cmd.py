"""Gateway command cell for ``fractalpus lab`` namespace (#3614).

Lists and dispatches experimental, internal, diagnostic, and legacy research
commands dynamically derived from :func:`get_lab_cli_commands`.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec


def _build_lab_json_payload() -> dict[str, Any]:
    from fractalpus.commands.domain_router import LAB_GROUP_ORDER, get_lab_cli_commands

    lab_cmds = get_lab_cli_commands()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in lab_cmds:
        group_name = str(entry.get("lab_group") or "Extensions")
        grouped.setdefault(group_name, []).append(entry)

    ordered_groups: dict[str, list[dict[str, Any]]] = {}
    for group_name in LAB_GROUP_ORDER:
        if group_name in grouped:
            ordered_groups[group_name] = grouped[group_name]
    for group_name in sorted(g for g in grouped if g not in ordered_groups):
        ordered_groups[group_name] = grouped[group_name]

    return {
        "namespace": "lab",
        "total": len(lab_cmds),
        "groups": ordered_groups,
        "commands": lab_cmds,
    }


def dispatch_lab(argv: list[str]) -> int:
    """Dispatch ``fractalpus lab`` help, JSON catalog, or nested verb execution."""
    from fractalpus.commands.domain_router import format_lab_help, resolve_domain_argv

    if not argv or argv[0] in ("-h", "--help"):
        try:
            sys.stdout.write(format_lab_help())
            sys.stdout.flush()
        except BrokenPipeError:
            return 0
        return 0

    if argv[0] == "--json":
        try:
            sys.stdout.write(json.dumps(_build_lab_json_payload(), indent=2) + "\n")
            sys.stdout.flush()
        except BrokenPipeError:
            return 0
        return 0

    resolved, _legacy_hint = resolve_domain_argv(["lab", *argv])
    if not resolved or resolved[0] == "lab":
        print(
            f"error: unknown lab command '{argv[0]}'. Run 'fractalpus lab --help' to list available lab commands.",
            file=sys.stderr,
        )
        return 2

    import fractalpus.cli as fcli

    return int(fcli.main(resolved))


def cmd_lab(args: argparse.Namespace) -> int:
    """Argparse fallback handler for ``fractalpus lab``."""
    return dispatch_lab(list(getattr(args, "lab_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_lab = subparsers.add_parser(
        "lab",
        add_help=False,
        help="Experimental, internal, diagnostic & legacy research commands.",
        description="Experimental, internal, diagnostic & legacy research commands.",
    )
    p_lab.add_argument("lab_args", nargs=argparse.REMAINDER)
    p_lab.set_defaults(func=cmd_lab)
    return p_lab


COMMAND_SPEC = CommandSpec(
    name="lab",
    help="Experimental, internal, diagnostic & legacy research commands.",
    register_parser=register_parser,
    handler=cmd_lab,
    group="lab",
    passthrough=True,
    dispatch=dispatch_lab,
    priority=20,
    tier="gateway",
)

__all__ = ["COMMAND_SPEC", "cmd_lab", "dispatch_lab", "register_parser"]
