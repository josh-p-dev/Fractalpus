"""Cellular CLI command cell for the SmartScript & CLI shelfware 1-in-1-wired gate."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.vitals.shelfware_and_wiring_gate import (
    check_one_in_one_wired,
    classify_inventory,
)


def register_parser(subparsers: Any) -> Any:
    """Register the ``shelfware-gate`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "shelfware-gate",
        help="Audit SmartScript/CLI shelfware and enforce the fail-closed 1-in-1-wired gate.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory",
    )
    parser.add_argument(
        "--mode",
        choices=("audit", "gate"),
        default="gate",
        help="'audit' emits full inventory report; 'gate' fails closed on unwired targets",
    )
    parser.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="Explicit paths to check in gate mode",
    )
    parser.add_argument(
        "--git-diff-base",
        default=None,
        help="Git base ref to find added files in gate mode",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to write JSON output",
    )
    parser.set_defaults(func=cmd_shelfware_gate)
    return parser


def cmd_shelfware_gate(args: Any) -> int:
    """Execute the SmartScript & CLI shelfware audit or 1-in-1-wired gate."""
    repo_root = getattr(args, "repo_root", ".")
    mode = getattr(args, "mode", "gate")
    if mode == "audit":
        report = classify_inventory(repo_root)
        payload = report.to_dict()
        exit_code = 0
    else:
        paths = getattr(args, "paths", None)
        result = check_one_in_one_wired(
            repo_root,
            target_paths=paths if paths else None,
            git_diff_base=getattr(args, "git_diff_base", None),
        )
        payload = result.to_dict()
        exit_code = 0 if result.passed else 1

    rendered = json.dumps(payload, indent=2, sort_keys=True)
    out_target = getattr(args, "output", None)
    if out_target:
        out_path = Path(out_target)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return exit_code


COMMAND_SPEC = CommandSpec(
    name="shelfware-gate",
    help="Audit SmartScript/CLI shelfware and enforce the fail-closed 1-in-1-wired gate.",
    register_parser=register_parser,
    handler=cmd_shelfware_gate,
    group="vitals",
)
