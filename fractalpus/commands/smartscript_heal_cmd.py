"""Cellular CLI command: ``fractalpus smartscript-heal``.

Diagnoses degraded SmartScripts (e.g. ``POST_COMMIT_DEOPT`` caused by untracked
``DONE.json`` or ephemeral ``.ops`` artifacts), synthesizes safe idempotent
precondition repairs, shadow-verifies them, and promotes back to active ``$0``
status only when verification passes cleanly.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.deopt_auto_healer import auto_heal_degraded_smartscripts


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "smartscript-heal",
        help="Diagnose, safely repair, shadow-verify, and restore degraded SmartScripts.",
    )
    parser.add_argument(
        "--store-dir",
        default=".ops/smartscripts",
        help="Path to SmartScripts store directory (default: .ops/smartscripts).",
    )
    parser.add_argument(
        "--worktree",
        default=".",
        help="Path to git worktree to diagnose and repair (default: current directory).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Optional repository root for reading RSI deopt events.",
    )
    parser.add_argument(
        "--skill-id",
        default=None,
        help="Optional specific SmartScript skill_id to heal (default: scan all degraded).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Diagnose and print repair plans without modifying files or state.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )
    parser.set_defaults(func=cmd_smartscript_heal)
    return parser


def cmd_smartscript_heal(args: argparse.Namespace) -> int:
    store_dir = Path(getattr(args, "store_dir", ".ops/smartscripts"))
    worktree = Path(getattr(args, "worktree", "."))
    repo_root_raw = getattr(args, "repo_root", None)
    repo_root = Path(repo_root_raw) if repo_root_raw else None
    skill_id = getattr(args, "skill_id", None)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "as_json", False))

    outcomes = auto_heal_degraded_smartscripts(
        store_dir=store_dir,
        worktree=worktree,
        repo_root=repo_root,
        skill_id=skill_id,
        dry_run=dry_run,
    )

    payload = {
        "ok": all(o.status in ("healed", "dry_run") for o in outcomes),
        "count": len(outcomes),
        "dry_run": dry_run,
        "outcomes": [o.to_dict() for o in outcomes],
    }

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif not outcomes:
        print("No degraded SmartScripts found.")
    else:
        for o in outcomes:
            print(f"[{o.status}] {o.skill_id}: {o.diagnosis.cause_class} ({o.diagnosis.deopt_code})")
            if o.error:
                print(f"  error: {o.error}")

    return 0 if payload["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="smartscript-heal",
    help="Diagnose, safely repair, shadow-verify, and restore degraded SmartScripts.",
    register_parser=register_parser,
    handler=cmd_smartscript_heal,
    group="smartscripts",
)
