"""Self-registering CLI cell for ``fractalpus handoff prewarm`` and ``inspect``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.consolidation.handoff_prewarm import (
    inspect_prewarmed_handoff,
    run_prewarm_sync,
    trigger_prewarm_detached,
)

PRIORITY = 125


def _cmd_handoff_prewarm(args: argparse.Namespace) -> int:
    ws_root = Path(getattr(args, "repo_root", ".")).resolve()
    cid = str(args.cid).strip()
    context_pct = getattr(args, "context_pct", None)
    step_index = getattr(args, "step_index", None)
    if getattr(args, "sync", False):
        result = run_prewarm_sync(
            ws_root,
            cid,
            context_pct=context_pct,
            step_index=step_index,
            force=bool(getattr(args, "force", False)),
        )
    else:
        result = trigger_prewarm_detached(
            ws_root,
            cid,
            context_pct=context_pct,
            step_index=step_index,
        )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"handoff prewarm: {result.get('status')} cid={cid} milestone={result.get('milestone_pct')}%")
    return 0 if result.get("ok") else 1


def _cmd_handoff_inspect(args: argparse.Namespace) -> int:
    ws_root = Path(getattr(args, "repo_root", ".")).resolve()
    cid = str(args.cid).strip()
    result = inspect_prewarmed_handoff(ws_root, cid)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"handoff inspect: {result.get('status')} cid={cid} cache_dir={result.get('cache_dir')}")
    return 0 if result.get("ok") else 1


def _find_or_create_handoff_subparsers(subparsers: Any) -> Any:
    choices = getattr(subparsers, "choices", None)
    p_handoff = choices.get("handoff") if isinstance(choices, dict) else None
    if p_handoff is None:
        p_handoff = subparsers.add_parser("handoff", help="YELLOW 75% pre-warmed shift handoff cache helpers.")
    for action in getattr(p_handoff, "_actions", ()):
        if isinstance(action, argparse._SubParsersAction):
            return action
    return p_handoff.add_subparsers(dest="handoff_command", required=True)


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    """Attach ``prewarm`` and ``inspect`` to the ``fractalpus handoff`` subparser."""
    skip = set(skip_cmds or ())
    if "handoff" in skip:
        return set()

    handoff_sub = _find_or_create_handoff_subparsers(subparsers)
    sub_choices = getattr(handoff_sub, "choices", None)

    if not (isinstance(sub_choices, dict) and "prewarm" in sub_choices):
        p_pre = handoff_sub.add_parser(
            "prewarm",
            help="Trigger an idempotent YELLOW 75% handoff pre-warm into .ops/shifts/handoff_cache/<cid>/.",
        )
        p_pre.add_argument("--cid", required=True, help="Conversation ID to pre-warm.")
        p_pre.add_argument("--repo-root", default=".", help="Repository workspace root.")
        p_pre.add_argument("--context-pct", type=float, default=None, help="Current context percentage.")
        p_pre.add_argument("--step-index", type=int, default=None, help="Current step index.")
        p_pre.add_argument("--sync", action="store_true", help="Run synchronously instead of detached.")
        p_pre.add_argument("--force", action="store_true", help="Ignore existing milestone lock (sync mode).")
        p_pre.add_argument("--json", action="store_true", help="Emit structured JSON output.")
        p_pre.set_defaults(func=_cmd_handoff_prewarm)

    if not (isinstance(sub_choices, dict) and "inspect" in sub_choices):
        p_ins = handoff_sub.add_parser(
            "inspect",
            help="Inspect and SHA-256 verify pre-warmed handoff artifacts for a conversation ID.",
        )
        p_ins.add_argument("--cid", required=True, help="Conversation ID to inspect.")
        p_ins.add_argument("--repo-root", default=".", help="Repository workspace root.")
        p_ins.add_argument("--json", action="store_true", help="Emit structured JSON output.")
        p_ins.set_defaults(func=_cmd_handoff_inspect)

    return {"handoff"}
