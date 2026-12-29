"""Doctor cell: orphaned shift cards, stale merged worktrees, and train hygiene checks.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
from typing import Any

from ._common import (
    DEFAULT_WORKTREE_ALERT_THRESHOLD,
    _load_disk_cache,
    _make_check,
    _save_disk_cache,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    windows_silent_subprocess_kwargs,
)


def _check_shifts_orphaned_cards(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "shifts.orphaned_cards"
    shifts_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)(repo_root) / "shifts"
    if not shifts_dir.is_dir():
        return _make_check(cid, severity="WARN", status="ok", symptom="No .ops/shifts directory present.")

    # DirEntry.stat uses the metadata returned by FindFirstFile on Windows.
    # Retain only the classification, never card contents. Recheck additions,
    # edits and replacements and discard entries for deleted cards.
    cache_name = "shift_cards_" + hashlib.sha256(os.fsencode(shifts_dir)).hexdigest()
    cached = _load_disk_cache(cache_name) if ctx.get("fast_default_run") else {}
    current: dict[str, list[Any]] = {}
    orphaned: list[str] = []
    with os.scandir(shifts_dir) as entries:
        for entry in entries:
            low = entry.name.lower()
            if not low.endswith(".json") or low.startswith(".") or any(
                bad in low for bad in (".staleness", ".lock", ".tmp", ".bak", ".backup", "~")
            ):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            signature = [stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns]
            prev = cached.get(entry.name)
            if isinstance(prev, list) and prev[:-1] == signature and isinstance(prev[-1], bool):
                active_orphan = prev[-1]
            else:
                data, err = _read_json(Path(entry.path))
                if err or not isinstance(data, dict):
                    continue
                active_orphan = data.get("status") == "active" and data.get("orphaned") is True
            current[entry.name] = [*signature, active_orphan]
            if active_orphan:
                orphaned.append(entry.name)
    if ctx.get("fast_default_run") and current != cached:
        _save_disk_cache(cache_name, current)
    orphaned.sort()

    if not orphaned:
        return _make_check(cid, severity="WARN", status="ok", symptom="No orphaned active shift cards found.")

    if ctx["apply_fix"] and not ctx["yes"]:
        return _make_check(
            cid,
            severity="WARN",
            status="confirm_required",
            fixable=True,
            destructive=True,
            symptom=f"Found {len(orphaned)} orphaned shift card(s); cleanup requires --yes.",
            root_cause="Shift card remained marked active after parent exited.",
            evidence={"orphaned": orphaned},
            remediation="fractalpus doctor --fix --yes --check shifts.orphaned_cards",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        destructive=True,
        symptom=f"Found {len(orphaned)} orphaned shift card(s).",
        root_cause="Shift card remained marked active after parent exited.",
        evidence={"orphaned": orphaned},
        remediation="fractalpus doctor --fix --yes --check shifts.orphaned_cards",
    )


def _check_worktree_stale_merged(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "worktree.stale_merged"
    # Lazy import to avoid circular/parallel build dependency on worktree_ops.py.
    try:
        from fractalpus import worktree_ops  # type: ignore[import-not-found]
    except ImportError:
        worktree_ops = None

    if ctx["apply_fix"] and worktree_ops is not None:
        try:
            res = worktree_ops.gc_worktrees(
                repo_root=repo_root,
                apply=True,
                stale_hours=24,
                max_remove=10,
                prune=True,
            )
            return _make_check(
                cid,
                severity="WARN",
                status="fixed",
                fixable=True,
                fixed=True,
                symptom="Executed bounded worktree GC via worktree_ops.",
                evidence=res if isinstance(res, dict) else {"result": res},
            )
        except Exception as exc:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                symptom=f"worktree_ops check failed gracefully: {exc}",
                evidence={"error": str(exc)},
                remediation="Run `git worktree list` to inspect worktrees manually.",
            )

    # Fast read-only count via `git worktree list --porcelain` (never runs full GC scan).
    linked_count = 0
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            entries = [line for line in proc.stdout.splitlines() if line.startswith("worktree ")]
            linked_count = max(0, len(entries) - 1)
    except Exception:
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="worktree_ops unavailable and git worktree query skipped.",
            evidence={"worktree_ops_available": worktree_ops is not None},
        )

    ev: dict[str, Any] = {
        "linked_worktrees": linked_count,
        "worktree_ops_available": worktree_ops is not None,
    }
    if worktree_ops is None:
        ev["fallback"] = True

    if linked_count > DEFAULT_WORKTREE_ALERT_THRESHOLD:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=worktree_ops is not None,
            symptom=f"High linked worktree count ({linked_count} > {DEFAULT_WORKTREE_ALERT_THRESHOLD}).",
            root_cause="Accumulated linked worktrees.",
            evidence=ev,
            remediation="fractalpus doctor --fix --check worktree.stale_merged" if worktree_ops is not None else "git worktree prune",
        )

    return _make_check(
        cid,
        severity="WARN",
        status="ok",
        symptom=f"Linked worktree count healthy ({linked_count}).",
        evidence=ev,
    )


def _check_train_hygiene(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "train.hygiene"
    ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)(repo_root)
    found: list[str] = []
    if ops_dir.is_dir():
        for pattern in ("*train*.lock", "*train*.wal"):
            found.extend(p.name for p in sorted(ops_dir.glob(pattern)))
    if not found:
        return _make_check(cid, severity="WARN", status="ok", symptom="No stale train lock or WAL files found.")
    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=False,
        symptom=f"Found {len(found)} train lock/WAL file(s): {', '.join(found)}.",
        root_cause="Previous merge-train or release-train run did not clean up lock/WAL artifacts.",
        evidence={"files": found},
        remediation="Verify no train is active, then remove stale files under .ops/.",
    )


CELL_CHECKS = {
    "shifts.orphaned_cards": _check_shifts_orphaned_cards,
    "worktree.stale_merged": _check_worktree_stale_merged,
    "train.hygiene": _check_train_hygiene,
}
