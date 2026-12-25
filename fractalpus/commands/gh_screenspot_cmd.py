"""Cellular CLI command: ``fractalpus gh-screenspot``."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from fractalpus.commands import CommandSpec


def cmd_gh_screenspot(args: argparse.Namespace) -> int:
    """Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark."""
    from benchmarks.screenspot.runner import (
        _parse_dpi_list,
        run_screenspot_benchmark,
    )

    try:
        dpi_scales = _parse_dpi_list(args.dpi)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    live_jev = bool(args.live_jev or args.mode == "live-jev")
    report = run_screenspot_benchmark(
        resolution_profile=args.resolution,
        dpi_scales=dpi_scales,
        live_jev=live_jev,
        seed=args.seed,
        enable_zoom=bool(args.with_zoom),
    )

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(report.to_json() + "\n", encoding="utf-8")

    if args.format == "markdown":
        sys.stdout.write(report.to_markdown())
    else:
        sys.stdout.write(report.to_json() + "\n")
    return 0


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-screenspot",
        help="Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark suite.",
    )
    p.add_argument(
        "--mode",
        choices=("synthetic", "live-jev"),
        default="synthetic",
        help="Execution mode (default: synthetic).",
    )
    p.add_argument(
        "--live-jev",
        action="store_true",
        help="Run real hosted jev-1.16.0 Vision calls when JEV_API_KEY is set.",
    )
    p.add_argument(
        "--resolution",
        choices=("compact", "1080p", "4k"),
        default="compact",
        help="Logical resolution preset (default: compact).",
    )
    p.add_argument(
        "--dpi",
        default="1.0,1.5,2.0",
        help="Comma-separated DPI scales (default: 1.0,1.5,2.0).",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=2086,
        help="Deterministic fixture seed (default: 2086).",
    )
    p.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    p.add_argument(
        "--output",
        default=None,
        help="Optional file path to write JSON receipt (never committed to git).",
    )
    p.add_argument(
        "--with-zoom",
        action="store_true",
        help="Enable optional coarse-to-fine crop zoom stage hook.",
    )
    p.set_defaults(func=cmd_gh_screenspot)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-screenspot",
    help="Run the ScreenSpot-Pro / OSWorld-style visual grounding benchmark suite.",
    register_parser=register_parser,
    handler=cmd_gh_screenspot,
    group="ghost_hands",
)
