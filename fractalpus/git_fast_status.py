"""Fast, parallel, lock-free Git worktree status scanner with auto-invalidating cache."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".ops",
        "node_modules",
        "__pycache__",
        ".venv",
        "target",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[tuple[str, bool], tuple[tuple[Any, ...], WorktreeStatus]] = {}
_WORKTREE_LIST_CACHE: dict[str, tuple[tuple[Any, ...], list[dict[str, Any]]]] = {}


def _norm_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run_git(
    repo_path: str | Path,
    args: list[str],
    *,
    timeout_s: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-C", str(repo_path), "--no-optional-locks", *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env(),
        timeout=timeout_s,
        check=False,
    )


def _stat_pair(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _resolve_git_dirs(worktree_path: str) -> tuple[str | None, str | None]:
    """Resolve ``.git`` (dir or file) to ``(gitdir, commondir)``."""
    dot_git = os.path.join(worktree_path, ".git")
    gitdir: str | None = None
    if os.path.isdir(dot_git):
        gitdir = dot_git
    elif os.path.isfile(dot_git):
        try:
            with open(dot_git, "r", encoding="utf-8", errors="replace") as fh:
                line = fh.readline().strip()
            if line.startswith("gitdir:"):
                raw = line[len("gitdir:") :].strip()
                gitdir = raw if os.path.isabs(raw) else os.path.normpath(os.path.join(worktree_path, raw))
        except OSError:
            return (None, None)
    if gitdir is None:
        return (None, None)

    commondir = gitdir
    common_file = os.path.join(gitdir, "commondir")
    if os.path.isfile(common_file):
        try:
            with open(common_file, "r", encoding="utf-8", errors="replace") as fh:
                raw_common = fh.readline().strip()
            if raw_common:
                commondir = (
                    raw_common
                    if os.path.isabs(raw_common)
                    else os.path.normpath(os.path.join(gitdir, raw_common))
                )
        except OSError:
            pass
    return (gitdir, commondir)


def _read_head_info(gitdir: str, commondir: str) -> tuple[str, str | None, bool, tuple[int, int] | None]:
    """Read HEAD content, branch/detached info, and resolved ref stat."""
    head_path = os.path.join(gitdir, "HEAD")
    head_stat = _stat_pair(head_path)
    content = ""
    if head_stat is not None:
        try:
            with open(head_path, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read().strip()
        except OSError:
            content = ""

    if content.startswith("ref: "):
        ref_name = content[5:].strip()
        branch = ref_name.removeprefix("refs/heads/")
        ref_stat = _stat_pair(os.path.join(gitdir, ref_name))
        if ref_stat is None and commondir != gitdir:
            ref_stat = _stat_pair(os.path.join(commondir, ref_name))
        return (content, branch, False, ref_stat)

    return (content, None, bool(content), None)


def _scandir_fingerprint(root: str) -> tuple[Any, ...]:
    """Fast shallow ``os.scandir`` fingerprint ignoring bulky generated dirs.

    Always scans root entries (1 level). When root has ``<= 25`` entries (small
    repos / unit tests), also scans 1 level deeper into immediate subdirs so
    nested in-place edits invalidate immediately without walking large NTFS trees.
    """
    root_mtime_ns = 0
    try:
        root_mtime_ns = os.stat(root).st_mtime_ns
    except OSError:
        return (0, 0, 0, 0, 0, ())

    dir_count = 0
    file_count = 0
    max_dir_mtime_ns = 0
    max_file_mtime_ns = 0
    total_size = 0
    subdirs: list[str] = []
    entries_seen = 0

    try:
        with os.scandir(root) as it:
            for entry in it:
                name = entry.name
                entries_seen += 1
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if name in _SKIP_DIRS:
                            continue
                        dir_count += 1
                        st = entry.stat(follow_symlinks=False)
                        max_dir_mtime_ns = max(max_dir_mtime_ns, st.st_mtime_ns)
                        subdirs.append(entry.path)
                    else:
                        file_count += 1
                        st = entry.stat(follow_symlinks=False)
                        max_file_mtime_ns = max(max_file_mtime_ns, st.st_mtime_ns)
                        total_size += st.st_size
                except OSError:
                    continue
    except OSError:
        return (root_mtime_ns, 0, 0, 0, 0, ())

    if entries_seen <= 25 and subdirs:
        for subdir in subdirs:
            try:
                with os.scandir(subdir) as it:
                    for entry in it:
                        name = entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if name in _SKIP_DIRS:
                                    continue
                                dir_count += 1
                                st = entry.stat(follow_symlinks=False)
                                max_dir_mtime_ns = max(max_dir_mtime_ns, st.st_mtime_ns)
                            else:
                                file_count += 1
                                st = entry.stat(follow_symlinks=False)
                                max_file_mtime_ns = max(max_file_mtime_ns, st.st_mtime_ns)
                                total_size += st.st_size
                        except OSError:
                            continue
            except OSError:
                continue

    return (root_mtime_ns, dir_count, file_count, max_dir_mtime_ns, max_file_mtime_ns, total_size)


def _dirty_paths_fingerprint(worktree_path: str, prev: WorktreeStatus | None) -> tuple[tuple[str, tuple[int, int] | None], ...]:
    if prev is None:
        return ()
    paths = sorted(set(prev.staged) | set(prev.unstaged) | set(prev.untracked))
    return tuple((rel, _stat_pair(os.path.join(worktree_path, rel))) for rel in paths)


def _compute_fingerprint(worktree_path: str, prev: WorktreeStatus | None = None) -> tuple[Any, ...] | None:
    gitdir, commondir = _resolve_git_dirs(worktree_path)
    if gitdir is None or commondir is None:
        return None
    index_stat = _stat_pair(os.path.join(gitdir, "index"))
    head_path = os.path.join(gitdir, "HEAD")
    head_stat = _stat_pair(head_path)
    head_content, _, _, ref_stat = _read_head_info(gitdir, commondir)
    gitignore_stat = _stat_pair(os.path.join(worktree_path, ".gitignore"))
    tree_fp = _scandir_fingerprint(worktree_path)
    dirty_fp = _dirty_paths_fingerprint(worktree_path, prev)
    return (index_stat, head_stat, head_content, ref_stat, gitignore_stat, tree_fp, dirty_fp)


def _resolve_branch_head_from_gitdir(worktree_path: str) -> tuple[str | None, str | None, bool]:
    gitdir, commondir = _resolve_git_dirs(worktree_path)
    if gitdir is None or commondir is None:
        return (None, None, False)
    head_content, branch, detached, _ = _read_head_info(gitdir, commondir)
    if not head_content:
        return (None, None, False)
    if detached:
        return (head_content, None, True)

    ref_name = head_content[5:].strip()
    for base in (gitdir, commondir):
        ref_file = os.path.join(base, ref_name)
        if os.path.isfile(ref_file):
            try:
                with open(ref_file, "r", encoding="utf-8", errors="replace") as fh:
                    return (fh.read().strip() or None, branch, False)
            except OSError:
                pass
    # Fallback to packed-refs
    packed = os.path.join(commondir, "packed-refs")
    if os.path.isfile(packed):
        try:
            with open(packed, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith(("#", "^")):
                        continue
                    parts = s.split(" ", 1)
                    if len(parts) == 2 and parts[1].strip() == ref_name:
                        return (parts[0].strip() or None, branch, False)
        except OSError:
            pass
    return (None, branch, False)


def _parse_porcelain_v1(output: str) -> tuple[list[str], list[str], list[str], list[str]]:
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    lines: list[str] = []
    for raw in output.splitlines():
        if not raw:
            continue
        lines.append(raw)
        if raw.startswith("?? "):
            untracked.append(raw[3:])
            continue
        if len(raw) >= 4:
            x, y = raw[0], raw[1]
            path = raw[3:]
            if " -> " in path and (x in ("R", "C") or y in ("R", "C")):
                path = path.split(" -> ", 1)[1]
            if x not in (" ", "?"):
                staged.append(path)
            if y not in (" ", "?"):
                unstaged.append(path)
    return (staged, unstaged, untracked, lines)


@dataclass
class WorktreeStatus:
    """Status snapshot for a single Git worktree."""

    path: str
    head: str | None = None
    branch: str | None = None
    detached: bool = False
    exists: bool = True
    is_dirty: bool = False
    staged: list[str] = field(default_factory=list)
    unstaged: list[str] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    porcelain_lines: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    cache_hit: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "head": self.head,
            "branch": self.branch,
            "detached": self.detached,
            "exists": self.exists,
            "is_dirty": self.is_dirty,
            "staged": list(self.staged),
            "unstaged": list(self.unstaged),
            "untracked": list(self.untracked),
            "porcelain_lines": list(self.porcelain_lines),
            "elapsed_ms": self.elapsed_ms,
            "cache_hit": self.cache_hit,
            "error": self.error,
        }


def _worktree_list_fingerprint(commondir: str) -> tuple[Any, ...]:
    wt_dir = os.path.join(commondir, "worktrees")
    try:
        st = os.stat(wt_dir)
    except OSError:
        return (None, ())
    names: list[str] = []
    try:
        with os.scandir(wt_dir) as it:
            for entry in it:
                names.append(entry.name)
    except OSError:
        return (st.st_mtime_ns, ())
    names.sort()
    return (st.st_mtime_ns, tuple(names))


def list_worktrees_fast(
    repo_root: str | Path,
    *,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Discover worktrees via ``git --no-optional-locks worktree list --porcelain``."""
    root_str = os.path.normpath(os.path.abspath(str(repo_root)))
    cache_key: str | None = None
    fp: tuple[Any, ...] | None = None
    if use_cache:
        _, commondir = _resolve_git_dirs(root_str)
        if commondir is not None:
            cache_key = _norm_key(commondir)
            fp = _worktree_list_fingerprint(commondir)
            with _CACHE_LOCK:
                cached = _WORKTREE_LIST_CACHE.get(cache_key)
            if cached is not None and cached[0] == fp:
                return [dict(item) for item in cached[1]]

    proc = _run_git(root_str, ["worktree", "list", "--porcelain"])
    if proc.returncode != 0:
        return []

    worktrees: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if current:
                worktrees.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            if current:
                worktrees.append(current)
            current = {
                "path": os.path.normpath(line[len("worktree ") :].strip()),
                "head": None,
                "branch": None,
                "detached": False,
                "bare": False,
                "prunable": False,
            }
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :].strip()
        elif line.startswith("branch "):
            raw_branch = line[len("branch ") :].strip()
            raw_branch = raw_branch.removeprefix("refs/heads/")
            current["branch"] = raw_branch
        elif line == "detached":
            current["detached"] = True
            current["branch"] = None
        elif line == "bare":
            current["bare"] = True
        elif line.startswith("prunable"):
            current["prunable"] = True
    if current:
        worktrees.append(current)

    if use_cache and cache_key is not None and fp is not None:
        with _CACHE_LOCK:
            _WORKTREE_LIST_CACHE[cache_key] = (fp, [dict(item) for item in worktrees])
    return worktrees


def get_worktree_status_fast(
    worktree_path: str | Path,
    *,
    use_cache: bool = True,
    include_untracked: bool = True,
    timeout_s: float = 30.0,
) -> WorktreeStatus:
    """Return lock-free status for a single worktree with auto-invalidating cache."""
    t0 = time.perf_counter()
    wt_str = os.path.normpath(os.path.abspath(str(worktree_path)))

    if not os.path.isdir(wt_str):
        return WorktreeStatus(
            path=wt_str,
            exists=False,
            is_dirty=False,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            cache_hit=False,
            error="missing_worktree",
        )

    cache_key = (_norm_key(wt_str), bool(include_untracked))
    if use_cache:
        with _CACHE_LOCK:
            cached = _STATUS_CACHE.get(cache_key)
        if cached is not None:
            fp = _compute_fingerprint(wt_str, prev=cached[1])
            if fp is not None and cached[0] == fp:
                prev = cached[1]
                return WorktreeStatus(
                    path=prev.path,
                    head=prev.head,
                    branch=prev.branch,
                    detached=prev.detached,
                    exists=prev.exists,
                    is_dirty=prev.is_dirty,
                    staged=list(prev.staged),
                    unstaged=list(prev.unstaged),
                    untracked=list(prev.untracked),
                    porcelain_lines=list(prev.porcelain_lines),
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    cache_hit=True,
                    error=prev.error,
                )

    untracked_flag = "--untracked-files=normal" if include_untracked else "--untracked-files=no"
    try:
        proc = _run_git(
            wt_str,
            ["status", "--porcelain=v1", untracked_flag],
            timeout_s=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return WorktreeStatus(
            path=wt_str,
            exists=True,
            is_dirty=False,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            cache_hit=False,
            error="git_timeout",
        )
    except OSError as exc:
        return WorktreeStatus(
            path=wt_str,
            exists=True,
            is_dirty=False,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            cache_hit=False,
            error=f"git_error: {exc}",
        )

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "git_status_failed").strip()
        return WorktreeStatus(
            path=wt_str,
            exists=True,
            is_dirty=False,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            cache_hit=False,
            error=err,
        )

    staged, unstaged, untracked, lines = _parse_porcelain_v1(proc.stdout)
    head, branch, detached = _resolve_branch_head_from_gitdir(wt_str)
    status = WorktreeStatus(
        path=wt_str,
        head=head,
        branch=branch,
        detached=detached,
        exists=True,
        is_dirty=bool(staged or unstaged or untracked),
        staged=staged,
        unstaged=unstaged,
        untracked=untracked,
        porcelain_lines=lines,
        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        cache_hit=False,
        error=None,
    )

    if use_cache:
        fp = _compute_fingerprint(wt_str, prev=status)
        if fp is not None:
            with _CACHE_LOCK:
                _STATUS_CACHE[cache_key] = (fp, status)

    return status


def is_worktree_dirty_fast(worktree_path: str | Path, *, use_cache: bool = True) -> bool:
    """Return True if the worktree has staged, unstaged, or untracked changes."""
    return get_worktree_status_fast(worktree_path, use_cache=use_cache).is_dirty


def scan_worktrees_fast(
    repo_root: str | Path,
    *,
    use_cache: bool = True,
    include_untracked: bool = True,
    max_workers: int | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Scan all worktrees of ``repo_root`` concurrently."""
    t0 = time.perf_counter()
    root_str = os.path.normpath(os.path.abspath(str(repo_root)))
    entries = list_worktrees_fast(root_str, use_cache=use_cache)
    if not entries:
        return {
            "repo_root": root_str,
            "worktree_count": 0,
            "dirty_count": 0,
            "clean_count": 0,
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
            "worktrees": [],
        }

    if max_workers is not None and max_workers > 0:
        workers = max_workers
    else:
        workers = max(1, min(len(entries), (os.cpu_count() or 4) * 2))

    def _scan_one(entry: dict[str, Any]) -> WorktreeStatus:
        wt_path = str(entry.get("path") or "")
        st = get_worktree_status_fast(
            wt_path,
            use_cache=use_cache,
            include_untracked=include_untracked,
            timeout_s=timeout_s,
        )
        if st.head is None and entry.get("head"):
            st.head = str(entry["head"])
        if st.branch is None and not st.detached and entry.get("branch"):
            st.branch = str(entry["branch"])
        if not st.detached and entry.get("detached"):
            st.detached = True
            st.branch = None
        return st

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_scan_one, entries))

    dirty_count = sum(1 for r in results if r.is_dirty)
    clean_count = sum(1 for r in results if r.exists and not r.is_dirty and r.error is None)
    return {
        "repo_root": root_str,
        "worktree_count": len(results),
        "dirty_count": dirty_count,
        "clean_count": clean_count,
        "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
        "worktrees": [r.to_dict() for r in results],
    }


def clear_status_cache(path: str | Path | None = None) -> None:
    """Clear the in-memory status cache for one path or all paths."""
    with _CACHE_LOCK:
        if path is None:
            _STATUS_CACHE.clear()
            _WORKTREE_LIST_CACHE.clear()
            return
        key = _norm_key(path)
        for k in [k for k in _STATUS_CACHE if k[0] == key]:
            _STATUS_CACHE.pop(k, None)
        _, commondir = _resolve_git_dirs(os.path.normpath(os.path.abspath(str(path))))
        if commondir is not None:
            _WORKTREE_LIST_CACHE.pop(_norm_key(commondir), None)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m fractalpus.git_fast_status``."""
    parser = argparse.ArgumentParser(
        prog="git_fast_status",
        description="Fast parallel lock-free Git worktree status scanner",
    )
    parser.add_argument("--repo", default=".", help="Path to git repository root")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument("--no-cache", action="store_true", help="Bypass status cache")
    args = parser.parse_args(argv)

    payload = scan_worktrees_fast(args.repo, use_cache=not args.no_cache)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"worktrees={payload['worktree_count']} "
            f"dirty={payload['dirty_count']} "
            f"clean={payload['clean_count']} "
            f"elapsed_ms={payload['elapsed_ms']:.1f}"
        )
        for wt in payload["worktrees"]:
            if not wt["exists"]:
                state = "missing"
            elif wt["error"]:
                state = f"error({wt['error']})"
            elif wt["is_dirty"]:
                state = "dirty"
            else:
                state = "clean"
            label = wt["branch"] or (f"detached@{wt['head'][:8]}" if wt["head"] else "unknown")
            print(f"  [{state}] {label}  {wt['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
