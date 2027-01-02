"""Safe, fail-closed git worktree inspection, garbage collection, and removal.

Thin Strangler-Fig facade re-exporting cohesive cells from:
- ``fractalpus.bus_cells.worktree_ops_create``
- ``fractalpus.bus_cells.worktree_ops_prune``
"""

from __future__ import annotations

import argparse
import json
import sys

from fractalpus.bus_cells.worktree_ops_create import (
    CANONICAL_WORKTREE_ROOT,
    DEFAULT_COOLDOWN_MINUTES,
    DEFAULT_STALE_HOURS,
    EXIT_BAD_ARGS,
    EXIT_ERROR,
    EXIT_OK,
    LEGACY_WORKTREE_ROOTS,
    SCHEMA_VERSION,
    classify_lockfile_s0,  # noqa: F401
    classify_worktree_root_kind,
    classify_worktree_s0,  # noqa: F401
    find_worktree_diff_s0_binary,  # noqa: F401
    guard_worktree_smartscripts_junction,
    is_managed_worktree_path,
    is_smartscripts_junction,
    parse_porcelain_s0,  # noqa: F401
    resolve_canonical_worktree_root,
    resolve_worktree_path,
    select_diff_gates_s0,  # noqa: F401
    windows_silent_subprocess_kwargs,  # noqa: F401
)
from fractalpus.bus_cells.worktree_ops_prune import (
    _build_summary_payload,
    _filter_stale_only,
    _format_stale_only,
    _format_summary,
    assess_worktree_disk_pressure,
    format_summary,
    gc_worktrees,
    reap_merged_or_closed_worktrees,
    remove_worktree_safe,
    worktree_gc,
)

__all__ = [
    "CANONICAL_WORKTREE_ROOT",
    "LEGACY_WORKTREE_ROOTS",
    "SCHEMA_VERSION",
    "assess_worktree_disk_pressure",
    "classify_worktree_root_kind",
    "format_summary",
    "gc_worktrees",
    "guard_worktree_smartscripts_junction",
    "is_managed_worktree_path",
    "is_smartscripts_junction",
    "main",
    "reap_merged_or_closed_worktrees",
    "remove_worktree_safe",
    "resolve_canonical_worktree_root",
    "resolve_worktree_path",
    "worktree_gc",
]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worktree_ops",
        description="Safe, fail-closed git worktree garbage collector.",
    )
    parser.add_argument("--repo", "--repo-root", dest="repo", default=".")
    parser.add_argument("--worktree-root", dest="worktree_root", default=None)
    parser.add_argument(
        "--base-ref", "--base-branch", dest="base_ref", default="origin/main"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode.add_argument("--apply", dest="apply", action="store_true", default=False)
    parser.add_argument("--prune", action="store_true", default=False)
    parser.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS)
    parser.add_argument("--max-remove", type=int, default=None)
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES)
    parser.add_argument("--no-cooldown", action="store_true", default=False)
    parser.add_argument("--protect", action="append", default=None)
    parser.add_argument("--manifest", action="append", default=None)
    parser.add_argument("--shifts-dir", action="append", default=None)
    parser.add_argument("--stale-only", action="store_true", default=False)
    parser.add_argument("--summary", action="store_true", default=False)
    parser.add_argument("--json", action="store_true", default=False)
    parser.add_argument("--skip-pid-probe", action="store_true", default=False)
    parser.add_argument("--fail-on-lock", action="store_true", default=False)
    parser.add_argument("--disk-pressure", action="store_true", default=False)
    parser.add_argument("--ops-root", default=None)
    parser.add_argument("--disk-warn-gb", type=float, default=None)
    parser.add_argument("--disk-block-gb", type=float, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.disk_pressure:
        pressure = assess_worktree_disk_pressure(
            repo=args.repo,
            worktree_root=args.worktree_root,
            ops_root=args.ops_root,
            warn_gb=args.disk_warn_gb,
            block_gb=args.disk_block_gb,
        )
        if args.json:
            print(json.dumps(pressure, indent=2, sort_keys=True))
        else:
            rec = pressure.get("recommended_cargo_target_dir")
            rec_path = rec.get("path", "") if isinstance(rec, dict) else (rec or "")
            repo_ds = (pressure.get("disk_status") or {}).get("repo") or {}
            free_gb = repo_ds.get("free_gb")
            status = repo_ds.get("status", "unknown")
            print(
                f"[DISK-PRESSURE] ok={pressure.get('ok')} status={status} "
                f"free_gb={free_gb} cargo_targets={len(pressure.get('cargo_targets') or [])} "
                f"cargo_target_gb={pressure.get('total_cargo_target_gb')} "
                f"recommended_cargo_target_dir={rec_path}"
            )
        return EXIT_OK if pressure.get("ok") else EXIT_ERROR

    if args.stale_hours < 0:
        print("error: --stale-hours must be >= 0", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.max_remove is not None and args.max_remove < 0:
        print("error: --max-remove must be >= 0", file=sys.stderr)
        return EXIT_BAD_ARGS
    if args.cooldown_minutes < 0:
        print("error: --cooldown-minutes must be >= 0", file=sys.stderr)
        return EXIT_BAD_ARGS

    result = gc_worktrees(
        repo=args.repo,
        worktree_root=args.worktree_root,
        base_ref=args.base_ref,
        dry_run=not args.apply,
        apply=args.apply,
        prune=args.prune,
        stale_hours=args.stale_hours,
        max_remove=args.max_remove,
        cooldown_minutes=args.cooldown_minutes,
        no_cooldown=args.no_cooldown,
        protect_globs=args.protect,
        manifests=args.manifest,
        shifts_dirs=args.shifts_dir,
        skip_pid_probe=args.skip_pid_probe,
        fail_on_lock=args.fail_on_lock,
    )

    output_result = _filter_stale_only(result) if args.stale_only else result

    if args.json and args.summary:
        payload = _build_summary_payload(output_result)
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    elif args.json:
        print(json.dumps(output_result, indent=2, sort_keys=True))
    elif args.summary:
        print(_format_summary(output_result))
    elif args.stale_only:
        print(_format_stale_only(result))
    else:
        if "candidates" in result and result.get("dry_run"):
            print(
                f"[DRY-RUN] ok={result.get('ok')} removed=0 "
                f"candidates={len(result.get('candidates', []))} "
                f"skipped={len(result.get('skipped', []))} "
                f"pruned={result.get('pruned')} "
                f"errors={len(result.get('errors', []))}"
            )
        else:
            mode = "DRY-RUN" if result.get("dry_run") else "GC"
            print(
                f"[{mode}] ok={result.get('ok')} "
                f"removed={len(result.get('removed', []))} "
                f"skipped={len(result.get('skipped', []))} "
                f"pruned={result.get('pruned')} "
                f"errors={len(result.get('errors', []))}"
            )

    return int(result.get("exit_code", EXIT_OK if result.get("ok") else EXIT_ERROR))


if __name__ == "__main__":
    raise SystemExit(main())
