"""Exclusive leases for cooperating workers sharing one local ops directory.

Use the returned fence on release and reject older generations at the resource
itself if work can outlive the TTL. All participants must share a clock and DB.
"""

import json
import sys
import time
from contextlib import closing

from fractalpus.bus import register_bus_command

_NS = 1_000_000_000
_MAX = 2**63 - 1


def _identifier(value):
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or not value.isprintable()
    ):
        raise ValueError(
            "expected a nonempty printable identifier without surrounding whitespace"
        )
    return value


def _observe(db, resource):
    """Read under the writer lock and retire observed expirations permanently."""
    row = db.execute(
        "SELECT holder, fence, expires_ns FROM leases WHERE resource=?", (resource,)
    ).fetchone()
    owner, generation, expiry = row or (None, 0, 0)
    now = time.time_ns()
    if owner is not None and now >= expiry:
        _clear_holder(db, resource)
        owner, expiry = None, 0
    return owner, generation, expiry, now


def _clear_holder(db, resource):
    # Preserve the fence across both expiry and explicit release.
    db.execute(
        "UPDATE leases SET holder=NULL, expires_ns=0 WHERE resource=?", (resource,)
    )


def resource_lease(
    ops_dir, action, resource, *, holder=None, ttl_seconds=300, fence=None
):
    """Atomically acquire, release or inspect one case-sensitive resource."""
    import sqlite3
    from pathlib import Path

    _identifier(resource)
    if action not in ("acquire", "release", "status"):
        raise ValueError("unknown lease action")
    if action != "status":
        _identifier(holder)
    if action == "release" and (type(fence) is not int or not 0 < fence <= _MAX):
        raise ValueError("release requires a positive fence")
    if action == "acquire" and (type(ttl_seconds) is not int or ttl_seconds <= 0):
        raise ValueError("ttl_seconds must be a positive integer")

    ops = Path(ops_dir)
    ops.mkdir(parents=True, exist_ok=True)
    with (
        closing(sqlite3.connect(ops / "resource_leases.sqlite3", timeout=10)) as db,
        db,
    ):
        # Reserve the writer before sampling time. SQLite rolls back interrupted
        # writes. Committed grants need no process liveness check or sweeper.
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS leases (
            resource TEXT PRIMARY KEY, holder TEXT, fence INTEGER NOT NULL,
            expires_ns INTEGER NOT NULL)""")
        owner, generation, expiry, now = _observe(db, resource)
        active = owner is not None
        outcome = "held" if active else "available"
        if action == "acquire":
            if ttl_seconds > (_MAX - now) // _NS:
                raise ValueError("ttl_seconds exceeds timestamp range")
            if active:
                outcome = "busy"
            else:
                if generation >= _MAX:
                    raise ValueError("fence exhausted")
                owner, generation, expiry = (
                    holder,
                    generation + 1,
                    now + ttl_seconds * _NS,
                )
                db.execute(
                    "INSERT OR REPLACE INTO leases VALUES (?, ?, ?, ?)",
                    (resource, owner, generation, expiry),
                )
                active, outcome = True, "acquired"
        elif action == "release":
            if not active or owner != holder or generation != fence:
                outcome = "denied"
            else:
                _clear_holder(db, resource)
                active, outcome = False, "released"

    result = dict(
        resource=resource,
        outcome=outcome,
        ok=outcome not in ("busy", "denied"),
        holder=owner if active else None,
        fence=generation,
        expires_ns=expiry if active else None,
    )
    try:
        from fractalpus.smartscripts.recorder import emit_capability_ledger_event

        emit_capability_ledger_event(
            ops / "capability_ledger.jsonl",
            capability_id="resource_lease",
            state="effective" if result["ok"] else "executed",
            detail=dict(result, action=action, requester=holder),
        )
    except Exception as exc:
        # A failed secondary append must never hide a committed grant.
        result["telemetry_error"] = str(exc)
    if outcome == "acquired":
        # Ledger I/O can block beyond the TTL. Never hold the writer during it.
        with (
            closing(sqlite3.connect(ops / "resource_leases.sqlite3", timeout=10)) as db,
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            current, fence_now, _, now = _observe(db, resource)
        if fence_now != generation or current != holder or now >= expiry:
            result.update(
                ok=False,
                outcome="superseded" if fence_now != generation else "expired",
                holder=None,
                expires_ns=None,
            )
    if action == "acquire":
        result["acquired"] = result["ok"]
    return result


def _command(args):
    import sqlite3

    try:
        ops_dir = args.ops_dir
        if ops_dir is None:
            from hooks._hook_envelope import resolve_ops_dir

            ops_dir = resolve_ops_dir()
        result = resource_lease(
            ops_dir,
            args.lease_action,
            args.resource,
            holder=getattr(args, "holder", None),
            ttl_seconds=getattr(args, "ttl_seconds", 300),
            fence=getattr(args, "fence", None),
        )
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0 if result["ok"] else 1


@register_bus_command("lease", help="Exclusive non-file resource leases")
def register_lease_command(subparsers, org_bus_mod=None):
    parser = subparsers.add_parser("lease", help="Exclusive non-file resource leases")
    actions = parser.add_subparsers(dest="lease_action", required=True)
    for name in ("acquire", "release", "status"):
        action = actions.add_parser(name, allow_abbrev=False)
        action.add_argument("--resource", required=True)
        action.add_argument(
            "--ops-dir", help="Shared local bus state directory"
        )
        if name != "status":
            action.add_argument("--holder", required=True)
        if name == "acquire":
            action.add_argument("--ttl-seconds", type=int, default=300)
        if name == "release":
            action.add_argument(
                "--fence",
                type=int,
                required=True,
                help="Generation returned by acquire",
            )
        action.set_defaults(func=_command)
