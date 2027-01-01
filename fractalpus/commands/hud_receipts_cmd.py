"""Drop-in CLI command cell: ``fractalpus hud-receipts``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.vitals.live_hud_receipt_generator import (
    autopilot_tick_refresh_hud,
    generate_plain_english_hud_snapshot,
    refresh_live_hud_receipts,
    render_hud_snapshot_markdown,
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
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Emit plain-English, Bucket-A redacted Markdown HUD snapshot.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output file path to write the rendered JSON or Markdown snapshot.",
    )
    parser.set_defaults(func=cmd_hud_receipts)
    return parser


def cmd_hud_receipts(args: argparse.Namespace) -> int:
    output_path = getattr(args, "output", None)
    if getattr(args, "markdown", False):
        snapshot = generate_plain_english_hud_snapshot(args.repo_root)
        rendered = render_hud_snapshot_markdown(snapshot)
        if output_path:
            target = Path(output_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered, encoding="utf-8", newline="\n")
        print(rendered, end="")
        return 0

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
        rendered_json = json.dumps(result, indent=2) + "\n"
        if output_path:
            target = Path(output_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered_json, encoding="utf-8", newline="\n")
        print(rendered_json, end="")
    else:
        status = "OK" if result["ok"] else "DEGRADED"
        line = (
            f"HUD receipts refreshed [{status}] | unavailable_cells={result['unavailable_count']} "
            f"| snapshot={result['receipt_paths']['live_hud_snapshot']}"
        )
        if output_path:
            target = Path(output_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(line + "\n", encoding="utf-8", newline="\n")
        print(line)
    return 0 if result["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="hud-receipts",
    help="Generate atomic live Organism HUD receipts and multi-seat headroom telemetry.",
    register_parser=register_parser,
    handler=cmd_hud_receipts,
    group="vitals",
)
