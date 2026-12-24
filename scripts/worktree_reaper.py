#!/usr/bin/env python3
"""Reusable parallel git worktree sweep and auto-reap helper.

Pure-stdlib, PYTHONPATH=""-safe CLI that inspects ``git worktree list --porcelain``
and identifies clean, merged/obsolete, unprotected worktrees.

Safety invariants:
- Default mode is ``--dry-run`` (read-only; mutates nothing).
- Never touches the main repository root (the first/primary worktree),
  ``release-*`` branches/worktrees, active race worktrees (``*race*``),
  or any path/branch matching ``--protect`` globs.
- Always skips dirty worktrees and unmerged worktrees.
- When ``--apply`` is passed, removes candidates strictly via
  ``git worktree remove <path>`` (never ``rm -rf`` or ``shutil.rmtree``).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def resolve_repo_root(repo_root: str | None) -> Path:
    """Resolve the git repository top-level directory."""
    start = Path(repo_root) if repo_root else Path.cwd()
    proc = _run_git(["rev-parse", "--show-toplevel"], cwd=start)
    if proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip())
    return start.resolve()


def parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    """Parse ``git worktree list --porcelain`` into a list of records."""
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current is not None:
                records.append(current)
                current = None
            continue

        if line.startswith("worktree "):
            if current is not None:
                records.append(current)
            current = {
                "path": line[len("worktree ") :],
                "head": None,
                "branch": None,
                "detached": False,
                "bare": False,
                "locked": False,
                "prunable": False,
            }
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :]
            elif line.startswith("branch "):
                ref = line[len("branch ") :]
                prefix = "refs/heads/"
                current["branch"] = ref[len(prefix) :] if ref.startswith(prefix) else ref
            elif line == "detached":
                current["detached"] = True
            elif line == "bare":
                current["bare"] = True
            elif line.startswith("locked"):
                current["locked"] = True
            elif line.startswith("prunable"):
                current["prunable"] = True

    if current is not None:
        records.append(current)
    return records


def _match_glob(value: str, pattern: str) -> bool:
    return fnmatch.fnmatch(value.lower(), pattern.lower())


def protected_reason(
    wt_path: Path,
    branch: str | None,
    main_root: Path,
    protect_globs: list[str],
    current_root: Path | None = None,
    cwd: Path | None = None,
) -> str | None:
    """Return a protection reason string if the worktree must never be reaped."""
    wt_norm = _norm_path(wt_path)
    if wt_norm == _norm_path(main_root):
        return "main_repo_root"

    if current_root is not None and wt_norm == _norm_path(current_root):
        return "current_repo_root"

    if cwd is not None:
        cwd_norm = _norm_path(cwd)
        wt_prefix = wt_norm.rstrip(os.sep) + os.sep
        if cwd_norm == wt_norm or cwd_norm.startswith(wt_prefix):
            return "current_working_directory"

    name = wt_path.name
    full_str = str(wt_path).replace("\\", "/")

    if (branch and _match_glob(branch, "release-*")) or _match_glob(name, "release-*"):
        return "release_branch"

    if (branch and _match_glob(branch, "*race*")) or _match_glob(name, "*race*"):
        return "active_race_worktree"

    for pat in protect_globs:
        pat_norm = pat.replace("\\", "/")
        if (
            _match_glob(name, pat_norm)
            or _match_glob(full_str, pat_norm)
            or (branch and _match_glob(branch, pat_norm))
        ):
            return f"protect_glob:{pat}"

    return None


def is_worktree_dirty(wt_path: Path) -> tuple[bool, str | None]:
    """Return (is_dirty, error_or_reason) using ``git status --porcelain``."""
    if not wt_path.exists():
        return False, "missing_directory"

    proc = _run_git(["status", "--porcelain"], cwd=wt_path)
    if proc.returncode != 0:
        return True, f"git_status_failed:{proc.stderr.strip() or proc.returncode}"

    if proc.stdout.strip():
        return True, "dirty_working_tree"
    return False, None


def is_commit_merged(repo_root: Path, commit_or_ref: str, base_ref: str) -> bool:
    """Return True if ``commit_or_ref`` is an ancestor of ``base_ref``."""
    proc = _run_git(
        ["merge-base", "--is-ancestor", commit_or_ref, base_ref],
        cwd=repo_root,
    )
    return proc.returncode == 0


def sweep_worktrees(
    repo_root: Path,
    base_ref: str = "origin/main",
    protect_globs: list[str] | None = None,
    apply: bool = False,
    max_remove: int | None = None,
) -> dict[str, Any]:
    """Inspect all worktrees for ``repo_root`` and optionally reap eligible ones."""
    if max_remove is not None and max_remove < 0:
        raise ValueError(f"max_remove must be non-negative, got {max_remove}")
    globs = list(protect_globs or [])
    proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_root)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git worktree list --porcelain failed (exit {proc.returncode}): {proc.stderr.strip()}"
        )

    records = parse_worktree_porcelain(proc.stdout)
    main_root = Path(records[0]["path"]) if records else repo_root

    would_remove: list[dict[str, Any]] = []
    protected: list[dict[str, Any]] = []
    dirty_skipped: list[dict[str, Any]] = []
    unmerged_skipped: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    capped_skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for rec in records:
        wt_path = Path(rec["path"])
        branch = rec.get("branch")
        head = rec.get("head")
        entry = {
            "path": str(wt_path),
            "branch": branch,
            "head": head,
            "detached": bool(rec.get("detached")),
        }

        reason = protected_reason(
            wt_path,
            branch,
            main_root,
            globs,
            current_root=repo_root,
            cwd=Path.cwd(),
        )
        if reason is not None:
            protected.append({**entry, "reason": reason})
            continue

        if rec.get("locked"):
            protected.append({**entry, "reason": "locked"})
            continue

        dirty, dirty_reason = is_worktree_dirty(wt_path)
        if dirty:
            dirty_skipped.append({**entry, "reason": dirty_reason})
            continue

        target_ref = head or branch
        if not target_ref or not is_commit_merged(repo_root, target_ref, base_ref):
            unmerged_skipped.append({**entry, "reason": f"not_merged_into:{base_ref}"})
            continue

        would_remove.append({**entry, "reason": f"clean_merged_into:{base_ref}"})

    if apply:
        for entry in would_remove:
            if max_remove is not None and len(removed) >= max_remove:
                capped_skipped.append({**entry, "reason": f"max_remove_cap:{max_remove}"})
                continue
            wt_path = Path(entry["path"])
            rm_proc = _run_git(["worktree", "remove", str(wt_path)], cwd=repo_root)
            if rm_proc.returncode == 0:
                removed.append(entry)
            else:
                failed.append(
                    {
                        **entry,
                        "error": rm_proc.stderr.strip() or f"exit:{rm_proc.returncode}",
                    }
                )

    result: dict[str, Any] = {
        "repo_root": str(repo_root),
        "base_ref": base_ref,
        "mode": "apply" if apply else "dry-run",
        "would_remove": would_remove,
        "protected": protected,
        "dirty_skipped": dirty_skipped,
        "unmerged_skipped": unmerged_skipped,
        "removed": removed,
        "capped_skipped": capped_skipped,
        "failed": failed,
        "counts": {
            "total": len(records),
            "would_remove": len(would_remove),
            "protected": len(protected),
            "dirty_skipped": len(dirty_skipped),
            "unmerged_skipped": len(unmerged_skipped),
            "removed": len(removed),
            "capped_skipped": len(capped_skipped),
            "failed": len(failed),
        },
    }
    return result


def format_summary(report: dict[str, Any]) -> str:
    """Format a human-readable summary of a sweep report."""
    counts = report["counts"]
    lines = [
        f"worktree_reaper mode={report['mode']} repo_root={report['repo_root']} base_ref={report['base_ref']}",
        (
            f"total={counts['total']} would_remove={counts['would_remove']} "
            f"protected={counts['protected']} dirty_skipped={counts['dirty_skipped']} "
            f"unmerged_skipped={counts['unmerged_skipped']} "
            f"removed={counts['removed']} capped_skipped={counts['capped_skipped']} "
            f"failed={counts['failed']}"
        ),
    ]
    for key in (
        "would_remove",
        "protected",
        "dirty_skipped",
        "unmerged_skipped",
        "removed",
        "capped_skipped",
        "failed",
    ):
        items = report[key]
        if not items:
            continue
        lines.append(f"[{key}] ({len(items)})")
        for item in items:
            branch = item.get("branch") or ("(detached)" if item.get("detached") else "(none)")
            detail = item.get("reason") or item.get("error") or ""
            suffix = f" ({detail})" if detail else ""
            lines.append(f"  - {item['path']} [{branch}]{suffix}")
    return "\n".join(lines)


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected non-negative integer, got {value!r}") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"--max-remove must be non-negative, got {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sweep and optionally reap clean, merged, unprotected git worktrees.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Path inside the target git repository (default: current git top-level or cwd).",
    )
    parser.add_argument(
        "--base-ref",
        default="origin/main",
        help="Base ref to check branch/HEAD ancestry against (default: origin/main).",
    )
    parser.add_argument(
        "--protect",
        action="append",
        default=[],
        help="Repeatable glob pattern for protected worktree paths, directory names, or branches.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Report candidates without removing any worktree (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Remove clean, merged, unprotected worktrees via 'git worktree remove'.",
    )
    parser.add_argument(
        "--max-remove",
        type=_non_negative_int,
        default=None,
        help="Maximum number of eligible worktrees to remove during --apply (non-negative int).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print structured JSON report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = resolve_repo_root(args.repo_root)
    report = sweep_worktrees(
        repo_root=repo_root,
        base_ref=args.base_ref,
        protect_globs=args.protect,
        apply=bool(args.apply),
        max_remove=args.max_remove,
    )
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_summary(report))
    return 1 if report["counts"]["failed"] > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
