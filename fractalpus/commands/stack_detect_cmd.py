"""Self-registering CLI command cell for dynamic multi-stack repository detection."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.onboarding.stack_autodetect_cell import StackProfile, detect_stacks


def _emit_human(profile: StackProfile) -> None:
    """Print a concise human-readable summary of a ``StackProfile``."""
    primary = profile.primary_stack or "none"
    stacks_str = ", ".join(profile.stacks) if profile.stacks else "none"
    print(f"Primary stack: {primary}")
    print(f"Detected stacks: {stacks_str}")
    if profile.manifest_paths:
        print(f"Manifests: {', '.join(profile.manifest_paths)}")
    if profile.recommended_test_commands:
        print(f"Test commands: {', '.join(profile.recommended_test_commands)}")
    if profile.recommended_lint_commands:
        print(f"Lint commands: {', '.join(profile.recommended_lint_commands)}")
    for warning in profile.warnings:
        print(f"Warning: {warning}", file=sys.stderr)


def register_parser(subparsers: Any) -> Any:
    """Register the ``stack-detect`` CLI subcommand parser."""
    parser = subparsers.add_parser(
        "stack-detect",
        help="Auto-detect repository language/runtime stacks and recommended commands.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository root to inspect (default: current directory).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_stack_detect)
    return parser


def cmd_stack_detect(args: Any) -> int:
    """Execute the ``stack-detect`` CLI command."""
    raw_repo = getattr(args, "repo", ".")
    as_json = bool(getattr(args, "json_output", False))
    target = Path(raw_repo).expanduser()
    profile = detect_stacks(target)
    if as_json:
        print(json.dumps(profile.to_dict(), indent=2))
    else:
        _emit_human(profile)
    return 0 if target.exists() and target.is_dir() else 1


COMMAND_SPEC = CommandSpec(
    name="stack-detect",
    help="Auto-detect repository language/runtime stacks and recommended commands.",
    register_parser=register_parser,
    handler=cmd_stack_detect,
    group="onboarding",
)
