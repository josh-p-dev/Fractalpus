"""Drop-in CLI cell: ``fractalpus autophagy-bot`` (#2097)."""

from __future__ import annotations

import argparse
import json
import sys

from fractalpus.commands import CommandSpec


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "autophagy-bot",
        help="Run Active Sleep-Time Consolidation & Autonomous Entropy-Reaper PR Bot.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository root to scan (default: current directory).",
    )
    parser.add_argument(
        "--since-ref",
        default=None,
        help="Optional git ref (e.g. v3.7.0 or origin/main~20) to bound churn analysis.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Run in dry-run mode without mutating tracked files (default).",
    )
    mode_group.add_argument(
        "--no-dry-run",
        dest="dry_run",
        action="store_false",
        help="Allow non-dry-run PR receipt checks when paired with --open-pr.",
    )
    parser.add_argument(
        "--open-pr",
        action="store_true",
        default=False,
        help="Request safe entropy-reaper PR generation (checks dirty state).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit the full ReaperPlan receipt as JSON.",
    )
    parser.set_defaults(func=cmd_autophagy_bot)
    return parser


def cmd_autophagy_bot(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.entropy_reaper_bot import run_entropy_reaper_bot

    try:
        plan = run_entropy_reaper_bot(
            repo_root=args.repo,
            since_ref=args.since_ref,
            dry_run=bool(args.dry_run),
            open_pr=bool(args.open_pr),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"autophagy-bot error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"autophagy-bot dry_run={plan.dry_run} "
            f"findings={len(plan.findings)} "
            f"safe_auto_pr={plan.safe_auto_pr_count} "
            f"est_lines_removed={plan.total_estimated_lines_removed} "
            f"triage={plan.triage_mode} "
            f"receipt={plan.receipt_sha256[:12]}"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="autophagy-bot",
    help="Run Active Sleep-Time Consolidation & Autonomous Entropy-Reaper PR Bot.",
    register_parser=register_parser,
    handler=cmd_autophagy_bot,
    group="consolidation",
)
