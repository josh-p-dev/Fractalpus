"""Cellular CLI command: ``fractalpus world-compounding``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.world_state_compounding_ledger import (
    PERCEPTION_MODE,
    VALID_VERIFICATION_TIERS,
    CompoundingWindowRecord,
    RegressionTolerances,
    WorldStateCompoundingLedger,
    default_ledger_path,
)


def _resolve_ledger_path(args: argparse.Namespace) -> Path:
    raw = getattr(args, "ledger_path", None)
    return Path(raw) if raw else default_ledger_path()


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def cmd_world_compounding(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "world_compounding_cmd", None) or "report"
    as_json = bool(getattr(args, "json", False))
    ledger_path = _resolve_ledger_path(args)
    ledger = WorldStateCompoundingLedger(ledger_path)

    if subcmd == "record":
        record = CompoundingWindowRecord(
            window_id=args.window_id,
            concurrent_seats=args.concurrent_seats,
            cache_hit_rate=args.cache_hit_rate,
            dirty_tile_freshness_ms=args.freshness_ms,
            visual_grounding_accuracy=args.visual_grounding_accuracy,
            cost_per_action_usd=args.cost_per_action_usd,
            throughput_actions_per_sec=args.throughput_actions_per_sec,
            timestamp_utc=getattr(args, "timestamp_utc", "") or "",
            verification_tier=args.verification_tier,
            mode=PERCEPTION_MODE,
        )
        saved = ledger.append(record)
        _emit(
            {
                "command": "record",
                "ledger_path": str(ledger_path),
                "record": saved.to_dict(),
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "report":
        report = ledger.build_report()
        payload = report.to_dict()
        payload["command"] = "report"
        _emit(payload, as_json=as_json)
        return 0

    if subcmd == "check-regressions":
        tolerances = RegressionTolerances(
            throughput_drop_ratio=args.throughput_drop_ratio,
            freshness_increase_ms=args.freshness_increase_ms,
            accuracy_drop=args.accuracy_drop,
            cache_hit_rate_drop=args.cache_hit_rate_drop,
            cost_increase_ratio=args.cost_increase_ratio,
        )
        report = ledger.build_report(tolerances=tolerances)
        payload = report.to_dict()
        payload["command"] = "check-regressions"
        _emit(payload, as_json=as_json)
        return 1 if report.has_regressions else 0

    raise ValueError(f"Unknown world-compounding subcommand: {subcmd!r}")


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ledger-path",
        default=None,
        help="Path to the world-state compounding JSONL ledger file.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Pretty-print deterministic JSON output.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_wc = subparsers.add_parser(
        "world-compounding",
        help="Record, report, and check regressions on world-state compounding metrics.",
    )
    p_wc.set_defaults(func=cmd_world_compounding, world_compounding_cmd="report")
    sub = p_wc.add_subparsers(dest="world_compounding_cmd")

    p_record = sub.add_parser(
        "record",
        help="Append a compounding window measurement to the ledger.",
    )
    _add_common_args(p_record)
    p_record.add_argument("--window-id", required=True, help="Unique window identifier.")
    p_record.add_argument(
        "--concurrent-seats",
        type=int,
        required=True,
        help="Number of concurrent seats in this window.",
    )
    p_record.add_argument(
        "--cache-hit-rate",
        type=float,
        required=True,
        help="World-state cache hit rate in [0, 1].",
    )
    p_record.add_argument(
        "--freshness-ms",
        type=float,
        required=True,
        help="Dirty-tile freshness in milliseconds (>= 0).",
    )
    p_record.add_argument(
        "--visual-grounding-accuracy",
        type=float,
        required=True,
        help="Visual grounding accuracy in [0, 1].",
    )
    p_record.add_argument(
        "--cost-per-action-usd",
        type=float,
        required=True,
        help="Cost per action in USD (>= 0).",
    )
    p_record.add_argument(
        "--throughput-actions-per-sec",
        type=float,
        required=True,
        help="Throughput in actions per second (>= 0).",
    )
    p_record.add_argument(
        "--verification-tier",
        choices=VALID_VERIFICATION_TIERS,
        default="unit_verified",
        help="Honesty Ladder verification tier for this measurement.",
    )
    p_record.add_argument(
        "--timestamp-utc",
        default="",
        help="Optional UTC ISO-8601 timestamp (auto-filled if omitted).",
    )
    p_record.set_defaults(func=cmd_world_compounding, world_compounding_cmd="record")

    p_report = sub.add_parser(
        "report",
        help="Build and emit the compounding report from the ledger.",
    )
    _add_common_args(p_report)
    p_report.set_defaults(func=cmd_world_compounding, world_compounding_cmd="report")

    p_check = sub.add_parser(
        "check-regressions",
        help="Build report and exit 1 if regressions exceed tolerances.",
    )
    _add_common_args(p_check)
    p_check.add_argument(
        "--throughput-drop-ratio",
        type=float,
        default=0.05,
        help="Maximum allowed fractional drop in throughput between consecutive windows.",
    )
    p_check.add_argument(
        "--freshness-increase-ms",
        type=float,
        default=5.0,
        help="Maximum allowed increase in dirty-tile freshness (ms).",
    )
    p_check.add_argument(
        "--accuracy-drop",
        type=float,
        default=0.02,
        help="Maximum allowed drop in visual grounding accuracy.",
    )
    p_check.add_argument(
        "--cache-hit-rate-drop",
        type=float,
        default=0.02,
        help="Maximum allowed drop in cache hit rate.",
    )
    p_check.add_argument(
        "--cost-increase-ratio",
        type=float,
        default=0.05,
        help="Maximum allowed fractional increase in cost per action (USD).",
    )
    p_check.set_defaults(func=cmd_world_compounding, world_compounding_cmd="check-regressions")

    return p_wc


COMMAND_SPEC = CommandSpec(
    name="world-compounding",
    help="Record, report, and check regressions on world-state compounding metrics.",
    register_parser=register_parser,
    handler=cmd_world_compounding,
    group="ghost_hands",
)
