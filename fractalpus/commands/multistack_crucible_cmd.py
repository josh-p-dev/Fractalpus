"""Self-registering CLI cell for ``fractalpus multistack-crucible``."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.multistack_cleanroom_suite import (
    SUPPORTED_STACKS,
    run_multistack_cleanroom_suite,
)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "multistack-crucible",
        help="Run clean-room multi-stack (python, node, rust, blood) lifecycle crucible suite.",
    )
    parser.add_argument(
        "--stacks",
        default=",".join(SUPPORTED_STACKS),
        help="Comma-separated list of stacks to exercise (default: python,node,rust,blood).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit full JSON crucible receipt.",
    )
    parser.add_argument(
        "--keep-temp",
        dest="keep_temp",
        action="store_true",
        default=False,
        help="Retain temporary sterile crucible directories for inspection.",
    )
    parser.set_defaults(func=cmd_multistack_crucible)
    return parser


def cmd_multistack_crucible(args: argparse.Namespace) -> int:
    raw_stacks = str(getattr(args, "stacks", "") or "").strip()
    stacks = [s.strip() for s in raw_stacks.split(",") if s.strip()] if raw_stacks else None
    receipt = run_multistack_cleanroom_suite(
        stacks=stacks,
        keep_temp=bool(getattr(args, "keep_temp", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(receipt, indent=2))
    else:
        status = "PASS" if receipt.get("ok") else "FAIL"
        stack_map = receipt.get("stacks") if isinstance(receipt.get("stacks"), dict) else {}
        parts = [
            f"{name}={'OK' if (info or {}).get('ok') else 'FAIL'}"
            for name, info in stack_map.items()
        ]
        summary = " ".join(parts) if parts else "none"
        print(
            f"[multistack-crucible] {status} | {summary} | "
            f"duration_ms={receipt.get('duration_ms')}"
        )
    return 0 if receipt.get("ok") else 1


COMMAND_SPEC = CommandSpec(
    name="multistack-crucible",
    help="Run clean-room multi-stack (python, node, rust, blood) lifecycle crucible suite.",
    register_parser=register_parser,
    handler=cmd_multistack_crucible,
    group="onboarding",
)
