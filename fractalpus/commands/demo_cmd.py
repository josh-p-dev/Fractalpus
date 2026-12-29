"""CLI command cell for ``fractalpus demo`` (sterile top-level imports)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "demo",
        help="Run a 10-second offline $0 readiness tour of your repository",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository directory to inspect (default: current directory)",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List discovered SmartScript packs only.",
    )
    parser.set_defaults(func=cmd_demo)
    return parser


def cmd_demo(args: argparse.Namespace) -> int:
    if getattr(args, "list", False):
        from pathlib import Path

        from fractalpus.demo_tour import _probe_smartscripts

        probe = _probe_smartscripts(Path(getattr(args, "repo_root", ".")).resolve())
        packs = probe.get("packs", [])
        source = probe.get("source", "none")
        if getattr(args, "as_json", False):
            payload = {
                "schema": "fractalpus.demo.packs.v1",
                "source": source,
                "packs_dir": probe.get("packs_dir"),
                "count": len(packs),
                "packs": packs,
            }
            print(json.dumps(payload, indent=2))
        else:
            print(f"SmartScript Packs ({len(packs)} found, source={source}):")
            for pack in packs:
                marker = "* " if pack.get("highlighted") else ""
                print(f"{marker}{pack['id']} ({pack['path']}) - {pack['name']}")
        return 0

    from fractalpus.demo_tour import format_demo_tour, run_demo_tour

    report = run_demo_tour(getattr(args, "repo_root", "."))
    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_demo_tour(report))
    return 0


COMMAND_SPEC = CommandSpec(
    name="demo",
    help="Run a 10-second offline $0 readiness tour of your repository",
    register_parser=register_parser,
    handler=cmd_demo,
    group="onboarding",
)
