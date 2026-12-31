"""Real-filesystem regression tests for stale untracked *.egg-info eviction."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells import evict_stale_untracked_egg_info_dirs


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        shell=False,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )


def _init_git_repo(repo_root: Path) -> Path:
    repo_root.mkdir(parents=True, exist_ok=True)
    _git(repo_root, "init")
    _git(repo_root, "config", "user.name", "Test User")
    _git(repo_root, "config", "user.email", "test@example.com")
    (repo_root / "README.md").write_text("demo\n", encoding="utf-8")
    _git(repo_root, "add", "README.md")
    _git(repo_root, "commit", "-m", "init")
    return repo_root


def test_evicts_stale_untracked_egg_info_and_supports_dry_run(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    stale_root = repo / "demo.egg-info"
    stale_root.mkdir()
    (stale_root / "PKG-INFO").write_text("Name: demo\n", encoding="utf-8")

    stale_src = repo / "src" / "pkg.egg-info"
    stale_src.mkdir(parents=True)
    (stale_src / "SOURCES.txt").write_text("pkg/__init__.py\n", encoding="utf-8")

    dry = evict_stale_untracked_egg_info_dirs(repo, dry_run=True)
    assert dry["ok"] is True
    assert dry["degraded"] is False
    assert dry["dry_run"] is True
    assert len(dry["planned"]) == 2
    assert dry["evicted"] == []
    assert dry["failed"] == []
    assert stale_root.exists()
    assert stale_src.exists()

    live = evict_stale_untracked_egg_info_dirs(repo, dry_run=False)
    assert live["ok"] is True
    assert live["degraded"] is False
    assert live["dry_run"] is False
    assert len(live["evicted"]) == 2
    assert live["failed"] == []
    assert not stale_root.exists()
    assert not stale_src.exists()


def test_preserves_tracked_egg_info_directory(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    tracked = repo / "tracked.egg-info"
    tracked.mkdir()
    pkg_info = tracked / "PKG-INFO"
    pkg_info.write_text("Name: tracked\n", encoding="utf-8")
    _git(repo, "add", "tracked.egg-info/PKG-INFO")
    _git(repo, "commit", "-m", "track egg-info")

    result = evict_stale_untracked_egg_info_dirs(repo)
    assert result["ok"] is True
    assert result["degraded"] is False
    assert result["evicted"] == []
    assert result["failed"] == []
    assert len(result["skipped_tracked"]) == 1
    assert tracked.exists()
    assert pkg_info.exists()


def test_skips_symlink_egg_info_pointing_outside_repo(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    outside = tmp_path / "outside_target"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("do not delete\n", encoding="utf-8")

    link_path = repo / "linked.egg-info"
    try:
        link_path.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"OS refused symlink creation without privilege: {exc}")

    result = evict_stale_untracked_egg_info_dirs(repo)
    assert result["ok"] is True
    assert result["evicted"] == []
    assert result["failed"] == []
    assert len(result["skipped_symlinks"]) == 1
    assert outside.exists()
    assert sentinel.exists()


def test_clean_repo_is_noop(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")

    result = evict_stale_untracked_egg_info_dirs(repo)
    assert result["ok"] is True
    assert result["degraded"] is False
    assert result["planned"] == []
    assert result["evicted"] == []
    assert result["failed"] == []
    assert result["skipped_tracked"] == []
    assert result["skipped_symlinks"] == []
    assert result["skipped_outside"] == []
    assert result["skipped_unverified"] == []


def test_fail_closed_in_non_git_directory(tmp_path: Path) -> None:
    non_git = tmp_path / "plain_dir"
    non_git.mkdir()
    stale = non_git / "stale.egg-info"
    stale.mkdir()
    (stale / "PKG-INFO").write_text("Name: stale\n", encoding="utf-8")

    result = evict_stale_untracked_egg_info_dirs(non_git)
    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["evicted"] == []
    assert result["failed"] == []
    assert len(result["skipped_unverified"]) == 1
    assert stale.exists()


def test_fail_closed_when_git_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    stale = repo / "stale.egg-info"
    stale.mkdir()
    (stale / "PKG-INFO").write_text("Name: stale\n", encoding="utf-8")

    def _raise_missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(subprocess, "run", _raise_missing)

    result = evict_stale_untracked_egg_info_dirs(repo)
    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["evicted"] == []
    assert result["failed"] == []
    assert len(result["skipped_unverified"]) == 1
    assert stale.exists()


def test_non_matching_directories_are_never_deleted(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path / "repo")
    dist_info = repo / "foo.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Name: foo\n", encoding="utf-8")

    src_dir = repo / "src"
    src_dir.mkdir()
    (src_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")

    notes_egg = repo / "notes.egg"
    notes_egg.mkdir()
    (notes_egg / "info.txt").write_text("keep\n", encoding="utf-8")

    result = evict_stale_untracked_egg_info_dirs(repo)
    assert result["ok"] is True
    assert result["degraded"] is False
    assert result["planned"] == []
    assert result["evicted"] == []
    assert result["failed"] == []
    assert dist_info.exists()
    assert src_dir.exists()
    assert notes_egg.exists()
