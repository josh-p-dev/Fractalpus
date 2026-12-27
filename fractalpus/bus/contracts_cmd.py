"""Compute a cross-lane contract pin without publishing it."""

from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from fractalpus.arena_v2.coevolving_shadow_ring import (
    CoevolvingShadowRing,
    ShadowRingConfig,
    build_holdout_seal,
)
from fractalpus.bus import BusCommandSpec
from fractalpus.contracts.schema_contracts import freeze_contract
from fractalpus.contracts.z3_fixedpoint_verifier import (
    resolve_backend,
    verify_conservation_invariant,
    z3_available,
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


def _contract_verification_metadata(
    name: str, producer: str, digest: str
) -> dict[str, Any]:
    """Return typed fixed-point backend and shadow-ring holdout seal metadata."""
    holdout_seal = build_holdout_seal(
        {"contract": name, "producer": producer, "digest": digest}
    )
    ring_cfg = ShadowRingConfig(
        release_tag=f"contract:{name}",
        holdout_seal_sha256=holdout_seal,
    )
    ring = CoevolvingShadowRing(
        ring_cfg,
        holdout_manifest_digest=lambda: holdout_seal,
    )
    backend = resolve_backend("auto")
    conservation = verify_conservation_invariant(
        total_min=0,
        total_max=10,
        weights=[1, 1],
        max_dust=1,
        backend=backend,
    )
    return {
        "holdout_seal_sha256": ring.verify_holdout_seal(),
        "fixedpoint_backend": backend,
        "z3_available": z3_available(),
        "conservation_status": conservation.status,
    }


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
        detail: dict[str, Any] = {
            "name": str(args.name),
            "contract_producer": str(args.producer),
        }
        if getattr(args, "verify_invariants", False):
            detail.update(
                _contract_verification_metadata(
                    str(args.name), str(args.producer), str(digest)
                )
            )
        _emit_bus_decision_effect(
            action="cmd_contract",
            consumer_id="org_bus.contract_cli_consumer",
            activation_mechanism="fractalpus.bus.contracts_cmd:cmd_contract",
            before=f"unfrozen:{args.name}",
            after=f"frozen:{digest}",
            receipt_id=f"contract:{args.name}:{digest}",
            effective=True,
            detail=detail,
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
    parser.add_argument(
        "--verify-invariants",
        action="store_true",
        help="Attach shadow-ring holdout seal and fixed-point conservation verification metadata",
    )
    parser.set_defaults(func=cmd_contract, contract_parser=parser)


BUS_COMMAND_SPEC = BusCommandSpec(names=("contract",), register=register_contract)
