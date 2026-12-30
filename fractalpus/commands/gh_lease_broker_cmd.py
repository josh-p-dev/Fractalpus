"""Drop-in CLI command cell: ``fractalpus gh-lease-broker``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.seat_lease_bridge import (
    DEFAULT_TTL_MS,
    SeatLeaseBrokerClient,
    acquire_seat_lease,
    benchmark_broker,
    broker_status,
    discover_seat_lease_broker_binary,
    list_active_leases,
    release_seat_lease,
    renew_seat_lease,
)


def _add_backend_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--binary-path",
        type=Path,
        default=None,
        help="Optional explicit path to the seat_lease_broker binary.",
    )
    parser.add_argument(
        "--force-fallback",
        action="store_true",
        help="Force the deterministic in-memory Python fallback backend.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-lease-broker",
        help="Acquire, renew, release, inspect, and benchmark Pure-Blood S0 seat leases.",
    )
    action_parsers = parser.add_subparsers(dest="action", required=True)

    acquire_p = action_parsers.add_parser(
        "acquire",
        help="Atomically acquire a unified lease across seat_id, hwnd, and profile_dir.",
    )
    acquire_p.add_argument("--agent-id", required=True, help="Owning agent identifier.")
    acquire_p.add_argument("--seat-id", default="", help="Seat identifier to lease.")
    acquire_p.add_argument("--hwnd", default="", help="Window HWND to lease.")
    acquire_p.add_argument("--profile-dir", default="", help="Browser profile directory to lease.")
    acquire_p.add_argument(
        "--ttl-ms",
        type=int,
        default=DEFAULT_TTL_MS,
        help=f"Lease TTL in milliseconds (default: {DEFAULT_TTL_MS}).",
    )
    acquire_p.add_argument("--now-ms", type=int, default=None, help="Override timestamp in ms.")
    _add_backend_args(acquire_p)

    release_p = action_parsers.add_parser(
        "release",
        help="Release an active lease by token and owner agent_id.",
    )
    release_p.add_argument("--lease-token", required=True, help="Lease token returned by acquire.")
    release_p.add_argument("--agent-id", required=True, help="Owning agent identifier.")
    _add_backend_args(release_p)

    renew_p = action_parsers.add_parser(
        "renew",
        help="Extend an active lease TTL by token and owner agent_id.",
    )
    renew_p.add_argument("--lease-token", required=True, help="Lease token returned by acquire.")
    renew_p.add_argument("--agent-id", required=True, help="Owning agent identifier.")
    renew_p.add_argument(
        "--ttl-ms",
        type=int,
        default=DEFAULT_TTL_MS,
        help=f"New TTL from now_ms in milliseconds (default: {DEFAULT_TTL_MS}).",
    )
    renew_p.add_argument("--now-ms", type=int, default=None, help="Override timestamp in ms.")
    _add_backend_args(renew_p)

    status_p = action_parsers.add_parser(
        "status",
        help="Report broker counters, active leases, and discovered native binary path.",
    )
    status_p.add_argument("--now-ms", type=int, default=None, help="Override timestamp in ms.")
    status_p.add_argument(
        "--list-leases",
        action="store_true",
        help="Include active lease entries in the output.",
    )
    _add_backend_args(status_p)

    bench_p = action_parsers.add_parser(
        "benchmark",
        help="Run a round-trip acquire/renew/release latency benchmark.",
    )
    bench_p.add_argument(
        "--iterations",
        type=int,
        default=200,
        help="Number of acquire/renew/release cycles to run (default: 200).",
    )
    _add_backend_args(bench_p)

    parser.set_defaults(func=cmd_gh_lease_broker)
    return parser


def _make_client(args: argparse.Namespace) -> SeatLeaseBrokerClient | None:
    if args.binary_path is not None:
        return SeatLeaseBrokerClient(
            binary_path=args.binary_path,
            force_fallback=bool(args.force_fallback),
        )
    return None


def _emit(payload: dict, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        backend = payload.get("backend", "unknown")
        status = payload.get("status", "UNKNOWN")
        elapsed = payload.get("elapsed_ms", 0.0)
        print(f"gh-lease-broker status={status} backend={backend} elapsed_ms={elapsed:.3f}")
        if "p50_ms" in payload:
            print(
                f"  iterations={payload['iterations']} total_ops={payload['total_ops']} "
                f"p50={payload['p50_ms']:.3f}ms p95={payload['p95_ms']:.3f}ms "
                f"ops/s={payload['ops_per_sec']:.0f}"
            )
        elif "active_count" in payload:
            print(
                f"  active={payload['active_count']} granted={payload.get('total_granted', 0)} "
                f"conflicts={payload.get('total_conflicts', 0)} "
                f"renewed={payload.get('total_renewed', 0)} "
                f"released={payload.get('total_released', 0)} "
                f"expired={payload.get('total_expired', 0)}"
            )
    return 0 if payload.get("ok") else 1


def cmd_gh_lease_broker(args: argparse.Namespace) -> int:
    action = args.action
    client = _make_client(args)
    force_fallback = bool(args.force_fallback)
    try:
        if action == "acquire":
            res = acquire_seat_lease(
                agent_id=args.agent_id,
                seat_id=args.seat_id,
                hwnd=args.hwnd,
                profile_dir=args.profile_dir,
                ttl_ms=args.ttl_ms,
                now_ms=args.now_ms,
                client=client,
                force_fallback=force_fallback,
            )
            return _emit(res, as_json=bool(args.json))

        if action == "release":
            res = release_seat_lease(
                lease_token=args.lease_token,
                agent_id=args.agent_id,
                client=client,
                force_fallback=force_fallback,
            )
            return _emit(res, as_json=bool(args.json))

        if action == "renew":
            res = renew_seat_lease(
                lease_token=args.lease_token,
                agent_id=args.agent_id,
                ttl_ms=args.ttl_ms,
                now_ms=args.now_ms,
                client=client,
                force_fallback=force_fallback,
            )
            return _emit(res, as_json=bool(args.json))

        if action == "status":
            res = broker_status(
                now_ms=args.now_ms,
                client=client,
                force_fallback=force_fallback,
            )
            binary = discover_seat_lease_broker_binary()
            res["discovered_binary"] = str(binary) if binary is not None else None
            if args.list_leases:
                listed = list_active_leases(
                    now_ms=args.now_ms,
                    client=client,
                    force_fallback=force_fallback,
                )
                res["leases"] = listed.get("leases", [])
            return _emit(res, as_json=bool(args.json))

        if action == "benchmark":
            res = benchmark_broker(
                iterations=args.iterations,
                client=client,
                force_fallback=force_fallback,
            )
            return _emit(res, as_json=bool(args.json))

        return _emit({"ok": False, "status": "UNKNOWN_ACTION", "action": action}, as_json=bool(args.json))
    finally:
        if client is not None:
            client.close()


COMMAND_SPEC = CommandSpec(
    name="gh-lease-broker",
    help="Acquire, renew, release, inspect, and benchmark Pure-Blood S0 seat leases.",
    register_parser=register_parser,
    handler=cmd_gh_lease_broker,
    group="ghost-hands",
)
