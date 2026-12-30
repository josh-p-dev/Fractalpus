"""CLI command cell for atomic file-backed resource leases & fencing broker."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.resource_lease import (
    FencingTokenStoreError,
    InvalidResourceNameError,
    LeaseContentionError,
    LeaseError,
    LeaseFencingError,
    LeaseOwnershipError,
    ResourceLeaseManager,
    acquire_leases,
    is_pid_alive,
    lease_audit_entries,
    lease_status,
    release_leases,
)


def _default_cli_owner_pid(explicit_pid: int | None, *, ttl_only: bool = False) -> int:
    """Resolve persistent holder PID for CLI operations.

    When ``--owner-pid`` is omitted, binds to the invoking parent process PID
    (``os.getppid()``) so the lease survives the short-lived CLI process exit
    without immediate dead-PID reclamation. Falls back to TTL-only (``0``) if
    the parent PID is unavailable or ``--ttl-only`` is requested.
    """
    if ttl_only:
        return 0
    if explicit_pid is not None:
        return int(explicit_pid)
    ppid = os.getppid()
    if ppid > 0 and is_pid_alive(ppid):
        return ppid
    return 0


def _parse_fencing_tokens_arg(raw_items: list[str] | None) -> dict[str, int]:
    tokens: dict[str, int] = {}
    if not raw_items:
        return tokens
    for entry in raw_items:
        for part in entry.split(","):
            piece = part.strip()
            if not piece:
                continue
            if "=" not in piece:
                raise ValueError(f"Invalid --fencing-tokens entry {piece!r}; expected resource=token.")
            res_name, tok_str = piece.split("=", 1)
            res_name = res_name.strip()
            try:
                tok = int(tok_str.strip())
            except ValueError as exc:
                raise ValueError(f"Invalid fencing token {tok_str!r} for resource {res_name!r}.") from exc
            tokens[res_name] = tok
    return tokens


def _emit(payload: dict[str, Any] | list[Any], *, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(text)


def register_parser(subparsers: Any) -> Any:
    p = subparsers.add_parser("lease", help="Manage atomic file-backed resource leases")
    lease_sub = p.add_subparsers(dest="lease_action")

    p_acq = lease_sub.add_parser("acquire", help="Acquire one or more exclusive resource leases")
    p_acq.add_argument("resource", nargs="+", help="Safe resource name(s) to lease")
    p_acq.add_argument("--ttl", type=float, default=300.0, help="Lease TTL in seconds (default: 300)")
    p_acq.add_argument(
        "--owner-pid",
        type=int,
        default=None,
        help="Optional persistent owner PID (default: invoking parent PID)",
    )
    p_acq.add_argument(
        "--ttl-only",
        action="store_true",
        help="Acquire a TTL-backed lease with no dead-PID reclamation (owner_pid=0)",
    )
    p_acq.add_argument("--owner-cid", default="", help="Optional owner conversation/client ID")
    p_acq.add_argument("--owner-repo", default="", help="Optional owner repository identifier")
    p_acq.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_acq.add_argument("--json", action="store_true", help="Emit JSON output")
    p_acq.set_defaults(func=cmd_lease)

    p_rel = lease_sub.add_parser("release", help="Release one or more held resource leases")
    p_rel.add_argument("resource", nargs="+", help="Safe resource name(s) to release")
    p_rel.add_argument("--fencing-token", type=int, default=None, help="Fencing token required for non-forced release")
    p_rel.add_argument(
        "--fencing-tokens",
        action="append",
        default=None,
        help="Per-resource fencing tokens for batch release (resource=token, repeatable or comma-separated)",
    )
    p_rel.add_argument("--owner-pid", type=int, default=None, help="Optional owner PID to verify")
    p_rel.add_argument("--owner-cid", default=None, help="Optional owner conversation/client ID to verify")
    p_rel.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_rel.add_argument(
        "--force",
        "--force-admin",
        dest="force",
        action="store_true",
        help="Force admin release regardless of owner or fencing token",
    )
    p_rel.add_argument("--json", action="store_true", help="Emit JSON output")
    p_rel.set_defaults(func=cmd_lease)

    p_ren = lease_sub.add_parser(
        "renew",
        aliases=["heartbeat"],
        help="Renew an active lease using its fencing token",
    )
    p_ren.add_argument("resource", help="Safe resource name to renew")
    p_ren.add_argument("--fencing-token", type=int, required=True, help="Active fencing token to verify")
    p_ren.add_argument("--ttl", type=float, default=None, help="Optional new TTL in seconds")
    p_ren.add_argument("--owner-pid", type=int, default=None, help="Optional owner PID to verify")
    p_ren.add_argument("--owner-cid", default=None, help="Optional owner conversation/client ID to verify")
    p_ren.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_ren.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ren.set_defaults(func=cmd_lease)

    p_ver = lease_sub.add_parser("verify", help="Verify a lease fencing token without modifying state")
    p_ver.add_argument("resource", help="Safe resource name to verify")
    p_ver.add_argument("--fencing-token", type=int, required=True, help="Fencing token to verify")
    p_ver.add_argument("--owner-pid", type=int, default=None, help="Optional owner PID to verify")
    p_ver.add_argument("--owner-cid", default=None, help="Optional owner conversation/client ID to verify")
    p_ver.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ver.set_defaults(func=cmd_lease)

    p_list = lease_sub.add_parser("list", help="List currently recorded leases")
    p_list.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_list.add_argument("--json", action="store_true", help="Emit JSON output")
    p_list.set_defaults(func=cmd_lease)

    p_rec = lease_sub.add_parser("reclaim", help="Reclaim expired or dead-owner leases")
    p_rec.add_argument("resource", nargs="?", default=None, help="Optional specific resource to reclaim")
    p_rec.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_rec.add_argument("--json", action="store_true", help="Emit JSON output")
    p_rec.set_defaults(func=cmd_lease)

    p_stat = lease_sub.add_parser("status", help="Show broker status and fencing watermarks")
    p_stat.add_argument("resource", nargs="?", default=None, help="Optional specific resource")
    p_stat.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_stat.add_argument("--audit-limit", type=int, default=None, help="Include last N audit entries")
    p_stat.add_argument("--json", action="store_true", help="Emit JSON output")
    p_stat.set_defaults(func=cmd_lease)

    p_aud = lease_sub.add_parser("audit", help="Show append-only lease audit trail entries")
    p_aud.add_argument("resource", nargs="?", default=None, help="Optional specific resource")
    p_aud.add_argument("--lease-dir", default=None, help="Directory storing lease files")
    p_aud.add_argument("--limit", type=int, default=None, help="Show only the last N entries")
    p_aud.add_argument("--json", action="store_true", help="Emit JSON output")
    p_aud.set_defaults(func=cmd_lease)

    p.set_defaults(func=cmd_lease)
    return p


def cmd_lease(args: Any) -> int:
    action = getattr(args, "lease_action", None)
    as_json = bool(getattr(args, "json", False))
    lease_dir = getattr(args, "lease_dir", None)

    if not action:
        print(
            "Usage: fractalpus lease {acquire,release,renew,verify,list,reclaim,status,audit} ...",
            file=sys.stderr,
        )
        return 2

    manager = ResourceLeaseManager(lease_dir)

    try:
        if action == "acquire":
            raw_resources = args.resource
            resources = [raw_resources] if isinstance(raw_resources, str) else list(raw_resources)
            effective_pid = _default_cli_owner_pid(
                getattr(args, "owner_pid", None),
                ttl_only=bool(getattr(args, "ttl_only", False)),
            )
            if len(resources) == 1:
                lease = manager.acquire(
                    resources[0],
                    ttl_seconds=args.ttl,
                    owner_pid=effective_pid,
                    owner_cid=args.owner_cid,
                    owner_repo=getattr(args, "owner_repo", ""),
                )
                _emit(
                    {"ok": True, "lease": lease.to_dict()},
                    as_json=as_json,
                    text=(
                        f"Acquired lease {lease.resource} "
                        f"(token={lease.fencing_token}, pid={lease.owner_pid}, expires_at={lease.expires_at})"
                    ),
                )
            else:
                leases = acquire_leases(
                    resources,
                    lease_dir=lease_dir,
                    ttl_seconds=args.ttl,
                    owner_pid=effective_pid,
                    owner_cid=args.owner_cid,
                    owner_repo=getattr(args, "owner_repo", ""),
                )
                text = "\n".join(
                    f"Acquired lease {item.resource} "
                    f"(token={item.fencing_token}, pid={item.owner_pid}, expires_at={item.expires_at})"
                    for item in leases
                )
                _emit(
                    {"ok": True, "leases": [item.to_dict() for item in leases]},
                    as_json=as_json,
                    text=text,
                )
            return 0

        if action == "release":
            raw_resources = args.resource
            resources = [raw_resources] if isinstance(raw_resources, str) else list(raw_resources)
            rel_pid = getattr(args, "owner_pid", None)
            if rel_pid is None and getattr(args, "owner_cid", None) is None and not bool(args.force):
                rel_pid = _default_cli_owner_pid(None)
            if len(resources) == 1:
                token = getattr(args, "fencing_token", None)
                if token is None:
                    parsed = _parse_fencing_tokens_arg(getattr(args, "fencing_tokens", None))
                    token = parsed.get(resources[0]) or parsed.get(resources[0].lower())
                released = manager.release(
                    resources[0],
                    owner_pid=rel_pid,
                    owner_cid=args.owner_cid,
                    fencing_token=token,
                    force=bool(args.force),
                )
                _emit(
                    {"ok": True, "resource": resources[0], "released": released},
                    as_json=as_json,
                    text=(
                        f"Released lease {resources[0]}"
                        if released
                        else f"No active lease found for {resources[0]}"
                    ),
                )
            else:
                tokens = _parse_fencing_tokens_arg(getattr(args, "fencing_tokens", None))
                single_tok = getattr(args, "fencing_token", None)
                if single_tok is not None and not tokens:
                    tokens = {r: single_tok for r in resources}
                results = release_leases(
                    resources,
                    lease_dir=lease_dir,
                    fencing_tokens=tokens or None,
                    owner_pid=rel_pid,
                    owner_cid=args.owner_cid,
                    force=bool(args.force),
                )
                text = "\n".join(
                    f"Released lease {res}" if ok else f"No active lease found for {res}"
                    for res, ok in results.items()
                )
                _emit({"ok": True, "released": results}, as_json=as_json, text=text)
            return 0

        if action in {"renew", "heartbeat"}:
            ren_pid = getattr(args, "owner_pid", None)
            if ren_pid is None and getattr(args, "owner_cid", None) is None:
                ren_pid = _default_cli_owner_pid(None)
            updated = manager.renew(
                args.resource,
                fencing_token=args.fencing_token,
                ttl_seconds=getattr(args, "ttl", None),
                owner_pid=ren_pid,
                owner_cid=getattr(args, "owner_cid", None),
            )
            _emit(
                {"ok": True, "lease": updated.to_dict()},
                as_json=as_json,
                text=(
                    f"Renewed lease {updated.resource} "
                    f"(token={updated.fencing_token}, renew_count={updated.renew_count}, "
                    f"expires_at={updated.expires_at})"
                ),
            )
            return 0

        if action == "verify":
            result = manager.verify(
                args.resource,
                args.fencing_token,
                owner_pid=getattr(args, "owner_pid", None),
                owner_cid=getattr(args, "owner_cid", None),
            )
            _emit(
                result,
                as_json=as_json,
                text=(
                    f"{result['resource']}: {result['status']} "
                    f"(token={result['fencing_token']}, current={result['current_token']}) - {result['reason']}"
                ),
            )
            return 0 if result["ok"] else 1

        if action == "list":
            leases = manager.list_leases()
            payload = [item.to_dict() for item in leases]
            if not leases:
                text = "No leases found."
            else:
                lines = [
                    f"{item.resource}\ttoken={item.fencing_token}\tpid={item.owner_pid}"
                    f"\tcid={item.owner_cid or '-'}\texpires={item.expires_at}"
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
                    f"Reclaimed {r['resource']} "
                    f"(reason={r['reason']}, pid={r['owner_pid']}, token={r['fencing_token']})"
                    for r in receipts
                ]
                text = "\n".join(lines)
            _emit({"ok": True, "reclaimed": receipts}, as_json=as_json, text=text)
            return 0

        if action == "status":
            resource = getattr(args, "resource", None)
            audit_limit = getattr(args, "audit_limit", None)
            payload = lease_status(resource, lease_dir=lease_dir)
            if audit_limit is not None:
                payload["audit"] = lease_audit_entries(
                    resource,
                    lease_dir=lease_dir,
                    limit=audit_limit,
                )
            lines = [
                f"Lease dir: {payload['lease_dir']}",
                f"Total: {payload['total_count']} (active={payload['active_count']}, stale={payload['stale_count']})",
            ]
            for item in payload["leases"]:
                lines.append(
                    f"  [active] {item['resource']} token={item['fencing_token']} "
                    f"pid={item['owner_pid']} expires={item['expires_at']}"
                )
            for item in payload["stale_leases"]:
                lines.append(
                    f"  [stale]  {item['resource']} token={item['fencing_token']} "
                    f"pid={item['owner_pid']} expires={item['expires_at']}"
                )
            _emit(payload, as_json=as_json, text="\n".join(lines))
            return 0

        if action == "audit":
            resource = getattr(args, "resource", None)
            limit = getattr(args, "limit", None)
            entries = lease_audit_entries(resource, lease_dir=lease_dir, limit=limit)
            if not entries:
                text = "No audit entries found."
            else:
                text = "\n".join(
                    f"{e.get('timestamp', '')}\t{e.get('event', '')}\t{e.get('resource', '')}"
                    f"\ttoken={e.get('fencing_token', 0)}\tpid={e.get('owner_pid', 0)}"
                    + (f"\treason={e['reason']}" if e.get("reason") else "")
                    for e in entries
                )
            _emit({"ok": True, "entries": entries}, as_json=as_json, text=text)
            return 0

        print(f"Unknown lease action: {action}", file=sys.stderr)
        return 2

    except (
        FencingTokenStoreError,
        InvalidResourceNameError,
        LeaseContentionError,
        LeaseError,
        LeaseFencingError,
        LeaseOwnershipError,
        ValueError,
    ) as exc:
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
