"""Fault handler 3: Orphaned/prunable git worktree metadata."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.doctor_repair.models import FaultFinding, RepairAction, SafetySkip
from fractalpus.doctor_repair.pid_locks import is_pid_alive
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs


def _run_git(repo_root: Path, args: list[str], timeout: float = 45.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **headless_subprocess_kwargs(),
    )


def _parse_worktree_porcelain(stdout: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {
                "path": line[len("worktree ") :].strip(),
                "locked": False,
                "lock_reason": "",
                "prunable": False,
                "prunable_reason": "",
                "bare": False,
                "detached": False,
                "branch": "",
            }
        elif current is not None:
            if line == "locked":
                current["locked"] = True
            elif line.startswith("locked "):
                current["locked"] = True
                current["lock_reason"] = line[len("locked ") :].strip()
            elif line == "prunable":
                current["prunable"] = True
            elif line.startswith("prunable "):
                current["prunable"] = True
                current["prunable_reason"] = line[len("prunable ") :].strip()
            elif line == "bare":
                current["bare"] = True
            elif line == "detached":
                current["detached"] = True
            elif line.startswith("branch "):
                current["branch"] = line[len("branch ") :].strip()
    if current is not None:
        entries.append(current)
    return entries


def _norm_path(path_str: str) -> str:
    try:
        return str(Path(path_str).expanduser().resolve()).replace("\\", "/").lower()
    except OSError:
        return path_str.replace("\\", "/").lower()


def _collect_shift_card_worktree_refs(ops_dir: Path) -> tuple[set[str], set[str]]:
    """Return ``(live_worktree_paths, dead_worktree_paths)`` from valid shift cards."""
    live: set[str] = set()
    dead: set[str] = set()
    if not ops_dir.is_dir():
        return live, dead
    for sub in ("shifts", "cards", "shift_cards", "bus/cards"):
        d = ops_dir / sub
        if not d.is_dir():
            continue
        for p in d.rglob("*.json"):
            if not p.is_file() or "quarantine" in p.parts:
                continue
            try:
                obj = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, json.JSONDecodeError, ValueError, UnicodeDecodeError):
                obj = None
            if not isinstance(obj, dict):
                continue
            wt = obj.get("worktree") or obj.get("worktree_path")
            if not isinstance(wt, str) or not wt.strip():
                continue
            norm_wt = _norm_path(wt)
            status = str(obj.get("status") or "").strip().lower()
            pid = obj.get("pid") or obj.get("owner_pid")
            pid_int = int(pid) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
            if pid_int is not None:
                if is_pid_alive(pid_int):
                    live.add(norm_wt)
                else:
                    dead.add(norm_wt)
            elif status in {"active", "running", "in_progress", "in-progress", "open"}:
                live.add(norm_wt)
    return live, dead


def _is_worktree_dirty(wt_path: Path) -> bool:
    try:
        proc = _run_git(wt_path, ["status", "--porcelain"])
        if proc.returncode != 0:
            # Conservative: if git status fails, treat as dirty so we never delete user data
            return True
        return bool(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return True


def scan_and_repair_worktrees(
    repo_root: Path,
    *,
    dry_run: bool = False,
) -> tuple[list[FaultFinding], list[RepairAction], list[SafetySkip]]:
    """Prune missing/prunable worktree metadata and remove provably orphaned clean worktrees.

    NEVER deletes:
    - the primary worktree
    - a locked worktree (``git worktree lock``)
    - a worktree referenced by a live shift card
    - a worktree with uncommitted user changes
    """
    findings: list[FaultFinding] = []
    repairs: list[RepairAction] = []
    skips: list[SafetySkip] = []

    proc = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return findings, repairs, skips

    entries = _parse_worktree_porcelain(proc.stdout)
    if not entries:
        return findings, repairs, skips

    primary_norm = _norm_path(entries[0]["path"])
    live_refs, dead_refs = _collect_shift_card_worktree_refs(repo_root / ".ops")

    needs_prune = False
    for idx, entry in enumerate(entries):
        if idx == 0:
            continue
        raw_path = str(entry["path"])
        norm_wt = _norm_path(raw_path)
        if norm_wt == primary_norm:
            continue
        wt_path = Path(raw_path)

        if entry.get("locked"):
            skips.append(
                SafetySkip(
                    category="worktree",
                    code="worktree_locked_protected",
                    path=raw_path,
                    reason=(
                        f"Worktree is locked ({entry.get('lock_reason') or 'git worktree lock'}); preserved."
                    ),
                )
            )
            continue

        if norm_wt in live_refs:
            skips.append(
                SafetySkip(
                    category="worktree",
                    code="worktree_live_shift_protected",
                    path=raw_path,
                    reason="Worktree is referenced by a live shift card; preserved.",
                )
            )
            continue

        is_prunable = bool(entry.get("prunable")) or (not wt_path.exists())
        if is_prunable:
            detail = (
                f"Prunable/missing worktree metadata ({entry.get('prunable_reason') or 'directory missing'})."
            )
            findings.append(
                FaultFinding(
                    category="worktree",
                    code="prunable_worktree_metadata",
                    path=raw_path,
                    detail=detail,
                    severity="warn",
                    safe_to_repair=True,
                )
            )
            needs_prune = True
            repairs.append(
                RepairAction(
                    category="worktree",
                    code="prunable_worktree_metadata",
                    path=raw_path,
                    action="git_worktree_prune",
                    detail=detail,
                    applied=not dry_run,
                )
            )
            continue

        # Directory exists, not locked, not referenced by a live shift card.
        if _is_worktree_dirty(wt_path):
            skips.append(
                SafetySkip(
                    category="worktree",
                    code="worktree_dirty_protected",
                    path=raw_path,
                    reason="Worktree has uncommitted changes; preserved.",
                )
            )
            continue

        if norm_wt in dead_refs:
            detail = "Clean orphaned worktree referenced only by a dead shift card."
            findings.append(
                FaultFinding(
                    category="worktree",
                    code="orphaned_worktree",
                    path=raw_path,
                    detail=detail,
                    severity="warn",
                    safe_to_repair=True,
                )
            )
            applied = False
            if not dry_run:
                rm_proc = _run_git(repo_root, ["worktree", "remove", raw_path])
                if rm_proc.returncode == 0:
                    applied = True
                else:
                    skips.append(
                        SafetySkip(
                            category="worktree",
                            code="worktree_remove_failed",
                            path=raw_path,
                            reason=f"git worktree remove failed: {(rm_proc.stderr or rm_proc.stdout).strip()}",
                        )
                    )
                    continue
            repairs.append(
                RepairAction(
                    category="worktree",
                    code="orphaned_worktree",
                    path=raw_path,
                    action="git_worktree_remove",
                    detail=detail,
                    applied=applied,
                )
            )
        else:
            skips.append(
                SafetySkip(
                    category="worktree",
                    code="worktree_active_protected",
                    path=raw_path,
                    reason="Active non-orphaned worktree preserved.",
                )
            )

    if needs_prune and not dry_run:
        _run_git(repo_root, ["worktree", "prune"])

    return findings, repairs, skips
