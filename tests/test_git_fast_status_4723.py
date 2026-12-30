"""Real-git integration tests for fractalpus.git_fast_status and cli_fastpath."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus import git_fast_status as gfs


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Test User")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Test User")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@example.com")
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=check,
        env=env,
    )


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text("*.ignored\nignored_dir/\n", encoding="utf-8")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    sub = repo / "pkg"
    sub.mkdir()
    (sub / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _add_worktree(repo: Path, wt_path: Path, branch: str | None = None, *, detach: bool = False) -> None:
    if detach:
        _git(repo, "worktree", "add", "--detach", str(wt_path), "HEAD")
    elif branch is not None:
        _git(repo, "worktree", "add", "-b", branch, str(wt_path), "HEAD")
    else:
        raise ValueError("Provide branch or detach=True")


def _porcelain_is_dirty(wt_path: Path) -> bool:
    proc = _git(wt_path, "status", "--porcelain=v1", "--untracked-files=normal")
    return bool(proc.stdout.strip())


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    gfs.clear_status_cache()
    yield
    gfs.clear_status_cache()


def test_clean_repo_and_linked_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt = tmp_path / "wt-clean"
    _init_repo(repo)
    _add_worktree(repo, wt, branch="feat/clean")

    st_repo = gfs.get_worktree_status_fast(repo, use_cache=False)
    st_wt = gfs.get_worktree_status_fast(wt, use_cache=False)

    assert isinstance(st_repo, gfs.WorktreeStatus)
    assert st_repo.exists is True
    assert st_repo.is_dirty is False
    assert st_repo.staged == []
    assert st_repo.unstaged == []
    assert st_repo.untracked == []
    assert st_repo.error is None
    assert gfs.is_worktree_dirty_fast(repo, use_cache=True) is False

    assert st_wt.exists is True
    assert st_wt.is_dirty is False
    assert st_wt.branch == "feat/clean"
    assert st_wt.detached is False
    assert st_wt.error is None
    assert gfs.is_worktree_dirty_fast(wt, use_cache=True) is False


def test_staged_only_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "staged.txt").write_text("staged content\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")

    st = gfs.get_worktree_status_fast(repo, use_cache=False)
    assert st.is_dirty is True
    assert "staged.txt" in st.staged
    assert st.unstaged == []
    assert st.untracked == []
    assert st.is_dirty == _porcelain_is_dirty(repo)


def test_modified_tracked_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "README.md").write_text("modified content\n", encoding="utf-8")

    st = gfs.get_worktree_status_fast(repo, use_cache=False)
    assert st.is_dirty is True
    assert "README.md" in st.unstaged
    assert st.staged == []
    assert st.untracked == []
    assert st.is_dirty == _porcelain_is_dirty(repo)


def test_untracked_non_ignored_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "new_untracked.txt").write_text("new\n", encoding="utf-8")

    st = gfs.get_worktree_status_fast(repo, use_cache=False)
    assert st.is_dirty is True
    assert "new_untracked.txt" in st.untracked
    assert st.staged == []
    assert st.unstaged == []
    assert st.is_dirty == _porcelain_is_dirty(repo)


def test_ignored_only_file_is_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "noise.ignored").write_text("ignored\n", encoding="utf-8")
    ignored_dir = repo / "ignored_dir"
    ignored_dir.mkdir()
    (ignored_dir / "nested.txt").write_text("ignored nested\n", encoding="utf-8")

    st = gfs.get_worktree_status_fast(repo, use_cache=False)
    assert st.is_dirty is False
    assert st.staged == []
    assert st.unstaged == []
    assert st.untracked == []
    assert _porcelain_is_dirty(repo) is False


def test_detached_head_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt = tmp_path / "wt-detached"
    head_sha = _init_repo(repo)
    _add_worktree(repo, wt, detach=True)

    st_clean = gfs.get_worktree_status_fast(wt, use_cache=False)
    assert st_clean.exists is True
    assert st_clean.detached is True
    assert st_clean.branch is None
    assert st_clean.head == head_sha
    assert st_clean.is_dirty is False

    (wt / "dirty.txt").write_text("dirty\n", encoding="utf-8")
    st_dirty = gfs.get_worktree_status_fast(wt, use_cache=True)
    assert st_dirty.detached is True
    assert st_dirty.branch is None
    assert st_dirty.is_dirty is True
    assert "dirty.txt" in st_dirty.untracked


def test_concurrent_index_lock_no_contention(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    lock_file = repo / ".git" / "index.lock"
    lock_file.write_text("locked", encoding="utf-8")
    try:
        st_clean = gfs.get_worktree_status_fast(repo, use_cache=False)
        assert st_clean.error is None
        assert st_clean.is_dirty is False

        (repo / "README.md").write_text("changed while locked\n", encoding="utf-8")
        st_dirty = gfs.get_worktree_status_fast(repo, use_cache=False)
        assert st_dirty.error is None
        assert st_dirty.is_dirty is True
        assert "README.md" in st_dirty.unstaged
    finally:
        if lock_file.exists():
            lock_file.unlink()


def test_cache_hit_and_auto_invalidation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Populate cache
    st1 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st1.cache_hit is False
    assert st1.is_dirty is False

    # Immediate re-read should be a cache hit
    st2 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st2.cache_hit is True
    assert st2.is_dirty is False

    # 1. File create invalidates cache
    created = repo / "created.txt"
    created.write_text("a\n", encoding="utf-8")
    st3 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st3.cache_hit is False
    assert st3.is_dirty is True
    assert "created.txt" in st3.untracked

    # 2. File stage invalidates cache
    _git(repo, "add", "created.txt")
    st4 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st4.cache_hit is False
    assert st4.is_dirty is True
    assert "created.txt" in st4.staged

    # 3. Commit / HEAD change invalidates cache
    old_head = st4.head
    _git(repo, "commit", "-m", "add created")
    st5 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st5.cache_hit is False
    assert st5.is_dirty is False
    assert st5.head != old_head

    # 4. File modify in nested subdir invalidates cache
    nested = repo / "pkg" / "mod.py"
    nested.write_text("VALUE = 22222\n", encoding="utf-8")
    st6 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st6.cache_hit is False
    assert st6.is_dirty is True
    assert "pkg/mod.py" in st6.unstaged

    # 5. Restore + delete invalidates cache
    temp = repo / "temp.txt"
    temp.write_text("temp\n", encoding="utf-8")
    assert gfs.get_worktree_status_fast(repo, use_cache=True).is_dirty is True
    temp.unlink()
    _git(repo, "checkout", "--", "pkg/mod.py")
    st7 = gfs.get_worktree_status_fast(repo, use_cache=True)
    assert st7.cache_hit is False
    assert st7.is_dirty is False


def test_scan_worktrees_fast_parity_and_missing_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    wt_clean = tmp_path / "wt-clean"
    wt_dirty = tmp_path / "wt-dirty"
    wt_missing = tmp_path / "wt-missing"
    _init_repo(repo)
    _add_worktree(repo, wt_clean, branch="feat/a")
    _add_worktree(repo, wt_dirty, branch="feat/b")
    _add_worktree(repo, wt_missing, branch="feat/missing")

    (wt_dirty / "README.md").write_text("dirty change\n", encoding="utf-8")

    # Remove directory without pruning git metadata so it's missing/prunable
    import shutil

    shutil.rmtree(wt_missing)

    listed = gfs.list_worktrees_fast(repo)
    assert len(listed) >= 4

    report = gfs.scan_worktrees_fast(repo, use_cache=False)
    assert report["worktree_count"] == len(report["worktrees"])
    assert report["dirty_count"] + report["clean_count"] == sum(
        1 for w in report["worktrees"] if w["exists"] and w["error"] is None
    )

    by_path: dict[str, dict[str, Any]] = {
        os.path.normcase(os.path.abspath(w["path"])): w for w in report["worktrees"]
    }

    missing_entry = by_path[os.path.normcase(os.path.abspath(str(wt_missing)))]
    assert missing_entry["exists"] is False
    assert missing_entry["error"] == "missing_worktree"
    assert missing_entry["is_dirty"] is False

    for real_wt in (repo, wt_clean, wt_dirty):
        entry = by_path[os.path.normcase(os.path.abspath(str(real_wt)))]
        assert entry["exists"] is True
        assert entry["is_dirty"] == _porcelain_is_dirty(real_wt)

    # Verify CLI main() runs and returns 0 with --json
    rc = gfs.main(["--repo", str(repo), "--json", "--no-cache"])
    assert rc == 0


def test_cli_fastpath_has_zero_legacy_cul_keys() -> None:
    fastpath_file = Path(gfs.__file__).resolve().parent / "cli_fastpath.py"
    text = fastpath_file.read_text(encoding="utf-8")
    matches = re.findall(r"\bcul_[a-zA-Z0-9_]*", text)
    assert matches == [], f"Found legacy cul_* keys in cli_fastpath.py: {matches}"


def test_cli_fastpath_lazy_and_fast(capsys: pytest.CaptureFixture[str]) -> None:
    # Ensure git_fast_status is not imported by cli_fastpath --version / --help
    code = (
        "import sys, time; "
        "from fractalpus import cli_fastpath; "
        "t0 = time.perf_counter(); "
        "rc1 = cli_fastpath.try_fast_version_or_help(['--version']); "
        "rc2 = cli_fastpath.try_fast_version_or_help(['--help']); "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "loaded = 'fractalpus.git_fast_status' in sys.modules; "
        "assert rc1 == 0 and rc2 == 0, (rc1, rc2); "
        "assert not loaded, 'git_fast_status was eagerly imported'; "
        "assert dt_ms < 50.0, f'fast-path too slow: {dt_ms:.2f}ms'; "
        "print(f'OK {dt_ms:.2f}ms')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "OK " in proc.stdout
    _ = capsys.readouterr()
