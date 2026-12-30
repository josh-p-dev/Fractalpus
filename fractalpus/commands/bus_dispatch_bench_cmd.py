"""Cellular CLI command: ``fractalpus bus-dispatch-bench``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.bus.blood_dispatch_bridge import (
    check_health,
    index_cards,
    route_inbox,
    run_dispatch_benchmark,
)
from fractalpus.commands import CommandSpec


def _load_json_array(input_path: str | None) -> list[dict[str, Any]]:
    raw_text = ""
    if input_path:
        raw_text = Path(input_path).read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        raw_text = sys.stdin.read()
    raw_text = raw_text.strip()
    if not raw_text:
        return []
    parsed = json.loads(raw_text)
    if not isinstance(parsed, list):
        raise TypeError("Input JSON must be an array of objects.")
    return parsed


def _format_human(mode: str, result: dict[str, Any]) -> str:
    backend = result.get("backend", "unknown")
    reason = result.get("fallback_reason")
    suffix = f" ({reason})" if reason else ""
    if mode == "health":
        return (
            f"bus-dispatch health: ok={result.get('ok')} "
            f"package={result.get('package')} backend={backend}{suffix}"
        )
    if mode == "index":
        return (
            f"bus-dispatch index: indexed={result.get('indexed_count')} "
            f"lookup_cid={result.get('lookup_cid')!r} found={result.get('lookup_found')} "
            f"elapsed_us={result.get('elapsed_us')} backend={backend}{suffix}"
        )
    if mode == "route":
        return (
            f"bus-dispatch route: total={result.get('total_messages')} "
            f"routed={result.get('routed_count')} elapsed_us={result.get('elapsed_us')} "
            f"backend={backend}{suffix}"
        )
    return (
        f"bus-dispatch bench: count={result.get('count')} iterations={result.get('iterations')} "
        f"avg_lookup_us={result.get('avg_lookup_us')} avg_route_us={result.get('avg_route_us')} "
        f"sub_ms={result.get('sub_ms')} backend={backend}{suffix}"
    )


def cmd_bus_dispatch_bench(args: argparse.Namespace) -> int:
    """Execute the Blood bus-dispatch benchmark/health/index/route command."""
    mode = str(getattr(args, "mode", "bench"))
    as_json = bool(getattr(args, "json", False))

    if mode == "health":
        result = check_health()
    elif mode == "index":
        cards = _load_json_array(getattr(args, "input", None))
        result = index_cards(cards, lookup_cid=getattr(args, "lookup", None))
    elif mode == "route":
        messages = _load_json_array(getattr(args, "input", None))
        result = route_inbox(messages, batch_size=getattr(args, "batch_size", None))
    else:
        count = int(getattr(args, "count", 256))
        iterations = int(getattr(args, "iterations", 50))
        result = run_dispatch_benchmark(count=count, iterations=iterations)

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(_format_human(mode, result))
    return 0 if bool(result.get("ok")) else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``bus-dispatch-bench`` subcommand."""
    p_bench = subparsers.add_parser(
        "bus-dispatch-bench",
        help="Run Blood native bus_dispatch health, card indexing, inbox routing, or sub-ms benchmarks.",
    )
    p_bench.add_argument(
        "--mode",
        choices=("bench", "health", "index", "route"),
        default="bench",
        help="Operation mode (default: 'bench').",
    )
    p_bench.add_argument(
        "--count",
        type=int,
        default=256,
        help="Synthetic item count for bench mode (default: 256).",
    )
    p_bench.add_argument(
        "--iterations",
        type=int,
        default=50,
        help="Benchmark iteration count for bench mode (default: 50).",
    )
    p_bench.add_argument(
        "--input",
        default=None,
        help="Path to JSON array input file for index/route modes.",
    )
    p_bench.add_argument(
        "--lookup",
        default=None,
        help="Card ID (cid) to look up in index mode.",
    )
    p_bench.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="Optional requested batch size for route mode (governed by live OS headroom).",
    )
    p_bench.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output machine-readable JSON.",
    )
    p_bench.set_defaults(func=cmd_bus_dispatch_bench)
    return p_bench


COMMAND_SPEC = CommandSpec(
    name="bus-dispatch-bench",
    help="Run Blood native bus_dispatch health, card indexing, inbox routing, or sub-ms benchmarks.",
    register_parser=register_parser,
    handler=cmd_bus_dispatch_bench,
    group="bus",
)
