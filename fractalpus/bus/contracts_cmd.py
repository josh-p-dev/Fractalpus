"""Compute a cross-lane contract pin without publishing it."""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from fractalpus.bus import BusCommandSpec
from fractalpus.contracts.schema_contracts import freeze_contract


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
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.contracts_cmd"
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


def cmd_contract(args):
    try:
        schema = json.loads(args.schema)
        digest = freeze_contract(args.name, args.producer, "json", schema)
    except ValueError as exc:
        _emit_bus_decision_effect(
            action="cmd_contract",
            consumer_id="org_bus.contract_cli_consumer",
            activation_mechanism="fractalpus.bus.contracts_cmd:cmd_contract",
            before=f"unfrozen:{args.name}",
            after=f"error:{type(exc).__name__}",
            receipt_id=f"contract:{args.name}:error",
            effective=False,
            detail={
                "name": str(args.name),
                "contract_producer": str(args.producer),
                "error_type": type(exc).__name__,
            },
        )
        args.contract_parser.error(str(exc))
    else:
        _emit_bus_decision_effect(
            action="cmd_contract",
            consumer_id="org_bus.contract_cli_consumer",
            activation_mechanism="fractalpus.bus.contracts_cmd:cmd_contract",
            before=f"unfrozen:{args.name}",
            after=f"frozen:{digest}",
            receipt_id=f"contract:{args.name}:{digest}",
            effective=True,
            detail={"name": str(args.name), "contract_producer": str(args.producer)},
        )
        print(digest)
    return 0


def register_contract(subparsers):
    parser = subparsers.add_parser(
        "contract", allow_abbrev=False, help="Compute a JSON schema contract pin"
    )
    parser.add_argument("name")
    parser.add_argument("--producer", required=True)
    parser.add_argument("--schema", required=True, help="Inline JSON schema object")
    parser.set_defaults(func=cmd_contract, contract_parser=parser)


BUS_COMMAND_SPEC = BusCommandSpec(names=("contract",), register=register_contract)
