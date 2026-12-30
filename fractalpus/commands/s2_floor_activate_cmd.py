"""Cellular CLI command: ``fractalpus s2-floor-activate`` (S2 ``:floor`` cost-arbitrage activator)."""

from __future__ import annotations

import argparse
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.routing.s2_floor_arbitrage import (
    HeadroomSnapshot,
    S2FloorArbitrageActivator,
    route_workload,
)


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def cmd_s2_floor(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "s2_floor_cmd", None) or "scorecard"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "route":
        decision = route_workload(str(getattr(args, "workload", "")))
        _emit(
            {
                "command": "route",
                **decision.to_dict(),
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "dispatch":
        activator = S2FloorArbitrageActivator(
            cache_dir=getattr(args, "cache_dir", None),
            receipts_path=getattr(args, "receipts_path", None),
        )
        headroom = HeadroomSnapshot()
        result = activator.dispatch(
            str(getattr(args, "workload", "")),
            str(getattr(args, "prompt", "")),
            headroom=headroom,
        )
        _emit(
            {
                "command": "dispatch",
                **result,
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "scorecard":
        activator = S2FloorArbitrageActivator(
            cache_dir=getattr(args, "cache_dir", None),
            receipts_path=getattr(args, "receipts_path", None),
        )
        data = activator.scorecard()
        _emit(
            {
                "command": "scorecard",
                **data,
            },
            as_json=as_json,
        )
        return 0

    raise ValueError(f"Unknown s2-floor-activate subcommand: {subcmd!r}")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_s2 = subparsers.add_parser(
        "s2-floor-activate",
        help="S2 :floor cost-arbitrage router, SHA-256 disk cache, and scorecard.",
    )
    p_s2.set_defaults(func=cmd_s2_floor, s2_floor_cmd="scorecard")
    sub = p_s2.add_subparsers(dest="s2_floor_cmd")

    p_route = sub.add_parser("route", help="Evaluate workload eligibility for S2 :floor routing.")
    p_route.add_argument("--workload", required=True, help="Workload identifier to evaluate.")
    p_route.add_argument("--json", action="store_true", help="Pretty-print deterministic JSON output.")
    p_route.set_defaults(func=cmd_s2_floor, s2_floor_cmd="route")

    p_dispatch = sub.add_parser(
        "dispatch",
        help="Route and dispatch a workload with SHA-256 caching and receipt emission.",
    )
    p_dispatch.add_argument("--workload", required=True, help="Workload identifier to dispatch.")
    p_dispatch.add_argument("--prompt", required=True, help="Prompt payload to route and cache.")
    p_dispatch.add_argument("--cache-dir", default=None, help="Directory for SHA-256 cache entries.")
    p_dispatch.add_argument(
        "--receipts-path",
        default=None,
        help="JSONL path for emitted cost-arbitrage receipts.",
    )
    p_dispatch.add_argument("--json", action="store_true", help="Pretty-print deterministic JSON output.")
    p_dispatch.set_defaults(func=cmd_s2_floor, s2_floor_cmd="dispatch")

    p_scorecard = sub.add_parser(
        "scorecard",
        help="Compute compounding S2 :floor scorecard telemetry from recorded receipts.",
    )
    p_scorecard.add_argument("--cache-dir", default=None, help="Directory for SHA-256 cache entries.")
    p_scorecard.add_argument(
        "--receipts-path",
        default=None,
        help="JSONL path for emitted cost-arbitrage receipts.",
    )
    p_scorecard.add_argument("--json", action="store_true", help="Pretty-print deterministic JSON output.")
    p_scorecard.set_defaults(func=cmd_s2_floor, s2_floor_cmd="scorecard")

    return p_s2


COMMAND_SPEC = CommandSpec(
    name="s2-floor-activate",
    help="S2 :floor cost-arbitrage router, SHA-256 disk cache, and scorecard.",
    register_parser=register_parser,
    handler=cmd_s2_floor,
    group="routing",
)
