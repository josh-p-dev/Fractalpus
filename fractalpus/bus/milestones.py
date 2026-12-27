"""One-shot fan-in barriers. Replay an arrival to resume interrupted delivery."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from fractalpus.bus import register_bus_command
from fractalpus.capability_discovery import record_capability_event
from fractalpus.comms.directory import resolve_comms_ops_dir
from fractalpus.comms.router import send_comms_message


def _key(value):
    if not re.fullmatch(r"@?[A-Za-z0-9_][A-Za-z0-9_.:-]*", value):
        raise ValueError(f"Invalid milestone or lane identifier: {value!r}")
    return value


def _members(values):
    return sorted({_key(item.strip()) for value in values for item in value.split(",")})


def _proof(lane, sha, receipt):
    sha = sha.lower()
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha) or not sha.strip("0"):
        raise ValueError("Expected a full nonzero Git SHA")
    data = Path(receipt).read_bytes()
    doc = json.loads(data)
    if (
        not isinstance(doc, dict)
        or doc.get("lane") != lane
        or str(doc.get("sha")).lower() != sha
        or doc.get("ok") is not True
    ):
        raise ValueError("Receipt must confirm ok=true and match lane and SHA")
    return {
        "sha": sha,
        "receipt": receipt,
        "receipt_sha256": hashlib.sha256(data).hexdigest(),
    }


def _load(db, name):
    row = db.execute("SELECT body FROM barriers WHERE name=?", (name,)).fetchone()
    if not row:
        raise ValueError(f"Unknown milestone: {name}")
    return json.loads(row[0])


def _save(db, state):
    db.execute(
        "INSERT OR REPLACE INTO barriers VALUES (?,?)",
        (state["name"], json.dumps(state, sort_keys=True)),
    )


def _release(db, ops, name, target):
    # Serialize competing final arrivals and checkpoint each external effect.
    # Stable keys cover a crash between router acceptance and SQLite commit.
    with db:
        db.execute("BEGIN IMMEDIATE")
        state = _load(db, name)
        execution = state["id"]
        if target:
            if target in state["deliveries"]:
                return
            result = send_comms_message(
                to=target,
                kind="HANDOFF",
                priority="URGENT",
                sender_role="milestone",
                message=f"Milestone {name} complete. All required lanes arrived.",
                payload={
                    "event": "milestone.complete",
                    "milestone": name,
                    "arrivals": state["arrivals"],
                },
                correlation_id=execution,
                idempotency_key=f"{execution}:{target}",
                ops_dir=ops,
            )
            if not result.get("ok"):
                raise ValueError(f"Wake failed for {target}")
            state["deliveries"][target] = result["envelope_id"]
        elif not state["ledger_event"]:
            # Router acceptance does not establish downstream consumption.
            event = record_capability_event(
                ops.parent,
                stage="invoked",
                execution_id=execution,
                capability_id="bus.milestone",
                detail={
                    "milestone": name,
                    "arrivals": state["arrivals"],
                    "decision_effect": {
                        "schema": "DecisionEffectV1",
                        "claimed_state": "INVOKED",
                        "operational_credit": False,
                        "wake_envelopes": state["deliveries"],
                    },
                },
            )
            state["ledger_event"] = event["event_id"]
        _save(db, state)


def _run(args):
    name = _key(args.name)
    ops = resolve_comms_ops_dir(args.ops_dir).resolve()
    path = ops / "milestones.sqlite3"
    if args.action == "create":
        ops.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise ValueError(f"Unknown milestone: {name}")
    with closing(sqlite3.connect(path, timeout=30)) as db:
        if args.action == "create":
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS barriers (name TEXT PRIMARY KEY, body TEXT)"
                )
                if db.execute(
                    "SELECT 1 FROM barriers WHERE name=?", (name,)
                ).fetchone():
                    raise ValueError("Milestone already exists")
                _save(
                    db,
                    {
                        "name": name,
                        "id": uuid.uuid4().hex,
                        "required": _members(args.required),
                        "subscribers": _members(args.subscribe or ["@cos", "@l0"]),
                        "arrivals": {},
                        "deliveries": {},
                        "ledger_event": None,
                    },
                )
        elif args.action == "arrive":
            proof = _proof(args.lane, args.sha, args.receipt)
            with db:
                db.execute("BEGIN IMMEDIATE")
                state = _load(db, name)
                if args.lane not in state["required"]:
                    raise ValueError("Lane is not required")
                if state["arrivals"].setdefault(args.lane, proof) != proof:
                    raise ValueError("Conflicting arrival")
                _save(db, state)
            if len(state["arrivals"]) == len(state["required"]):
                for target in state["subscribers"]:
                    _release(db, ops, name, target)
                _release(db, ops, name, None)
        state = _load(db, name)
        state["pending"] = sorted(set(state["required"]) - state["arrivals"].keys())
        state["complete"] = bool(state["ledger_event"])
        return state


def _handle(args):
    try:
        print(json.dumps({"ok": True, **_run(args)}))
        return 0
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2


@register_bus_command("milestone")
def register_subcommands(subparsers, *, org_bus_mod=None):
    parser = subparsers.add_parser(
        "milestone", help="Create and release cross-lane barriers"
    )
    actions = parser.add_subparsers(dest="action", required=True)
    for action in ("create", "arrive", "status"):
        command = actions.add_parser(action)
        command.add_argument("name")
        command.add_argument("--ops-dir")
        command.set_defaults(func=_handle)
        if action == "create":
            command.add_argument(
                "--required", "--lanes", action="extend", nargs="+", required=True
            )
            command.add_argument(
                "--subscribe",
                "--notify",
                action="extend",
                nargs="+",
                help="Recipients (default @cos and @l0)",
            )
        elif action == "arrive":
            command.add_argument("--lane", required=True)
            command.add_argument("--sha", required=True)
            command.add_argument(
                "--receipt", required=True, help="JSON file with lane, sha and ok=true"
            )
