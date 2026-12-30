"""Drop-in CLI command cell for ``fractalpus world-merkle``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command
from fractalpus.ghost_hands.world_merkle_bridge import (
    benchmark_100_seats,
    compute_merkle_root,
    diff_world_state,
    query_seat_state,
    upsert_seat_delta,
)

_HELP = "Operate the Pure-Blood content-addressed world-state Merkle index"


def _load_json(path: Path | None, raw: str | None, *, default: Any) -> Any:
    if raw is not None:
        return json.loads(raw)
    if path is not None:
        return json.loads(path.read_text(encoding="utf-8"))
    if not sys.stdin.isatty():
        text = sys.stdin.read().strip()
        if text:
            return json.loads(text)
    return default


def _build_parser(name: str, subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(name, help=_HELP, description=_HELP)
    sub = parser.add_subparsers(dest="world_merkle_op", required=True)

    p_root = sub.add_parser("root", help="Compute canonical Merkle root over seats JSON")
    p_root.add_argument("--seats-file", type=Path, default=None, help="Path to seats JSON array")
    p_root.add_argument("--seats-json", type=str, default=None, help="Inline seats JSON array")
    p_root.add_argument("--no-native", action="store_true", help="Force python_fallback backend")
    p_root.add_argument("--json", action="store_true", help="Emit JSON output")

    p_upsert = sub.add_parser("upsert", help="Apply an incremental seat/dirty-tile delta")
    p_upsert.add_argument("--seats-file", type=Path, default=None, help="Path to seats JSON array")
    p_upsert.add_argument("--seats-json", type=str, default=None, help="Inline seats JSON array")
    p_upsert.add_argument("--delta-file", type=Path, default=None, help="Path to delta JSON object")
    p_upsert.add_argument("--delta-json", type=str, default=None, help="Inline delta JSON object")
    p_upsert.add_argument("--no-native", action="store_true", help="Force python_fallback backend")
    p_upsert.add_argument("--json", action="store_true", help="Emit JSON output")

    p_diff = sub.add_parser("diff", help="Diff two world-state seat snapshots")
    p_diff.add_argument("--before-file", type=Path, default=None, help="Path to before seats JSON")
    p_diff.add_argument("--before-json", type=str, default=None, help="Inline before seats JSON")
    p_diff.add_argument("--after-file", type=Path, default=None, help="Path to after seats JSON")
    p_diff.add_argument("--after-json", type=str, default=None, help="Inline after seats JSON")
    p_diff.add_argument("--no-native", action="store_true", help="Force python_fallback backend")
    p_diff.add_argument("--json", action="store_true", help="Emit JSON output")

    p_query = sub.add_parser("query", help="Query a seat hash and Merkle proof")
    p_query.add_argument("--seats-file", type=Path, default=None, help="Path to seats JSON array")
    p_query.add_argument("--seats-json", type=str, default=None, help="Inline seats JSON array")
    p_query.add_argument("--seat-id", required=True, help="Seat ID to query")
    p_query.add_argument("--no-native", action="store_true", help="Force python_fallback backend")
    p_query.add_argument("--json", action="store_true", help="Emit JSON output")

    p_bench = sub.add_parser("benchmark", help="Benchmark Merkle index at 100+ seat scale")
    p_bench.add_argument("--seats", type=int, default=128, help="Number of synthetic seats")
    p_bench.add_argument("--tiles", type=int, default=16, help="Tiles per seat")
    p_bench.add_argument("--queries", type=int, default=100, help="Number of proof queries")
    p_bench.add_argument("--no-native", action="store_true", help="Force python_fallback backend")
    p_bench.add_argument("--json", action="store_true", help="Emit JSON output")

    parser.set_defaults(func=cmd_world_merkle)
    return parser


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    return _build_parser("world-merkle", subparsers)


def _print_result(result: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2))
        return
    print(
        f"world-merkle {result.get('op', 'op')} "
        f"backend={result.get('backend')} "
        f"root={result.get('root_hash')} "
        f"elapsed_ms={result.get('elapsed_ms')}"
    )


@register_command(
    name="world-merkle",
    help=_HELP,
    register_parser=register_parser,
    group="native",
)
def cmd_world_merkle(args: argparse.Namespace) -> int:
    op = args.world_merkle_op
    prefer_native = not bool(getattr(args, "no_native", False))
    as_json = bool(getattr(args, "json", False))

    if op == "root":
        seats = _load_json(args.seats_file, args.seats_json, default=[])
        result = compute_merkle_root(seats, prefer_native=prefer_native)
    elif op == "upsert":
        seats = _load_json(args.seats_file, args.seats_json, default=[])
        delta = _load_json(args.delta_file, args.delta_json, default={})
        result = upsert_seat_delta(seats, delta, prefer_native=prefer_native)
    elif op == "diff":
        before = _load_json(args.before_file, args.before_json, default=[])
        after = _load_json(args.after_file, args.after_json, default=[])
        result = diff_world_state(before, after, prefer_native=prefer_native)
    elif op == "query":
        seats = _load_json(args.seats_file, args.seats_json, default=[])
        result = query_seat_state(seats, args.seat_id, prefer_native=prefer_native)
    elif op == "benchmark":
        result = benchmark_100_seats(
            seat_count=args.seats,
            tiles_per_seat=args.tiles,
            queries=args.queries,
            prefer_native=prefer_native,
        )
    else:
        raise ValueError(f"Unsupported world-merkle subcommand: {op}")

    _print_result(result, as_json=as_json)
    return 0 if result.get("ok") else 1
