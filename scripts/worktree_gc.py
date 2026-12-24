"""Windows-safe Git worktree garbage collection and removal utilities.

Pure Python standard library implementation. Supports a compact ``--summary``
CLI flag for one-line reporting of clean, stale, dirty, and reclaimable worktrees.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    import importlib.util as _importlib_util

    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter", base_dir=Path(__file__).resolve().parent
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":")) + "\n")


def _norm_path(path: str | Path) -> str:
    """Return a case-normalized real path for safe cross-platform comparison."""
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def ensure_scoped_safe_directory(
    path: Path | str,
    *,
    runner: Any = subprocess.run,
) -> dict[str, Any]:
    """Ensure a single resolved POSIX path is registered in git safe.directory."""
    raw_path = os.fspath(path)
    if str(path).strip() == "*" or str(raw_path).strip() == "*":
        return {
            "ok": False,
            "path": "*",
            "added": False,
            "already_present": False,
            "error": "Refusing wildcard '*' in safe.directory",
        }

    normalized = Path(path).resolve().as_posix()
    existing_res = runner(
        ["git", "config", "--global", "--get-all", "safe.directory"],
        capture_output=True,
        text=True,
        check=False,
    )
    existing_lines = [
        line.strip()
        for line in (existing_res.stdout or "").splitlines()
        if line.strip()
    ]
    if normalized in existing_lines:
        return {
            "ok": True,
            "path": normalized,
            "added": False,
            "already_present": True,
            "error": None,
        }

    add_res = runner(
        ["git", "config", "--global", "--add", "safe.directory", normalized],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "ok": add_res.returncode == 0,
        "path": normalized,
        "added": add_res.returncode == 0,
        "already_present": False,
        "error": None if add_res.returncode == 0 else (add_res.stderr or add_res.stdout).strip(),
    }


def _run_git(
    args: list[str],
    *,
    cwd: str | Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git command and return CompletedProcess with captured text output."""
    cwd_str = os.fspath(cwd) if cwd is not None else None
    res = subprocess.run(
        ["git", *args],
        cwd=cwd_str,
        capture_output=True,
        text=True,
        check=False,
    )
    if (
        cwd is not None
        and res.returncode == 128
        and "dubious ownership" in (res.stderr or "").lower()
    ):
        safe_res = ensure_scoped_safe_directory(cwd)
        if safe_res.get("ok"):
            return subprocess.run(
                ["git", *args],
                cwd=cwd_str,
                capture_output=True,
                text=True,
                check=False,
            )
    return res


def _handle_remove_readonly(func: Any, path: str, _exc: Any) -> None:
    """Clear read-only attribute on Windows and retry removal."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree_force(path: str | Path) -> None:
    """Remove a directory tree, clearing read-only attributes on Windows."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_remove_readonly)
    else:
        shutil.rmtree(path, onerror=_handle_remove_readonly)


def _git_worktree_prune(repo_root: str | Path | None) -> bool:
    """Run `git worktree prune` if a valid repo_root is available."""
    if repo_root is None:
        return False
    res = _run_git(["worktree", "prune"], cwd=repo_root)
    return res.returncode == 0


def remove_worktree_safe(
    worktree_path: str | Path,
    *,
    repo_root: str | Path | None = None,
    max_retries: int = 4,
    base_backoff_s: float = 0.25,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely remove a git worktree with Windows lock retries and rmtree fallback.

    Returns a dict with keys:
    `{'ok', 'path', 'removed', 'attempts', 'pruned', 'error', 'dry_run'}`.
    """
    wt_abs = os.path.abspath(os.fspath(worktree_path))
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    is_reparse = False
    if os.path.lexists(wt_abs):
        lstat_res = os.lstat(wt_abs)
        is_reparse = bool(getattr(lstat_res, "st_file_attributes", 0) & reparse_flag)
    if os.path.islink(wt_abs) or is_reparse:
        return {
            "ok": False,
            "path": wt_abs,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": "Refusing to remove symlink or junction worktree path",
            "dry_run": dry_run,
        }

    wt_real = wt_abs
    wt_norm = _norm_path(wt_abs)

    resolved_repo_root: str | None = os.fspath(repo_root) if repo_root is not None else None
    if resolved_repo_root is None and os.path.exists(wt_abs):
        common_res = _run_git(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=wt_abs,
        )
        if common_res.returncode == 0 and common_res.stdout.strip():
            common_dir = Path(common_res.stdout.strip())
            resolved_repo_root = os.fspath(
                common_dir.parent if common_dir.name == ".git" else common_dir
            )

    if resolved_repo_root is None:
        return {
            "ok": False,
            "path": wt_abs,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": "Unable to resolve repo_root for worktree verification",
            "dry_run": dry_run,
        }

    repo_norm = _norm_path(resolved_repo_root)
    if wt_norm == repo_norm:
        return {
            "ok": False,
            "path": wt_abs,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": "Refusing to remove primary repo_root",
            "dry_run": dry_run,
        }

    list_res = _run_git(["worktree", "list", "--porcelain"], cwd=resolved_repo_root)
    if list_res.returncode != 0:
        err_msg = (list_res.stderr or list_res.stdout or "git worktree list failed").strip()
        return {
            "ok": False,
            "path": wt_abs,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": f"Failed to verify worktree registration: {err_msg}",
            "dry_run": dry_run,
        }

    records = _parse_worktree_porcelain(list_res.stdout)
    matched_record: dict[str, Any] | None = None
    for idx, rec in enumerate(records):
        if idx == 0:
            continue
        rec_path = rec.get("path")
        if rec_path and _norm_path(rec_path) == wt_norm:
            matched_record = rec
            break

    if matched_record is None:
        return {
            "ok": False,
            "path": wt_abs,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": "Refusing to remove unregistered or primary worktree path",
            "dry_run": dry_run,
        }

    if not force and matched_record.get("locked"):
        return {
            "ok": False,
            "path": wt_abs,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": "Refusing to remove locked worktree without force=True",
            "dry_run": dry_run,
        }

    if not force and os.path.exists(wt_abs):
        status_res = _run_git(["status", "--porcelain"], cwd=wt_abs)
        if status_res.returncode == 0 and status_res.stdout.strip():
            return {
                "ok": False,
                "path": wt_abs,
                "removed": False,
                "attempts": 0,
                "pruned": False,
                "error": "Refusing to remove dirty worktree without force=True",
                "dry_run": dry_run,
            }

    if dry_run:
        return {
            "ok": True,
            "path": wt_real,
            "removed": False,
            "attempts": 0,
            "pruned": False,
            "error": None,
            "dry_run": True,
        }

    git_cwd = resolved_repo_root

    if not os.path.exists(wt_real):
        pruned = _git_worktree_prune(git_cwd)
        return {
            "ok": True,
            "path": wt_real,
            "removed": False,
            "attempts": 0,
            "pruned": pruned,
            "error": None,
            "dry_run": False,
        }

    last_error: str | None = None
    attempts = 0
    max_attempts = max(1, max_retries)

    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        cmd = ["worktree", "remove"]
        if force:
            cmd.append("--force")
        cmd.append(wt_real)

        res = _run_git(cmd, cwd=git_cwd)
        if res.returncode == 0 and not os.path.exists(wt_real):
            pruned = _git_worktree_prune(git_cwd)
            return {
                "ok": True,
                "path": wt_real,
                "removed": True,
                "attempts": attempts,
                "pruned": pruned,
                "error": None,
                "dry_run": False,
            }

        last_error = (res.stderr or res.stdout or f"git worktree remove exited {res.returncode}").strip()

        if not force and any(
            token in last_error.lower()
            for token in ("modified", "untracked", "dirty", "is locked", "locked working tree")
        ):
            return {
                "ok": False,
                "path": wt_real,
                "removed": False,
                "attempts": attempts,
                "pruned": False,
                "error": last_error,
                "dry_run": False,
            }

        if attempt < max_attempts:
            time.sleep(base_backoff_s * (2 ** (attempt - 1)))

    # Fallback: shutil.rmtree with read-only attribute clearing and exponential backoff, then prune.
    rmtree_error: Exception | None = None
    for rmtree_attempt in range(1, max_attempts + 1):
        try:
            if os.path.exists(wt_real):
                _rmtree_force(wt_real)
            pruned = _git_worktree_prune(git_cwd)
            return {
                "ok": True,
                "path": wt_real,
                "removed": True,
                "attempts": attempts,
                "pruned": pruned,
                "error": None,
                "dry_run": False,
            }
        except (PermissionError, OSError) as exc:
            rmtree_error = exc
            if rmtree_attempt < max_attempts:
                time.sleep(base_backoff_s * (2 ** (rmtree_attempt - 1)))

    pruned = _git_worktree_prune(git_cwd)
    return {
        "ok": False,
        "path": wt_real,
        "removed": False,
        "attempts": attempts,
        "pruned": pruned,
        "error": f"{last_error}; rmtree fallback failed: {rmtree_error}" if last_error else str(rmtree_error),
        "dry_run": False,
    }


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` output into worktree records."""
    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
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
        elif line.startswith("locked "):
            current["locked"] = True
            current["lock_reason"] = line[len("locked ") :].strip()
        elif line.startswith("prunable"):
            current["prunable"] = True

    if current:
        records.append(current)

    return records


def _is_under_root(candidate: str | Path, root: str | Path) -> bool:
    """Return True if candidate is strictly inside root (case-insensitive on Windows)."""
    cand_norm = _norm_path(candidate)
    root_norm = _norm_path(root)
    if cand_norm == root_norm:
        return False
    try:
        return os.path.commonpath([cand_norm, root_norm]) == root_norm
    except ValueError:
        return False


def gc_worktrees(
    repo_root: str | Path,
    *,
    worktree_root: str | Path | None = None,
    merged_only: bool = True,
    dry_run: bool = False,
    base_branch: str = "origin/main",
) -> dict[str, Any]:
    """Garbage-collect eligible non-main git worktrees.

    Returns a dict with keys:
    `{'ok', 'dry_run', 'removed': [...], 'skipped': [...], 'pruned': bool, 'errors': [...]}`.
    """
    repo_real = os.path.realpath(os.fspath(repo_root))
    repo_norm = os.path.normcase(repo_real)

    list_res = _run_git(["worktree", "list", "--porcelain"], cwd=repo_real)
    if list_res.returncode != 0:
        err_msg = (list_res.stderr or list_res.stdout or "git worktree list failed").strip()
        return {
            "ok": False,
            "dry_run": dry_run,
            "removed": [],
            "skipped": [],
            "pruned": False,
            "errors": [{"path": repo_real, "error": err_msg}],
        }

    records = _parse_worktree_porcelain(list_res.stdout)
    removed: list[str] = []
    skipped: list[dict[str, str]] = []
    errors: list[dict[str, str]] = []

    for idx, rec in enumerate(records):
        wt_path = rec.get("path")
        if not wt_path:
            continue

        wt_real = os.path.realpath(wt_path)
        wt_norm = os.path.normcase(wt_real)

        # Never remove the main worktree (first entry) or repo_root itself.
        if idx == 0 or wt_norm == repo_norm:
            continue

        if worktree_root is not None and not _is_under_root(wt_real, worktree_root):
            continue

        if rec.get("locked"):
            lock_reason = rec.get("lock_reason")
            reason = f"locked: {lock_reason}" if lock_reason else "locked"
            skipped.append({"path": wt_real, "reason": reason})
            continue

        if os.path.exists(wt_real):
            status_res = _run_git(["status", "--porcelain"], cwd=wt_real)
            if status_res.returncode != 0:
                skipped.append({"path": wt_real, "reason": "failed to inspect git status"})
                continue
            if status_res.stdout.strip():
                skipped.append({"path": wt_real, "reason": "dirty worktree"})
                continue

            if merged_only:
                head_ref = rec.get("head") or "HEAD"
                merge_res = _run_git(
                    ["merge-base", "--is-ancestor", head_ref, base_branch],
                    cwd=repo_real,
                )
                if merge_res.returncode != 0:
                    skipped.append(
                        {
                            "path": wt_real,
                            "reason": f"unmerged commits relative to {base_branch}",
                        }
                    )
                    continue

        res = remove_worktree_safe(
            wt_real,
            repo_root=repo_real,
            force=not merged_only,
            dry_run=dry_run,
        )
        if res["ok"]:
            removed.append(wt_real)
        else:
            errors.append({"path": wt_real, "error": str(res["error"])})

    pruned = False if dry_run else _git_worktree_prune(repo_real)

    return {
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "removed": removed,
        "skipped": skipped,
        "pruned": pruned,
        "errors": errors,
    }


def _filter_stale_only(result: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of result containing only stale and removable worktrees."""
    skipped = result.get("skipped", [])
    stale_skipped = [
        s for s in skipped if "dirty" not in str(s.get("reason", "")).lower()
    ]
    return {
        "ok": result.get("ok", True),
        "dry_run": result.get("dry_run", False),
        "removed": list(result.get("removed", [])),
        "skipped": stale_skipped,
        "pruned": result.get("pruned", False),
        "errors": list(result.get("errors", [])),
    }


def _format_stale_only(result: dict[str, Any]) -> str:
    filtered = _filter_stale_only(result)
    mode = "DRY-RUN" if filtered["dry_run"] else "GC"
    removed = filtered["removed"]
    stale = filtered["skipped"]
    lines = [f"[{mode}] removable={len(removed)} stale={len(stale)}"]
    for path in removed:
        lines.append(f"  removable: {path}")
    for entry in stale:
        lines.append(f"  stale: {entry.get('path')} ({entry.get('reason')})")
    return "\n".join(lines)


def _build_summary_payload(result: dict[str, Any]) -> dict[str, Any]:
    skipped = result.get("skipped", [])
    reclaimable = len(result.get("removed", []))
    dirty = sum(1 for s in skipped if "dirty" in str(s.get("reason", "")).lower())
    stale = sum(1 for s in skipped if "dirty" not in str(s.get("reason", "")).lower())
    clean = reclaimable
    mode = "DRY-RUN" if result.get("dry_run") else "GC"
    return {
        "mode": mode,
        "ok": bool(result.get("ok", True)),
        "clean": clean,
        "stale": stale,
        "dirty": dirty,
        "reclaimable": reclaimable,
        "errors": len(result.get("errors", [])),
    }


def _format_summary(result: dict[str, Any]) -> str:
    skipped = result.get("skipped", [])
    reclaimable = len(result.get("removed", []))
    dirty = sum(1 for s in skipped if "dirty" in str(s.get("reason", "")).lower())
    stale = sum(1 for s in skipped if "dirty" not in str(s.get("reason", "")).lower())
    clean = reclaimable
    mode = "DRY-RUN" if result.get("dry_run") else "GC"
    return (
        f"[{mode}] clean={clean} stale={stale} dirty={dirty} "
        f"reclaimable={reclaimable} errors={len(result.get('errors', []))}"
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Windows-safe Git worktree garbage collector.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the primary git repository root (default: current directory).",
    )
    parser.add_argument(
        "--worktree-root",
        default=None,
        help="Optional directory; only worktrees under this root are considered.",
    )
    parser.add_argument(
        "--merged-only",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Only remove clean worktrees merged into --base-branch (default: True).",
    )
    parser.add_argument(
        "--base-branch",
        default="origin/main",
        help="Base branch to check merge ancestry against (default: origin/main).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report eligible worktrees without removing anything.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit a compact one-line summary of clean, stale, dirty, and reclaimable worktrees.",
    )
    parser.add_argument(
        "--stale-only",
        action="store_true",
        help="Print only stale and removable worktrees, omitting dirty entries.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    result = gc_worktrees(
        args.repo,
        worktree_root=args.worktree_root,
        merged_only=args.merged_only,
        dry_run=args.dry_run,
        base_branch=args.base_branch,
    )

    output_result = _filter_stale_only(result) if args.stale_only else result

    if args.json_output and args.summary:
        emit_summary(_build_summary_payload(output_result))
    elif args.json_output:
        print(json.dumps(output_result, indent=2))
    elif args.summary:
        print(_format_summary(output_result))
    elif args.stale_only:
        print(_format_stale_only(result))
    else:
        mode = "DRY-RUN" if result["dry_run"] else "GC"
        print(
            f"[{mode}] ok={result['ok']} removed={len(result['removed'])} "
            f"skipped={len(result['skipped'])} pruned={result['pruned']} "
            f"errors={len(result['errors'])}"
        )

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
