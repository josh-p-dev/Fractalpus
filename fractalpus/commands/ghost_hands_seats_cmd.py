"""Cellular CLI command: ``fractalpus ghost-hands-seats`` (probe, bench, status, cleanup)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.docker_seat_runtime import (
    DockerSeatRuntime,
    compute_dynamic_seat_capacity,
)
from fractalpus.ghost_hands.hardware_seat_broker import (
    HardwareSeatBroker,
    SeatPlane,
    validate_input_purity,
)

_CANON_INPUT_METHODS = ("mouse_move", "mouse_click", "mouse_drag", "key_press")


def _parse_tiers(raw: str) -> list[int]:
    tiers: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        value = int(token)
        if value <= 0:
            raise argparse.ArgumentTypeError(f"Tier size must be a positive integer, got {value}")
        tiers.append(value)
    if not tiers:
        raise argparse.ArgumentTypeError("At least one positive integer tier must be provided")
    return tiers


def _build_parser(prog: str = "fractalpus ghost-hands-seats") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Docker/GPU isolated hardware-input seat runtime CLI (Canon Law 1).",
    )
    sub = parser.add_subparsers(dest="subcommand")

    p_probe = sub.add_parser("probe", help="Probe Docker/GPU host telemetry and dynamic seat capacity.")
    p_probe.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_bench = sub.add_parser("bench", help="Run isolated hardware-seat scaling benchmark tiers.")
    p_bench.add_argument(
        "--tiers",
        default="10,50,100",
        help="Comma-separated positive integer seat counts (default: 10,50,100).",
    )
    p_bench.add_argument("--rebuild", action="store_true", help="Force rebuild of the seat container image.")
    p_bench.add_argument(
        "--base-display",
        type=int,
        default=100,
        help="Starting X11 display index inside container (must be >= 2, default: 100).",
    )
    p_bench.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_status = sub.add_parser("status", help="Report active orphan containers and host probe summary.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_cleanup = sub.add_parser("cleanup", help="Remove any labeled orphan ghost-seat containers.")
    p_cleanup.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def _cmd_probe(args: argparse.Namespace) -> int:
    runtime = DockerSeatRuntime()
    result = runtime.probe()
    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        cap = result.get("capacity") or {}
        print(f"Docker available : {result.get('docker_available', False)}")
        print(f"Image present    : {result.get('image_exists', False)}")
        print(f"Recommended seats: {cap.get('recommended_seats', 'unknown')}")
        print(f"Host cursor pos  : {result.get('host_cursor_pos')}")
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    try:
        tiers = _parse_tiers(args.tiers)
    except (ValueError, argparse.ArgumentTypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.base_display < 2:
        print(
            f"Error: --base-display must be >= 2 to preserve Desktop-1 isolation (got {args.base_display}).",
            file=sys.stderr,
        )
        return 2

    for method in _CANON_INPUT_METHODS:
        validate_input_purity(method)

    broker = HardwareSeatBroker()
    runtime = broker.create_docker_seat_runtime()
    result = runtime.run_benchmark(
        tiers=tiers,
        force_rebuild=bool(args.rebuild),
        base_display=int(args.base_display),
    )

    tier_results = result.get("tiers") or []
    orphans = result.get("orphan_containers") or []
    all_passed = bool(tier_results) and all(bool(t.get("ok", False)) for t in tier_results)
    any_cursor_steal = any(bool(t.get("desktop_1_cursor_steal", False)) for t in tier_results)
    exit_code = 0 if (all_passed and not any_cursor_steal and not orphans) else 1

    if args.json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"Benchmark plane  : {SeatPlane.DOCKER_GPU_SEAT.value}")
        for t in tier_results:
            print(
                f"  Tier {t.get('seat_count')}: ok={t.get('ok')} "
                f"cursor_steal={t.get('desktop_1_cursor_steal')} "
                f"elapsed_s={t.get('elapsed_s')}"
            )
        print(f"Orphan containers: {len(orphans)}")
        print(f"Result           : {'PASS' if exit_code == 0 else 'FAIL'}")

    return exit_code


def _cmd_status(args: argparse.Namespace) -> int:
    runtime = DockerSeatRuntime()
    orphans = runtime.list_orphan_containers()
    probe = runtime.probe()
    payload = {
        "seat_plane": SeatPlane.DOCKER_GPU_SEAT.value,
        "orphan_containers": orphans,
        "orphan_count": len(orphans),
        "probe": probe,
    }
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        cap = probe.get("capacity") or {}
        if not cap and isinstance(probe.get("mem_available_bytes"), int) and isinstance(probe.get("cpu_count"), int):
            cap = compute_dynamic_seat_capacity(probe["mem_available_bytes"], probe["cpu_count"])
        print(f"Seat plane       : {SeatPlane.DOCKER_GPU_SEAT.value}")
        print(f"Orphan containers: {len(orphans)}")
        print(f"Docker available : {probe.get('docker_available', False)}")
        print(f"Recommended seats: {cap.get('recommended_seats', 'unknown')}")
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    runtime = DockerSeatRuntime()
    removed = runtime.cleanup_orphans()
    payload = {
        "removed_count": removed,
        "remaining_orphans": runtime.list_orphan_containers(),
    }
    if args.json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"Removed orphan containers  : {removed}")
        print(f"Remaining orphan containers: {len(payload['remaining_orphans'])}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args_list: Sequence[str] = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0

    if not args.subcommand:
        parser.print_help()
        return 0

    dispatch = {
        "probe": _cmd_probe,
        "bench": _cmd_bench,
        "status": _cmd_status,
        "cleanup": _cmd_cleanup,
    }
    handler = dispatch.get(args.subcommand)
    if handler is None:
        parser.print_help()
        return 2
    return handler(args)


def _dispatch_ghost_hands_seats(forwarded: list[str]) -> int:
    return main(forwarded)


def cmd_ghost_hands_seats(args: argparse.Namespace) -> int:
    return _dispatch_ghost_hands_seats(list(getattr(args, "ghost_hands_seats_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "ghost-hands-seats",
        add_help=False,
        help="Docker/GPU isolated hardware-input seat runtime (probe, bench, status, cleanup).",
    )
    p.add_argument("ghost_hands_seats_args", nargs=argparse.REMAINDER)
    p.set_defaults(func=cmd_ghost_hands_seats)
    return p


COMMAND_SPEC = CommandSpec(
    name="ghost-hands-seats",
    help="Docker/GPU isolated hardware-input seat runtime (probe, bench, status, cleanup).",
    register_parser=register_parser,
    handler=cmd_ghost_hands_seats,
    passthrough=True,
    dispatch=_dispatch_ghost_hands_seats,
    group="ghost_hands",
)


if __name__ == "__main__":
    raise SystemExit(main())
