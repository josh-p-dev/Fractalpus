"""Self-registering CLI cell for ``fractalpus telemetry``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.mission_control.data import build_telemetry_hud_summary

_HELP = "Show plain-English live token, cache-hit savings, cost USD, and P50/P95 latency telemetry HUD"


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the ``telemetry`` subcommand parser."""
    parser = subparsers.add_parser("telemetry", help=_HELP, description=_HELP)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON telemetry summary.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Optional repository root override for reading local telemetry receipts.",
    )
    parser.set_defaults(func=cmd_telemetry)
    return parser


def _format_plain_hud(summary: dict[str, Any]) -> str:
    if not summary.get("observed"):
        return "Telemetry HUD: No telemetry recorded yet."
    tokens = summary["tokens"]
    savings = summary["cache_savings"]
    lat = summary["latency_ms"]
    if lat["sample_count"] > 0 and lat["p50"] is not None and lat["p95"] is not None:
        lat_line = f"  Latency:       p50={lat['p50']:.1f} ms | p95={lat['p95']:.1f} ms ({lat['sample_count']} samples)"
    else:
        lat_line = "  Latency:       no latency samples recorded yet"
    return "\n".join(
        [
            "Telemetry HUD",
            f"  Records:       {summary['record_count']}",
            f"  Tokens:        {tokens['total']:,} total ({tokens['input']:,} in, {tokens['output']:,} out, {tokens['cache_read']:,} cache)",
            f"  Cache Savings: {savings['tokens']:,} tokens (${savings['usd']:.4f})",
            f"  Cost USD:      ${summary['cost_usd']:.4f}",
            lat_line,
        ]
    )


def cmd_telemetry(args: argparse.Namespace) -> int:
    """Print the plain-English or JSON telemetry HUD summary."""
    repo_root = getattr(args, "repo_root", None)
    summary = build_telemetry_hud_summary(repo_root=repo_root)
    if getattr(args, "json", False):
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(_format_plain_hud(summary))
    return 0


COMMAND_SPEC = CommandSpec(
    name="telemetry",
    help=_HELP,
    register_parser=register_parser,
    handler=cmd_telemetry,
    group="telemetry",
)
