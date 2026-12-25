"""Cellular CLI command: ``fractalpus autopilot`` (merge-train v2 & never-freeze release-cut)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.autopilot.merge_train_v2 import (
    MergeTrainDaemonV2,
    NeverFreezeBranchCutRelease,
)
from fractalpus.commands import CommandSpec


def cmd_autopilot_merge_train(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    daemon = MergeTrainDaemonV2(
        repo_dir=repo_dir,
        dry_run=bool(args.dry_run),
        interval_seconds=float(args.interval),
    )
    if args.daemon:
        cycles = daemon.run_daemon(max_cycles=args.max_cycles)
        payload = [c.to_dict() for c in cycles]
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Completed {len(cycles)} merge-train cycle(s).")
        return 0 if all(not c.errors for c in cycles) else 1

    cycle = daemon.run_once()
    if args.json:
        print(json.dumps(cycle.to_dict(), indent=2))
    else:
        mode = "DRY-RUN" if cycle.dry_run else "LIVE"
        print(
            f"[merge-train {mode}] scanned={cycle.scanned_count} "
            f"merged={cycle.merged_prs} planned={cycle.planned_prs} "
            f"escalations={len(cycle.escalations)} duration_ms={cycle.duration_ms}"
        )
    return 0 if not cycle.errors else 1


def cmd_autopilot_release_cut(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    engine = NeverFreezeBranchCutRelease(repo_dir=repo_dir)
    res = engine.execute(
        args.version,
        dry_run=bool(args.dry_run),
        push=not bool(args.no_push),
        open_backport_pr=bool(args.backport_pr),
        worktree_base=args.worktree_base,
    )
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    else:
        mode = "DRY-RUN" if res.dry_run else "LIVE"
        print(
            f"[release-cut {mode}] branch={res.branch_name} tag={res.version_tag} "
            f"worktree={res.worktree_path} errors={len(res.errors)}"
        )
    return 0 if not res.errors else 1


def cmd_autopilot(args: argparse.Namespace) -> int:
    sub_handler = getattr(args, "autopilot_func", None)
    if callable(sub_handler):
        return int(sub_handler(args))
    print("Usage: fractalpus autopilot {merge-train,release-cut} [options]")
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_auto = subparsers.add_parser(
        "autopilot",
        help="Deterministic merge-train daemon and never-freeze branch-cut releases.",
    )
    auto_sub = p_auto.add_subparsers(dest="autopilot_command")

    p_mt = auto_sub.add_parser(
        "merge-train",
        help="Run deterministic <5s Merge-Train v2 daemon (--once or --daemon).",
    )
    mode_grp = p_mt.add_mutually_exclusive_group()
    mode_grp.add_argument("--once", action="store_true", default=True, help="Run a single cycle (default).")
    mode_grp.add_argument("--daemon", action="store_true", default=False, help="Run continuously.")
    p_mt.add_argument("--interval", type=float, default=5.0, help="Polling interval in seconds (default: 5).")
    p_mt.add_argument("--max-cycles", type=int, default=None, help="Optional max cycles in --daemon mode.")
    p_mt.add_argument("--dry-run", action="store_true", default=False, help="Inspect without mutating GitHub/git.")
    p_mt.add_argument("--repo", default=None, help="Target repository directory.")
    p_mt.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_mt.set_defaults(autopilot_func=cmd_autopilot_merge_train)

    p_rel = auto_sub.add_parser(
        "release-cut",
        help="Cut an isolated release/vX.Y.Z worktree & branch without freezing main.",
    )
    p_rel.add_argument("--version", required=True, help="Semantic release version (e.g. v3.9.0).")
    p_rel.add_argument("--dry-run", action="store_true", default=False, help="Print planned release steps only.")
    p_rel.add_argument("--no-push", action="store_true", default=False, help="Skip pushing branch/tag to origin.")
    p_rel.add_argument("--backport-pr", action="store_true", default=False, help="Open backport PR to main.")
    p_rel.add_argument("--worktree-base", default=None, help="Directory for isolated release worktrees.")
    p_rel.add_argument("--repo", default=None, help="Target repository directory.")
    p_rel.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_rel.set_defaults(autopilot_func=cmd_autopilot_release_cut)

    p_auto.set_defaults(func=cmd_autopilot)
    return p_auto


COMMAND_SPEC = CommandSpec(
    name="autopilot",
    help="Deterministic merge-train daemon and never-freeze branch-cut releases.",
    register_parser=register_parser,
    handler=cmd_autopilot,
    group="autopilot",
)
