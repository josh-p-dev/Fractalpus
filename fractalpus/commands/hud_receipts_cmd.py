"""Drop-in CLI command cell: ``fractalpus hud-receipts``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.vitals.live_hud_receipt_generator import (
    autopilot_tick_refresh_hud,
    refresh_live_hud_receipts,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "hud-receipts",
        help="Generate atomic live Organism HUD receipts and multi-seat headroom telemetry.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to refresh (default: current directory).",
    )
    parser.add_argument(
        "--gpu-preference",
        default=None,
        help="Optional GPU preference to preserve (e.g., auto, cpu, 0).",
    )
    parser.add_argument(
        "--autopilot-tick",
        action="store_true",
        help="Run via the Autopilot-tick HUD refresh hook.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON receipt summary.",
    )
    parser.set_defaults(func=cmd_hud_receipts)
    return parser


def cmd_hud_receipts(args: argparse.Namespace) -> int:
    if getattr(args, "autopilot_tick", False):
        result = autopilot_tick_refresh_hud(
            args.repo_root,
            gpu_preference=getattr(args, "gpu_preference", None),
        )
    else:
        result = refresh_live_hud_receipts(
            args.repo_root,
            gpu_preference=getattr(args, "gpu_preference", None),
        )

    if getattr(args, "as_json", False):
        print(json.dumps(result, indent=2))
    else:
        status = "OK" if result["ok"] else "DEGRADED"
        print(
            f"HUD receipts refreshed [{status}] | unavailable_cells={result['unavailable_count']} "
            f"| snapshot={result['receipt_paths']['live_hud_snapshot']}"
        )
    return 0 if result["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="hud-receipts",
    help="Generate atomic live Organism HUD receipts and multi-seat headroom telemetry.",
    register_parser=register_parser,
    handler=cmd_hud_receipts,
    group="vitals",
)
