"""Fail-closed stale Git lock detector and healer.

Safely discovers `.git` directories (including linked worktree `gitdir:`
pointers and `commondir` targets), enumerates `.lock` files, and removes a
lock ONLY when both conditions hold:

1. The lock file age is strictly greater than ``stale_after_seconds``.
2. Zero live ``git`` processes are detected on the host (and the process probe
   itself succeeded without error).

All uncertain conditions fail closed (never remove).
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.scale_ops.native_git_lock_bridge import probe_git_locks
from fractalpus.subprocess_utils import (
    build_powershell_command,
    windows_silent_subprocess_kwargs,
)

_DEFAULT_STALE_AFTER_SECONDS = 120.0
_SUBPROCESS_TIMEOUT_SECONDS = 10.0

_TOP_LEVEL_LOCK_NAMES: tuple[str, ...] = (
    "index.lock",
    "HEAD.lock",
    "packed-refs.lock",
    "config.lock",
    "shallow.lock",
    "COMMIT_EDITMSG.lock",
    "MERGE_HEAD.lock",
    "CHERRY_PICK_HEAD.lock",
    "REVERT_HEAD.lock",
    "ORIG_HEAD.lock",
    "FETCH_HEAD.lock",
)


@dataclass(frozen=True)
class LockHealReceipt:
    """Outcome record for a single inspected Git lock file."""

    path: str
    action: str
    age_seconds: float
    reason: str
    live_git_pids: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "path": self.path,
            "action": self.action,
            "age_seconds": self.age_seconds,
            "reason": self.reason,
            "live_git_pids": list(self.live_git_pids),
        }


@dataclass(frozen=True)
class HealReport:
    """Aggregate report returned by :func:`heal_git_locks`."""

    repo_path: str
    git_dir: str
    stale_after_seconds: float
    dry_run: bool
    receipts: tuple[LockHealReceipt, ...]
    removed_count: int
    skipped_count: int
    error_count: int
    probe_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a JSON-compatible dictionary."""
        return {
            "repo_path": self.repo_path,
            "git_dir": self.git_dir,
            "stale_after_seconds": self.stale_after_seconds,
            "dry_run": self.dry_run,
            "receipts": [r.to_dict() for r in self.receipts],
            "removed_count": self.removed_count,
            "skipped_count": self.skipped_count,
            "error_count": self.error_count,
            "probe_error": self.probe_error,
        }


def _read_gitdir_pointer(git_file: Path) -> Path | None:
    """Parse a `.git` file containing `gitdir: <path>`."""
    try:
        text = git_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            raw = stripped.split(":", 1)[1].strip()
            if not raw:
                return None
            target = Path(raw)
            if not target.is_absolute():
                target = git_file.parent / target
            try:
                return target.resolve()
            except OSError:
                return target
    return None


def _read_commondir(git_dir: Path) -> Path | None:
    """Parse a worktree `commondir` file if present."""
    commondir_file = git_dir / "commondir"
    if not commondir_file.is_file():
        return None
    try:
        raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    target = Path(raw)
    if not target.is_absolute():
        target = git_dir / target
    try:
        return target.resolve()
    except OSError:
        return target


def resolve_git_dirs(repo_path: str | Path) -> list[Path]:
    """Resolve all relevant Git metadata directories for ``repo_path``.

    Handles:
    - Standard `.git/` directories.
    - Linked worktree `.git` files containing ``gitdir: <path>``.
    - Worktree ``commondir`` pointers to the shared repository directory.
    - Linked worktree subdirectories under ``<common_dir>/worktrees/<name>``.

    Returns a deduplicated list of existing directories in deterministic order.
    """
    root = Path(repo_path)
    dot_git = root / ".git"
    primary: Path | None = None

    if dot_git.is_dir():
        try:
            primary = dot_git.resolve()
        except OSError:
            primary = dot_git
    elif dot_git.is_file():
        primary = _read_gitdir_pointer(dot_git)
    elif (root / "HEAD").exists() and (root / "objects").is_dir():
        # Caller passed a bare/git dir directly.
        try:
            primary = root.resolve()
        except OSError:
            primary = root

    if primary is None or not primary.exists():
        return []

    seen: set[Path] = set()
    ordered: list[Path] = []

    def _add(candidate: Path) -> None:
        try:
            norm = candidate.resolve()
        except OSError:
            norm = candidate
        if norm.is_dir() and norm not in seen:
            seen.add(norm)
            ordered.append(norm)

    _add(primary)

    commondir = _read_commondir(primary)
    if commondir is not None:
        _add(commondir)
        search_roots = [primary, commondir]
    else:
        search_roots = [primary]

    for gdir in search_roots:
        worktrees_dir = gdir / "worktrees"
        if worktrees_dir.is_dir():
            try:
                children = sorted(worktrees_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for child in children:
                if child.is_dir():
                    _add(child)

    return ordered


def _collect_lock_files_in_dir(git_dir: Path) -> list[Path]:
    """Collect candidate `.lock` files inside a single Git metadata dir."""
    found: list[Path] = []

    # Direct top-level *.lock files (covers index.lock, HEAD.lock, packed-refs.lock, etc.).
    try:
        entries = sorted(git_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        entries = []

    seen_names: set[str] = set()
    for entry in entries:
        if entry.name.endswith(".lock") and entry.is_file():
            found.append(entry)
            seen_names.add(entry.name)

    for known_name in _TOP_LEVEL_LOCK_NAMES:
        if known_name not in seen_names:
            candidate = git_dir / known_name
            if candidate.is_file():
                found.append(candidate)

    # Recursive scan under refs/ for ref lock files.
    refs_dir = git_dir / "refs"
    if refs_dir.is_dir():
        try:
            for root_str, _dirs, files in os.walk(refs_dir):
                for fname in sorted(files):
                    if fname.endswith(".lock"):
                        found.append(Path(root_str) / fname)
        except OSError:
            pass

    return found


def find_git_lock_files(repo_path: str | Path) -> list[Path]:
    """Find all Git `.lock` files across ``repo_path`` and its worktree dirs."""
    git_dirs = resolve_git_dirs(repo_path)
    seen: set[Path] = set()
    locks: list[Path] = []

    for gdir in git_dirs:
        for lock_path in _collect_lock_files_in_dir(gdir):
            try:
                norm = lock_path.resolve()
            except OSError:
                norm = lock_path
            if norm not in seen:
                seen.add(norm)
                locks.append(norm)

    return sorted(locks, key=lambda p: str(p))


def _parse_windows_tasklist_csv(stdout: str) -> list[int]:
    """Parse PIDs from `tasklist /FI "IMAGENAME eq git.exe" /FO CSV /NH`."""
    pids: list[int] = []
    reader = csv.reader(io.StringIO(stdout))
    for row in reader:
        if not row or len(row) < 2:
            continue
        image_name = row[0].strip().lower()
        if image_name != "git.exe":
            continue
        try:
            pids.append(int(row[1].strip()))
        except ValueError:
            continue
    return pids


def _detect_live_git_pids_windows() -> list[int]:
    """Detect running `git.exe` PIDs on Windows, failing loudly on error."""
    errors: list[str] = []

    try:
        proc = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq git.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return _parse_windows_tasklist_csv(proc.stdout)
        errors.append(f"tasklist rc={proc.returncode}: {proc.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"tasklist failed: {exc}")

    # Fallback: PowerShell Get-Process.
    try:
        proc = subprocess.run(
            build_powershell_command(
                "@(Get-Process -Name git -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id) -join ','",
                executable="powershell",
            ),
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if not raw:
                return []
            pids: list[int] = []
            for part in raw.split(","):
                part = part.strip()
                if part:
                    pids.append(int(part))
            return pids
        errors.append(f"powershell rc={proc.returncode}: {proc.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"powershell failed: {exc}")

    raise RuntimeError("; ".join(errors) or "unable to probe Windows git processes")


def _detect_live_git_pids_posix() -> list[int]:
    """Detect running `git` PIDs on POSIX systems, failing loudly on error."""
    errors: list[str] = []

    try:
        proc = subprocess.run(
            ["pgrep", "-x", "git"],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        # pgrep returns 0 when matches found, 1 when no matches, >=2 on error.
        if proc.returncode == 0:
            return [int(line.strip()) for line in proc.stdout.splitlines() if line.strip()]
        if proc.returncode == 1:
            return []
        errors.append(f"pgrep rc={proc.returncode}: {proc.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"pgrep failed: {exc}")

    # Fallback: `ps -eo pid=,comm=`.
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,comm="],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            pids: list[int] = []
            for line in proc.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2 and parts[1].strip() == "git":
                    pids.append(int(parts[0]))
            return pids
        errors.append(f"ps rc={proc.returncode}: {proc.stderr.strip()}")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"ps failed: {exc}")

    raise RuntimeError("; ".join(errors) or "unable to probe POSIX git processes")


def detect_live_git_pids() -> list[int]:
    """Return PIDs of currently running ``git`` processes on this host.

    Raises ``RuntimeError`` if process probing fails or is uncertain so callers
    can fail closed.
    """
    if os.name == "nt" or sys.platform == "win32":
        return _detect_live_git_pids_windows()
    return _detect_live_git_pids_posix()


def heal_git_locks(
    repo_path: str | Path,
    *,
    stale_after_seconds: float = _DEFAULT_STALE_AFTER_SECONDS,
    dry_run: bool = False,
    live_git_pids_fn: Callable[[], Iterable[int]] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> HealReport:
    """Detect and safely remove stale Git lock files in ``repo_path``.

    Fail-closed contract:
    - Any probe error -> ``action="skipped_probe_error"`` (no removal).
    - Any live ``git`` PID -> ``action="skipped_live_git"`` (no removal).
    - Lock age ``<= stale_after_seconds`` -> ``action="skipped_fresh"`` (no removal).
    - ``dry_run=True`` when eligible -> ``action="would_remove"`` (no removal).
    - Eligible and removed -> ``action="removed"``.
    - Missing during stat/unlink -> ``action="skipped_missing"``.
    - Other OS errors -> ``action="error"``.
    """
    repo_root = Path(repo_path)
    git_dirs = resolve_git_dirs(repo_root)
    primary_git_dir = str(git_dirs[0]) if git_dirs else ""
    locks = find_git_lock_files(repo_root)

    if not locks:
        return HealReport(
            repo_path=str(repo_root),
            git_dir=primary_git_dir,
            stale_after_seconds=float(stale_after_seconds),
            dry_run=bool(dry_run),
            receipts=(),
            removed_count=0,
            skipped_count=0,
            error_count=0,
            probe_error=None,
        )

    probe = live_git_pids_fn if live_git_pids_fn is not None else detect_live_git_pids
    clock = now_fn if now_fn is not None else time.time
    now = float(clock())

    probe_error: str | None = None
    live_pids: tuple[int, ...] = ()
    try:
        raw_pids = probe()
        live_pids = tuple(sorted({int(pid) for pid in raw_pids}))
    except Exception as exc:  # noqa: BLE001
        probe_error = str(exc) or exc.__class__.__name__

    native_probe_summary: dict[str, Any] | None = None
    if probe_error is None:
        # Advisory native S0 pre-probe (graceful fallback on any error; Python loop remains fail-closed SSOT).
        try:
            native_probe_summary = probe_git_locks(
                repo_root,
                stale_after_seconds=stale_after_seconds,
                now_epoch_seconds=now,
                live_git_pids=live_pids,
            )
        except Exception:  # noqa: BLE001
            native_probe_summary = None
    native_backend_tag = (
        f" [probe={native_probe_summary.get('backend', 'unknown')}]"
        if isinstance(native_probe_summary, dict) and native_probe_summary.get("ok")
        else ""
    )

    receipts: list[LockHealReceipt] = []
    removed_count = 0
    skipped_count = 0
    error_count = 0

    for lock_path in locks:
        try:
            stat_result = lock_path.stat()
            age_seconds = max(0.0, now - stat_result.st_mtime)
        except FileNotFoundError:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="skipped_missing",
                    age_seconds=0.0,
                    reason="lock file disappeared before stat",
                    live_git_pids=live_pids,
                )
            )
            skipped_count += 1
            continue
        except OSError as exc:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="error",
                    age_seconds=0.0,
                    reason=f"failed to stat lock file: {exc}",
                    live_git_pids=live_pids,
                )
            )
            error_count += 1
            continue

        if probe_error is not None:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="skipped_probe_error",
                    age_seconds=age_seconds,
                    reason=f"process probe failed (fail-closed): {probe_error}",
                    live_git_pids=(),
                )
            )
            skipped_count += 1
            continue

        if live_pids:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="skipped_live_git",
                    age_seconds=age_seconds,
                    reason=f"live git process(es) active: {list(live_pids)}",
                    live_git_pids=live_pids,
                )
            )
            skipped_count += 1
            continue

        if age_seconds <= stale_after_seconds:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="skipped_fresh",
                    age_seconds=age_seconds,
                    reason=(
                        f"lock age {age_seconds:.2f}s <= stale threshold "
                        f"{stale_after_seconds:.2f}s"
                    ),
                    live_git_pids=(),
                )
            )
            skipped_count += 1
            continue

        if dry_run:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="would_remove",
                    age_seconds=age_seconds,
                    reason=(
                        f"stale lock ({age_seconds:.2f}s > {stale_after_seconds:.2f}s) "
                        "and no live git processes (dry_run)"
                    ),
                    live_git_pids=(),
                )
            )
            skipped_count += 1
            continue

        try:
            lock_path.unlink()
        except FileNotFoundError:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="skipped_missing",
                    age_seconds=age_seconds,
                    reason="lock file disappeared before unlink",
                    live_git_pids=(),
                )
            )
            skipped_count += 1
            continue
        except OSError as exc:
            receipts.append(
                LockHealReceipt(
                    path=str(lock_path),
                    action="error",
                    age_seconds=age_seconds,
                    reason=f"failed to unlink lock file: {exc}",
                    live_git_pids=(),
                )
            )
            error_count += 1
            continue

        receipts.append(
            LockHealReceipt(
                path=str(lock_path),
                action="removed",
                age_seconds=age_seconds,
                reason=(
                    f"removed stale lock ({age_seconds:.2f}s > {stale_after_seconds:.2f}s) "
                    f"with zero live git processes{native_backend_tag}"
                ),
                live_git_pids=(),
            )
        )
        removed_count += 1

    return HealReport(
        repo_path=str(repo_root),
        git_dir=primary_git_dir,
        stale_after_seconds=float(stale_after_seconds),
        dry_run=bool(dry_run),
        receipts=tuple(receipts),
        removed_count=removed_count,
        skipped_count=skipped_count,
        error_count=error_count,
        probe_error=probe_error,
    )


__all__ = [
    "HealReport",
    "LockHealReceipt",
    "detect_live_git_pids",
    "find_git_lock_files",
    "heal_git_locks",
    "resolve_git_dirs",
]
