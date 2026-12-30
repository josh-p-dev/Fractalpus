"""Drop-in CLI command cell for ``fractalpus wal-miner`` (Blood S0 WAL motif miner)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import register_command
from fractalpus.smartscripts.blood_motif_bridge import (
    DEFAULT_MAX_NGRAM,
    DEFAULT_MIN_NGRAM,
    DEFAULT_MIN_SUPPORT,
    DEFAULT_WAL_RELPATH,
    benchmark_wal_miner,
    extract_graduation_candidates,
    mine_wal_motifs,
    miner_status,
)

_HELP = "Mine recurring SmartScript tool/action motifs from trajectory WAL JSONL (Blood S0 + Python fallback)"


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--wal",
        type=Path,
        default=DEFAULT_WAL_RELPATH,
        help="Path to JSONL trajectory WAL file",
    )
    parser.add_argument(
        "--checkpoint",
        type=Path,
        default=None,
        help="Override persistent byte-offset checkpoint JSON path",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )


def _add_mining_args(parser: argparse.ArgumentParser) -> None:
    _add_common_args(parser)
    parser.add_argument("--offset", type=int, default=None, help="Explicit starting byte offset")
    parser.add_argument(
        "--min-ngram",
        type=int,
        default=DEFAULT_MIN_NGRAM,
        help=f"Minimum n-gram length (default: {DEFAULT_MIN_NGRAM})",
    )
    parser.add_argument(
        "--max-ngram",
        type=int,
        default=DEFAULT_MAX_NGRAM,
        help=f"Maximum n-gram length (default: {DEFAULT_MAX_NGRAM})",
    )
    parser.add_argument(
        "--min-support",
        type=int,
        default=DEFAULT_MIN_SUPPORT,
        help=f"Minimum motif support count (default: {DEFAULT_MIN_SUPPORT})",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=0,
        help="Limit emitted motifs to top K (0 = unlimited)",
    )
    parser.add_argument(
        "--reset-offset",
        action="store_true",
        help="Ignore saved checkpoint and rescan from byte 0",
    )
    parser.add_argument(
        "--no-persist",
        action="store_true",
        help="Do not write updated offset to checkpoint file",
    )
    parser.add_argument(
        "--force-python",
        action="store_true",
        help="Bypass native Blood binary and use pure-Python fallback",
    )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "wal-miner",
        aliases=("wal_miner",),
        help=_HELP,
        description=_HELP,
    )
    sub = parser.add_subparsers(dest="wal_miner_subcommand")

    p_mine = sub.add_parser("mine", help="Incrementally mine motifs from the WAL")
    _add_mining_args(p_mine)

    p_cand = sub.add_parser("candidates", help="Extract SmartScript graduation candidates from the WAL")
    _add_mining_args(p_cand)

    p_status = sub.add_parser("status", help="Show WAL, checkpoint, and native Blood binary status")
    _add_common_args(p_status)

    p_bench = sub.add_parser("benchmark", help="Benchmark full-scan latency without updating checkpoint")
    _add_mining_args(p_bench)
    p_bench.add_argument(
        "--iterations",
        type=int,
        default=5,
        help="Number of benchmark iterations (default: 5)",
    )

    parser.set_defaults(func=cmd_wal_miner)
    return parser


def _print_human(action: str, payload: dict[str, Any]) -> None:
    if action == "status":
        print(
            f"WAL Miner Status  backend={payload['backend']} "
            f"native_available={payload['native_binary_available']}"
        )
        print(
            f"  wal={payload['wal_path']} exists={payload['wal_exists']} "
            f"size={payload['wal_size_bytes']}B pending={payload['pending_bytes']}B"
        )
        print(
            f"  checkpoint={payload['checkpoint_path']} "
            f"offset={payload['checkpoint_offset']}B"
        )
        return
    if action == "benchmark":
        print(
            f"WAL Miner Benchmark  backend={payload['backend']} "
            f"iterations={payload['iterations']} sub_10ms={payload['sub_10ms']}"
        )
        print(
            f"  lines={payload['lines_scanned']} bytes={payload['bytes_scanned']} "
            f"motifs={payload['motif_count']} "
            f"min={payload['min_ms']:.3f}ms median={payload['median_ms']:.3f}ms max={payload['max_ms']:.3f}ms"
        )
        return
    if action == "candidates":
        print(
            f"WAL Graduation Candidates  backend={payload['backend']} "
            f"candidates={payload['candidate_count']} "
            f"bytes={payload['bytes_scanned']} elapsed={payload['elapsed_ms']:.3f}ms"
        )
        for cand in payload["graduation_candidates"]:
            print(f"  [{cand['support']}x] {cand['motif_key']} -> {cand['candidate_id']}")
        return
    print(
        f"WAL Motif Mine  backend={payload['backend']} "
        f"lines={payload['lines_scanned']} bytes={payload['bytes_scanned']} "
        f"offset={payload['start_offset']}->{payload['next_offset']} "
        f"motifs={payload['motif_count']} elapsed={payload['elapsed_ms']:.3f}ms"
    )
    for motif in payload["motifs"]:
        print(f"  [{motif['count']}x] {motif['key']} (score={motif['score']})")


@register_command(
    name="wal-miner",
    help=_HELP,
    aliases=("wal_miner",),
    register_parser=register_parser,
    group="smartscripts",
)
def cmd_wal_miner(args: argparse.Namespace) -> int:
    action = getattr(args, "wal_miner_subcommand", None) or "status"
    wal_path = getattr(args, "wal", DEFAULT_WAL_RELPATH)
    checkpoint_path = getattr(args, "checkpoint", None)
    as_json = bool(getattr(args, "json", False))

    if action == "status":
        payload = miner_status(wal_path=wal_path, checkpoint_path=checkpoint_path)
    elif action == "benchmark":
        payload = benchmark_wal_miner(
            wal_path=wal_path,
            iterations=getattr(args, "iterations", 5),
            min_ngram=getattr(args, "min_ngram", DEFAULT_MIN_NGRAM),
            max_ngram=getattr(args, "max_ngram", DEFAULT_MAX_NGRAM),
            min_support=getattr(args, "min_support", DEFAULT_MIN_SUPPORT),
            top=getattr(args, "top", 0),
            force_python=bool(getattr(args, "force_python", False)),
        )
    elif action == "candidates":
        payload = extract_graduation_candidates(
            wal_path=wal_path,
            offset=getattr(args, "offset", None),
            checkpoint_path=checkpoint_path,
            min_ngram=getattr(args, "min_ngram", DEFAULT_MIN_NGRAM),
            max_ngram=getattr(args, "max_ngram", DEFAULT_MAX_NGRAM),
            min_support=getattr(args, "min_support", DEFAULT_MIN_SUPPORT),
            top=getattr(args, "top", 0),
            force_python=bool(getattr(args, "force_python", False)),
            persist_checkpoint=not bool(getattr(args, "no_persist", False)),
            reset_offset=bool(getattr(args, "reset_offset", False)),
        )
    else:
        payload = mine_wal_motifs(
            wal_path=wal_path,
            offset=getattr(args, "offset", None),
            checkpoint_path=checkpoint_path,
            min_ngram=getattr(args, "min_ngram", DEFAULT_MIN_NGRAM),
            max_ngram=getattr(args, "max_ngram", DEFAULT_MAX_NGRAM),
            min_support=getattr(args, "min_support", DEFAULT_MIN_SUPPORT),
            top=getattr(args, "top", 0),
            force_python=bool(getattr(args, "force_python", False)),
            persist_checkpoint=not bool(getattr(args, "no_persist", False)),
            reset_offset=bool(getattr(args, "reset_offset", False)),
        )

    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        _print_human(action, payload)
    return 0
