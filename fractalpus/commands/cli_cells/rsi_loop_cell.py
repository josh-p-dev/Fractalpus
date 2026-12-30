"""Drop-in CLI cell for ``fractalpus rsi-loop`` (Autonomous Nightly RSI Loop)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.rsi_nightly import run_nightly_rsi_loop

PRIORITY = 100


def _build_subparser_args(parser: argparse.ArgumentParser) -> None:
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview prioritized proposals with zero git or GitHub mutations (default).",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Synthesize and verify preventive gates/tests in an isolated temporary worktree.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument(
        "--repo-root",
        dest="repo_root",
        default=None,
        help="Repository root directory (default: current working directory).",
    )
    parser.add_argument(
        "--ops-dir",
        dest="ops_dir",
        default=None,
        help="Override .ops telemetry directory (default: <repo-root>/.ops).",
    )
    parser.add_argument(
        "--max-proposals",
        dest="max_proposals",
        type=int,
        default=None,
        help="Maximum number of proposals to return.",
    )
    parser.add_argument(
        "--max-live-prs",
        dest="max_live_prs",
        type=int,
        default=None,
        help="Maximum number of live executions/PRs per run.",
    )
    parser.add_argument(
        "--cooldown-hours",
        dest="cooldown_hours",
        type=float,
        default=None,
        help="Per-family cooldown window in hours.",
    )
    pr_group = parser.add_mutually_exclusive_group()
    pr_group.add_argument(
        "--open-pr",
        dest="open_pr",
        action="store_true",
        default=False,
        help="Push branch and open a GitHub PR after isolated verification passes.",
    )
    pr_group.add_argument(
        "--no-pr",
        dest="open_pr",
        action="store_false",
        help="Do not open a GitHub PR (default).",
    )
    draft_group = parser.add_mutually_exclusive_group()
    draft_group.add_argument(
        "--draft",
        dest="draft",
        action="store_true",
        default=True,
        help="Open generated PRs as drafts (default).",
    )
    draft_group.add_argument(
        "--no-draft",
        dest="draft",
        action="store_false",
        help="Open generated PRs as ready for review.",
    )
    parser.add_argument(
        "--include-gh-ci",
        dest="include_gh_ci",
        action="store_true",
        default=False,
        help="Also query `gh run list --status failure` when available.",
    )
    parser.add_argument(
        "--expiry-days",
        dest="expiry_days",
        type=int,
        default=30,
        help="Default Reason+Expiry horizon in days (default: 30).",
    )


def cmd_rsi_loop(args: argparse.Namespace) -> int:
    """Execute ``fractalpus rsi-loop`` and emit JSON or concise human summary."""
    repo_root = Path(getattr(args, "repo_root", None) or Path.cwd()).resolve()
    ops_raw = getattr(args, "ops_dir", None)
    ops_dir = Path(ops_raw).resolve() if ops_raw else None
    live = bool(getattr(args, "live", False))
    result = run_nightly_rsi_loop(
        repo_root,
        ops_dir=ops_dir,
        live=live,
        max_proposals=getattr(args, "max_proposals", None),
        max_live_prs=getattr(args, "max_live_prs", None),
        cooldown_hours=getattr(args, "cooldown_hours", None),
        open_pr=bool(getattr(args, "open_pr", False)),
        draft=bool(getattr(args, "draft", True)),
        include_gh_ci=bool(getattr(args, "include_gh_ci", False)),
        expiry_days=int(getattr(args, "expiry_days", 30) or 30),
    )
    payload = result.to_dict()
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"rsi-loop mode={result.mode} harvested={result.harvested_count} "
            f"families={result.clustered_families} proposals={len(result.proposals)} "
            f"deduped={result.deduplicated_count} blocks={len(result.safety_blocks)} "
            f"executed={len(result.live_executions)}"
        )
    return 0 if result.ok else 1


def register_parser(
    subparsers: Any,
    skip_cmds: set[str] | frozenset[str] | None = None,
) -> Any:
    """Register the ``rsi-loop`` subcommand parser."""
    skip = set(skip_cmds or ())
    if "rsi-loop" in skip:
        return None
    parser = subparsers.add_parser(
        "rsi-loop",
        help="Run the Autonomous Nightly RSI Loop (--dry-run preview or --live isolated worktree).",
    )
    _build_subparser_args(parser)
    parser.set_defaults(func=cmd_rsi_loop)
    return parser


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Fast-path dispatch for ``fractalpus rsi-loop ...``."""
    if not raw_argv or raw_argv[0] != "rsi-loop":
        return None
    parser = argparse.ArgumentParser(
        prog="fractalpus rsi-loop",
        description="Run the Autonomous Nightly RSI Loop (--dry-run or --live).",
    )
    _build_subparser_args(parser)
    try:
        args = parser.parse_args(raw_argv[1:])
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if not code else 2)
    return cmd_rsi_loop(args)


COMMAND_SPEC = CommandSpec(
    name="rsi-loop",
    help="Run the Autonomous Nightly RSI Loop (--dry-run or --live).",
    register_parser=register_parser,
    handler=cmd_rsi_loop,
    group="evolution",
    priority=PRIORITY,
)

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_rsi_loop",
    "register_parser",
    "passthrough_dispatch",
    "COMMAND_SPEC",
)
