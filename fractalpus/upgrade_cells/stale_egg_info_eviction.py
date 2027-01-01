"""Stale untracked ``*.egg-info`` directory eviction for UD-3 dirty-install healing.

Scans ``repo_root`` and ``repo_root / "src"`` (when present, a directory, and not a link)
for direct child directories whose lowercase name ends with ``.egg-info``. Only untracked
directories confirmed via ``git ls-files`` are evicted; symlinks/junctions, paths outside
``repo_root``, tracked directories, and unverified directories are fail-closed skipped.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.plugin_recovery import is_link
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _base_result(
    resolved_root: Path,
    *,
    dry_run: bool,
    degraded: bool = False,
) -> dict[str, Any]:
    return {
        "ok": True,
        "degraded": degraded,
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_root),
        "planned": [],
        "evicted": [],
        "skipped_tracked": [],
        "skipped_symlinks": [],
        "skipped_outside": [],
        "skipped_unverified": [],
        "skipped_missing": [],
        "failed": [],
    }


def _scan_egg_info_candidates(
    resolved_root: Path,
) -> tuple[list[Path], list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(candidates, skipped_symlinks, skipped_outside)``."""
    scan_dirs: list[Path] = [resolved_root]
    src_dir = resolved_root / "src"
    try:
        if src_dir.exists() and src_dir.is_dir() and not is_link(src_dir):
            scan_dirs.append(src_dir)
    except OSError:
        pass

    candidates: list[Path] = []
    skipped_symlinks: list[dict[str, Any]] = []
    skipped_outside: list[dict[str, Any]] = []

    for base in scan_dirs:
        try:
            entries = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if not entry.name.lower().endswith(".egg-info"):
                continue
            if is_link(entry):
                skipped_symlinks.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "reason": "symlink_or_junction",
                    }
                )
                continue
            try:
                if not entry.is_dir():
                    continue
            except OSError:
                continue
            try:
                resolved_entry = entry.resolve()
            except OSError:
                skipped_outside.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "reason": "resolve_failed",
                    }
                )
                continue
            if resolved_entry == resolved_root or resolved_root not in resolved_entry.parents:
                skipped_outside.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "reason": "outside_repo_root",
                    }
                )
                continue
            candidates.append(entry)

    return candidates, skipped_symlinks, skipped_outside


def evict_stale_untracked_egg_info_dirs(
    repo_root: Path | str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    remove_fn: Callable[[Path], Any] | None = None,
    git_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Detect and evict stale untracked ``*.egg-info`` directories inside ``repo_root``.

    Fail-closed guarantees:
    - Never deletes symlinks or junctions.
    - Never deletes paths that resolve outside ``repo_root``.
    - Never deletes directories with tracked files reported by ``git ls-files``.
    - Never deletes directories if ``git ls-files`` fails, times out, or is unavailable.
    """
    resolved_root = Path(repo_root).resolve()
    result = _base_result(resolved_root, dry_run=dry_run)

    candidates, skipped_symlinks, skipped_outside = _scan_egg_info_candidates(resolved_root)
    result["skipped_symlinks"] = skipped_symlinks
    result["skipped_outside"] = skipped_outside

    if not candidates:
        return result

    planned: list[dict[str, Any]] = []
    evicted: list[dict[str, Any]] = []
    skipped_tracked: list[dict[str, Any]] = []
    skipped_unverified: list[dict[str, Any]] = []
    skipped_missing: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    degraded = False

    remove_path_resilient: Callable[..., dict[str, Any]] | None = None

    for entry in candidates:
        resolved_entry = entry.resolve()
        rel_posix = resolved_entry.relative_to(resolved_root).as_posix()
        info = {
            "name": entry.name,
            "path": str(entry),
            "rel_path": rel_posix,
        }

        try:
            proc = subprocess.run(
                ["git", "ls-files", "--", rel_posix],
                cwd=str(resolved_root),
                capture_output=True,
                text=True,
                timeout=git_timeout_s,
                shell=False,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            degraded = True
            skipped_unverified.append({**info, "reason": "git_timeout"})
            continue
        except OSError:
            degraded = True
            skipped_unverified.append({**info, "reason": "git_unavailable"})
            continue
        except subprocess.SubprocessError:
            degraded = True
            skipped_unverified.append({**info, "reason": "git_error"})
            continue

        if proc.returncode != 0:
            degraded = True
            skipped_unverified.append(
                {**info, "reason": "git_error", "returncode": proc.returncode}
            )
            continue

        if proc.stdout.strip():
            skipped_tracked.append(info)
            continue

        if dry_run:
            planned.append(info)
            continue

        if remove_path_resilient is None:
            from fractalpus.upgrade_cells.dirty_install_healer import (
                remove_path_resilient as _remove_path_resilient,
            )

            remove_path_resilient = _remove_path_resilient

        res = remove_path_resilient(
            entry,
            max_retries=max_retries,
            retry_delay_s=retry_delay_s,
            remove_fn=remove_fn,
        )
        if res.get("already_missing"):
            skipped_missing.append({**info, **res})
        elif res.get("removed"):
            evicted.append({**info, **res})
        elif not res.get("ok"):
            failed.append({**info, **res})

    result["ok"] = len(failed) == 0
    result["degraded"] = degraded
    result["planned"] = planned
    result["evicted"] = evicted
    result["skipped_tracked"] = skipped_tracked
    result["skipped_unverified"] = skipped_unverified
    result["skipped_missing"] = skipped_missing
    result["failed"] = failed
    return result


def is_stale_egg_info_converged(repo_root: Path | str) -> dict[str, Any]:
    """Read-only convergence check for in-repo non-symlink ``*.egg-info`` directories."""
    resolved_root = Path(repo_root).resolve()
    candidates, skipped_symlinks, skipped_outside = _scan_egg_info_candidates(resolved_root)
    return {
        "converged": len(candidates) == 0,
        "remaining": [str(p.relative_to(resolved_root).as_posix()) for p in candidates],
        "skipped_symlinks_count": len(skipped_symlinks),
        "skipped_outside_count": len(skipped_outside),
    }
