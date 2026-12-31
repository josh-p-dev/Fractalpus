"""Tests for linked-worktree `.git` file resolution in guards_ext_pr_gate.blood (#7045)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PR_GATE_BLOOD = REPO_ROOT / "fractalpus-native" / "hooks" / "guards_ext_pr_gate.blood"


def _init_git_repo_and_worktree(tmp_path: Path) -> tuple[Path, Path]:
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    (main_repo / "README.md").write_text("init\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=main_repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=main_repo, check=True, capture_output=True)

    wt_dir = tmp_path / "linked-wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feat/test-wt", str(wt_dir), "main"],
        cwd=main_repo,
        check=True,
        capture_output=True,
    )
    return main_repo, wt_dir


def test_pr_gate_blood_validates_linked_worktree_git_file() -> None:
    text = PR_GATE_BLOOD.read_text(encoding="utf-8")
    assert "fn ge_validate_git_marker_and_dirs(" in text
    assert 'starts_with("gitdir:")' in text
    assert "commondir" in text
    assert "st.kind is .Symlink" in text
    assert "st.kind is .File" in text
    assert "st.kind is .Dir" in text
    assert "ge_validate_git_marker_and_dirs(cwd) is .None" in text
    assert "ge_validate_git_marker_and_dirs(repo_root)" in text


def test_real_linked_worktree_git_file_structure(tmp_path: Path) -> None:
    main_repo, wt_dir = _init_git_repo_and_worktree(tmp_path)
    dot_git = wt_dir / ".git"
    assert dot_git.is_file()
    assert not dot_git.is_symlink()

    content = dot_git.read_text(encoding="utf-8").strip()
    assert content.lower().startswith("gitdir:")
    git_dir_raw = content[len("gitdir:") :].strip()
    git_dir = Path(git_dir_raw) if os.path.isabs(git_dir_raw) else (wt_dir / git_dir_raw)
    git_dir = git_dir.resolve()
    assert git_dir.is_dir()

    commondir_file = git_dir / "commondir"
    assert commondir_file.is_file()
    common_raw = commondir_file.read_text(encoding="utf-8").strip()
    common_dir = (git_dir / common_raw).resolve()
    assert common_dir == (main_repo / ".git").resolve()


def test_invalid_git_file_markers_fail_closed_contract(tmp_path: Path) -> None:
    text = PR_GATE_BLOOD.read_text(encoding="utf-8")
    # Multi-line, NUL, empty target, missing gitdir:, and non-safe lstat must all fail closed.
    assert 'line.contains("\\n")' in text
    assert 'line.contains("\\r")' in text
    assert 'line.contains("\\0")' in text
    assert "if target.is_empty()" in text
    assert "if ss_lstat_state(git_dir) != .Safe" in text
    assert "if ss_lstat_state(resolved_common) != .Safe" in text

    bad_wt = tmp_path / "bad-wt"
    bad_wt.mkdir()
    bad_dot_git = bad_wt / ".git"
    bad_dot_git.write_text("not-a-gitdir-line\n", encoding="utf-8")
    assert not bad_dot_git.read_text(encoding="utf-8").strip().lower().startswith("gitdir:")
