"""Tests for DR-2 (#8596): architect scan git detection (primary + linked worktree) & SKILL.md CLI contract."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path

from fractalpus.architect import ast_conflict_cones, contention_radar


def _write_sample_repo(root: Path) -> None:
    (root / "pkg_a").mkdir(parents=True, exist_ok=True)
    (root / "pkg_b").mkdir(parents=True, exist_ok=True)
    (root / "pkg_a" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg_b" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg_a" / "core.py").write_text(
        "def shared_value() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    (root / "pkg_b" / "consumer.py").write_text(
        "from pkg_a.core import shared_value\n\n\ndef compute() -> int:\n    return shared_value() + 1\n",
        encoding="utf-8",
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_commits(repo: Path) -> None:
    _write_sample_repo(repo)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "commit 1: initial")

    (repo / "pkg_a" / "core.py").write_text(
        "def shared_value() -> int:\n    return 2\n",
        encoding="utf-8",
    )
    (repo / "pkg_b" / "consumer.py").write_text(
        "from pkg_a.core import shared_value\n\n\ndef compute() -> int:\n    return shared_value() + 2\n",
        encoding="utf-8",
    )
    _git(repo, "add", "pkg_a/core.py", "pkg_b/consumer.py")
    _git(repo, "commit", "-m", "commit 2: co-modify core and consumer")

    (repo / "pkg_a" / "core.py").write_text(
        "def shared_value() -> int:\n    return 3\n",
        encoding="utf-8",
    )
    (repo / "pkg_b" / "consumer.py").write_text(
        "from pkg_a.core import shared_value\n\n\ndef compute() -> int:\n    return shared_value() + 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "pkg_a/core.py", "pkg_b/consumer.py")
    _git(repo, "commit", "-m", "commit 3: co-modify core and consumer again")


def test_primary_git_repo_reports_commits_and_co_mod_density(tmp_path: Path) -> None:
    repo = tmp_path / "primary"
    repo.mkdir()
    _init_repo_with_commits(repo)
    assert (repo / ".git").is_dir()

    report = contention_radar.scan_contention(repo)
    assert report["git_available"] is True
    assert report["commits_analyzed"] >= 3
    top_locks = report["top_locks"]
    assert len(top_locks) >= 2
    assert any(float(entry.get("co_mod_density", 0.0)) > 0.0 for entry in top_locks)


def test_linked_git_worktree_reports_git_available(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    _init_repo_with_commits(primary)

    wt = tmp_path / "linked-wt"
    _git(primary, "worktree", "add", "-b", "wt-branch", str(wt))
    assert (wt / ".git").is_file()

    report = contention_radar.scan_contention(wt)
    assert report["git_available"] is True
    assert report["commits_analyzed"] >= 1


def test_non_git_directory_reports_unavailable(tmp_path: Path) -> None:
    _write_sample_repo(tmp_path)
    report = contention_radar.scan_contention(tmp_path)
    assert report["git_available"] is False
    assert report["commits_analyzed"] == 0


def test_inherited_git_dir_env_does_not_pollute_non_git_scan(tmp_path: Path, monkeypatch) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    _init_repo_with_commits(primary)

    plain = tmp_path / "plain"
    plain.mkdir()
    _write_sample_repo(plain)

    monkeypatch.setenv("GIT_DIR", str(primary / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(primary))

    report = contention_radar.scan_contention(plain)
    assert report["git_available"] is False
    assert report["commits_analyzed"] == 0


def test_exorcise_skill_cones_snippet_parses_cleanly(tmp_path: Path, capsys) -> None:
    skill_path = Path(__file__).resolve().parents[1] / "skills" / "exorcise" / "SKILL.md"
    skill_text = skill_path.read_text(encoding="utf-8")
    match = re.search(r"^\s*fractalpus\s+architect\s+cones\s+(.+)$", skill_text, re.MULTILINE)
    assert match is not None, "Expected `fractalpus architect cones ...` snippet in skills/exorcise/SKILL.md"

    tokens = shlex.split(match.group(1).strip())
    _write_sample_repo(tmp_path)

    # Replace `.` target placeholder with tmp_path so the command runs against our sample repo.
    resolved_tokens = [str(tmp_path) if tok == "." else tok for tok in tokens]
    exit_code = ast_conflict_cones.main(resolved_tokens)
    assert exit_code != 2
    assert exit_code == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["lanes_analyzed"] >= 2
