"""PID-verified stale `.git/index.lock` and orphaned worktree admin healer.

Safely detects and removes provably dead `.lock` files and broken
`.git/worktrees/<name>` admin entries left behind by crashed processes.
"""

from __future__ import annotations

import ctypes
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

DEFAULT_MIN_AGE_SECONDS = 60.0
_PID_KV_RE = re.compile(r"\bpid\s*[:=]\s*(\d+)\b", re.IGNORECASE)
_PID_BARE_RE = re.compile(r"^\s*(\d+)\s*$")
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_MAX_LOCK_READ_BYTES = 4096


def _is_pid_alive(pid: int) -> bool:
    """Return True if ``pid`` is currently alive on POSIX or Windows."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            last_error = kernel32.GetLastError()
            return last_error == _ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.c_ulong(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_pid_text(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and "pid" in data:
                val = data["pid"]
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    return val
                if isinstance(val, str) and val.isdigit() and int(val) > 0:
                    return int(val)
        except (ValueError, TypeError):
            pass
    m_kv = _PID_KV_RE.search(text)
    if m_kv:
        pid = int(m_kv.group(1))
        return pid if pid > 0 else None
    m_bare = _PID_BARE_RE.match(text)
    if m_bare:
        pid = int(m_bare.group(1))
        return pid if pid > 0 else None
    return None


def _extract_lock_pid(lock_path: pathlib.Path) -> tuple[int | None, pathlib.Path | None]:
    """Return ``(pid, sidecar_path)`` extracted from a lock file or its ``.pid`` sidecar."""
    try:
        with lock_path.open("rb") as fh:
            raw_bytes = fh.read(_MAX_LOCK_READ_BYTES)
        pid = _parse_pid_text(raw_bytes.decode("utf-8", errors="replace"))
        if pid is not None:
            return pid, None
    except OSError:
        pass

    sidecar = lock_path.with_name(f"{lock_path.name}.pid")
    if sidecar.is_file():
        try:
            raw = sidecar.read_text(encoding="utf-8", errors="replace")
            pid = _parse_pid_text(raw)
            return pid, sidecar
        except OSError:
            return None, sidecar
    return None, None


def _resolve_git_dirs(repo_path: pathlib.Path) -> tuple[pathlib.Path | None, pathlib.Path | None]:
    """Resolve ``(git_dir, common_dir)`` for a normal or linked git repository."""
    dot_git = repo_path / ".git"
    git_dir: pathlib.Path | None = None
    if dot_git.is_dir():
        git_dir = dot_git.resolve()
    elif dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None, None
        if first.lower().startswith("gitdir:"):
            target = first[len("gitdir:") :].strip()
            candidate = pathlib.Path(target)
            if not candidate.is_absolute():
                candidate = (repo_path / candidate).resolve()
            else:
                candidate = candidate.resolve()
            if candidate.is_dir():
                git_dir = candidate
    if git_dir is None:
        return None, None

    common_dir = git_dir
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if rel:
                candidate = (git_dir / rel).resolve()
                if candidate.is_dir():
                    common_dir = candidate
        except OSError:
            pass
    return git_dir, common_dir


def _inspect_and_heal_lock(
    lock_path: pathlib.Path,
    *,
    now: float,
    min_age_seconds: float,
    dry_run: bool,
    healed_locks: list[dict[str, Any]],
    skipped_live_locks: list[dict[str, Any]],
) -> None:
    if not lock_path.is_file():
        return
    try:
        st = lock_path.stat()
    except OSError:
        return

    age_seconds = max(0.0, now - st.st_mtime)
    pid, sidecar = _extract_lock_pid(lock_path)

    if pid is not None and _is_pid_alive(pid):
        skipped_live_locks.append(
            {
                "path": str(lock_path),
                "pid": pid,
                "age_seconds": round(age_seconds, 3),
                "reason": "owner_pid_alive",
            }
        )
        return

    if pid is None and age_seconds < min_age_seconds:
        skipped_live_locks.append(
            {
                "path": str(lock_path),
                "pid": pid,
                "age_seconds": round(age_seconds, 3),
                "reason": "younger_than_grace_window",
            }
        )
        return

    reason = "owner_pid_dead" if pid is not None else "stale_age_exceeded"
    if not dry_run:
        try:
            lock_path.unlink(missing_ok=True)
            if sidecar is not None:
                sidecar.unlink(missing_ok=True)
        except OSError as exc:
            skipped_live_locks.append(
                {
                    "path": str(lock_path),
                    "pid": pid,
                    "age_seconds": round(age_seconds, 3),
                    "reason": f"unlink_failed:{exc.__class__.__name__}",
                }
            )
            return

    healed_locks.append(
        {
            "path": str(lock_path),
            "pid": pid,
            "age_seconds": round(age_seconds, 3),
            "reason": reason,
        }
    )


def _run_git_worktree_prune(repo_root: pathlib.Path) -> None:
    try:
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except OSError:
        pass


def heal_stale_worktree_locks(
    repo_path: str | pathlib.Path,
    *,
    min_age_seconds: float = DEFAULT_MIN_AGE_SECONDS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Detect and heal stale `.git/index.lock` files and orphaned worktree admin entries.

    Never touches locks younger than ``min_age_seconds`` or locks owned by a live PID.
    When ``dry_run=True``, performs zero filesystem mutations.
    """
    repo_root = pathlib.Path(repo_path).resolve()
    now = time.time()
    healed_locks: list[dict[str, Any]] = []
    skipped_live_locks: list[dict[str, Any]] = []
    pruned_orphan_entries: list[dict[str, Any]] = []

    git_dir, common_dir = _resolve_git_dirs(repo_root)
    if git_dir is None or common_dir is None:
        return {
            "repo_path": str(repo_root),
            "dry_run": bool(dry_run),
            "min_age_seconds": float(min_age_seconds),
            "healed_locks": healed_locks,
            "skipped_live_locks": skipped_live_locks,
            "pruned_orphan_entries": pruned_orphan_entries,
        }

    # Check primary repo / current worktree index.lock
    _inspect_and_heal_lock(
        git_dir / "index.lock",
        now=now,
        min_age_seconds=min_age_seconds,
        dry_run=dry_run,
        healed_locks=healed_locks,
        skipped_live_locks=skipped_live_locks,
    )
    if common_dir != git_dir:
        _inspect_and_heal_lock(
            common_dir / "index.lock",
            now=now,
            min_age_seconds=min_age_seconds,
            dry_run=dry_run,
            healed_locks=healed_locks,
            skipped_live_locks=skipped_live_locks,
        )

    # Check per-worktree admin entries under <common_dir>/worktrees/<name>
    worktrees_admin = common_dir / "worktrees"
    orphan_entries_to_prune: list[pathlib.Path] = []
    if worktrees_admin.is_dir():
        for entry in sorted(worktrees_admin.iterdir()):
            if not entry.is_dir():
                continue
            _inspect_and_heal_lock(
                entry / "index.lock",
                now=now,
                min_age_seconds=min_age_seconds,
                dry_run=dry_run,
                healed_locks=healed_locks,
                skipped_live_locks=skipped_live_locks,
            )

            locked_file = entry / "locked"
            if locked_file.is_file():
                _inspect_and_heal_lock(
                    locked_file,
                    now=now,
                    min_age_seconds=min_age_seconds,
                    dry_run=dry_run,
                    healed_locks=healed_locks,
                    skipped_live_locks=skipped_live_locks,
                )

            gitdir_file = entry / "gitdir"
            if not gitdir_file.is_file():
                continue
            try:
                raw_target = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not raw_target:
                continue
            target_path = pathlib.Path(raw_target)
            if not target_path.is_absolute():
                target_path = (entry / target_path).resolve()
            missing_worktree = target_path.parent if target_path.name == ".git" else target_path
            if missing_worktree.exists():
                continue

            if locked_file.is_file():
                lock_pid, _ = _extract_lock_pid(locked_file)
                if lock_pid is not None and _is_pid_alive(lock_pid):
                    continue
                if lock_pid is None and any(
                    item.get("path") == str(locked_file)
                    and item.get("reason") == "younger_than_grace_window"
                    for item in skipped_live_locks
                ):
                    continue

            pruned_orphan_entries.append(
                {
                    "name": entry.name,
                    "admin_path": str(entry),
                    "missing_worktree": str(missing_worktree),
                    "reason": "missing_worktree_path",
                }
            )
            orphan_entries_to_prune.append(entry)

    if orphan_entries_to_prune and not dry_run:
        for entry in orphan_entries_to_prune:
            locked_file = entry / "locked"
            if locked_file.is_file():
                locked_file.unlink(missing_ok=True)
        _run_git_worktree_prune(repo_root)
        for entry in orphan_entries_to_prune:
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)

    return {
        "repo_path": str(repo_root),
        "dry_run": bool(dry_run),
        "min_age_seconds": float(min_age_seconds),
        "healed_locks": healed_locks,
        "skipped_live_locks": skipped_live_locks,
        "pruned_orphan_entries": pruned_orphan_entries,
    }
