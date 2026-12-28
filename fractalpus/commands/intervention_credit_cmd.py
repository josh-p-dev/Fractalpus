"""Cellular CLI command: ``fractalpus intervention-credit`` (SS-31 telemetry & trust)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.eval.intervention_telemetry import (
    compute_intervention_metrics,
    query_interventions,
    record_intervention,
)
from fractalpus.routing.intervention_credit import (
    load_trust_store,
    update_scar_and_routing_trust,
    update_scar_and_routing_trust_batch,
)


def _emit(payload: dict[str, Any], *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def cmd_intervention_credit(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "intervention_cmd", None) or "metrics"
    ops_dir = getattr(args, "ops_dir", None)
    as_json = bool(getattr(args, "json", False))

    if subcmd == "record":
        rec = record_intervention(
            warning_id=str(args.warning_id),
            warning_source=str(args.warning_source),
            warning_issued=bool(args.warning_issued),
            plan_delta_detected=bool(args.plan_delta_detected),
            outcome=str(args.outcome),
            lane_cid=str(args.lane_cid),
            predicted_risk=getattr(args, "predicted_risk", None),
            ops_dir=ops_dir,
        )
        credit_res = None
        if bool(getattr(args, "update_trust", False)):
            credit_res = update_scar_and_routing_trust(
                rec,
                ops_dir=ops_dir,
                persist=True,
            ).to_dict()
        _emit(
            {
                "command": "record",
                "record": rec.to_dict(),
                "credit_update": credit_res,
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "trust":
        replay_count = 0
        if bool(getattr(args, "replay", False)):
            records = query_interventions(ops_dir=ops_dir)
            replay_results, store = update_scar_and_routing_trust_batch(
                records,
                trust_store={},
                ops_dir=ops_dir,
                persist=True,
            )
            replay_count = len(replay_results)
        else:
            store = load_trust_store(ops_dir=ops_dir)
        _emit(
            {
                "command": "trust",
                "warning_count": len(store),
                "replay_count": replay_count,
                "warnings": {wid: st.to_dict() for wid, st in sorted(store.items())},
            },
            as_json=as_json,
        )
        return 0

    records = query_interventions(
        warning_id=getattr(args, "warning_id", None),
        warning_source=getattr(args, "warning_source", None),
        ops_dir=ops_dir,
    )
    metrics = compute_intervention_metrics(records)
    _emit({"command": "metrics", "metrics": metrics.to_dict()}, as_json=as_json)
    return 0


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "intervention-credit",
        help="SS-31 intervention telemetry, metrics, and scar/routing trust updates",
    )
    parser.add_argument("--ops-dir", default=None, help="Override .ops directory path")
    parser.add_argument("--json", action="store_true", help="Pretty-print JSON output")
    sub = parser.add_subparsers(dest="intervention_cmd")

    p_metrics = sub.add_parser(
        "metrics",
        help="Show separated predictive_accuracy and intervention_effectiveness metrics",
    )
    p_metrics.add_argument("--warning-id", default=None)
    p_metrics.add_argument("--warning-source", default=None)
    p_metrics.set_defaults(func=cmd_intervention_credit)

    p_record = sub.add_parser("record", help="Record an SS-31 intervention telemetry event")
    p_record.add_argument("--warning-id", required=True)
    p_record.add_argument("--warning-source", default="hook")
    p_record.add_argument("--warning-issued", action="store_true", default=False)
    p_record.add_argument("--plan-delta-detected", action="store_true", default=False)
    p_record.add_argument("--outcome", required=True)
    p_record.add_argument("--lane-cid", required=True)
    p_record.add_argument("--predicted-risk", type=float, default=None)
    p_record.add_argument("--update-trust", action="store_true", default=False)
    p_record.set_defaults(func=cmd_intervention_credit)

    p_trust = sub.add_parser("trust", help="Inspect or replay SS-31 warning/scar trust state")
    p_trust.add_argument("--replay", action="store_true", default=False)
    p_trust.set_defaults(func=cmd_intervention_credit)

    parser.set_defaults(func=cmd_intervention_credit)
    return parser


COMMAND_SPEC = CommandSpec(
    name="intervention-credit",
    help="SS-31 intervention telemetry, metrics, and scar/routing trust updates",
    register_parser=register_parser,
    handler=cmd_intervention_credit,
    group="eval",
)
