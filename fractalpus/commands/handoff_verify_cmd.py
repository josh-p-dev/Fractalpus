"""Cellular CLI command: ``fractalpus handoff-verify``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.bus.handoff_verifier import verify_shift_handoff
from fractalpus.commands import CommandSpec


def cmd_handoff_verify(args: argparse.Namespace) -> int:
    report = verify_shift_handoff(
        repo_root=getattr(args, "repo_root", "."),
        handoff_dir=getattr(args, "handoff_dir", None),
        shifts_dir=getattr(args, "shifts_dir", None),
        expected_scope_repo=getattr(args, "scope_repo", None),
        max_current_age_hours=float(getattr(args, "max_current_age_hours", 24.0)),
    )
    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_checklist())
    return 0 if report.ready else 1


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "handoff-verify",
        help="Verify pre-rotation shift handoff continuity and context-budget hygiene (fail-closed)",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Primary repository root to inspect (default: .)",
    )
    parser.add_argument(
        "--handoff-dir",
        default=None,
        help="Directory containing SHIFT_HANDOFF.json / SHIFT_HANDOFF.md (default: <repo-root>/.ops/shifts)",
    )
    parser.add_argument(
        "--shifts-dir",
        default=None,
        help="Directory containing bus shift cards and manifests (default: <repo-root>/.ops/shifts)",
    )
    parser.add_argument(
        "--scope-repo",
        default=None,
        help="Optional expected scope_repo value for MISSION.json validation",
    )
    parser.add_argument(
        "--max-current-age-hours",
        type=float,
        default=24.0,
        help="Maximum allowed age in hours for .ops/CURRENT.md (default: 24.0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON readiness receipt",
    )
    parser.set_defaults(func=cmd_handoff_verify)
    return parser


COMMAND_SPEC = CommandSpec(
    name="handoff-verify",
    help="Verify pre-rotation shift handoff continuity and context-budget hygiene (fail-closed)",
    register_parser=register_parser,
    handler=cmd_handoff_verify,
    group="bus",
)
