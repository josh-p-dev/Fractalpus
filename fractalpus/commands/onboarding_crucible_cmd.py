"""Self-registering CLI cell for ``fractalpus onboarding-crucible``."""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.clean_room_onboarding_crucible import (
    run_clean_room_onboarding_crucible,
)
from fractalpus.upgrade_cells.clean_room_upgrade_parity_crucible import (
    run_clean_room_upgrade_parity_crucible,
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
    parser.add_argument(
        "--upgrade-parity",
        dest="upgrade_parity",
        action="store_true",
        default=False,
        help="Run clean-room consumer upgrade & shadow-free doctor parity crucible.",
    )
    parser.set_defaults(func=cmd_onboarding_crucible)
    return parser


def cmd_onboarding_crucible(args: argparse.Namespace) -> int:
    keep_temp = bool(getattr(args, "keep_temp", False))
    if getattr(args, "upgrade_parity", False):
        receipt = run_clean_room_upgrade_parity_crucible(keep_temp=keep_temp)
        if getattr(args, "json", False):
            print(json.dumps(receipt, indent=2))
        else:
            checks = receipt.get("checks") if isinstance(receipt.get("checks"), dict) else {}
            status = "PASS" if receipt.get("ok") else "FAIL"
            lf = "OK" if (checks.get("lockfile_sync") or {}).get("ok") else "FAIL"
            sh = "OK" if (checks.get("shadow_free_cli") or {}).get("ok") else "FAIL"
            dr = "OK" if (checks.get("doctor_parity") or {}).get("ok") else "FAIL"
            print(
                f"[onboarding-crucible --upgrade-parity] {status} | "
                f"lockfile={lf} shadow_free={sh} doctor={dr} | "
                f"duration_ms={receipt.get('duration_ms')}"
            )
        return 0 if receipt.get("ok") else 1

    receipt = run_clean_room_onboarding_crucible(keep_temp=keep_temp)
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
