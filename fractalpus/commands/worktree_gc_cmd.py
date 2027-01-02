"""Drop-in CLI command cell for ``fractalpus worktree-gc``."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


@dataclass(frozen=True)
class WorktreeEntry:
    path: str
    head: str | None = None
    branch: str | None = None
    bare: bool = False
    detached: bool = False
    locked: bool = False
    lock_reason: str | None = None
    prunable: bool = False
    prunable_reason: str | None = None
    exists: bool = True
    is_main: bool = False
    is_active: bool = False
    status: str = "active"
    action: str = "skipped"
    reason: str = ""


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )


def _canonical(path: str | Path) -> Path:
    return Path(path).resolve(strict=False)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    """Parse ``git worktree list --porcelain`` output into raw entry dicts."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def _flush() -> None:
        if current.get("path"):
            entries.append(current.copy())
        current.clear()

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            if current.get("path"):
                _flush()
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip()
        elif line == "bare":
            current["bare"] = True
        elif line == "detached":
            current["detached"] = True
        elif line == "locked":
            current["locked"] = True
            current["lock_reason"] = None
        elif line.startswith("locked "):
            current["locked"] = True
            current["lock_reason"] = line[len("locked ") :].strip() or None
        elif line == "prunable":
            current["prunable"] = True
            current["prunable_reason"] = None
        elif line.startswith("prunable "):
            current["prunable"] = True
            current["prunable_reason"] = line[len("prunable ") :].strip() or None

    _flush()
    return entries


def _classify_entries(
    raw_entries: list[dict[str, Any]],
    *,
    active_cwd: Path,
) -> list[WorktreeEntry]:
    classified: list[WorktreeEntry] = []
    resolved_cwd = _canonical(active_cwd)

    for idx, raw in enumerate(raw_entries):
        wt_path = _canonical(raw["path"])
        is_main = idx == 0
        is_active = wt_path == resolved_cwd or _is_within(resolved_cwd, wt_path)
        exists = wt_path.exists()
        detached = bool(raw.get("detached", False))
        locked = bool(raw.get("locked", False))
        prunable = bool(raw.get("prunable", False)) or not exists

        if is_main:
            status = "main"
            reason = "Main repository worktree (protected)"
        elif is_active:
            status = "active"
            reason = "Currently active worktree (protected)"
        elif locked:
            status = "locked"
            lock_reason = raw.get("lock_reason")
            reason = f"Locked worktree ({lock_reason})" if lock_reason else "Locked worktree (skipped)"
        elif prunable:
            status = "prunable"
            prunable_reason = raw.get("prunable_reason")
            reason = (
                f"Prunable/stale metadata ({prunable_reason})"
                if prunable_reason
                else "Missing or stale worktree directory"
            )
        elif detached:
            status = "detached"
            reason = "Detached HEAD unlocked worktree (stale candidate)"
        else:
            status = "stale" if not exists else "active"
            reason = "Linked worktree on named branch (retained)"

        classified.append(
            WorktreeEntry(
                path=str(wt_path),
                head=raw.get("head"),
                branch=raw.get("branch"),
                bare=bool(raw.get("bare", False)),
                detached=detached,
                locked=locked,
                lock_reason=raw.get("lock_reason"),
                prunable=prunable,
                prunable_reason=raw.get("prunable_reason"),
                exists=exists,
                is_main=is_main,
                is_active=is_active,
                status=status,
                action="skipped",
                reason=reason,
            )
        )

    return classified


def run_worktree_gc(
    repo_root: str | Path = ".",
    *,
    dry_run: bool = False,
    active_cwd: Path | None = None,
) -> dict[str, Any]:
    """Inspect and optionally remove stale/detached unlocked git worktrees."""
    resolved_root = _canonical(repo_root)
    cwd = _canonical(active_cwd if active_cwd is not None else Path.cwd())

    proc = _run_git(resolved_root, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        raise RuntimeError(
            f"git worktree list --porcelain failed (exit {proc.returncode}): "
            f"{(proc.stderr or proc.stdout).strip()}"
        )

    raw_entries = parse_worktree_porcelain(proc.stdout)
    entries = _classify_entries(raw_entries, active_cwd=cwd)

    updated: list[WorktreeEntry] = []
    has_prunable = False
    errors: list[str] = []

    for entry in entries:
        if entry.is_main or entry.is_active or entry.locked:
            updated.append(entry)
            continue

        if entry.status == "prunable":
            has_prunable = True
            if dry_run:
                updated.append(
                    WorktreeEntry(
                        **{
                            **asdict(entry),
                            "action": "skipped",
                            "reason": f"{entry.reason} [dry-run: would prune]",
                        }
                    )
                )
            else:
                updated.append(
                    WorktreeEntry(
                        **{
                            **asdict(entry),
                            "action": "removed",
                            "reason": "Stale worktree metadata queued for git worktree prune",
                        }
                    )
                )
            continue

        if entry.status == "detached":
            if dry_run:
                updated.append(
                    WorktreeEntry(
                        **{
                            **asdict(entry),
                            "action": "skipped",
                            "reason": f"{entry.reason} [dry-run: would remove]",
                        }
                    )
                )
            else:
                rm_proc = _run_git(resolved_root, "worktree", "remove", entry.path)
                if rm_proc.returncode == 0:
                    updated.append(
                        WorktreeEntry(
                            **{
                                **asdict(entry),
                                "action": "removed",
                                "reason": "Removed via git worktree remove",
                            }
                        )
                    )
                else:
                    err_msg = (rm_proc.stderr or rm_proc.stdout).strip()
                    errors.append(f"{entry.path}: {err_msg}")
                    updated.append(
                        WorktreeEntry(
                            **{
                                **asdict(entry),
                                "action": "skipped",
                                "reason": f"git worktree remove failed: {err_msg}",
                            }
                        )
                    )
            continue

        updated.append(entry)

    pruned_metadata = False
    if has_prunable and not dry_run:
        prune_proc = _run_git(resolved_root, "worktree", "prune")
        if prune_proc.returncode == 0:
            pruned_metadata = True
        else:
            errors.append(
                f"git worktree prune failed: {(prune_proc.stderr or prune_proc.stdout).strip()}"
            )

    summary = {
        "total": len(updated),
        "removed": sum(1 for e in updated if e.action == "removed"),
        "skipped": sum(1 for e in updated if e.action == "skipped"),
        "locked": sum(1 for e in updated if e.status == "locked"),
        "detached": sum(1 for e in updated if e.status == "detached"),
        "prunable": sum(1 for e in updated if e.status == "prunable"),
        "stale": sum(1 for e in updated if e.status == "stale"),
        "main": sum(1 for e in updated if e.status == "main"),
        "active": sum(1 for e in updated if e.status == "active"),
        "errors": len(errors),
    }

    return {
        "schema_version": "1.0",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": str(resolved_root),
        "dry_run": dry_run,
        "pruned_metadata": pruned_metadata,
        "worktrees": [asdict(e) for e in updated],
        "summary": summary,
        "errors": errors,
    }


def format_worktree_gc_text(report: dict[str, Any]) -> str:
    """Format a worktree-gc report in plain English."""
    mode = "DRY RUN" if report["dry_run"] else "APPLY"
    summary = report["summary"]
    lines = [
        f"Worktree GC ({mode}) — {report['repo_root']}",
        (
            f"Total: {summary['total']} | Removed: {summary['removed']} | "
            f"Skipped: {summary['skipped']} | Locked: {summary['locked']} | "
            f"Detached: {summary['detached']} | Prunable: {summary['prunable']}"
        ),
    ]
    for wt in report["worktrees"]:
        lines.append(
            f"  [{wt['status']}/{wt['action']}] {wt['path']} — {wt['reason']}"
        )
    if report["pruned_metadata"]:
        lines.append("Pruned stale worktree metadata via git worktree prune.")
    for err in report["errors"]:
        lines.append(f"ERROR: {err}")
    return "\n".join(lines)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "worktree-gc",
        help="Inspect and safely prune stale or detached unlocked git worktrees.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root path (default: current directory).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be removed without mutating anything.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit structured JSON output.",
    )
    parser.set_defaults(func=cmd_worktree_gc)
    return parser


def cmd_worktree_gc(args: argparse.Namespace) -> int:
    try:
        report = run_worktree_gc(
            repo_root=args.repo_root,
            dry_run=bool(args.dry_run),
        )
    except RuntimeError as exc:
        if getattr(args, "as_json", False):
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}")
        return 1

    if getattr(args, "as_json", False):
        print(json.dumps(report, indent=2))
    else:
        print(format_worktree_gc_text(report))

    return 1 if report["errors"] else 0


COMMAND_SPEC = CommandSpec(
    name="worktree-gc",
    help="Inspect and safely prune stale or detached unlocked git worktrees.",
    register_parser=register_parser,
    handler=cmd_worktree_gc,
    group="ops",
)
