"""Cellular CLI command: ``fractalpus world-ring-shm``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.blood_ring_shm_bridge import (
    CANON_LAW_1_ERROR,
    SharedMemoryTileRing,
    benchmark_ring_throughput,
    compute_shm_layout,
    discover_native_binary,
    hash_dirty_tile,
    verify_epoch_order,
)


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(json.dumps(payload, sort_keys=True, default=str))


def cmd_world_ring_shm(args: argparse.Namespace) -> int:
    """Dispatch ``world-ring-shm`` subcommands."""
    action = getattr(args, "ring_action", None)
    as_json = bool(getattr(args, "json", False))

    if action == "hash-tile":
        res = hash_dirty_tile(
            seat_id=str(args.seat_id),
            tile_x=int(args.tile_x),
            tile_y=int(args.tile_y),
            tile_w=int(args.tile_w),
            tile_h=int(args.tile_h),
            delta_digest=str(args.delta_digest),
            prefer_native=not bool(getattr(args, "python_only", False)),
        )
        _emit(res, as_json)
        return 0 if res.get("ok") else 1

    if action == "layout":
        avail_arg = getattr(args, "available_ram_bytes", None)
        cap_arg = getattr(args, "capacity", None)
        res = compute_shm_layout(
            available_ram_bytes=int(avail_arg) if avail_arg is not None else None,
            ram_budget_fraction_bps=int(getattr(args, "ram_budget_fraction_bps", 50)),
            capacity=int(cap_arg) if cap_arg is not None else None,
        )
        binary = discover_native_binary()
        res["native_binary"] = str(binary) if binary is not None else None
        _emit(res, as_json)
        return 0 if res.get("ok") else 1

    if action == "verify-epoch":
        raw_epochs = str(getattr(args, "epochs", "")).strip()
        epochs = [int(tok.strip()) for tok in raw_epochs.split(",") if tok.strip()]
        cap_arg = getattr(args, "capacity", None)
        res = verify_epoch_order(
            epochs,
            capacity=int(cap_arg) if cap_arg is not None else None,
            prefer_native=not bool(getattr(args, "python_only", False)),
        )
        _emit(res, as_json)
        return 0 if res.get("ok") else 1

    if action == "bench":
        cap_arg = getattr(args, "capacity", None)
        res = benchmark_ring_throughput(
            seat_count=int(getattr(args, "seats", 200)),
            capacity=int(cap_arg) if cap_arg is not None else None,
            prefer_native=not bool(getattr(args, "python_only", False)),
        )
        _emit(res, as_json)
        return 0 if res.get("ok") else 1

    if action == "push":
        shm_path = Path(str(args.shm_file))
        cap_arg = getattr(args, "capacity", None)
        create = not shm_path.is_file() or shm_path.stat().st_size == 0
        perception_only = not bool(getattr(args, "mutation", False))
        event_kind = getattr(args, "event_kind", None)
        try:
            with SharedMemoryTileRing(
                path=shm_path,
                capacity=int(cap_arg) if cap_arg is not None else None,
                create=create,
            ) as ring:
                res = ring.push(
                    seat_id=str(args.seat_id),
                    tile_x=int(args.tile_x),
                    tile_y=int(args.tile_y),
                    tile_w=int(args.tile_w),
                    tile_h=int(args.tile_h),
                    delta_digest=str(getattr(args, "delta_digest", "")),
                    payload_bytes=int(getattr(args, "payload_bytes", 0)),
                    epoch=int(args.epoch) if getattr(args, "epoch", None) is not None else None,
                    perception_only=perception_only,
                    event_kind=event_kind,
                )
        except ValueError as exc:
            err = str(exc)
            res = {
                "ok": False,
                "error": CANON_LAW_1_ERROR if CANON_LAW_1_ERROR in err else err,
            }
            _emit(res, as_json)
            return 1
        _emit(res, as_json)
        return 0

    if action == "read":
        shm_path = Path(str(args.shm_file))
        if not shm_path.is_file():
            _emit({"ok": False, "error": f"shm_file_not_found:{shm_path}"}, as_json)
            return 1
        with SharedMemoryTileRing(path=shm_path, create=False) as ring:
            hdr = ring.header()
            slot_arg = getattr(args, "slot_index", None)
            if slot_arg is not None:
                res = {"ok": True, "header": hdr, "slot": ring.read(int(slot_arg))}
            else:
                res = {"ok": True, "header": hdr, "slots": ring.read_all()}
        _emit(res, as_json)
        return 0

    _emit({"ok": False, "error": "missing_subcommand"}, as_json)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``world-ring-shm`` cellular CLI command and subcommands."""
    p_ring = subparsers.add_parser(
        "world-ring-shm",
        help="Blood World-State Lock-Free Shared-Memory Ring Buffer (Canon Law 1 read-only perception).",
    )
    p_ring.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    ring_sub = p_ring.add_subparsers(dest="ring_action")

    # push
    p_push = ring_sub.add_parser("push", help="Push a read-only perception delta to a SHM ring file.")
    p_push.add_argument("--shm-file", required=True, help="Path to backing SHM file.")
    p_push.add_argument("--seat-id", required=True, help="Seat identifier.")
    p_push.add_argument("--tile-x", type=int, default=0)
    p_push.add_argument("--tile-y", type=int, default=0)
    p_push.add_argument("--tile-w", type=int, default=64)
    p_push.add_argument("--tile-h", type=int, default=64)
    p_push.add_argument("--delta-digest", default="")
    p_push.add_argument("--payload-bytes", type=int, default=0)
    p_push.add_argument("--epoch", type=int, default=None)
    p_push.add_argument("--capacity", type=int, default=None)
    p_push.add_argument("--event-kind", default=None)
    p_push.add_argument("--mutation", action="store_true", default=False)
    p_push.add_argument("--json", action="store_true", default=False)
    p_push.set_defaults(func=cmd_world_ring_shm)

    # read
    p_read = ring_sub.add_parser("read", help="Read header and slots from a SHM ring file.")
    p_read.add_argument("--shm-file", required=True, help="Path to backing SHM file.")
    p_read.add_argument("--slot-index", type=int, default=None)
    p_read.add_argument("--json", action="store_true", default=False)
    p_read.set_defaults(func=cmd_world_ring_shm)

    # verify-epoch
    p_verify = ring_sub.add_parser("verify-epoch", help="Verify monotonic epoch ordering.")
    p_verify.add_argument("--epochs", required=True, help="Comma-separated epoch integers.")
    p_verify.add_argument("--capacity", type=int, default=None)
    p_verify.add_argument("--python-only", action="store_true", default=False)
    p_verify.add_argument("--json", action="store_true", default=False)
    p_verify.set_defaults(func=cmd_world_ring_shm)

    # hash-tile
    p_hash = ring_sub.add_parser("hash-tile", help="Compute canonical 64-bit FNV-1a dirty-tile hash.")
    p_hash.add_argument("--seat-id", required=True)
    p_hash.add_argument("--tile-x", type=int, required=True)
    p_hash.add_argument("--tile-y", type=int, required=True)
    p_hash.add_argument("--tile-w", type=int, required=True)
    p_hash.add_argument("--tile-h", type=int, required=True)
    p_hash.add_argument("--delta-digest", default="")
    p_hash.add_argument("--python-only", action="store_true", default=False)
    p_hash.add_argument("--json", action="store_true", default=False)
    p_hash.set_defaults(func=cmd_world_ring_shm)

    # layout
    p_layout = ring_sub.add_parser("layout", help="Compute dynamic OS-RAM-derived SHM ring layout.")
    p_layout.add_argument("--available-ram-bytes", type=int, default=None)
    p_layout.add_argument("--ram-budget-fraction-bps", type=int, default=50)
    p_layout.add_argument("--capacity", type=int, default=None)
    p_layout.add_argument("--json", action="store_true", default=False)
    p_layout.set_defaults(func=cmd_world_ring_shm)

    # bench
    p_bench = ring_sub.add_parser("bench", help="Benchmark ring throughput for N seats.")
    p_bench.add_argument("--seats", type=int, default=200)
    p_bench.add_argument("--capacity", type=int, default=None)
    p_bench.add_argument("--python-only", action="store_true", default=False)
    p_bench.add_argument("--json", action="store_true", default=False)
    p_bench.set_defaults(func=cmd_world_ring_shm)

    p_ring.set_defaults(func=cmd_world_ring_shm)
    return p_ring


COMMAND_SPEC = CommandSpec(
    name="world-ring-shm",
    help="Blood World-State Lock-Free Shared-Memory Ring Buffer (Canon Law 1 read-only perception).",
    register_parser=register_parser,
    handler=cmd_world_ring_shm,
    group="ghost_hands",
)
