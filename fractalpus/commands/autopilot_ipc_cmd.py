"""Cellular CLI command: ``fractalpus autopilot-ipc``."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _emit(result: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(json.dumps(result, sort_keys=True, default=str))


def cmd_autopilot_ipc(args: argparse.Namespace) -> int:
    """Execute ``fractalpus autopilot-ipc`` subcommands."""
    from fractalpus.autopilot.blood_ipc_bridge import (
        compute_dynamic_tick_budget,
        decode_heartbeat_frame,
        encode_heartbeat_frame,
        read_heartbeat_verified,
        run_ipc_bench,
        schedule_tick,
        write_heartbeat_atomic,
    )

    subcmd = getattr(args, "ipc_subcommand", None)
    as_json = bool(getattr(args, "json", False))
    prefer_native = not bool(getattr(args, "no_native", False))

    if subcmd == "tick":
        now_ms = int(getattr(args, "now_ms", int(time.time() * 1000)))
        last_tick_ms = int(getattr(args, "last_tick_ms", 0))
        interval_ms = int(getattr(args, "interval_ms", 1000))
        pending = int(getattr(args, "pending", 0))
        batch_limit = getattr(args, "batch_limit", None)
        res = schedule_tick(
            now_ms=now_ms,
            last_tick_ms=last_tick_ms,
            interval_ms=interval_ms,
            pending=pending,
            batch_limit=int(batch_limit) if batch_limit is not None else None,
            prefer_native=prefer_native,
        )
        _emit(res, as_json)
        return 0 if bool(res.get("ok")) else 1

    if subcmd == "heartbeat":
        frame = getattr(args, "frame", None)
        file_arg = getattr(args, "file", None)
        corrupt_check = bool(getattr(args, "corrupt_check", False))
        worker_id = getattr(args, "worker_id", None)
        seq = int(getattr(args, "seq", 0))
        ts_ms = int(getattr(args, "ts_ms", int(time.time() * 1000)))
        state = str(getattr(args, "state", "alive"))
        payload = str(getattr(args, "payload", ""))

        if frame is not None:
            res = decode_heartbeat_frame(frame, prefer_native=prefer_native)
            _emit(res, as_json)
            return 0 if (bool(res.get("ok")) and bool(res.get("valid"))) else 1

        if file_arg is not None and (corrupt_check or not worker_id):
            res = read_heartbeat_verified(Path(file_arg), prefer_native=prefer_native)
            _emit(res, as_json)
            return 0 if (bool(res.get("ok")) and bool(res.get("valid"))) else 1

        if file_arg is not None and worker_id:
            res = write_heartbeat_atomic(
                Path(file_arg),
                seq=seq,
                ts_ms=ts_ms,
                worker_id=str(worker_id),
                state=state,
                payload=payload,
                prefer_native=prefer_native,
            )
            _emit(res, as_json)
            return 0 if bool(res.get("ok")) else 1

        res = encode_heartbeat_frame(
            seq=seq,
            ts_ms=ts_ms,
            worker_id=str(worker_id or "worker"),
            state=state,
            payload=payload,
            prefer_native=prefer_native,
        )
        _emit(res, as_json)
        return 0 if bool(res.get("ok")) else 1

    if subcmd == "bench":
        iterations = int(getattr(args, "iterations", 200))
        batch_limit = getattr(args, "batch_limit", None)
        res = run_ipc_bench(
            iterations=iterations,
            batch_limit=int(batch_limit) if batch_limit is not None else None,
            prefer_native=prefer_native,
        )
        _emit(res, as_json)
        return 0 if bool(res.get("ok")) else 1

    if subcmd == "budget":
        per_worker_mb = int(getattr(args, "per_worker_mb", 128))
        res = compute_dynamic_tick_budget(per_worker_mb=per_worker_mb)
        _emit(res, as_json)
        return 0

    _emit({"ok": False, "error": "missing_subcommand"}, as_json)
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``autopilot-ipc`` command and its subcommands."""
    p_root = subparsers.add_parser(
        "autopilot-ipc",
        help="Blood S0 autopilot IPC tick scheduler, heartbeat frame codec, bench, and budget.",
    )
    p_root.set_defaults(func=cmd_autopilot_ipc)
    nested = p_root.add_subparsers(dest="ipc_subcommand")

    p_tick = nested.add_parser("tick", help="Compute a deterministic tick dispatch decision.")
    p_tick.add_argument("--now-ms", type=int, default=int(time.time() * 1000))
    p_tick.add_argument("--last-tick-ms", type=int, default=0)
    p_tick.add_argument("--interval-ms", type=int, default=1000)
    p_tick.add_argument("--pending", type=int, default=0)
    p_tick.add_argument("--batch-limit", type=int, default=None)
    p_tick.add_argument("--no-native", action="store_true", default=False)
    p_tick.add_argument("--json", action="store_true", default=False)
    p_tick.set_defaults(func=cmd_autopilot_ipc)

    p_hb = nested.add_parser(
        "heartbeat",
        help="Encode, decode, atomically write, or verify a heartbeat frame.",
    )
    p_hb.add_argument("--seq", type=int, default=0)
    p_hb.add_argument("--ts-ms", type=int, default=int(time.time() * 1000))
    p_hb.add_argument("--worker-id", type=str, default=None)
    p_hb.add_argument("--state", type=str, default="alive")
    p_hb.add_argument("--payload", type=str, default="")
    p_hb.add_argument("--frame", type=str, default=None)
    p_hb.add_argument("--file", type=str, default=None)
    p_hb.add_argument("--corrupt-check", action="store_true", default=False)
    p_hb.add_argument("--no-native", action="store_true", default=False)
    p_hb.add_argument("--json", action="store_true", default=False)
    p_hb.set_defaults(func=cmd_autopilot_ipc)

    p_bench = nested.add_parser("bench", help="Benchmark IPC encode/decode/tick round-trips.")
    p_bench.add_argument("--iterations", type=int, default=200)
    p_bench.add_argument("--batch-limit", type=int, default=None)
    p_bench.add_argument("--no-native", action="store_true", default=False)
    p_bench.add_argument("--json", action="store_true", default=False)
    p_bench.set_defaults(func=cmd_autopilot_ipc)

    p_budget = nested.add_parser("budget", help="Report dynamic OS-telemetry tick budget.")
    p_budget.add_argument("--per-worker-mb", type=int, default=128)
    p_budget.add_argument("--json", action="store_true", default=False)
    p_budget.set_defaults(func=cmd_autopilot_ipc)

    return p_root


COMMAND_SPEC = CommandSpec(
    name="autopilot-ipc",
    help="Blood S0 autopilot IPC tick scheduler, heartbeat frame codec, bench, and budget.",
    register_parser=register_parser,
    handler=cmd_autopilot_ipc,
    group="ops",
)
