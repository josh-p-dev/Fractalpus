"""Cellular CLI command: ``fractalpus auction`` (continuous auction scheduler)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.economics.auction_scheduler import (
    ContinuousAuctionScheduler,
    HostResourceTelemetry,
    bid_from_dict,
    lease_to_dict,
    score_to_dict,
    telemetry_from_dict,
)


def _load_json_payload(path_arg: str | None, inline_arg: str | None) -> Any:
    if inline_arg:
        return json.loads(inline_arg)
    if path_arg:
        return json.loads(Path(path_arg).read_text(encoding="utf-8"))
    return []


def _load_bids(args: argparse.Namespace) -> list[dict[str, Any]]:
    raw = _load_json_payload(
        getattr(args, "bids", None),
        getattr(args, "bids_json", None),
    )
    if isinstance(raw, dict) and "bids" in raw:
        raw = raw["bids"]
    if not isinstance(raw, list):
        raise ValueError("Bids payload must be a JSON list or an object with a 'bids' list")
    return raw


def _load_telemetry(args: argparse.Namespace) -> HostResourceTelemetry | None:
    path_arg = getattr(args, "telemetry", None)
    inline_arg = getattr(args, "telemetry_json", None)
    if not path_arg and not inline_arg:
        return None
    raw = _load_json_payload(path_arg, inline_arg)
    if not isinstance(raw, dict):
        raise ValueError("Telemetry payload must be a JSON object")
    return telemetry_from_dict(raw)


def _build_scheduler(args: argparse.Namespace) -> ContinuousAuctionScheduler:
    completed_raw = getattr(args, "completed", None) or ""
    completed = [c.strip() for c in completed_raw.split(",") if c.strip()]
    scheduler = ContinuousAuctionScheduler(
        use_jev_refinement=bool(getattr(args, "use_jev", False)),
        completed_tasks=completed,
    )
    for item in _load_bids(args):
        scheduler.submit_bid(bid_from_dict(item))
    return scheduler


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def cmd_auction(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "auction_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))
    scheduler = _build_scheduler(args)

    if subcmd == "score":
        ranked = scheduler.rank_bids(
            include_pending_contention=bool(getattr(args, "include_pending_contention", False))
        )
        _emit({"command": "score", "ranked": [score_to_dict(s) for s in ranked]}, as_json=as_json)
        return 0

    if subcmd == "clear":
        telemetry = _load_telemetry(args)
        claimed = scheduler.clear_batch(telemetry=telemetry)
        _emit(
            {
                "command": "clear",
                "claimed": [lease_to_dict(lease) for lease in claimed],
                "remaining_pending": [score_to_dict(s) for s in scheduler.rank_bids()],
            },
            as_json=as_json,
        )
        return 0

    if subcmd == "status":
        snapshot = scheduler.status_snapshot()
        snapshot["command"] = "status"
        _emit(snapshot, as_json=as_json)
        return 0

    raise ValueError(f"Unknown auction subcommand: {subcmd!r}")


def _add_common_io_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bids", help="Path to JSON file containing candidate bids.")
    parser.add_argument("--bids-json", help="Inline JSON string containing candidate bids.")
    parser.add_argument(
        "--completed",
        default="",
        help="Comma-separated list of already completed task IDs.",
    )
    parser.add_argument(
        "--use-jev",
        action="store_true",
        help="Optionally refine bid urgency via hosted jev-1.16.0 when configured.",
    )
    parser.add_argument("--json", action="store_true", help="Pretty-print deterministic JSON output.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_auction = subparsers.add_parser(
        "auction",
        help="Continuous value-per-dollar-per-conflict-cone auction scheduler.",
    )
    p_auction.set_defaults(func=cmd_auction, auction_cmd="status")
    sub = p_auction.add_subparsers(dest="auction_cmd")

    p_score = sub.add_parser("score", help="Score and rank candidate task bids.")
    _add_common_io_args(p_score)
    p_score.add_argument(
        "--include-pending-contention",
        action="store_true",
        help="Include pending-vs-pending conflict cone overlap in score penalty.",
    )
    p_score.set_defaults(func=cmd_auction, auction_cmd="score")

    p_clear = sub.add_parser("clear", help="Continuously clear disjoint ready bids.")
    _add_common_io_args(p_clear)
    p_clear.add_argument("--telemetry", help="Path to JSON file with host resource telemetry.")
    p_clear.add_argument("--telemetry-json", help="Inline JSON string with host resource telemetry.")
    p_clear.set_defaults(func=cmd_auction, auction_cmd="clear")

    p_status = sub.add_parser("status", help="Show deterministic auction scheduler status.")
    _add_common_io_args(p_status)
    p_status.set_defaults(func=cmd_auction, auction_cmd="status")

    return p_auction


COMMAND_SPEC = CommandSpec(
    name="auction",
    help="Continuous value-per-dollar-per-conflict-cone auction scheduler.",
    register_parser=register_parser,
    handler=cmd_auction,
    group="economics",
)
