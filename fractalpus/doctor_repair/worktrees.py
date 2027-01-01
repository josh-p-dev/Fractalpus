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
                "head": "",
                "locked": False,
                "lock_reason": "",
                "prunable": False,
                "prunable_reason": "",
                "bare": False,
                "detached": False,
                "branch": "",
            }
        elif current is not None:
            if line.startswith("HEAD "):
                current["head"] = line[len("HEAD ") :].strip()
            elif line == "locked":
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


def _strip_refs_heads(ref: str) -> str:
    s = ref.strip()
    if s.startswith("refs/heads/"):
        return s[len("refs/heads/") :]
    return s


def _collect_shift_card_branch_refs(ops_dir: Path) -> set[str]:
    """Return local branch names referenced by live shift cards."""
    live_branches: set[str] = set()
    if not ops_dir.is_dir():
        return live_branches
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
            branch = obj.get("branch") or obj.get("branch_name") or obj.get("git_branch")
            if not isinstance(branch, str) or not branch.strip():
                continue
            status = str(obj.get("status") or "").strip().lower()
            pid = obj.get("pid") or obj.get("owner_pid")
            pid_int = int(pid) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else None
            is_live = False
            if pid_int is not None:
                is_live = is_pid_alive(pid_int)
            elif status in {"active", "running", "in_progress", "in-progress", "open"}:
                is_live = True
            if is_live:
                short = _strip_refs_heads(branch)
                if short:
                    live_branches.add(short)
    return live_branches


def _is_release_worktree(branch_short: str, wt_path: Path) -> bool:
    b_low = branch_short.lower()
    if b_low.startswith(("release/", "rel/", "release-", "rel-")):
        return True
    name_low = wt_path.name.lower()
    return name_low.startswith(("release", "rel-"))


def _has_active_owner_or_lock(wt_path: Path) -> bool:
    for rel in (".worktree.lock", "owner.json", ".ops/owner.json"):
        if (wt_path / rel).exists():
            return True
    locks_dir = wt_path / ".ops" / "locks"
    if locks_dir.is_dir():
        try:
            if any(locks_dir.glob("*.lock")):
                return True
        except OSError:
            return True
    return False


def _resolve_base_ref(repo_root: Path, base_ref: str | None) -> str | None:
    if base_ref and base_ref.strip():
        candidates = [base_ref.strip()]
    else:
        candidates = ["main", "origin/main", "master", "HEAD"]
    for candidate in candidates:
        try:
            proc = _run_git(repo_root, ["rev-parse", "--verify", "--quiet", candidate])
            if proc.returncode == 0:
                return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _is_commit_merged_into(repo_root: Path, commit_or_ref: str, base_ref: str) -> bool:
    if not commit_or_ref or not base_ref:
        return False
    try:
        proc = _run_git(repo_root, ["merge-base", "--is-ancestor", commit_or_ref, base_ref])
        if proc.returncode == 0:
            return True
        cherry = _run_git(repo_root, ["cherry", base_ref, commit_or_ref])
        if cherry.returncode == 0:
            lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
            if lines and all(ln.startswith("-") for ln in lines):
                return True
        base_tree = _run_git(repo_root, ["rev-parse", f"{base_ref}^{{tree}}"])
        if base_tree.returncode == 0 and base_tree.stdout.strip():
            mt = _run_git(repo_root, ["merge-tree", "--write-tree", base_ref, commit_or_ref])
            if mt.returncode == 0:
                first_line = next((ln.strip() for ln in mt.stdout.splitlines() if ln.strip()), "")
                if first_line and first_line == base_tree.stdout.strip():
                    return True
        return False
    except (OSError, subprocess.SubprocessError):
        return False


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
    base_ref: str | None = None,
) -> tuple[list[FaultFinding], list[RepairAction], list[SafetySkip]]:
    """Prune missing/prunable worktree metadata, remove provably orphaned or stale merged release worktrees,
    and delete already-merged local branches with ``git branch -d``.

    NEVER deletes:
    - the primary worktree
    - a locked worktree (``git worktree lock``)
    - a worktree or branch referenced by a live shift card
    - a worktree with uncommitted user changes
    - ``main`` / ``master`` or branches still checked out in a remaining worktree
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
    ops_dir = repo_root / ".ops"
    live_refs, dead_refs = _collect_shift_card_worktree_refs(ops_dir)
    live_branch_refs = _collect_shift_card_branch_refs(ops_dir)
    effective_base = _resolve_base_ref(repo_root, base_ref)

    remaining_checked_out_branches: set[str] = set()
    primary_branch = _strip_refs_heads(str(entries[0].get("branch") or ""))
    if primary_branch:
        remaining_checked_out_branches.add(primary_branch)

    needs_prune = False
    for idx, entry in enumerate(entries):
        if idx == 0:
            continue
        raw_path = str(entry["path"])
        norm_wt = _norm_path(raw_path)
        if norm_wt == primary_norm:
            continue
        wt_path = Path(raw_path)
        branch_short = _strip_refs_heads(str(entry.get("branch") or ""))
        head_sha = str(entry.get("head") or "").strip()

        if entry.get("locked"):
            if branch_short:
                remaining_checked_out_branches.add(branch_short)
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
            if branch_short:
                remaining_checked_out_branches.add(branch_short)
            skips.append(
                SafetySkip(
                    category="worktree",
                    code="worktree_live_shift_protected",
                    path=raw_path,
                    reason="Worktree is referenced by a live shift card; preserved.",
                )
            )
            continue

        if _has_active_owner_or_lock(wt_path):
            if branch_short:
                remaining_checked_out_branches.add(branch_short)
            skips.append(
                SafetySkip(
                    category="worktree",
                    code="worktree_leased_protected",
                    path=raw_path,
                    reason="Worktree has an active owner or lock marker; preserved.",
                )
            )
            continue

        is_prunable = bool(entry.get("prunable")) or (not wt_path.exists())
        if is_prunable:
            if dry_run and branch_short:
                remaining_checked_out_branches.add(branch_short)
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
            if branch_short:
                remaining_checked_out_branches.add(branch_short)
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
                    needs_prune = True
                else:
                    if branch_short:
                        remaining_checked_out_branches.add(branch_short)
                    skips.append(
                        SafetySkip(
                            category="worktree",
                            code="worktree_remove_failed",
                            path=raw_path,
                            reason=f"git worktree remove failed: {(rm_proc.stderr or rm_proc.stdout).strip()}",
                        )
                    )
                    continue
            elif branch_short:
                remaining_checked_out_branches.add(branch_short)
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
        elif (
            _is_release_worktree(branch_short, wt_path)
            and branch_short not in {"main", "master"}
            and effective_base is not None
            and branch_short not in live_branch_refs
            and _is_commit_merged_into(repo_root, branch_short or head_sha, effective_base)
        ):
            detail = f"Clean linked release worktree merged into {effective_base}."
            findings.append(
                FaultFinding(
                    category="worktree",
                    code="stale_merged_release_worktree",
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
                    needs_prune = True
                else:
                    if branch_short:
                        remaining_checked_out_branches.add(branch_short)
                    skips.append(
                        SafetySkip(
                            category="worktree",
                            code="worktree_remove_failed",
                            path=raw_path,
                            reason=f"git worktree remove failed: {(rm_proc.stderr or rm_proc.stdout).strip()}",
                        )
                    )
                    continue
            elif branch_short:
                remaining_checked_out_branches.add(branch_short)
            repairs.append(
                RepairAction(
                    category="worktree",
                    code="stale_merged_release_worktree",
                    path=raw_path,
                    action="git_worktree_remove",
                    detail=detail,
                    applied=applied,
                )
            )
        elif (
            branch_short
            and branch_short not in {"main", "master"}
            and not entry.get("detached")
            and effective_base is not None
            and branch_short not in live_branch_refs
            and _is_commit_merged_into(repo_root, head_sha or branch_short, effective_base)
        ):
            detail = f"Clean linked worktree merged into {effective_base}."
            findings.append(
                FaultFinding(
                    category="worktree",
                    code="stale_merged_worktree",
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
                    needs_prune = True
                else:
                    if branch_short:
                        remaining_checked_out_branches.add(branch_short)
                    skips.append(
                        SafetySkip(
                            category="worktree",
                            code="worktree_remove_failed",
                            path=raw_path,
                            reason=f"git worktree remove failed: {(rm_proc.stderr or rm_proc.stdout).strip()}",
                        )
                    )
                    continue
            elif branch_short:
                remaining_checked_out_branches.add(branch_short)
            repairs.append(
                RepairAction(
                    category="worktree",
                    code="stale_merged_worktree",
                    path=raw_path,
                    action="git_worktree_remove",
                    detail=detail,
                    applied=applied,
                )
            )
        else:
            if branch_short:
                remaining_checked_out_branches.add(branch_short)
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

    if effective_base is not None:
        merged_proc = _run_git(
            repo_root,
            ["branch", "--merged", effective_base, "--format=%(refname:short)"],
        )
        if merged_proc.returncode == 0:
            for raw_branch in merged_proc.stdout.splitlines():
                branch = raw_branch.strip()
                if not branch:
                    continue
                if branch in {"main", "master"}:
                    skips.append(
                        SafetySkip(
                            category="branch",
                            code="branch_protected",
                            path=branch,
                            reason=f"Protected branch '{branch}' preserved.",
                        )
                    )
                    continue
                if branch in remaining_checked_out_branches:
                    skips.append(
                        SafetySkip(
                            category="branch",
                            code="branch_checked_out_protected",
                            path=branch,
                            reason=f"Branch '{branch}' is checked out in a remaining worktree; preserved.",
                        )
                    )
                    continue
                if branch in live_branch_refs:
                    skips.append(
                        SafetySkip(
                            category="branch",
                            code="branch_live_shift_protected",
                            path=branch,
                            reason=f"Branch '{branch}' is referenced by a live shift card; preserved.",
                        )
                    )
                    continue
                detail = f"Local branch '{branch}' is already merged into {effective_base}."
                findings.append(
                    FaultFinding(
                        category="branch",
                        code="merged_local_branch",
                        path=branch,
                        detail=detail,
                        severity="warn",
                        safe_to_repair=True,
                    )
                )
                applied = False
                if not dry_run:
                    del_proc = _run_git(repo_root, ["branch", "-d", branch])
                    if del_proc.returncode == 0:
                        applied = True
                    else:
                        skips.append(
                            SafetySkip(
                                category="branch",
                                code="branch_delete_failed",
                                path=branch,
                                reason=f"git branch -d failed: {(del_proc.stderr or del_proc.stdout).strip()}",
                            )
                        )
                        continue
                repairs.append(
                    RepairAction(
                        category="branch",
                        code="merged_local_branch",
                        path=branch,
                        action="git_branch_delete",
                        detail=detail,
                        applied=applied,
                    )
                )

    return findings, repairs, skips
