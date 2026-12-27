"""Text summary formatter, argument parser, and CLI entrypoint."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any
import argparse
import json

from ._common import (
    _facade,
    VALID_ARENA_MODES,
    _atomic_write_json,
    _resolve_default_shifts_dir,
)
from .sleep_orchestrator import run_sleep_consolidation

def _format_text_summary(receipt: Mapping[str, Any]) -> str:
    grav = receipt["graveyard"]
    ss = receipt["smartscripts"]
    ovl = receipt["overlays"]
    comp = receipt["compaction"]["shift_compaction"]
    wp = receipt["compaction"]["watch_pruning"]
    nwp = receipt["next_wave_plan"]
    return "\n".join(
        [
            (
                f"sleep_consolidation ({receipt['mode']}, arena={receipt['arena_mode']}) "
                f"gates_ok={receipt['all_gates_ok']} wall_ms={receipt['wall_clock_ms']}"
            ),
            (
                f"  graveyard: seen={grav['candidates_seen']} promoted={grav['scars_promoted']} "
                f"rejected={grav['scars_rejected_unverified']} active={grav['active_scars_count']}"
            ),
            (
                f"  smartscripts: lines={ss['lines_scanned']} compiled={ss['candidates_compiled']} "
                f"verified={ss['candidates_shadow_verified']} written={len(ss['skills_written'])}"
            ),
            (
                f"  overlays: slices={len(ovl['slices_mined'])} proposals={ovl['proposals_generated']} "
                f"promoted={ovl['promoted_count']} rejected={ovl['rejected_count']}"
            ),
            (
                f"  compaction: shifts_eligible={comp['eligible_retired_count']} "
                f"active_preserved={comp['active_preserved_count']} watches_pruned={wp['pruned_count']}"
            ),
            (
                f"  next_wave_plan: lanes={len(nwp['proposed_lanes'])} "
                f"disjoint_verified={nwp['disjoint_verified']} sha256={nwp['plan_sha256'][:12]}"
            ),
            f"  receipt_sha256: {receipt['receipt_sha256']}",
        ]
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Fractalpus Wave 6 Sleep Consolidation & Living Brain Engine."
    )
    parser.add_argument(
        "--ops-dir",
        default=".ops",
        help="Path to .ops directory (default: .ops).",
    )
    parser.add_argument(
        "--shifts-dir",
        default=None,
        help="Path to shifts directory (defaults to paths.shifts_dir in fractalpus.json or <ops-dir>/shifts).",
    )
    parser.add_argument(
        "--archive-dir",
        default=None,
        help="Path to archive directory (defaults to <shifts-dir>/archive).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview all consolidation loops without mutating ops/shifts (default).",
    )
    mode_group.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="Apply consolidation mutations atomically.",
    )
    parser.set_defaults(dry_run=True)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout.",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional output path to write the unified receipt JSON atomically.",
    )
    parser.add_argument(
        "--next-wave-out",
        default=None,
        help="Optional output path to write next_wave_plan.json atomically.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path (default: .).",
    )
    parser.add_argument(
        "--arena-mode",
        choices=_facade("VALID_ARENA_MODES", VALID_ARENA_MODES),
        default="fast",
        help="Overlay holdout arena evaluation mode: fast, full, or skip (default: fast).",
    )
    parser.add_argument(
        "--fetch-gh-bugs",
        action="store_true",
        help="Attempt to fetch closed GitHub type:bug issues for scar harvesting.",
    )
    parser.add_argument(
        "--watch-ttl-hours",
        type=float,
        default=12.0,
        help="TTL in hours for pruning bus watches without an explicit PID (default: 12.0).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for unified Wave 6 sleep consolidation."""
    args = _facade("_build_parser", _build_parser)().parse_args(argv)
    ops_dir = Path(args.ops_dir)
    shifts_dir = (
        Path(args.shifts_dir) if args.shifts_dir else _facade("_resolve_default_shifts_dir", _resolve_default_shifts_dir)(ops_dir)
    )
    archive_dir = Path(args.archive_dir) if args.archive_dir else None
    repo_root = Path(args.repo_root)

    receipt = _facade("run_sleep_consolidation", run_sleep_consolidation)(
        ops_dir,
        shifts_dir,
        archive_dir=archive_dir,
        repo_root=repo_root,
        dry_run=bool(args.dry_run),
        arena_mode=str(args.arena_mode),
        fetch_gh_bugs=bool(args.fetch_gh_bugs),
        watch_ttl_hours=float(args.watch_ttl_hours),
    )

    if args.out:
        _facade("_atomic_write_json", _atomic_write_json)(Path(args.out), receipt)
    if args.next_wave_out:
        _facade("_atomic_write_json", _atomic_write_json)(Path(args.next_wave_out), receipt["next_wave_plan"])

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(_facade("_format_text_summary", _format_text_summary)(receipt))

    return 0 if receipt["all_gates_ok"] else 1
