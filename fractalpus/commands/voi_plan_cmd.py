"""Cellular CLI command: ``fractalpus voi-plan``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.voi_planner import VoIScoutAllocator, scan_repo_targets


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "voi-plan",
        help="Active-Inference Value-of-Information (VoI) scout allocator for /research-plan",
    )
    p.add_argument(
        "repo_or_path",
        nargs="?",
        default=".",
        help="Repository root or file/directory path to scan (default: current directory)",
    )
    p.add_argument(
        "--budget-tokens",
        type=int,
        default=None,
        help="Optional token budget ceiling for selected scouts",
    )
    p.add_argument(
        "--cost-per-1k-tokens",
        type=float,
        default=0.01,
        help="Observation cost per 1,000 tokens (default: 0.01)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON allocation plan",
    )
    p.add_argument(
        "--no-jev",
        action="store_true",
        help="Disable optional hosted Jev prior calibration (force deterministic fallback)",
    )
    p.set_defaults(func=cmd_voi_plan)
    return p


def cmd_voi_plan(args: argparse.Namespace) -> int:
    target_path = Path(args.repo_or_path).resolve()
    targets = scan_repo_targets(target_path)
    allocator = VoIScoutAllocator(
        targets,
        cost_per_1k_tokens=args.cost_per_1k_tokens,
        use_jev=not bool(args.no_jev),
    )
    decision = allocator.select_next_batch(budget_tokens=args.budget_tokens)
    if args.as_json:
        print(json.dumps(decision.to_dict(), indent=2))
    else:
        print(allocator.format_markdown(decision))
    return 0


COMMAND_SPEC = CommandSpec(
    name="voi-plan",
    help="Active-Inference Value-of-Information (VoI) scout allocator for /research-plan",
    register_parser=register_parser,
    handler=cmd_voi_plan,
    group="planning",
)
