"""Drop-in CLI command cell: ``fractalpus autopilot-wire``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "autopilot-wire",
        help=(
            "Run, inspect, and verify live Autopilot tick organ wiring "
            "(HUD receipts, SmartScript auto-heal, S2 :floor arbitrage)."
        ),
    )
    action_parsers = parser.add_subparsers(dest="action", required=True)

    tick_p = action_parsers.add_parser(
        "tick",
        help="Run a single Autopilot tick organ wiring pass.",
    )
    tick_p.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root path (defaults to current working directory).",
    )
    tick_p.add_argument(
        "--worktree",
        type=Path,
        default=None,
        help="Optional worktree path for tick wiring.",
    )
    tick_p.add_argument(
        "--store-dir",
        type=Path,
        default=None,
        help="Optional store directory path for tick receipts and caches.",
    )
    tick_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate tick wiring without persisting side effects.",
    )
    tick_p.add_argument(
        "--gpu-preference",
        type=str,
        default=None,
        help="Optional GPU preference override for HUD headroom telemetry.",
    )
    tick_p.add_argument(
        "--workload",
        type=str,
        default=None,
        help="Optional S2 :floor workload identifier to dispatch with --prompt.",
    )
    tick_p.add_argument(
        "--prompt",
        type=str,
        default=None,
        help="Optional prompt text to dispatch with --workload.",
    )
    tick_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    status_p = action_parsers.add_parser(
        "status",
        help="Inspect the latest tick receipt, live CPU/RAM headroom, and S2 :floor scorecard.",
    )
    status_p.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root path (defaults to current working directory).",
    )
    status_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    verify_p = action_parsers.add_parser(
        "verify",
        help="Verify live Autopilot tick organ wiring end-to-end.",
    )
    verify_p.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root path (defaults to current working directory).",
    )
    verify_p.add_argument(
        "--worktree",
        type=Path,
        default=None,
        help="Optional worktree path for verification.",
    )
    verify_p.add_argument(
        "--store-dir",
        type=Path,
        default=None,
        help="Optional store directory path for verification.",
    )
    verify_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Run verification in dry-run mode.",
    )
    verify_p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )

    parser.set_defaults(func=cmd_autopilot_wire)
    return parser


def _emit(payload: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, default=str))
    else:
        action = payload.get("action", "autopilot-wire")
        ok = payload.get("ok")
        status = "OK" if ok else "FAIL" if ok is False else "INFO"
        print(f"autopilot-wire action={action} status={status}")
        if "last_tick_receipt" in payload:
            last = payload.get("last_tick_receipt")
            print(f"  last_tick_receipt={'present' if last else 'none'}")
        if "cpu_headroom" in payload:
            cpu = payload["cpu_headroom"] or {}
            print(f"  cpu_cores={cpu.get('logical_cores')} load_1m={cpu.get('load_avg_1m')}")
        if "ram_headroom" in payload:
            ram = payload["ram_headroom"] or {}
            print(
                f"  ram_available_mb={ram.get('available_mb')} "
                f"ram_total_mb={ram.get('total_mb')}"
            )
    return 0 if payload.get("ok") else 1


def cmd_autopilot_wire(args: argparse.Namespace) -> int:
    from fractalpus.autopilot.tick_organ_wiring import (
        TickWorkload,
        read_last_tick_receipt,
        run_autopilot_tick_wiring,
        verify_tick_wiring,
    )
    from fractalpus.routing.s2_floor_arbitrage import S2FloorArbitrageActivator
    from fractalpus.vitals.live_hud_receipt_generator import (
        probe_cpu_headroom,
        probe_ram_headroom,
    )

    action = args.action
    repo_root = args.repo_root or Path.cwd()
    as_json = bool(args.json)

    if action == "tick":
        workloads = None
        if args.workload and args.prompt:
            workloads = [TickWorkload(workload=args.workload, prompt=args.prompt)]
        receipt = run_autopilot_tick_wiring(
            repo_root=repo_root,
            worktree=args.worktree,
            smartscript_store_dir=args.store_dir,
            dry_run=bool(args.dry_run),
            gpu_preference=args.gpu_preference,
            workloads=workloads,
        )
        return _emit(receipt, as_json=as_json)

    if action == "status":
        last_receipt = read_last_tick_receipt(repo_root)
        cpu_headroom = probe_cpu_headroom()
        ram_headroom = probe_ram_headroom()
        s2_scorecard = S2FloorArbitrageActivator(repo_root=repo_root).scorecard()
        payload: dict[str, Any] = {
            "ok": True,
            "action": "status",
            "repo_root": str(repo_root) if repo_root is not None else None,
            "last_tick_receipt": last_receipt,
            "cpu_headroom": cpu_headroom,
            "ram_headroom": ram_headroom,
            "s2_scorecard": s2_scorecard,
        }
        _emit(payload, as_json=as_json)
        return 0

    if action == "verify":
        result = verify_tick_wiring(
            repo_root=repo_root,
            worktree=args.worktree,
            smartscript_store_dir=args.store_dir,
            dry_run=bool(args.dry_run),
        )
        return _emit(result, as_json=as_json)

    return _emit(
        {"ok": False, "status": "UNKNOWN_ACTION", "action": action},
        as_json=as_json,
    )


COMMAND_SPEC = CommandSpec(
    name="autopilot-wire",
    help=(
        "Run, inspect, and verify live Autopilot tick organ wiring "
        "(HUD receipts, SmartScript auto-heal, S2 :floor arbitrage)."
    ),
    register_parser=register_parser,
    handler=cmd_autopilot_wire,
    group="autopilot",
)
