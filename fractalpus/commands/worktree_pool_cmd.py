"""Drop-in CLI command cell for ``fractalpus worktree-pool``."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.bus.speculative_worktree_prewarmer import (
    DEFAULT_ESTIMATED_SLOT_GB,
    DEFAULT_MAX_AGE_SECONDS,
    DEFAULT_MIN_FREE_GB,
    evict_stale_prewarmed_slots,
    inspect_prewarm_pool,
    prewarm_slots,
)
from fractalpus.commands import CommandSpec


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path (default: current directory).",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Optional .ops directory override.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )


def _format_status(report: dict[str, Any]) -> str:
    ram = report.get("ram") or {}
    ram_str = (
        f"{ram.get('free_gb')} GB free / {ram.get('total_gb')} GB total ({ram.get('source')})"
        if ram.get("available")
        else "unavailable"
    )
    lines = [
        f"Worktree Pool — {report['pool_path']}",
        f"Ready: {report['ready_count']} | Claimed: {report['claimed_count']} | Total: {report['total']}",
        f"Disk free: {report['free_disk_gb']} GB | RAM: {ram_str}",
    ]
    for slot in report.get("slots") or []:
        lines.append(
            f"  [{slot.get('status')}] {slot.get('slot_id')} — {slot.get('worktree_path')}"
        )
    return "\n".join(lines)


def _format_warm(report: dict[str, Any]) -> str:
    lines = [
        (
            f"Worktree Pool Warm — created {len(report.get('created') or [])}/{report.get('requested', 0)} "
            f"(allowed={report.get('allowed', 0)}, free_disk={report.get('free_gb', 0.0):.2f} GB)"
        )
    ]
    if report.get("reason"):
        lines.append(str(report["reason"]))
    for slot in report.get("created") or []:
        lines.append(f"  [created] {slot.get('slot_id')} — {slot.get('worktree_path')}")
    for err in report.get("errors") or []:
        lines.append(f"  [error] {err.get('slot_id')}: {err.get('stderr')}")
    return "\n".join(lines)


def _format_prune(report: dict[str, Any]) -> str:
    mode = "DRY RUN" if report.get("dry_run") else "APPLY"
    lines = [
        (
            f"Worktree Pool Prune ({mode}) — evicted={len(report.get('evicted') or [])}, "
            f"skipped={len(report.get('skipped') or [])}, errors={len(report.get('errors') or [])}"
        )
    ]
    for path in report.get("evicted") or []:
        lines.append(f"  [evicted] {path}")
    for item in report.get("skipped") or []:
        lines.append(f"  [skipped] {item.get('worktree_path')} ({item.get('reason')})")
    for err in report.get("errors") or []:
        lines.append(f"  [error] {err.get('worktree_path')}: {err.get('stderr')}")
    return "\n".join(lines)


def cmd_worktree_pool_status(args: argparse.Namespace) -> int:
    report = inspect_prewarm_pool(args.repo_root, ops_dir=args.ops_dir)
    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(_format_status(report))
    return 0


def cmd_worktree_pool_warm(args: argparse.Namespace) -> int:
    report = prewarm_slots(
        args.repo_root,
        count=int(args.count),
        base_ref=str(args.base_ref),
        ops_dir=args.ops_dir,
        min_free_gb=float(args.min_free_gb),
        estimated_slot_gb=float(args.estimated_slot_gb),
        min_free_ram_gb=float(args.min_free_ram_gb),
        estimated_slot_ram_gb=float(args.estimated_slot_ram_gb),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(_format_warm(report))
    return 0 if report.get("ok") else 1


def cmd_worktree_pool_prune(args: argparse.Namespace) -> int:
    max_age = 0.0 if bool(args.all_slots) else float(args.max_age_seconds)
    report = evict_stale_prewarmed_slots(
        args.repo_root,
        max_age_seconds=max_age,
        ops_dir=args.ops_dir,
        dry_run=bool(args.dry_run),
    )
    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(_format_prune(report))
    return 0 if report.get("ok") else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "worktree-pool",
        help="Manage the adaptive pre-warmed git worktree pool.",
    )
    nested = parser.add_subparsers(dest="worktree_pool_command", required=True)

    status_p = nested.add_parser("status", help="Inspect pool readiness, disk, and RAM telemetry.")
    _add_common_flags(status_p)
    status_p.set_defaults(func=cmd_worktree_pool_status)

    warm_p = nested.add_parser("warm", help="Pre-warm clean detached linked git worktrees.")
    _add_common_flags(warm_p)
    warm_p.add_argument("--count", type=int, default=1, help="Number of warm slots requested.")
    warm_p.add_argument("--base-ref", default="HEAD", help="Git ref for detached worktrees.")
    warm_p.add_argument(
        "--min-free-gb",
        type=float,
        default=DEFAULT_MIN_FREE_GB,
        help="Minimum free disk GB floor before pausing pre-warming.",
    )
    warm_p.add_argument(
        "--estimated-slot-gb",
        type=float,
        default=DEFAULT_ESTIMATED_SLOT_GB,
        help="Estimated disk GB per warm slot.",
    )
    warm_p.add_argument(
        "--min-free-ram-gb",
        type=float,
        default=0.0,
        help="Minimum free RAM GB floor before pausing pre-warming.",
    )
    warm_p.add_argument(
        "--estimated-slot-ram-gb",
        type=float,
        default=0.0,
        help="Estimated RAM GB per warm slot.",
    )
    warm_p.set_defaults(func=cmd_worktree_pool_warm)

    prune_p = nested.add_parser("prune", help="Safely remove unused warm worktrees via git worktree remove.")
    _add_common_flags(prune_p)
    prune_p.add_argument(
        "--max-age-seconds",
        type=float,
        default=DEFAULT_MAX_AGE_SECONDS,
        help="Evict available warm worktrees older than this age in seconds.",
    )
    prune_p.add_argument(
        "--all",
        action="store_true",
        dest="all_slots",
        help="Evict all clean available warm worktrees regardless of age.",
    )
    prune_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be evicted without mutating anything.",
    )
    prune_p.set_defaults(func=cmd_worktree_pool_prune)

    return parser


def cmd_worktree_pool(args: argparse.Namespace) -> int:
    func = getattr(args, "func", None)
    if callable(func) and func is not cmd_worktree_pool:
        return int(func(args))
    return 2


COMMAND_SPEC = CommandSpec(
    name="worktree-pool",
    help="Manage the adaptive pre-warmed git worktree pool.",
    register_parser=register_parser,
    handler=cmd_worktree_pool,
    group="ops",
)
