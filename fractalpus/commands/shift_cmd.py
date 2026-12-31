"""Cellular CLI command: ``fractalpus shift`` (``rotate``, ``hygiene`` / ``prune``)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.bus.rotate import run_shift_rotate
from fractalpus.bus.tidy import run_shift_hygiene
from fractalpus.commands import CommandSpec


def _format_rotate_human(payload: dict[str, Any]) -> str:
    if not payload.get("ok"):
        return f"ERROR: {payload.get('error', 'shift_rotate_failed')}"
    mode = " [dry-run]" if payload.get("dry_run") else ""
    role_key = payload.get("role_key") or "(unscoped)"
    parent_rw = payload.get("parent_rewrite") or {}
    hygiene = payload.get("hygiene") or {}
    lines = [
        f"Shift rotate{mode}: {role_key} {payload.get('from_cid')} -> {payload.get('new_cid')}",
        f"  parent_rewritten: {parent_rw.get('rewritten_count', 0)}",
        f"  cleared_new_l0:   {len(parent_rw.get('cleared_new_l0_cards') or [])}",
        f"  pruned_active:    {hygiene.get('pruned_active_count', 0)}",
        f"  archived_root:    {hygiene.get('archived_root_count', 0)}",
        f"  pruned_sidecars:  {hygiene.get('pruned_sidecars_count', 0)}",
    ]
    return "\n".join(lines)


def _format_hygiene_human(payload: dict[str, Any]) -> str:
    if not payload.get("ok"):
        return f"ERROR: {payload.get('errors') or 'shift_hygiene_failed'}"
    mode = " [dry-run]" if payload.get("dry_run") else ""
    lines = [
        f"Shift hygiene{mode}: {payload.get('shifts_dir')}",
        f"  pruned_active:   {payload.get('pruned_active_count', 0)}",
        f"  archived_root:   {payload.get('archived_root_count', 0)}",
        f"  pruned_sidecars: {payload.get('pruned_sidecars_count', 0)}",
        f"  preserved:       {payload.get('preserved_count', 0)}",
    ]
    return "\n".join(lines)


def _cmd_shift_rotate(args: argparse.Namespace) -> int:
    payload, rc = run_shift_rotate(
        role_key=str(getattr(args, "role_key", "") or ""),
        from_cid=str(getattr(args, "from_cid", "") or ""),
        new_cid=str(getattr(args, "new_cid", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        no_notify=bool(getattr(args, "no_notify", False)),
        no_retire=bool(getattr(args, "no_retire", False)),
        recursive=bool(getattr(args, "recursive", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        level=str(getattr(args, "level", "") or ""),
        role=str(getattr(args, "role", "") or ""),
        slot=str(getattr(args, "slot", "") or ""),
        title=str(getattr(args, "title", "") or ""),
        brief_file=str(getattr(args, "brief_file", "") or ""),
        brief=str(getattr(args, "brief", "") or ""),
        model=str(getattr(args, "model", "") or ""),
        project_id=str(getattr(args, "project_id", "") or ""),
        prefix=str(getattr(args, "prefix", "[SHIFT-ENDED]") or "[SHIFT-ENDED]"),
        force=bool(getattr(args, "force", False)),
    )
    stream = sys.stderr if rc == 2 else sys.stdout
    if bool(getattr(args, "json", False)):
        print(json.dumps(payload, indent=2), file=stream, flush=True)
    else:
        print(_format_rotate_human(payload), file=stream, flush=True)
    return rc


def _cmd_shift_hygiene(args: argparse.Namespace) -> int:
    payload = run_shift_hygiene(
        repo_root=str(getattr(args, "repo_root", "") or ""),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        dry_run=bool(getattr(args, "dry_run", False)),
    )
    rc = 0 if payload.get("ok") else 1
    if bool(getattr(args, "json", False)):
        print(json.dumps(payload, indent=2), flush=True)
    else:
        print(_format_hygiene_human(payload), flush=True)
    return rc


def cmd_shift(args: argparse.Namespace) -> int:
    sub_fn = getattr(args, "shift_func", None)
    if callable(sub_fn):
        return int(sub_fn(args))
    print("Usage: fractalpus shift {rotate,hygiene,prune} [options]", file=sys.stderr, flush=True)
    return 2


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    p_shift = subparsers.add_parser(
        "shift",
        help="Atomically rotate shift roles and run shift directory hygiene.",
    )
    p_shift.set_defaults(func=cmd_shift, shift_func=None)
    shift_sub = p_shift.add_subparsers(dest="shift_command")

    p_rot = shift_sub.add_parser(
        "rotate",
        allow_abbrev=False,
        help="Atomically rotate a logical shift role (@l0, @cos-1, etc.), rewrite parents, and run hygiene.",
    )
    p_rot.add_argument("--role-key", default="", help="Logical @role key to rebind (e.g. @l0, @cos-1, @cos-2)")
    p_rot.add_argument("--from-cid", "--conversation-id", dest="from_cid", default="", help="Outgoing conversation ID")
    p_rot.add_argument("--new-cid", "--new-conversation-id", dest="new_cid", default="", help="Successor conversation ID (launches one if omitted)")
    p_rot.add_argument("--repo-root", default="", help="Repository root directory")
    p_rot.add_argument("--shifts-dir", default="", help="Override shifts directory path")
    p_rot.add_argument("--no-notify", action="store_true", help="Skip notifying live children")
    p_rot.add_argument("--no-retire", action="store_true", help="Skip retiring outgoing predecessor")
    p_rot.add_argument(
        "--no-recursive",
        dest="recursive",
        action="store_false",
        default=False,
        help="Retire predecessor non-recursively (default: true)",
    )
    p_rot.add_argument(
        "--recursive",
        dest="recursive",
        action="store_true",
        help="Recursively retire descendants of predecessor",
    )
    p_rot.add_argument("--dry-run", action="store_true", help="Plan rotation without mutating files or conversations")
    p_rot.add_argument("--json", action="store_true", help="Emit structured JSON receipt")
    # Optional successor launch parameters when --new-cid is omitted
    p_rot.add_argument("--level", default="", help="Successor level (L0/L1/L2) when launching")
    p_rot.add_argument("--role", default="", help="Successor role label when launching")
    p_rot.add_argument("--slot", default="", help="Successor slot name when launching")
    p_rot.add_argument("--title", default="", help="Successor title when launching")
    p_rot.add_argument("--brief-file", default="", help="Successor brief file when launching")
    p_rot.add_argument("--brief", default="", help="Inline successor brief when launching")
    p_rot.add_argument("--model", default="", help="Successor model override when launching")
    p_rot.add_argument("--project-id", default="", help="Optional project ID when launching")
    p_rot.add_argument("--prefix", default="[SHIFT-ENDED]", help="Retire title prefix (default: [SHIFT-ENDED])")
    p_rot.add_argument("--force", action="store_true", help="Override directory fencing checks")
    p_rot.set_defaults(func=cmd_shift, shift_func=_cmd_shift_rotate)

    p_hyg = shift_sub.add_parser(
        "hygiene",
        aliases=["prune"],
        allow_abbrev=False,
        help="Prune stale/orphaned active shift zombies and compact historical shift records into archive/.",
    )
    p_hyg.add_argument("--repo-root", default="", help="Repository root directory")
    p_hyg.add_argument("--shifts-dir", default="", help="Override shifts directory path")
    p_hyg.add_argument("--dry-run", action="store_true", help="Report planned hygiene moves without mutating files")
    p_hyg.add_argument("--json", action="store_true", help="Emit structured JSON receipt")
    p_hyg.set_defaults(func=cmd_shift, shift_func=_cmd_shift_hygiene)

    return p_shift


COMMAND_SPEC = CommandSpec(
    name="shift",
    help="Atomically rotate shift roles and run shift directory hygiene.",
    register_parser=register_parser,
    handler=cmd_shift,
    group="ops",
)
