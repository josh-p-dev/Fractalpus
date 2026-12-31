"""One-shot fan-in barriers. Replay an arrival to resume interrupted delivery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from collections.abc import Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus import register_bus_command
from fractalpus.capability_discovery import (
    PROVENANCE_LIVE,
    normalize_ledger_record,
    record_capability_event,
)
from fractalpus.comms.directory import resolve_comms_ops_dir
from fractalpus.comms.envelope import make_envelope
from fractalpus.comms.router import route_envelope


def _key(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"@?[A-Za-z0-9_][A-Za-z0-9_.:-]*", value
    ):
        raise ValueError(f"Invalid milestone or lane identifier: {value!r}")
    return value


def _members(values):
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError("Expected a sequence of milestone or lane identifiers")  # noqa: TRY004
    members = sorted(
        {_key(item.strip()) for value in values for item in value.split(",")}
    )
    if not members:
        raise ValueError("At least one milestone or lane identifier is required")
    return members


def _proof(lane, sha, receipt):
    if (
        not isinstance(lane, str)
        or not isinstance(sha, str)
        or not isinstance(receipt, str)
        or not receipt.strip()
    ):
        raise ValueError("Expected non-empty string lane, sha, and receipt")
    sha = sha.lower()
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha) or not sha.strip("0"):
        raise ValueError("Expected a full nonzero Git SHA")
    data = Path(receipt).read_bytes()
    doc = json.loads(data)
    doc_sha = doc.get("sha") if isinstance(doc, dict) else None
    if (
        not isinstance(doc, dict)
        or doc.get("lane") != lane
        or not isinstance(doc_sha, str)
        or doc_sha.lower() != sha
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
    try:
        state = json.loads(row[0])
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed milestone record: {name}") from exc
    if (
        not isinstance(state, dict)
        or not all(
            key in state
            for key in (
                "name",
                "id",
                "required",
                "subscribers",
                "arrivals",
                "deliveries",
            )
        )
        or not isinstance(state["required"], list)
        or not isinstance(state["subscribers"], list)
        or not isinstance(state["arrivals"], dict)
        or not isinstance(state["deliveries"], dict)
    ):
        raise ValueError(f"Malformed milestone record: {name}")
    return state


def _save(db, state):
    db.execute(
        "INSERT OR REPLACE INTO barriers VALUES (?,?)",
        (state["name"], json.dumps(state, sort_keys=True)),
    )


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.milestones"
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


def _record_invocation(ops, execution, detail):
    fields = dict(
        stage="invoked",
        execution_id=execution,
        capability_id="bus.milestone",
        detail=detail,
    )
    # The shared writer always appends ".ops" to its repository root.
    if ops.name == ".ops":
        return record_capability_event(ops.parent, **fields)

    # SQLite serializes milestone writers. Recover a custom ledger append
    # that succeeded before the corresponding SQLite checkpoint.
    path = ops / "capability_ledger.jsonl"
    with path.open("a+", encoding="utf-8") as ledger:
        ledger.seek(0)
        for line in ledger:
            if execution not in line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(row, dict)
                and row.get("execution_id") == execution
                and row.get("stage") == "invoked"
            ):
                return row
        event = normalize_ledger_record(
            {
                **fields,
                "schema_version": "1.0",
                "event_id": f"evt_{uuid.uuid4().hex[:16]}",
                "parent_event_id": None,
                "provenance": PROVENANCE_LIVE,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        ledger.write(json.dumps(event, sort_keys=True) + "\n")
        return event


def _release(db, ops, name, target):
    # Serialize competing final arrivals and checkpoint each external effect.
    # Stable keys cover a crash between router acceptance and SQLite commit.
    delivered_envelope_id = None
    new_ledger_event_id = None
    execution = None
    arrivals_count = 0
    required_count = 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        state = _load(db, name)
        execution = state["id"]
        if target:
            if target in state["deliveries"]:
                return
            envelope = make_envelope(
                envelope_id=state["wake_ids"][target],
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
            )
            result = route_envelope(envelope, ops_dir=ops)
            if (
                not result.get("ok")
                or result.get("envelope_id") != envelope.envelope_id
            ):
                raise ValueError(f"Wake failed for {target}")
            delivered_envelope_id = result["envelope_id"]
            state["deliveries"][target] = delivered_envelope_id
        elif not state["ledger_event"]:
            # Router acceptance does not establish downstream consumption.
            event = _record_invocation(
                ops,
                execution,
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
            new_ledger_event_id = event["event_id"]
            arrivals_count = len(state["arrivals"])
            required_count = len(state["required"])
            state["ledger_event"] = new_ledger_event_id
        _save(db, state)
    # #2593 contract: direct _run/_release calls without FRACTALPUS_OPS_DIR keep ops/capability_ledger.jsonl to the single bus.milestone barrier record.
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        if delivered_envelope_id is not None:
            _emit_bus_decision_effect(
                action="release",
                effective=True,
                consumer_id="org_bus.milestone_wake_consumer",
                activation_mechanism="fractalpus.bus.milestones:_release",
                before=f"pending:{target}",
                after=f"delivered:{delivered_envelope_id}",
                receipt_id=f"milestone:{name}:{target}:{delivered_envelope_id}",
                ops_dir=ops,
                detail={
                    "milestone": name,
                    "target": target,
                    "envelope_id": delivered_envelope_id,
                },
            )
        elif new_ledger_event_id is not None:
            _emit_bus_decision_effect(
                action="release",
                effective=False,
                consumer_id="org_bus.milestone_barrier_consumer",
                activation_mechanism="fractalpus.bus.milestones:_release",
                before=f"arrivals:{arrivals_count}/{required_count}",
                after=f"barrier_invoked:{new_ledger_event_id}",
                receipt_id=f"milestone:{name}:barrier:{execution}",
                ops_dir=ops,
                detail={
                    "milestone": name,
                    "execution_id": execution,
                    "ledger_event": new_ledger_event_id,
                },
            )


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
                ready = len(state["arrivals"]) == len(state["required"])
                # Commit identities with the final arrival, before any router call.
                if ready and "wake_ids" not in state:
                    state["wake_ids"] = {
                        target: state["deliveries"].get(target) or uuid.uuid4().hex
                        for target in state["subscribers"]
                    }
                _save(db, state)
            if ready:
                for target in state["subscribers"]:
                    _release(db, ops, name, target)
                _release(db, ops, name, None)
        state = _load(db, name)
        state["pending"] = sorted(set(state["required"]) - state["arrivals"].keys())
        state["complete"] = bool(state["ledger_event"])
        # #2593 contract: direct _run/_release calls without FRACTALPUS_OPS_DIR keep ops/capability_ledger.jsonl to the single bus.milestone barrier record.
        if os.environ.get("FRACTALPUS_OPS_DIR"):
            _emit_bus_decision_effect(
                action="run",
                effective=args.action in ("create", "arrive"),
                consumer_id="org_bus.milestone_cli_consumer",
                activation_mechanism="fractalpus.bus.milestones:_run",
                before=f"{args.action}:{name}",
                after=f"complete:{state['complete']}:pending:{len(state['pending'])}",
                receipt_id=f"milestone:{args.action}:{name}:{state['id']}",
                ops_dir=ops,
                detail={
                    "subaction": args.action,
                    "milestone": name,
                    "complete": bool(state["complete"]),
                    "pending_count": len(state["pending"]),
                },
            )
        return state


def _handle(args):
    ops_hint = Path(args.ops_dir) if getattr(args, "ops_dir", None) else None
    action_name = getattr(args, "action", "unknown")
    milestone_name = getattr(args, "name", "")
    try:
        state = _run(args)
        _emit_bus_decision_effect(
            action="handle",
            effective=action_name in ("create", "arrive"),
            consumer_id="org_bus.milestone_cli_consumer",
            activation_mechanism="fractalpus.bus.milestones:_handle",
            before=f"{action_name}:{milestone_name}",
            after=f"ok:complete:{state.get('complete', False)}",
            receipt_id=f"milestone:handle:{milestone_name or 'unknown'}",
            ops_dir=ops_hint,
            detail={
                "subaction": action_name,
                "complete": bool(state.get("complete", False)),
            },
        )
        print(json.dumps({"ok": True, **state}))
        return 0
    except (ValueError, OSError, sqlite3.Error, RuntimeError) as exc:
        _emit_bus_decision_effect(
            action="handle",
            effective=False,
            consumer_id="org_bus.milestone_cli_consumer",
            activation_mechanism="fractalpus.bus.milestones:_handle",
            before=f"{action_name}:{milestone_name}",
            after=f"error:{type(exc).__name__}",
            receipt_id=f"milestone:error:{milestone_name or 'unknown'}",
            ops_dir=ops_hint,
            detail={"error_type": type(exc).__name__},
        )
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
