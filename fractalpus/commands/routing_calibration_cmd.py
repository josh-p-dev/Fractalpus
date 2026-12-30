"""Self-registering CLI command cell for closed-loop routing posterior calibration."""

from __future__ import annotations

import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.routing.bandit_calibration import (
    evaluate_calibration,
    format_calibration_summary,
)


def cmd_routing_calibration(args: Any) -> int:
    replay = getattr(args, "replay", None)
    kwargs: dict[str, Any] = {}
    if replay:
        kwargs["ledger_path"] = replay
        kwargs["replay_mode"] = True
    else:
        kwargs["ledger_path"] = getattr(args, "ledger", None)
        kwargs["ops_dir"] = getattr(args, "ops_dir", None)
        kwargs["replay_mode"] = False

    bins = getattr(args, "bins", None)
    if bins is not None:
        kwargs["num_bins"] = int(bins)
    min_samples = getattr(args, "min_samples", None)
    if min_samples is not None:
        kwargs["min_samples"] = int(min_samples)

    report = evaluate_calibration(**kwargs)
    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True, allow_nan=False))
    else:
        print(format_calibration_summary(report))
    return 0


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "routing-calibration",
        help="Evaluate closed-loop Thompson/Pareto posterior calibration.",
    )
    parser.add_argument(
        "--ledger",
        default=None,
        help="Path to routing_ledger.jsonl to evaluate.",
    )
    parser.add_argument(
        "--replay",
        default=None,
        help="Path to an offline replay JSONL ledger (enables replay mode).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output.",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Override .ops directory when resolving the default ledger.",
    )
    parser.add_argument(
        "--bins",
        type=int,
        default=None,
        help="Number of equal-width probability bins for ECE.",
    )
    parser.add_argument(
        "--min-samples",
        type=int,
        default=None,
        help="Minimum valid observations required before issuing a verdict.",
    )
    parser.set_defaults(func=cmd_routing_calibration)
    return parser


COMMAND_SPEC = CommandSpec(
    name="routing-calibration",
    help="Evaluate closed-loop Thompson/Pareto posterior calibration.",
    register_parser=register_parser,
    handler=cmd_routing_calibration,
    group="routing",
)
