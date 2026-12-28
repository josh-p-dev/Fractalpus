"""Behavioral-delta tests for zero-side-effect .git/info/exclude onboarding guard (#3290)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
from typing import Any

from fractalpus.octopus_bootstrap.day0 import (
    RUNTIME_GIT_EXCLUDE_ENTRIES,
    awaken_repo_day0,
    ensure_ops_git_excluded,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_quick_onboard() -> Any:
    script_path = REPO_ROOT / "scripts" / "quick_onboard.py"
    spec = importlib.util.spec_from_file_location("quick_onboard_clean_git_test", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_clean_foreign_repo(
    repo: Path,
    *,
    gitignore_text: str = "__pycache__/\n*.pyc\n",
    include_agents_md: bool = True,
) -> bytes:
    """Create a clean committed git repo with a tracked .gitignore."""
    repo.mkdir(parents=True, exist_ok=True)
    gitignore_path = repo / ".gitignore"
    gitignore_path.write_text(gitignore_text, encoding="utf-8", newline="\n")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "foreign-app"\nversion = "0.1.0"\n',
        encoding="utf-8",
        newline="\n",
    )
    (repo / "app.py").write_text("def hello() -> str:\n    return 'world'\n", encoding="utf-8", newline="\n")
    if include_agents_md:
        (repo / "AGENTS.md").write_text("# Foreign Repo Agents\n", encoding="utf-8", newline="\n")

    _git(repo, "init")
    _git(repo, "config", "user.name", "Clean Git Guard Test")
    _git(repo, "config", "user.email", "clean-git@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial clean baseline")
    assert _git(repo, "status", "--porcelain").stdout == ""
    return gitignore_path.read_bytes()


def test_day0_and_quick_onboard_keep_foreign_repo_clean_and_gitignore_untouched(tmp_path: Path) -> None:
    repo = tmp_path / "foreign_repo"
    original_gitignore_bytes = _init_clean_foreign_repo(repo)
    qo = _load_quick_onboard()

    # Day-0 awakening writes .ops/ artifacts without touching .gitignore.
    day0_res = awaken_repo_day0(repo)
    assert day0_res.git_exclude["ok"] is True
    assert day0_res.git_exclude["excluded"] is True
    assert (repo / ".gitignore").read_bytes() == original_gitignore_bytes
    assert _git(repo, "status", "--porcelain").stdout == ""

    # quick_onboard_repo registers .git/info/exclude and never mutates tracked .gitignore by default.
    onboard_res = qo.quick_onboard_repo(repo)
    assert onboard_res["ok"] is True
    assert onboard_res["gitignore_updated"] is False
    assert onboard_res["gitignore_patterns_added"] == []
    assert onboard_res["git_exclude"]["ok"] is True
    assert onboard_res["git_exclude"]["excluded"] is True
    assert (repo / ".gitignore").read_bytes() == original_gitignore_bytes

    # Simulate typical local runtime artifacts written after onboarding.
    (repo / ".ops" / "captures").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "captures" / "frame.png").write_bytes(b"png")
    (repo / ".ops" / "runtime_state.json").write_text("{}\n", encoding="utf-8")
    (repo / "temp.cul-capture.png").write_bytes(b"cap")
    (repo / "clip.cul-capture.mp4").write_bytes(b"vid")
    (repo / "settings.local.json").write_text("{}\n", encoding="utf-8")

    assert _git(repo, "status", "--porcelain").stdout == ""
    assert (repo / ".gitignore").read_bytes() == original_gitignore_bytes

    # Repeated runs are idempotent with zero duplicate lines in .git/info/exclude.
    exclude_path = repo / ".git" / "info" / "exclude"
    first_lines = exclude_path.read_text(encoding="utf-8").splitlines()
    for entry in RUNTIME_GIT_EXCLUDE_ENTRIES:
        assert first_lines.count(entry) == 1

    day0_res_2 = awaken_repo_day0(repo)
    onboard_res_2 = qo.quick_onboard_repo(repo)
    assert day0_res_2.git_exclude["already_present"] is True
    assert day0_res_2.git_exclude["added"] is False
    assert onboard_res_2["git_exclude"]["already_present"] is True
    assert onboard_res_2["git_exclude"]["added"] is False

    second_lines = exclude_path.read_text(encoding="utf-8").splitlines()
    assert second_lines == first_lines


def test_quick_onboard_explicit_mutate_gitignore_opt_in(tmp_path: Path) -> None:
    repo = tmp_path / "opt_in_repo"
    original_gitignore_bytes = _init_clean_foreign_repo(repo)
    qo = _load_quick_onboard()

    res = qo.quick_onboard_repo(repo, mutate_gitignore=True)
    assert res["ok"] is True
    assert res["gitignore_updated"] is True
    updated_bytes = (repo / ".gitignore").read_bytes()
    assert updated_bytes != original_gitignore_bytes
    updated_text = updated_bytes.decode("utf-8")
    assert ".ops/" in updated_text


def test_legacy_ops_only_exclude_upgrades_without_duplicating_ops(tmp_path: Path) -> None:
    repo = tmp_path / "legacy_exclude_repo"
    _init_clean_foreign_repo(repo)
    exclude_path = repo / ".git" / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    exclude_path.write_text("# existing\n.ops/\n", encoding="utf-8", newline="\n")

    res1 = ensure_ops_git_excluded(repo)
    assert res1["ok"] is True
    assert res1["excluded"] is True
    assert res1["added"] is True
    assert ".ops/" not in res1["patterns_added"]

    lines = exclude_path.read_text(encoding="utf-8").splitlines()
    assert lines.count(".ops/") == 1
    for entry in RUNTIME_GIT_EXCLUDE_ENTRIES:
        assert lines.count(entry) == 1

    res2 = ensure_ops_git_excluded(repo)
    assert res2["already_present"] is True
    assert res2["added"] is False
    assert res2["patterns_added"] == []


def test_non_git_directory_handled_gracefully(tmp_path: Path) -> None:
    non_git = tmp_path / "plain_dir"
    non_git.mkdir(parents=True, exist_ok=True)
    (non_git / "app.py").write_text("print('hi')\n", encoding="utf-8")
    qo = _load_quick_onboard()

    day0_res = awaken_repo_day0(non_git)
    assert day0_res.git_exclude["ok"] is False
    assert day0_res.git_exclude["excluded"] is False
    assert day0_res.git_exclude["reason"] == "not_a_git_repo"

    onboard_res = qo.quick_onboard_repo(non_git)
    assert onboard_res["ok"] is True
    assert onboard_res["git_exclude"]["reason"] == "not_a_git_repo"
    assert not (non_git / ".gitignore").exists()


def test_repo_already_ignoring_ops_stays_clean_and_unchanged(tmp_path: Path) -> None:
    repo = tmp_path / "already_fractalpus_repo"
    original_gitignore_bytes = _init_clean_foreign_repo(
        repo,
        gitignore_text="__pycache__/\n.ops/\n*.cul-capture.png\n*.cul-capture.mp4\n",
    )
    qo = _load_quick_onboard()

    awaken_repo_day0(repo)
    res = qo.quick_onboard_repo(repo)
    assert res["ok"] is True
    assert res["gitignore_updated"] is False
    assert (repo / ".gitignore").read_bytes() == original_gitignore_bytes
    assert _git(repo, "status", "--porcelain").stdout == ""


def test_dry_run_does_not_write_git_exclude_or_gitignore(tmp_path: Path) -> None:
    repo = tmp_path / "dry_run_repo"
    original_gitignore_bytes = _init_clean_foreign_repo(repo)
    exclude_path = repo / ".git" / "info" / "exclude"
    before_exclude = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    qo = _load_quick_onboard()

    res = qo.quick_onboard_repo(repo, dry_run=True)
    assert res["ok"] is True
    assert res["git_exclude"]["dry_run"] is True
    assert res["git_exclude"]["added"] is False
    after_exclude = exclude_path.read_text(encoding="utf-8") if exclude_path.is_file() else ""
    assert after_exclude == before_exclude
    assert (repo / ".gitignore").read_bytes() == original_gitignore_bytes
    assert _git(repo, "status", "--porcelain").stdout == ""
