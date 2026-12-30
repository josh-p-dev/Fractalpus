"""CLI command cell for live zero-shelfware activation sweeps and reports."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.vitals.zero_shelfware_sweeper import (
    CANONICAL_PROVENANCES,
    classify_shelfware,
    compute_behavioral_delta_report,
    run_activation_sweep,
)


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--provenance",
        choices=sorted(CANONICAL_PROVENANCES),
        default="live_execution",
        help="Canonical provenance tag for recorded activation receipts.",
    )
    parser.add_argument(
        "--ledger-path",
        default=None,
        help="Optional override path for the activation ledger.",
    )
    parser.add_argument(
        "--baseline-path",
        default=None,
        help="Optional path to a baseline snapshot JSON file for delta reports.",
    )
    parser.add_argument(
        "--post-path",
        default=None,
        help="Optional path to a post-sweep snapshot JSON file for delta reports.",
    )
    parser.add_argument(
        "--commands-dir",
        default=None,
        help="Optional override directory containing CLI command cells.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional override repository root directory.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``activation-sweeper`` CLI command and its subcommands."""
    p = subparsers.add_parser(
        "activation-sweeper",
        help=(
            "Run live zero-shelfware activation sweeps, shelfware classification, "
            "and empirical behavioral delta reports."
        ),
    )
    _add_common_flags(p)
    p.set_defaults(func=cmd_activation_sweeper)

    action_subparsers = p.add_subparsers(dest="sweeper_action")

    sweep_parser = action_subparsers.add_parser(
        "sweep",
        help="Run a live zero-shelfware activation sweep.",
    )
    _add_common_flags(sweep_parser)
    sweep_parser.set_defaults(func=cmd_activation_sweeper)

    report_parser = action_subparsers.add_parser(
        "report",
        help="Compute an empirical behavioral delta report.",
    )
    _add_common_flags(report_parser)
    report_parser.set_defaults(func=cmd_activation_sweeper)

    shelfware_parser = action_subparsers.add_parser(
        "shelfware",
        help="Classify commands as active or shelfware.",
    )
    _add_common_flags(shelfware_parser)
    shelfware_parser.set_defaults(func=cmd_activation_sweeper)

    return p


def _format_summary(action: str, result: Any) -> str:
    if not isinstance(result, dict):
        return f"activation-sweeper {action}: {result}"
    ok = result.get("ok", True)
    status = "ok" if ok else "failed"
    parts = [f"activation-sweeper {action}: {status}"]
    for key in (
        "total",
        "active",
        "shelfware",
        "swept",
        "activated",
        "delta",
        "count",
        "summary",
    ):
        if key in result:
            parts.append(f"{key}={result[key]}")
    return " ".join(parts)


def cmd_activation_sweeper(args: argparse.Namespace) -> int:
    """Dispatch ``activation-sweeper`` subcommands."""
    action = getattr(args, "sweeper_action", None) or "shelfware"
    if action == "sweep":
        result = run_activation_sweep(
            commands_dir=args.commands_dir,
            ledger_path=args.ledger_path,
            provenance=args.provenance,
            repo_root=args.repo_root,
        )
    elif action == "report":
        result = compute_behavioral_delta_report(
            baseline=args.baseline_path,
            post=args.post_path,
            commands_dir=args.commands_dir,
            ledger_path=args.ledger_path,
            repo_root=args.repo_root,
        )
    else:
        action = "shelfware"
        result = classify_shelfware(
            commands_dir=args.commands_dir,
            ledger_path=args.ledger_path,
            repo_root=args.repo_root,
        )

    if getattr(args, "as_json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(_format_summary(action, result))

    if action == "sweep" and isinstance(result, dict) and not result.get("ok", True):
        return 1
    return 0


COMMAND_SPEC = CommandSpec(
    name="activation-sweeper",
    help=(
        "Run live zero-shelfware activation sweeps, shelfware classification, "
        "and empirical behavioral delta reports."
    ),
    register_parser=register_parser,
    handler=cmd_activation_sweeper,
    group="vitals",
)
