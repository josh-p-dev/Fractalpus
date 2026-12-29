"""CLI command cell for atomic file-backed resource leases."""

from __future__ import annotations

import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.resource_lease import (
    InvalidResourceNameError,
    LeaseContentionError,
    LeaseOwnershipError,
    ResourceLeaseManager,
)


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(text)


def register_parser(subparsers: Any) -> Any:
    p = subparsers.add_parser("lease", help="Manage atomic file-backed resource leases")
    lease_sub = p.add_subparsers(dest="lease_action")

    p_acq = lease_sub.add_parser("acquire", help="Acquire an exclusive resource lease")
    p_acq.add_argument("resource", help="Safe resource name to lease")
    p_acq.add_argument("--ttl", type=float, default=300.0, help="Lease TTL in seconds (default: 300)")
    p_acq.add_argument("--owner-cid", default="", help="Optional owner conversation/client ID")
    p_acq.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_acq.add_argument("--json", action="store_true", help="Emit JSON output")
    p_acq.set_defaults(func=cmd_lease)

    p_rel = lease_sub.add_parser("release", help="Release a held resource lease")
    p_rel.add_argument("resource", help="Safe resource name to release")
    p_rel.add_argument("--owner-cid", default=None, help="Optional owner conversation/client ID to verify")
    p_rel.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_rel.add_argument("--force", action="store_true", help="Force release regardless of owner")
    p_rel.add_argument("--json", action="store_true", help="Emit JSON output")
    p_rel.set_defaults(func=cmd_lease)

    p_list = lease_sub.add_parser("list", help="List currently recorded leases")
    p_list.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")
    p_list.set_defaults(func=cmd_lease)

    p_rec = lease_sub.add_parser("reclaim", help="Reclaim expired or dead-owner leases")
    p_rec.add_argument("resource", nargs="?", default=None, help="Optional specific resource to reclaim")
    p_rec.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_rec.add_argument("--json", action="store_true", help="Emit JSON output")
    p_rec.set_defaults(func=cmd_lease)

    p.set_defaults(func=cmd_lease)
    return p


def cmd_lease(args: Any) -> int:
    action = getattr(args, "lease_action", None)
    as_json = bool(getattr(args, "json", False))
    lease_dir = getattr(args, "lease_dir", None)

    if not action:
        print("Usage: fractalpus lease {acquire,release,list,reclaim} ...", file=sys.stderr)
        return 2

    manager = ResourceLeaseManager(lease_dir)

    try:
        if action == "acquire":
            lease = manager.acquire(
                args.resource,
                ttl_seconds=args.ttl,
                owner_cid=args.owner_cid,
            )
            _emit(
                {"ok": True, "lease": lease.to_dict()},
                as_json=as_json,
                text=(
                    f"Acquired lease {lease.resource} "
                    f"(pid={lease.owner_pid}, expires_at={lease.expires_at})"
                ),
            )
            return 0

        if action == "release":
            released = manager.release(
                args.resource,
                owner_cid=args.owner_cid,
                force=bool(args.force),
            )
            _emit(
                {"ok": True, "resource": args.resource, "released": released},
                as_json=as_json,
                text=(
                    f"Released lease {args.resource}"
                    if released
                    else f"No active lease found for {args.resource}"
                ),
            )
            return 0

        if action == "list":
            leases = manager.list_leases()
            payload = [item.to_dict() for item in leases]
            if not leases:
                text = "No leases found."
            else:
                lines = [
                    f"{item.resource}\tpid={item.owner_pid}\tcid={item.owner_cid or '-'}\texpires={item.expires_at}"
                    for item in leases
                ]
                text = "\n".join(lines)
            _emit({"ok": True, "leases": payload}, as_json=as_json, text=text)
            return 0

        if action == "reclaim":
            receipts = manager.reclaim(getattr(args, "resource", None))
            if not receipts:
                text = "No stale leases reclaimed."
            else:
                lines = [
                    f"Reclaimed {r['resource']} (reason={r['reason']}, pid={r['owner_pid']})"
                    for r in receipts
                ]
                text = "\n".join(lines)
            _emit({"ok": True, "reclaimed": receipts}, as_json=as_json, text=text)
            return 0

        print(f"Unknown lease action: {action}", file=sys.stderr)
        return 2

    except (InvalidResourceNameError, LeaseContentionError, LeaseOwnershipError, ValueError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": type(exc).__name__, "message": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


COMMAND_SPEC = CommandSpec(
    name="lease",
    help="Manage atomic file-backed resource leases",
    register_parser=register_parser,
    handler=cmd_lease,
    group="ops",
)
