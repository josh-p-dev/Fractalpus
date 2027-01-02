"""Worktree pruning, locking, safety evaluation, disk pressure, and reap helpers.

Extracted from ``fractalpus/worktree_ops.py`` via Strangler-Fig decomposition.
This module imports shared helpers from ``fractalpus.bus_cells.worktree_ops_create``
and has zero imports back to ``fractalpus.worktree_ops``.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.bus_cells.worktree_ops_create import (
    _COOLDOWN_FILENAME,
    _LOCK_FILENAME,
    _NON_RETRYABLE_STDERR_TOKENS,
    _STALE_CORRUPT_LOCK_AGE_S,
    DEFAULT_COOLDOWN_MINUTES,
    DEFAULT_PROTECT_GLOBS,
    DEFAULT_STALE_HOURS,
    EXIT_BAD_ARGS,
    EXIT_ERROR,
    EXIT_OK,
    EXIT_SKIPPED,
    LEGACY_WORKTREE_ROOTS,
    SCHEMA_VERSION,
    _disk_guard,
    _extract_pid_from_file,
    _extract_status_paths,
    _is_disposable_cache_path,
    _is_pid_alive,
    _is_reparse_or_symlink,
    _is_strictly_under,
    _is_under_root,
    _kill_switch_active,
    _load_bindings,
    _norm_path,
    _parse_worktree_porcelain,
    _resolve_git_common_dir,
    _resolve_remote_ref,
    _run_git,
    _utc_now_iso,
    classify_lockfile_s0,
    classify_worktree_root_kind,
    guard_worktree_smartscripts_junction,
    parse_porcelain_s0,
    resolve_canonical_worktree_root,
)


def _is_dirty_entry(entry: dict[str, Any]) -> bool:
    code = str(entry.get("reason_code", "") or "").lower()
    reason = str(entry.get("reason", "") or "").lower()
    return "dirty" in code or "dirty" in reason


def _filter_stale_only(result: dict[str, Any]) -> dict[str, Any]:
    filtered = dict(result)
    skipped = result.get("skipped", [])
    if isinstance(skipped, list):
        filtered["skipped"] = [
            item
            for item in skipped
            if not (isinstance(item, dict) and _is_dirty_entry(item))
        ]
    return filtered


def _format_stale_only(result: dict[str, Any]) -> str:
    dry_run = bool(result.get("dry_run", True))
    mode = "DRY-RUN" if dry_run else "GC"
    if dry_run and "candidates" in result:
        raw_removable = result.get("candidates", [])
    else:
        raw_removable = result.get("removed", [])
    removable_paths: list[str] = []
    for item in raw_removable or []:
        if isinstance(item, dict):
            removable_paths.append(str(item.get("path", "")))
        else:
            removable_paths.append(str(item))
    filtered = _filter_stale_only(result)
    stale_items = filtered.get("skipped", []) or []
    lines = [f"[{mode}] removable={len(removable_paths)} stale={len(stale_items)}"]
    for path in removable_paths:
        lines.append(f"  removable: {path}")
    for item in stale_items:
        if isinstance(item, dict):
            path = str(item.get("path", ""))
            reason = str(item.get("reason") or item.get("reason_code") or "stale")
            lines.append(f"  stale: {path} ({reason})")
        else:
            lines.append(f"  stale: {item}")
    return "\n".join(lines)


def _build_summary_payload(result: dict[str, Any]) -> dict[str, Any]:
    dry_run = bool(result.get("dry_run", True))
    mode = "DRY-RUN" if dry_run else "GC"
    if dry_run and "candidates" in result:
        clean_count = len(result.get("candidates", []) or [])
    else:
        clean_count = len(result.get("removed", []) or [])
    skipped = result.get("skipped", []) or []
    dirty_count = 0
    stale_count = 0
    for item in skipped:
        if isinstance(item, dict) and _is_dirty_entry(item):
            dirty_count += 1
        else:
            stale_count += 1
    errors_val = result.get("errors", [])
    error_count = len(errors_val) if isinstance(errors_val, list) else int(errors_val or 0)
    return {
        "mode": mode,
        "ok": bool(result.get("ok", False)),
        "clean": clean_count,
        "stale": stale_count,
        "dirty": dirty_count,
        "reclaimable": clean_count,
        "errors": error_count,
    }


def _format_summary(result: dict[str, Any]) -> str:
    payload = _build_summary_payload(result)
    return (
        f"[{payload['mode']}] clean={payload['clean']} stale={payload['stale']} "
        f"dirty={payload['dirty']} reclaimable={payload['reclaimable']} "
        f"errors={payload['errors']}"
    )


format_summary = _format_summary


def _is_commit_merged_into(repo_path: Path, head: str, base_ref: str) -> bool:
    if not head or not base_ref:
        return False
    anc = _run_git(["merge-base", "--is-ancestor", head, base_ref], cwd=repo_path)
    if anc.returncode == 0:
        return True
    cherry = _run_git(["cherry", base_ref, head], cwd=repo_path)
    if cherry.returncode == 0:
        lines = [ln.strip() for ln in cherry.stdout.splitlines() if ln.strip()]
        if lines and all(ln.startswith("-") for ln in lines):
            return True
    base_tree = _run_git(["rev-parse", f"{base_ref}^{{tree}}"], cwd=repo_path)
    if base_tree.returncode == 0 and base_tree.stdout.strip():
        mt = _run_git(["merge-tree", "--write-tree", base_ref, head], cwd=repo_path)
        if mt.returncode == 0:
            first_line = next((ln.strip() for ln in mt.stdout.splitlines() if ln.strip()), "")
            if first_line and first_line == base_tree.stdout.strip():
                return True
    return False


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


def _has_live_pid_in_ops(wt_path: Path) -> int | None:
    ops_dir = wt_path / ".ops"
    if not ops_dir.is_dir():
        return None
    for root, _dirs, files in os.walk(ops_dir):
        for fname in files:
            low = fname.lower()
            if not low.endswith((".pid", ".lock")):
                continue
            pid = _extract_pid_from_file(Path(root) / fname)
            if pid is not None and _is_pid_alive(pid):
                return pid
    return None


def _worktree_age_hours(wt_path: Path, now_epoch: float) -> float | None:
    mtimes: list[float] = []
    for candidate in (wt_path, wt_path / ".git"):
        try:
            st = os.stat(candidate)
            mtimes.append(st.st_mtime)
        except OSError:
            continue
    if not mtimes:
        return None
    newest = max(mtimes)
    return max(0.0, (now_epoch - newest) / 3600.0)


def _matches_protect_glob(
    wt_path: Path, branch: str | None, patterns: tuple[str, ...]
) -> str | None:
    name_l = wt_path.name.lower()
    posix_l = wt_path.as_posix().lower()
    branch_l = (branch or "").lower()
    for pat in patterns:
        pat_l = pat.lower()
        if fnmatch.fnmatch(name_l, pat_l) or fnmatch.fnmatch(posix_l, pat_l):
            return pat
        if branch_l and fnmatch.fnmatch(branch_l, pat_l):
            return pat
    return None


def _acquire_lock(lock_path: Path) -> tuple[bool, str]:
    payload = json.dumps(
        {
            "pid": os.getpid(),
            "timestamp_utc": _utc_now_iso(),
            "epoch": time.time(),
            "host": socket.gethostname(),
        },
        sort_keys=True,
    )
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        try:
            fd = os.open(os.fspath(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if attempt >= 1:
                return False, "skipped_locked"
            stale = False
            try:
                raw = lock_path.read_text(encoding="utf-8", errors="replace")
                data = json.loads(raw)
                pid = int(data.get("pid", 0))
                age = max(0.0, time.time() - os.stat(lock_path).st_mtime)
                lf_state = classify_lockfile_s0(
                    exists=True,
                    corrupt=False,
                    pid=pid,
                    pid_alive=(pid > 0 and _is_pid_alive(pid)),
                    age_seconds=age,
                    stale_threshold_seconds=_STALE_CORRUPT_LOCK_AGE_S,
                )
                stale = bool(lf_state["stale"])
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                try:
                    age = max(0.0, time.time() - os.stat(lock_path).st_mtime)
                    lf_state = classify_lockfile_s0(
                        exists=True,
                        corrupt=True,
                        pid=0,
                        pid_alive=False,
                        age_seconds=age,
                        stale_threshold_seconds=_STALE_CORRUPT_LOCK_AGE_S,
                    )
                    stale = bool(lf_state["stale"])
                except OSError:
                    stale = False
            if not stale:
                return False, "skipped_locked"
            try:
                lock_path.unlink()
            except OSError:
                return False, "skipped_locked"
            continue
        except OSError:
            return False, "lock_error"
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
        except OSError:
            return False, "lock_error"
        return True, "stale_recovered" if attempt == 1 else "acquired"
    return False, "skipped_locked"


def _release_lock(lock_path: Path) -> None:
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw)
        if int(data.get("pid", -1)) == os.getpid():
            lock_path.unlink()
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return


def _check_cooldown(cooldown_path: Path, cooldown_minutes: int, now_epoch: float) -> bool:
    if cooldown_minutes <= 0 or not cooldown_path.is_file():
        return False
    try:
        data = json.loads(cooldown_path.read_text(encoding="utf-8"))
        last_epoch = float(data.get("last_apply_epoch", 0.0))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return False
    return (now_epoch - last_epoch) < (cooldown_minutes * 60.0)


def _write_cooldown(cooldown_path: Path, now_epoch: float) -> None:
    cooldown_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"last_apply_epoch": now_epoch, "timestamp_utc": _utc_now_iso()},
        sort_keys=True,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".wt-gc-cooldown-", dir=os.fspath(cooldown_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, cooldown_path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _evaluate_worktree_safety(
    rec: dict[str, Any],
    *,
    idx: int,
    all_records: list[dict[str, Any]],
    repo_path: Path,
    remote_ref: str | None,
    protect_patterns: tuple[str, ...],
    bindings: dict[str, Any],
    dry_run: bool,
    skip_pid_probe: bool,
    cwd_path: Path,
) -> tuple[str | None, str | None]:
    wt_raw = str(rec.get("path", ""))
    wt_path = Path(wt_raw)
    wt_norm = _norm_path(wt_path)
    repo_norm = _norm_path(repo_path)
    branch = rec.get("branch")
    head = str(rec.get("head") or "")
    detached = bool(rec.get("detached"))

    if idx == 0 or wt_norm == repo_norm:
        return "protected_main", "primary repository worktree"
    if rec.get("bare"):
        return "bare_repo", "bare repository entry"
    if rec.get("locked"):
        return "worktree_locked", str(rec.get("locked_reason") or "worktree is locked")
    if _is_reparse_or_symlink(wt_path):
        return "symlink_or_reparse", "worktree path is a symlink or reparse point"
    ss_guard = guard_worktree_smartscripts_junction(wt_path, unlink=False)
    if not ss_guard["safe"]:
        return "smartscripts_junction", ss_guard["reason"]
    if _is_under_root(cwd_path, wt_path):
        return "protected_cwd", "current working directory is inside worktree"

    for other in all_records:
        other_path = str(other.get("path", ""))
        if not other_path:
            continue
        if _is_strictly_under(other_path, wt_path):
            return "nested_worktree", f"nested worktree present: {other_path}"

    if not dry_run and bindings.get("corrupt_errors"):
        return "corrupt_binding_metadata", bindings["corrupt_errors"][0]

    matched_glob = _matches_protect_glob(wt_path, branch, protect_patterns)
    if matched_glob is not None:
        return "protected_glob", f"matched protect glob '{matched_glob}'"

    if wt_norm in bindings.get("manifest_paths", set()):
        return "active_manifest_binding", "protected by active manifest binding"
    if branch and branch.lower() in bindings.get("manifest_branches", set()):
        return "active_manifest_binding", f"branch '{branch}' protected by manifest binding"

    if wt_norm in bindings.get("shift_paths", set()):
        return "active_shift_binding", "protected by active shift card binding"
    if branch and branch.lower() in bindings.get("shift_branches", set()):
        return "active_shift_binding", f"branch '{branch}' protected by shift card binding"

    if not wt_path.exists():
        return "missing_path", "worktree directory does not exist on disk"

    if _has_active_owner_or_lock(wt_path):
        return "active_owner_or_lock", "worktree has an active owner or lock marker"

    if not skip_pid_probe:
        live_pid = _has_live_pid_in_ops(wt_path)
        if live_pid is not None:
            return "live_pid_active", f"active PID {live_pid} detected in .ops"

    status_proc = _run_git(
        ["status", "--porcelain=v1", "-uall", "--ignored=matching"],
        cwd=wt_path,
    )
    if status_proc.returncode != 0:
        return "git_status_failed", status_proc.stderr.strip() or "git status failed"
    porcelain_summary = parse_porcelain_s0(status_proc.stdout, repo_root=repo_path)
    if porcelain_summary["dirty"]:
        for line in status_proc.stdout.splitlines():
            if not line or line.startswith("!! "):
                continue
            return "dirty_tree", f"worktree has uncommitted or untracked changes: {line.strip()}"
        return "dirty_tree", "worktree has uncommitted or untracked changes"
    for line in status_proc.stdout.splitlines():
        if not line or not line.startswith("!! "):
            continue
        paths = _extract_status_paths(line)
        if paths and all(_is_disposable_cache_path(p) for p in paths):
            continue
        return "dirty_tree", f"non-disposable ignored file: {line[3:].strip()}"

    if not remote_ref:
        return "base_ref_missing", "remote-tracking base_ref not found"

    if detached:
        if not head:
            return "detached_unique_sha", "detached worktree has no HEAD commit"
        contains = _run_git(["branch", "-r", "--contains", head], cwd=repo_path)
        has_remote_contains = contains.returncode == 0 and bool(contains.stdout.strip())
        # In local-only repos (no remote tracking branch), accept only if
        # HEAD is provably merged into the resolved base_ref.
        if not has_remote_contains and (
            "/" in remote_ref or not _is_commit_merged_into(repo_path, head, remote_ref)
        ):
            return (
                "detached_unique_sha",
                f"detached HEAD {head[:12]} not reachable from any remote branch",
            )
        anc = _run_git(["merge-base", "--is-ancestor", head, remote_ref], cwd=repo_path)
        if anc.returncode != 0:
            return "unmerged", f"detached HEAD {head[:12]} is not an ancestor of {remote_ref}"
    else:
        upstream_proc = _run_git(["rev-parse", "--abbrev-ref", "@{u}"], cwd=wt_path)
        has_upstream = upstream_proc.returncode == 0 and bool(upstream_proc.stdout.strip())
        if has_upstream:
            ahead_proc = _run_git(["rev-list", "--count", "@{u}..HEAD"], cwd=wt_path)
            if ahead_proc.returncode == 0:
                try:
                    ahead = int(ahead_proc.stdout.strip())
                except ValueError:
                    ahead = 1
                if ahead > 0:
                    return "unpushed_commits", f"{ahead} unpushed commit(s) ahead of upstream"
            else:
                return "unpushed_commits", "failed to compute commits ahead of upstream"

        if head:
            if not _is_commit_merged_into(repo_path, head, remote_ref):
                if not has_upstream:
                    return "unpushed_commits", f"branch has no upstream and is not merged into {remote_ref}"
                return "unmerged", f"HEAD {head[:12]} is not an ancestor of {remote_ref}"
        else:
            return "unmerged", "worktree has no HEAD commit"

    return None, None


def _execute_git_worktree_remove(
    repo_path: Path,
    wt_path: Path,
    *,
    max_retries: int,
    base_backoff_s: float,
) -> tuple[bool, int, str]:
    retries = max(1, int(max_retries))
    last_err = ""
    for attempt in range(1, retries + 1):
        proc = _run_git(["worktree", "remove", os.fspath(wt_path)], cwd=repo_path)
        if proc.returncode == 0:
            return True, attempt, ""
        last_err = (proc.stderr or proc.stdout or "").strip()
        low_err = last_err.lower()
        if any(tok in low_err for tok in _NON_RETRYABLE_STDERR_TOKENS):
            return False, attempt, last_err
        if attempt < retries and base_backoff_s > 0:
            time.sleep(base_backoff_s * (2 ** (attempt - 1)))
    return False, retries, last_err


def _make_skipped_entry(
    rec: dict[str, Any],
    reason_code: str,
    reason: str,
    *,
    root_kind: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "path": str(rec.get("path", "")),
        "branch": rec.get("branch"),
        "head": str(rec.get("head") or ""),
        "detached": bool(rec.get("detached")),
        "reason_code": reason_code,
        "reason": reason,
    }
    if root_kind is not None:
        entry["root_kind"] = root_kind
    return entry


def remove_worktree_safe(
    path: str | Path,
    *,
    repo: str | Path | None = None,
    repo_root: str | Path | None = None,
    base_ref: str = "origin/main",
    dry_run: bool = True,
    max_retries: int = 4,
    base_backoff_s: float = 0.25,
    prune: bool = False,
    protect_globs: list[str] | tuple[str, ...] | None = None,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
    skip_pid_probe: bool = False,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Safely remove a single registered git worktree after passing all safety checks."""
    ks_active = _kill_switch_active()
    effective_dry_run = True if ks_active else bool(dry_run)
    target_path = Path(path)
    repo_path = Path(repo if repo is not None else (repo_root if repo_root is not None else "."))
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()

    result: dict[str, Any] = {
        "ok": False,
        "path": os.fspath(target_path),
        "removed": False,
        "attempts": 0,
        "pruned": False,
        "reason_code": None,
        "error": None,
        "dry_run": effective_dry_run,
        "kill_switch_active": ks_active,
    }

    if not target_path.exists() and not os.path.lexists(target_path):
        result["reason_code"] = "missing_path"
        result["error"] = "worktree path does not exist on disk"
        return result

    if _is_reparse_or_symlink(target_path):
        result["reason_code"] = "symlink_or_reparse"
        result["error"] = "worktree path is a symlink or reparse point"
        return result

    ss_guard = guard_worktree_smartscripts_junction(target_path, unlink=False)
    if not ss_guard["safe"]:
        result["reason_code"] = "smartscripts_junction"
        result["error"] = ss_guard["reason"]
        return result

    list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if list_proc.returncode != 0:
        result["reason_code"] = "git_worktree_list_failed"
        result["error"] = list_proc.stderr.strip() or "git worktree list failed"
        return result

    records = _parse_worktree_porcelain(list_proc.stdout)
    target_norm = _norm_path(target_path)
    match_idx: int | None = None
    match_rec: dict[str, Any] | None = None
    for idx, rec in enumerate(records):
        if _norm_path(rec.get("path", "")) == target_norm:
            match_idx = idx
            match_rec = rec
            break

    if match_idx is None or match_rec is None or match_idx == 0:
        result["reason_code"] = (
            "protected_main" if match_idx == 0 else "unregistered_worktree"
        )
        result["error"] = (
            "cannot remove primary repository worktree"
            if match_idx == 0
            else "path is not a registered non-main git worktree"
        )
        return result

    bindings = _load_bindings(repo_path, manifests=manifests, shifts_dirs=shifts_dirs)
    if bindings.get("explicit_manifest_error"):
        result["reason_code"] = "corrupt_binding_metadata"
        result["error"] = bindings["explicit_manifest_error"]
        return result

    remote_ref = _resolve_remote_ref(repo_path, base_ref)
    protect_patterns = tuple(DEFAULT_PROTECT_GLOBS) + tuple(protect_globs or ())
    reason_code, reason = _evaluate_worktree_safety(
        match_rec,
        idx=match_idx,
        all_records=records,
        repo_path=repo_path,
        remote_ref=remote_ref,
        protect_patterns=protect_patterns,
        bindings=bindings,
        dry_run=effective_dry_run,
        skip_pid_probe=skip_pid_probe,
        cwd_path=cwd_path,
    )
    if reason_code is not None:
        result["reason_code"] = reason_code
        result["error"] = reason
        return result

    if effective_dry_run:
        result["ok"] = True
        result["reason_code"] = "dry_run_ok"
        return result

    removed, attempts, err = _execute_git_worktree_remove(
        repo_path,
        Path(match_rec["path"]),
        max_retries=max_retries,
        base_backoff_s=base_backoff_s,
    )
    result["attempts"] = attempts
    if not removed:
        result["reason_code"] = "git_worktree_remove_failed"
        result["error"] = err or "git worktree remove failed"
        return result

    result["removed"] = True
    result["ok"] = True
    if prune:
        prune_proc = _run_git(["worktree", "prune"], cwd=repo_path)
        result["pruned"] = prune_proc.returncode == 0
    return result


def gc_worktrees(
    repo: str | Path | None = None,
    *,
    repo_root: str | Path | None = None,
    worktree_root: str | Path | None = None,
    base_ref: str = "origin/main",
    base_branch: str | None = None,
    merged_only: bool = True,
    dry_run: bool = True,
    apply: bool | None = None,
    prune: bool = False,
    stale_hours: float = DEFAULT_STALE_HOURS,
    max_remove: int | None = None,
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
    no_cooldown: bool = False,
    protect_globs: list[str] | tuple[str, ...] | None = None,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
    skip_pid_probe: bool = False,
    fail_on_lock: bool = False,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Scan registered worktrees and dry-run or safely remove eligible stale ones."""
    _ = merged_only  # Fail-closed unmerged protection is always enforced.
    ks_active = _kill_switch_active()
    requested_dry_run = (not apply) if apply is not None else bool(dry_run)
    effective_dry_run = True if ks_active else requested_dry_run
    effective_base_ref = base_branch if base_branch is not None else base_ref
    repo_path = Path(repo if repo is not None else (repo_root if repo_root is not None else "."))
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()
    now_epoch = time.time()

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "repo": os.fspath(repo_path),
        "canonical_worktree_root": os.fspath(resolve_canonical_worktree_root(repo_path)),
        "legacy_worktree_roots": list(LEGACY_WORKTREE_ROOTS),
        "base_ref": effective_base_ref,
        "dry_run": effective_dry_run,
        "kill_switch_active": ks_active,
        "exit_code": EXIT_ERROR,
        "scanned_count": 0,
        "candidate_count": 0,
        "removed_count": 0,
        "skipped_count": 0,
        "pruned": False,
        "candidates": [],
        "skipped": [],
        "removed": [],
        "errors": [],
        "lock_status": "not_acquired",
        "cooldown_status": "not_checked",
        "timestamp_utc": _utc_now_iso(),
        "summary": "",
        "counts": {},
    }

    def _finalize(ok: bool, exit_code: int) -> dict[str, Any]:
        receipt["ok"] = ok
        receipt["exit_code"] = exit_code
        receipt["candidate_count"] = len(receipt["candidates"])
        receipt["removed_count"] = len(receipt["removed"])
        receipt["skipped_count"] = len(receipt["skipped"])
        payload = _build_summary_payload(receipt)
        receipt["counts"] = payload
        receipt["summary"] = _format_summary(receipt)
        return receipt

    if stale_hours < 0:
        receipt["errors"].append("stale_hours must be >= 0")
        return _finalize(False, EXIT_BAD_ARGS)
    if max_remove is not None and max_remove < 0:
        receipt["errors"].append("max_remove must be >= 0")
        return _finalize(False, EXIT_BAD_ARGS)
    if cooldown_minutes < 0:
        receipt["errors"].append("cooldown_minutes must be >= 0")
        return _finalize(False, EXIT_BAD_ARGS)

    bindings = _load_bindings(repo_path, manifests=manifests, shifts_dirs=shifts_dirs)
    if bindings.get("explicit_manifest_error"):
        receipt["errors"].append(bindings["explicit_manifest_error"])
        receipt["skipped"].append(
            {
                "path": os.fspath(repo_path),
                "branch": None,
                "head": "",
                "detached": False,
                "reason_code": "corrupt_binding_metadata",
                "reason": bindings["explicit_manifest_error"],
            }
        )
        return _finalize(False, EXIT_BAD_ARGS)

    common_dir = _resolve_git_common_dir(repo_path)
    lock_path = common_dir / _LOCK_FILENAME
    cooldown_path = common_dir / _COOLDOWN_FILENAME
    lock_held = False

    if not effective_dry_run:
        if not no_cooldown and _check_cooldown(cooldown_path, cooldown_minutes, now_epoch):
            receipt["cooldown_status"] = "skipped_cooldown"
            return _finalize(True, EXIT_SKIPPED)
        receipt["cooldown_status"] = "ok"
        acquired, lock_status = _acquire_lock(lock_path)
        receipt["lock_status"] = lock_status
        if not acquired:
            if fail_on_lock:
                receipt["errors"].append(f"failed to acquire lock: {lock_status}")
                return _finalize(False, EXIT_ERROR)
            return _finalize(True, EXIT_SKIPPED)
        lock_held = True
    else:
        receipt["cooldown_status"] = "dry_run"
        receipt["lock_status"] = "dry_run"

    try:
        list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
        if list_proc.returncode != 0:
            receipt["errors"].append(list_proc.stderr.strip() or "git worktree list failed")
            return _finalize(False, EXIT_ERROR)

        records = _parse_worktree_porcelain(list_proc.stdout)
        remote_ref = _resolve_remote_ref(repo_path, effective_base_ref)
        protect_patterns = tuple(DEFAULT_PROTECT_GLOBS) + tuple(protect_globs or ())
        wt_root_path = Path(worktree_root) if worktree_root is not None else None

        for idx, rec in enumerate(records):
            wt_raw = str(rec.get("path", ""))
            wt_path = Path(wt_raw)
            if wt_root_path is not None and not _is_under_root(wt_path, wt_root_path):
                continue
            receipt["scanned_count"] += 1
            root_kind = classify_worktree_root_kind(wt_raw, repo_path)

            reason_code, reason = _evaluate_worktree_safety(
                rec,
                idx=idx,
                all_records=records,
                repo_path=repo_path,
                remote_ref=remote_ref,
                protect_patterns=protect_patterns,
                bindings=bindings,
                dry_run=effective_dry_run,
                skip_pid_probe=skip_pid_probe,
                cwd_path=cwd_path,
            )
            if reason_code is not None:
                receipt["skipped"].append(
                    _make_skipped_entry(rec, reason_code, reason or reason_code, root_kind=root_kind)
                )
                continue

            if stale_hours > 0:
                age_hours = _worktree_age_hours(wt_path, now_epoch)
                if age_hours is None or age_hours < stale_hours:
                    detail = (
                        "unable to determine worktree age"
                        if age_hours is None
                        else f"age {age_hours:.2f}h < stale_hours {stale_hours:.2f}h"
                    )
                    receipt["skipped"].append(
                        _make_skipped_entry(rec, "not_stale", detail, root_kind=root_kind)
                    )
                    continue

            if effective_dry_run:
                receipt["candidates"].append(
                    {
                        "path": wt_raw,
                        "branch": rec.get("branch"),
                        "head": str(rec.get("head") or ""),
                        "detached": bool(rec.get("detached")),
                        "root_kind": root_kind,
                    }
                )
                continue

            if max_remove is not None and len(receipt["removed"]) >= max_remove:
                receipt["skipped"].append(
                    _make_skipped_entry(
                        rec,
                        "max_remove_cap",
                        f"max_remove cap ({max_remove}) reached",
                        root_kind=root_kind,
                    )
                )
                continue

            removed, _attempts, err = _execute_git_worktree_remove(
                repo_path,
                wt_path,
                max_retries=4,
                base_backoff_s=0.25,
            )
            if removed:
                receipt["removed"].append(wt_raw)
            else:
                receipt["errors"].append(f"failed to remove {wt_raw}: {err}")
                receipt["skipped"].append(
                    _make_skipped_entry(
                        rec,
                        "git_worktree_remove_failed",
                        err or "remove failed",
                        root_kind=root_kind,
                    )
                )

        if prune and not effective_dry_run:
            prune_proc = _run_git(["worktree", "prune"], cwd=repo_path)
            receipt["pruned"] = prune_proc.returncode == 0
            if prune_proc.returncode != 0:
                receipt["errors"].append(prune_proc.stderr.strip() or "git worktree prune failed")

        if not effective_dry_run:
            _write_cooldown(cooldown_path, now_epoch)

        ok = len(receipt["errors"]) == 0
        return _finalize(ok, EXIT_OK if ok else EXIT_ERROR)
    finally:
        if lock_held:
            _release_lock(lock_path)


def _dir_size_bytes_no_symlink(root: Path) -> int:
    total = 0
    if not root.exists() or _is_reparse_or_symlink(root):
        return 0
    if root.is_file():
        try:
            return root.stat(follow_symlinks=False).st_size
        except OSError:
            return 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if _is_reparse_or_symlink(entry.path):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def assess_worktree_disk_pressure(
    repo: str | Path | None = None,
    *,
    worktree_root: str | Path | None = None,
    ops_root: str | Path | None = None,
    warn_gb: float | None = None,
    block_gb: float | None = None,
) -> dict[str, Any]:
    """Assess disk pressure, per-worktree Cargo target bloat, and dry-run ops bloat."""
    repo_path = Path(repo).resolve() if repo is not None else Path.cwd().resolve()
    wt_root_path = Path(worktree_root).resolve() if worktree_root is not None else None

    disk_status: dict[str, Any] = {}
    recommended_cargo_target_dir: dict[str, Any] | None = None
    if _disk_guard is not None:
        repo_check = _disk_guard.check_disk_space(repo_path, warn_gb=warn_gb, block_gb=block_gb)
        disk_status["repo"] = repo_check
        recommended_cargo_target_dir = repo_check.get("recommended_cargo_target_dir")
        if recommended_cargo_target_dir is None:
            recommended_cargo_target_dir = _disk_guard.resolve_shared_cargo_target_dir()
        if wt_root_path is not None and _norm_path(wt_root_path) != _norm_path(repo_path):
            disk_status["worktree_root"] = _disk_guard.check_disk_space(
                wt_root_path, warn_gb=warn_gb, block_gb=block_gb
            )

    wt_dirs: list[Path] = []
    seen_wt: set[str] = set()

    def _add_wt(p: Path) -> None:
        if not p.exists() or not p.is_dir() or _is_reparse_or_symlink(p):
            return
        norm = _norm_path(p)
        if norm in seen_wt:
            return
        seen_wt.add(norm)
        wt_dirs.append(p)

    list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if list_proc.returncode == 0:
        for rec in _parse_worktree_porcelain(list_proc.stdout):
            raw_p = str(rec.get("path") or "").strip()
            if not raw_p:
                continue
            cand = Path(raw_p)
            if wt_root_path is not None and not _is_under_root(cand, wt_root_path):
                continue
            _add_wt(cand)
    if wt_root_path is not None and wt_root_path.is_dir() and not _is_reparse_or_symlink(wt_root_path):
        try:
            for child in sorted(wt_root_path.iterdir()):
                _add_wt(child)
        except OSError:
            pass

    cargo_targets: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    total_cargo_target_bytes = 0

    def _inspect_target(wt_dir: Path, target_dir: Path) -> None:
        nonlocal total_cargo_target_bytes
        if not target_dir.exists() or not target_dir.is_dir() or _is_reparse_or_symlink(target_dir):
            return
        norm_t = _norm_path(target_dir)
        if norm_t in seen_targets:
            return
        seen_targets.add(norm_t)
        size_b = _dir_size_bytes_no_symlink(target_dir)
        total_cargo_target_bytes += size_b
        cargo_targets.append(
            {
                "worktree": os.fspath(wt_dir),
                "target_path": os.fspath(target_dir),
                "size_bytes": size_b,
                "size_gb": round(size_b / (1024**3), 4),
            }
        )

    for wt_dir in wt_dirs:
        _inspect_target(wt_dir, wt_dir / "target")
        crates_dir = wt_dir / "crates"
        if crates_dir.is_dir() and not _is_reparse_or_symlink(crates_dir):
            try:
                for crate_child in sorted(crates_dir.iterdir()):
                    if crate_child.is_dir() and not _is_reparse_or_symlink(crate_child):
                        _inspect_target(wt_dir, crate_child / "target")
            except OSError:
                continue

    resolved_ops_root: Path | None = (
        Path(ops_root).resolve()
        if ops_root is not None
        else (repo_path.parent / f"{repo_path.name}-ops")
    )
    ops_bloat_summary: dict[str, Any] | None = None
    if _disk_guard is not None and resolved_ops_root is not None and resolved_ops_root.is_dir():
        ops_bloat_summary = _disk_guard.audit_and_reap_ops(
            resolved_ops_root,
            apply=False,
            worktree_root=wt_root_path,
            repo_root=repo_path,
        )

    ok = all(
        bool(info.get("ok", True))
        for info in disk_status.values()
        if isinstance(info, dict)
    )
    if isinstance(ops_bloat_summary, dict) and not ops_bloat_summary.get("ok", True):
        ok = False

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "repo": os.fspath(repo_path),
        "canonical_worktree_root": os.fspath(resolve_canonical_worktree_root(repo_path)),
        "legacy_worktree_roots": list(LEGACY_WORKTREE_ROOTS),
        "disk_status": disk_status,
        "recommended_cargo_target_dir": recommended_cargo_target_dir,
        "cargo_targets": cargo_targets,
        "total_cargo_target_bytes": total_cargo_target_bytes,
        "total_cargo_target_gb": round(total_cargo_target_bytes / (1024**3), 4),
        "ops_bloat_summary": ops_bloat_summary,
        "timestamp_utc": _utc_now_iso(),
    }


def _normalize_closed_epics(closed_epics: Any) -> set[str]:
    if closed_epics is None:
        return set()
    if isinstance(closed_epics, (str, bytes, int)):
        items = [closed_epics]
    else:
        try:
            items = list(closed_epics)
        except TypeError:
            return set()
    normalized: set[str] = set()
    for item in items:
        text = str(item).strip().lstrip("#")
        if text and text.isascii() and text.isdecimal():
            normalized.add(text)
    return normalized


def _matches_closed_epic(rec: dict[str, Any], closed_epic_ids: set[str]) -> str | None:
    if not closed_epic_ids:
        return None
    haystack = f"{rec.get('branch') or ''} {rec.get('path') or ''}"
    for epic in closed_epic_ids:
        if re.search(rf"(?:^|[^0-9]){re.escape(epic)}(?:[^0-9]|$)", haystack):
            return epic
    return None


def reap_merged_or_closed_worktrees(
    repo: str | Path,
    *,
    base_ref: str = "origin/main",
    closed_epics: Any = None,
    apply: bool = False,
    stale_hours: float = 0.0,
    manifests: list[str | Path] | None = None,
    shifts_dirs: list[str | Path] | None = None,
    worktree_root: str | Path | None = None,
    skip_pid_probe: bool = False,
    prune: bool = True,
    prune_branches: bool = True,
    cwd: str | Path | None = None,
) -> dict[str, Any]:
    """Safely reap clean, merged non-main worktrees (prioritizing closed epics)."""
    from fractalpus.scale_ops.branch_and_worktree_gc import (
        WorktreeLeakCandidate,
        plan_branch_and_worktree_gc,
    )

    ks_active = _kill_switch_active()
    effective_dry_run = True if ks_active else (not bool(apply))
    repo_path = Path(repo)
    cwd_path = Path(cwd) if cwd is not None else Path.cwd()
    closed_epic_ids = _normalize_closed_epics(closed_epics)
    now_epoch = time.time()

    removed: list[str] = []
    pruned_branches: list[str] = []
    pruned_metadata = False
    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[str] = []

    if stale_hours < 0:
        errors.append("stale_hours must be >= 0")
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "removed": removed,
            "pruned_branches": pruned_branches,
            "pruned": pruned_metadata,
            "candidates": candidates,
            "skipped": skipped,
            "errors": errors,
        }

    bindings = _load_bindings(repo_path, manifests=manifests, shifts_dirs=shifts_dirs)
    if bindings.get("explicit_manifest_error"):
        errors.append(str(bindings["explicit_manifest_error"]))
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "removed": removed,
            "pruned_branches": pruned_branches,
            "pruned": pruned_metadata,
            "candidates": candidates,
            "skipped": skipped,
            "errors": errors,
        }

    list_proc = _run_git(["worktree", "list", "--porcelain"], cwd=repo_path)
    if list_proc.returncode != 0:
        errors.append(list_proc.stderr.strip() or "git worktree list failed")
        return {
            "ok": False,
            "dry_run": effective_dry_run,
            "removed": removed,
            "pruned_branches": pruned_branches,
            "pruned": pruned_metadata,
            "candidates": candidates,
            "skipped": skipped,
            "errors": errors,
        }

    records = _parse_worktree_porcelain(list_proc.stdout)
    remote_ref = _resolve_remote_ref(repo_path, base_ref)
    protect_patterns = tuple(DEFAULT_PROTECT_GLOBS)
    wt_root_path = Path(worktree_root) if worktree_root is not None else None

    eligible: list[tuple[bool, str | None, dict[str, Any], str]] = []
    for idx, rec in enumerate(records):
        wt_raw = str(rec.get("path", ""))
        wt_path = Path(wt_raw)
        if wt_root_path is not None and not _is_under_root(wt_path, wt_root_path):
            continue
        root_kind = classify_worktree_root_kind(wt_raw, repo_path)
        if idx == 0:
            skipped.append(
                _make_skipped_entry(
                    rec, "protected_main", "cannot remove primary repository worktree", root_kind=root_kind
                )
            )
            continue

        reason_code, reason = _evaluate_worktree_safety(
            rec,
            idx=idx,
            all_records=records,
            repo_path=repo_path,
            remote_ref=remote_ref,
            protect_patterns=protect_patterns,
            bindings=bindings,
            dry_run=effective_dry_run,
            skip_pid_probe=skip_pid_probe,
            cwd_path=cwd_path,
        )
        if reason_code is not None:
            skipped.append(
                _make_skipped_entry(rec, reason_code, reason or reason_code, root_kind=root_kind)
            )
            continue

        if stale_hours > 0:
            age_hours = _worktree_age_hours(wt_path, now_epoch)
            if age_hours is None or age_hours < stale_hours:
                detail = (
                    "unable to determine worktree age"
                    if age_hours is None
                    else f"age {age_hours:.2f}h < stale_hours {stale_hours:.2f}h"
                )
                skipped.append(_make_skipped_entry(rec, "not_stale", detail, root_kind=root_kind))
                continue

        matched_epic = _matches_closed_epic(rec, closed_epic_ids)
        eligible.append((matched_epic is not None, matched_epic, rec, root_kind))

    eligible.sort(key=lambda item: (0 if item[0] else 1, str(item[2].get("path", ""))))
    removed_branch_candidates: list[WorktreeLeakCandidate] = []

    for is_closed_epic, matched_epic, rec, root_kind in eligible:
        wt_raw = str(rec.get("path", ""))
        cand: dict[str, Any] = {
            "path": wt_raw,
            "branch": rec.get("branch"),
            "head": str(rec.get("head") or ""),
            "detached": bool(rec.get("detached")),
            "root_kind": root_kind,
            "closed_epic": matched_epic if is_closed_epic else None,
        }
        if effective_dry_run:
            candidates.append(cand)
            continue

        rm_res = remove_worktree_safe(
            wt_raw,
            repo=repo_path,
            base_ref=base_ref,
            dry_run=False,
            prune=False,
            manifests=manifests,
            shifts_dirs=shifts_dirs,
            skip_pid_probe=skip_pid_probe,
            cwd=cwd_path,
        )
        if rm_res.get("removed"):
            removed.append(wt_raw)
            branch_name = str(rec.get("branch") or "").strip().removeprefix("refs/heads/")
            if branch_name and not rec.get("detached"):
                removed_branch_candidates.append(
                    WorktreeLeakCandidate(
                        branch=branch_name,
                        path=wt_raw,
                        is_merged=True,
                        is_dirty=False,
                        is_active=False,
                        is_detached=False,
                        is_retired=is_closed_epic,
                    )
                )
        else:
            err_msg = str(rm_res.get("error") or rm_res.get("reason_code") or "remove failed")
            errors.append(f"failed to remove {wt_raw}: {err_msg}")
            skipped.append(
                _make_skipped_entry(
                    rec,
                    str(rm_res.get("reason_code") or "git_worktree_remove_failed"),
                    err_msg,
                    root_kind=root_kind,
                )
            )

    if not effective_dry_run and removed:
        if prune:
            prune_proc = _run_git(["worktree", "prune"], cwd=repo_path)
            pruned_metadata = prune_proc.returncode == 0
            if prune_proc.returncode != 0:
                errors.append(prune_proc.stderr.strip() or "git worktree prune failed")
        if prune_branches and removed_branch_candidates:
            gc_plan = plan_branch_and_worktree_gc(removed_branch_candidates)
            for cmd in gc_plan.delete_branch_commands:
                branch_name = cmd[-1]
                br_proc = _run_git(cmd[1:], cwd=repo_path)
                if br_proc.returncode == 0:
                    pruned_branches.append(branch_name)

    return {
        "ok": len(errors) == 0,
        "dry_run": effective_dry_run,
        "removed": removed,
        "pruned_branches": pruned_branches,
        "pruned": pruned_metadata,
        "candidates": candidates,
        "skipped": skipped,
        "errors": errors,
    }


worktree_gc = gc_worktrees
