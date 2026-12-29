"""Cellular CLI command: ``fractalpus hands-swarm`` (status, run, mosaic)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.aimd_governor import AimdConcurrencyGovernor
from fractalpus.ghost_hands.swarm_mosaic import (
    GhostHandsSwarmOrchestrator,
    SurfaceKind,
    WatchableMosaicServer,
)

_UNIFIED_HELP = """\
usage: fractalpus hands-swarm <subcommand> [options]

Ghost Hands AIMD concurrency governor and watchable loopback mosaic swarm CLI.

subcommands:
  status   Evaluate host telemetry and print the AIMD concurrency decision receipt.
  run      Run a Ghost Hands swarm across N surfaces with a deterministic preview worker.
  mosaic   Start the loopback-only Watchable Mosaic HTTP server for N surfaces.

Run `fractalpus hands-swarm <subcommand> --help` for subcommand options.
"""

_KIND_CHOICES = ("hdesk", "browser_tab_group", "mixed")


def _resolve_surface_kind(kind_arg: str, index: int) -> SurfaceKind:
    if kind_arg == "hdesk":
        return SurfaceKind.HDESK
    if kind_arg == "browser_tab_group":
        return SurfaceKind.BROWSER_TAB_GROUP
    # "mixed" alternates between hdesk and browser_tab_group
    return SurfaceKind.HDESK if index % 2 == 0 else SurfaceKind.BROWSER_TAB_GROUP


def _register_surfaces(
    orchestrator: GhostHandsSwarmOrchestrator,
    count: int,
    kind_arg: str,
) -> list[Any]:
    surfaces: list[Any] = []
    for idx in range(count):
        kind = _resolve_surface_kind(kind_arg, idx)
        surface_id = f"surface-{idx + 1}"
        title = f"{kind.value} #{idx + 1}"
        surface = orchestrator.register_surface(
            surface_id=surface_id,
            kind=kind,
            title=title,
            preview_text=f"Queued {title}",
        )
        surfaces.append(surface)
    return surfaces


def _build_subparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus hands-swarm",
        description="Ghost Hands AIMD concurrency governor and watchable loopback mosaic swarm CLI.",
    )
    sub = parser.add_subparsers(dest="subcommand")

    p_status = sub.add_parser(
        "status",
        help="Evaluate host telemetry and print the AIMD concurrency decision receipt.",
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_run = sub.add_parser(
        "run",
        help="Run a Ghost Hands swarm across N surfaces.",
    )
    p_run.add_argument(
        "--surfaces",
        type=int,
        default=2,
        help="Number of surfaces to run (must be >= 1; no upper bound).",
    )
    p_run.add_argument(
        "--kind",
        choices=_KIND_CHOICES,
        default="mixed",
        help="Surface kind: hdesk, browser_tab_group, or mixed.",
    )
    p_run.add_argument("--json", action="store_true", help="Emit JSON output.")

    p_mosaic = sub.add_parser(
        "mosaic",
        help="Start the loopback-only Watchable Mosaic HTTP server.",
    )
    p_mosaic.add_argument(
        "--surfaces",
        type=int,
        default=2,
        help="Number of surfaces to register (must be >= 1; no upper bound).",
    )
    p_mosaic.add_argument(
        "--kind",
        choices=_KIND_CHOICES,
        default="mixed",
        help="Surface kind: hdesk, browser_tab_group, or mixed.",
    )
    p_mosaic.add_argument(
        "--serve-seconds",
        type=float,
        default=0.0,
        help="Seconds to serve before shutting down (0.0 waits until Ctrl+C unless --once).",
    )
    p_mosaic.add_argument(
        "--once",
        action="store_true",
        help="Verify startup, print loopback URL and surface count, then stop immediately.",
    )
    p_mosaic.add_argument("--json", action="store_true", help="Emit JSON output.")

    return parser


def _handle_status(args: argparse.Namespace) -> int:
    governor = AimdConcurrencyGovernor()
    decision = governor.evaluate()
    if args.json:
        print(json.dumps(decision.to_dict(), indent=2))
    else:
        tel = decision.telemetry
        print(f"action={decision.action} concurrency={decision.previous_concurrency}->{decision.new_concurrency}")
        print(f"reason={decision.reason}")
        if decision.pressure_sources:
            print(f"pressure_sources={','.join(decision.pressure_sources)}")
        if decision.retry_after_seconds is not None:
            print(f"retry_after_seconds={decision.retry_after_seconds:.2f}")
        print(
            f"telemetry: free_ram_mb={tel.free_ram_mb:.1f} total_ram_mb={tel.total_ram_mb:.1f} "
            f"cpu_percent={tel.cpu_percent:.1f} source={tel.source}"
        )
    return 0


def _handle_run(args: argparse.Namespace) -> int:
    if args.surfaces < 1:
        print("error: --surfaces must be >= 1", file=sys.stderr)
        return 2

    governor = AimdConcurrencyGovernor()
    orchestrator = GhostHandsSwarmOrchestrator(governor=governor)
    surfaces = _register_surfaces(orchestrator, args.surfaces, args.kind)

    def _deterministic_worker(surface: Any) -> str:
        msg = f"Completed {surface.surface_id} ({surface.kind.value})"
        orchestrator.update_surface_preview(
            surface.surface_id,
            preview_text=msg,
            log_line=msg,
        )
        return msg

    orchestrator.run_swarm(surfaces, worker_fn=_deterministic_worker)
    snap = orchestrator.snapshot()

    if args.json:
        print(json.dumps(snap, indent=2))
    else:
        print(f"surface_count={snap['surface_count']} status_counts={snap['status_counts']}")
        gov = snap.get("governor", {})
        print(f"governor_concurrency={gov.get('current_concurrency')}")
    return 0


def _handle_mosaic(args: argparse.Namespace) -> int:
    if args.surfaces < 1:
        print("error: --surfaces must be >= 1", file=sys.stderr)
        return 2
    if args.serve_seconds < 0:
        print("error: --serve-seconds must be >= 0", file=sys.stderr)
        return 2

    governor = AimdConcurrencyGovernor()
    orchestrator = GhostHandsSwarmOrchestrator(governor=governor)
    _register_surfaces(orchestrator, args.surfaces, args.kind)

    server = WatchableMosaicServer(orchestrator, host="127.0.0.1", port=0)
    server.start()
    try:
        payload = {
            "url": server.url,
            "host": server.host,
            "port": server.port,
            "surface_count": args.surfaces,
            "kind": args.kind,
            "once": bool(args.once),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"url={server.url}")
            print(f"surface_count={args.surfaces}")

        if args.once:
            return 0

        if args.serve_seconds > 0:
            time.sleep(args.serve_seconds)
        else:
            try:
                while True:
                    time.sleep(0.5)
            except KeyboardInterrupt:
                pass
        return 0
    finally:
        server.stop()


def _dispatch_hands_swarm(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help"):
        print(_UNIFIED_HELP, end="")
        return 0

    parser = _build_subparser()
    try:
        args = parser.parse_args(forwarded)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return int(code) if isinstance(code, int) else 2

    if args.subcommand == "status":
        return _handle_status(args)
    if args.subcommand == "run":
        return _handle_run(args)
    if args.subcommand == "mosaic":
        return _handle_mosaic(args)

    print(_UNIFIED_HELP, end="", file=sys.stderr)
    return 2


def cmd_hands_swarm(args: argparse.Namespace) -> int:
    return _dispatch_hands_swarm(list(getattr(args, "hands_swarm_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_hands = subparsers.add_parser(
        "hands-swarm",
        add_help=False,
        help="Ghost Hands AIMD concurrency governor and watchable loopback mosaic swarm CLI.",
    )
    p_hands.add_argument("hands_swarm_args", nargs=argparse.REMAINDER)
    p_hands.set_defaults(func=cmd_hands_swarm)
    return p_hands


COMMAND_SPEC = CommandSpec(
    name="hands-swarm",
    help="Ghost Hands AIMD concurrency governor and watchable loopback mosaic swarm CLI.",
    register_parser=register_parser,
    handler=cmd_hands_swarm,
    passthrough=True,
    dispatch=_dispatch_hands_swarm,
    group="ghost_hands",
)
