"""Self-registering CLI cell for ``fractalpus onboarding-crucible``."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.clean_room_onboarding_crucible import (
    run_clean_room_onboarding_crucible,
)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "onboarding-crucible",
        help="Run clean-room end-user onboarding, opt-in/opt-out, and auto-upgrade rollback crucible.",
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
    parser.set_defaults(func=cmd_onboarding_crucible)
    return parser


def cmd_onboarding_crucible(args: argparse.Namespace) -> int:
    receipt = run_clean_room_onboarding_crucible(keep_temp=bool(getattr(args, "keep_temp", False)))
    if getattr(args, "json", False):
        print(json.dumps(receipt, indent=2))
    else:
        paths = receipt.get("paths") if isinstance(receipt.get("paths"), dict) else {}
        status = "PASS" if receipt.get("ok") else "FAIL"
        pa = "OK" if (paths.get("path_a") or {}).get("ok") else "FAIL"
        pb = "OK" if (paths.get("path_b") or {}).get("ok") else "FAIL"
        pc = "OK" if (paths.get("path_c") or {}).get("ok") else "FAIL"
        print(
            f"[onboarding-crucible] {status} | path_a={pa} path_b={pb} path_c={pc} | "
            f"duration_ms={receipt.get('duration_ms')}"
        )
    return 0 if receipt.get("ok") else 1


COMMAND_SPEC = CommandSpec(
    name="onboarding-crucible",
    help="Run clean-room end-user onboarding, opt-in/opt-out, and auto-upgrade rollback crucible.",
    register_parser=register_parser,
    handler=cmd_onboarding_crucible,
    group="onboarding",
)
