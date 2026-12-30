"""Drop-in CLI cell for ``fractalpus bus-resurrect`` (Issue #4992)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.bus.fleet_resurrection import DEFAULT_STALE_SECONDS, bus_resume_hook
from fractalpus.commands import CommandSpec


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "bus-resurrect",
        help="Post-restart autonomous fleet resurrection engine (corrupted state, zombies, worktrees)",
    )
    p.add_argument(
        "--ops-dir",
        dest="ops_dir",
        default=None,
        help="Path to .ops directory (default: <repo>/.ops)",
    )
    p.add_argument(
        "--repo",
        dest="repo_dir",
        default=None,
        help="Path to repository root (default: current directory)",
    )
    p.add_argument(
        "--shifts-dir",
        dest="shifts_dir",
        default=None,
        help="Path to shifts directory (default: <ops-dir>/shifts)",
    )
    p.add_argument(
        "--parent",
        dest="parent_cid",
        default=None,
        help="Filter shifts belonging to parent conversation ID",
    )
    p.add_argument(
        "--boot-id",
        dest="boot_id",
        default=None,
        help="Current OS boot ID for reboot boundary detection",
    )
    p.add_argument(
        "--stale-seconds",
        dest="stale_seconds",
        type=float,
        default=DEFAULT_STALE_SECONDS,
        help="Staleness threshold in seconds (default: 300)",
    )
    p.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Plan resurrection actions without mutating files or running commands",
    )
    p.add_argument(
        "--execute",
        dest="execute",
        action="store_true",
        help="Quarantine corrupted shift states and execute planned resurrection commands",
    )
    p.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit structured JSON report",
    )
    p.set_defaults(func=cmd_bus_resurrect)
    return p


def cmd_bus_resurrect(args: Any) -> int:
    execute = bool(getattr(args, "execute", False))
    dry_run = bool(getattr(args, "dry_run", False)) or not execute
    payload = bus_resume_hook(
        ops_dir=getattr(args, "ops_dir", None),
        repo_dir=getattr(args, "repo_dir", None),
        shifts_dir=getattr(args, "shifts_dir", None),
        parent_cid=getattr(args, "parent_cid", None),
        current_boot_id=getattr(args, "boot_id", None),
        stale_seconds=float(getattr(args, "stale_seconds", DEFAULT_STALE_SECONDS)),
        dry_run=dry_run,
    )
    if getattr(args, "as_json", False):
        print(json.dumps(payload, indent=2))
    else:
        plan = payload["plan"]
        mode = "DRY-RUN" if dry_run else "EXECUTE"
        print(f"Fleet Resurrection ({mode}) — {plan['elapsed_ms']:.1f} ms")
        print(
            f"  Scanned: {plan['scanned_cards']} "
            f"(archived skipped: {plan['skipped_archived']})"
        )
        print(
            f"  Healthy: {len(plan['healthy'])} | "
            f"Corrupted: {len(plan['corrupted_shift_states'])} | "
            f"Zombie L3: {len(plan['zombie_swarm_l3'])} | "
            f"Stalled: {len(plan['stalled_shifts'])}"
        )
        print(
            f"  Actions: {len(plan['actions'])} | "
            f"Quarantined: {len(payload['execution']['quarantined_files'])} | "
            f"Preserved worktrees: {len(payload['execution']['preserved_worktrees'])}"
        )
        if payload["execution"]["errors"]:
            for err in payload["execution"]["errors"]:
                print(f"  ERROR: {err}")
    return 0 if payload.get("ok", False) else 1


COMMAND_SPEC = CommandSpec(
    name="bus-resurrect",
    help="Post-restart autonomous fleet resurrection engine (corrupted state, zombies, worktrees)",
    register_parser=register_parser,
    handler=cmd_bus_resurrect,
    group="bus",
)
