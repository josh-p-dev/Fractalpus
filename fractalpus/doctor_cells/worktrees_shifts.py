"""Doctor cell: orphaned shift cards, stale merged worktrees, and train hygiene checks.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
from pathlib import Path
from typing import Any

from ._common import (
    DEFAULT_WORKTREE_ALERT_THRESHOLD,
    _load_disk_cache,
    _make_check,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    _save_disk_cache,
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


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _run_git_safe(
    args: list[str],
    *,
    cwd: Path,
    timeout: float = 15.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=124,
            stdout="",
            stderr=f"git timed out after {timeout}s",
        )
    except OSError as exc:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=127,
            stdout="",
            stderr=f"git execution failed: {exc}",
        )


def _resolve_base_ref(repo_root: Path, base_ref: str | None = None) -> str:
    if base_ref:
        return str(base_ref)
    for candidate in ("origin/main", "main"):
        proc = _run_git_safe(["rev-parse", "--verify", candidate], cwd=repo_root, timeout=5.0)
        if proc.returncode == 0 and proc.stdout.strip():
            return candidate
    return "main"


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                entries.append(current)
                current = {}
            current["path"] = line[len("worktree ") :].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            current["branch"] = line[len("branch ") :].strip().removeprefix("refs/heads/")
        elif line == "detached":
            current["detached"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
    if current:
        entries.append(current)
    return entries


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


def _is_commit_merged_into(repo_root: Path, commit_or_ref: str, base_ref: str) -> bool:
    if not commit_or_ref or not base_ref:
        return False
    anc = _run_git_safe(["merge-base", "--is-ancestor", commit_or_ref, base_ref], cwd=repo_root)
    if anc.returncode == 0:
        return True
    cherry = _run_git_safe(["cherry", base_ref, commit_or_ref], cwd=repo_root)
    if cherry.returncode == 0:
        lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
        if lines and all(ln.startswith("-") for ln in lines):
            return True
    base_tree = _run_git_safe(["rev-parse", f"{base_ref}^{{tree}}"], cwd=repo_root)
    if base_tree.returncode == 0 and base_tree.stdout.strip():
        mt = _run_git_safe(["merge-tree", "--write-tree", base_ref, commit_or_ref], cwd=repo_root)
        if mt.returncode == 0:
            first_line = next((ln.strip() for ln in mt.stdout.splitlines() if ln.strip()), "")
            if first_line and first_line == base_tree.stdout.strip():
                return True
    return False


def _collect_active_shift_bindings(repo_root: Path) -> tuple[set[str], set[str]]:
    """Return ``(active_worktree_paths, active_branches)`` from shift cards (stdlib-only)."""
    active_paths: set[str] = set()
    active_branches: set[str] = set()
    active_statuses = {"active", "running", "in_progress", "in-progress", "open"}
    for shifts_dir in (
        repo_root / ".ops" / "shifts",
        repo_root.parent / f"{repo_root.name}-ops" / "shifts",
    ):
        if not shifts_dir.is_dir():
            continue
        for p in shifts_dir.rglob("*.json"):
            if not p.is_file() or "quarantine" in p.parts:
                continue
            obj, err = _read_json(p)
            if err or not isinstance(obj, dict):
                continue
            if obj.get("retired") is True:
                continue
            status = str(obj.get("status") or "").strip().lower()
            if obj.get("active") is not True and status not in active_statuses:
                continue
            for key in ("worktree", "worktree_path", "workspace_root"):
                wt_val = obj.get(key)
                if isinstance(wt_val, str) and wt_val.strip():
                    active_paths.add(_norm_path(wt_val.strip()))
            for key in ("branch", "branch_name", "git_branch"):
                br_val = obj.get(key)
                if isinstance(br_val, str) and br_val.strip():
                    short = br_val.strip().removeprefix("refs/heads/").lower()
                    if short:
                        active_branches.add(short)
    return active_paths, active_branches


def reap_stale_worktrees(
    repo_root: Path | str,
    *,
    base_ref: str | None = None,
    dry_run: bool = False,
    cwd: Path | str | None = None,
) -> dict[str, Any]:
    """Safely reap clean, merged, unlocked linked git worktrees.

    Fail-closed: never removes the primary checkout, locked/detached worktrees,
    active owner/lock worktrees, the current working directory (or its parent),
    dirty worktrees, or unmerged worktrees. Never uses ``--force`` or ``rm -rf``.
    """
    root = Path(repo_root).expanduser().resolve()
    resolved_base = _resolve_base_ref(root, base_ref)
    current_dir = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    norm_cwd = _norm_path(current_dir)

    reaped: list[str] = []
    skipped: list[str] = []
    reasons: dict[str, str] = {}
    errors: list[str] = []
    needs_prune = False
    pruned = False

    list_proc = _run_git_safe(["worktree", "list", "--porcelain"], cwd=root)
    if list_proc.returncode != 0:
        detail = (list_proc.stderr or list_proc.stdout or f"exit {list_proc.returncode}").strip()
        errors.append(f"git worktree list failed: {detail}")
        return {
            "repo_root": str(root),
            "base_ref": resolved_base,
            "dry_run": bool(dry_run),
            "reaped": reaped,
            "skipped": skipped,
            "reasons": reasons,
            "pruned": pruned,
            "errors": errors,
        }

    active_shift_paths, active_shift_branches = _collect_active_shift_bindings(root)
    entries = _parse_worktree_porcelain(list_proc.stdout)
    for idx, entry in enumerate(entries):
        wt_path_str = str(entry.get("path") or "").strip()
        if not wt_path_str:
            continue
        wt_path = Path(wt_path_str)
        norm_wt = _norm_path(wt_path)
        branch_short = str(entry.get("branch") or "").strip().lower()

        if idx == 0:
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "primary_checkout"
            continue
        if entry.get("locked"):
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "locked_worktree"
            continue
        if entry.get("detached"):
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "detached_head"
            continue
        if norm_cwd == norm_wt or norm_cwd.startswith(norm_wt + os.sep):
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "current_working_directory"
            continue
        if norm_wt in active_shift_paths or (branch_short and branch_short in active_shift_branches):
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "active_shift_binding"
            continue
        if not wt_path.exists():
            needs_prune = True
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "missing_directory"
            continue
        if _has_active_owner_or_lock(wt_path):
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "active_owner_or_lock"
            continue

        status_proc = _run_git_safe(["status", "--porcelain"], cwd=wt_path)
        if status_proc.returncode != 0:
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "status_check_failed"
            continue
        if status_proc.stdout.strip():
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "dirty_worktree"
            continue

        head = str(entry.get("head") or "").strip()
        if not head:
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "missing_head"
            continue

        if not _is_commit_merged_into(root, head, resolved_base):
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "unmerged_worktree"
            continue

        if dry_run:
            reaped.append(wt_path_str)
            reasons[wt_path_str] = "would_reap"
            continue

        rm_proc = _run_git_safe(["worktree", "remove", wt_path_str], cwd=root)
        if rm_proc.returncode == 0:
            reaped.append(wt_path_str)
            reasons[wt_path_str] = "reaped"
        else:
            detail = (rm_proc.stderr or rm_proc.stdout or f"exit {rm_proc.returncode}").strip()
            errors.append(f"worktree remove failed for {wt_path_str}: {detail}")
            skipped.append(wt_path_str)
            reasons[wt_path_str] = "remove_failed"

    if not dry_run and (needs_prune or reaped):
        prune_proc = _run_git_safe(["worktree", "prune"], cwd=root)
        if prune_proc.returncode == 0:
            pruned = True
        else:
            detail = (prune_proc.stderr or prune_proc.stdout or f"exit {prune_proc.returncode}").strip()
            errors.append(f"git worktree prune failed: {detail}")

    return {
        "repo_root": str(root),
        "base_ref": resolved_base,
        "dry_run": bool(dry_run),
        "reaped": reaped,
        "skipped": skipped,
        "reasons": reasons,
        "pruned": pruned,
        "errors": errors,
    }


def _resolve_git_dirs(repo_root: Path) -> tuple[Path, Path] | None:
    """Resolve ``(git_dir, common_dir)`` purely via filesystem reads (zero subprocesses)."""
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            return dot_git, dot_git
        if dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8").strip()
            if not raw.startswith("gitdir:"):
                return None
            gd_text = raw[len("gitdir:") :].strip()
            git_dir = Path(gd_text)
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                cd_text = commondir_file.read_text(encoding="utf-8").strip()
                common_dir = Path(cd_text)
                if not common_dir.is_absolute():
                    common_dir = (git_dir / common_dir).resolve()
            else:
                common_dir = git_dir
            return git_dir, common_dir
    except OSError:
        return None
    return None


def _dir_stat_sig(path: Path) -> list[int] | None:
    try:
        st = path.stat()
        return [st.st_mtime_ns, st.st_size]
    except OSError:
        return None


def _worktree_cache_signature(repo_root: Path) -> dict[str, Any] | None:
    """Compute a fast filesystem signature over ``.git/worktrees``, ``refs/heads``, and ``packed-refs``."""
    dirs = _resolve_git_dirs(repo_root)
    if dirs is None:
        return None
    git_dir, common_dir = dirs

    wt_dir = common_dir / "worktrees"
    wt_entries: list[list[Any]] = []
    wt_dir_sig = _dir_stat_sig(wt_dir)
    if wt_dir_sig is not None:
        try:
            with os.scandir(wt_dir) as entries:
                for entry in entries:
                    try:
                        head_sig = _dir_stat_sig(Path(entry.path) / "HEAD")
                        wt_entries.append([entry.name, head_sig])
                    except OSError:
                        wt_entries.append([entry.name, None])
        except OSError:
            return None
        wt_entries.sort(key=lambda item: item[0])

    refs_heads_dir = common_dir / "refs" / "heads"
    refs_dir_sig = _dir_stat_sig(refs_heads_dir)
    refs_entries: list[list[Any]] = []
    if refs_dir_sig is not None:
        try:
            for dirpath, dirnames, filenames in os.walk(refs_heads_dir):
                dirnames.sort()
                filenames.sort()
                cur = Path(dirpath)
                rel_dir = str(cur.relative_to(refs_heads_dir))
                refs_entries.append([f"d:{rel_dir}", _dir_stat_sig(cur)])
                for fn in filenames:
                    fp = cur / fn
                    rel_file = str(fp.relative_to(refs_heads_dir))
                    refs_entries.append([f"f:{rel_file}", _dir_stat_sig(fp)])
        except OSError:
            return None

    return {
        "common_dir": os.path.normcase(str(common_dir)),
        "head": _dir_stat_sig(git_dir / "HEAD"),
        "packed_refs": _dir_stat_sig(common_dir / "packed-refs"),
        "wt_dir": wt_dir_sig,
        "wt_entries": wt_entries,
        "refs_dir": refs_dir_sig,
        "refs_entries": refs_entries,
    }


def _check_worktree_stale_merged(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "worktree.stale_merged"
    if ctx["apply_fix"]:
        report = reap_stale_worktrees(repo_root, dry_run=bool(ctx.get("dry_run", False)))
        has_errors = bool(report.get("errors"))
        return _make_check(
            cid,
            severity="WARN",
            status="warn" if has_errors else "fixed",
            fixable=True,
            fixed=not has_errors and not report.get("dry_run", False),
            symptom=(
                f"Safe worktree reaper completed: reaped={len(report['reaped'])}, "
                f"skipped={len(report['skipped'])}, errors={len(report['errors'])}."
            ),
            evidence=report,
        )

    is_single = bool(ctx.get("single_check"))
    is_fast = bool(ctx.get("fast_default_run")) and not is_single
    cache_name = (
        "worktree_stale_merged_"
        + hashlib.sha256(os.fsencode(_norm_path(repo_root))).hexdigest()
    )
    sig = _worktree_cache_signature(repo_root) if is_fast else None
    if is_fast and sig is not None:
        cached = _load_disk_cache(cache_name)
        if (
            cached.get("sig") == sig
            and isinstance(cached.get("linked_count"), int)
            and not isinstance(cached.get("linked_count"), bool)
            and isinstance(cached.get("worktree_ops_available"), bool)
        ):
            linked_count = cached["linked_count"]
            wt_ops_avail = cached["worktree_ops_available"]
            ev_hit: dict[str, Any] = {
                "linked_worktrees": linked_count,
                "worktree_ops_available": wt_ops_avail,
                "cache_hit": True,
            }
            if not wt_ops_avail:
                ev_hit["fallback"] = True
            if linked_count > DEFAULT_WORKTREE_ALERT_THRESHOLD:
                return _make_check(
                    cid,
                    severity="WARN",
                    status="warn",
                    fixable=wt_ops_avail,
                    symptom=f"High linked worktree count ({linked_count} > {DEFAULT_WORKTREE_ALERT_THRESHOLD}).",
                    root_cause="Accumulated linked worktrees.",
                    evidence=ev_hit,
                    remediation=(
                        "fractalpus doctor --fix --check worktree.stale_merged"
                        if wt_ops_avail
                        else "git worktree prune"
                    ),
                )
            return _make_check(
                cid,
                severity="WARN",
                status="ok",
                symptom=f"Linked worktree count healthy ({linked_count}).",
                evidence=ev_hit,
            )

    # Check availability without executing worktree_ops on cold miss unless needed.
    wt_ops_avail = importlib.util.find_spec("fractalpus.worktree_ops") is not None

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
            if is_fast and sig is not None:
                save_sig = _worktree_cache_signature(repo_root)
                if save_sig is not None:
                    _save_disk_cache(
                        cache_name,
                        {
                            "sig": save_sig,
                            "linked_count": linked_count,
                            "worktree_ops_available": wt_ops_avail,
                        },
                    )
    except (OSError, subprocess.SubprocessError):
        return _make_check(
            cid,
            severity="WARN",
            status="ok",
            symptom="worktree_ops unavailable and git worktree query skipped.",
            evidence={"worktree_ops_available": wt_ops_avail, "cache_hit": False},
        )

    ev: dict[str, Any] = {
        "linked_worktrees": linked_count,
        "worktree_ops_available": wt_ops_avail,
        "cache_hit": False,
    }
    if not wt_ops_avail:
        ev["fallback"] = True

    if linked_count > DEFAULT_WORKTREE_ALERT_THRESHOLD:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=wt_ops_avail,
            symptom=f"High linked worktree count ({linked_count} > {DEFAULT_WORKTREE_ALERT_THRESHOLD}).",
            root_cause="Accumulated linked worktrees.",
            evidence=ev,
            remediation="fractalpus doctor --fix --check worktree.stale_merged" if wt_ops_avail else "git worktree prune",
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
