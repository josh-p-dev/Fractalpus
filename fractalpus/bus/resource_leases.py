"""Exclusive leases for cooperating workers sharing one local ops directory.

Use the returned fence on release and reject older generations at the resource
itself if work can outlive the TTL. All participants must share a clock and DB.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import time
from contextlib import closing
from typing import Any

from fractalpus.bus import register_bus_command
from fractalpus.bus.machine_pressure_broker import (
    acquire_machine_lease,
    inspect_machine_pressure,
    machine_pressure_lease,
    reclaim_dead_leases,
    release_machine_lease,
    resolve_machine_lease_dir,
    sample_machine_pressure,
)

__all__ = [
    "_command",
    "acquire_machine_lease",
    "audit_resource_leases",
    "inspect_machine_pressure",
    "machine_pressure_lease",
    "reclaim_dead_leases",
    "register_lease_command",
    "release_machine_lease",
    "resolve_machine_lease_dir",
    "resource_lease",
    "sample_machine_pressure",
]

_NS = 1_000_000_000
_MAX = 2**63 - 1


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
    organ_id: str = "fractalpus.bus.resource_leases",
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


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
    if row is None:
        return None, 0, 0, time.time_ns()
    if len(row) != 3:
        raise ValueError(f"corrupt lease row for resource {resource!r}")
    owner, generation, expiry = row
    if type(generation) is not int or not 0 <= generation <= _MAX:
        raise ValueError(f"corrupt lease fence for resource {resource!r}")
    if owner is not None:
        _identifier(owner)
        if type(expiry) is not int or not 0 < expiry <= _MAX:
            raise ValueError(f"corrupt lease expiry for resource {resource!r}")
    elif type(expiry) is not int or not 0 <= expiry <= _MAX:
        raise ValueError(f"corrupt lease expiry for resource {resource!r}")
    now = time.time_ns()
    if owner is not None and now >= expiry:
        _clear_holder(db, resource)
        owner, expiry = None, 0
    return owner, generation, expiry, now


def audit_resource_leases(ops_dir) -> dict[str, Any]:
    """Read-only inspection of resource leases for expired, active, or corrupt rows."""
    import sqlite3
    from pathlib import Path

    if ops_dir is None or not str(ops_dir).strip():
        raise ValueError("ops_dir must be a nonempty path")
    db_path = Path(ops_dir) / "resource_leases.sqlite3"
    if not db_path.is_file():
        return {
            "ok": True,
            "total_rows": 0,
            "active_count": 0,
            "expired_count": 0,
            "corrupt_rows": [],
        }

    now = time.time_ns()
    active_count = 0
    expired_count = 0
    corrupt_rows: list[dict[str, Any]] = []
    total_rows = 0
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='leases'"
        ).fetchone()
        if not has_table:
            return {
                "ok": True,
                "total_rows": 0,
                "active_count": 0,
                "expired_count": 0,
                "corrupt_rows": [],
            }
        rows = db.execute(
            "SELECT resource, holder, fence, expires_ns FROM leases"
        ).fetchall()
        for resource, owner, generation, expiry in rows:
            total_rows += 1
            reason = None
            try:
                _identifier(resource)
            except ValueError:
                reason = "invalid_resource"
            if reason is None and (type(generation) is not int or not 0 <= generation <= _MAX):
                reason = "invalid_fence"
            if reason is None and owner is not None:
                try:
                    _identifier(owner)
                except ValueError:
                    reason = "invalid_holder"
                if reason is None and (type(expiry) is not int or not 0 < expiry <= _MAX):
                    reason = "invalid_expiry"
            elif reason is None and (type(expiry) is not int or not 0 <= expiry <= _MAX):
                reason = "invalid_expiry"
            if reason is not None:
                corrupt_rows.append({"resource": repr(resource), "reason": reason})
            elif owner is not None:
                if now >= expiry:
                    expired_count += 1
                else:
                    active_count += 1
    return {
        "ok": len(corrupt_rows) == 0,
        "total_rows": total_rows,
        "active_count": active_count,
        "expired_count": expired_count,
        "corrupt_rows": corrupt_rows,
    }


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

    if ops_dir is None or not str(ops_dir).strip():
        raise ValueError("ops_dir must be a nonempty path")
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
    # #2592 contract: direct resource_lease calls without FRACTALPUS_OPS_DIR keep capability_ledger.jsonl to resource_lease events only.
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        _emit_bus_decision_effect(
            action=action,
            consumer_id="fractalpus.bus.resource_leases.caller",
            activation_mechanism="fractalpus/bus/resource_leases.py:resource_lease",
            before=f"resource={resource},action={action}",
            after=f"outcome={result['outcome']},fence={result['fence']},ok={result['ok']}",
            receipt_id=f"lease:{resource}:{action}:{result['fence']}:{result['outcome']}",
            effective=bool(result["ok"]),
            ops_dir=ops,
            detail={
                "resource": resource,
                "outcome": result["outcome"],
                "ok": bool(result["ok"]),
                "fence": result["fence"],
                "holder": holder,
            },
        )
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

    ops_dir = None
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
        _emit_bus_decision_effect(
            action=f"cmd_{getattr(args, 'lease_action', 'unknown')}",
            effective=False,
            consumer_id="fractalpus.bus.resource_leases.cli",
            activation_mechanism="fractalpus/bus/resource_leases.py:_command",
            before="command_start",
            after=f"error:{type(exc).__name__}",
            receipt_id=f"lease_err:{getattr(args, 'resource', '')}",
            ops_dir=ops_dir if ops_dir is not None else None,
        )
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
