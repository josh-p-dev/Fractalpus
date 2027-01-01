"""Cellular CLI command: ``fractalpus override add|list|revoke``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.consolidation.override_ledger import (
    add_override,
    compute_ledger_digest,
    list_overrides,
    revoke_override,
)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, sort_keys=True))
    else:
        print(f"error: {message}", file=sys.stderr)
    return 1


def cmd_override(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "override_cmd", None) or "list"
    as_json = bool(getattr(args, "json", False))
    repo_root = getattr(args, "repo", None)

    try:
        if subcmd == "add":
            record = add_override(
                args.text,
                expires_utc=getattr(args, "expires", None),
                supersedes=getattr(args, "supersedes", None),
                repo_root=repo_root,
            )
            _emit({"ok": True, "command": "add", "override": record}, as_json=as_json)
            return 0

        if subcmd == "list":
            include_all = bool(getattr(args, "all", False))
            items = list_overrides(include_all=include_all, repo_root=repo_root)
            active_items = [
                r for r in items if r.get("status") == "active" and not r.get("expired")
            ]
            payload = {
                "ok": True,
                "command": "list",
                "include_all": include_all,
                "count": len(items),
                "ledger_digest": compute_ledger_digest(active_items),
                "overrides": items,
            }
            _emit(payload, as_json=as_json)
            return 0

        if subcmd == "revoke":
            record = revoke_override(
                args.id,
                reason=getattr(args, "reason", None),
                repo_root=repo_root,
            )
            _emit({"ok": True, "command": "revoke", "override": record}, as_json=as_json)
            return 0

        return _emit_error(f"Unknown override subcommand: {subcmd!r}", as_json=as_json)
    except (KeyError, ValueError) as exc:
        return _emit_error(str(exc), as_json=as_json)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository root containing .ops/override_ledger.json (default: cwd).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_override = subparsers.add_parser(
        "override",
        help="Manage expiring cross-shift pinned overrides.",
    )
    p_override.set_defaults(func=cmd_override, override_cmd="list")
    sub = p_override.add_subparsers(dest="override_cmd")

    p_add = sub.add_parser("add", help="Add a new pinned override.")
    p_add.add_argument("text", help="Directive text to pin across shifts.")
    p_add.add_argument(
        "--expires",
        default=None,
        help="Optional ISO-8601 UTC expiration timestamp (e.g. 2027-02-01T00:00:00Z).",
    )
    p_add.add_argument(
        "--supersedes",
        default=None,
        help="Optional prior override ID to automatically revoke.",
    )
    _add_common_args(p_add)
    p_add.set_defaults(func=cmd_override, override_cmd="add")

    p_list = sub.add_parser("list", help="List active (or all) overrides.")
    p_list.add_argument(
        "--all",
        action="store_true",
        help="Include revoked and expired overrides.",
    )
    _add_common_args(p_list)
    p_list.set_defaults(func=cmd_override, override_cmd="list")

    p_revoke = sub.add_parser("revoke", help="Revoke an existing override by ID.")
    p_revoke.add_argument("id", help="Override ID to revoke.")
    p_revoke.add_argument("--reason", default=None, help="Optional revocation reason.")
    _add_common_args(p_revoke)
    p_revoke.set_defaults(func=cmd_override, override_cmd="revoke")

    return p_override


COMMAND_SPEC = CommandSpec(
    name="override",
    help="Manage expiring cross-shift pinned overrides.",
    register_parser=register_parser,
    handler=cmd_override,
    group="consolidation",
)
