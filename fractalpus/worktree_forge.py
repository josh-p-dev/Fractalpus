"""Safe, auto-locking git worktree creator with declarative NTFS junction/symlink sharing.

Pure Python 3.10+ stdlib (plus ``fractalpus.subprocess_utils.windows_silent_subprocess_kwargs``).
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "create_worktree",
    "load_declarative_junction_dirs",
    "resolve_primary_repo_root",
]


def _run_subprocess(argv: list[str], *, cwd: Path | None = None, timeout_s: float = 60.0) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": False,
        "timeout": timeout_s,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    kwargs.update(windows_silent_subprocess_kwargs())
    return subprocess.run(argv, check=False, **kwargs)


def _norm_path_for_compare(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(Path(path).resolve())))


def _resolve_gitdir_to_primary_root(dot_git_file: Path) -> Path | None:
    try:
        raw = dot_git_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    gitdir_str = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            gitdir_str = stripped.split(":", 1)[1].strip()
            break
    if not gitdir_str:
        return None

    gitdir_path = Path(gitdir_str)
    if not gitdir_path.is_absolute():
        gitdir_path = (dot_git_file.parent / gitdir_path).resolve()
    else:
        gitdir_path = gitdir_path.resolve()

    commondir_file = gitdir_path / "commondir"
    if commondir_file.is_file():
        try:
            common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            common_raw = ""
        if common_raw:
            common_path = Path(common_raw)
            if not common_path.is_absolute():
                common_path = (gitdir_path / common_path).resolve()
            else:
                common_path = common_path.resolve()
            if common_path.name == ".git":
                return common_path.parent.resolve()
            return common_path.resolve()

    if gitdir_path.parent.name == "worktrees" and gitdir_path.parent.parent.name == ".git":
        return gitdir_path.parent.parent.parent.resolve()
    if gitdir_path.name == ".git":
        return gitdir_path.parent.resolve()
    return None


def resolve_primary_repo_root(start_path: Path | str | None = None) -> Path:
    """Resolve the primary repository working tree root from any subdir or linked worktree.

    Walks upward using pure stdlib inspecting ``.git`` (directories and ``gitdir:`` files
    with ``commondir``), falling back to ``git -C <start> rev-parse --git-common-dir``.
    """
    start = Path(start_path).expanduser().resolve() if start_path is not None else Path.cwd().resolve()
    if start.is_file():
        start = start.parent

    cur = start
    while True:
        dot_git = cur / ".git"
        if dot_git.is_dir():
            return cur.resolve()
        if dot_git.is_file():
            resolved = _resolve_gitdir_to_primary_root(dot_git)
            if resolved is not None and resolved.exists():
                return resolved
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent

    proc = _run_subprocess(["git", "-C", str(start), "rev-parse", "--git-common-dir"])
    if proc.returncode == 0 and proc.stdout.strip():
        common_raw = proc.stdout.strip()
        common_path = Path(common_raw)
        if not common_path.is_absolute():
            common_path = (start / common_path).resolve()
        else:
            common_path = common_path.resolve()
        if common_path.name == ".git":
            return common_path.parent.resolve()
        return common_path.resolve()

    stderr = (proc.stderr or proc.stdout or "").strip()
    raise RuntimeError(f"Could not resolve primary git repository root from '{start}': {stderr}")


def load_declarative_junction_dirs(primary_repo_root: Path) -> list[str]:
    """Read ``worktree.junction_dirs`` from ``<primary_repo_root>/.ops/fractalpus.json``.

    Fail-open: returns ``[]`` if missing, unreadable, malformed, or not a list of strings.
    """
    cfg_path = Path(primary_repo_root) / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return []
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    wt_cfg = data.get("worktree")
    if not isinstance(wt_cfg, dict):
        return []
    raw_dirs = wt_cfg.get("junction_dirs")
    if not isinstance(raw_dirs, list):
        return []
    result: list[str] = []
    for item in raw_dirs:
        if isinstance(item, str) and item.strip():
            result.append(item.strip())
    return result


def _is_forbidden_ops_junction_rel(norm_rel: str) -> bool:
    """Return True if *norm_rel* targets ``.ops`` or any subdirectory inside ``.ops/``."""
    posix_norm = str(norm_rel).replace("\\", "/")
    parts = [p for p in posix_norm.split("/") if p not in ("", ".")]
    return bool(parts) and parts[0].casefold() == ".ops"


def _validate_junction_rel(rel: str) -> str:
    """Validate and normalize a junction relative path; reject absolute paths, ``..``, and ``.ops``."""
    if not isinstance(rel, str):
        raise TypeError(f"junction_dir must be a string, got {type(rel).__name__}")
    raw = rel.strip()
    if not raw:
        raise ValueError("junction_dir must be a non-empty relative path")
    if "\x00" in raw:
        raise ValueError(f"junction_dir contains NUL byte: {rel!r}")
    if raw.startswith(("/", "\\")):
        raise ValueError(f"junction_dir must be relative (got absolute path): {rel!r}")
    if Path(raw).is_absolute() or PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute():
        raise ValueError(f"junction_dir must be relative (got absolute path): {rel!r}")
    win_drive = PureWindowsPath(raw).drive
    if win_drive:
        raise ValueError(f"junction_dir must not contain a drive prefix: {rel!r}")

    posix_norm = raw.replace("\\", "/")
    parts = [p for p in posix_norm.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError(f"junction_dir resolves to repository root: {rel!r}")
    if any(p == ".." for p in parts):
        raise ValueError(f"junction_dir must not contain path traversal '..': {rel!r}")
    norm_rel = "/".join(parts)
    if _is_forbidden_ops_junction_rel(norm_rel):
        raise ValueError(
            f"junction_dir {rel!r} is forbidden: NTFS junctions/symlinks into '.ops' or "
            "its subdirectories (e.g. '.ops/smartscripts') cause catastrophic Windows data "
            "loss on 'git worktree remove'. Use FRACTALPUS_OPS_DIR / "
            "resolve_smartscript_store_hierarchy() read-only resolution or an isolated copy instead."
        )
    return norm_rel


def _merge_junction_dirs(
    primary_repo_root: Path,
    explicit_dirs: Sequence[str] | None,
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    sources: list[str] = list(load_declarative_junction_dirs(primary_repo_root))
    if explicit_dirs:
        sources.extend(explicit_dirs)
    for item in sources:
        norm = _validate_junction_rel(item)
        key = norm.casefold() if os.name == "nt" else norm
        if key not in seen:
            seen.add(key)
            merged.append(norm)
    return merged


def create_worktree(
    branch: str,
    *,
    path: Path | str,
    base: str = "origin/main",
    reason: str | None = None,
    repo_root: Path | str | None = None,
    junction_dirs: Sequence[str] | None = None,
    dry_run: bool = False,
    existing_branch: bool = False,
) -> dict[str, Any]:
    """Create, lock, verify, and junction-wire a linked git worktree.

    All subprocess calls execute with ``shell=False`` and silent Windows kwargs.
    """
    clean_branch = str(branch or "").strip()
    if not clean_branch:
        raise ValueError("branch must be a non-empty string")
    clean_base = str(base or "origin/main").strip() or "origin/main"
    if path is None or not str(path).strip():
        raise ValueError("path must be a non-empty directory path")

    primary_root = resolve_primary_repo_root(repo_root if repo_root is not None else Path.cwd())
    wt_path = Path(path).expanduser().resolve()
    merged_junctions = _merge_junction_dirs(primary_root, junction_dirs)
    lock_reason = str(reason).strip() if reason is not None and str(reason).strip() else f"worktree-forge:{clean_branch}"

    if existing_branch:
        add_cmd = ["git", "-C", str(primary_root), "worktree", "add", str(wt_path), clean_branch]
    else:
        add_cmd = ["git", "-C", str(primary_root), "worktree", "add", "-b", clean_branch, str(wt_path), clean_base]
    lock_cmd = ["git", "-C", str(primary_root), "worktree", "lock", "--reason", lock_reason, str(wt_path)]
    verify_toplevel_cmd = ["git", "-C", str(wt_path), "rev-parse", "--show-toplevel"]
    verify_status_cmd = ["git", "-C", str(wt_path), "status", "--short"]

    planned_commands: list[list[str]] = [add_cmd, lock_cmd, verify_toplevel_cmd, verify_status_cmd]
    for rel in merged_junctions:
        src = primary_root / rel
        dst = wt_path / rel
        if os.name == "nt":
            planned_commands.append(["cmd", "/c", "mklink", "/J", str(dst), str(src)])
        else:
            planned_commands.append(["ln", "-s", str(src), str(dst)])

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "primary_repo_root": str(primary_root),
            "worktree_path": str(wt_path),
            "branch": clean_branch,
            "base": clean_base,
            "existing_branch": bool(existing_branch),
            "locked": False,
            "lock_reason": lock_reason,
            "toplevel": str(wt_path),
            "clean": None,
            "junction_dirs": list(merged_junctions),
            "junctions_created": [],
            "junctions_skipped": [],
            "commands": planned_commands,
        }

    # Fail clearly if creating a new branch that already exists locally
    if not existing_branch:
        ref_check = _run_subprocess(
            ["git", "-C", str(primary_root), "show-ref", "--verify", "--quiet", f"refs/heads/{clean_branch}"]
        )
        if ref_check.returncode == 0:
            raise RuntimeError(
                f"Branch '{clean_branch}' already exists locally. Pass existing_branch=True to attach it."
            )

    proc_add = _run_subprocess(add_cmd)
    if proc_add.returncode != 0:
        err = (proc_add.stderr or proc_add.stdout or "").strip()
        raise RuntimeError(f"git worktree add failed (rc={proc_add.returncode}): {err}")

    proc_lock = _run_subprocess(lock_cmd)
    if proc_lock.returncode != 0:
        err = (proc_lock.stderr or proc_lock.stdout or "").strip()
        raise RuntimeError(f"git worktree lock failed (rc={proc_lock.returncode}): {err}")

    # Integrity verification (fail-closed)
    proc_top = _run_subprocess(verify_toplevel_cmd)
    if proc_top.returncode != 0 or not proc_top.stdout.strip():
        err = (proc_top.stderr or proc_top.stdout or "").strip()
        raise RuntimeError(f"worktree integrity check failed (rev-parse --show-toplevel): {err}")
    toplevel_raw = proc_top.stdout.strip()
    if _norm_path_for_compare(toplevel_raw) != _norm_path_for_compare(wt_path):
        raise RuntimeError(
            f"worktree integrity check failed: toplevel '{toplevel_raw}' != expected '{wt_path}'"
        )

    proc_status = _run_subprocess(verify_status_cmd)
    if proc_status.returncode != 0:
        err = (proc_status.stderr or proc_status.stdout or "").strip()
        raise RuntimeError(f"worktree integrity check failed (status --short): {err}")
    if proc_status.stdout.strip() != "":
        raise RuntimeError(
            f"worktree integrity check failed: newly created worktree is dirty:\n{proc_status.stdout.strip()}"
        )

    # Create junctions/symlinks for shared directories
    junctions_created: list[str] = []
    junctions_skipped: list[str] = []
    for rel in merged_junctions:
        src = primary_root / rel
        dst = wt_path / rel
        if not src.exists() or not src.is_dir():
            junctions_skipped.append(rel)
            continue
        if dst.exists() or dst.is_symlink():
            junctions_skipped.append(rel)
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            j_proc = _run_subprocess(["cmd", "/c", "mklink", "/J", str(dst), str(src)])
            if j_proc.returncode != 0:
                err = (j_proc.stderr or j_proc.stdout or "").strip()
                raise RuntimeError(
                    f"Failed to create NTFS junction '{dst}' -> '{src}' (rc={j_proc.returncode}): {err}"
                )
        else:
            os.symlink(src, dst, target_is_directory=True)
        junctions_created.append(rel)

    return {
        "ok": True,
        "dry_run": False,
        "primary_repo_root": str(primary_root),
        "worktree_path": str(wt_path),
        "branch": clean_branch,
        "base": clean_base,
        "existing_branch": bool(existing_branch),
        "locked": True,
        "lock_reason": lock_reason,
        "toplevel": str(Path(toplevel_raw).resolve()),
        "clean": True,
        "junctions_created": junctions_created,
        "junctions_skipped": junctions_skipped,
    }
