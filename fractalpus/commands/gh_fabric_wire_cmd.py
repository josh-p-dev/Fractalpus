"""Drop-in CLI command cell: ``fractalpus gh-fabric-wire``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.fabric_runtime_wiring import (
    GhostHandsFabricRuntime,
    benchmark_fabric_wiring,
    fabric_status,
    verify_fabric_wiring,
)
from fractalpus.ghost_hands.seat_lease_bridge import DEFAULT_TTL_MS


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--receipt-path",
        type=Path,
        default=None,
        help="Optional path to append JSONL runtime wiring receipts.",
    )
    parser.add_argument(
        "--force-fallback",
        action="store_true",
        help="Force deterministic in-memory Python fallback backends.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def _parse_tiles(raw_tiles: list[str] | None) -> dict[str, str]:
    if not raw_tiles:
        return {"t0": "0000000000000000"}
    tiles: dict[str, str] = {}
    for entry in raw_tiles:
        if "=" not in entry:
            raise ValueError(f"Invalid --tile value {entry!r}; expected 'id=hash'.")
        tile_id, tile_hash = entry.split("=", 1)
        tile_id = tile_id.strip()
        tile_hash = tile_hash.strip()
        if not tile_id:
            raise ValueError(f"Invalid --tile value {entry!r}; tile id must be non-empty.")
        tiles[tile_id] = tile_hash
    return tiles


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-fabric-wire",
        help="Run, inspect, verify, and benchmark Ghost Hands <-> Pure-Blood S0 fabric runtime wiring.",
    )
    action_parsers = parser.add_subparsers(dest="action", required=True)

    cycle_p = action_parsers.add_parser(
        "cycle",
        help="Execute a single Ghost Hands <-> Pure-Blood S0 perception cycle.",
    )
    cycle_p.add_argument("--agent-id", required=True, help="Owning agent identifier.")
    cycle_p.add_argument("--seat-id", required=True, help="Seat identifier to lease.")
    cycle_p.add_argument("--hwnd", default="", help="Window HWND to lease.")
    cycle_p.add_argument("--profile-dir", default="", help="Browser profile directory to lease.")
    cycle_p.add_argument(
        "--tile",
        action="append",
        default=None,
        help="Tile hash entry in id=hash format (repeatable; defaults to t0=0000000000000000).",
    )
    cycle_p.add_argument("--uia-hash", default="", help="Optional UIA snapshot hash.")
    cycle_p.add_argument("--vision-hash", default="", help="Optional vision snapshot hash.")
    cycle_p.add_argument(
        "--ttl-ms",
        type=int,
        default=DEFAULT_TTL_MS,
        help=f"Lease TTL in milliseconds (default: {DEFAULT_TTL_MS}).",
    )
    cycle_p.add_argument(
        "--keep-lease",
        action="store_true",
        help="Do not release the acquired seat lease at the end of the cycle.",
    )
    _add_common_args(cycle_p)

    status_p = action_parsers.add_parser(
        "status",
        help="Report runtime wiring status and backend availability.",
    )
    _add_common_args(status_p)

    verify_p = action_parsers.add_parser(
        "verify",
        help="Verify end-to-end Ghost Hands <-> Pure-Blood S0 fabric wiring.",
    )
    _add_common_args(verify_p)

    bench_p = action_parsers.add_parser(
        "benchmark",
        help="Benchmark Ghost Hands <-> Pure-Blood S0 perception cycle latency.",
    )
    bench_p.add_argument(
        "--iterations",
        type=int,
        default=50,
        help="Number of perception cycles to run (default: 50).",
    )
    bench_p.add_argument(
        "--tiles-per-cycle",
        type=int,
        default=8,
        help="Number of tiles per benchmark cycle (default: 8).",
    )
    _add_common_args(bench_p)

    parser.set_defaults(func=cmd_gh_fabric_wire)
    return parser


def _emit(payload: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        ok = bool(payload.get("ok"))
        status = payload.get("status", "OK" if ok else "ERROR")
        elapsed = payload.get("elapsed_ms")
        elapsed_part = f" elapsed_ms={elapsed:.3f}" if isinstance(elapsed, (int, float)) else ""
        print(f"gh-fabric-wire ok={ok} status={status}{elapsed_part}")
        if "p50_ms" in payload:
            p95 = payload.get("p95_ms", 0.0)
            iterations = payload.get("iterations", 0)
            print(f"  iterations={iterations} p50={payload['p50_ms']:.3f}ms p95={p95:.3f}ms")
        elif "changed_count" in payload or "total_tiles" in payload:
            print(
                f"  changed={payload.get('changed_count', 0)} "
                f"total_tiles={payload.get('total_tiles', 0)}"
            )
    return 0 if payload.get("ok") else 1


def cmd_gh_fabric_wire(args: argparse.Namespace) -> int:
    action = args.action
    force_fallback = bool(args.force_fallback)
    receipt_path: Path | None = args.receipt_path
    as_json = bool(args.json)

    if action == "cycle":
        try:
            tile_hashes = _parse_tiles(args.tile)
        except ValueError as exc:
            return _emit({"ok": False, "status": "INVALID_TILE", "error": str(exc)}, as_json=as_json)
        runtime = GhostHandsFabricRuntime(
            force_fallback=force_fallback,
            receipt_path=receipt_path,
        )
        res = runtime.run_perception_cycle(
            agent_id=args.agent_id,
            seat_id=args.seat_id,
            hwnd=args.hwnd,
            profile_dir=args.profile_dir,
            tiles=tile_hashes,
            uia_hash=args.uia_hash,
            vision_hash=args.vision_hash,
            ttl_ms=args.ttl_ms,
            release=not args.keep_lease,
        )
        return _emit(res, as_json=as_json)

    if action == "status":
        res = fabric_status(
            force_fallback=force_fallback,
            receipt_path=receipt_path,
        )
        return _emit(res, as_json=as_json)

    if action == "verify":
        res = verify_fabric_wiring(
            force_fallback=force_fallback,
            receipt_path=receipt_path,
        )
        return _emit(res, as_json=as_json)

    if action == "benchmark":
        res = benchmark_fabric_wiring(
            iterations=args.iterations,
            tiles_per_cycle=args.tiles_per_cycle,
            force_fallback=force_fallback,
            receipt_path=receipt_path,
        )
        return _emit(res, as_json=as_json)

    return _emit({"ok": False, "status": "UNKNOWN_ACTION", "action": action}, as_json=as_json)


COMMAND_SPEC = CommandSpec(
    name="gh-fabric-wire",
    help="Run, inspect, verify, and benchmark Ghost Hands <-> Pure-Blood S0 fabric runtime wiring.",
    register_parser=register_parser,
    handler=cmd_gh_fabric_wire,
    group="ghost-hands",
)
