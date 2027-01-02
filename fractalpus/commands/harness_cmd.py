"""Drop-in CLI command cell for ``fractalpus harness sync``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.native_cutover.harness_hook_compiler import (
    HookSpecError,
    default_canonical_spec,
    load_spec,
    sync_harnesses,
)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``harness`` CLI command and its ``sync`` subcommand."""
    p = subparsers.add_parser(
        "harness",
        help="Compile and synchronize canonical hooks across all 6 supported harnesses.",
    )
    p.set_defaults(func=cmd_harness)

    action_subparsers = p.add_subparsers(dest="harness_action")
    sync_parser = action_subparsers.add_parser(
        "sync",
        help="Compile canonical hook spec into target harness config files or check drift.",
    )
    sync_parser.add_argument(
        "--targets",
        nargs="+",
        default=None,
        help="Target harness names (antigravity, claude-code, codex, cursor, windsurf, gemini-cli).",
    )
    sync_parser.add_argument(
        "--all",
        action="store_true",
        dest="all_targets",
        help="Synchronize all 6 supported target harnesses.",
    )
    sync_parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if any target file is missing or drifts by even 1 byte.",
    )
    sync_parser.add_argument(
        "--output-dir",
        default=".",
        help="Root directory under which target harness configs are written/checked.",
    )
    sync_parser.add_argument(
        "--spec",
        default=None,
        help="Path to canonical hook spec JSON file (defaults to built-in canonical spec).",
    )
    sync_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    sync_parser.set_defaults(func=cmd_harness)
    return p


def cmd_harness(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus harness`` subcommands."""
    action = getattr(args, "harness_action", None) or "sync"
    if action != "sync":
        print(f"Unsupported harness action: {action}", file=sys.stderr)
        return 2

    spec_path = getattr(args, "spec", None)
    try:
        spec = load_spec(spec_path) if spec_path else default_canonical_spec()
        report = sync_harnesses(
            spec,
            Path(getattr(args, "output_dir", ".")),
            targets=getattr(args, "targets", None),
            all_targets=bool(getattr(args, "all_targets", False)),
            check=bool(getattr(args, "check", False)),
        )
    except HookSpecError as exc:
        print(f"harness sync error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "as_json", False):
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        status = "ok" if report.ok else "drift"
        print(
            f"harness sync: {status} "
            f"written={len(report.written)} "
            f"unchanged={len(report.unchanged)} "
            f"drifted={len(report.drifted)}"
        )
        if report.drifted:
            print(f"drifted targets: {', '.join(report.drifted)}", file=sys.stderr)

    return report.exit_code


COMMAND_SPEC = CommandSpec(
    name="harness",
    help="Compile and synchronize canonical hooks across all 6 supported harnesses.",
    register_parser=register_parser,
    handler=cmd_harness,
    group="native_cutover",
)
