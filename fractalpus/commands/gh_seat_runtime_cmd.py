"""Drop-in CLI command cell: ``fractalpus gh-seat-runtime``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
Delegates to ``fractalpus.ghost_hands.seat_runtime`` and
``fractalpus.ghost_hands.perception``.
"""

from __future__ import annotations

import argparse
import json
import sys

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.perception import dispatch_perception
from fractalpus.ghost_hands.seat_runtime import dispatch_seat_runtime


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-seat-runtime",
        help="Inspect Ghost Hands seat runtime surfaces, headroom, and perception.",
    )
    sub = parser.add_subparsers(dest="runtime_action", required=True)
    sub.add_parser("status", help="Show seat runtime status and headroom.")
    sub.add_parser("probe", help="Probe live host headroom and available surfaces.")
    sub.add_parser("list-surfaces", help="List registered seat surface kinds.")
    sub.add_parser("perception-status", help="Show Ghost Hands perception module status.")
    delta_parser = sub.add_parser(
        "pixel-delta",
        help="Compute pixel delta between two PNG frames.",
    )
    delta_parser.add_argument("before", help="Path to before PNG file.")
    delta_parser.add_argument("after", help="Path to after PNG file.")
    parser.set_defaults(func=cmd_gh_seat_runtime)
    return parser


def cmd_gh_seat_runtime(args: argparse.Namespace) -> int:
    action = getattr(args, "runtime_action", "status")
    try:
        if action in {"status", "probe", "list-surfaces"}:
            result = dispatch_seat_runtime(action)
        elif action == "perception-status":
            result = dispatch_perception("status")
        elif action == "pixel-delta":
            result = dispatch_perception("pixel-delta", before=args.before, after=args.after)
        else:
            result = {"ok": False, "error": f"Unknown gh-seat-runtime action: {action!r}"}
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


COMMAND_SPEC = CommandSpec(
    name="gh-seat-runtime",
    help="Inspect Ghost Hands seat runtime surfaces, headroom, and perception.",
    register_parser=register_parser,
    handler=cmd_gh_seat_runtime,
    group="ghost_hands",
)
