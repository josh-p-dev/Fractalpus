"""Cellular CLI command: ``fractalpus rsi-cockpit``.

Wires the live RSI cockpit modules (``delta_auditor``, ``compounding_index``,
and ``report_renderer``) into the unified CLI via ``CommandSpec`` without
modifying ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.rsi_cockpit.compounding_index import (
    compute_wave_delta,
    load_wave_deltas_jsonl,
)
from fractalpus.rsi_cockpit.delta_auditor import (
    collect_live_snapshot,
    collect_wave_history,
)
from fractalpus.rsi_cockpit.report_renderer import run_live_cockpit


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")


def _cmd_render(args: argparse.Namespace) -> int:
    result = run_live_cockpit(
        repo_root=args.repo_root,
        shifts_dir=args.shifts_dir,
        allow_network=not bool(args.no_network),
    )
    _emit(result, as_json=bool(args.json))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root or Path.cwd()).resolve()
    jsonl_path = repo_root / ".ops" / "rsi" / "wave_deltas.jsonl"
    previous: Any = None
    prior_count = 0
    if jsonl_path.exists():
        prior = load_wave_deltas_jsonl(jsonl_path)
        prior_count = len(prior)
        if prior:
            previous = prior[-1].snapshot

    current = collect_live_snapshot(
        repo_root,
        shifts_dir=args.shifts_dir,
        allow_network=not bool(args.no_network),
    )
    history = collect_wave_history(repo_root)
    receipt = compute_wave_delta(current, previous=previous, wave_history=history)
    payload = {
        "ok": True,
        "repo_root": str(repo_root),
        "wave_label": receipt.wave_label,
        "previous_wave_label": receipt.previous_wave_label,
        "compounding_score": receipt.compounding_score,
        "compounding_verdict": receipt.compounding_verdict,
        "alarm_count": len(receipt.alarms),
        "history_count": prior_count,
    }
    _emit(payload, as_json=bool(args.json))
    return 0


def cmd_rsi_cockpit(args: argparse.Namespace) -> int:
    handler = getattr(args, "rsi_cockpit_func", None)
    if handler is None:
        return _cmd_render(args)
    return int(handler(args))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "rsi-cockpit",
        help="Generate and inspect wave-over-wave RSI compounding cockpit reports.",
    )
    p.add_argument("--repo-root", default=None, help="Repository root path (default: cwd).")
    p.add_argument("--shifts-dir", default=None, help="Optional shifts directory override.")
    p.add_argument("--no-network", action="store_true", help="Disable network-backed telemetry collectors.")
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    p.set_defaults(func=cmd_rsi_cockpit, rsi_cockpit_func=_cmd_render)

    sub = p.add_subparsers(dest="rsi_cockpit_command")

    p_render = sub.add_parser("render", help="Collect live telemetry and write HTML/Markdown/JSONL cockpit reports.")
    p_render.add_argument("--repo-root", default=argparse.SUPPRESS, help="Repository root path.")
    p_render.add_argument("--shifts-dir", default=argparse.SUPPRESS, help="Optional shifts directory override.")
    p_render.add_argument("--no-network", action="store_true", default=argparse.SUPPRESS, help="Disable network calls.")
    p_render.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_render.set_defaults(func=cmd_rsi_cockpit, rsi_cockpit_func=_cmd_render)

    p_status = sub.add_parser("status", help="Compute current wave-over-wave RSI compounding delta without writing reports.")
    p_status.add_argument("--repo-root", default=argparse.SUPPRESS, help="Repository root path.")
    p_status.add_argument("--shifts-dir", default=argparse.SUPPRESS, help="Optional shifts directory override.")
    p_status.add_argument("--no-network", action="store_true", default=argparse.SUPPRESS, help="Disable network calls.")
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output.")
    p_status.set_defaults(func=cmd_rsi_cockpit, rsi_cockpit_func=_cmd_status)

    return p


COMMAND_SPEC = CommandSpec(
    name="rsi-cockpit",
    help="Generate and inspect wave-over-wave RSI compounding cockpit reports.",
    register_parser=register_parser,
    handler=cmd_rsi_cockpit,
    group="diagnostics",
)
